#!/usr/bin/env python3
"""codex_drive.py —— 每个任务一个的 Codex 驱动（只用 Python 标准库，兼容 3.9，macOS / Linux 通用）。

用法（通常由 codexctl 脱离启动，自成一个会话 / 进程组）：
  codex_drive.py <task_dir> [--resume] [--model M] [--effort E] [--plan-only]
                 [--sandbox MODE] [--approval POLICY] [--prompt 文本|@文件] [--workdir DIR]

做的事：启动一个 `codex app-server` 子进程（JSON-RPC over stdio），thread/start（注入工作协议 + 四个工具；
沙箱与审批默认沿用用户自己的 Codex 配置，只有 codexctl start 显式给了 --sandbox / --approval 才传）或 thread/resume，
然后一轮一轮 turn/start；把事件流写成 run/state.json、run/events.log、run/feed.jsonl、run/raw/；
处理 ask_commander / report_progress / report_done / wait_for_job 四个工具；
Codex 的审批请求（命令 / 改文件 / 额外权限 / MCP 表单）扣住、写进 feed，只等用户用 `codexctl approve` 决定（绝不自动批）；
Codex 官方提问 item/tool/requestUserInput 当作提问（Q 编号），用 codexctl answer 回答；
监听 run/ctl/ 控制收件箱（steer / queue / interrupt / stop）；分类错误、退避重试、熔断。

退出码：0=done，2=blocked（等回答超过 policy driver.max_answer_wait_hours），3=failed（含熔断、额度用完），
130=stopped，4=同一任务已有驱动在运行，1=驱动自身错误。
"""
import argparse
import datetime as _dt
import fcntl
import glob
import json
import os
import queue
import re
import shlex
import shutil
import signal
import subprocess
import sys
import threading
import time
import traceback

HERE = os.path.dirname(os.path.realpath(__file__))
sys.path.insert(0, HERE)
import common as C  # noqa: E402

def _read_version():
    try:
        with open(os.path.join(HERE, "VERSION"), encoding="utf-8") as f:
            return f.read().strip() or "0"
    except OSError:
        return "0"


VERSION = _read_version()   # clientInfo 里的版本号（clientInfo.name 如实写 codexd）


def find_codex_bin():
    """环境变量 CODEXD_CODEX_BIN（测试指向假 app-server）> PATH 里的 codex > 常见安装位置。"""
    v = os.environ.get("CODEXD_CODEX_BIN")
    if v:
        return v
    w = shutil.which("codex")
    if w:
        return w
    for c in ("~/.local/bin/codex", "/opt/homebrew/bin/codex", "/usr/local/bin/codex", "~/.npm-global/bin/codex"):
        c = os.path.expanduser(c)
        if os.access(c, os.X_OK):
            return c
    return "codex"


CODEX_BIN = find_codex_bin()
DETACH = os.path.join(HERE, "codexd-detach")
SANDBOX_MODES = ("read-only", "workspace-write", "danger-full-access")
APPROVAL_POLICIES = ("untrusted", "on-request", "never")
APPROVALS_REVIEWERS = ("user", "auto_review")   # thread/start 的 approvalsReviewer（0.163 / 0.171 稳定字段）
# Codex 发来的审批请求（0.163 与 0.171 的 v2 协议同名）
APPROVAL_METHODS = ("item/commandExecution/requestApproval", "item/fileChange/requestApproval",
                    "item/permissions/requestApproval", "mcpServer/elicitation/request")
USER_INPUT_METHOD = "item/tool/requestUserInput"
DECISIONS_ALL = ("accept", "acceptForSession", "decline", "cancel")
OPT_OUT = ["item/agentMessage/delta", "item/reasoning/summaryTextDelta", "item/reasoning/textDelta",
           "item/commandExecution/outputDelta", "turn/moderationMetadata", "remoteControl/status/changed",
           "item/reasoning/summaryPartAdded", "item/fileChange/outputDelta", "item/plan/delta"]
DELTA_METHODS = ("item/agentMessage/delta", "item/reasoning/summaryTextDelta", "item/reasoning/textDelta",
                 "item/reasoning/summaryPartAdded")
DEFER = object()
_UNSET = object()
FEED_DEFAULTS = {"reasoning_summary": "", "stream_deltas": False, "max_output_chars": 3000,
                 "max_text_chars": 20000, "max_input_chars": 6000}
SUMMARY_VALUES = ("auto", "concise", "detailed", "none")
TOOL_SHORT = {"ask_commander": "ask", "report_progress": "progress", "report_done": "done", "wait_for_job": "wait"}
# events.log 的类型 → feed.jsonl 的 kind（None = 不镜像，因为已有更详细的专门记录；没列出的记为 info）
LOG_TO_FEED = {"turn_start": None, "turn_end": None, "question": None, "answer": None, "report_done": None,
               "waiting_job": None, "cmd_fail": None, "error": None, "usage_limit": None, "steer": None,
               "start": None, "resume": None, "done": None, "failed": None, "subagent": None,
               "retry": "retry", "codex_retry": "retry", "circuit_open": "circuit_open", "server_lost": "error",
               "crashed": "error", "stop": "stop", "interrupt": "interrupt", "exit": "exit", "warn": "warn",
               "queue": "deliver", "compaction": "compaction", "signal": "warn", "ctl_stale": "warn",
               "approval": None, "auto_review": None}
DRIVER_DEFAULTS = {"ask_hold_minutes": 30, "ask_hold_max_samples": 3, "max_answer_wait_hours": 0,
                   "job_poll_sec": 5, "slurm_poll_sec": 60, "job_overdue_factor": 3, "heartbeat_sec": 30,
                   "init_timeout_sec": 300}
TRANSIENT_INFO = {"rateLimitExceeded", "serverOverloaded", "internalServerError", "httpConnectionFailed",
                  "responseStreamConnectionFailed", "responseStreamDisconnected", "responseTooManyFailedAttempts",
                  "flexUnavailable", "policyCapacityUnavailable"}
POLICY_INFO = {"cyberPolicy", "bioPolicy", "misalignmentPolicyViolation", "tooManyDenials", "inferenceHookDenied"}
PROVIDER_MISMATCH = "Cannot change this thread's model provider"
# 用户本人的插话/排队（codexctl steer|queue --by 用户 写 ctl/steer-<时间>-user.md、queue-<时间>-user.md）。
# 不带 -user 的控制文件（含旧文件）一律视为指挥者的话。
USER_CTL_SUFFIX = "-user.md"
USER_STEER_PREFIX = "[用户插话] "
USER_QUEUE_PREFIX = "[用户排队消息] "


def is_user_ctl(name):
    return name.endswith(USER_CTL_SUFFIX)


USER_BY = "用户"
USER_INTERRUPT_MARK = "[用户]"   # codexctl interrupt --by 用户 写在 ctl/interrupt 第一行


def is_user_by(by):
    return (by or "").strip() == USER_BY


# ======================================================================= JSON-RPC 客户端
class RpcError(Exception):
    def __init__(self, error):
        self.error = error if isinstance(error, dict) else {"message": str(error)}
        self.code = self.error.get("code")
        super().__init__(f"{self.code}: {self.error.get('message')}")


_PRCTL = None
if sys.platform.startswith("linux"):
    try:   # 在父进程里（模块加载时）就解析好 prctl；fork 之后的 preexec 里不能 import/dlopen（多线程进程可能死锁）
        import ctypes as _ctypes
        _PRCTL = _ctypes.CDLL("libc.so.6", use_errno=True).prctl
    except Exception:
        _PRCTL = None
_SIGTERM_NUM = int(signal.SIGTERM)


def _pdeathsig():
    """只在 Linux：子进程在驱动死掉时收到 SIGTERM（驱动被 SIGKILL 也不留孤儿 app-server）。
    macOS 没有 prctl，靠 app-server 在 stdin 关闭（驱动退出时管道关闭）后自行退出。"""
    if _PRCTL is not None:
        try:
            _PRCTL(1, _SIGTERM_NUM)
        except Exception:
            pass


class AppServer:
    def __init__(self, argv, env, cwd, raw_log, stderr_log):
        self.argv, self.env, self.cwd = argv, env, cwd
        self.raw_log_path, self.stderr_log_path = raw_log, stderr_log
        self.proc = None
        self._next_id = 1
        self._lock = threading.Lock()
        self._pending = {}
        self.notifications = queue.Queue()
        self.on_request = None
        self._raw = None
        self.closed = threading.Event()
        self.opt_out = list(OPT_OUT)
        self.no_raw = set()     # 不写进 raw/ 的通知（开启逐字增量时的 delta，避免 raw 暴涨）
        self.pre_notify = None  # 在读线程里同步处理的通知钩子（保证先于随后到达的服务端请求）

    def start(self):
        os.makedirs(os.path.dirname(self.raw_log_path), exist_ok=True)
        self._raw = open(self.raw_log_path, "a", buffering=1, encoding="utf-8")
        err = open(self.stderr_log_path, "ab")
        self.proc = subprocess.Popen(self.argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=err,
                                     env=self.env, cwd=self.cwd, start_new_session=True, bufsize=0,
                                     preexec_fn=_pdeathsig if _PRCTL is not None else None)
        err.close()
        threading.Thread(target=self._reader, daemon=True).start()
        return self.proc.pid

    def initialize(self, timeout):
        r = self.request("initialize", {"clientInfo": {"name": "codexd", "version": VERSION},
                                        "capabilities": {"experimentalApi": True,
                                                         "optOutNotificationMethods": self.opt_out}}, timeout=timeout)
        self.notify("initialized")
        return r

    def stop(self, grace=5):
        if not self.proc:
            return None
        try:
            self.proc.stdin.close()
        except Exception:
            pass
        try:
            return self.proc.wait(timeout=grace)
        except subprocess.TimeoutExpired:
            pass
        for sig in (signal.SIGTERM, signal.SIGKILL):
            try:
                os.killpg(self.proc.pid, sig)
            except (ProcessLookupError, PermissionError):
                break
            try:
                return self.proc.wait(timeout=3)
            except subprocess.TimeoutExpired:
                continue
        return self.proc.poll()

    def alive(self):
        return self.proc is not None and self.proc.poll() is None and not self.closed.is_set()

    def _log(self, d, msg):
        if self._raw:
            try:
                self._raw.write(json.dumps({"t": round(time.time(), 3), "d": d, "m": msg}, ensure_ascii=False) + "\n")
            except Exception:
                pass

    def _send(self, msg):
        line = (json.dumps(msg, ensure_ascii=False) + "\n").encode()
        with self._lock:
            self._log(">", msg)
            try:
                self.proc.stdin.write(line)
            except (BrokenPipeError, OSError, ValueError) as e:
                raise ConnectionError(f"app-server stdin closed: {e}")

    def _reader(self):
        try:
            for raw in self.proc.stdout:
                try:
                    msg = json.loads(raw)
                except ValueError:
                    self._log("!", raw.decode(errors="replace"))
                    continue
                if not isinstance(msg, dict):
                    continue
                if not (self.no_raw and msg.get("method") in self.no_raw):
                    self._log("<", msg)
                if "method" in msg and "id" in msg:
                    threading.Thread(target=self._handle_request, args=(msg,), daemon=True).start()
                elif "method" in msg:
                    if self.pre_notify is not None:
                        try:
                            self.pre_notify(msg)
                        except Exception as e:
                            self._log("!", f"pre_notify error {e!r}")
                    self.notifications.put(msg)
                else:
                    with self._lock:
                        slot = self._pending.get(msg.get("id"))
                    if slot:
                        slot[1] = msg
                        slot[0].set()
        except Exception as e:
            self._log("!", f"reader error {e!r}")
        self.closed.set()
        self.notifications.put({"method": "__closed__"})
        with self._lock:
            for slot in self._pending.values():
                slot[0].set()

    def _handle_request(self, msg):
        try:
            if self.on_request is None:
                raise RpcError({"code": -32601, "message": f"unhandled {msg['method']}"})
            result = self.on_request(msg)
            if result is DEFER:
                return
            self._send({"id": msg["id"], "result": result})
        except RpcError as e:
            try:
                self._send({"id": msg["id"], "error": e.error})
            except ConnectionError:
                pass
        except ConnectionError:
            pass
        except Exception as e:
            self._log("!", f"request handler error {e!r}")
            try:
                self._send({"id": msg["id"], "error": {"code": -32603, "message": f"driver error: {e}"}})
            except ConnectionError:
                pass

    def request(self, method, params=None, timeout=120):
        if self.closed.is_set():
            raise ConnectionError(f"{method}: app-server closed")
        with self._lock:
            rid = self._next_id
            self._next_id += 1
            slot = self._pending[rid] = [threading.Event(), None]
        msg = {"id": rid, "method": method}
        if params is not None:
            msg["params"] = params
        self._send(msg)
        ok = slot[0].wait(timeout)
        with self._lock:
            self._pending.pop(rid, None)
        if not ok:
            raise TimeoutError(f"{method}: no response in {timeout}s")
        if slot[1] is None:
            raise ConnectionError(f"{method}: app-server closed")
        if "error" in slot[1]:
            raise RpcError(slot[1]["error"])
        return slot[1].get("result")

    def notify(self, method, params=None):
        msg = {"method": method}
        if params is not None:
            msg["params"] = params
        self._send(msg)


def text_input(s):
    return [{"type": "text", "text": s, "text_elements": []}]


def tool_result(text, success=True):
    return {"contentItems": [{"type": "inputText", "text": text}], "success": success}


# ======================================================================= 工具定义
def _fn(name, desc, props, required):
    return {"type": "function", "name": name, "description": desc,
            "inputSchema": {"type": "object", "properties": props, "required": list(required),
                            "additionalProperties": False}}


QUESTION_SCHEMA = {"type": "object", "properties": {
    "question": {"type": "string"},
    "options": {"type": "array", "items": {"type": "string"}},
    "recommend": {"type": ["string", "null"], "description": "推荐的选项；给不出写 null"},
    "why": {"type": "string"},
    "impact": {"type": "string", "description": "选错的影响"}}, "required": ["question"]}


def make_tools(slurm):
    """四个动态工具。没有 Slurm 时 wait_for_job 只接受 kind=pid。规则只写在工作协议里，这里不重复（每次调用都要带上）。"""
    kinds = ["pid", "slurm"] if slurm else ["pid"]
    return [
        _fn("ask_commander",
            "向指挥者提问。blocking=true 等回答（在 exec 单元里调用就单独放一个单元，首行写 "
            "// @exec: {\"yield_time_ms\": 3600000}）；blocking=false 立即返回，答案稍后以“[指挥者答复 Q<n>]”送达。",
            {"questions": {"type": "array", "items": QUESTION_SCHEMA, "minItems": 1},
             "blocking": {"type": "boolean"}}, ["questions", "blocking"]),
        _fn("report_progress", "报一句进度（只在关键节点，不唤醒任何人）。",
            {"step": {"type": "string"}, "note": {"type": "string"}}, ["step", "note"]),
        _fn("report_done", "本轮交付时调用一次（规则见工作协议）。",
            {"outcome": {"type": "string", "enum": ["succeeded", "failed"]},
             "summary": {"type": "string"},
             "files_modified": {"type": "array", "items": {"type": "string"}},
             "report": {"type": "string", "description": "完整汇报（markdown）"}},
            ["outcome", "summary", "files_modified", "report"]),
        _fn("wait_for_job", "把已脱离启动的长作业交给驱动等待，调用后立即结束本轮；结束后驱动发来状态和日志末尾。",
            {"kind": {"type": "string", "enum": kinds},
             "id": {"type": "string", "description": "进程号" + ("或 Slurm 作业号" if slurm else "")},
             "log_path": {"type": "string"},
             "expected_minutes": {"type": "number"},
             "done_hint": {"type": "string", "description": "成功时日志里会出现的内容"}}, ["kind", "id", "log_path"]),
    ]


TOOLS = make_tools(True)   # 兼容旧引用（测试）；驱动实际按 C.slurm_available() 生成


# ======================================================================= 错误分类
def classify(err):
    err = err if isinstance(err, dict) else {"message": str(err or "")}
    info = err.get("codexErrorInfo")
    key = info if isinstance(info, str) else (next(iter(info)) if isinstance(info, dict) and info else None)
    msg = str(err.get("message") or "")
    if PROVIDER_MISMATCH in msg:
        return "bad_request"
    if key in ("usageLimitExceeded", "sessionBudgetExceeded") or re.search(r"(?i)hit your usage limit", msg):
        return "usage_limit"
    if key in TRANSIENT_INFO or re.search(r"(?i)concurrency limit", msg):
        return "transient"
    if key == "contextWindowExceeded":
        return "context_window"
    if key == "unauthorized":
        return "auth"
    if key in ("badRequest", "modelNotFound"):
        return "bad_request"
    if key in POLICY_INFO:
        return "policy"
    if key is None and re.search(r"(?i)timed? ?out|connection (reset|refused|closed)|stream disconnected|"
                                 r"overloaded|\b50[234]\b|\b429\b|temporarily unavailable", msg):
        return "transient"
    return "other"


def _ord_strip(s):
    return re.sub(r"(\d+)(st|nd|rd|th)\b", r"\1", s)


def parse_reset_from_message(msg, now=None):
    """从额度错误原文解析恢复时间，返回带时区 ISO8601 或 None。"""
    msg = str(msg or "")
    now = now or _dt.datetime.now().astimezone()
    m = re.search(r"try again at (.+?(?:AM|PM|am|pm))", msg) or re.search(r"try again at ([^.]+)", msg)
    if m:
        s = " ".join(_ord_strip(m.group(1)).replace(",", ", ").split())
        for fmt in ("%b %d, %Y %I:%M %p", "%B %d, %Y %I:%M %p", "%b %d, %Y %H:%M", "%Y-%m-%d %H:%M", "%b %d %I:%M %p"):
            try:
                d = _dt.datetime.strptime(s, fmt)
                if d.year == 1900:
                    d = d.replace(year=now.year)
                return d.astimezone().isoformat(timespec="seconds")
            except ValueError:
                continue
    m = re.search(r"try again in (\d+(?:\.\d+)?)\s*(second|minute|hour|day)s?", msg, re.I)
    if m:
        mult = {"second": 1, "minute": 60, "hour": 3600, "day": 86400}[m.group(2).lower()]
        return (now + _dt.timedelta(seconds=float(m.group(1)) * mult)).isoformat(timespec="seconds")
    return None


def reset_from_ratelimits(rl):
    """account/rateLimits/read 或 account/rateLimits/updated 的 rateLimits → 最晚的已满窗口 resetsAt。"""
    if not isinstance(rl, dict):
        return None
    cands, full = [], []
    for k in ("primary", "secondary"):
        w = rl.get(k)
        if isinstance(w, dict) and w.get("resetsAt"):
            cands.append(w["resetsAt"])
            if (w.get("usedPercent") or 0) >= 100:
                full.append(w["resetsAt"])
    pick = full or cands
    if not pick:
        return None
    try:
        return _dt.datetime.fromtimestamp(float(max(pick))).astimezone().isoformat(timespec="seconds")
    except (TypeError, ValueError, OverflowError):
        return None


# ======================================================================= 驱动
class Stop(Exception):
    pass


def now():
    return time.time()


def clip1(s, n=200):
    s = " ".join(str(s or "").split())
    return s if len(s) <= n else s[:n - 1] + "…"


def effective_settings(r):
    """thread/start、thread/resume 响应里实际生效的沙箱 / 审批策略 / 审批审查者（原样字符串，没有的不写）。
    sandbox 是对象时取 type（如 readOnly），另记 networkAccess；approvalPolicy 是对象（granular）时存紧凑 JSON。"""
    out = {}
    if not isinstance(r, dict):
        return out
    sb = r.get("sandbox")
    if isinstance(sb, dict):
        if isinstance(sb.get("type"), str) and sb["type"]:
            out["effective_sandbox"] = sb["type"]
        if isinstance(sb.get("networkAccess"), bool):
            out["effective_network_access"] = sb["networkAccess"]
    elif isinstance(sb, str) and sb:
        out["effective_sandbox"] = sb
    ap = r.get("approvalPolicy")
    if isinstance(ap, str) and ap:
        out["effective_approval_policy"] = ap
    elif isinstance(ap, (dict, list)) and ap:
        out["effective_approval_policy"] = json.dumps(ap, ensure_ascii=False, separators=(",", ":"), sort_keys=True)
    rv = r.get("approvalsReviewer")
    if isinstance(rv, str) and rv:
        out["effective_approvals_reviewer"] = rv
    return out


EFFECTIVE_KEYS = ("effective_sandbox", "effective_network_access", "effective_approval_policy",
                  "effective_approvals_reviewer")
REPORT_MAX_CHARS = 200000
REPORT_PROTOCOL = 2   # 2 = report_done 带 report 正文、驱动写汇报文件；没有（旧会话）= Codex 自己写文件
AUTO_REVIEW_METHODS = ("item/autoApprovalReview/started", "item/autoApprovalReview/completed")
AUTO_REVIEW_STATUS = {"inProgress": "自动审查中", "approved": "自动审查已批准", "denied": "自动审查已拒绝",
                      "timedOut": "自动审查超时", "aborted": "自动审查已中止"}
_SHELL_WRAP = re.compile(r"^(?:\S*/)?(?:ba|z|da|k)?sh\s+-l?c\s+(.+)$", re.S)


def _unwrap_shell(cmd):
    """「/bin/zsh -lc "…"」→ 里面的命令（只用于一行摘要，extra.command 保留原样）。"""
    m = _SHELL_WRAP.match(cmd.strip())
    if not m:
        return cmd
    inner = m.group(1).strip()
    if len(inner) >= 2 and inner[0] == inner[-1] and inner[0] in "'\"":
        inner = inner[1:-1]
    return inner or cmd


def _short_path(path, cwd):
    path = str(path or "")
    if cwd and os.path.isabs(path):
        try:
            rel = os.path.relpath(path, cwd)
            if not rel.startswith(".."):
                return rel
        except ValueError:
            pass
    return path


def auto_review_record(p, file_item=None):
    """item/autoApprovalReview/started|completed（[UNSTABLE]，0.163 / 0.171 同形）→ (一行摘要, feed extra)。
    Codex 自带的自动审查（approvals_reviewer = auto_review）直接批准 / 拒绝越权操作，驱动收不到 requestApproval，
    只能从这两条通知里看到。file_item：targetItemId 对应的 fileChange 条目（有的话补上改动种类）。"""
    review = p.get("review") if isinstance(p.get("review"), dict) else {}
    act = p.get("action") if isinstance(p.get("action"), dict) else {}
    status = review.get("status") or ("inProgress" if not p.get("completedAtMs") else "unknown")
    at = act.get("type")
    ex = {"status": status}
    what = ""
    cwd = act.get("cwd") if isinstance(act.get("cwd"), str) else None
    if at == "command":
        cmd = str(act.get("command") or "")
        ex["command"] = cmd
        what = f"运行 {clip1(_unwrap_shell(cmd), 120)}" if cmd else "运行命令"
    elif at == "execve":
        argv = [str(x) for x in (act.get("argv") or [])]
        cmd = shlex.join(argv) if argv else str(act.get("program") or "")
        ex["command"] = cmd
        what = f"运行 {clip1(cmd, 120)}" if cmd else "运行程序"
    elif at == "writeStdin":
        ex["process_id"] = act.get("processId")
        what = "向正在运行的命令输入内容"
    elif at == "applyPatch":
        kinds = {}
        for c in (file_item or {}).get("changes") or []:
            k = c.get("kind")
            kinds[str(c.get("path"))] = k.get("type") if isinstance(k, dict) else k
        files = [str(f) for f in (act.get("files") or [])]
        ex["changes"] = [dict({"path": f}, **({"kind": kinds[f]} if kinds.get(f) else {})) for f in files]
        names = "、".join(_short_path(f, cwd) for f in files[:3]) + (f" 等 {len(files)} 个文件" if len(files) > 3 else "")
        what = f"写入 {names}" if files else "修改文件"
    elif at == "networkAccess":
        tgt = act.get("target") or ":".join(str(x) for x in (act.get("host"), act.get("port")) if x not in (None, ""))
        ex["target"] = tgt
        ex["protocol"] = act.get("protocol")
        what = f"访问网络 {tgt}" if tgt else "访问网络"
    elif at == "mcpToolCall":
        tool = "/".join(str(x) for x in (act.get("server"), act.get("toolName")) if x)
        ex["tool"] = tool
        what = f"调用 MCP 工具 {act.get('toolTitle') or tool}".rstrip()
    elif at == "requestPermissions":
        ex["permissions"] = act.get("permissions")
        ex["reason"] = act.get("reason")
        what = "申请权限" + (f"（{clip1(act.get('reason'), 80)}）" if act.get("reason") else "")
    elif at:
        what = str(at)
    if at:
        ex["action_type"] = at
    ex["cwd"] = cwd
    ex["rationale"] = review.get("rationale")
    ex["risk"] = review.get("riskLevel")
    ex["user_authorization"] = review.get("userAuthorization")
    ex["review_id"] = p.get("reviewId")
    ex["item_id"] = p.get("targetItemId")
    ex["thread_id"] = p.get("threadId")
    ex["decision_source"] = p.get("decisionSource")
    ex = {k: v for k, v in ex.items() if v not in (None, "", [], {})}
    head = AUTO_REVIEW_STATUS.get(status, f"自动审查（{status}）")
    return (f"{head}：{what}" if what else head), ex


class Driver:
    def __init__(self, a):
        self.a = a
        self.td = os.path.realpath(a.task_dir)
        self.run = C.run_dir(self.td)
        self.task_id = os.path.basename(self.td)
        self.lock = threading.RLock()
        self.srv = None
        self.thread_id = None
        self.turn_id = None
        self.turn_gen = 0
        self.exit_code = None
        self.stop_reason = None
        self.stop_requested = False
        self.interrupt_requested = False
        self.interrupt_source = None
        self.turn_flags = {}
        self.retry_at = None
        self.retry_reason = None
        self.need_server_restart = False
        self.lost_during_turn = False
        self.compacting = False
        self.compacted_once = False
        self.held_qids = set()
        self.hold_counts = {}       # threadId -> tokenUsage 通知次数（扣住期间判断模型是否在反复采样）
        self.pending_calls = {}     # request id -> {tool, callId, threadId, turn_gen}
        self.steer_as_queue = set()
        self.last_ratelimits = None
        self.dirty = False
        self.last_write = 0
        self.idle_since = None
        self.job_next_poll = 0
        self.notes_for_next_turn = []
        self.sig_ext = None         # 收到的外部终止信号名（SIGTERM/SIGINT）；在 periodic 里区分"指挥者 stop"与"被外部终止"
        self.answer_steer_failed_gen = None   # 答复插话失败的轮次（本轮不再重试，改为下一轮送达）
        self.job_unknown = 0        # 等作业时连续"无法判断"的次数
        self.st = {}
        self.policy = {}
        self._feed_warned = False
        self._last_status = None
        self.delta_path = None
        self.approvals = {}         # aid -> {rid, method, thread_id, turn_id, item_id, decisions, gen, state}
        self.file_items = {}        # fileChange 的 itemId -> item（审批请求本身不带改动内容，从 item/started 缓存）
        self.slurm = False
        self.env = None
        self.resolved_requests = set()   # 收到 serverRequest/resolved 的请求 id（字符串）
        self.secrets = set()             # 保密问题（requestUserInput isSecret）的答案：写 feed 时遮住

    # ------------------------------------------------------------------ 状态
    def save(self, **kw):
        with self.lock:
            self.st.update(kw)
            self.st["heartbeat_at"] = C.now_iso()
            if self.st.get("pending_approvals") and self.st.get("status") in ("running", "waiting_answer", "waiting_job"):
                self.st["status"] = "waiting_approval"
            disk = None
            try:
                disk = C.read_state(self.td, missing_ok=True)
            except C.CtlError:
                disk = None
            if isinstance(disk, dict):   # 保留 codexctl 等写入、驱动不认识的字段
                for k, v in disk.items():
                    if k not in self.st:
                        self.st[k] = v
            C.write_state(self.td, self.st)
            self.dirty = False
            self.last_write = now()
            s = self.st.get("status")
            if s != self._last_status:
                prev, self._last_status = self._last_status, s
                self.feed("driver", "state_change", f"{prev or '—'} → {s}",
                          **{"from": prev, "to": s, "current": self.st.get("current")})

    def touch(self, **kw):
        """内存更新，最多 5 秒落盘一次。"""
        with self.lock:
            self.st.update(kw)
            self.dirty = True

    def log(self, kind, text, **feed_extra):
        try:
            C.append_events_log(self.td, kind, text)
        except Exception:
            pass
        fk = LOG_TO_FEED.get(kind, "info")
        if fk:
            self.feed("driver", fk, text, log_kind=kind, **feed_extra)

    # ------------------------------------------------------------------ 可视化时间线 run/feed.jsonl
    def fpol(self, k):
        return (self.policy.get("feed") or {}).get(k, FEED_DEFAULTS[k])

    def feed(self, actor, kind, text="", turn_id=_UNSET, thread_id=None, _extra=None, **extra):
        """写一条 feed 记录；任何错误都不能影响驱动本身。_extra：与参数名冲突的 extra 键（如 thread_id）。"""
        if _extra:
            extra = dict(_extra, **extra)
        if self.secrets and text:
            for sv in self.secrets:
                text = str(text).replace(sv, "（保密）")
        try:
            C.feed_append(self.td, actor, kind, text, task=self.task_id, round=self.st.get("round"),
                          turn_id=self.turn_id if turn_id is _UNSET else turn_id,
                          thread_id=thread_id or self.thread_id, extra=extra)
        except Exception as e:
            if not self._feed_warned:
                self._feed_warned = True
                try:
                    C.append_events_log(self.td, "warn", f"写 feed.jsonl 失败（之后不再提示）：{e!r}")
                except Exception:
                    pass

    def clip_feed(self, text, key):
        return C.clip_text(text, int(self.fpol(key)))

    def summary_setting(self):
        """policy [feed] reasoning_summary 显式设置时才在 turn/start 传 summary；空 = 沿用用户自己的 Codex 配置。"""
        v = str(self.fpol("reasoning_summary") or "").strip().lower()
        return v if v in SUMMARY_VALUES else None

    def on_delta(self, m, p):
        if not self.delta_path:
            return
        th = p.get("threadId")
        rec = {"v": C.FEED_VERSION, "ts": C.now_iso_ms(), "task": self.task_id, "round": self.st.get("round"),
               "turn_id": p.get("turnId"), "thread_id": th,
               "actor": "codex_subagent" if (th and self.thread_id and th != self.thread_id) else "codex",
               "kind": "agent_message_delta" if m == "item/agentMessage/delta" else "reasoning_delta",
               "item_id": p.get("itemId"), "text": p.get("delta") or ""}
        try:
            with open(self.delta_path, "a", encoding="utf-8") as f:
                f.write(json.dumps(rec, ensure_ascii=False) + "\n")
        except Exception:
            pass

    def feed_item(self, m, p, sub):
        it = p.get("item") or {}
        t = it.get("type")
        actor = "codex_subagent" if sub else "codex"
        kw = {"turn_id": p.get("turnId"), "thread_id": p.get("threadId"), "item_id": it.get("id")}
        if m == "item/started":
            if t == "commandExecution":
                self.feed(actor, "command_start", it.get("command") or "", cwd=it.get("cwd"), **kw)
            return
        if t == "agentMessage":
            txt = it.get("text") or ""
            if txt.strip():
                body, n, cut = self.clip_feed(txt, "max_text_chars")
                self.feed(actor, "agent_message", body, phase=it.get("phase"), chars=n, truncated=cut, **kw)
        elif t == "reasoning":
            summ = [x.get("text") if isinstance(x, dict) else x for x in (it.get("summary") or [])]
            summ = [str(x) for x in summ if x]
            cont = [x.get("text") if isinstance(x, dict) else x for x in (it.get("content") or [])]
            cont = [str(x) for x in cont if x]
            if summ or cont:
                body, n, cut = self.clip_feed("\n\n".join(summ) if summ else "\n".join(cont), "max_text_chars")
                self.feed(actor, "reasoning", body, source="summary" if summ else "content",
                          summary_parts=len(summ), content_parts=len(cont), truncated=cut, **kw)
        elif t == "commandExecution":
            out = it.get("aggregatedOutput") or ""
            body, n, cut = self.clip_feed(out, "max_output_chars")
            self.feed(actor, "command_end", body, command=clip1(it.get("command"), 500), exit_code=it.get("exitCode"),
                      status=it.get("status"), duration_ms=it.get("durationMs"), output_chars=n, truncated=cut, **kw)
        elif t == "fileChange":
            ch, diffs = [], []
            for c in it.get("changes") or []:
                k = c.get("kind")
                ch.append({"path": c.get("path"), "kind": k.get("type") if isinstance(k, dict) else k})
                if c.get("diff"):
                    diffs.append(str(c["diff"]))
            diff, n, cut = self.clip_feed("\n".join(diffs), "max_output_chars")
            self.feed(actor, "file_change", "\n".join(f"{c['kind']} {c['path']}" for c in ch), changes=ch,
                      diff=diff, diff_chars=n, truncated=cut, status=it.get("status"), **kw)
        elif t == "subAgentActivity":
            self.feed(actor, "subagent", f"子代理 {it.get('agentPath') or it.get('agentThreadId')} {it.get('kind') or ''}"
                                         f"（{it.get('model')} {it.get('reasoningEffort')}）",
                      activity=it.get("kind"), agent_thread_id=it.get("agentThreadId"), agent_path=it.get("agentPath"),
                      model=it.get("model"), effort=it.get("reasoningEffort"), **kw)
        elif t == "collabAgentToolCall":
            prompt, n, cut = self.clip_feed(it.get("prompt") or "", "max_text_chars")
            self.feed(actor, "subagent", f"{it.get('tool')} {', '.join(it.get('receiverThreadIds') or [])}"
                                         + (f"\n{prompt}" if prompt else ""),
                      tool=it.get("tool"), receiver_thread_ids=it.get("receiverThreadIds") or [],
                      model=it.get("model"), effort=it.get("reasoningEffort"), status=it.get("status"), **kw)
        elif t in ("dynamicToolCall", "userMessage", "contextCompaction"):
            return   # 分别由 tool_call / turn_start·deliver / compaction 记录覆盖
        else:
            self.feed(actor, "item", clip1(json.dumps(it, ensure_ascii=False), 500), type=t, **kw)

    def event(self, etype, summary, **extra):
        try:
            C.append_event(self.td, etype, summary, task_id=self.task_id, round=self.st.get("round"), **extra)
        except Exception as e:
            self.log("warn", f"写全局事件失败：{e!r}")

    def pol(self, k):
        d = self.policy.get("driver") or {}
        return d.get(k, DRIVER_DEFAULTS[k])

    # ------------------------------------------------------------------ 启动
    def setup(self):
        a = self.a
        for sub in ("raw", "questions", "answers", os.path.join("ctl", "done")):
            os.makedirs(os.path.join(self.run, sub), exist_ok=True)
        self._lockf = open(os.path.join(self.run, ".driver.lock"), "a")
        for i in range(20):   # codexctl 探测存活时会瞬间拿一下共享锁：短暂重试，避免误判"已有驱动"
            try:
                fcntl.flock(self._lockf, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except OSError:
                if i == 19:
                    print("同一任务已有驱动在运行（run/.driver.lock 被占用）", file=sys.stderr)
                    sys.exit(4)
                time.sleep(0.1)
        try:
            self.st = C.read_state(self.td, missing_ok=True) or {}
        except C.CtlError as e:
            bad = os.path.join(self.run, f"state.corrupt.{int(now())}.json")
            shutil.copy(os.path.join(self.run, "state.json"), bad)
            self.st = {}
            self.log("warn", f"state.json 损坏，已备份到 {bad} 后重建：{e}")
        self.policy = C.load_policy()
        self.discard_stale_ctl()
        st = self.st
        prev_status = st.get("status")
        hi = C.host_info()
        self.resume = bool(a.resume)
        if self.resume and not st.get("thread_id"):
            raise SystemExit(self.fail_now("bad_request", "state.json 没有 thread_id，无法续接；用 codexctl handoff 开新会话"))
        self.slurm = C.slurm_available()
        self.workdir = os.path.realpath(a.workdir or st.get("workdir") or os.getcwd())
        st.update({
            "task_id": self.task_id, "status": "starting", "driver_pid": os.getpid(),
            "driver_start": C.proc_starttime(os.getpid()), "driver_pgid": os.getpgrp(),
            "driver_host": hi["host"], "driver_boot_id": hi["boot_id"], "driver_slurm_job": hi["slurm_job"],
            "driver_version": VERSION, "workdir": self.workdir,
            "model": a.model or (st.get("model") if self.resume else None),
            "sandbox": a.sandbox or (st.get("sandbox") if self.resume else None),
            "approval_policy": a.approval or (st.get("approval_policy") if self.resume else None),
            "approvals_reviewer": a.approvals_reviewer or (st.get("approvals_reviewer") if self.resume else None),
            "effort": a.effort or (st.get("effort") if self.resume else None),
            "plan_only": bool(a.plan_only) if not self.resume else bool(st.get("plan_only")),
            "round": int(st.get("round") or 0), "last_event_at": C.now_iso(),
            "current": "驱动启动中", "exit_code": None, "turn_id": None,
        })
        st.setdefault("started_at", C.now_iso())
        st.setdefault("consecutive_failures", 0)
        st.setdefault("pending_questions", [])
        st["pending_approvals"] = []
        st.setdefault("delivered_answers", [])
        st.setdefault("subthreads", [])
        st.setdefault("tokens", {})
        st["pending_tool_calls"] = []
        st["supplement_used"] = False
        for k in EFFECTIVE_KEYS:   # 每次开 / 续接会话都以本次响应为准，不沿用上一次驱动的
            st.pop(k, None)
        if not self.resume:
            for k in ("thread_id", "summary", "outcome", "error", "waiting_job", "report_path", "report_protocol"):
                st[k] = None
            st["files_modified"] = []
            st["consecutive_failures"] = 0
            st["subthreads"] = []
            st["tokens"] = {}
        st["prev_status"] = prev_status
        self._last_status = prev_status
        try:
            C.register_task(self.td)
        except Exception:
            pass
        if self.fpol("stream_deltas"):
            self.delta_path = os.path.join(self.run, "feed.delta.jsonl")
        self.feed("driver", "start", f"驱动启动（{'续接原会话' if self.resume else '新会话'}）", turn_id=None,
                  thread_id=st.get("thread_id") if self.resume else None,
                  pid=os.getpid(), host=hi["host"], slurm_job=hi["slurm_job"], resume=self.resume,
                  model=st.get("model"), effort=st.get("effort"), workdir=self.workdir,
                  sandbox=st.get("sandbox"), approval_policy=st.get("approval_policy"),
                  reasoning_summary=self.summary_setting(), stream_deltas=bool(self.delta_path))
        self.save()
        self.expire_stale_approvals()
        self.log("start" if not self.resume else "resume",
                 f"驱动 pid={os.getpid()} host={hi['host']} model={st.get('model') or '（Codex 配置默认）'} "
                 f"effort={st.get('effort')} sandbox={st.get('sandbox') or '（Codex 配置）'} "
                 f"approval={st.get('approval_policy') or '（Codex 配置）'} round={st['round']}")

    def discard_stale_ctl(self):
        """早于本驱动进程启动就存在的 stop/interrupt 是给上一个驱动的（例如驱动已死时投放的），作废归档，
        否则续接后的首轮会被它立刻停掉/打断。codexctl 在 start/resume/handoff 前也会清理，这里是兜底。"""
        t0 = C.proc_start_epoch(os.getpid())
        if t0 is None:
            return
        d = os.path.join(self.run, "ctl")
        for name in ("stop", "interrupt"):
            p = os.path.join(d, name)
            try:
                mt = os.path.getmtime(p)
            except OSError:
                continue
            if mt < t0 - 2:
                dst = os.path.join(d, "done", f"stale-{time.strftime('%Y%m%dT%H%M%S')}-{name}")
                try:
                    os.replace(p, dst)
                except OSError:
                    continue
                self.log("ctl_stale", f"作废残留的 {name} 请求（投放于 {time.strftime('%F %T', time.localtime(mt))}，"
                                      f"早于本驱动启动），已移到 {os.path.relpath(dst, self.run)}")

    def fail_now(self, cls, msg):
        self.st.update({"status": "failed", "error": {"class": cls, "message": msg, "at": C.now_iso()},
                        "current": clip1(msg, 100), "driver_pid": os.getpid(),
                        "driver_start": C.proc_starttime(os.getpid()), "exit_code": 3})
        self.save()
        self.log("failed", msg)
        self.feed("driver", "error", msg, **{"class": cls, "fatal": True})
        self.event("failed", msg, error_class=cls)
        return 3

    def home_key(self):
        base = os.path.join(C.codexd_home(), "homes")
        os.makedirs(base, exist_ok=True)
        for i in range(100):
            key = self.task_id if i == 0 else f"{self.task_id}-{i}"
            d = os.path.join(base, key)
            mark = os.path.join(d, "task_dir.txt")
            if not os.path.exists(d):
                os.makedirs(d)
                C.atomic_write_text(mark, self.td + "\n")
                return d
            try:
                with open(mark) as f:
                    if f.read().strip() == self.td:
                        return d
            except OSError:
                continue
        raise RuntimeError("homes/ 下同名目录过多")

    def prepare_env(self):
        """app-server 的环境：去掉父代理会话变量（CLAUDECODE、CLAUDE_CODE_* 等），加上 policy [env] 和
        CODEXD_TASK_DIR（codexd-detach 据此把后台作业登记到本任务，stop 时一并结束）。
        状态库默认用 Codex 自己的（不设 CODEX_SQLITE_HOME）；只有 CODEX_HOME 在网络盘上时，才给本任务单独一个
        CODEX_SQLITE_HOME 空目录（不复制任何东西）。续接时沿用任务第一次的选择，免得找不到原会话。
        绝不读、写、复制 CODEX_HOME 里的文件。"""
        st = self.st
        extra = dict(self.policy.get("env") or {})
        extra["CODEXD_TASK_DIR"] = self.td
        extra["CODEXD_HOME"] = C.codexd_home()
        pidns = C.pid_namespace()
        if pidns:
            extra["CODEXD_PIDNS"] = pidns   # codexd-detach 据此认出自己在 Codex 的 PID 隔离沙箱里（作业会随命令被杀）
        env = C.clean_env(extra=extra)
        ch = env.get("CODEX_HOME") or C.codex_home()
        if self.resume and "sqlite_home" in st:
            sqlite, why = st.get("sqlite_home"), "沿用任务第一次的选择"
        elif env.get("CODEX_SQLITE_HOME"):
            sqlite, why = None, "环境里已有 CODEX_SQLITE_HOME，沿用"
        else:
            fst = C.fs_type(ch)
            if C.is_network_fs(ch, probe=lambda _p: fst):
                sqlite, why = os.path.join(self.home_key(), "sqlite"), f"CODEX_HOME 在网络盘上（{fst}）"
            else:
                sqlite, why = None, f"CODEX_HOME 在本地盘上（{fst or '类型未知'}），用 Codex 默认状态库"
        if sqlite:
            os.makedirs(sqlite, exist_ok=True)
            env["CODEX_SQLITE_HOME"] = sqlite
        self.env = env
        self.log("env", f"状态库：{sqlite or '默认'}（{why}）；额外环境变量：{', '.join(sorted(extra)) or '无'}")
        self.save(codex_home=ch, sqlite_home=sqlite)

    def start_server(self):
        argv = [CODEX_BIN, "app-server", "-c", "thread_unload_delay_secs=0"]
        # 服务端请求 id 是每个 app-server 进程从 0 起的计数：换了实例，旧实例的「已解决」id 不能再用来判断新请求
        with self.lock:
            self.resolved_requests = set()
            self.srv_gen = getattr(self, "srv_gen", 0) + 1
        stamp = time.strftime("%Y%m%d-%H%M%S")
        raw = os.path.join(self.run, "raw", f"{stamp}-p{os.getpid()}.jsonl")
        for attempt in (1,):
            self.srv = AppServer(argv, self.env, self.workdir, raw, os.path.join(self.run, "appserver.stderr.log"))
            self.srv.on_request = self.on_request
            self.srv.pre_notify = self.pre_notify
            if self.delta_path:
                self.srv.opt_out = [x for x in OPT_OUT if x not in DELTA_METHODS]
                self.srv.no_raw = set(DELTA_METHODS)
            pid = self.srv.start()
            self.save(appserver_pid=pid, appserver_start=C.proc_starttime(pid), status="starting",
                      current="初始化 Codex app-server")
            t0 = now()
            try:
                init = self.srv.initialize(timeout=self.pol("init_timeout_sec"))
                self.log("appserver", f"app-server pid={pid} 初始化 {now() - t0:.1f}s {clip1(init.get('userAgent'), 80)}")
                return
            except (RpcError, ConnectionError, TimeoutError) as e:
                tail = " ".join(C.tail_lines(os.path.join(self.run, "appserver.stderr.log"), 5))
                self.srv.stop(grace=2)
                raise ConnectionError(f"app-server 初始化失败：{e}；stderr：{clip1(tail, 300)}")

    def protocol_text(self):
        return render_protocol(self.task_id, self.td, self.workdir, self.slurm)

    def thread_policy_params(self):
        """只有 codexctl start 显式给了 --sandbox / --approval / --approvals-reviewer 才传；否则沿用用户自己的 Codex 配置。"""
        out = {}
        if self.st.get("sandbox"):
            out["sandbox"] = self.st["sandbox"]
        if self.st.get("approval_policy"):
            out["approvalPolicy"] = self.st["approval_policy"]
        if self.st.get("approvals_reviewer"):
            out["approvalsReviewer"] = self.st["approvals_reviewer"]
        return out

    def open_thread(self):
        st = self.st
        if self.resume:
            params = dict({"threadId": st["thread_id"], "cwd": self.workdir, "excludeTurns": True},
                          **self.thread_policy_params())
            try:
                r = self.srv.request("thread/resume", params, timeout=300)
            except RpcError as e:
                msg = str(e.error.get("message"))
                if PROVIDER_MISMATCH in msg:
                    raise SystemExit(self.fail_now(
                        "bad_request", f"续接被拒（模型提供方变了：{clip1(msg, 160)}）；用 codexctl handoff {self.task_id} 开新会话"))
                raise SystemExit(self.fail_now("other", f"thread/resume 失败：{clip1(msg, 200)}；可用 codexctl handoff 开新会话"))
            self.thread_id = st["thread_id"]
            self.log("thread", f"已续接会话 {self.thread_id}")
        else:
            params = dict({"cwd": self.workdir, "developerInstructions": self.protocol_text(),
                           "dynamicTools": make_tools(self.slurm)}, **self.thread_policy_params())
            if st.get("model"):
                params["model"] = st["model"]
            if st.get("effort"):
                params["config"] = {"model_reasoning_effort": st["effort"]}
            r = self.srv.request("thread/start", params, timeout=300)
            self.thread_id = r["thread"]["id"]
            self.log("thread", f"新会话 {self.thread_id} model={r.get('model')} provider={r.get('modelProvider')} "
                               f"effort={r.get('reasoningEffort')} sources={r.get('instructionSources')}")
        upd = {"thread_id": self.thread_id}
        if not self.resume:
            upd["report_protocol"] = REPORT_PROTOCOL   # 本会话登记的 report_done 带 report 参数
        upd.update(effective_settings(r))
        for k_src, k_dst in (("model", "model"), ("reasoningEffort", "effort"), ("modelProvider", "model_provider")):
            if isinstance(r, dict) and r.get(k_src) and isinstance(r[k_src], str):
                upd[k_dst] = r[k_src]
        self.save(**upd)
        self.log("policy", "实际生效：沙箱 {} · 审批 {} · 审查 {}".format(
            upd.get("effective_sandbox") or "?", upd.get("effective_approval_policy") or "?",
            upd.get("effective_approvals_reviewer") or "?"))

    # ------------------------------------------------------------------ 主流程
    def main(self):
        self.setup()
        bad = C.workdir_problem(self.workdir)
        if bad:
            raise SystemExit(self.fail_now("bad_request", bad))
        self.prepare_env()
        self.start_server()
        self.open_thread()
        first = self.first_input()
        if first:
            self.start_turn(first, "首轮" if not self.resume else "续接")
        else:
            self.enter_idle()
        self.loop()
        return self.exit_code

    def first_input(self):
        a, st = self.a, self.st
        parts = []
        prompt = None
        if a.prompt:
            if a.prompt.startswith("@"):
                with open(a.prompt[1:], encoding="utf-8") as f:
                    prompt = f.read()
            else:
                prompt = a.prompt
        if not self.resume:
            if prompt:
                parts.append(prompt)
            elif st.get("plan_only"):
                parts.append(f"[驱动] 本轮只做计划：读 {self.td}/task.md 和 decisions.md，把执行计划写到 {self.run}/plan.md，"
                             "不改其他文件、不跑重任务；然后按工作协议写汇报并调用 report_done（summary 说明计划要点）。")
            else:
                parts.append(f"[驱动] 按任务卡 {self.td}/task.md 执行（先读 task.md 和 decisions.md）。工作目录 {self.workdir}。"
                             "按工作协议用四个工具联系指挥者；完成后写汇报并调用 report_done。")
            return parts + self.collect_deliverables(idle=True)
        # 续接
        job = st.get("waiting_job")
        if job and self.job_alive(job) is False:
            parts.append(self.job_message(job))
            self.save(waiting_job=None)
            job = None
        dl = self.collect_deliverables(idle=True)
        if prompt:
            parts.append(prompt)
        if job:
            if prompt or dl:
                parts.append(f"[驱动] 你之前交给驱动等待的作业（{job.get('kind')} {job.get('id')}）仍在运行，驱动继续等待；"
                             "做完其他事后结束本轮即可，不要轮询它。")
            else:
                return []
        parts += dl
        ub = self.unanswered_blocking()
        if not parts:
            if ub:
                return []
            parts.append("[驱动] 会话已续接（驱动重启过）。先核对磁盘实际状态、progress.log 和 decisions.md 最新条目，"
                         "从断点继续，不重做已完成的步骤；完成后写汇报并调用 report_done。")
        elif ub:
            parts.append(f"[驱动] 注意：你之前的阻塞提问 {', '.join(ub)} 仍在等指挥者答复。不要重复提问，不要做依赖它的部分；"
                         f"答案到达时会以“[指挥者答复 {ub[0]}]”开头送达。")
        return parts

    def loop(self):
        while self.exit_code is None:
            try:
                msg = self.srv.notifications.get(timeout=0.5)
            except queue.Empty:
                msg = None
            try:
                if msg is not None:
                    self.on_notification(msg)
                    while self.exit_code is None:     # 一次把积压的通知处理完
                        try:
                            self.on_notification(self.srv.notifications.get_nowait())
                        except queue.Empty:
                            break
                if self.exit_code is None:
                    self.periodic()
            except Stop:
                pass

    def periodic(self):
        t = now()
        if self.sig_ext and not self.stop_requested:
            self.on_signal()
            return
        self.process_ctl()
        if self.exit_code is not None:
            return
        if self.need_server_restart and (self.retry_at is None or t >= self.retry_at) and not self.turn_id:
            self.restart_server()
            return
        if self.retry_at and t >= self.retry_at and not self.turn_id and not self.need_server_restart:
            self.retry_at = None
            note = self.retry_reason or "上一轮出错"
            self.start_turn([f"[驱动] {note}，已自动重试。先核对磁盘实际状态，从断点继续，不重做已完成的步骤；"
                             "完成后写汇报并调用 report_done。"] + self.collect_deliverables(idle=True), "重试")
            return
        self.check_answers()
        self.check_job()
        self.check_blocked()
        if t - self.last_write >= float(self.pol("heartbeat_sec")) or (self.dirty and t - self.last_write >= 5):
            self.save()

    # ------------------------------------------------------------------ 轮次
    def start_turn(self, parts, why):
        parts = [p for p in parts if p]
        if not parts:
            return
        with self.lock:
            rnd = int(self.st.get("round") or 0) + 1
            self.st["round"] = rnd
        text = "\n\n".join(parts)
        if (self.st.get("report_protocol") or 1) >= 2:
            how = "汇报正文放进 report_done 的 report 参数，不要自己写汇报文件。"   # 驱动写成 run/codex_report.r<n>.md
        else:   # 旧版驱动开的会话：工具定义是会话开始时登记的，没有 report 参数，只能沿用旧做法
            how = f"汇报写到 {self.run}/codex_report.r{rnd}.md，再调用 report_done（report_path 指向它）。"
        ctx = {"codexd_round": {"kind": "application", "value": f"驱动信息：当前轮次 r{rnd}。若本轮交付，{how}"}}
        params = {"threadId": self.thread_id, "input": text_input(text), "additionalContext": ctx}
        if self.st.get("effort"):
            params["effort"] = self.st["effort"]
        if self.st.get("model"):
            params["model"] = self.st["model"]
        if self.summary_setting():
            params["summary"] = self.summary_setting()
        self.turn_flags = {"done": False, "job": False, "hold_timeout": False, "final": None, "last_msg": None,
                           "why": why}
        self.interrupt_requested = False
        self.interrupt_source = None
        try:
            r = self.srv.request("turn/start", params, timeout=120)
        except ConnectionError as e:
            self.log("server_lost", f"turn/start 时 app-server 断开：{e}")
            self.notes_for_next_turn = parts[1:] if why == "重试" else parts
            self.server_lost(True)
            return
        except (RpcError, TimeoutError) as e:
            self.notes_for_next_turn = parts
            err = e.error if isinstance(e, RpcError) else {"message": str(e)}
            self.handle_failure(err, where="turn/start")
            return
        self.notes_for_next_turn = []
        self.turn_id = r["turn"]["id"]
        self.idle_since = None
        self.save(status="running", turn_id=self.turn_id, current=f"第 {rnd} 轮（{why}）",
                  last_event_at=C.now_iso())
        self.log("turn_start", f"r{rnd} {why} turn={self.turn_id} 输入：{clip1(text, 150)}")
        body, n, cut = self.clip_feed(text, "max_input_chars")
        self.feed("driver", "turn_start", body, why=why, input_chars=n, truncated=cut,
                  model=self.st.get("model"), effort=self.st.get("effort"))

    def end_turn_cleanup(self):
        with self.lock:
            self.turn_gen += 1
            self.turn_id = None
            stale = list(self.pending_calls.values())
            self.pending_calls.clear()
            mine = [aid for aid, x in self.approvals.items() if x["state"] == "pending" and not x["sub"]]
        for aid in mine:
            self.expire_approval(aid, self.turn_end_reason() or "本轮已结束，请求已失效")
        if stale:
            self.log("tool", f"本轮结束，作废 {len(stale)} 个挂起的工具调用：{[c['tool'] for c in stale]}")
        self.save(turn_id=None, pending_tool_calls=[])

    def on_turn_completed(self, p):
        turn = p.get("turn") or {}
        status, err = turn.get("status"), turn.get("error")
        self.end_turn_cleanup()
        rnd = self.st.get("round")
        self.log("turn_end", f"r{rnd} status={status} {('错误：' + clip1((err or {}).get('message'), 160)) if err else ''}")
        if self.compacting:
            self.compacting = False
            self.retry_reason = "上下文超长，已自动压缩"
            self.retry_at = now()
            return
        if self.stop_requested:
            self.finish("stopped", 130)
            return
        f = self.turn_flags
        if status == "failed":
            self.handle_failure(err or {"message": "turn failed"})
            return
        if status == "interrupted" and not self.interrupt_requested:
            self.handle_failure({"message": "本轮被意外打断（非指挥者请求）", "codexErrorInfo": "responseStreamDisconnected"})
            return
        if f.get("done") or status == "completed":
            if self.st.get("consecutive_failures"):
                self.log("retry", "本轮正常结束，连续失败计数清零")
            self.save(consecutive_failures=0, error=None)
        if f.get("done"):
            self.write_report(f)
        dl = self.collect_deliverables(idle=True)
        if dl:
            self.start_turn(dl, "排队消息/答复/插话")
            return
        if status == "interrupted":
            src, self.interrupt_source = self.interrupt_source, None
            if src and src != "commander":
                # 用户打断 / 审批里选了 cancel：指挥者不知道，要唤醒它去问用户下一步
                why = "用户打断了本轮" if src == "user" else f"用户在审批 {src.split(':', 1)[1]} 里选了取消，本轮已结束"
                self.enter_idle(note=f"{why}，等待插话或排队消息")
                self.log("interrupt", why)
                self.event("user_interrupted", f"{why}（会话保留）。请问用户下一步：插话 / 排队消息会开新一轮，或 stop",
                           source=src)
            else:
                self.enter_idle(note="本轮已按指挥者要求打断，等待插话或排队消息")
            return
        if self.st.get("waiting_job"):
            self.enter_idle()
            return
        if f.get("done"):
            self.finish_done()
            return
        if self.unanswered_blocking():
            self.enter_idle()
            return
        if not self.st.get("supplement_used"):
            self.save(supplement_used=True)
            self.log("not_reported", "本轮正常结束但没调用 report_done，补一轮极短提示")
            self.start_turn(["[驱动] 本轮已结束，但你没有调用 report_done。如果工作已完成，现在按工作协议写汇报文件并调用 "
                             "report_done（只做这一件事）；如果还没做完，继续做完再调用。"], "补报 report_done")
            return
        self.finish_done(not_reported=True)

    def enter_idle(self, note=None):
        st = self.st
        pa = self.pending_approvals()
        if pa:
            self.save(status="waiting_approval", pending_approvals=pa, current=note or f"等待用户审批 {', '.join(pa)}")
        elif st.get("waiting_job"):
            j = st["waiting_job"]
            self.save(status="waiting_job", current=note or f"等待作业 {j.get('kind')} {j.get('id')}（预计 {j.get('expected_minutes')} 分钟）")
        elif self.unanswered_blocking():
            q = self.unanswered_blocking()
            self.save(status="waiting_answer", current=note or f"等待回答 {', '.join(q)}")
        else:
            self.save(status="running", current=note or "空闲，等待指令")
        if self.idle_since is None:
            self.idle_since = now()

    def write_report(self, f):
        rnd = self.st.get("round")
        dst = os.path.join(self.run, f"codex_report.r{rnd}.md")
        # 只用本轮 report_done 给的 report_path；本轮没调用（NOT_REPORTED）时 st 里的是以前某轮的旧汇报，不能复制
        rp = self.st.get("report_path") if f.get("done") else None
        if rp and not os.path.isabs(rp):
            rp = os.path.join(self.workdir, rp)
        body = f.get("report") if f.get("done") else None
        if body:
            # 协议：Codex 把汇报正文放进 report_done 的 report 参数，由驱动写文件（只读沙箱下 Codex 写 run/ 会多一次审批）
            C.atomic_write_text(dst, body if body.endswith("\n") else body + "\n")
            src = "Codex 在 report_done 里给的正文，驱动写入"
        elif os.path.exists(dst):
            src = "Codex 自己写的（旧协议）"
        elif rp and os.path.isfile(rp) and os.path.realpath(rp) != os.path.realpath(dst):
            shutil.copy(rp, dst)
            src = f"复制自 {rp}"
        else:
            body = f.get("final") or f.get("last_msg") or "（本轮没有最终消息）"
            C.atomic_write_text(dst, f"# 第 {rnd} 轮 Codex 汇报（驱动根据最终消息写出）\n\n"
                                     f"- outcome：{self.st.get('outcome')}\n- summary：{self.st.get('summary')}\n"
                                     f"- files_modified：{', '.join(self.st.get('files_modified') or []) or '无'}\n\n"
                                     f"## 最终消息\n\n{body}\n")
            src = "驱动根据最终消息写出"
        self.save(report_path=dst)
        self.log("report", f"codex_report.r{rnd}.md（{src}）")

    def finish_done(self, not_reported=False):
        st = self.st
        if not_reported:
            f = self.turn_flags
            with self.lock:   # 以前轮次的 summary/files_modified/report_path 不属于本次交付，不能沿用
                st["outcome"] = "not_reported"
                st["summary"] = "NOT_REPORTED：Codex 两次都没调用 report_done；最终消息见 codex_report。"
                st["files_modified"] = []
                st["report_path"] = None
            self.write_report(f)
        pend = self.unanswered()
        extra = f"（另有未答问题 {', '.join(pend)}）" if pend else ""
        self.save(status="done", current=f"完成（{st.get('outcome')}）", pending_questions=pend)
        self.log("done", f"outcome={st.get('outcome')} {clip1(st.get('summary'), 300)}{extra}")
        self.feed("driver", "done", str(st.get("summary") or ""), outcome=st.get("outcome"),
                  files_modified=st.get("files_modified") or [], report_path=st.get("report_path"),
                  pending_questions=pend)
        self.event("done", clip1(st.get("summary"), 600) + extra, outcome=st.get("outcome"),
                   report_path=st.get("report_path"), files_modified=st.get("files_modified") or [])
        self.finish("done", 0)

    def finish(self, status, code, error=None, **extra):
        if self.exit_code is not None:
            return
        kw = {"status": status, "exit_code": code, "driver_exited_at": C.now_iso(), "turn_id": None}
        if error is not None:
            kw["error"] = error
        kw.update(extra)
        if status == "stopped":
            kw["current"] = f"已停止：{self.stop_reason or ''}"
        self.save(**kw)
        self.exit_code = code
        raise Stop()

    # ------------------------------------------------------------------ 失败处理
    def handle_failure(self, err, where="turn"):
        cls = classify(err)
        msg = str((err or {}).get("message") or "")
        # 额度用完不算"连续失败"（否则额度恢复后自动续接时计数已是 1，再两次网络错误就熔断）
        cf = int(self.st.get("consecutive_failures") or 0) + (0 if cls == "usage_limit" else 1)
        error = {"class": cls, "message": clip1(msg, 1000), "codexErrorInfo": (err or {}).get("codexErrorInfo"),
                 "at": C.now_iso(), "where": where}
        self.save(consecutive_failures=cf, error=error)
        if cls != "usage_limit":
            self.feed("driver", "error", msg, where=where, consecutive_failures=cf,
                      codex_error_info=error["codexErrorInfo"], **{"class": cls})
        if cls == "usage_limit":
            reset = None
            try:
                rl = self.srv.request("account/rateLimits/read", None, timeout=30)
                reset = reset_from_ratelimits((rl or {}).get("rateLimits"))
            except Exception:
                reset = None
            reset = reset or reset_from_ratelimits(self.last_ratelimits)
            reset = reset or parse_reset_from_message(msg)
            error["reset_at"] = reset
            self.log("usage_limit", f"额度用完，恢复时间 {reset}：{clip1(msg, 200)}")
            self.feed("driver", "usage_limit", msg, reset_at=reset,
                      codex_error_info=error["codexErrorInfo"], **{"class": cls})
            # 同一个恢复时间已经唤醒过、这是 codexctl 到点自动续接后又撞上额度：不再重复唤醒
            # （codexctl 对同一恢复时间最多自动续接 2 次，之后自己发一条唤醒事件）
            ur = self.st.get("usage_auto_resumes")
            again = isinstance(ur, dict) and reset is not None and ur.get("reset_at") == str(reset)
            self.event("usage_limit", f"额度用完，恢复时间 {reset or '未知'}（{clip1(msg, 120)}）"
                       + ("（自动续接后再次撞上同一额度窗口）" if again else ""),
                       reset_at=reset, **({"wake": False} if again else {}))
            self.finish("failed", 3, error=error)
        if cls == "context_window" and not self.compacted_once:
            self.compacted_once = True
            self.log("compact", "上下文超长，先 thread/compact/start 再重试一次")
            try:
                self.srv.request("thread/compact/start", {"threadId": self.thread_id}, timeout=60)
                self.compacting = True
                self.save(status="running", current="上下文压缩中")
                return
            except Exception as e:
                self.log("compact", f"压缩失败：{e!r}")
        if cls in ("transient", "server_lost"):
            cmax = int(self.policy["circuit"].get("max_consecutive_failures", 3))
            rmax = int(self.policy["retry"].get("max_retries", 3))
            if cf >= cmax or cf > rmax:
                error2 = dict(error, **{"class": "circuit_open", "last_class": cls})
                self.log("circuit_open", f"连续 {cf} 次失败，熔断：{clip1(msg, 200)}")
                self.event("circuit_open", f"连续 {cf} 次失败已熔断（最后一次：{cls} {clip1(msg, 120)}）",
                           consecutive_failures=cf)
                self.finish("failed", 3, error=error2)
            bo = list(self.policy["retry"].get("backoff_minutes") or [1, 5, 15])
            delay = float(bo[min(cf - 1, len(bo) - 1)]) * 60
            self.retry_at = now() + delay
            self.retry_reason = f"上一轮因{'网络/并发' if cls == 'transient' else ' app-server 断开'}错误中断（{clip1(msg, 100)}）"
            self.save(status="running", current=f"第 {cf} 次失败，{int(delay)} 秒后自动重试")
            self.log("retry", f"{cls} 第 {cf} 次失败，{int(delay)} 秒后重试：{clip1(msg, 200)}")
            self.event("retry", f"{cls} 第 {cf} 次失败，{int(delay)} 秒后自动重试", wake=False)
            return
        hint = ""
        if PROVIDER_MISMATCH in msg:
            hint = f"；原会话的模型提供方变了，不能续接，用 codexctl handoff {self.task_id} 开新会话"
        self.log("failed", f"{cls}：{clip1(msg, 300)}")
        self.event("failed", f"{cls} 错误：{clip1(msg, 200)}{hint}", error_class=cls)
        self.finish("failed", 3, error=error)

    def server_lost(self, during_turn):
        """app-server 断开：计一次失败，按 retry 退避后重启并 thread/resume；连续失败到阈值熔断。"""
        if self.stop_requested:
            self.finish("stopped", 130)
        if self.turn_id is not None:
            self.end_turn_cleanup()
        self.expire_all_approvals("app-server 断开，请求已失效")
        self.need_server_restart = True
        self.lost_during_turn = self.lost_during_turn or during_turn
        cf = int(self.st.get("consecutive_failures") or 0) + 1
        cmax = int(self.policy["circuit"].get("max_consecutive_failures", 3))
        rmax = int(self.policy["retry"].get("max_retries", 3))
        err = {"class": "server_lost", "message": "app-server 进程意外退出", "at": C.now_iso()}
        self.save(consecutive_failures=cf, error=err)
        if cf >= cmax or cf > rmax:
            self.log("circuit_open", f"连续 {cf} 次失败（app-server 丢失），熔断")
            self.event("circuit_open", f"连续 {cf} 次失败已熔断（最后一次：app-server 意外退出）", consecutive_failures=cf)
            self.finish("failed", 3, error=dict(err, **{"class": "circuit_open", "last_class": "server_lost"}))
        bo = list(self.policy["retry"].get("backoff_minutes") or [1, 5, 15])
        delay = float(bo[min(cf - 1, len(bo) - 1)]) * 60
        self.retry_at = now() + delay
        self.retry_reason = "上一轮 app-server 意外退出"
        self.save(status="running", current=f"app-server 丢失，{int(delay)} 秒后重启续接")
        self.log("retry", f"server_lost 第 {cf} 次，{int(delay)} 秒后重启续接")
        self.event("retry", f"server_lost 第 {cf} 次，{int(delay)} 秒后重启续接", wake=False)

    def restart_server(self):
        self.need_server_restart = False
        self.retry_at = None
        try:
            self.srv.stop(grace=2)
        except Exception:
            pass
        self.log("server_lost", "重启 app-server 并续接会话")
        try:
            self.start_server()
            r = self.srv.request("thread/resume", dict({"threadId": self.thread_id, "cwd": self.workdir,
                                                        "excludeTurns": True}, **self.thread_policy_params()),
                                 timeout=300)
        except (ConnectionError, TimeoutError, RpcError) as e:
            msg = str(e)
            if isinstance(e, RpcError) and PROVIDER_MISMATCH not in msg and "not found" in msg.lower():
                self.handle_failure(e.error, where="thread/resume")
                return
            self.log("server_lost", f"重启/续接失败：{clip1(msg, 200)}")
            self.server_lost(self.lost_during_turn)
            return
        self.log("thread", f"已续接会话 {self.thread_id}（app-server 重启后）")
        if self.lost_during_turn or self.notes_for_next_turn:
            self.lost_during_turn = False
            self.start_turn([f"[驱动] {self.retry_reason or 'app-server 意外退出'}，已重启并续接。先核对磁盘实际状态，"
                             "从断点继续，不重做已完成的步骤；完成后写汇报并调用 report_done。"]
                            + self.collect_deliverables(idle=True), "重试")
        else:
            self.enter_idle()

    # ------------------------------------------------------------------ 通知
    def on_notification(self, msg):
        m = msg.get("method")
        p = msg.get("params") or {}
        if m == "__closed__":
            if self.exit_code is None and not self.need_server_restart:
                tail = " ".join(C.tail_lines(os.path.join(self.run, "appserver.stderr.log"), 3))
                self.log("server_lost", f"app-server 断开（rc={self.srv.proc.poll()}）{clip1(tail, 200)}")
                self.server_lost(self.turn_id is not None)
            return
        if m in DELTA_METHODS:
            self.on_delta(m, p)
            return
        if m == "serverRequest/resolved":
            self.on_request_resolved(p)
            return
        th = p.get("threadId")
        with self.lock:
            self.st["last_event_at"] = C.now_iso()
            self.dirty = True
        sub = bool(th and self.thread_id and th != self.thread_id)
        if m in ("item/started", "item/completed"):
            self.feed_item(m, p, sub)
        elif m in AUTO_REVIEW_METHODS:
            self.on_auto_review(m, p, sub)
        elif m == "thread/tokenUsage/updated":
            tu = p.get("tokenUsage") or {}
            last = tu.get("last") or {}
            self.feed("codex_subagent" if sub else "codex", "token_usage", "", turn_id=p.get("turnId"), thread_id=th,
                      total=(tu.get("total") or {}).get("totalTokens"), last=last.get("totalTokens"),
                      last_input=last.get("inputTokens"), last_cached_input=last.get("cachedInputTokens"),
                      last_output=last.get("outputTokens"), last_reasoning=last.get("reasoningOutputTokens"),
                      context_window=tu.get("modelContextWindow"), during_hold=bool(self.held_qids))
        elif m == "error":
            e = p.get("error") or {}
            self.feed("codex_subagent" if sub else "codex", "error", e.get("message") or "", turn_id=p.get("turnId"),
                      thread_id=th, will_retry=bool(p.get("willRetry")), codex_error_info=e.get("codexErrorInfo"),
                      **{"class": classify(e)})
        elif sub and m in ("turn/started", "turn/completed"):
            t = p.get("turn") or {}
            self.feed("codex_subagent", "turn_start" if m == "turn/started" else "turn_end",
                      "" if m == "turn/started" else str(t.get("status")), turn_id=t.get("id"), thread_id=th,
                      status=t.get("status"), duration_ms=t.get("durationMs"))
        if sub:
            self.on_sub_notification(th, m, p)
            return
        if m == "turn/started":
            tid = (p.get("turn") or {}).get("id")
            if tid and tid != self.turn_id:
                self.turn_id = tid
                self.touch(turn_id=tid)
        elif m == "turn/completed":
            tid = (p.get("turn") or {}).get("id")
            if self.turn_id is None and not self.compacting:
                self.log("turn_end", f"忽略不属于当前轮次的 turn/completed {tid}")
                return
            t = p.get("turn") or {}
            err = t.get("error") or {}
            self.feed("codex", "turn_end", f"第 {self.st.get('round')} 轮结束：{t.get('status')}"
                                           + (f"（{clip1(err.get('message'), 200)}）" if err else ""),
                      turn_id=tid, status=t.get("status"), duration_ms=t.get("durationMs"),
                      error=err.get("message") if err else None, why=self.turn_flags.get("why"),
                      compaction=self.compacting)
            self.on_turn_completed(p)
        elif m in ("item/started", "item/completed"):
            self.on_item(m, p.get("item") or {})
        elif m == "thread/tokenUsage/updated":
            tu = p.get("tokenUsage") or {}
            self.hold_counts[th] = self.hold_counts.get(th, 0) + 1
            self.touch(tokens={"total": (tu.get("total") or {}).get("totalTokens"),
                               "last": (tu.get("last") or {}).get("totalTokens"),
                               "context_window": tu.get("modelContextWindow")})
        elif m == "error":
            e = p.get("error") or {}
            if p.get("willRetry"):
                self.log("codex_retry", f"Codex 内部重连：{clip1(e.get('message'), 200)}")
            else:
                self.log("error", f"{classify(e)}：{clip1(e.get('message'), 300)}")
        elif m == "account/rateLimits/updated":
            self.last_ratelimits = p.get("rateLimits")
        elif m == "thread/status/changed":
            s = p.get("status") or {}
            if s.get("type") == "systemError":
                self.log("error", "线程状态 systemError")
        elif m in ("model/rerouted", "warning", "configWarning", "deprecationNotice"):
            self.log("warn", f"{m} {clip1(json.dumps(p, ensure_ascii=False), 200)}")
        elif m == "thread/closed":
            self.log("thread", "thread/closed")

    def on_sub_notification(self, th, m, p):
        new = False
        with self.lock:   # 工具线程的 save() 可能正在序列化 self.st：改嵌套字典必须持锁
            subs = self.st.setdefault("subthreads", [])
            ent = next((s for s in subs if s.get("id") == th), None)
            if ent is None:
                ent = {"id": th, "first_seen": C.now_iso()}
                subs.append(ent)
                new = True
            if m == "thread/tokenUsage/updated":
                tu = p.get("tokenUsage") or {}
                ent["tokens"] = (tu.get("total") or {}).get("totalTokens")
                self.hold_counts[th] = self.hold_counts.get(th, 0) + 1
            elif m == "turn/completed":
                ent["last_status"] = (p.get("turn") or {}).get("status")
            self.dirty = True
        if new:
            self.log("subagent", f"子代理线程 {th}")
        if m == "turn/completed":
            self.log("subagent", f"子代理 {th[-8:]} 轮次结束 status={(p.get('turn') or {}).get('status')}")

    def on_item(self, m, it):
        t = it.get("type")
        if t in ("collabAgentToolCall", "subAgentActivity"):
            ids = list(it.get("receiverThreadIds") or []) + ([it["agentThreadId"]] if it.get("agentThreadId") else [])
            added = []
            with self.lock:
                subs = self.st.setdefault("subthreads", [])
                for i in ids:
                    if not any(s.get("id") == i for s in subs):
                        subs.append({"id": i, "first_seen": C.now_iso(), "model": it.get("model")})
                        added.append(i)
            for i in added:
                self.log("subagent", f"子代理 {i} model={it.get('model')} effort={it.get('reasoningEffort')}")
            return
        if m == "item/started":
            if t == "commandExecution":
                self.touch(current="命令：" + clip1(it.get("command"), 100))
            elif t == "dynamicToolCall":
                self.touch(current="工具：" + str(it.get("tool")))
            elif t == "contextCompaction":
                self.log("compaction", "上下文压缩开始")
            return
        if t == "agentMessage":
            txt = it.get("text") or ""
            if txt.strip():
                self.turn_flags["last_msg"] = txt
                if it.get("phase") == "final_answer":
                    self.turn_flags["final"] = txt
                else:
                    self.touch(current=clip1(txt, 100))
        elif t == "contextCompaction":
            self.touch(compactions=int(self.st.get("compactions") or 0) + 1)
            self.log("compaction", "上下文压缩完成（协议在 developerInstructions 里，无需重发）")
        elif t == "commandExecution":
            ec = it.get("exitCode")
            if isinstance(ec, int) and ec != 0:
                self.log("cmd_fail", f"exit={ec} {clip1(it.get('command'), 150)}")

    # ------------------------------------------------------------------ 工具
    def on_request(self, msg):
        m, p = msg.get("method"), msg.get("params") or {}
        if m in APPROVAL_METHODS:
            return self.on_approval(msg)
        if m == USER_INPUT_METHOD:
            return self.on_user_input(msg)
        if m != "item/tool/call":
            self.log("warn", f"未处理的服务端请求 {m}（不代用户作答，返回“不支持”）")
            raise RpcError({"code": -32601, "message": f"codexd does not handle {m}"})
        tool, args = p.get("tool"), p.get("arguments") or {}
        if isinstance(args, str):
            try:
                args = json.loads(args)
            except ValueError:
                args = {}
        th = p.get("threadId")
        sub = bool(self.thread_id and th and th != self.thread_id)
        self.feed("codex_subagent" if sub else "codex", "tool_call", self.tool_text(tool, args),
                  turn_id=p.get("turnId"), thread_id=th, tool=TOOL_SHORT.get(tool, tool), name=tool,
                  call_id=p.get("callId"), args=args if len(json.dumps(args, ensure_ascii=False)) <= 8000
                  else {"_truncated": clip1(json.dumps(args, ensure_ascii=False), 8000)})
        with self.lock:
            gen = self.turn_gen
            self.pending_calls[msg["id"]] = {"tool": tool, "callId": p.get("callId"), "threadId": th, "gen": gen}
            self.st["pending_tool_calls"] = [dict(v, id=k) for k, v in self.pending_calls.items()]
        try:
            if tool == "ask_commander":
                res = self.tool_ask(args, th, sub, gen)
            elif tool == "report_progress":
                res = self.tool_progress(args, sub)
            elif tool == "report_done":
                res = self.tool_done(args, sub)
            elif tool == "wait_for_job":
                res = self.tool_job(args, sub)
            else:
                res = tool_result(f"未知工具 {tool}", success=False)
        finally:
            with self.lock:
                self.pending_calls.pop(msg["id"], None)
                self.st["pending_tool_calls"] = [dict(v, id=k) for k, v in self.pending_calls.items()]
        if self.turn_gen != gen:
            return DEFER   # 本轮已结束：挂起的调用作废，不再回复
        return res

    @staticmethod
    def tool_text(tool, a):
        try:
            if tool == "report_progress":
                return f"[{a.get('step')}] {a.get('note') or ''}"
            if tool == "report_done":
                return f"{a.get('outcome')}：{a.get('summary') or ''}"
            if tool == "wait_for_job":
                return (f"{a.get('kind')} {a.get('id')} 预计 {a.get('expected_minutes')} 分钟，日志 {a.get('log_path')}"
                        + (f"，完成标志“{a.get('done_hint')}”" if a.get("done_hint") else ""))
            if tool == "ask_commander":
                qs = a.get("questions") or []
                qs = [qs] if isinstance(qs, (dict, str)) else qs
                return ("（阻塞）" if a.get("blocking", True) else "（非阻塞）") + "；".join(
                    str(q.get("question") if isinstance(q, dict) else q) for q in qs)
        except Exception:
            pass
        return clip1(json.dumps(a, ensure_ascii=False), 500)

    def next_qid(self):
        n = 0
        for p in glob.glob(os.path.join(self.run, "questions", "Q*.json")):
            mm = re.match(r"Q(\d+)\.json$", os.path.basename(p))
            if mm:
                n = max(n, int(mm.group(1)))
        return n + 1

    def tool_ask(self, args, th, sub, gen):
        base0 = self.hold_counts.get(th, 0)   # 在写文件之前取基数，扣住期间的采样一个不漏
        qs = args.get("questions") or []
        if isinstance(qs, dict):
            qs = [qs]
        if not qs:
            return tool_result("questions 不能为空", success=False)
        blocking = bool(args.get("blocking", True))
        ids = []
        with self.lock:
            n = self.next_qid()
            for q in qs:
                if isinstance(q, str):
                    q = {"question": q}
                qid = f"Q{n}"
                n += 1
                rec = {"id": qid, "question": q.get("question"), "options": q.get("options") or [],
                       "recommend": q.get("recommend", q.get("recommendation")), "why": q.get("why"),
                       "impact": q.get("impact"), "blocking": blocking, "round": self.st.get("round"),
                       "asked_at": C.now_iso(), "thread_id": th, "from_subagent": sub}
                C.atomic_write_json(os.path.join(self.run, "questions", qid + ".json"), rec)
                ids.append(qid)
                self.feed("codex_subagent" if sub else "codex", "question", str(rec["question"] or ""), thread_id=th,
                          qid=qid, question=rec["question"], options=rec["options"], recommend=rec["recommend"],
                          why=rec["why"], impact=rec["impact"], blocking=blocking, from_subagent=sub)
            if blocking:
                self.held_qids.update(ids)   # 尽早标记扣住（feed 的 during_hold 据此判断）
            pend = self.unanswered()
            self.save(pending_questions=pend)
        summ = "；".join(f"{i}：{clip1(q.get('question') if isinstance(q, dict) else q, 120)}" for i, q in zip(ids, qs))
        self.log("question", f"{'阻塞' if blocking else '非阻塞'}{'（子代理）' if sub else ''} {summ}")
        if not blocking:
            self.event("question", f"（非阻塞，Codex 继续工作）{summ}", question_ids=ids, blocking=False, wake=False)
            r = (f"已记录 {', '.join(ids)}。先做不依赖它的部分；答案到达时会以“[指挥者答复 {ids[0]}]”开头的消息"
                 "送达，不要轮询。")
            self.feed("driver", "tool_result", r, thread_id=th, tool="ask", qids=ids, result="non_blocking")
            return tool_result(r)
        self.event("question", summ, question_ids=ids, blocking=True)
        with self.lock:
            self.held_qids.update(ids)
        self.save(status="waiting_answer", current=f"等待回答 {', '.join(ids)}")
        hold = float(self.pol("ask_hold_minutes")) * 60
        max_samples = int(self.pol("ask_hold_max_samples"))
        base = base0
        t0 = now()
        t_end = t0 + hold
        reason = "timeout"
        try:
            while True:
                if self.turn_gen != gen or self.exit_code is not None:
                    return DEFER
                got = {i: self.read_answer(i) for i in ids}
                if all(got.values()):
                    self.mark_delivered([(i, got[i]) for i in ids])
                    self.save(status="running", current="已收到回答，继续")
                    self.log("answer", f"扣住期间收到回答 {', '.join(ids)}，作为工具结果返回")
                    r = "\n\n".join(f"[指挥者答复 {i}] {got[i]['answer']}" for i in ids)
                    self.feed("driver", "tool_result", r, thread_id=th, tool="ask", qids=ids, result="answered",
                              hold_sec=round(now() - t0, 1), samples_during_hold=self.hold_counts.get(th, 0) - base)
                    return tool_result(r)
                if self.hold_counts.get(th, 0) - base > max_samples:
                    reason = "samples"
                    break
                if now() >= t_end:
                    break
                time.sleep(0.5)
        finally:
            with self.lock:
                self.held_qids.difference_update(ids)
        got = {i: self.read_answer(i) for i in ids}
        part = [i for i in ids if got[i]]
        self.mark_delivered([(i, got[i]) for i in part])
        self.turn_flags["hold_timeout"] = True
        left = [i for i in ids if not got[i]]
        why = "扣住期间模型仍在反复采样" if reason == "samples" else f"扣住 {hold / 60:g} 分钟未答"
        self.log("question", f"{', '.join(left)} {why}，让 Codex 结束本轮，答案下一轮送达")
        ans = "".join(f"\n[指挥者答复 {i}] {got[i]['answer']}" for i in part)
        r = (f"指挥者暂未答复 {', '.join(left)}。请立即结束本轮：不要轮询，不要做依赖答案的工作（可以用一两句话说明当前进度）。"
             f"答案会作为下一条消息送达，以“[指挥者答复 {left[0]}]”开头。{ans}")
        self.feed("driver", "tool_result", r, thread_id=th, tool="ask", qids=ids, answered=part,
                  result="samples" if reason == "samples" else "hold_timeout",
                  hold_sec=round(now() - t0, 1), samples_during_hold=self.hold_counts.get(th, 0) - base)
        return tool_result(r)

    def tool_progress(self, args, sub):
        step, note = clip1(args.get("step"), 60), clip1(args.get("note"), 300)
        C.append_line(os.path.join(self.run, "progress.log"),
                      f"{time.strftime('%F %T')} r{self.st.get('round')}{' 子代理' if sub else ''} [{step}] {note}")
        if not sub:
            self.touch(current=clip1(f"[{step}] {note}", 120), last_progress=f"[{step}] {note}")
        return tool_result("已记录。")

    def tool_done(self, args, sub):
        if sub:
            self.log("warn", "子代理调用了 report_done，已忽略（只有主会话能报完成）")
            return tool_result("子代理不要调用 report_done，把结果汇报给主会话即可。", success=False)
        outcome = args.get("outcome")
        if outcome not in ("succeeded", "failed"):
            return tool_result("outcome 只能是 succeeded 或 failed", success=False)
        again = self.turn_flags.get("done")
        fm = args.get("files_modified") or []
        if isinstance(fm, str):
            fm = [fm]
        self.turn_flags["done"] = True
        rep = args.get("report")
        if rep is not None and not isinstance(rep, str):
            rep = json.dumps(rep, ensure_ascii=False, indent=2)
        rep = (rep or "").strip()
        if rep:   # 再次调用时没给 report 就保留上一次的正文
            self.turn_flags["report"] = rep[:REPORT_MAX_CHARS] + ("\n\n（汇报过长，已截断）" if len(rep) > REPORT_MAX_CHARS else "")
        self.save(outcome=outcome, summary=str(args.get("summary") or "").strip(), files_modified=fm,
                  report_path=args.get("report_path"), supplement_used=False,
                  current=f"已报告完成（{outcome}）")
        self.log("report_done", f"outcome={outcome} files={len(fm)} report={len(rep)} 字 {clip1(args.get('summary'), 200)}")
        return tool_result("已更新（本轮只需调用一次）。现在结束本轮。" if again else
                           "已记录完成汇报。现在结束本轮，不要再调用其他工具。")

    def tool_job(self, args, sub):
        kind, jid = args.get("kind"), str(args.get("id") or "").strip()
        if kind not in ("pid", "slurm") or not jid:
            return tool_result("kind 只能是 pid 或 slurm，id 不能为空", success=False)
        if kind == "slurm" and not self.slurm:
            return tool_result("这台机器没有 Slurm，kind 只能是 pid（用 codexd-detach 脱离启动后把它打印的进程号交给我）",
                               success=False)
        job = {"kind": kind, "id": jid, "log_path": args.get("log_path"), "expected_minutes": args.get("expected_minutes"),
               "done_hint": args.get("done_hint"), "since": now(), "since_iso": C.now_iso(), "round": self.st.get("round")}
        if kind == "pid":
            if not jid.isdigit():
                return tool_result("pid 必须是数字", success=False)
            job["start"] = C.proc_starttime(int(jid))
            if job["start"] is None or C.proc_state(int(jid)) == "Z":
                return tool_result(f"进程 {jid} 已不存在（可能已经结束）。直接检查日志 {job['log_path']} 后继续，不需要等待。")
        else:
            if C.slurm_job_state(jid) == "ended":
                return tool_result(f"Slurm 作业 {jid} 已不在队列里（已结束或号不对）。直接检查日志后继续。")
        if job["log_path"] and not os.path.isabs(job["log_path"]):
            job["log_path"] = os.path.join(self.workdir, job["log_path"])
        self.turn_flags["job"] = True
        self.job_next_poll = 0
        self.job_unknown = 0
        self.save(waiting_job=job, current=f"等待作业 {kind} {jid}")
        self.log("waiting_job", f"{kind} {jid} 日志 {job['log_path']} 预计 {job['expected_minutes']} 分钟")
        self.event("waiting_job", f"等待作业 {kind} {jid}（预计 {job['expected_minutes']} 分钟）", wake=False)
        return tool_result(f"驱动已接管作业 {kind} {jid}。请立即结束本轮：不要轮询、sleep 或再调用工具。作业结束后驱动会开新一轮，"
                           "把状态和日志尾部发给你。")

    # ------------------------------------------------------------------ 审批（只由用户决定，驱动绝不自动批、不设超时）
    def approvals_dir(self):
        """权威目录 $CODEXD_HOME/approvals/<任务键>/（在 Codex 可写的工作目录之外）；run/approvals/ 只放给人看的请求镜像。"""
        return C.approvals_home(self.td)

    def mirror_path(self, aid):
        return os.path.join(self.run, "approvals", f"{aid}.request.json")

    def next_aid(self):
        n = 0
        for f in glob.glob(os.path.join(self.approvals_dir(), "A*.request.json")):
            mm = re.match(r"A(\d+)\.request\.json$", os.path.basename(f))
            if mm:
                n = max(n, int(mm.group(1)))
        return n + 1

    def pending_approvals(self):
        with self.lock:
            ids = [aid for aid, x in self.approvals.items() if x["state"] == "pending"]
        return sorted(ids, key=lambda a: int(a[1:]))

    def pre_notify(self, msg):
        """读线程里同步调用：缓存 fileChange 条目（改文件的审批请求本身不带改动内容，要靠之前的 item/started）。"""
        m, p = msg.get("method"), msg.get("params") or {}
        if m in ("item/started", "item/completed") and (p.get("item") or {}).get("type") == "fileChange":
            self.cache_file_item(dict(p["item"]))
        elif m == "item/fileChange/patchUpdated" and p.get("itemId"):
            self.cache_file_item({"id": p["itemId"], "type": "fileChange", "changes": p.get("changes") or []})

    def on_auto_review(self, m, p, sub):
        """Codex 自带的自动审查（用户自己的 approvals_reviewer = auto_review）：只记录，不代批、不改设置。"""
        with self.lock:
            fi = dict(self.file_items.get(p.get("targetItemId")) or {})
        try:
            text, ex = auto_review_record(p, fi)
        except Exception as e:   # [UNSTABLE] 通知，形状变了也不能影响驱动
            text, ex = "自动审查（无法解析）", {"status": "unknown", "error": repr(e)[:200]}
        ex.pop("thread_id", None)
        self.feed("codex_subagent" if sub else "codex", "auto_review", text, turn_id=p.get("turnId"),
                  thread_id=p.get("threadId"), _extra={"thread_id": p.get("threadId") or self.thread_id}, **ex)
        if m.endswith("/completed"):
            self.log("auto_review", text)

    def cache_file_item(self, it):
        iid = it.get("id")
        if not iid:
            return
        with self.lock:
            old = self.file_items.get(iid) or {}
            if not it.get("changes") and old.get("changes"):
                it = dict(it, changes=old["changes"])
            self.file_items[iid] = it
            if len(self.file_items) > 200:
                for k in list(self.file_items)[:50]:
                    self.file_items.pop(k, None)

    def approval_info(self, m, p):
        """→ (一句话说明, feed extra, 可用的决定)。"""
        ex = {}
        if m == "item/commandExecution/requestApproval":
            cmd = p.get("command")
            if isinstance(cmd, list):
                cmd = " ".join(str(x) for x in cmd)
            kind = p.get("kind") or "command"
            net = p.get("networkApprovalContext") if isinstance(p.get("networkApprovalContext"), dict) else None
            ex.update(command=cmd, cwd=p.get("cwd"), reason=p.get("reason"), approval_kind=kind)
            if net:
                ex["network"] = net
            if p.get("additionalPermissions"):
                ex["permissions"] = p["additionalPermissions"]
            avail = p.get("availableDecisions")
            dec = [d for d in (avail or []) if isinstance(d, str) and d in DECISIONS_ALL]
            if not dec:
                dec = list(DECISIONS_ALL)
            if kind == "humanCommand":   # 0.171：只允许 accept / decline / cancel
                dec = [d for d in dec if d != "acceptForSession"]
            if cmd:
                text = f"Codex 想运行命令：{clip1(cmd, 300)}"
            elif net:
                text = f"Codex 想访问网络：{net.get('host')}（{net.get('protocol')}）"
            else:
                text = "Codex 请求执行一个操作"
            if kind == "writeStdin":
                text = "Codex 想向正在运行的命令输入内容" + (f"：{clip1(cmd, 200)}" if cmd else "")
        elif m == "item/fileChange/requestApproval":
            with self.lock:
                it = dict(self.file_items.get(p.get("itemId")) or {})
            ch, diffs = [], []
            for c in it.get("changes") or []:
                k = c.get("kind")
                ch.append({"path": c.get("path"), "kind": k.get("type") if isinstance(k, dict) else k})
                if c.get("diff"):
                    diffs.append(str(c["diff"]))
            ex.update(reason=p.get("reason"), grant_root=p.get("grantRoot"))
            if ch:
                ex["changes"] = ch
            if diffs:
                ex["diff"] = self.clip_feed("\n".join(diffs), "max_output_chars")[0]
            dec = list(DECISIONS_ALL)
            if ch:
                names = "、".join(os.path.basename(str(c["path"] or "")) for c in ch[:5]) + ("等" if len(ch) > 5 else "")
                text = f"Codex 想修改 {len(ch)} 个文件：{names}"
            elif p.get("grantRoot"):
                text = f"Codex 想获得目录 {p['grantRoot']} 的写权限"
            else:
                text = "Codex 想修改文件"
        elif m == "item/permissions/requestApproval":
            perm = p.get("permissions") or {}
            ex.update(permissions=perm, cwd=p.get("cwd"), reason=p.get("reason"))
            dec = ["accept", "acceptForSession", "decline"]
            parts = []
            fs = perm.get("fileSystem") if isinstance(perm, dict) else None
            if isinstance(fs, dict):
                for key, word in (("write", "写"), ("read", "读")):
                    v = fs.get(key)
                    if v:
                        parts.append(f"{word} {', '.join(str(x) for x in v[:3])}" + ("…" if len(v) > 3 else ""))
                if fs.get("entries"):
                    parts.append(f"{len(fs['entries'])} 条文件系统规则")
            nw = perm.get("network") if isinstance(perm, dict) else None
            if isinstance(nw, dict) and nw.get("enabled"):
                parts.append("联网")
            text = "Codex 请求额外权限：" + ("；".join(parts) or "（见详情）")
        else:   # mcpServer/elicitation/request
            mode = p.get("mode")
            schema = p.get("requestedSchema") if isinstance(p.get("requestedSchema"), dict) else {}
            ex.update(message=p.get("message"), server=p.get("serverName"), mode=mode)
            if p.get("url"):
                ex["url"] = p["url"]
            if schema:
                ex["requested_schema"] = schema
            # 要填表的只能拒绝 / 取消（驱动没有表单可填）；不需要填任何字段的表单才可以「接受」
            dec = ["accept", "decline", "cancel"] if (mode == "form" and not schema.get("properties")) else ["decline", "cancel"]
            text = f"MCP 服务 {p.get('serverName') or '?'} 请求确认：{clip1(p.get('message'), 200)}"
        return text, ex, dec

    @staticmethod
    def approval_response(m, decision, p):
        if m == "item/permissions/requestApproval":
            if decision in ("accept", "acceptForSession"):
                req = p.get("permissions") or {}
                granted = {k: v for k, v in req.items() if k in ("fileSystem", "network") and v is not None} \
                    if isinstance(req, dict) else {}
                return {"permissions": granted, "scope": "session" if decision == "acceptForSession" else "turn"}
            return {"permissions": {}, "scope": "turn"}
        if m == "mcpServer/elicitation/request":
            return {"action": decision, "content": {} if decision == "accept" else None}
        return {"decision": decision}

    def approval_paths(self, aid):
        d = self.approvals_dir()
        return os.path.join(d, f"{aid}.request.json"), os.path.join(d, f"{aid}.json")

    def write_request(self, aid, rec):
        C.atomic_write_json(self.approval_paths(aid)[0], rec)
        try:
            os.makedirs(os.path.dirname(self.mirror_path(aid)), exist_ok=True)
            C.atomic_write_json(self.mirror_path(aid), rec)
        except OSError as e:
            self.log("warn", f"写审批请求镜像失败：{e}")

    def update_request_file(self, aid, **kw):
        rp, _ = self.approval_paths(aid)
        try:
            rec = C.read_json(rp, "审批请求")
        except C.CtlError:
            return
        rec.update(kw)
        self.write_request(aid, rec)

    def read_decision(self, aid):
        _, dp = self.approval_paths(aid)
        if not os.path.exists(dp):
            return None
        try:
            d = C.read_json(dp, "审批决定")
            return d if isinstance(d, dict) and d.get("decision") else None
        except C.CtlError:
            return None

    def on_approval(self, msg):
        m, p = msg["method"], msg.get("params") or {}
        th = p.get("threadId")
        sub = bool(self.thread_id and th and th != self.thread_id)
        text, ex, decisions = self.approval_info(m, p)
        os.makedirs(self.approvals_dir(), exist_ok=True)
        with self.lock:
            aid = f"A{self.next_aid()}"
            rec = {"aid": aid, "method": m, "request_id": msg.get("id"), "thread_id": th, "turn_id": p.get("turnId"),
                   "item_id": p.get("itemId"), "round": self.st.get("round"), "text": text, "decisions": decisions,
                   "extra": ex, "status": "pending", "asked_at": C.now_iso(), "from_subagent": sub,
                   "driver_pid": os.getpid(), "driver_start": self.st.get("driver_start"), "task_dir": self.td}
            self.write_request(aid, rec)
            self.approvals[aid] = {"rid": msg.get("id"), "method": m, "thread_id": th, "sub": sub,
                                   "gen": self.turn_gen, "state": "pending", "srv": getattr(self, "srv_gen", 0)}
        fe = {k: v for k, v in ex.items() if v not in (None, "", [], {})}
        fe.update(aid=aid, method=m, decisions=decisions, thread_id=th)
        if p.get("itemId"):
            fe["item_id"] = p["itemId"]
        if sub:
            fe["from_subagent"] = True
        self.feed("codex", "approval", text, turn_id=p.get("turnId") or self.turn_id, thread_id=th, _extra=fe)
        pend = self.pending_approvals()
        self.save(pending_approvals=pend, status="waiting_approval", current=f"等待用户审批 {', '.join(pend)}")
        self.log("approval", f"{aid} {text}（可选：{'/'.join(decisions)}）")
        self.event("approval", f"{aid} {text}（只能由用户决定：在 CC Remote Chat 里点，或在自己的终端里 "
                               f"codexctl approve --by 用户 <任务> {aid} <决定>）", approval_ids=[aid], method=m)
        while True:
            with self.lock:
                state = (self.approvals.get(aid) or {}).get("state")
            if state != "pending" or self.exit_code is not None:
                return DEFER
            d = self.read_decision(aid)
            if d:
                dec = d.get("decision")
                if dec == "expired":
                    return DEFER   # 作废方（expire_approval）占到了决定文件，由它写记录
                if dec not in decisions or not is_user_by(d.get("by")):
                    # 决定文件只能由 codexctl approve --by 用户 写；可选范围以驱动内存里的为准（文件可被改）
                    self.log("warn", f"{aid} 的决定文件内容不合法（{dec!r}，by={d.get('by')!r}），忽略，继续等用户")
                    time.sleep(1)
                    continue
                with self.lock:
                    if self.approvals[aid]["state"] != "pending":
                        return DEFER
                    self.approvals[aid]["state"] = "decided"
                    if dec == "cancel" and not sub and m in ("item/commandExecution/requestApproval",
                                                             "item/fileChange/requestApproval"):
                        self.interrupt_requested = True   # cancel 会让 Codex 结束本轮：不算意外打断
                        self.interrupt_source = f"approval_cancel:{aid}"
                self.update_request_file(aid, status="decided", decision=dec, decided_by=d.get("by"),
                                         decided_at=d.get("decided_at"))
                self.log("approval", f"{aid} 用户决定：{dec}")
                self.after_approval_change()
                return self.approval_response(m, dec, p)
            time.sleep(0.3)

    def expire_approval(self, aid, why):
        """请求失效（轮次结束、app-server 重启、驱动退出、serverRequest/resolved 等）：与用户的决定争同一个原子占位
        （决定文件 A<n>.json，谁先建谁算）。占到了才算作废（写 expired 记录）；用户先占到的，驱动不写作废：
        请求还在等的照常把用户的决定回给 Codex（Codex 已不需要时它会忽略），旧驱动留下的只更新请求文件。返回是否作废成功。"""
        with self.lock:
            a = self.approvals.get(aid)
            if a is not None and a["state"] != "pending":
                return False
        _, dp = self.approval_paths(aid)
        ok = C.claim_json(dp, {"aid": aid, "decision": "expired", "by": "驱动", "reason": why,
                               "decided_at": C.now_iso()})
        if not ok:
            d = self.read_decision(aid) or {}
            if d.get("decision") == "expired":
                return False
            self.log("approval", f"{aid} 失效（{why}）前用户已决定 {d.get('decision')}，按用户的决定处理")
            if a is None:   # 上一个驱动留下的：没人能再送达，只把请求文件标成已决定
                self.update_request_file(aid, status="decided", decision=d.get("decision"), decided_by=d.get("by"),
                                         decided_at=d.get("decided_at"), delivered=False)
            return False
        with self.lock:
            if a is not None:
                a["state"] = "expired"
        self.update_request_file(aid, status="expired", decision="expired", decided_by="驱动", expired_reason=why)
        self.feed("driver", "approval_decision", f"{aid} 已失效：{why}", _extra={"aid": aid, "decision": "expired",
                                                                                "by": "驱动", "reason": why})
        self.log("approval", f"{aid} 已失效：{why}")
        self.after_approval_change()
        return True

    def turn_end_reason(self):
        """本轮结束 / 请求被 Codex 收回时，审批失效的原因（按实际情况区分）。"""
        if self.stop_requested:
            return "驱动正在停止，请求已失效"
        if self.interrupt_requested:
            return "本轮被打断，请求已失效"
        return None

    def expire_all_approvals(self, why):
        for aid in self.pending_approvals():
            self.expire_approval(aid, why)

    def expire_stale_approvals(self):
        """驱动启动时：上一个驱动留下的待审批请求都已随旧 app-server 失效。"""
        for f in sorted(glob.glob(os.path.join(self.approvals_dir(), "A*.request.json"))):
            try:
                rec = C.read_json(f, "审批请求")
            except C.CtlError:
                continue
            if rec.get("status") == "pending":
                self.expire_approval(rec.get("aid") or os.path.basename(f).split(".")[0], "驱动重启，请求已失效")

    def after_approval_change(self):
        pend = self.pending_approvals()
        if pend:
            self.save(pending_approvals=pend, status="waiting_approval", current=f"等待用户审批 {', '.join(pend)}")
            return
        if self.st.get("status") == "waiting_approval" and self.exit_code is None:
            with self.lock:
                self.st["pending_approvals"] = []
            q = self.unanswered_blocking()
            if self.turn_id and q:
                self.save(status="waiting_answer", current=f"等待回答 {', '.join(q)}")   # 同时还有阻塞提问没答
            elif self.turn_id:
                self.save(status="running", current="审批已处理，继续")
            else:
                self.enter_idle()
        elif self.st.get("pending_approvals"):
            self.save(pending_approvals=[])

    def on_request_resolved(self, p):
        rid = p.get("requestId")
        with self.lock:
            hits = [aid for aid, x in self.approvals.items() if x["rid"] == rid and x["state"] == "pending"
                    and x.get("srv", 0) == getattr(self, "srv_gen", 0)]
            self.resolved_requests.add(str(rid))
        for aid in hits:
            # 打断 / 停止时 Codex 也会对挂着的请求发 resolved：那不是「撤回」
            self.expire_approval(aid, self.turn_end_reason() or "Codex 已撤回这个请求")

    # ------------------------------------------------------------------ Codex 官方提问 item/tool/requestUserInput
    def on_user_input(self, msg):
        p = msg.get("params") or {}
        rid = str(msg.get("id"))
        th = p.get("threadId")
        sub = bool(self.thread_id and th and th != self.thread_id)
        qs = [q for q in (p.get("questions") or []) if isinstance(q, dict)]
        if not qs:
            return {"answers": {}}
        gen = self.turn_gen
        srv0 = getattr(self, "srv_gen", 0)
        ids, mapping = [], {}
        with self.lock:
            n = self.next_qid()
            for q in qs:
                qid = f"Q{n}"
                n += 1
                opts = q.get("options") if isinstance(q.get("options"), list) else []
                labels = [str(o.get("label")) for o in opts if isinstance(o, dict) and o.get("label")]
                text = str(q.get("question") or "")
                if q.get("header") and q["header"] not in text:
                    text = f"{q['header']}：{text}"
                rec = {"id": qid, "question": text, "options": labels, "recommend": None, "why": None, "impact": None,
                       "blocking": True, "round": self.st.get("round"), "asked_at": C.now_iso(), "thread_id": th,
                       "from_subagent": sub, "source": "requestUserInput", "header": q.get("header"),
                       "option_details": opts, "is_other": bool(q.get("isOther")), "is_secret": bool(q.get("isSecret")),
                       "request_question_id": q.get("id"), "item_id": p.get("itemId")}
                C.atomic_write_json(os.path.join(self.run, "questions", qid + ".json"), rec)
                ids.append(qid)
                mapping[qid] = q.get("id")
                self.feed("codex_subagent" if sub else "codex", "question", text, turn_id=p.get("turnId"), thread_id=th,
                          qid=qid, question=text, options=labels, recommend=None, why=None, impact=None, blocking=True,
                          from_subagent=sub, source="requestUserInput", header=q.get("header"),
                          option_details=opts, is_other=bool(q.get("isOther")), is_secret=bool(q.get("isSecret")))
            self.held_qids.update(ids)
            self.save(pending_questions=self.unanswered())
        summ = "；".join(f"{i}：{clip1(self.read_question_text(i), 120)}" for i in ids)
        self.log("question", f"Codex 官方提问{'（子代理）' if sub else ''} {summ}")
        self.event("question", summ, question_ids=ids, blocking=True, source="requestUserInput")
        self.save(status="waiting_answer", current=f"等待回答 {', '.join(ids)}")
        hold = float(self.pol("ask_hold_minutes")) * 60
        t0 = now()
        try:
            while True:
                if (self.exit_code is not None or (not sub and self.turn_gen != gen)
                        or getattr(self, "srv_gen", 0) != srv0 or rid in self.resolved_requests):
                    return DEFER   # 请求已失效：答案之后作为下一轮消息送达
                got = {i: self.read_answer(i) for i in ids}
                if all(got.values()):
                    self.mark_delivered([(i, got[i]) for i in ids])
                    self.save(status="running", current="已收到回答，继续")
                    self.log("answer", f"Codex 官方提问 {', '.join(ids)} 已回答，作为请求结果返回")
                    r = {"answers": {str(mapping[i]): {"answers": [str(got[i]["answer"])]} for i in ids}}
                    self.feed("driver", "tool_result", "\n".join(f"[{i}] {got[i]['answer']}" for i in ids),
                              turn_id=p.get("turnId"), thread_id=th, tool="request_user_input", qids=ids,
                              result="answered", hold_sec=round(now() - t0, 1))
                    return r
                if now() - t0 >= hold:
                    break
                time.sleep(0.5)
        finally:
            with self.lock:
                self.held_qids.difference_update(ids)
        got = {i: self.read_answer(i) for i in ids}
        part = [i for i in ids if got[i]]
        self.mark_delivered([(i, got[i]) for i in part])
        left = [i for i in ids if not got[i]]
        self.turn_flags["hold_timeout"] = True
        wait_txt = (f"指挥者暂未答复（{', '.join(left)}）。请立即结束本轮，不要做依赖答案的工作；"
                    f"答案会作为下一条消息送达，以“[指挥者答复 {left[0]}]”开头。")
        r = {"answers": {str(mapping[i]): {"answers": [str(got[i]["answer"]) if got[i] else wait_txt]} for i in ids}}
        self.log("question", f"{', '.join(left)} 扣住 {hold / 60:g} 分钟未答，让 Codex 结束本轮，答案下一轮送达")
        self.feed("driver", "tool_result", wait_txt, turn_id=p.get("turnId"), thread_id=th, tool="request_user_input",
                  qids=ids, answered=part, result="hold_timeout", hold_sec=round(now() - t0, 1))
        return r

    def read_question_text(self, qid):
        try:
            return str(C.read_json(os.path.join(self.run, "questions", qid + ".json")).get("question") or "")
        except C.CtlError:
            return ""

    # ------------------------------------------------------------------ 问答
    def read_answer(self, qid):
        p = os.path.join(self.run, "answers", qid + ".json")
        if not os.path.exists(p):
            return None
        try:
            a = C.read_json(p, "回答文件")
        except C.CtlError:
            return None
        if not (isinstance(a, dict) and "answer" in a):
            return None
        if len(str(a["answer"])) >= 4 and str(a["answer"]) not in self.secrets:
            try:
                if C.read_json(os.path.join(self.run, "questions", qid + ".json")).get("is_secret"):
                    self.secrets.add(str(a["answer"]))
            except (C.CtlError, AttributeError):
                pass
        return a

    @staticmethod
    def answer_version(a):
        """答案文件的版本标识：codexctl 每次回答/改答都写新的 decision_id（D<n>）。"""
        return str((a or {}).get("decision_id") or (a or {}).get("answered_at") or "")

    def mark_delivered(self, items):
        """items：[(qid, 答案 dict)]。delivered_answers 记问题号（兼容旧字段），
        delivered_answer_ids 记送达的是哪个版本——answer --force 改答后版本变了，就作为更正再送达一次。"""
        if not items:
            return
        with self.lock:
            dl = list(self.st.get("delivered_answers") or [])
            ver = dict(self.st.get("delivered_answer_ids") or {})
            for i, a in items:
                if i not in dl:
                    dl.append(i)
                ver[i] = self.answer_version(a)
            self.save(delivered_answers=dl, delivered_answer_ids=ver, pending_questions=self.unanswered())

    def all_qids(self):
        out = []
        for p in glob.glob(os.path.join(self.run, "questions", "Q*.json")):
            mm = re.match(r"Q(\d+)\.json$", os.path.basename(p))
            if mm:
                out.append(int(mm.group(1)))
        return [f"Q{n}" for n in sorted(out)]

    def is_obsolete(self, q):
        try:
            return bool(C.read_json(os.path.join(self.run, "questions", q + ".json")).get("obsolete"))
        except (C.CtlError, AttributeError):
            return False

    def unanswered(self):
        """未回答的问题（不含 codexctl start --force 作废的旧会话问题）。"""
        return [q for q in self.all_qids() if not os.path.exists(os.path.join(self.run, "answers", q + ".json"))
                and not self.is_obsolete(q)]

    def unanswered_blocking(self):
        out = []
        for q in self.unanswered():
            try:
                if C.read_json(os.path.join(self.run, "questions", q + ".json")).get("blocking", True):
                    out.append(q)
            except C.CtlError:
                continue
        return out

    def undelivered_answers(self):
        """[(qid, 答案, 是否更正)]：没送达过的答案，以及送达后被 answer --force 改过的答案（作为更正再送一次）。"""
        dl = set(self.st.get("delivered_answers") or [])
        ver = self.st.get("delivered_answer_ids") or {}
        out = []
        for q in self.all_qids():
            if q in self.held_qids:
                continue
            a = self.read_answer(q)
            if not a:
                continue
            if q not in dl:
                out.append((q, a, False))
            elif q in ver:
                if ver[q] != self.answer_version(a):
                    out.append((q, a, True))
            elif a.get("corrects"):   # 旧版驱动只记了问题号：带 corrects 的答案是送达后才改的
                out.append((q, a, True))
        return out

    def answer_texts(self, items):
        out = []
        for q, a, corr in items:
            if corr:
                out.append(f"[指挥者更正 {q}] 指挥者改了对 {q} 的答复，以这条为准（替换之前的答复；已按旧答复做的部分如受影响请改正）：{a['answer']}")
            else:
                out.append(f"[指挥者答复 {q}] {a['answer']}")
        return out

    def log_delivered(self, items, via):
        corr = [q for q, _, c in items if c]
        if corr:
            self.log("answer", f"改答更正 {', '.join(corr)} 已送达（{via}）")

    def check_answers(self):
        items = self.undelivered_answers()
        if not items:
            pend = self.unanswered()
            if pend != (self.st.get("pending_questions") or []):
                self.touch(pending_questions=pend)
            return
        if self.turn_id:
            if self.answer_steer_failed_gen == self.turn_gen:
                return   # 本轮插话已失败过（如压缩轮次不可插话）：不每 0.5 秒重试，等本轮结束后作为下一轮输入送达
            ok = self.steer(self.answer_texts(items), "答复")
            if ok:
                self.mark_delivered([(q, a) for q, a, _ in items])
                self.log_delivered(items, "插话")
            else:
                self.answer_steer_failed_gen = self.turn_gen
            return
        if self.retry_at or self.need_server_restart:
            return
        if self.unanswered_blocking():
            return   # 还有阻塞问题没答，等齐了一起送
        self.start_turn(self.collect_deliverables(idle=True), "指挥者答复")

    # ------------------------------------------------------------------ 作业
    def job_alive(self, job):
        """True=还在，False=已结束，None=无法判断。"""
        if job.get("kind") == "pid":
            try:
                pid = int(job["id"])
            except (TypeError, ValueError):
                return False
            cur = C.proc_starttime(pid)
            if cur is None or C.proc_state(pid) == "Z":
                return False
            if job.get("start") and str(cur) != str(job["start"]):
                return False
            return True
        s = C.slurm_job_state(job.get("id"))
        return {"alive": True, "ended": False}.get(s)

    def job_message(self, job):
        sec = now() - float(job.get("since") or now())
        dur = f"{int(sec)} 秒" if sec < 60 else C.fmt_duration(sec)
        lp = job.get("log_path")
        lines = C.tail_lines(lp, 30, max_bytes=64 * 1024) if lp else []
        tail = "\n".join(lines)
        if len(tail) > 3000:
            tail = "…" + tail[-3000:]
        hint = ""
        if job.get("done_hint") and lp:
            found = any(job["done_hint"] in x for x in C.tail_lines(lp, 0, max_bytes=256 * 1024))
            hint = f"日志末尾{'出现' if found else '没有出现'}完成标志“{job['done_hint']}”。"
        extra = ""
        if job.get("kind") == "slurm":
            try:
                r = subprocess.run(["sacct", "-j", str(job["id"]), "-X", "-n", "-o", "State,ExitCode"],
                                   capture_output=True, text=True, timeout=15)
                if r.stdout.strip():
                    extra = f"sacct：{clip1(r.stdout, 100)}。"
            except Exception:
                pass
        return (f"[驱动] 你交给驱动等待的作业 {job.get('kind')} {job.get('id')} 已结束（等待了 {dur}）。{extra}{hint}"
                f"日志 {lp} 末尾：\n```\n{tail or '（日志为空或不存在）'}\n```\n请检查结果并继续；全部完成后写汇报并调用 report_done。")

    def check_job(self):
        job = self.st.get("waiting_job")
        if not job or now() < self.job_next_poll:
            return
        poll = float(self.pol("slurm_poll_sec") if job.get("kind") == "slurm" else self.pol("job_poll_sec"))
        self.job_next_poll = now() + poll
        alive = self.job_alive(job)
        self.job_unknown = self.job_unknown + 1 if alive is None else 0
        if alive is None and self.job_unknown >= 30 and not self.turn_id:
            self.job_unknown = 0
            self.save(waiting_job=None)   # 驱动判断不了：把作业交还给 Codex（还在跑就让它重新调用 wait_for_job）
            self.log("job_unknown", f"{job.get('kind')} {job.get('id')} 连续 30 次无法判断是否结束（squeue 出错？），开一轮让 Codex 自己检查")
            self.start_turn([f"[驱动] 驱动连续 30 次无法判断你交给它等待的作业 {job.get('kind')} {job.get('id')} 是否结束"
                             f"（squeue/进程查询出错）。请自己检查一次（日志 {job.get('log_path')}）：还在跑就再次调用 wait_for_job "
                             "后结束本轮；已结束就继续后面的步骤。"], "作业状态无法判断")
            return
        if alive is False:
            msg = self.job_message(job)
            self.log("job_end", f"{job.get('kind')} {job.get('id')} 已结束")
            self.save(waiting_job=None)
            if self.turn_id:
                if not self.steer([msg], "作业结束"):
                    self.notes_for_next_turn.append(msg)
            else:
                self.start_turn([msg] + self.collect_deliverables(idle=True), "作业结束")
            return
        exp = job.get("expected_minutes")
        if alive is not False and exp and not job.get("overdue_sent") and not self.turn_id:
            lim = max(float(exp) * float(self.pol("job_overdue_factor")), float(exp) + 30) * 60
            if now() - float(job["since"]) > lim:
                job["overdue_sent"] = True
                self.save(waiting_job=job)
                self.log("job_overdue", f"{job['kind']} {job['id']} 超过预计时间")
                lp = job.get("log_path")
                tail = "\n".join(C.tail_lines(lp, 15, max_bytes=32 * 1024)) if lp else ""
                self.start_turn([f"[驱动] 作业 {job['kind']} {job['id']} 已运行 {C.fmt_duration(now() - float(job['since']))}，"
                                 f"超过预计的 {exp} 分钟。日志末尾：\n```\n{tail[-2000:]}\n```\n判断是否正常：正常就再次调用 "
                                 "wait_for_job（给新的预计时间）后结束本轮；不正常就处理。"], "作业超时检查")

    # ------------------------------------------------------------------ 控制收件箱
    def ctl_files(self):
        d = os.path.join(self.run, "ctl")
        try:
            names = sorted(os.listdir(d))
        except FileNotFoundError:
            return []
        return [n for n in names if not n.startswith(".") and os.path.isfile(os.path.join(d, n))]

    def ctl_done(self, name):
        d = os.path.join(self.run, "ctl")
        try:
            os.replace(os.path.join(d, name), os.path.join(d, "done", name))
        except OSError:
            pass

    def read_ctl(self, name):
        try:
            with open(os.path.join(self.run, "ctl", name), encoding="utf-8") as f:
                return f.read()
        except OSError:
            return ""

    def process_ctl(self):
        names = self.ctl_files()
        if "stop" in names:   # stop 优先于积压的插话（每条插话最多等 30 秒，不能拖过 codexctl stop 的 60 秒宽限）
            reason = self.read_ctl("stop").strip() or "未说明原因"
            self.ctl_done("stop")
            self.request_stop(reason)
            return
        for name in names:
            if name == "interrupt":
                reason = self.read_ctl(name).strip()
                self.ctl_done(name)
                by_user = reason.startswith(USER_INTERRUPT_MARK)
                if by_user:
                    reason = reason[len(USER_INTERRUPT_MARK):].strip()
                if self.turn_id:
                    self.interrupt_requested = True
                    self.interrupt_source = "user" if by_user else "commander"
                    try:
                        self.srv.request("turn/interrupt", {"threadId": self.thread_id, "turnId": self.turn_id}, timeout=30)
                        self.log("interrupt", f"已打断第 {self.st.get('round')} 轮 {reason}")
                    except Exception as e:
                        self.log("interrupt", f"打断失败：{e}")
                else:
                    self.log("interrupt", "收到打断请求，但当前没有进行中的轮次")
                continue
            if name.startswith("steer-") and name not in self.steer_as_queue:
                if self.turn_id:
                    body = self.read_ctl(name)
                    user = is_user_ctl(name)
                    if user:   # 用户本人的插话：Codex 要能看出来（指挥者的插话保持原样，不加前缀）
                        body = USER_STEER_PREFIX + body.strip()
                    if self.steer([body], "用户插话" if user else "插话", files=[name]):
                        self.ctl_done(name)
                        self.event("steer_ack", f"{'用户' if user else ''}插话已送达第 {self.st.get('round')} 轮："
                                                f"{clip1(body, 80)}", wake=False)
                    else:
                        self.steer_as_queue.add(name)
                else:
                    self.steer_as_queue.add(name)
        if not self.turn_id and not self.retry_at and not self.need_server_restart and self.exit_code is None:
            if any(n.startswith("queue-") or n in self.steer_as_queue for n in self.ctl_files()):
                self.start_turn(self.collect_deliverables(idle=True), "排队消息")

    def steer(self, parts, what, files=None):
        """files：这次送达的控制文件名（ctl/ 下 steer-….md 的 basename），写进 deliver 记录的 extra.files 作送达回执。"""
        try:
            self.srv.request("turn/steer", {"threadId": self.thread_id, "expectedTurnId": self.turn_id,
                                            "input": text_input("\n\n".join(parts))}, timeout=30)
            self.log("steer", f"{what}已插入第 {self.st.get('round')} 轮：{clip1(parts[0], 120)}")
            body, n, cut = self.clip_feed("\n\n".join(parts), "max_input_chars")
            self.feed("driver", "deliver", body, via="steer", what=what, chars=n, truncated=cut, files=list(files or []))
            return True
        except (RpcError, TimeoutError, ConnectionError) as e:
            self.log("steer", f"{what}插话失败（{clip1(str(e), 120)}），改为下一轮送达")
            self.feed("driver", "warn", f"{what}插话失败（{clip1(str(e), 120)}），改为下一轮送达", via="steer", what=what)
            return False

    def collect_deliverables(self, idle):
        """本轮结束/空闲时要发给 Codex 的东西：未送达的答复、排队消息、没插进去的插话、积压的驱动通知。"""
        parts = []
        items = self.undelivered_answers()
        if items:
            parts += self.answer_texts(items)
            self.mark_delivered([(q, a) for q, a, _ in items])
            self.log_delivered(items, "新一轮输入")
        for name in self.ctl_files():
            if name.startswith("queue-") or (name.startswith("steer-") and (idle or name in self.steer_as_queue)):
                body = self.read_ctl(name).strip()
                if body:
                    if is_user_ctl(name):   # 用户本人的话，不再叠加「[指挥者插话] 」
                        pre = USER_STEER_PREFIX if name.startswith("steer-") else USER_QUEUE_PREFIX
                    else:
                        pre = "[指挥者插话] " if name.startswith("steer-") else "[指挥者排队消息] "
                    parts.append(pre + body)
                self.ctl_done(name)
                self.steer_as_queue.discard(name)
                self.log("queue", f"{name} 作为新一轮输入送达", files=[name])
        if self.notes_for_next_turn:
            parts += self.notes_for_next_turn
            self.notes_for_next_turn = []
        return parts

    def on_signal(self):
        """收到 SIGTERM/SIGINT：ctl/stop 在 = codexctl stop 超时后强杀（先投放 stop 再发信号）→ 按指挥者停止处理；
        否则是外部终止（interactive 作业到期/被取消、断线杀 srun 时 Slurm 对整个 cgroup 发 SIGTERM，30 秒后 SIGKILL），
        记为 lost（不是 stopped），由 codexctl wait 的监督按策略在新作业里自动续接或唤醒主会话。"""
        sig = self.sig_ext
        if os.path.isfile(os.path.join(self.run, "ctl", "stop")):
            reason = self.read_ctl("stop").strip() or "未说明原因"
            self.ctl_done("stop")
            self.request_stop(f"{reason}（codexctl stop 强制结束时收到 {sig}）")
            return
        self.external_exit(sig)

    def external_exit(self, sig):
        prev = self.st.get("status")
        prev = prev if prev in C.ACTIVE_STATUSES else "running"
        hi = C.host_info()
        job = hi["slurm_job"]
        cause = (f"驱动收到外部信号 {sig}（不是指挥者的 stop；多半是所在 Slurm 作业{(' ' + job + ' ') if job else ''}"
                 f"到期/被取消或断线）")
        lost = {"cause": cause, "detected_at": C.now_iso(), "detected_on": hi["host"], "verified": True,
                "prev_status": prev, "by": "driver", "signal": sig, "slurm_job": job, "pending": True,
                "round": self.st.get("round"), "turn_id": self.turn_id}
        self.log("signal", cause + "；状态记为 lost，交给 codexctl wait 按策略自动续接或唤醒")
        self.event("driver_signaled", cause, wake=False, signal=sig, slurm_job=job, prev_status=prev)
        self.finish("lost", 128 + int(getattr(signal, sig, signal.SIGTERM)), lost=lost, current=f"失联：{cause}")

    def request_stop(self, reason):
        self.stop_requested = True
        self.stop_reason = reason
        self.log("stop", f"收到停止请求：{reason}")
        if self.turn_id:
            try:
                self.srv.request("turn/interrupt", {"threadId": self.thread_id, "turnId": self.turn_id}, timeout=15)
                t_end = now() + 15
                while now() < t_end and self.turn_id:
                    try:
                        msg = self.srv.notifications.get(timeout=0.5)
                    except queue.Empty:
                        continue
                    if msg.get("method") == "turn/completed" and (msg.get("params") or {}).get("threadId") == self.thread_id:
                        self.end_turn_cleanup()
                        break
                    if msg.get("method") == "__closed__":
                        break
            except Exception as e:
                self.log("stop", f"打断本轮失败（{e!r}），直接停")
        self.event("stopped", f"已停止：{reason}", wake=False)
        self.finish("stopped", 130)

    def check_blocked(self):
        hrs = float(self.pol("max_answer_wait_hours") or 0)
        if hrs <= 0 or self.turn_id or self.idle_since is None:
            return
        pend = self.unanswered_blocking()
        if pend and now() - self.idle_since > hrs * 3600:
            self.log("blocked", f"等回答超过 {hrs} 小时，驱动退出（{', '.join(pend)}）")
            self.event("blocked", f"等回答 {', '.join(pend)} 超过 {hrs} 小时，驱动已退出；回答后 codexctl resume",
                       question_ids=pend)
            self.finish("blocked", 2)

    # ------------------------------------------------------------------ 收尾
    def shutdown(self):
        try:
            self.expire_all_approvals("驱动退出，请求已失效")
        except Exception:
            pass
        if self.srv:
            try:
                rc = self.srv.stop(grace=5)
                self.log("appserver", f"app-server 已停止 rc={rc}")
            except Exception:
                pass


# ======================================================================= 工作协议
def _sh(s):
    import shlex
    return shlex.quote(str(s))


def render_protocol(task_id, task_dir, workdir, slurm, platform=None):
    """protocol.md → 注入的 developerInstructions。条件段：<!--slurm-->…<!--/slurm-->（有 Slurm 才保留）、
    <!--noslurm-->、<!--linux-->、<!--mac-->；占位符 {task_id} {task_dir} {workdir} {write_scope} {detach}。
    $CODEXD_HOME/protocol.local.md 存在时原样附在最后（codexd 只读它）。"""
    platform = platform or sys.platform
    with open(os.path.join(HERE, "protocol.md"), encoding="utf-8") as f:
        t = f.read()
    keep = {"slurm": bool(slurm), "noslurm": not slurm, "linux": platform.startswith("linux"),
            "mac": platform == "darwin"}
    t = re.sub(r"<!--(\w+)-->(.*?)<!--/\1-->", lambda mm: mm.group(2) if keep.get(mm.group(1)) else "", t, flags=re.S)
    t = re.sub(r"\n{3,}", "\n\n", t)
    scope = f"工作目录 {workdir} 中任务卡允许写的路径（任务卡没写时为整个工作目录）"
    detach = f"{_sh(sys.executable)} {_sh(DETACH)}"
    t = (t.replace("{task_id}", task_id).replace("{task_dir}", task_dir).replace("{write_scope}", scope)
         .replace("{workdir}", workdir).replace("{detach}", detach))
    local = os.path.join(C.codexd_home(), "protocol.local.md")
    try:
        with open(local, encoding="utf-8") as f:
            extra = f.read().strip()
    except OSError:
        extra = ""
    if extra:
        t = t.rstrip() + "\n\n## 用户补充约定（protocol.local.md）\n\n" + extra + "\n"
    return t


# ======================================================================= 入口
def parse_args(argv=None):
    ap = argparse.ArgumentParser(description="Codex 任务驱动（codexd）")
    ap.add_argument("task_dir", nargs="?")
    ap.add_argument("--resume", action="store_true")
    ap.add_argument("--model")
    ap.add_argument("--effort")
    ap.add_argument("--plan-only", action="store_true")
    ap.add_argument("--sandbox", choices=SANDBOX_MODES)
    ap.add_argument("--approval", choices=APPROVAL_POLICIES)
    ap.add_argument("--approvals-reviewer", dest="approvals_reviewer", choices=APPROVALS_REVIEWERS)
    ap.add_argument("--prompt")
    ap.add_argument("--workdir")
    a = ap.parse_args(argv)
    if not a.task_dir:
        ap.error("需要 task_dir")
    return a


def main(argv=None):
    a = parse_args(argv)
    d = Driver(a)

    def on_sig(signum, frame):
        d.sig_ext = d.sig_ext or signal.Signals(signum).name
    signal.signal(signal.SIGTERM, on_sig)
    signal.signal(signal.SIGINT, on_sig)
    signal.signal(signal.SIGHUP, signal.SIG_IGN)
    code = 1
    try:
        code = d.main()
    except Stop:
        code = d.exit_code if d.exit_code is not None else 1
    except SystemExit as e:
        code = e.code if isinstance(e.code, int) else 1
    except BaseException as e:   # 驱动自身异常
        tb = traceback.format_exc()
        sys.stderr.write(tb)
        try:
            d.st.update({"status": "failed", "exit_code": 1, "driver_exited_at": C.now_iso(),
                         "error": {"class": "other", "message": f"驱动异常：{e!r}", "at": C.now_iso(),
                                   "traceback_tail": tb.strip().splitlines()[-3:]}})
            if d.st.get("task_id"):
                d.save()
            d.log("crashed", f"驱动异常：{e!r}")
            d.event("crashed", f"驱动自身异常：{clip1(repr(e), 200)}（见 run/driver.log）")
        except Exception:
            pass
        code = 1
    finally:
        d.shutdown()
        d.log("exit", f"驱动退出 code={code}")
    return code


if __name__ == "__main__":
    sys.exit(main())
