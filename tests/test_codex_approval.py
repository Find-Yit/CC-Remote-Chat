"""通用版 codexd（SPEC §17.8）：本机会话、Codex 审批、找 codexctl、环境变量剥离、提示音 / 系统通知、防休眠、设置里「Codex 协作」。

红线同 tests/test_codex.py：绝不用真实的 ~/.codexd、绝不运行真实的 codexctl / codex——一律用临时 HOME / CODEXD_HOME、
记录 argv 的假 codexctl、假 shell 脚本；测试不读写剪贴板、不弹窗。
"""
import json
import os
import pathlib
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

from ccr import codexsetup as CS
from ccr import codextasks as CX
from ccr import keepawake as KA
from ccr import node_agent as NA
from ccr import notify as N
from ccr import session as S
from tests import test_server as TS
from tests import test_codex as TC
from tests.test_codex import Emits, FAKE_CTL, SID, TmpCodexd, agent_event, fixture_state
from tests.test_session import UUID1, wait_until

APPROVAL_KEYS = {"aid", "method", "text", "command", "cwd", "reason", "changes", "diff", "permissions", "message",
                 "decisions", "thread_id", "from_subagent", "asked_at"}
DECISIONS = ["accept", "acceptForSession", "decline", "cancel"]


def iso(t):
    return time.strftime("%Y-%m-%dT%H:%M:%S+00:00", time.gmtime(t))


def appr(seq, aid="A1", t=None, **ex):
    e = {"aid": aid, "method": "item/commandExecution/requestApproval", "command": "rm -rf build", "cwd": "/w",
         "reason": "清理构建目录", "decisions": list(DECISIONS), "item_id": "exec-1", "thread_id": "th-1"}
    e.update(ex)
    return {"v": 1, "seq": seq, "ts": iso(t or time.time()), "actor": "codex", "kind": "approval",
            "text": "请求执行命令：rm -rf build", "extra": e}


def decision(seq, aid="A1", dec="accept", by="用户", t=None):
    return {"v": 1, "seq": seq, "ts": iso(t or time.time()), "actor": "commander", "kind": "approval_decision",
            "text": "", "extra": {"aid": aid, "decision": dec, "by": by}}


def ev_(name, td, records, state, reset=False, **kw):
    """agent 事件；state=None 表示这一批 state 没变（agent_event 的 None 是「用 fixture」）。"""
    e = agent_event(name, td, records=records, state=state if state is not None else {}, reset=reset, **kw)
    if state is None:
        e["state"] = None
    return e


def running_state(t=None, **kw):
    now = t or time.time()
    st = {"task_id": "gen_task", "status": "running", "round": 1, "model": "gpt-6.2-sol", "effort": "high",
          "pending_questions": [], "updated_at": iso(now), "heartbeat_at": iso(now), "started_at": iso(now - 60)}
    st.update(kw)
    return st


# ============================================================================ 1. 找 codexctl / 环境变量（agent）
class FindCtlTests(unittest.TestCase):
    def setUp(self):
        self.base = os.path.realpath(tempfile.mkdtemp(prefix="ccrcxa"))
        self.addCleanup(shutil.rmtree, self.base, True)
        self.home = os.path.join(self.base, "home")
        self.pathbin = os.path.join(self.base, "pathbin")
        os.makedirs(self.pathbin)
        os.makedirs(self.home)

    def exe(self, path, mode=0o755):
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w") as f:
            f.write("#!/bin/sh\nexit 0\n")
        os.chmod(path, mode)
        return path

    def find(self):
        with mock.patch.dict(os.environ, {"PATH": self.pathbin + ":/usr/bin:/bin"}):
            return NA.codex_find_ctl(self.home)

    def test_order_and_symlinks(self):
        self.assertIsNone(self.find())
        orig = self.exe(os.path.join(self.home, "slurm_jobs", "codexd", "codexctl"))
        self.assertEqual(self.find(), orig)                        # 3. 原版
        onpath = self.exe(os.path.join(self.pathbin, "codexctl"))
        self.assertEqual(self.find(), onpath)                      # 2. PATH 优先于原版
        # 1. ~/.codexd/bin/codexctl → ~/.codexd/app/<版本>/codexctl（软链接，按目标判断）
        target = self.exe(os.path.join(self.home, ".codexd", "app", "0.3.1", "codexctl"))
        link = os.path.join(self.home, ".codexd", "bin", "codexctl")
        os.makedirs(os.path.dirname(link))
        os.symlink("../app/0.3.1/codexctl", link)
        self.assertEqual(self.find(), link)
        # 目标不可执行 / 是目录 / 软链接坏了 → 跳过，退到 PATH
        os.chmod(target, 0o644)
        self.assertEqual(self.find(), onpath)
        os.unlink(link)
        os.symlink(os.path.dirname(target), link)
        self.assertEqual(self.find(), onpath)
        os.unlink(link)
        os.symlink("../app/9.9/codexctl", link)
        self.assertEqual(self.find(), onpath)
        # 本机 agent 的 PATH 被重置成系统默认（agent_link.local_env）：~/.codexd/bin 仍然找得到
        os.unlink(link)
        os.chmod(target, 0o755)
        os.symlink(target, link)
        with mock.patch.dict(os.environ, {"PATH": "/usr/bin:/bin:/usr/sbin:/sbin"}):
            self.assertEqual(NA.codex_find_ctl(self.home), link)

    def test_env_prefix_stripped(self):
        env = {"CLAUDECODE": "1", "CLAUDE_CODE_SESSION_ID": UUID1, "CLAUDE_CODE_ENTRYPOINT": "cli",
               "CLAUDE_CODE_SSE_PORT": "1234", "CLAUDE_CODE_ANYTHING_NEW": "x", "CLAUDE_CONFIG_DIR": "/keep",
               "CLAUDECODEX": "keep", "PATH": "/usr/bin", "HOME": "/h", "CODEXD_HOME": "/c"}
        out = NA.codex_ctl_env(env)
        self.assertEqual(out, {"CLAUDE_CONFIG_DIR": "/keep", "CLAUDECODEX": "keep", "PATH": "/usr/bin", "HOME": "/h",
                               "CODEXD_HOME": "/c"})
        # op_codex_ctl 用的就是它（不再是固定的 3 个变量名）
        import ast
        src = pathlib.Path(NA.__file__).read_text(encoding="utf-8")
        f = next(n for n in ast.walk(ast.parse(src)) if isinstance(n, ast.FunctionDef) and n.name == "op_codex_ctl")
        self.assertIn("env = codex_ctl_env()", ast.get_source_segment(src, f))


FAKE_CTL_ENV = FAKE_CTL.replace(
    '"stdin_tty": os.isatty(0)}',
    '"stdin_tty": os.isatty(0), "claude_env": sorted(k for k in os.environ if k == "CLAUDECODE" or k.startswith("CLAUDE_CODE_"))}')


class AgentApproveTests(TC.AgentCtlTests):
    """approve 经 agent：参数校验、登记表复核、argv、去掉 CLAUDE 变量。不做决定文件的预检（通用版 codexd 的决定文件不在 run/ 里，
    已决定 / 已失效只靠 codexctl 退出码 3 → 409，§17.8）；answer 的 run/answers/Q<n>.json 预检保留（原版用它）。"""

    def setUp(self):
        super().setUp()
        with open(self.exe, "w") as f:
            f.write(FAKE_CTL_ENV)
        p = mock.patch.dict(os.environ, {"CLAUDECODE": "1", "CLAUDE_CODE_ENTRYPOINT": "cli", "CLAUDE_CODE_FOO": "x"})
        p.start()
        self.addCleanup(p.stop)

    def test_approve_argv_and_env(self):
        r = self.ctl(action="approve", aid="A1", decision="accept")
        self.assertEqual(r["rc"], 0, r)
        r = self.ctl(action="approve", aid="A12", decision="acceptForSession", text="忽略")
        c = self.calls()
        self.assertEqual([x["argv"] for x in c], [["approve", "--by", "用户", self.td, "A1", "accept"],
                                                  ["approve", "--by", "用户", self.td, "A12", "acceptForSession"]])
        self.assertEqual([x["claude_env"] for x in c], [[], []])   # CLAUDECODE / CLAUDE_CODE_* 一个都不带
        self.assertEqual(NA.codex_ctl_argv("/x/codexctl", "approve", "/t", aid="A3", decision="decline"),
                         ["/x/codexctl", "approve", "--by", "用户", "/t", "A3", "decline"])

    def test_approve_rejections(self):
        for aid, dec in (("1", "accept"), ("a1", "accept"), ("A1 ", "accept"), ("A1", ""), ("A1", "acc ept"),
                         ("A1", "--force"), ("A1", None), (None, "accept"), ("A1", "x" * 41)):
            with self.assertRaises(NA.OpError):
                self.ctl(action="approve", aid=aid, decision=dec)
        with self.assertRaises(NA.OpError):
            NA.codex_ctl_argv("/x", "approve", "/t", aid="A1", decision="-x")
        self.assertEqual(self.ctl(action="approve", aid="A2", decision="accept", task_dir="/elsewhere")["status"], 404)
        self.assertEqual(self.calls(), [])
        # run/ 里有 A1.json（旧布局 / Codex 自己写的）也不当作「已决定」：照样交给 codexctl 判断
        os.makedirs(self.td + "/run/approvals")
        with open(self.td + "/run/approvals/A1.json", "w") as f:
            f.write("{}")
        r = self.ctl(action="approve", aid="A1", decision="accept")
        self.assertEqual(r["rc"], 0, r)
        self.assertEqual([x["argv"][-2:] for x in self.calls()], [["A1", "accept"]])
        # 已决定 / 已失效：codexctl 退出码 3 → 409
        with mock.patch.dict(os.environ, {"CTL_RC": "3"}):
            r = self.ctl(action="approve", aid="A2", decision="accept")
        self.assertEqual(CX.ctl_outcome(r, "approve", None, "A2"), (409, {"error": "A2 已经决定过或已失效"}))
        # answer 的预检保留：run/answers/Q1.json 已存在 → 409，不调用 codexctl
        n = len(self.calls())
        os.makedirs(self.td + "/run/answers")
        with open(self.td + "/run/answers/Q1.json", "w") as f:
            f.write("{}")
        self.assertEqual(self.ctl(action="answer", qid="Q1", text="x"), {"status": 409, "reason": "Q1 已经回答过"})
        self.assertEqual(len(self.calls()), n)


class LocalSessionAgentTests(unittest.TestCase):
    """本机会话（node_agent --local 同一套 CodexWatcher）：本机的 ~/.codexd 登记表、按 claude session id 关联、
    审批事件转发、approve 经 ~/.codexd/bin/codexctl（PATH 是系统默认）。全部在临时 HOME 里。"""

    def test_local_end_to_end(self):
        cx = TmpCodexd(self)
        td = cx.task("gen", src="", ids=[UUID1], task_id="gen")
        now = time.time()
        with open(td + "/run/feed.jsonl", "w", encoding="utf-8") as f:
            for r in (appr(1, t=now),):
                f.write(json.dumps(r, ensure_ascii=False) + "\n")
        with open(td + "/run/state.json", "w", encoding="utf-8") as f:
            json.dump(running_state(now, status="waiting_approval", pending_approvals=["A1"]), f)
        app = os.path.join(cx.home, ".codexd", "app", "0.3.1")
        os.makedirs(app)
        os.makedirs(os.path.join(cx.chome, "bin"))
        with open(app + "/codexctl", "w") as f:
            f.write(FAKE_CTL_ENV)
        os.chmod(app + "/codexctl", 0o755)
        os.symlink(app + "/codexctl", os.path.join(cx.chome, "bin", "codexctl"))
        log = os.path.join(cx.base, "ctl.log")
        env = {"PATH": "/usr/bin:/bin:/usr/sbin:/sbin", "HOME": cx.home, "CTL_LOG": log}
        p = mock.patch.dict(os.environ, env)
        p.start()
        self.addCleanup(p.stop)
        os.environ.pop("CODEXD_HOME", None)          # 本机 agent 的环境里没有 CODEXD_HOME：默认 ~/.codexd
        em = Emits(self)
        w = NA.CodexWatcher(fake=False, autostart=False)
        p2 = mock.patch.object(NA, "CODEX", w)
        p2.start()
        self.addCleanup(p2.stop)
        self.assertEqual(w.reg_path(), os.path.join(cx.home, ".codexd", "registry.jsonl"))
        w.set(SID, True, [], [UUID1])
        w.refresh_ctl(time.time(), force=True)
        w.tick()
        evs = em.codex(False)
        self.assertEqual((evs[0]["task_dir"], evs[0]["by_session"], evs[0]["can_ctl"]), (td, True, True))
        self.assertEqual(evs[0]["state"]["pending_approvals"], ["A1"])
        self.assertEqual([r["kind"] for r in em.records(td)], ["approval"])
        # 本机后端：摘要 / 计数
        tr = CX.Tracker()
        t = tr.apply_event(evs[0])[0]
        self.assertEqual([a["aid"] for a in tr.summary(t.key)["pending_approvals"]], ["A1"])
        # 用户点「批准」
        r = NA.op_codex_ctl({"sid": SID, "task_dir": td, "action": "approve", "aid": "A1", "decision": "accept"})
        self.assertEqual(r["rc"], 0, r)
        with open(log, encoding="utf-8") as f:
            c = json.loads(f.readline())
        self.assertEqual((c["argv"], c["claude_env"]), (["approve", "--by", "用户", td, "A1", "accept"], []))


# ============================================================================ 2. 本机后端：摘要 / 计数 / 校验
class TrackerApprovalTests(unittest.TestCase):
    def ev(self, records, state, td="/t/g", reset=False):
        return ev_("gen_task", td, records, state, reset)

    def test_pending_from_state_and_feed(self):
        now = time.time()
        tr = CX.Tracker()
        st = running_state(now, status="waiting_approval", pending_approvals=["A1"])
        t = tr.apply_event(self.ev([appr(1, t=now - 5, changes=[{"path": "/w/a.py", "kind": "update"}, {"x": 1}],
                                         diff="--- a\n+++ b\n", permissions={"network": True}, message=None)], st,
                                   reset=True))[0]
        s = tr.summary(t.key)
        [a] = s["pending_approvals"]
        self.assertEqual(set(a), APPROVAL_KEYS)
        self.assertEqual((a["aid"], a["method"], a["command"], a["cwd"], a["reason"], a["decisions"], a["thread_id"],
                          a["from_subagent"], a["changes"], a["permissions"]),
                         ("A1", "item/commandExecution/requestApproval", "rm -rf build", "/w", "清理构建目录", DECISIONS,
                          "th-1", False, [{"path": "/w/a.py", "kind": "update"}], {"network": True}))
        self.assertAlmostEqual(a["asked_at"], CX.iso_ts(iso(now - 5)))
        self.assertTrue(t.waiting(now) and t.approving(now))
        c = tr.counts(now)
        self.assertEqual((c["running"], c["waiting"], c["approvals"]), (0, 1, 1))
        self.assertEqual(c["attn"], {"kind": "approval", "task_id": "gen_task", "text": "执行 rm -rf build"})
        self.assertEqual(t.attn_ids(now), ["A1"])
        # feed 里比 state 新的决定：已经处理过（state 还没跟上）
        tr.apply_event(self.ev([decision(2, t=now + 1)], None))
        self.assertEqual(tr.summary(t.key)["pending_approvals"], [])
        # state 跟上：running、pending_approvals=[]
        tr.apply_event(self.ev([], running_state(now + 2, pending_approvals=[])))
        c = tr.counts(now + 2)
        self.assertEqual((c["running"], c["waiting"], c["approvals"], c["attn"]), (1, 0, 0, None))
        # 同一个 aid 又出现（驱动重发）：取最新那条的内容
        tr.apply_event(self.ev([appr(3, aid="A2", t=now + 3, command="ls"), appr(4, aid="A2", t=now + 4, command="ls -la",
                                                                                 decisions=["accept", "decline", "x y"])],
                               running_state(now + 4, status="waiting_approval", pending_approvals=["A2"])))
        [a] = tr.summary(t.key)["pending_approvals"]
        self.assertEqual((a["command"], a["decisions"]), ("ls -la", ["accept", "decline"]))   # 不合法的决定值丢掉
        # 失效（驱动写 expired）：feed 推导时也不再待批
        tr.apply_event(self.ev([decision(5, aid="A2", dec="expired", by="驱动", t=now + 5)],
                               running_state(now + 4, status="waiting_approval", pending_approvals=["A2"])))
        self.assertEqual(tr.summary(t.key)["pending_approvals"], [])
        # 任务已结束：恒为 []
        tr.apply_event(self.ev([appr(6, aid="A3", t=now + 6)], running_state(now + 7, status="done",
                                                                          pending_approvals=["A3"])))
        self.assertEqual(tr.summary(t.key)["pending_approvals"], [])
        self.assertEqual(t.attn_ids(now + 7), [])

    def test_original_codexd_without_field(self):
        """原版 codexd：state 里没有 pending_approvals、feed 里也没有审批记录 → []；状态值照旧。"""
        tr = CX.Tracker()
        t = tr.apply_event(agent_event("sol_durfmt", "/t/sol"))[0]
        s = tr.summary(t.key)
        self.assertNotIn("pending_approvals", fixture_state("sol_durfmt"))
        self.assertEqual(s["pending_approvals"], [])
        self.assertEqual(tr.counts(CX.iso_ts("2026-12-03T15:59:40+08:00"))["approvals"], 0)
        # state 没有这个字段，但 feed 里有没决定的请求 → 按 feed 推
        now = time.time()
        t2 = tr.apply_event(self.ev([appr(1, t=now)], running_state(now), td="/t/h", reset=True))[0]
        self.assertEqual([a["aid"] for a in tr.summary(t2.key)["pending_approvals"]], ["A1"])
        # status=waiting_approval 但 state 给的列表是空的、feed 也没有 → 仍算在等你（与 waiting_answer 同样处理）
        t3 = tr.apply_event(self.ev([], running_state(now, status="waiting_approval", pending_approvals=[]),
                                    td="/t/i", reset=True))[0]
        self.assertEqual(tr.summary(t3.key)["pending_approvals"], [])
        self.assertTrue(t3.waiting(now) and t3.approving(now))
        # 失联 / 不再跟踪的不算
        tr.set_tracking(False)
        self.assertEqual(tr.counts(now)["approvals"], 0)

    def test_from_subagent_and_lines(self):
        now = time.time()
        r = appr(1, t=now, command=None, changes=[{"path": "/w/%d.py" % i, "kind": "add"} for i in range(5)])
        r["actor"] = "codex_subagent"
        a = CX._approval_of(r, r["extra"], now)
        self.assertTrue(a["from_subagent"])
        self.assertEqual(CX.approval_line(a), "改动 0.py、1.py、2.py 等 5 个文件")
        self.assertEqual(CX.approval_line({"message": "允许 MCP 工具\n读取日历？"}), "允许 MCP 工具 读取日历？")
        self.assertEqual(CX.approval_line({"text": "x", "method": "m"}), "x")

    def test_validate(self):
        self.assertEqual(CX.validate_ctl({"action": "approve", "aid": "A1", "decision": "accept"}), ("approve", None, None))
        self.assertEqual(CX.validate_approve({"aid": "A7", "decision": "acceptForSession"}), ("A7", "acceptForSession"))
        for body in ({"action": "approve"}, {"action": "approve", "aid": "Q1", "decision": "accept"},
                     {"action": "approve", "aid": "A1", "decision": "a b"}, {"action": "approve", "aid": "A1"},
                     {"action": "approve", "aid": ["A1"], "decision": "accept"}):
            with self.assertRaises(ValueError):
                CX.validate_ctl(body)
        self.assertEqual(CX.ctl_outcome({"rc": 3, "stdout": "", "stderr": "x"}, "approve", None, "A1"),
                         (409, {"error": "A1 已经决定过或已失效"}))
        self.assertEqual(CX.ctl_outcome({"rc": 0, "stdout": "已投放 /t/run/approvals/A1.json\n", "stderr": ""}, "approve",
                                        None, "A1"), (200, {"ok": True, "message": "已投放 /t/run/approvals/A1.json",
                                                            "warning": None}))


# ============================================================================ 3. 会话接线：approve / meta / 提示音与系统通知
class SessionApproveTests(TC.SessionCodexTests):
    def _approval_task(self, m, sid, aid="A1", status="waiting_approval", reset=True, recs=None, now=None):
        now = now or time.time()
        self.feed(m, sid, agent_event("gen_task", "/t/g", records=recs if recs is not None else [appr(1, aid=aid, t=now)],
                                      state=running_state(now, status=status, pending_approvals=[aid]), reset=reset))
        return CX.task_key("/t/g")

    def test_approve(self):
        m = self.mgr()
        sid = self.start(m)
        key = self._approval_task(m, sid)
        meta = m.get_meta(sid)
        self.assertEqual((meta["codex"]["waiting"], meta["codex"]["approvals"], meta["codex"]["attn"]["kind"]),
                         (1, 1, "approval"))
        self.assertEqual(m.codex_ctl(sid, key, {"action": "approve", "aid": "A1", "decision": "acceptForSession"}),
                         {"ok": True, "message": "已投放 /t/run/ctl/steer-1.md", "warning": None})
        op, p = [x for x in self.rem.log if x[0] == "codex_ctl"][-1]
        self.assertEqual(p, {"sid": sid, "task_dir": "/t/g", "action": "approve", "text": None, "qid": None,
                             "aid": "A1", "decision": "acceptForSession"})
        n = len(self.ctl_calls)
        # 决定不在这个请求允许的 decisions 里 → 400；没有这个请求 → 404；都不发 agent 操作
        with self.assertRaises(ValueError):
            m.codex_ctl(sid, key, {"action": "approve", "aid": "A1", "decision": "approveAll"})
        with self.assertRaises(S.OpError) as cm:
            m.codex_ctl(sid, key, {"action": "approve", "aid": "A9", "decision": "accept"})
        self.assertEqual(cm.exception.http_status, 404)
        # feed 里已有决定 → 409
        self.feed(m, sid, agent_event("gen_task", "/t/g", records=[decision(2, t=time.time() + 1)],
                                      state=running_state(time.time() + 2, pending_approvals=[]), reset=False))
        with self.assertRaises(S.OpError) as cm:
            m.codex_ctl(sid, key, {"action": "approve", "aid": "A1", "decision": "accept"})
        self.assertEqual((cm.exception.http_status, str(cm.exception)), (409, "A1 已经决定过或已失效"))
        self.assertEqual(len(self.ctl_calls), n)
        self.assertEqual(m.get_meta(sid)["codex"]["approvals"], 0)
        # agent 那边 codexctl rc=3（竞争：刚被别人决定 / 失效）→ 409
        key = self._approval_task(m, sid, aid="A2", recs=[appr(3, aid="A2")], reset=False)
        self.ctl_result = {"rc": 3, "stdout": "", "stderr": "codexctl approve：A2 已失效"}
        with self.assertRaises(S.OpError) as cm:
            m.codex_ctl(sid, key, {"action": "approve", "aid": "A2", "decision": "decline"})
        self.assertEqual((cm.exception.http_status, str(cm.exception)), (409, "A2 已经决定过或已失效"))
        # 没找到 codexctl → 503
        self.feed(m, sid, ev_("gen_task", "/t/g", [], None, can_ctl=False))
        with self.assertRaises(S.OpError) as cm:
            m.codex_ctl(sid, key, {"action": "approve", "aid": "A2", "decision": "decline"})
        self.assertEqual(cm.exception.http_status, 503)

    def test_attention_sound_and_attn_at(self):
        m = self.mgr()
        sid = self.start(m)
        calls = []

        class FakeNotifier(N.NullNotifier):
            def codex_attention(self, sid_, still, on_confirm, delay=None):
                calls.append((sid_, still, on_confirm, delay))
        m.notifier = FakeNotifier()
        # 首次加载（reset）里已经在等的审批：只当基线，不提醒（app 重启 / 重连不会再响一遍）
        self._approval_task(m, sid)
        self.assertEqual(calls, [])
        # 新的审批请求（增量）→ 提醒一次；同一个编号再出现不重复
        now = time.time()
        self._approval_task(m, sid, aid="A2", recs=[appr(2, aid="A2", t=now)], reset=False, now=now)
        self._approval_task(m, sid, aid="A2", recs=[], reset=False, now=now)
        self.assertEqual([(c[0], c[3]) for c in calls], [(sid, None)])
        _, still, confirm, _ = calls[0]
        self.assertTrue(still())
        before = m.get_meta(sid)["attn_at"]
        confirm()
        meta = m.get_meta(sid)
        self.assertEqual(meta["attn_kind"], "codex")
        self.assertTrue(meta["attn_at"] and (before is None or meta["attn_at"] > before))
        # 批掉以后 still() 为假（Notifier 据此不响）
        self.feed(m, sid, agent_event("gen_task", "/t/g", records=[decision(3, aid="A2", t=now + 1)],
                                      state=running_state(now + 2, pending_approvals=[]), reset=False))
        self.assertFalse(still())
        # Codex 的提问：等 CODEX_ASK_DELAY 秒（Claude 通常会先答）
        q = {"v": 1, "seq": 4, "ts": iso(now + 3), "actor": "codex", "kind": "question", "text": "选哪个？",
             "extra": {"qid": "Q1", "options": ["A", "B"], "source": "requestUserInput"}}
        self.feed(m, sid, agent_event("gen_task", "/t/g", records=[q],
                                      state=running_state(now + 3, status="waiting_answer", pending_questions=["Q1"]),
                                      reset=False))
        self.assertEqual([c[3] for c in calls], [None, S.CODEX_ASK_DELAY])
        # Claude 自己的对话框：attn_kind 回到 claude
        m._on_notify_event(sid, "attention")
        self.assertEqual(m.get_meta(sid)["attn_kind"], "claude")


class NotifierCodexTests(unittest.TestCase):
    def mk(self, cfg=None):
        self.played, self.sched = [], []
        self.t = [100.0]
        n = N.Notifier(lambda: dict(cfg or {}), play=lambda p: self.played.append(p) or True, clock=lambda: self.t[0],
                       schedule=lambda d, fn: self.sched.append((d, fn)), local_hook=lambda: False,
                       sound_dir="/System/Library/Sounds")
        n._do_play = lambda cfg, **kw: self.played.append(kw) or "x"
        return n

    def run_sched(self):
        while self.sched:
            d, fn = self.sched.pop(0)
            self.t[0] += d
            fn()

    def test_confirm_play_and_gap(self):
        n = self.mk()
        conf = []
        n.codex_attention("s1", lambda: True, lambda: conf.append(1))
        self.assertEqual(self.sched[0][0], N.Notifier.CONFIRM_DELAY)
        self.run_sched()
        self.assertEqual((conf, [p["event"] for p in self.played]), ([1], ["codex"]))
        # 全局间隔内：推迟（不丢），回调只调一次
        n.codex_attention("s2", lambda: True, lambda: conf.append(2), delay=0.0)
        self.run_sched()
        self.assertEqual((conf, len(self.played)), ([1, 2], 2))
        # 确认时已经被批掉：不回调、不响
        n.codex_attention("s3", lambda: False, lambda: conf.append(3))
        self.run_sched()
        self.assertEqual((conf, len(self.played)), ([1, 2], 2))

    def test_disabled_still_confirms(self):
        for cfg in ({"notify_enabled": False}, {"notify_on_attention": False}):
            n = self.mk(cfg)
            conf = []
            n.codex_attention("s1", lambda: True, lambda: conf.append(1), delay=15)
            self.assertEqual(self.sched[0][0], 15)
            self.run_sched()
            self.assertEqual((conf, self.played), ([1], []))
        nn = N.NullNotifier()
        done = threading.Event()
        nn._schedule = lambda d, fn: fn()
        nn.codex_attention("s1", lambda: True, done.set)
        self.assertTrue(done.is_set())


# ============================================================================ 4. 防休眠
class KeepAwakeCodexTests(unittest.TestCase):
    def test_local_codex_counts(self):
        base = {"working": False, "state": "idle", "link": "ready"}
        self.assertTrue(KA.is_working(dict(base, jobid="local", codex={"running": 1, "waiting": 0})))
        self.assertTrue(KA.is_working(dict(base, jobid="local", state="exited", codex={"running": 2})))
        for m in (dict(base, jobid="123456", codex={"running": 3}),           # 服务器会话的 Codex 不算
                  dict(base, jobid="local", codex={"running": 0, "waiting": 1}),
                  dict(base, jobid="local", codex=None),
                  dict(base, jobid="local", link="down", codex={"running": 1}),
                  dict(base, jobid="local", link="ended", codex={"running": 1}),
                  dict(base, jobid="local", codex={"running": True})):
            self.assertFalse(KA.is_working(m), m)
        self.assertEqual(KA.working_count([dict(base, jobid="local", codex={"running": 1}),
                                           dict(base, jobid="1", codex={"running": 1}),
                                           {"working": True, "state": "busy", "link": "ready", "jobid": "1"}]), 2)


# ============================================================================ 5. 设置「Codex 协作」（只读）
class CodexSetupTests(unittest.TestCase):
    def setUp(self):
        self.base = os.path.realpath(tempfile.mkdtemp(prefix="ccrcxs"))
        self.addCleanup(shutil.rmtree, self.base, True)
        self.home = os.path.join(self.base, "home")
        os.makedirs(self.home)

    def test_codexd_info(self):
        self.assertEqual(CS.codexd_info(self.home), {"kind": "none", "version": None, "path": None, "broken": False})
        orig = os.path.join(self.home, "slurm_jobs", "codexd", "codexctl")
        os.makedirs(os.path.dirname(orig))
        with open(orig, "w") as f:
            f.write("#!/bin/sh\n")
        os.chmod(orig, 0o644)
        self.assertEqual(CS.codexd_info(self.home)["kind"], "none")     # 不可执行不算
        os.chmod(orig, 0o755)
        self.assertEqual(CS.codexd_info(self.home), {"kind": "original", "version": None,
                                                    "path": "~/slurm_jobs/codexd/codexctl", "broken": False})
        # 通用版：只 readlink 取版本（相对 / 绝对目标都行），不执行；目标不在 → broken
        link = os.path.join(self.home, ".codexd", "bin", "codexctl")
        os.makedirs(os.path.dirname(link))
        os.symlink("../app/0.4.2-rc1/codexctl", link)
        self.assertEqual(CS.codexd_info(self.home), {"kind": "generic", "version": "0.4.2-rc1",
                                                    "path": "~/.codexd/bin/codexctl", "broken": True})
        tgt = os.path.join(self.home, ".codexd", "app", "0.4.2-rc1", "codexctl")
        os.makedirs(os.path.dirname(tgt))
        marker = os.path.join(self.base, "ran")
        with open(tgt, "w") as f:
            f.write("#!/bin/sh\ntouch %s\n" % marker)
        os.chmod(tgt, 0o755)
        self.assertEqual(CS.codexd_info(self.home)["broken"], False)
        os.unlink(link)
        os.symlink(tgt, link)
        self.assertEqual(CS.codexd_info(self.home)["version"], "0.4.2-rc1")
        os.unlink(link)
        os.symlink("/somewhere/else/codexctl", link)
        self.assertEqual((CS.codexd_info(self.home)["version"], CS.codexd_info(self.home)["broken"]), (None, True))
        self.assertEqual(CS.codexd_info(self.home)["kind"], "generic")   # 有 ~/.codexd/app/：通用版（版本不明）
        # 不是指向 app/<版本>/ 的软链接、也没有 app/ → 当原版（原版也可能用 ~/.codexd 当 CODEXD_HOME）
        os.unlink(link)
        shutil.rmtree(os.path.join(self.home, ".codexd", "app"))
        with open(link, "w") as f:
            f.write("#!/bin/sh\ntouch %s\n" % marker)
        os.chmod(link, 0o755)
        self.assertEqual(CS.codexd_info(self.home), {"kind": "original", "version": None,
                                                    "path": "~/.codexd/bin/codexctl", "broken": False})
        self.assertFalse(os.path.exists(marker))   # 从来没有执行过 codexctl

    def test_codex_cli_via_shell(self):
        sh = os.path.join(self.base, "fakesh")
        with open(sh, "w") as f:
            # 假的登录 shell：记下参数与 stdin 是不是 tty，按 MODE 输出
            f.write('#!/bin/sh\necho "$@" > "%s/args"\ncase "$MODE" in\n'
                    '  ok) echo "Welcome banner"; echo "codex-cli 0.171.0";;\n  missing) exit 127;;\n'
                    '  slow) sleep 5;;\n  junk) echo hello;;\nesac\n' % self.base)
        os.chmod(sh, 0o755)
        r = CS.codex_cli([sh, "-l", "-i", "-c"], dict(os.environ, MODE="ok"))
        self.assertEqual(r, {"found": True, "version": "codex-cli 0.171.0", "error": None})
        with open(os.path.join(self.base, "args")) as f:
            self.assertEqual(f.read().strip(), "-l -i -c command -v codex >/dev/null 2>&1 || exit 127; codex --version")
        self.assertEqual(CS.codex_cli([sh, "-c"], dict(os.environ, MODE="missing"))["found"], False)
        self.assertIn("没有输出版本号", CS.codex_cli([sh, "-c"], dict(os.environ, MODE="junk"))["error"])
        t0 = time.time()
        r = CS.codex_cli([sh, "-c"], dict(os.environ, MODE="slow"), timeout=1)
        self.assertLess(time.time() - t0, 4)
        self.assertIn("超时", r["error"])
        self.assertIn("无法启动", CS.codex_cli(["/nonexistent/sh", "-c"], {})["error"])

    def test_local_shell(self):
        self.assertEqual(CS.local_shell({"SHELL": "/bin/bash"}), ["/bin/bash", "-l", "-i", "-c"])
        for bad in ({}, {"SHELL": "bash"}, {"SHELL": "/usr/bin/python3"}, {"SHELL": "/nonexistent/zsh"}):
            self.assertEqual(CS.local_shell(bad)[0], "/bin/zsh")

    def test_service(self):
        cfg = {"host": ""}
        cli_calls, py_calls = [], []
        svc = CS.CodexSetupService(lambda: dict(cfg), run_cli=lambda argv, env: cli_calls.append((argv, env)) or
                                   {"found": True, "version": "codex-cli 9", "error": None},
                                   run_python=lambda c, script, args, t: py_calls.append(args) or
                                   (0, "banner\n" + json.dumps({"codexd": {"kind": "original"}, "cli": {"found": False}}), ""))
        with mock.patch.dict(os.environ, {"HOME": self.home}):
            r = svc.get("local")
        self.assertEqual((r["where"], r["codexd"]["kind"], r["cli"]["version"]), ("local", "none", "codex-cli 9"))
        argv, env = cli_calls[0]
        self.assertEqual(argv[1:], ["-l", "-i", "-c"])
        self.assertEqual(env["PATH"], "/usr/bin:/bin:/usr/sbin:/sbin")   # 与本机会话同一套白名单环境
        self.assertFalse([k for k in env if k.startswith(("CLAUDE", "CCR_"))])
        with self.assertRaises(CS.SetupError) as cm:
            svc.get("server")                     # 没有配置服务器
        self.assertEqual(cm.exception.status, 400)
        with self.assertRaises(CS.SetupError):
            svc.get("elsewhere")
        cfg["host"] = "gpu-x"
        r = svc.get("server")
        self.assertEqual((r["where"], r["codexd"], py_calls), ("server", {"kind": "original"}, [["~", "cli"]]))
        svc._run_python = lambda c, s, a, t: (255, "", "ssh: connect failed")
        with self.assertRaises(CS.SetupError) as cm:
            svc.get("server")
        self.assertEqual(cm.exception.status, 502)
        # fake 模式：fake 的 HOME，不运行 codex
        cfg.update(fake=True, data_dir=self.base)
        svc2 = CS.CodexSetupService(lambda: dict(cfg), run_cli=lambda *a: self.fail("fake 模式不该运行 codex"),
                                    run_python=lambda *a: self.fail("fake 模式不该 ssh"))
        for where in ("local", "server"):
            r = svc2.get(where)
            self.assertTrue(r["cli"]["demo"])
            self.assertEqual(r["codexd"]["kind"], "none")

    def test_script_runs_standalone(self):
        """服务器上经 ssh 跑的是同一份脚本：python3 -I - <home> nocli 只读出 codexd 信息。"""
        import subprocess
        import sys
        r = subprocess.run([sys.executable, "-I", "-", self.home, "nocli"], input=CS.SCRIPT, capture_output=True,
                           text=True, timeout=20)
        self.assertEqual(json.loads(r.stdout.strip().splitlines()[-1]),
                         {"codexd": {"kind": "none", "version": None, "path": None, "broken": False}})


class SetupRouteTests(TS.Base):
    def test_route(self):
        calls = []

        def get(where):
            calls.append(where)
            if where == "server":
                raise CS.SetupError(400, "没有配置服务器")
            return {"where": where, "codexd": {"kind": "none"}, "cli": {"found": False}}
        self.srv.codexsetup.get = get
        st, js, _, _ = self.req("GET", "/api/codex/setup?where=local")
        self.assertEqual((st, js["where"]), (200, "local"))
        st, js, _, _ = self.req("GET", "/api/codex/setup")
        self.assertEqual((st, calls), (200, ["local", "local"]))
        self.assertErr(self.req("GET", "/api/codex/setup?where=server"), 400)
        self.assertErr(self.req("GET", "/api/codex/setup", auth=False), 401)


# ============================================================================ 10. 与真的通用版 codexd 的契约（SPEC §17.6 / §17.8）
GEN = TC.FIX / "generic_link"
CODEXD_SRC = pathlib.Path(__file__).resolve().parent.parent / "plugins" / "codex-commander" / "codexd"


def gen_records(upto=None):
    recs = [NA.codex_record(x) for x in (GEN / "feed.jsonl").read_bytes().splitlines() if x.strip()]
    return [r for r in recs if upto is None or r.get("seq", 0) <= upto]


def gen_snap(name):
    for x in json.loads((GEN / "snapshots.json").read_text(encoding="utf-8")):
        if x["name"] == name:
            return x
    raise KeyError(name)


class RealGenericCodexdContractTests(unittest.TestCase):
    """fixtures/codex/generic_link/ 由 tools/gen_codex_generic_fixture.py 生成：真的通用版 codexd（plugins/codex-commander/codexd，
    用它自己的 install.sh 装进临时 HOME/.codexd）+ 真驱动 + codexd 自带的假 app-server（tests/fake_appserver.py），临时
    HOME / CODEXD_HOME / CODEX_HOME，macOS 上在 sandbox-exec 里跑；已脱敏。场景：Claude 会话 X start → 命令审批 A1（用户按本程序的
    argv + 去掉 CLAUDE 变量的环境批准）→ 改文件审批 A2 → 用户打断（A2 失效）→ 用户排队 → requestUserInput 提问 Q1（用户答）→
    ask_commander 提问 Q2（Claude 答）→ 用户插话 → done。snapshots.json 是 A1 / A2 待批、Q1 / Q2 待答时的 state.json。"""
    X = "aaaaaaaa-1111-4222-8333-444444444444"
    Z = "cccccccc-1111-4222-8333-444444444444"
    FIX_TD = "/home/user/codexd_demo/tasks/genlink"

    def tracker(self, upto, state):
        tr = CX.Tracker()
        st = NA.codex_clean_state(state) if state is not None else None
        t = tr.apply_event(ev_("genlink", self.FIX_TD, gen_records(upto), st, reset=True))[0]
        hb = CX.iso_ts((state or {}).get("heartbeat_at")) or time.time()
        return tr, t, hb + 1

    def test_registry_and_association(self):
        reg = NA.codex_parse_registry((GEN / "registry.jsonl").read_bytes())
        self.assertEqual(list(reg), [self.FIX_TD])
        self.assertEqual(reg[self.FIX_TD]["claude_session_ids"], [self.X])
        cx = TmpCodexd(self)
        ev = Emits(self)
        td = os.path.join(cx.home, "codexd_demo", "tasks", "genlink")
        os.makedirs(os.path.join(td, "run"))
        for f in ("feed.jsonl", "state.json"):
            shutil.copy(GEN / f, os.path.join(td, "run", f))
        with open(os.path.join(cx.chome, "registry.jsonl"), "w", encoding="utf-8") as f:
            f.write((GEN / "registry.jsonl").read_text(encoding="utf-8").replace(self.FIX_TD, td))
        w = cx.watcher()
        w.set("sX", True, [], [self.X])
        w.set("sZ", True, [], [self.Z])
        w.tick()
        evs = {e["sid"]: e for e in ev.codex(False)}
        self.assertEqual(set(evs), {"sX"})
        e = evs["sX"]
        self.assertEqual((e["task_dir"], e["task_id"], e["by_session"]), (td, "genlink", True))
        self.assertEqual(len(e["records"]), len(gen_records()))
        self.assertEqual(e["state"]["status"], "done")
        self.assertEqual(e["state"]["pending_approvals"], [])     # agent 转发 state.pending_approvals

    def test_feed_contract_fields(self):
        recs = gen_records()
        ap = [r for r in recs if r["kind"] == "approval"]
        self.assertEqual([(r["actor"], r["extra"]["aid"], r["extra"]["method"]) for r in ap],
                         [("codex", "A1", "item/commandExecution/requestApproval"), ("codex", "A2", "item/fileChange/requestApproval")])
        a1, a2 = ap[0]["extra"], ap[1]["extra"]
        self.assertEqual((a1["approval_kind"], a1["decisions"], a1["cwd"]), ("command", DECISIONS, "/home/user/codexd_demo/wd"))
        self.assertNotIn("approval_kind", a2)
        self.assertEqual(a2["changes"], [{"path": "/home/user/codexd_demo/wd/durfmt.py", "kind": "update"}])
        self.assertIn("+def parse(s: str) -> int:", a2["diff"])
        dec = [r for r in recs if r["kind"] == "approval_decision"]
        # 用户的决定：actor=commander、by=用户、decision_id=U<n>；失效：actor=driver、by=驱动、decision=expired
        self.assertEqual([(r["actor"], r["extra"]["aid"], r["extra"]["decision"], r["extra"]["by"]) for r in dec],
                         [("commander", "A1", "accept", "用户"), ("driver", "A2", "expired", "驱动")])
        self.assertRegex(dec[0]["extra"]["decision_id"], r"^U\d+$")
        q = {r["extra"]["qid"]: r["extra"] for r in recs if r["kind"] == "question"}
        self.assertEqual((q["Q1"].get("source"), q["Q2"].get("source")), ("requestUserInput", None))
        # commander 记录：Claude（默认 --by Claude，带会话 X 的 id）与用户（本程序调 codexctl 时去掉了 CLAUDE_* → 没有会话 id）
        cm = [(r["kind"], r["extra"].get("by"), r["extra"].get("claude_session_id")) for r in recs if r["actor"] == "commander"]
        self.assertEqual(cm, [("start", "Claude", self.X), ("approval_decision", "用户", None), ("interrupt", "用户", None),
                              ("queue", "用户", None), ("answer", "用户", None), ("answer", "Claude", self.X),
                              ("steer", "用户", None)])
        # 插话 / 排队的 deliver 带 extra.files，对得上 commander 记录的 extra.file
        files = [r["extra"]["file"] for r in recs if r["actor"] == "commander" and r["kind"] in ("steer", "queue")]
        dl = [r["extra"]["files"] for r in recs if r["actor"] == "driver" and r["kind"] == "deliver"]
        self.assertEqual(dl, [[f] for f in files])

    def test_ctl_log_outcomes(self):
        log = {c["note"]: c for c in json.loads((GEN / "ctl_log.json").read_text(encoding="utf-8"))["calls"]}
        self.assertEqual(log["approve"]["argv"], ["approve", "--by", "用户", self.FIX_TD, "A1", "accept"])
        # 成功的 stdout 多了「，记为 decisions.md U<n>」后缀：消息照样取首行。决定文件在 $CODEXD_HOME/approvals/<任务键>/
        # （不在任务的 run/ 下，Codex 在沙箱里写不到，§17.8）——程序不依赖这个路径，只核对 codexctl 的输出
        self.assertRegex(log["approve"]["stdout"].strip(),
                         r"^已投放 \S+/\.codexd/approvals/[^/\s]+/A1\.json，记为 decisions\.md U\d+$")
        st, out = CX.ctl_outcome(log["approve"], "approve", None, "A1")
        self.assertEqual((st, out["ok"], out["message"], out["warning"]), (200, True, log["approve"]["stdout"].strip(), None))
        for k in ("approve_again", "approve_expired"):
            self.assertEqual(log[k]["rc"], 3)
            aid = log[k]["argv"][4]
            self.assertEqual(CX.ctl_outcome(log[k], "approve", None, aid), (409, {"error": "%s 已经决定过或已失效" % aid}))
        self.assertIn("失效", log["approve_expired"]["stderr"])
        self.assertEqual(log["approve_in_claude_env"]["rc"], 2)
        self.assertIn("只能由用户", log["approve_in_claude_env"]["stderr"])

    def test_pending_approvals_through_the_run(self):
        a1 = gen_snap("A1_pending")
        tr, t, now = self.tracker(a1["feed_last_seq"], a1["state"])
        s = tr.summary(t.key, now=now)
        self.assertEqual(s["status"], "waiting_approval")
        [a] = s["pending_approvals"]
        self.assertEqual(set(a), APPROVAL_KEYS)
        self.assertEqual((a["aid"], a["method"], a["cwd"], a["decisions"], a["from_subagent"], a["changes"]),
                         ("A1", "item/commandExecution/requestApproval", "/home/user/codexd_demo/wd", DECISIONS, False, []))
        self.assertEqual(a["command"], "/bin/bash -lc 'python3 -m pytest -q'")
        self.assertTrue(a["thread_id"].startswith("thr-"))
        c = tr.counts(now=now)
        # waiting_approval 在 codexd 里算「活动」，在本程序里算「等你」：waiting / approvals，不算 running
        self.assertEqual(c, {"running": 0, "waiting": 1, "approvals": 1,
                             "attn": {"kind": "approval", "task_id": "genlink", "text": "执行 python3 -m pytest -q"}})
        self.assertEqual(t.attn_ids(now), ["A1"])
        # 用户刚批准：feed 里有了决定（state 还是批准前的）→ 不再算待批
        dseq = next(r["seq"] for r in gen_records() if r["kind"] == "approval_decision" and r["extra"]["aid"] == "A1")
        tr, t, now = self.tracker(dseq, a1["state"])
        self.assertEqual(tr.summary(t.key, now=now)["pending_approvals"], [])
        self.assertEqual(tr.counts(now=now)["approvals"], 0)
        # 驱动切回 running（feed 的 state_change 比 state 新）→ 在跑
        tr, t, now = self.tracker(dseq + 1, a1["state"])
        self.assertEqual({k: tr.counts(now=now)[k] for k in ("running", "waiting", "approvals")},
                         {"running": 1, "waiting": 0, "approvals": 0})
        # 没有 state（或原版 codexd 那样 state 里没有 pending_approvals）→ 按 feed 推：有请求没决定的
        tr, t, now = self.tracker(a1["feed_last_seq"], None)
        self.assertEqual([x["aid"] for x in tr.summary(t.key, now=time.time())["pending_approvals"]], ["A1"])
        st = dict(a1["state"])
        st.pop("pending_approvals")
        tr, t, now = self.tracker(a1["feed_last_seq"], st)
        self.assertEqual([x["aid"] for x in tr.summary(t.key, now=now)["pending_approvals"]], ["A1"])

        a2 = gen_snap("A2_pending")
        tr, t, now = self.tracker(a2["feed_last_seq"], a2["state"])
        [a] = tr.summary(t.key, now=now)["pending_approvals"]
        self.assertEqual((a["aid"], a["command"], a["changes"]),
                         ("A2", None, [{"path": "/home/user/codexd_demo/wd/durfmt.py", "kind": "update"}]))
        self.assertIn("+def parse", a["diff"])
        self.assertEqual(tr.counts(now=now)["attn"]["text"], "改动 durfmt.py")
        # 用户打断 → 驱动记 A2 失效（actor=driver）→ 不再待批（state 仍是打断前的也一样）
        eseq = next(r["seq"] for r in gen_records() if r["kind"] == "approval_decision" and r["extra"]["aid"] == "A2")
        tr, t, now = self.tracker(eseq, a2["state"])
        self.assertEqual(tr.summary(t.key, now=now)["pending_approvals"], [])

    def test_questions_and_final_state(self):
        q1 = gen_snap("Q1_pending")
        tr, t, now = self.tracker(q1["feed_last_seq"], q1["state"])
        s = tr.summary(t.key, now=now)
        self.assertEqual((s["status"], s["pending_approvals"]), ("waiting_answer", []))
        [q] = s["pending_questions"]
        self.assertEqual((q["qid"], q["source"], q["options"], q["blocking"]), ("Q1", "requestUserInput", ["秒", "毫秒"], True))
        self.assertEqual(tr.counts(now=now), {"running": 0, "waiting": 1, "approvals": 0,
                                              "attn": {"kind": "question", "task_id": "genlink", "text": "时长默认用什么单位输出？"}})
        q2 = gen_snap("Q2_pending")
        tr, t, now = self.tracker(q2["feed_last_seq"], q2["state"])
        [q] = tr.summary(t.key, now=now)["pending_questions"]
        self.assertEqual((q["qid"], q["source"], q["recommend"]), ("Q2", None, "ValueError"))
        # 最终：done，审批 / 提问都清空，不计数
        final = json.loads((GEN / "state.json").read_text(encoding="utf-8"))
        tr, t, now = self.tracker(None, final)
        s = tr.summary(t.key, now=now)
        self.assertEqual((s["status"], s["pending_approvals"], s["pending_questions"], s["outcome"]),
                         ("done", [], [], "succeeded"))
        self.assertEqual(tr.counts(now=now), {"running": 0, "waiting": 0, "approvals": 0, "attn": None})
        self.assertEqual(t.attn_ids(now), [])
        # 沙箱 / 审批 / 审查者（§17.8）：驱动记下的实际生效值进摘要（面板头部 chip 只看它们）；启动时没显式指定 → 指定值都是 null
        self.assertEqual({k: s[k] for k in ("effective_sandbox", "effective_approval_policy", "effective_approvals_reviewer",
                                            "effective_network_access", "sandbox", "approval_policy", "approvals_reviewer")},
                         {"effective_sandbox": "readOnly", "effective_approval_policy": "on-request", "effective_approvals_reviewer": "user",
                          "effective_network_access": False, "sandbox": None, "approval_policy": None, "approvals_reviewer": None})


@unittest.skipUnless((CODEXD_SRC / "install.sh").is_file() and (CODEXD_SRC / "tests" / "fake_appserver.py").is_file(),
                     "没有 plugins/codex-commander/codexd")
class RealGenericCodexctlApproveTests(unittest.TestCase):
    """用真的通用版 codexd（它自己的 install.sh 装进临时 HOME/.codexd）核对本程序的 argv（codex_ctl_argv）+ 环境（codex_ctl_env）：
    真驱动 + codexd 自带的假 app-server（剧本：两个命令审批，然后挂住），不起真 Codex；第一次 rc 0、再批 rc 3、环境里带 CLAUDE 变量
    rc 2、不在可选范围的决定 rc 2。只经 codexctl 和 state.json / feed 观察，不依赖审批请求 / 决定文件放在哪里。"""
    POLICY = "[driver]\nheartbeat_sec = 1\nask_hold_minutes = 2\n"

    def setUp(self):
        self.base = os.path.realpath(tempfile.mkdtemp(prefix="ccrgx"))
        self.home = os.path.join(self.base, "home")
        self.chome = os.path.join(self.home, ".codexd")
        self.fake = os.path.join(self.base, "fake")
        for d in (self.home, self.fake, os.path.join(self.base, "tmp"), os.path.join(self.base, "codex")):
            os.makedirs(d)
        env = {k: v for k, v in os.environ.items()
               if not (k == "CLAUDECODE" or k.startswith(("CLAUDE_CODE_", "CODEXD_", "CODEX_")))}
        env.update(HOME=self.home, TMPDIR=os.path.join(self.base, "tmp"), CODEX_HOME=os.path.join(self.base, "codex"),
                   CODEXD_PYTHON=sys.executable, CODEXD_CODEX_BIN=str(CODEXD_SRC / "tests" / "fake_appserver.py"),
                   CODEXD_FAKE_DIR=self.fake, CODEXD_START_CHECK="0.5", CODEXD_POLL_INTERVAL="0.2",
                   CODEXD_SUPERVISE_INTERVAL="0.5", CODEXD_STOP_GRACE="5", CODEXD_KILL_WAIT="2")
        self.drv_env = env
        self.addCleanup(self._cleanup)
        r = subprocess.run(["sh", str(CODEXD_SRC / "install.sh")], env=env, capture_output=True, text=True, timeout=120,
                           cwd=self.base)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        with open(os.path.join(self.chome, "policy.toml"), "w") as f:
            f.write(self.POLICY)
        # 本机 agent 的环境：PATH 只有系统目录、不带 CODEXD_HOME（装好的 codexctl 按安装位置推出来）；app 可能是从 Claude Code 里启动的
        self.agent_env = {"HOME": self.home, "PATH": "/usr/bin:/bin:/usr/sbin:/sbin", "LANG": "en_US.UTF-8",
                          "TMPDIR": env["TMPDIR"], "CLAUDECODE": "1", "CLAUDE_CODE_SESSION_ID": "x",
                          "CLAUDE_CODE_ENTRYPOINT": "cli", "CLAUDE_CODE_OTHER": "y"}
        self.ctl = NA.codex_find_ctl(self.home)

    def _cleanup(self):
        pids = []
        for p in glob_paths(self.base, "launches.jsonl"):
            with open(p) as f:
                pids += [json.loads(x).get("pid") for x in f if x.strip()]
        for p in glob_paths(self.base, "state.json"):
            try:
                with open(p) as f:
                    pids.append(json.load(f).get("driver_pid"))
            except (OSError, ValueError):
                pass
        for pid in pids:
            try:
                if isinstance(pid, int) and os.getpgid(pid) == pid:
                    os.killpg(pid, 9)
            except OSError:
                pass
        shutil.rmtree(self.base, True)

    def start_task(self):
        td = os.path.join(self.home, "proj", "tasks", "t1")
        wd = os.path.join(self.home, "proj", "wd")
        os.makedirs(td)
        os.makedirs(wd)
        with open(os.path.join(td, "task.md"), "w") as f:
            f.write("# t1\n")
        req = lambda item, cmd: {"op": "request", "method": "item/commandExecution/requestApproval", "timeout": 60,
                                 "params": {"itemId": item, "startedAtMs": 1, "command": cmd, "cwd": wd, "environmentId": "local"}}
        with open(os.path.join(self.fake, "script.json"), "w") as f:
            json.dump({"turns": [[req("c1", "ls"), req("c2", "pwd"), {"op": "hang"}]]}, f)
        r = subprocess.run([self.ctl, "start", td, "--workdir", wd], env=self.drv_env, capture_output=True, text=True,
                           timeout=90, cwd=wd)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        return os.path.realpath(td)

    def wait_pending(self, td, aids, timeout=30):
        end = time.time() + timeout
        st = {}
        while time.time() < end:
            try:
                with open(os.path.join(td, "run", "state.json")) as f:
                    st = json.load(f)
            except (OSError, ValueError):
                st = {}
            if st.get("status") == "waiting_approval" and st.get("pending_approvals") == aids:
                return st
            time.sleep(0.1)
        self.fail("等待待批 %s 超时：%s" % (aids, {k: st.get(k) for k in ("status", "pending_approvals", "error")}))

    def run_ctl(self, td, aid, dec, env):
        argv = NA.codex_ctl_argv(self.ctl, "approve", td, aid=aid, decision=dec)
        r = subprocess.run(argv, env=env, capture_output=True, text=True, timeout=60, cwd=self.chome)
        return {"rc": r.returncode, "stdout": r.stdout, "stderr": r.stderr}

    def test_install_layout_found(self):
        link = os.path.join(self.chome, "bin", "codexctl")
        self.assertEqual(self.ctl, link)
        self.assertTrue(os.path.islink(link))
        info = CS.codexd_info(self.home)
        ver = (CODEXD_SRC / "VERSION").read_text().strip()
        self.assertEqual((info["kind"], info["version"], info["broken"]), ("generic", ver, False))

    def test_approve_rc_and_env(self):
        td = self.start_task()
        self.wait_pending(td, ["A1"])
        clean = NA.codex_ctl_env(self.agent_env)
        self.assertFalse([k for k in clean if k == "CLAUDECODE" or k.startswith("CLAUDE_CODE_")])
        # 带 CLAUDE 变量（没经过 codex_ctl_env）→ codexctl 拒绝（rc 2），请求仍待批
        r = self.run_ctl(td, "A1", "accept", dict(self.agent_env))
        self.assertEqual(r["rc"], 2, r)
        self.assertEqual(CX.ctl_outcome(r, "approve", None, "A1")[0], 500)
        self.wait_pending(td, ["A1"], timeout=3)
        # 本程序的环境 → rc 0
        r = self.run_ctl(td, "A1", "accept", clean)
        self.assertEqual(r["rc"], 0, r)
        st, out = CX.ctl_outcome(r, "approve", None, "A1")
        self.assertEqual((st, out["ok"]), (200, True))
        self.assertTrue(out["message"].startswith("已投放 "), out)
        # 再批一次 → rc 3 → 409
        r = self.run_ctl(td, "A1", "decline", clean)
        self.assertEqual(r["rc"], 3, r)
        self.assertEqual(CX.ctl_outcome(r, "approve", None, "A1"), (409, {"error": "A1 已经决定过或已失效"}))
        # 驱动收到决定 → 下一个请求 A2；不在可选范围的决定 → rc 2
        self.wait_pending(td, ["A2"])
        r = self.run_ctl(td, "A2", "approveWeird", clean)
        self.assertEqual(r["rc"], 2, r)
        # feed：用户的决定 actor=commander、by=用户、没有 claude_session_id（环境已去掉 CLAUDE_*）
        with open(os.path.join(td, "run", "feed.jsonl"), encoding="utf-8") as f:
            recs = [json.loads(x) for x in f if x.strip()]
        dec = [x for x in recs if x["kind"] == "approval_decision"]
        self.assertEqual([(x["actor"], x["extra"]["aid"], x["extra"]["decision"], x["extra"]["by"], "claude_session_id" in x["extra"])
                          for x in dec], [("commander", "A1", "accept", "用户", False)])
        subprocess.run([self.ctl, "stop", td, "测试结束"], env=self.drv_env, capture_output=True, text=True, timeout=60,
                       cwd=self.base)


def glob_paths(base, name):
    out = []
    for root, _dirs, files in os.walk(base):
        if name in files:
            out.append(os.path.join(root, name))
    return out


def _only_own_tests(cls, base):
    """继承了 tests/test_codex.py 的夹具（setUp 等），但不重复跑那边的用例。"""
    for name in dir(base):
        if name.startswith("test_") and name not in cls.__dict__:
            setattr(cls, name, None)


_only_own_tests(AgentApproveTests, TC.AgentCtlTests)
_only_own_tests(SessionApproveTests, TC.SessionCodexTests)


if __name__ == "__main__":
    unittest.main()
