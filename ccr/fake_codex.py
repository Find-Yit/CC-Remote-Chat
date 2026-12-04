"""fake 模式（--fake）的假 codexd 任务（SPEC §17.3）：FakeCodex 不读写任何文件，按时间吐出一套完整的 feed，codex_ctl 回写相应记录。

单独成文件：服务器上的 agent 源码经 ssh 参数整段传过去（ccr/agent_link.py，压缩后也有 120 KB 上限），fake 专用的代码不必发过去；
fake 模式下 agent 是按文件路径在本机运行的，node_agent._fake_codex_cls() 按路径加载本文件（python3 -I 不把脚本目录放进 sys.path）。
只用标准库，不 import ccr 里的模块（加载方式同上）；下面三个常量必须与 node_agent 的同名常量一致（tests/test_codex.py 核对）。
"""
import os
import threading
import time

CODEX_FAKE_TASK = "fake_codex_demo"
CODEX_CTL_BY = "用户"
CODEX_ENDED = ("done", "failed", "stopped", "blocked", "lost")


def _codex_iso(t):
    lt = time.localtime(t)
    off = lt.tm_gmtoff if lt.tm_gmtoff is not None else 0
    sign = "+" if off >= 0 else "-"
    off = abs(off)
    return "%s.%03d%s%02d:%02d" % (time.strftime("%Y-%m-%dT%H:%M:%S", lt), int((t % 1) * 1000), sign,
                                   off // 3600, (off % 3600) // 60)


FAKE_CX_DIFF1 = ("--- /dev/null\n+++ b/durfmt.py\n@@ -0,0 +1,14 @@\n+\"\"\"时长字符串与秒数互转（fake 演示）。\"\"\"\n+import re\n+\n"
                 "+_UNITS = {\"d\": 86400, \"h\": 3600, \"m\": 60, \"s\": 1}\n+\n+\n+def parse(s):\n"
                 "+    total = 0\n+    for n, u in re.findall(r\"(\\d+)([dhms])\", s):\n+        total += int(n) * _UNITS[u]\n"
                 "+    return total\n+\n+\n+def format(sec):\n+    return \"%ds\" % sec\n")
FAKE_CX_DIFF2 = ("--- a/durfmt.py\n+++ b/durfmt.py\n@@ -12,3 +12,9 @@ def parse(s):\n \n def format(sec):\n"
                 "-    return \"%ds\" % sec\n+    out = []\n+    for u, n in _UNITS.items():\n+        q, sec = divmod(sec, n)\n"
                 "+        if q:\n+            out.append(\"%d%s\" % (q, u))\n+    return \"\".join(out) or \"0s\"\n")
FAKE_CX_DIFF3 = ("--- a/durfmt.py\n+++ b/durfmt.py\n@@ -7,6 +7,8 @@ _UNITS = {\"d\": 86400, \"h\": 3600, \"m\": 60, \"s\": 1}\n"
                 " def parse(s):\n+    if not re.fullmatch(r\"(\\d+[dhms])+\", s or \"\"):\n+        raise ValueError(\"非法时长：%r\" % (s,))\n"
                 "     total = 0\n")
FAKE_CX_FAIL_OUT = ("F.\n=================================== FAILURES ===================================\n"
                    "_________________________________ test_format _________________________________\n\n"
                    "    def test_format():\n>       assert durfmt.format(5400) == \"1h30m\"\nE       AssertionError: assert '5400s' == '1h30m'\n\n"
                    "test_durfmt.py:9: AssertionError\n=========================== short test summary info ============================\n"
                    "FAILED test_durfmt.py::test_format - AssertionError: assert '5400s' == '1h30m'\n1 failed, 1 passed in 0.05s\n")


class FakeCodex(object):
    """fake 模式（--fake）的假 codexd 任务：不读写任何文件，按时间吐出一套完整的 feed；codex_ctl 回写相应记录。
    CCR_FAKE_CODEX_SPEED（默认 1）：时间倍率（测试用 0.05 加速）。"""

    def __init__(self, sid, home):
        # ctl() 在 agent 的异步线程里跑、tick() 在 codex 线程里跑，两边都改 out / seq / sched / state
        self.lock = threading.RLock()
        self.sid = sid
        self.task_dir = home.rstrip("/") + "/codex-demo/%s/%s" % (sid, CODEX_FAKE_TASK)
        self.workdir = home.rstrip("/") + "/codex-demo/%s/wd" % sid
        try:
            self.speed = max(0.001, float(os.environ.get("CCR_FAKE_CODEX_SPEED") or 1.0))
        except ValueError:
            self.speed = 1.0
        self.seq = 0
        self.round = 0
        self.turn = None
        self.thread = "fake0000-0000-7000-8000-%s" % sid[1:13]
        self.sub_thread = "fake0000-0000-7000-9000-%s" % sid[1:13]
        self.sched = []          # [(due, 序号, fn, args, ctl)]
        self.nsched = 0
        self.cur_t = None
        self.out = []
        self.state_dirty = True
        self.idle = False        # 被打断后空闲（等插话 / 排队消息）
        self.finishing = False   # 已进入收尾流程（回答之后 / 打断后又收到消息）
        self.queued = []         # 排队消息（本轮结束后送达）
        self.answered = set()
        self.approval_n = 0
        self.decided = {}        # aid → decision（用户在面板里点的）
        self.decisions = 0
        self.items = 0
        self.tokens = 0
        self.turn_t0 = None
        now = time.time()
        self.last_hb = now
        self.state = {"task_id": CODEX_FAKE_TASK, "status": "starting", "round": 0, "thread_id": None, "turn_id": None,
                      "model": "gpt-6.2-sol", "effort": "high", "profile": None, "plan_only": False,
                      "workdir": self.workdir, "current": "启动中", "last_progress": None,
                      "tokens": {"total": 0, "last": 0, "context_window": 475000}, "error": None, "waiting_job": None,
                      "outcome": None, "summary": None, "files_modified": [], "pending_questions": [],
                      "started_at": _codex_iso(now), "updated_at": _codex_iso(now), "last_event_at": _codex_iso(now),
                      "heartbeat_at": _codex_iso(now), "driver_host": "node01", "subthreads": 0,
                      # 通用版 codexd 记的沙箱 / 审批策略 / 审查者（面板头部 chip，§17.8）：启动时没指定 = 沿用 Codex 配置，
                      # effective_* = thread/start 响应里实际生效的
                      "sandbox": None, "approval_policy": None, "approvals_reviewer": None,
                      "effective_sandbox": "workspaceWrite", "effective_network_access": False,
                      "effective_approval_policy": "on-request", "effective_approvals_reviewer": "user"}
        # CCR_FAKE_CODEX_HISTORY=n：开头先有 n 条「更早的记录」（演示 / 自测首次加载只推末尾几十条，其余按需 GET）
        try:
            hist = min(5000, max(0, int(os.environ.get("CCR_FAKE_CODEX_HISTORY") or 0)))
        except ValueError:
            hist = 0
        for i in range(hist):
            self.rec("driver", "info", "（演示）更早的记录 %d / %d" % (i + 1, hist))
        self.script_intro()

    # ------------------------------------------------------------ 基本
    def at(self, delay, fn, *args, **kw):
        """delay 秒（乘 speed）后执行 fn(*args)。ctl=True：用户操作引起的（打断时不取消）。"""
        self.nsched += 1
        base = self.cur_t if self.cur_t is not None else time.time()   # 剧本里的后续步骤按「计划时刻」排（加速时顺序不乱）
        self.sched.append((base + delay * self.speed, self.nsched, fn, args, bool(kw.get("ctl"))))

    def cancel_script(self):
        self.sched = [x for x in self.sched if x[4]]

    def st(self, **kw):
        self.state.update(kw)
        self.state["updated_at"] = _codex_iso(time.time())
        self.state_dirty = True

    def rec(self, actor, kind, text="", extra=None, thread=None):
        self.seq += 1
        now = time.time()
        r = {"v": 1, "ts": _codex_iso(now), "seq": self.seq, "task": CODEX_FAKE_TASK, "round": self.round,
             "turn_id": self.turn, "thread_id": thread or (self.thread if self.round else None), "actor": actor,
             "kind": kind, "text": text, "extra": extra or {}}
        self.out.append(r)
        self.st(last_event_at=r["ts"])
        return r

    def item(self, prefix="exec"):
        self.items += 1
        return "%s-fake-%04d" % (prefix, self.items)

    def usage(self, last):
        self.tokens += last
        self.rec("codex", "token_usage", "", {"total": self.tokens, "last": last, "last_input": last - 300,
                                              "last_cached_input": max(0, last - 2000), "last_output": 300,
                                              "last_reasoning": 120, "context_window": 475000, "during_hold": False})
        self.st(tokens={"total": self.tokens, "last": last, "context_window": 475000})

    def state_change(self, to, current):
        frm = self.state.get("status")
        self.rec("driver", "state_change", "%s → %s" % (frm, to), {"from": frm, "to": to, "current": current})
        self.st(status=to, current=current, prev_status=frm)

    def turn_start(self, why, text):
        self.round += 1
        self.turn = "fake-turn-%04d" % self.round
        self.turn_t0 = time.time()
        self.st(round=self.round, turn_id=self.turn, thread_id=self.thread)
        self.rec("driver", "turn_start", text, {"why": why, "input_chars": len(text), "truncated": False,
                                                "model": "gpt-6.2-sol", "effort": "high"})

    def turn_end(self, status="completed"):
        dur = int((time.time() - (self.turn_t0 or time.time())) * 1000)
        self.rec("codex", "turn_end", "第 %d 轮结束：%s" % (self.round, status),
                 {"status": status, "duration_ms": dur, "error": None, "why": None, "compaction": False})
        self.turn = None
        self.st(turn_id=None)

    def command(self, cmd, out, code, dur, thread=None, actor="codex"):
        iid = self.item()
        self.rec(actor, "command_start", cmd, {"cwd": self.workdir, "item_id": iid}, thread=thread)
        self.st(current="正在运行 " + cmd[:80])
        self.at(dur / 1000.0, self._command_end, cmd, out, code, dur, iid, thread, actor)

    def _command_end(self, cmd, out, code, dur, iid, thread, actor):
        self.rec(actor, "command_end", out, {"command": cmd, "exit_code": code,
                                             "status": "completed" if code == 0 else "failed", "duration_ms": dur,
                                             "output_chars": len(out), "truncated": False, "item_id": iid},
                 thread=thread)

    def progress(self, step, note):
        self.rec("codex", "tool_call", "[%s] %s" % (step, note),
                 {"tool": "progress", "name": "report_progress", "call_id": self.item(),
                  "args": {"step": step, "note": note}})
        self.st(last_progress="[%s] %s" % (step, note))

    def file_change(self, kind, diff):
        p = self.workdir + "/durfmt.py"
        self.rec("codex", "file_change", "%s %s" % (kind, p),
                 {"changes": [{"path": p, "kind": kind}], "diff": diff, "truncated": False, "item_id": self.item("call")})
        fm = list(self.state.get("files_modified") or [])
        if "durfmt.py" not in fm:
            fm.append("durfmt.py")
        self.st(files_modified=fm)

    # ------------------------------------------------------------ 剧本
    def script_intro(self):
        a = self.at
        a(0.0, self.rec, "driver", "start", "驱动启动（新会话）",
          {"pid": 4242, "host": "node01", "resume": False, "profile": None, "model": "gpt-6.2-sol", "effort": "high",
           "workdir": self.workdir, "reasoning_summary": "detailed", "stream_deltas": False})
        a(0.2, self.rec, "commander", "start", "按任务卡 %s/task.md 执行" % self.task_dir,
          {"model": "gpt-6.2-sol", "effort": "high", "profile": None, "workdir": self.workdir, "by": "Opus"})
        a(0.6, self.rec, "driver", "info", "app-server pid=4243 初始化 1.2s codexd/0.171.0", {"log_kind": "appserver"})
        a(0.9, self._intro_turn)
        a(2.5, self.rec, "codex", "agent_message", "我先读任务卡和决定记录，确认改动范围和验收标准。",
          {"phase": "commentary", "chars": 26, "truncated": False, "item_id": "msg-fake-1"})
        a(4.0, self.rec, "codex", "reasoning",
          "**Reading the task card**\n\nThe task asks for parse() and format() helpers for duration strings such as "
          "1h30m. I should check the acceptance tests first.", {"source": "summary", "summary_parts": 1,
                                                                 "content_parts": 0, "truncated": False})
        a(5.0, self.command, "/usr/bin/bash -lc 'cat ../task.md ../decisions.md'",
          "# 任务卡：durfmt\n\n实现 parse(s) -> int 与 format(sec) -> str，例如 parse('1h30m') == 5400。\n\n## 验收\n"
          "python3 -m pytest -q 全部通过。\n", 0, 600)
        a(6.0, self.usage, 21214)
        a(7.0, self.progress, "1", "开始实现 durfmt.py 的两个接口，先完成有效输入的解析和格式化。")
        a(8.5, self.file_change, "add", FAKE_CX_DIFF1)
        a(10.0, self.command, "/usr/bin/bash -lc 'python3 -m pytest -q'", FAKE_CX_FAIL_OUT, 1, 2900)
        a(13.5, self.rec, "codex", "reasoning",
          "**Fixing format()**\n\nformat() just prints seconds; it must emit the largest units first.",
          {"source": "summary", "summary_parts": 1, "content_parts": 0, "truncated": False})
        a(14.5, self.file_change, "update", FAKE_CX_DIFF2)
        a(15.5, self._sub_start)
        a(16.0, self.rec, "codex_subagent", "turn_start", "核对 parse / format 的边界用例（空串、0、负数）", {},
          self.sub_thread)
        a(17.0, self.rec, "codex_subagent", "agent_message", "我检查一下空字符串和 0 秒的行为。",
          {"phase": "commentary", "chars": 17, "truncated": False}, self.sub_thread)
        a(17.5, self.command, "/usr/bin/bash -lc \"python3 -c 'import durfmt; print(durfmt.format(0))'\"", "0s\n", 0,
          500, self.sub_thread, "codex_subagent")
        a(19.0, self.rec, "codex_subagent", "turn_end", "子代理本轮结束：completed",
          {"status": "completed", "duration_ms": 3000, "error": None}, self.sub_thread)
        a(19.5, self.rec, "codex", "subagent", "子代理完成：edge_cases",
          {"activity": "completed", "agent_thread_id": self.sub_thread, "agent_path": "/root/edge_cases"})
        a(20.0, self.rec, "codex", "agent_message", "我想装 hypothesis 做属性测试，这条命令要联网，需要你批准。",
          {"phase": "commentary", "chars": 28, "truncated": False, "item_id": "msg-fake-a"})
        a(20.5, self._request_approval)

    # 命令审批（通用版 codexd，SPEC §17.8）：Codex 请求执行一条要联网的命令 → waiting_approval → 用户在面板里点
    APPROVE_CMD = "/usr/bin/bash -lc 'python3 -m pip install --user hypothesis'"
    DECISIONS = ["accept", "acceptForSession", "decline", "cancel"]

    def _request_approval(self):
        iid = self.item()
        self.approval_n += 1
        aid = "A%d" % self.approval_n
        self.rec("codex", "approval", "请求执行命令：python3 -m pip install --user hypothesis",
                 {"aid": aid, "method": "item/commandExecution/requestApproval", "command": self.APPROVE_CMD,
                  "cwd": self.workdir, "reason": "安装 hypothesis 做属性测试（需要联网，超出沙箱的网络权限）",
                  "decisions": list(self.DECISIONS), "item_id": iid, "thread_id": self.thread})
        self.state_change("waiting_approval", "等待批准 %s：pip install hypothesis" % aid)
        self.st(pending_approvals=[aid])

    def _after_approval(self, decision):
        """用户点了批准 / 拒绝之后：批准 → 跑这条命令再继续；拒绝 → 换做法继续；拒绝并打断 → 本轮结束（空闲）。"""
        if decision == "cancel":
            self.cancel_script()
            self.turn_end("interrupted")
            self.idle = True
            self.state_change("running", "已拒绝并打断本轮，等待插话或排队消息")
            return
        self.state_change("running", "继续第 %d 轮" % self.round)
        if decision in ("accept", "acceptForSession"):
            self.command(self.APPROVE_CMD, "Collecting hypothesis\nSuccessfully installed hypothesis-6.112.0\n", 0, 2500)
            off = 3.0
        else:
            self.rec("codex", "agent_message", "好，不装 hypothesis。我改用手写的边界用例继续。",
                     {"phase": "commentary", "chars": 20, "truncated": False})
            off = 1.0
        self.script_part2(off)

    def script_part2(self, off):
        a = lambda d, *x: self.at(off + d, *x)   # noqa: E731  剧本的后半段（打断时取消，同 _finish）
        a(0.5, self.command, "/usr/bin/bash -lc 'python3 -m pytest -q'", "..\n2 passed in 0.04s\n", 0, 1800)
        a(3.0, self.usage, 23780)
        a(3.5, self.progress, "2", "有效输入的检查都通过了；需要确认非法输入的处理方式。")
        a(4.5, self.rec, "codex", "agent_message", "有效输入的 2 项检查都通过了。我向指挥者确认非法输入的处理方式。",
          {"phase": "commentary", "chars": 33, "truncated": False, "item_id": "msg-fake-2"})
        a(5.5, self._ask)

    def _intro_turn(self):
        self.rec("driver", "info", "新会话 %s model=gpt-6.2-sol effort=high" % self.thread, {"log_kind": "thread"},
                 thread=self.thread)
        self.round = 1
        self.state_change("running", "第 1 轮（首轮）")
        self.round = 0
        self.turn_start("首轮", "[驱动] 按任务卡 %s/task.md 执行（先读 task.md 与 decisions.md）" % self.task_dir)

    def _sub_start(self):
        self.rec("codex", "subagent", "派出子代理：edge_cases（核对边界用例）",
                 {"activity": "started", "agent_thread_id": self.sub_thread, "agent_path": "/root/edge_cases",
                  "model": "gpt-6.2-sol", "effort": "medium"})
        self.st(subthreads=1)

    QUESTION = "遇到非法输入时（例如 parse('abc')、parse('')、format(-1)），parse 和 format 应抛出 ValueError，还是返回 None？"
    OPTIONS = ["A：两项接口均抛出 ValueError。", "B：两项接口均返回 None。"]

    def _ask(self):
        q = {"question": self.QUESTION, "options": self.OPTIONS, "recommend": "A",
             "why": "调用者能直接看到非法输入导致的失败，成功返回值仍分别是 int 和 str。",
             "impact": "选择会确定接口的失败行为、返回类型和对应的单元测试断言。"}
        self.rec("codex", "tool_call", "（阻塞）" + self.QUESTION,
                 {"tool": "ask", "name": "ask_commander", "call_id": self.item(), "args": {"blocking": True, "questions": [q]}})
        self.rec("codex", "question", self.QUESTION, dict(q, qid="Q1", blocking=True, from_subagent=False))
        self.state_change("waiting_answer", "等待回答 Q1")
        self.st(pending_questions=["Q1"])

    def _finish(self, answer=None):
        """回答之后（或打断后又收到消息）：继续干活 → 本轮结束 → [送达排队消息] → done。"""
        if self.finishing:
            return
        self.finishing = True
        a = self.at
        if answer is not None:
            a(2.0, self.rec, "codex", "agent_message", "收到回答：%s 按这个实现非法输入的处理。" % answer[:60],
              {"phase": "commentary", "chars": 20, "truncated": False})
        a(3.0, self.file_change, "update", FAKE_CX_DIFF3)
        a(4.0, self.command, "/usr/bin/bash -lc 'python3 -m pytest -q'", "....\n4 passed in 0.05s\n", 0, 1600)
        a(6.5, self.usage, 24031)
        a(7.0, self.rec, "codex", "tool_call", "完成：succeeded",
          {"tool": "done", "name": "report_done", "call_id": self.item(),
           "args": {"outcome": "succeeded", "summary": "durfmt 已实现。", "files_modified": ["durfmt.py"]}})
        a(8.0, self.rec, "codex", "agent_message",
          "已完成 `durfmt.py`：\n\n- `parse('1h30m') == 5400`\n- `format(5400) == '1h30m'`\n- 非法输入抛出 `ValueError`\n\n"
          "`python3 -m pytest -q`：4 passed。", {"phase": "final_answer", "chars": 80, "truncated": False})
        a(8.5, self._turn_over)

    def _turn_over(self):
        self.turn_end("completed")
        if self.queued:
            msgs, self.queued = self.queued, []
            text = "\n\n".join("[用户排队消息] " + m for m in msgs)
            self.turn_start("排队消息", text)
            self.rec("driver", "deliver", "排队消息已送达（新一轮）", {"via": "turn/start", "what": "queue", "count": len(msgs)})
            self.at(1.5, self.rec, "codex", "agent_message", "收到排队消息：「%s」。已记下，会写进汇报。" % msgs[-1][:60],
                    {"phase": "commentary", "chars": 20, "truncated": False})
            self.at(2.5, self._turn_over)
            return
        self.at(0.5, self._done)

    def _done(self):
        self.rec("driver", "info", "codex_report.r%d.md（Codex 自己写的）" % self.round, {"log_kind": "report"})
        summary = "已实现 durfmt.py 的 parse 与 format。非法输入按 Q1 的回答处理，测试 4 项全部通过。无剩余事项。"
        self.state_change("done", "完成（succeeded）")
        self.rec("driver", "done", summary, {"outcome": "succeeded", "files_modified": ["durfmt.py"],
                                             "pending_questions": []})
        self.rec("driver", "exit", "驱动退出 code=0", {"log_kind": "exit"})
        self.st(outcome="succeeded", summary=summary, files_modified=["durfmt.py"], pending_questions=[],
                exit_code=0, driver_exited_at=_codex_iso(time.time()))

    # ------------------------------------------------------------ tick / ctl
    def tick(self, now):
        with self.lock:
            return self._tick(now)

    def _tick(self, now):
        for _ in range(1000):
            due = [x for x in self.sched if x[0] <= now]
            if not due:
                break
            x = min(due)
            self.sched = [y for y in self.sched if y is not x]
            self.cur_t = x[0]
            try:
                x[2](*x[3])
            finally:
                self.cur_t = None
        if self.state.get("status") not in CODEX_ENDED and now - self.last_hb >= max(1.0, 30 * self.speed):
            self.last_hb = now
            self.st(heartbeat_at=_codex_iso(now))
        out, self.out = self.out, []
        st = None
        if self.state_dirty:
            self.state_dirty = False
            st = dict(self.state)
        return out, st

    def ctl(self, action, text, qid):
        with self.lock:
            return self._ctl(action, text, qid)

    def approve(self, aid, decision):
        """codexctl approve --by 用户 <task> A<n> <decision> 的 fake 回写（§17.8）：退出码 0 / 2 参数错误 / 3 已决定或已失效。"""
        with self.lock:
            pending = list(self.state.get("pending_approvals") or [])
            if aid in self.decided:
                return {"rc": 3, "stdout": "", "stderr": "codexctl approve：%s 已经决定过（fake）\n" % aid}
            if aid not in pending:
                return {"rc": 3, "stdout": "", "stderr": "codexctl approve：%s 不在待批列表里（已失效，fake）\n" % aid}
            if decision not in self.DECISIONS:
                return {"rc": 2, "stdout": "", "stderr": "codexctl approve：这个请求不接受 %s\n" % decision}
            self.decided[aid] = decision
            self.rec("commander", "approval_decision", "", {"aid": aid, "decision": decision, "by": CODEX_CTL_BY})
            self.st(pending_approvals=[x for x in pending if x != aid])
            self.at(0.6, self._after_approval, decision, ctl=True)
            # 与通用版 codexctl 同格式：决定文件在 $CODEXD_HOME/approvals/<任务键>/（§17.8）
            return {"rc": 0, "stdout": "已投放 ~/.codexd/approvals/%s/%s.json，记为 decisions.md U%d\n"
                    % (CODEX_FAKE_TASK, aid, len(self.decided)), "stderr": ""}

    def _ctl(self, action, text, qid):
        status = self.state.get("status")
        ended = status in CODEX_ENDED
        warn = "\n注意：驱动当前不在运行（status=%s），%s要等 codexctl resume 后才会被处理" % (
            status, "打断请求" if action == "interrupt" else "这条消息")
        if action == "answer":
            if qid in self.answered:
                return {"rc": 3, "stdout": "", "stderr": "codexctl answer：%s 已经回答过（fake）；要改答案加 --force\n" % qid}
            if qid not in (self.state.get("pending_questions") or []):
                return {"rc": 2, "stdout": "", "stderr": "codexctl answer：任务 %s 没有问题 %s（待答：无）\n" % (CODEX_FAKE_TASK, qid)}
            self.answered.add(qid)
            self.decisions += 1
            self.rec("commander", "answer", text, {"by": CODEX_CTL_BY, "qid": qid, "decision_id": "D%d" % self.decisions,
                                                   "question": self.QUESTION[:300], "overwrite": False})
            self.st(pending_questions=[x for x in self.state.get("pending_questions") or [] if x != qid])
            self.at(0.6, self._answered, qid, text, ctl=True)
            return {"rc": 0, "stdout": "已回答 %s %s，记为 decisions.md D%d\n" % (CODEX_FAKE_TASK, qid, self.decisions),
                    "stderr": ""}
        path = "%s/run/ctl/%s-%s.md" % (self.task_dir, action, time.strftime("%Y%m%dT%H%M%S"))
        if action == "interrupt":
            path = "%s/run/ctl/interrupt" % self.task_dir
        self.rec("commander", action, text or "", {"by": CODEX_CTL_BY, "file": os.path.basename(path)})
        stdout = "已投放 %s\n" % path + (warn.lstrip("\n") + "\n" if ended else "")
        if ended:
            return {"rc": 0, "stdout": stdout, "stderr": ""}
        if action == "steer":
            self.at(2.0, self._deliver_steer, text, ctl=True)
        elif action == "queue":
            if self.idle:
                self.idle = False
                self.at(1.0, self._idle_message, "queue", text, ctl=True)
            else:
                self.queued.append(text)
        elif action == "interrupt":
            self.at(1.0, self._interrupted, ctl=True)
        return {"rc": 0, "stdout": stdout, "stderr": ""}

    def _answered(self, qid, text):
        self.rec("driver", "tool_result", "%s 的回答已作为工具结果送达 Codex" % qid, {"tool": "ask_commander", "qid": qid})
        if self.state.get("status") == "waiting_answer":
            self.state_change("running", "继续第 %d 轮" % self.round)
        self.idle = False
        self._finish(text)

    def _deliver_steer(self, text):
        if self.idle:
            self.idle = False
            self._idle_message("steer", text)
            return
        self.rec("driver", "deliver", "插话已送达（turn/steer）", {"via": "turn/steer", "what": "steer"})
        self.at(1.0, self.rec, "codex", "agent_message", "收到你的插话：「%s」。我会按这个调整接下来的步骤。" % text[:60],
                {"phase": "commentary", "chars": 20, "truncated": False}, ctl=True)

    def _idle_message(self, what, text):
        """打断后空闲：插话 / 排队消息开新一轮，然后收尾到 done。"""
        prefix = "[用户插话] " if what == "steer" else "[用户排队消息] "
        if self.state.get("status") != "running":
            self.state_change("running", "第 %d 轮" % (self.round + 1))
        self.turn_start("插话" if what == "steer" else "排队消息", prefix + text)
        self.rec("driver", "deliver", "%s已送达（新一轮）" % ("插话" if what == "steer" else "排队消息"),
                 {"via": "turn/start", "what": what})
        self.at(1.0, self.rec, "codex", "agent_message", "收到：「%s」。我接着把剩下的做完。" % text[:60],
                {"phase": "commentary", "chars": 20, "truncated": False}, ctl=True)
        self.finishing = False
        self._finish()

    def _interrupted(self):
        if self.turn is None:
            return
        self.cancel_script()
        for aid in list(self.state.get("pending_approvals") or []):   # 本轮打断：没批的审批请求失效（驱动写的）
            self.decided[aid] = "expired"
            self.rec("commander", "approval_decision", "", {"aid": aid, "decision": "expired", "by": "驱动"})
        if self.state.get("pending_approvals"):
            self.st(pending_approvals=[])
        if self.state.get("status") == "waiting_approval":
            self.state_change("running", "已打断本轮")
        self.finishing = False
        self.turn_end("interrupted")
        self.idle = True
        self.st(status="running" if self.state.get("status") != "waiting_answer" else "waiting_answer",
                current="已打断本轮，等待插话或排队消息")
