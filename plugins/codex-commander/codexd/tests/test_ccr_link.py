"""CC Remote Chat 对接（plan.md R9）的测试：
1. codexctl 把 CLAUDE_CODE_SESSION_ID 并进 registry.jsonl 的 claude_session_ids，feed 的 commander 记录带 claude_session_id；
2. steer / queue / interrupt --by 用户：decisions.md 记 U 条目，Codex 收到「[用户插话] 」/「[用户排队消息] 」前缀；
3. 驱动的 deliver 记录 extra.files 带送达的控制文件名。
全部用临时 CODEXD_HOME（假驱动 / 真驱动 + 假 app-server），不碰 ~/.codexd。运行：~/slurm_jobs/codexd/tests/run_tests.sh"""
import json
import os
import re
import sys
import time
import unittest

TESTS = os.path.dirname(os.path.realpath(__file__))
ROOT = os.path.dirname(TESTS)
sys.path.insert(0, ROOT)
sys.path.insert(0, TESTS)
import common as C  # noqa: E402
from test_codexctl import Base  # noqa: E402
from test_driver import DriverBase, DONE, FAST_POLICY  # noqa: E402

SID_A = "11111111-2222-4333-8444-555555555555"
SID_B = "AAAAAAAA-BBBB-4CCC-8DDD-EEEEEEEEEEEE"   # 大写：登记时统一成小写


def reg_lines(home):
    p = os.path.join(home, "registry.jsonl")
    out = []
    if os.path.exists(p):
        for x in open(p, encoding="utf-8"):
            try:
                out.append(json.loads(x))
            except ValueError:
                pass
    return out


def feed_recs(td):
    p = os.path.join(td, "run", "feed.jsonl")
    return [json.loads(x) for x in open(p, encoding="utf-8")] if os.path.exists(p) else []


class TRegistryUnit(unittest.TestCase):
    """common.register_task / claude_session_id（进程内，临时 CODEXD_HOME）。"""

    def setUp(self):
        import tempfile
        self.tmp = tempfile.mkdtemp(prefix="codexd_ccr_")
        self.home = os.path.join(self.tmp, "home")
        os.makedirs(self.home)
        self.old_env = {k: os.environ.get(k) for k in ("CODEXD_HOME", "CLAUDE_CODE_SESSION_ID")}
        os.environ["CODEXD_HOME"] = self.home
        os.environ.pop("CLAUDE_CODE_SESSION_ID", None)
        self.td = os.path.join(self.tmp, "tasks", "R")
        os.makedirs(self.td)

    def tearDown(self):
        import shutil
        for k, v in self.old_env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_env_must_be_uuid(self):
        self.assertIsNone(C.claude_session_id())
        for bad in ("", "abc", "11111111-2222-4333-8444-55555555555", SID_A + "x", " ; rm -rf /"):
            os.environ["CLAUDE_CODE_SESSION_ID"] = bad
            self.assertIsNone(C.claude_session_id(), bad)
        os.environ["CLAUDE_CODE_SESSION_ID"] = " " + SID_B + "\n"
        self.assertEqual(C.claude_session_id(), SID_B.lower())

    def test_merge_keeps_list_and_first_registered_at(self):
        td = os.path.realpath(self.td)
        # 旧格式的行（没有 claude_session_ids、没有 feed）照常工作
        with open(os.path.join(self.home, "registry.jsonl"), "w") as f:
            f.write(json.dumps({"task_id": "R", "task_dir": td, "registered_at": "2026-12-01T00:00:00+08:00"}) + "\n")
            f.write("坏行\n")
        self.assertEqual(C.registry_entries()[0]["task_dir"], td)
        self.assertFalse(C.register_task(td))                       # 驱动/feed 的登记：已登记不动
        self.assertTrue(C.register_task(td, claude_session_id=SID_A))
        self.assertFalse(C.register_task(td, claude_session_id=SID_A))   # 已含不写
        self.assertTrue(C.register_task(td, claude_session_id="b" * 8 + "-0000-4000-8000-" + "0" * 12))
        self.assertFalse(C.register_task(td))
        lines = [x for x in reg_lines(self.home)]
        self.assertEqual(len(lines), 3)
        last = lines[-1]
        self.assertEqual(last["claude_session_ids"], [SID_A, "b" * 8 + "-0000-4000-8000-" + "0" * 12])
        self.assertEqual(last["registered_at"], "2026-12-01T00:00:00+08:00")   # 沿用首次
        self.assertEqual(last["feed"], C.feed_path(td))
        self.assertEqual(last["task_id"], "R")
        ent = C.registry_entries()
        self.assertEqual(len(ent), 1)
        self.assertEqual(ent[0]["claude_session_ids"][0], SID_A)

    def test_union_over_all_lines(self):
        """即使中间有一行（例如别的程序写的）丢了列表，再合并时也把所有行出现过的 id 都带上。"""
        td = os.path.realpath(self.td)
        self.assertTrue(C.register_task(td, claude_session_id=SID_A))
        with open(os.path.join(self.home, "registry.jsonl"), "a") as f:
            f.write(json.dumps({"task_id": "R", "task_dir": td, "registered_at": "x"}) + "\n")
        self.assertTrue(C.register_task(td, claude_session_id=SID_B.lower()))
        self.assertEqual(reg_lines(self.home)[-1]["claude_session_ids"], [SID_A, SID_B.lower()])

    def test_new_and_create_false(self):
        td = os.path.realpath(self.td)
        self.assertFalse(C.register_task(td, claude_session_id=SID_A, create=False))
        self.assertEqual(reg_lines(self.home), [])
        self.assertTrue(C.register_task(td))
        self.assertNotIn("claude_session_ids", reg_lines(self.home)[0])   # 没有会话 id 时与旧格式完全一样
        self.assertEqual(sorted(reg_lines(self.home)[0]), ["feed", "registered_at", "task_dir", "task_id"])


class TCtlClaudeSession(Base):
    """codexctl（假驱动）：登记 Claude 会话、feed 带 claude_session_id、--by 用户 的 U 条目。"""

    def setUp(self):
        super().setUp()
        self.env.pop("CLAUDE_CODE_SESSION_ID", None)

    def ctl_as(self, sid, *args, ok=True):
        old = self.env.get("CLAUDE_CODE_SESSION_ID")
        if sid is None:
            self.env.pop("CLAUDE_CODE_SESSION_ID", None)
        else:
            self.env["CLAUDE_CODE_SESSION_ID"] = sid
        try:
            return self.ctl(*args, ok=ok)
        finally:
            if old is None:
                self.env.pop("CLAUDE_CODE_SESSION_ID", None)
            else:
                self.env["CLAUDE_CODE_SESSION_ID"] = old

    def test_registry_and_feed_session_ids(self):
        td = self.task("CS", {"start": [{"op": "wait_ctl", "count": 2, "timeout": 20}, {"op": "done"}]})
        rtd = os.path.realpath(td)
        self.ctl_as(SID_A, "show", td, ok=None)             # 只有 task.md、没登记：show 不登记（start 才登记）
        self.assertEqual(reg_lines(self.home), [])
        self.ctl_as(SID_A, "start", td)
        lines = [e for e in reg_lines(self.home) if e["task_dir"] == rtd]
        self.assertEqual(lines[0]["claude_session_ids"], [SID_A])
        first_at = lines[0]["registered_at"]
        self.until(lambda: self.state(td)["status"] == "running", msg="假驱动 running")
        self.ctl_as(SID_A, "show", "CS")                    # 已含：不写
        self.ctl_as("not-a-uuid", "steer", "CS", "插话甲")   # 不是 UUID：当没有
        self.ctl_as(SID_B, "queue", "CS", "排队乙")          # 新会话（例如用户在别的 Claude 会话里）：并进去
        self.ctl_as(SID_B, "show", "CS")
        self.ctl_as(None, "show", "CS")
        lines = [e for e in reg_lines(self.home) if e["task_dir"] == rtd]
        self.assertEqual(len(lines), 2, lines)
        self.assertEqual(lines[-1]["claude_session_ids"], [SID_A, SID_B.lower()])
        self.assertEqual(lines[-1]["registered_at"], first_at)
        self.assertEqual(lines[-1]["feed"], C.feed_path(rtd))
        self.until(lambda: self.state(td)["status"] == "done", msg="假驱动处理完")
        cm = {r["kind"]: r for r in feed_recs(td) if r["actor"] == "commander"}
        self.assertEqual(cm["start"]["extra"]["claude_session_id"], SID_A)
        self.assertNotIn("claude_session_id", cm["steer"]["extra"])
        self.assertEqual(cm["queue"]["extra"]["claude_session_id"], SID_B.lower())
        # 读取方：同一 task_dir 以最后一行为准
        ent = [e for e in C.registry_entries() if e["task_dir"] == rtd]
        self.assertEqual(ent[0]["claude_session_ids"], [SID_A, SID_B.lower()])

    def test_supervise_does_not_record_session(self):
        """wait 的监督循环（自动续接/交接）不是 Claude 会话的操作：期间 current_claude_session() 为空。"""
        import importlib
        os.environ["CLAUDE_CODE_SESSION_ID"] = SID_A
        try:
            ctl = importlib.import_module("codexctl")
            self.assertEqual(ctl.current_claude_session(), SID_A)
            seen = []
            orig = ctl._supervise
            ctl._supervise = lambda policy, log: seen.append(ctl.current_claude_session())
            try:
                ctl.supervise({}, None)
            finally:
                ctl._supervise = orig
            self.assertEqual(seen, [None])
            self.assertEqual(ctl.current_claude_session(), SID_A)
        finally:
            os.environ.pop("CLAUDE_CODE_SESSION_ID", None)

    def test_user_decisions_U_entries(self):
        td = self.task("U", {"start": [{"op": "wait_ctl", "count": 5, "timeout": 25}, {"op": "done"}]})
        with open(os.path.join(td, "decisions.md"), "w", encoding="utf-8") as f:
            f.write("D1 [第1轮 提问] 问：Q1 x 答：y 决定人：Opus\nS1 [中断 2026-12-03 10:00:00] 原因：测试。")   # 末尾没换行
        self.ctl("start", td)
        self.until(lambda: self.state(td)["status"] == "running", msg="假驱动 running")
        long = "第一行\n第二行  " + "长" * 400
        r = self.ctl("steer", "U", long, "--by", "用户")
        self.assertIn("U1", r.stdout)
        self.ctl("queue", "U", "做完再\n看看日志", "--by", "用户")
        self.ctl("steer", "U", "指挥者的插话", "--by", "Opus")
        self.ctl("queue", "U", "指挥者排队")
        self.ctl("interrupt", "U", "方向\n不对", "--by", "用户")
        self.until(lambda: self.state(td)["status"] == "done", msg="假驱动处理完控制文件")
        dec = open(os.path.join(td, "decisions.md"), encoding="utf-8").read()
        ulines = re.findall(r"(?m)^U\d+ .*$", dec)
        self.assertEqual(len(ulines), 3, dec)
        self.assertTrue(ulines[0].startswith("U1 [第1轮 用户插话] 第一行 第二行 长"), ulines[0])
        body = ulines[0].split("] ", 1)[1]
        self.assertEqual(body, ("第一行 第二行 " + "长" * 400)[:300] + "…")
        self.assertEqual(ulines[1], "U2 [第1轮 用户排队] 做完再 看看日志")
        self.assertEqual(ulines[2], "U3 [第1轮 用户打断] 方向 不对")
        self.assertIn("原因：测试。\nU1 ", dec)                 # 原文件末尾没换行时先补换行
        self.assertEqual(re.findall(r"(?m)^[DSW]\d+", dec), ["D1", "S1"])   # 不影响 D/S 编号
        # 用户的控制文件名带 -user，指挥者的不带；feed 的 file 与之一致，带 U 号
        done = sorted(os.listdir(os.path.join(td, "run", "ctl", "done")))
        self.assertEqual(len([n for n in done if n.endswith("-user.md")]), 2, done)
        cm = [r for r in feed_recs(td) if r["actor"] == "commander" and r["kind"] in ("steer", "queue", "interrupt")]
        self.assertEqual([(r["kind"], r["extra"]["by"]) for r in cm],
                         [("steer", "用户"), ("queue", "用户"), ("steer", "Opus"), ("queue", "Claude"), ("interrupt", "用户")])
        self.assertTrue(cm[0]["extra"]["file"].startswith("steer-") and cm[0]["extra"]["file"].endswith("-user.md"))
        self.assertTrue(cm[1]["extra"]["file"].startswith("queue-") and cm[1]["extra"]["file"].endswith("-user.md"))
        self.assertFalse(cm[2]["extra"]["file"].endswith("-user.md"))
        self.assertEqual([r["extra"].get("decision_id") for r in cm], ["U1", "U2", None, None, "U3"])
        self.assertIn(cm[0]["extra"]["file"], done)


class TDriverUserMessages(DriverBase):
    """真驱动 + 假 app-server：用户前缀、指挥者插话不变、旧格式控制文件、deliver 的 extra.files。"""

    def setUp(self):
        super().setUp()
        self.env.pop("CLAUDE_CODE_SESSION_ID", None)

    def test_user_steer_queue_prefix_and_receipts(self):
        go = os.path.join(self.tmp, "go_flag")
        td, fd, wd = self.task("usr", [
            [{"op": "wait_steer", "count": 2, "timeout": 30}, {"op": "wait_file", "path": go, "timeout": 30}],
            [DONE]])
        self.start(td, fd, wd)
        self.wait_state(td, lambda s: s.get("status") == "running" and s.get("turn_id"), 20)
        self.ctl(td, fd, "steer", "usr", "插话A：换成方案二")
        self.wait_state(td, lambda s: len(self.methods(fd, "turn/steer")) >= 1, 10, "指挥者插话送达")
        self.ctl(td, fd, "steer", "usr", "  插话B：先别删文件\n", "--by", "用户")
        self.wait_state(td, lambda s: len(self.methods(fd, "turn/steer")) >= 2, 10, "用户插话送达")
        steers = ["".join(x.get("text", "") for x in p["input"]) for p in self.methods(fd, "turn/steer")]
        self.assertEqual(steers[0], "插话A：换成方案二")                  # 指挥者的插话保持原样
        self.assertEqual(steers[1], "[用户插话] 插话B：先别删文件")
        # 排队：用户的、指挥者的、旧格式（手工放的、不带 -user）各一条
        self.ctl(td, fd, "queue", "usr", "排队C：做完再看看日志", "--by", "用户")
        self.ctl(td, fd, "queue", "usr", "排队D：指挥者的")
        ctl = os.path.join(td, "run", "ctl")
        C.atomic_write_text(os.path.join(ctl, "queue-20000101T000000_000000.md"), "排队E：旧文件\n")
        time.sleep(0.5)
        open(go, "w").close()
        self.done(td)
        t2 = self.turn_texts(fd)[1]
        self.assertIn("[用户排队消息] 排队C：做完再看看日志", t2)
        self.assertIn("[指挥者排队消息] 排队D：指挥者的", t2)
        self.assertIn("[指挥者排队消息] 排队E：旧文件", t2)
        self.assertNotIn("[指挥者排队消息] [用户", t2)
        self.assertNotIn("[指挥者插话] [用户", t2)
        recs = self.feed_all(td)
        cm = {(r["kind"], r["extra"]["by"]): r["extra"]["file"] for r in recs
              if r["actor"] == "commander" and r["kind"] in ("steer", "queue")}
        dl = [r for r in recs if r["actor"] == "driver" and r["kind"] == "deliver"]
        st_dl = [r for r in dl if r["extra"].get("via") == "steer"]
        self.assertEqual([r["extra"]["files"] for r in st_dl], [[cm[("steer", "Claude")]], [cm[("steer", "用户")]]])
        self.assertEqual(st_dl[1]["extra"]["what"], "用户插话")
        self.assertTrue(st_dl[1]["text"].startswith("[用户插话] "))
        q_dl = [r for r in dl if r["extra"].get("log_kind") == "queue"]
        files = [f for r in q_dl for f in r["extra"]["files"]]
        self.assertEqual(sorted(files), sorted([cm[("queue", "用户")], cm[("queue", "Claude")],
                                                "queue-20000101T000000_000000.md"]))
        for r in q_dl:
            self.assertEqual(len(r["extra"]["files"]), 1)
            self.assertIn(r["extra"]["files"][0], r["text"])
        dec = open(os.path.join(td, "decisions.md"), encoding="utf-8").read()
        self.assertEqual(re.findall(r"(?m)^U\d+ \[[^\]]*\]", dec), ["U1 [第1轮 用户插话]", "U2 [第1轮 用户排队]"])
        acks = [e["summary"] for e in self.events(td) if e["type"] == "steer_ack"]
        self.assertTrue(acks[1].startswith("用户插话已送达"), acks)
        self.assertEqual(sorted(os.listdir(ctl)), ["done"])

    def test_user_steer_when_idle_becomes_new_round(self):
        td, fd, wd = self.task("usridle", [
            [{"op": "tool", "tool": "ask_commander", "args": {"blocking": True, "questions": [{"question": "x?"}]}}],
            [DONE]])
        with open(os.path.join(self.home, "policy.toml"), "w") as f:
            f.write(FAST_POLICY % {"hold": "0.02"})
        self.start(td, fd, wd)
        self.wait_state(td, lambda s: s.get("status") == "waiting_answer" and not s.get("turn_id")
                        and self.tool_results(fd), 20)
        self.ctl(td, fd, "steer", "usridle", "先别管问题，直接收尾", "--by", "用户")
        self.done(td)
        t2 = self.turn_texts(fd)[1]
        self.assertIn("[用户插话] 先别管问题，直接收尾", t2)
        self.assertNotIn("[指挥者插话]", t2)
        q_dl = [r for r in self.feed_all(td) if r["kind"] == "deliver" and r["extra"].get("log_kind") == "queue"]
        self.assertEqual(len(q_dl), 1)
        self.assertTrue(q_dl[0]["extra"]["files"][0].endswith("-user.md"))

    def feed_all(self, td):
        return feed_recs(td)


if __name__ == "__main__":
    unittest.main()
