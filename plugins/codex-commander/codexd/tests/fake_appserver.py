#!/usr/bin/env python3
"""假 codex app-server：按 codex app-server v2 协议（0.163 / 0.171 实测形状）回放剧本，给 codex_drive.py 做集成测试。

由驱动以 `<本文件> app-server -c …` 启动（环境变量 CODEXD_CODEX_BIN 指向本文件）。
目录 $CODEXD_FAKE_DIR：
  script.json    {"turns": [[动作…], …], "resume_error": null, "ratelimits": null, "default_turn": [动作…]}
  turn_counter   已消耗的剧本轮数（跨 app-server 进程累计，重启后接着往下放）
  received.jsonl 收到的每条消息 + 工具调用拿到的结果（测试断言用）
  launches.jsonl 每次启动的 argv、CODEX_HOME、CODEX_SQLITE_HOME、pid
动作（字符串里的 $VAR 会替换成 save_as 存下的值）：
  msg{text,phase}  cmd{command,exit,shell,save_as}  tool{tool,args,sub,tokens_while_waiting,token_interval,timeout}
  wait_steer{count,timeout}  sleep{sec}  hang  tokens  fail{info,message}  exit{code}  wait_file{path,timeout}
  reasoning{summary[],content[],sub}  item{item,sub}（任意条目）  delta{method,delta}（增量通知）
  started{item}（只发 item/started，例如审批前的 fileChange）
  auto_review{action,status,rationale,risk,user_authorization,target,sub}：Codex 自带的自动审查
      （approvals_reviewer = auto_review）——先发 item/autoApprovalReview/started（inProgress），再发 completed（status，默认 approved）
thread/start、thread/resume 的响应带实际生效的 sandbox / approvalPolicy / approvalsReviewer（没传就用 script.json 的
  effective{sandbox,approvalPolicy,approvalsReviewer}，再没有就是 0.163 真机默认 readOnly / on-request / user）。
  request{method,params,timeout,withdraw_after,cancel_interrupts}：服务端请求（审批 / requestUserInput 等），
      等驱动回复；收到回复后像真 codex 一样发 serverRequest/resolved；withdraw_after 秒后不等回复直接 resolved（模拟撤回）；
      回复 decision=cancel 时（cancel_interrupts 默认 true）本轮以 interrupted 结束。结果记进 received.jsonl 的 request_result。
"""
import json
import os
import subprocess
import sys
import threading
import time
import uuid

if sys.argv[1:] == ["--version"]:   # 安装脚本检查版本用
    print(f"codex-cli {os.environ.get('FAKE_CODEX_VERSION', '0.163.0')}")
    sys.exit(0)

FD = os.environ["CODEXD_FAKE_DIR"]
os.makedirs(FD, exist_ok=True)
LOCK = threading.Lock()
OUT = sys.stdout


def rec(o):
    with open(os.path.join(FD, "received.jsonl"), "a") as f:
        f.write(json.dumps(o, ensure_ascii=False) + "\n")


def send(o):
    with LOCK:
        OUT.write(json.dumps(o, ensure_ascii=False) + "\n")
        OUT.flush()


def notify(method, params):
    send({"method": method, "params": params})


def load_script():
    with open(os.path.join(FD, "script.json")) as f:
        return json.load(f)


SANDBOX_TYPES = {"read-only": "readOnly", "workspace-write": "workspaceWrite", "danger-full-access": "dangerFullAccess"}


def effective(p):
    """thread/start、thread/resume 响应里实际生效的三项设置（形状同 0.163 真机）。"""
    eff = load_script().get("effective") or {}
    sb = SANDBOX_TYPES.get(p.get("sandbox")) or eff.get("sandbox") or "readOnly"
    sandbox = {"type": sb}
    if sb != "dangerFullAccess":
        sandbox["networkAccess"] = False
    return {"sandbox": sandbox, "approvalPolicy": p.get("approvalPolicy") or eff.get("approvalPolicy") or "on-request",
            "approvalsReviewer": p.get("approvalsReviewer") or eff.get("approvalsReviewer") or "user"}


def next_turn_actions():
    p = os.path.join(FD, "turn_counter")
    try:
        n = int(open(p).read().strip() or 0)
    except (OSError, ValueError):
        n = 0
    with open(p, "w") as f:
        f.write(str(n + 1))
    s = load_script()
    turns = s.get("turns") or []
    if n < len(turns):
        return turns[n]
    return s.get("default_turn") or [{"op": "tool", "tool": "report_done", "args": {
        "outcome": "succeeded", "summary": "默认轮完成。一。二。", "files_modified": []}}]


with open(os.path.join(FD, "launches.jsonl"), "a") as f:
    f.write(json.dumps({"argv": sys.argv[1:], "pid": os.getpid(), "pgid": os.getpgrp(),
                        "codex_home": os.environ.get("CODEX_HOME"), "sqlite": os.environ.get("CODEX_SQLITE_HOME"),
                        "task_tag": os.environ.get("CODEXD_TASK_DIR"), "env_keys": sorted(os.environ),
                        "omp": os.environ.get("OMP_NUM_THREADS"), "extra_env": os.environ.get("CODEXD_TEST_EXTRA")}) + "\n")

STATE = {"thread": None, "cwd": os.getcwd(), "turn": None, "next_req": 1000, "vars": {}}
PENDING = {}   # req id -> [Event, result]


class Interrupted(Exception):
    pass


class Turn:
    def __init__(self, tid, actions, compaction=False):
        self.id = tid
        self.actions = actions
        self.steers = []
        self.interrupted = threading.Event()
        self.compaction = compaction

    def check(self):
        if self.interrupted.is_set():
            raise Interrupted()

    def sleep(self, sec):
        end = time.time() + sec
        while time.time() < end:
            self.check()
            time.sleep(0.05)

    def item(self, item, thread=None):
        p = {"threadId": thread or STATE["thread"], "turnId": self.id}
        it = dict(item, id=item.get("id") or f"it-{uuid.uuid4().hex[:8]}")
        notify("item/started", dict(p, item=dict(it, status="inProgress") if it["type"] != "agentMessage" else dict(it, text="")))
        notify("item/completed", dict(p, item=it))

    def tokens(self, thread=None):
        notify("thread/tokenUsage/updated", {"threadId": thread or STATE["thread"], "turnId": self.id, "tokenUsage": {
            "total": {"totalTokens": 1234}, "last": {"totalTokens": 99}, "modelContextWindow": 258400}})

    def subst(self, o):
        if isinstance(o, str):
            for k, v in STATE["vars"].items():
                o = o.replace("$" + k, v)
            return o
        if isinstance(o, list):
            return [self.subst(x) for x in o]
        if isinstance(o, dict):
            return {k: self.subst(v) for k, v in o.items()}
        return o

    def run(self):
        status, error = "completed", None
        try:
            if self.compaction:
                self.item({"type": "contextCompaction"})
            for a in self.actions:
                self.check()
                a = self.subst(a)
                op = a["op"]
                if op == "msg":
                    self.item({"type": "agentMessage", "text": a["text"], "phase": a.get("phase", "commentary")})
                elif op == "cmd":
                    out, ec = "", a.get("exit", 0)
                    if a.get("shell"):
                        r = subprocess.run(["bash", "-c", a["command"]], cwd=STATE["cwd"], capture_output=True,
                                           text=True, stdin=subprocess.DEVNULL)
                        out, ec = r.stdout, r.returncode
                        if a.get("save_as"):
                            STATE["vars"][a["save_as"]] = out.strip().splitlines()[-1] if out.strip() else ""
                    self.item({"type": "commandExecution", "command": "/usr/bin/bash -lc " + repr(a["command"]),
                               "aggregatedOutput": out, "exitCode": ec, "status": "completed", "durationMs": 7,
                               "cwd": STATE.get("cwd")})
                elif op == "tool":
                    self.call_tool(a)
                elif op == "wait_steer":
                    end = time.time() + a.get("timeout", 20)
                    while len(self.steers) < a.get("count", 1) and time.time() < end:
                        self.sleep(0.05)
                elif op == "sleep":
                    self.sleep(a.get("sec", 1))
                elif op == "hang":
                    self.sleep(10 ** 6)
                elif op == "tokens":
                    self.tokens()
                elif op == "reasoning":
                    self.item({"type": "reasoning", "summary": a.get("summary") or [], "content": a.get("content") or []},
                              thread=("sub-" + STATE["thread"]) if a.get("sub") else None)
                elif op == "item":
                    self.item(a["item"], thread=("sub-" + STATE["thread"]) if a.get("sub") else None)
                elif op == "delta":
                    notify(a.get("method", "item/reasoning/summaryTextDelta"),
                           {"threadId": STATE["thread"], "turnId": self.id, "itemId": "rs_fake", "delta": a.get("delta", "x")})
                elif op == "started":
                    notify("item/started", {"threadId": STATE["thread"], "turnId": self.id, "item": a["item"]})
                elif op == "request":
                    self.server_request(a)
                elif op == "auto_review":
                    self.auto_review(a)
                elif op == "wait_file":
                    end = time.time() + a.get("timeout", 20)
                    while not os.path.exists(a["path"]) and time.time() < end:
                        self.sleep(0.05)
                elif op == "fail":
                    err = {"message": a.get("message", "boom"), "codexErrorInfo": a.get("info"), "additionalDetails": None}
                    notify("thread/status/changed", {"threadId": STATE["thread"], "status": {"type": "systemError"}})
                    notify("error", {"error": err, "willRetry": False, "threadId": STATE["thread"], "turnId": self.id})
                    status, error = "failed", err
                    break
                elif op == "exit":
                    OUT.flush()
                    os._exit(a.get("code", 1))
            if status == "completed":
                self.tokens()
        except Interrupted:
            status = "interrupted"
        STATE["turn"] = None
        notify("thread/status/changed", {"threadId": STATE["thread"], "status": {"type": "idle"}})
        notify("turn/completed", {"threadId": STATE["thread"], "turn": {"id": self.id, "status": status, "error": error,
                                                                       "items": [], "durationMs": 1}})

    def auto_review(self, a):
        th = STATE["thread"] if not a.get("sub") else "sub-" + STATE["thread"]
        base = {"threadId": th, "turnId": self.id, "startedAtMs": int(time.time() * 1000),
                "reviewId": a.get("review_id") or str(uuid.uuid4()), "targetItemId": a.get("target"),
                "action": a.get("action") or {"type": "command", "source": "unifiedExec", "command": "true",
                                              "cwd": STATE.get("cwd")}}
        notify("item/autoApprovalReview/started", dict(base, review={
            "status": "inProgress", "riskLevel": None, "userAuthorization": None, "rationale": None}))
        self.sleep(a.get("sec", 0.05))
        notify("item/autoApprovalReview/completed", dict(base, completedAtMs=int(time.time() * 1000), decisionSource="agent",
                                                         review={"status": a.get("status", "approved"),
                                                                 "riskLevel": a.get("risk"),
                                                                 "userAuthorization": a.get("user_authorization"),
                                                                 "rationale": a.get("rationale")}))

    def server_request(self, a):
        rid = STATE["next_req"]
        STATE["next_req"] += 1
        th = STATE["thread"] if not a.get("sub") else "sub-" + STATE["thread"]
        params = dict({"threadId": th, "turnId": self.id}, **(a.get("params") or {}))
        ev = threading.Event()
        PENDING[rid] = [ev, None]
        send({"id": rid, "method": a["method"], "params": params})
        end = time.time() + a.get("timeout", 60)
        wd = a.get("withdraw_after")
        t0 = time.time()
        withdrawn = False
        try:
            while not ev.is_set() and time.time() < end:
                self.check()
                if wd is not None and time.time() - t0 >= wd:
                    withdrawn = True
                    break
                time.sleep(0.02)
        except Interrupted:   # 真 codex：打断本轮时把挂起的请求一并 resolved
            PENDING.pop(rid, None)
            notify("serverRequest/resolved", {"threadId": th, "requestId": rid})
            rec({"request_result": a["method"], "raw": None, "interrupted": True})
            raise
        res = PENDING.pop(rid)[1]
        notify("serverRequest/resolved", {"threadId": th, "requestId": rid})
        rec({"request_result": a["method"], "raw": res, "timed_out": not ev.is_set() and not withdrawn,
             "withdrawn": withdrawn})
        result = (res or {}).get("result") or {}
        if result.get("decision") == "cancel" and a.get("cancel_interrupts", True):
            raise Interrupted()

    def call_tool(self, a):
        rid = STATE["next_req"]
        STATE["next_req"] += 1
        th = STATE["thread"] if not a.get("sub") else "sub-" + STATE["thread"]
        ev = threading.Event()
        PENDING[rid] = [ev, None]
        args = a.get("args") or {}
        it = {"type": "dynamicToolCall", "id": f"exec-{uuid.uuid4().hex[:8]}", "tool": a["tool"], "arguments": args,
              "namespace": None}
        notify("item/started", {"threadId": th, "turnId": self.id, "item": dict(it, status="inProgress")})
        send({"id": rid, "method": "item/tool/call", "params": {"threadId": th, "turnId": self.id, "callId": it["id"],
                                                               "namespace": None, "tool": a["tool"], "arguments": args}})
        end = time.time() + a.get("timeout", 60)
        nt, last = 0, time.time()
        while not ev.is_set() and time.time() < end:
            self.check()
            if a.get("tokens_while_waiting") and nt < a["tokens_while_waiting"] and time.time() - last > a.get("token_interval", 0.2):
                self.tokens(th)
                nt, last = nt + 1, time.time()
            time.sleep(0.02)
        res = PENDING.pop(rid)[1]
        text = None
        if res and "result" in res:
            text = "".join(c.get("text", "") for c in res["result"].get("contentItems") or [])
        rec({"tool_result": a["tool"], "text": text, "raw": res, "timed_out": not ev.is_set()})
        notify("item/completed", {"threadId": th, "turnId": self.id, "item": dict(it, status="completed", success=True)})


def start_turn(actions, compaction=False):
    t = Turn(f"turn-{uuid.uuid4().hex[:8]}", actions, compaction)
    STATE["turn"] = t
    notify("thread/status/changed", {"threadId": STATE["thread"], "status": {"type": "active", "activeFlags": []}})
    notify("turn/started", {"threadId": STATE["thread"], "turn": {"id": t.id, "status": "inProgress"}})
    threading.Thread(target=t.run, daemon=True).start()
    return t


def text_of(params):
    return "".join(x.get("text", "") for x in params.get("input") or [])


def handle(msg):
    m, p, rid = msg.get("method"), msg.get("params") or {}, msg.get("id")
    if m is None:   # 对我们发出的工具调用的回复
        slot = PENDING.get(rid)
        if slot:
            slot[1] = msg
            slot[0].set()
        return
    rec({"method": m, "params": p})

    def ok(result):
        send({"id": rid, "result": result})

    def err(code, message):
        send({"id": rid, "error": {"code": code, "message": message}})

    if m == "initialize":
        sq = os.environ.get("CODEX_SQLITE_HOME")
        if sq:
            os.makedirs(sq, exist_ok=True)
            open(os.path.join(sq, "state_5.sqlite"), "a").close()
        s = load_script()
        if s.get("init_delay"):
            time.sleep(s["init_delay"])
        ok({"userAgent": "fake/0.171.0", "codexHome": os.environ.get("CODEX_HOME", "~/.codex"), "platformOs": "linux"})
    elif m == "initialized":
        pass
    elif m == "thread/start":
        STATE["thread"] = f"thr-{uuid.uuid4().hex[:12]}"
        STATE["cwd"] = p.get("cwd") or STATE["cwd"]
        ok(dict({"thread": {"id": STATE["thread"], "path": "/fake"}, "model": p.get("model") or "fake-model",
                 "modelProvider": "openai", "reasoningEffort": (p.get("config") or {}).get("model_reasoning_effort"),
                 "instructionSources": [], "cwd": p.get("cwd")}, **effective(p)))
        notify("thread/started", {"thread": {"id": STATE["thread"]}})
    elif m == "thread/resume":
        s = load_script()
        if s.get("resume_error"):
            err(-32600, s["resume_error"])
            return
        STATE["thread"] = p["threadId"]
        STATE["cwd"] = p.get("cwd") or STATE["cwd"]
        ok(dict({"thread": {"id": STATE["thread"]}, "model": "fake-model", "modelProvider": "openai"}, **effective(p)))
        notify("thread/goal/cleared", {"threadId": STATE["thread"]})
    elif m == "turn/start":
        t = STATE["turn"]
        if t is not None:   # 进行中的轮次再 turn/start = steer
            t.steers.append(text_of(p))
            ok({"turn": {"id": t.id, "status": "inProgress"}})
            return
        t = Turn(f"turn-{uuid.uuid4().hex[:8]}", next_turn_actions())
        STATE["turn"] = t
        ok({"turn": {"id": t.id, "status": "inProgress"}})
        notify("thread/status/changed", {"threadId": STATE["thread"], "status": {"type": "active", "activeFlags": []}})
        notify("turn/started", {"threadId": STATE["thread"], "turn": {"id": t.id, "status": "inProgress"}})
        threading.Thread(target=t.run, daemon=True).start()
    elif m == "turn/steer":
        t = STATE["turn"]
        if t is None:
            err(-32600, "no active turn to steer")
        elif p.get("expectedTurnId") != t.id:
            err(-32600, f"expected active turn id `{p.get('expectedTurnId')}` but found `{t.id}`")
        else:
            t.steers.append(text_of(p))
            ok({"turnId": t.id})
    elif m == "turn/interrupt":
        t = STATE["turn"]
        if t is None or p.get("turnId") != t.id:
            err(-32600, "no active turn to interrupt")
        else:
            t.interrupted.set()
            ok({})
    elif m == "thread/compact/start":
        ok({})
        start_turn([], compaction=True)
    elif m == "account/rateLimits/read":
        rl = load_script().get("ratelimits")
        if rl:
            ok({"rateLimits": rl})
        else:
            err(-32600, "codex account authentication required to read rate limits")
    else:
        if rid is not None:
            err(-32601, f"fake does not implement {m}")


def main():
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except ValueError:
            continue
        handle(msg)
    os._exit(0)


main()
