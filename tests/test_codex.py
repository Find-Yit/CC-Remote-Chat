"""Codex 任务（codexd）可视化与插话（SPEC §17）的后端测试。

fixtures/codex/ 是 2026-12-03 服务器上两个试点任务的只读拷贝（已脱敏）：official_tiny（已完成）、sol_durfmt（在等回答 Q1），
registry.jsonl 是对应的登记表；ccr_link/ 是与真 codexd（§17.7 改动后）联调跑出来的任务（见 RealCodexdContractTests）。

红线：测试绝不用真实的 ~/.codexd，也绝不运行真实的 codexctl——一律用临时 CODEXD_HOME / HOME 与记录 argv 的假 codexctl。
"""
import ast
import json
import os
import pathlib
import queue
import shutil
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

from ccr import agent_link
from ccr import codextasks as CX
from ccr import fake_codex as FC
from ccr import node_agent as NA
from ccr import session as S
from tests import test_server as TS
from tests.test_session import Base as SessionBase, StubLink, UUID1, wait_until

ROOT = pathlib.Path(__file__).resolve().parent.parent
FIX = ROOT / "fixtures" / "codex"
AGENT = ROOT / "ccr" / "node_agent.py"
FAKE_SRC = (ROOT / "ccr" / "fake_codex.py").read_text(encoding="utf-8")
SID = "s0123456789ab"
CID2 = "11111111-2222-4333-8444-555555555555"

SUMMARY_KEYS = {"key", "task_id", "task_dir", "workdir", "status", "stale", "round", "turn_id", "model", "effort",
                "profile", "current", "last_progress", "tokens", "error", "waiting_job", "outcome", "summary",
                "files_modified", "pending_questions", "started_at", "updated_at", "last_event_at", "heartbeat_at",
                "subthreads", "total", "base", "gen", "truncated_head", "can_ctl", "tracking", "anchors", "last_seq", "hidden",
                "pending_approvals", "sandbox", "approval_policy", "approvals_reviewer", "effective_sandbox",
                "effective_approval_policy", "effective_approvals_reviewer", "effective_network_access"}
QUESTION_KEYS = {"qid", "question", "options", "recommend", "why", "impact", "blocking", "from_subagent", "asked_at",
                 "source"}


def fixture_records(name):
    return [NA.codex_record(line) for line in (FIX / name / "feed.jsonl").read_bytes().splitlines() if line.strip()]


def fixture_state(name):
    return NA.codex_clean_state(json.loads((FIX / name / "state.json").read_text(encoding="utf-8")))


def rw(c):
    """meta.codex 里与本测试相关的两个计数（approvals / attn 另有测试，§17.8）。"""
    return {k: c[k] for k in ("running", "waiting")} if isinstance(c, dict) else c


class TmpCodexd:
    """临时的 HOME + CODEXD_HOME + 任务目录（从 fixtures 拷贝），绝不碰真实的 ~/.codexd。"""

    def __init__(self, test):
        self.base = os.path.realpath(tempfile.mkdtemp(prefix="ccrcx"))
        test.addCleanup(shutil.rmtree, self.base, True)
        self.home = os.path.join(self.base, "home")
        self.chome = os.path.join(self.home, ".codexd")
        os.makedirs(self.chome)
        self.reg = []

    def task(self, name, src=None, ids=None, task_id=None):
        td = os.path.join(self.home, "tasks", name)
        os.makedirs(os.path.join(td, "run"))
        src = src if src is not None else name
        if src:
            for f in ("feed.jsonl", "state.json"):
                shutil.copy(FIX / src / f, os.path.join(td, "run", f))
        e = {"task_id": task_id or name, "task_dir": td, "feed": td + "/run/feed.jsonl", "registered_at": "x"}
        if ids is not None:
            e["claude_session_ids"] = ids
        self.reg.append(e)
        self.write_reg()
        return td

    def write_reg(self):
        with open(os.path.join(self.chome, "registry.jsonl"), "w", encoding="utf-8") as f:
            for e in self.reg:
                f.write(json.dumps(e, ensure_ascii=False) + "\n")

    def watcher(self, **kw):
        kw.setdefault("autostart", False)
        return NA.CodexWatcher(home=self.home, chome=self.chome, fake=False, **kw)


class Emits:
    """收集 node_agent.emit 发出的事件。"""

    def __init__(self, test):
        self.events = []
        p = mock.patch.object(NA, "emit", side_effect=self.events.append)
        p.start()
        test.addCleanup(p.stop)

    def codex(self, removed=None):
        return [e for e in self.events if e.get("ev") == "codex" and (removed is None or bool(e.get("removed")) == removed)]

    def records(self, td=None):
        return [r for e in self.codex(False) if td is None or e["task_dir"] == td for r in e["records"]]


# ============================================================================ 1. 命令解析（§17.2 第 2 条）
class HintTests(unittest.TestCase):
    def h(self, cmd, cwd="/proj"):
        return [(x["task"], x["cwd"], x["action"]) for x in CX.extract_hints(cmd, cwd)]

    def test_basic_and_cd(self):
        self.assertEqual(self.h("codexctl start tasks/hello --model m --effort low"), [("tasks/hello", "/proj", "start")])
        self.assertEqual(self.h("cd /a/b && codexctl steer hello '先别动'"), [("hello", "/a/b", "steer")])
        self.assertEqual(self.h("cd sub; codexctl answer ../tasks/t1 Q1 \"A\" --by Opus"),
                         [("../tasks/t1", "/proj/sub", "answer")])
        self.assertEqual(self.h("cd ~/proj && codexctl start --model m tasks/z"), [("tasks/z", "~/proj", "start")])
        self.assertEqual(self.h("cd && codexctl show t"), [("t", "~", "show")])
        self.assertEqual(self.h("cd - && codexctl show tasks/t"), [("tasks/t", None, "show")])   # cd - 未知

    def test_wrappers_and_paths(self):
        self.assertEqual(self.h("CODEXD_HOME=/x setsid nohup ~/slurm_jobs/codexd/codexctl queue t 'm' > log 2>&1 &"),
                         [("t", "/proj", "queue")])
        self.assertEqual(self.h("timeout 120 bash ~/slurm_jobs/codexd/codexctl interrupt --by Opus /abs/t"),
                         [("/abs/t", None, "interrupt")])
        self.assertEqual(self.h("env -u X A=1 nice -n 5 codexctl stop t2"), [("t2", "/proj", "stop")])
        self.assertEqual(self.h("python3 ~/slurm_jobs/codexd/codexctl.py rework t9 x"), [("t9", "/proj", "rework")])
        self.assertEqual(self.h("codexctl steer $HOME/tasks/x 'hi'"), [("~/tasks/x", None, "steer")])
        self.assertEqual(self.h('codexctl steer "${HOME}/tasks/y" hi'), [("~/tasks/y", None, "steer")])
        self.assertEqual(self.h("codexctl steer ~/tasks/z hi"), [("~/tasks/z", None, "steer")])
        self.assertEqual(self.h("bash -lc 'cd /w && codexctl resume tk \"go\"'; codexctl show k"),
                         [("tk", "/w", "resume"), ("k", "/proj", "show")])   # bash -c 里的 cd 不影响外面
        self.assertEqual(self.h("codexctl handoff --model m --reason=r t5"), [("t5", "/proj", "handoff")])

    def test_not_counted(self):
        # heredoc 正文、变量、只是提到、不带任务的子命令
        self.assertEqual(self.h("cat > task.md <<'EOF'\ncodexctl start tasks/nope\nEOF\ncodexctl show tasks/yes"),
                         [("tasks/yes", "/proj", "show")])
        self.assertEqual(self.h("cat <<-EOF | x\n\tcodexctl start no\n\tEOF\ncodexctl start yes2"),
                         [("yes2", "/proj", "start")])
        self.assertEqual(self.h("for t in A B; do codexctl stop tasks/$t; done"), [])
        self.assertEqual(self.h("codexctl steer \"$T\" hi"), [])
        self.assertEqual(self.h("codexctl steer `pick` hi"), [])
        self.assertEqual(self.h("codexctl ps --all; codexctl wait --any; codexctl help; codexctl watch t"), [])
        self.assertEqual(self.h("echo codexctl start x; grep 'codexctl start foo' f; git commit -m 'codexctl stop y'"), [])
        self.assertEqual(self.h("ls"), [])
        self.assertEqual(CX.extract_hints(None), [])
        self.assertEqual(CX.extract_hints("codexctl start t", cwd="relative/cwd"), [{"task": "t", "cwd": None,
                                                                                     "action": "start"}])

    def test_relative_without_cwd(self):
        self.assertEqual(self.h("codexctl start tasks/a", cwd=None), [("tasks/a", None, "start")])


# ============================================================================ 2. agent：登记表 / feed / state 解析与裁剪
class AgentParseTests(unittest.TestCase):
    def test_registry_last_line_wins_and_ids(self):
        data = (FIX / "registry.jsonl").read_bytes()
        reg = NA.codex_parse_registry(data)
        self.assertEqual([e["task_id"] for e in reg.values()], ["sol_durfmt", "official_tiny"])
        td = next(iter(reg))
        extra = json.dumps({"task_id": "sol_durfmt", "task_dir": td, "claude_session_ids": [UUID1, "bad", 3]})
        reg2 = NA.codex_parse_registry(data + extra.encode() + b"\nnot json\n[1]\n{\"task_dir\": \"rel/x\"}\n")
        self.assertEqual(list(reg2), [os.path.dirname(td) + "/official_tiny", td])   # 最后登记的排在后面
        self.assertEqual(reg2[td]["claude_session_ids"], [UUID1])

    def test_fixture_records_and_state(self):
        recs = fixture_records("sol_durfmt")
        self.assertEqual(len(recs), 30)
        self.assertEqual([r["seq"] for r in recs], list(range(1, 31)))
        self.assertFalse(any(r.get("clipped") for r in recs))
        q = recs[-2]
        self.assertEqual((q["kind"], q["extra"]["qid"], q["extra"]["recommend"]), ("question", "Q1", "A"))
        st = fixture_state("sol_durfmt")
        self.assertEqual((st["status"], st["pending_questions"], st["subthreads"]), ("waiting_answer", ["Q1"], 0))
        self.assertNotIn("codex_home", st)
        self.assertNotIn("sqlite_home", st)
        self.assertNotIn("pending_tool_calls", st)
        self.assertEqual(fixture_state("official_tiny")["status"], "done")

    def test_clip(self):
        r = NA.codex_record(json.dumps({"seq": 1, "actor": "codex", "kind": "command_end", "text": "x" * 30000,
                                        "extra": {"command": "c" * 5000, "diff": "d" * 25000, "nested": {"a": ["e" * 5000]}}}))
        self.assertEqual(len(r["text"]), 20000)
        self.assertEqual(len(r["extra"]["command"]), 4000)
        self.assertEqual(len(r["extra"]["diff"]), 20000)
        self.assertEqual(len(r["extra"]["nested"]["a"][0]), 4000)
        self.assertTrue(r["clipped"])
        big = {"seq": 2, "actor": "codex", "kind": "file_change", "ts": "t", "round": 1, "text": "y" * 19000,
               "extra": {"k%d" % i: "z" * 3900 for i in range(30)}}
        r = NA.codex_record(json.dumps(big))
        self.assertEqual(set(r), {"actor", "kind", "seq", "ts", "round", "text", "extra", "clipped"})
        self.assertEqual((len(r["text"]), r["extra"], r["clipped"]), (2000, {}, True))
        self.assertLessEqual(NA._json_len(r), NA.CODEX_REC_MAX)
        self.assertIsNone(NA.codex_record(b"[1,2]"))
        self.assertIsNone(NA.codex_record(b"{bad"))

    def test_dir_rules(self):
        home, ch = "/h/u", "/h/u/.codexd"
        ok = NA.codex_dir_ok
        self.assertTrue(ok("/h/u/tasks/a", home, ch))
        for bad in ("tasks/a", "/h/u/tasks/../x", "/h/u/./x", "/h/u/.codexd/homes/a", "/h/u/.codexd/homes",
                    "/h/u/.codex/sessions", "/x/.codex/y", "/", "/h/u/a\nb", "/h/u/a/", None, 3):
            self.assertFalse(ok(bad, home, ch), bad)

    def test_resolve_hint(self):
        reg = {"/h/u/proj/tasks/a": {"task_id": "a"}, "/h/u/tasks/b": {"task_id": "b"}}
        by_id = {"a": ["/h/u/proj/tasks/a"], "b": ["/h/u/tasks/b"]}
        r = lambda t, c=None: NA.codex_resolve_hint(t, c, reg, by_id, "/h/u")   # noqa: E731
        self.assertEqual(r("a"), {"/h/u/proj/tasks/a"})                       # 任务名
        self.assertEqual(r("tasks/a", "/h/u/proj"), {"/h/u/proj/tasks/a"})    # 相对 cwd
        self.assertEqual(r("tasks/a", "~/proj"), {"/h/u/proj/tasks/a"})       # cwd 里的 ~
        self.assertEqual(r("../tasks/a", "/h/u/proj/sub"), {"/h/u/proj/tasks/a"})
        self.assertEqual(r("~/tasks/b"), {"/h/u/tasks/b"})
        self.assertEqual(r("/h/u/tasks/b/"), {"/h/u/tasks/b"})
        self.assertEqual(r("tasks/a"), set())                                 # 相对路径没有 cwd
        self.assertEqual(r("~other/x"), set())
        self.assertEqual(r("nope", "/h/u"), set())

    def test_resolve_hint_same_name(self):
        """task_id 常与目录名相同、不同项目里会重名：路径命中就只用路径；按名字找只在路径没命中时作后备，重名时放弃（除非只有一个在 cwd 下）。"""
        reg = {"/p/a/tasks/fix_bug": {"task_id": "fix_bug"}, "/p/b/tasks/fix_bug": {"task_id": "fix_bug"},
               "/p/a/tasks/solo": {"task_id": "solo"}, "/p/c/fix_bug": {"task_id": "other"}}
        by_id = NA.codex_by_id({k: dict(v, claude_session_ids=[]) for k, v in reg.items()})
        r = lambda t, c=None: NA.codex_resolve_hint(t, c, reg, by_id, "/h")   # noqa: E731
        self.assertEqual(r("fix_bug", "/p/a/tasks"), {"/p/a/tasks/fix_bug"})   # 路径命中：不再按 id 加上 /p/b 的
        self.assertEqual(r("fix_bug", "/p/c"), {"/p/c/fix_bug"})               # 路径命中（id 不同也以路径为准）
        self.assertEqual(r("fix_bug", "/elsewhere"), set())                    # 路径没命中、id 重名 → 放弃
        self.assertEqual(r("fix_bug"), set())
        self.assertEqual(r("fix_bug", "/p/b"), {"/p/b/tasks/fix_bug"})        # 重名，但只有一个在 cwd 下
        self.assertEqual(r("fix_bug", "/p"), set())                            # cwd 下有两个：放弃
        self.assertEqual(r("solo", "/x"), {"/p/a/tasks/solo"})                 # 名字唯一：后备
        self.assertEqual(r("~/solo"), set())

    def test_json_recursion_and_deliver_files(self):
        deep = b"[" * 100000 + b"]" * 100000
        self.assertIsNone(NA.codex_record(deep))
        self.assertIsNone(NA.codex_record(b'{"a":' * 50000 + b"1" + b"}" * 50000))
        reg = NA.codex_parse_registry(deep + b"\n" + json.dumps({"task_id": "x", "task_dir": "/t/x"}).encode())
        self.assertEqual(list(reg), ["/t/x"])
        # driver deliver 记录的 extra.files（§17.7 第 3 条）：原样转发，不被裁掉
        files = ["notes/%03d.md" % i for i in range(150)]
        r = NA.codex_record(json.dumps({"seq": 9, "actor": "driver", "kind": "deliver", "text": "x",
                                        "extra": {"files": files, "kind": "steer"}}))
        self.assertEqual(r["extra"]["files"], files)
        self.assertNotIn("clipped", r)


# ============================================================================ 3. agent：增量读
class AgentReadTests(unittest.TestCase):
    def setUp(self):
        self.cx = TmpCodexd(self)
        self.td = self.cx.task("t1", src="")
        self.feed = os.path.join(self.td, "run", "feed.jsonl")
        self.w = self.cx.watcher()

    def line(self, seq, text="x"):
        return (json.dumps({"seq": seq, "actor": "codex", "kind": "info", "text": text}) + "\n").encode()

    def test_half_lines_replace_and_shrink(self):
        t = NA.CxFile(self.td)
        with open(self.feed, "wb") as f:
            f.write(self.line(1) + self.line(2)[:10])
        recs, reset = self.w.read_feed(t)
        self.assertEqual(([r["seq"] for r in recs], reset), ([1], False))
        with open(self.feed, "ab") as f:
            f.write(self.line(2)[10:] + self.line(3))
        recs, _ = self.w.read_feed(t)
        self.assertEqual([r["seq"] for r in recs], [2, 3])
        self.assertEqual(self.w.read_feed(t), ([], False))     # 没变化
        # 文件被替换（inode 变了）→ 从头读，reset
        tmp = self.feed + ".new"
        with open(tmp, "wb") as f:
            f.write(self.line(1, "new") + self.line(2, "new"))
        os.rename(tmp, self.feed)
        recs, reset = self.w.read_feed(t)
        self.assertTrue(reset)
        self.assertEqual([(r["seq"], r["text"]) for r in recs], [(1, "new"), (2, "new")])
        # 截短（同一 inode）→ reset
        with open(self.feed, "r+b") as f:
            f.truncate(len(self.line(1, "new")))
        recs, reset = self.w.read_feed(t)
        self.assertTrue(reset)
        self.assertEqual([r["seq"] for r in recs], [1])

    def test_first_read_tail_only(self):
        lines = b"".join(self.line(i, "p" * 50) for i in range(1, 201))
        with open(self.feed, "wb") as f:
            f.write(lines)
        with mock.patch.object(NA, "CODEX_FEED_TAIL", 1000):
            t = NA.CxFile(self.td)
            recs, _ = self.w.read_feed(t)
        self.assertTrue(t.truncated_head)
        n = len(self.line(200, "p" * 50))   # 末尾几行（三位数 seq）的长度
        self.assertEqual(len(recs), 1000 // n)                 # 只有完整的行
        self.assertEqual(recs[-1]["seq"], 200)
        # 正好落在行首（前一个字节是换行）：这一行也要
        with mock.patch.object(NA, "CODEX_FEED_TAIL", n * 3):
            t = NA.CxFile(self.td)
            recs, _ = self.w.read_feed(t)
        self.assertEqual([r["seq"] for r in recs], [198, 199, 200])

    def test_symlinks_not_followed(self):
        real = os.path.join(self.cx.base, "elsewhere.jsonl")
        with open(real, "wb") as f:
            f.write(self.line(1))
        os.symlink(real, self.feed)
        t = NA.CxFile(self.td)
        self.assertEqual(self.w.read_feed(t), ([], False))
        st_real = os.path.join(self.cx.base, "st.json")
        with open(st_real, "w") as f:
            json.dump({"status": "running"}, f)
        os.symlink(st_real, os.path.join(self.td, "run", "state.json"))
        self.assertFalse(self.w.read_state(t))
        # run 目录本身是软链接
        td2 = os.path.join(self.cx.home, "tasks", "t2")
        os.makedirs(td2)
        os.symlink(os.path.join(self.td, "run"), os.path.join(td2, "run"))
        self.assertIsNone(NA.codex_run_file(td2, "feed.jsonl"))
        self.assertIsNone(NA.codex_run_file(self.td, "raw"))
        self.assertIsNone(NA.codex_run_file(self.td, "../x"))

    def test_state_limits(self):
        sp = os.path.join(self.td, "run", "state.json")
        t = NA.CxFile(self.td)
        with open(sp, "w") as f:
            json.dump({"status": "running", "pad": "x" * (NA.CODEX_STATE_MAX + 10)}, f)
        self.assertFalse(self.w.read_state(t))
        with open(sp, "w") as f:
            f.write("{half")
        self.assertFalse(self.w.read_state(t))
        with open(sp, "w") as f:
            json.dump({"status": "running", "subthreads": [{"id": 1}, {"id": 2}], "codex_home": "/secret"}, f)
        self.assertTrue(self.w.read_state(t))
        self.assertEqual(t.state["subthreads"], 2)
        self.assertNotIn("codex_home", t.state)
        self.assertFalse(self.w.read_state(t))     # 签名没变不重读


# ============================================================================ 4. agent：关联与事件
class AgentAssocTests(unittest.TestCase):
    def setUp(self):
        self.cx = TmpCodexd(self)
        self.ev = Emits(self)
        p = mock.patch.dict(os.environ, {"PATH": "/usr/bin:/bin"})   # 本机 PATH 里有没有 codexctl 都不影响
        p.start()
        self.addCleanup(p.stop)

    @staticmethod
    def due(w):
        for f in w.files.values():
            f.next_due = 0

    @staticmethod
    def reassoc(w, sid=SID, later=0.0):
        w.associate(w.sess[sid], time.time() + later)

    def test_hint_association_events(self):
        td1 = self.cx.task("sol_durfmt")
        td2 = self.cx.task("official_tiny")
        w = self.cx.watcher()
        w.set(SID, True, [("sol_durfmt", "/x"), ("tasks/official_tiny", self.cx.home)], [])
        w.tick()
        evs = self.ev.codex()
        self.assertEqual({e["task_dir"] for e in evs}, {td1, td2})
        e1 = next(e for e in evs if e["task_dir"] == td1)
        self.assertEqual((e1["reset"], e1["task_id"], e1["matched"], e1["by_session"]),
                         (True, "sol_durfmt", [["sol_durfmt", "/x"]], False))
        self.assertEqual(len(e1["records"]), 30)
        self.assertEqual(e1["state"]["status"], "waiting_answer")
        self.assertFalse(e1["can_ctl"])                        # 临时 HOME 里没有 codexctl
        self.assertTrue(e1["load"])
        self.assertNotIn("partial", e1)
        # 没变化：不再发
        n = len(self.ev.events)
        self.due(w)
        w.tick()
        self.assertEqual(len(self.ev.events), n)
        # 追加一行 → 只发新记录
        with open(td1 + "/run/feed.jsonl", "a") as f:
            f.write(json.dumps({"seq": 31, "actor": "commander", "kind": "answer", "text": "A",
                                "extra": {"qid": "Q1", "by": "用户"}}, ensure_ascii=False) + "\n")
        self.due(w)
        w.tick()
        new = self.ev.codex()[-1]
        self.assertEqual((new["task_dir"], new["reset"], [r["seq"] for r in new["records"]], new["state"]),
                         (td1, False, [31], None))
        self.assertNotIn("load", new)
        # 提示去掉 → 一次不在不算；连续几轮 / 5 秒都不在才 removed
        w.set(SID, True, [("sol_durfmt", None)], [])
        w.tick()
        self.assertEqual(self.ev.codex(removed=True), [])
        self.assertFalse(w.tracked(SID, td2))                  # 待移除：不再接受插话
        self.assertTrue(w.tracked(SID, td1))
        self.reassoc(w, later=NA.CODEX_MISS_SECS + 1)
        self.assertEqual([e["task_dir"] for e in self.ev.codex(removed=True)], [td2])
        # 本机重推 codex_watch（例如重新附着）：每个任务再报一次关联（不带记录），本机据此知道还在跟
        n = len(self.ev.events)
        w.set(SID, True, [("sol_durfmt", None)], [])
        w.tick()
        again = self.ev.events[n:]
        self.assertEqual([(e["task_dir"], e["records"], e["reset"]) for e in again], [(td1, [], False)])

    def test_session_ids_rule_and_codexd_only(self):
        td = self.cx.task("sol_durfmt", ids=[UUID1])
        self.cx.task("official_tiny", ids=[CID2])
        self.cx.task("not_codexd", src="")          # run/ 下没有 feed / state：不是 codexd 任务
        w = self.cx.watcher()
        w.set(SID, True, [("not_codexd", None)], [UUID1])
        w.tick()
        evs = self.ev.codex()
        self.assertEqual([e["task_dir"] for e in evs], [td])
        self.assertTrue(evs[0]["by_session"])
        self.assertEqual(evs[0]["matched"], [])

    def test_registry_change_picks_up_new_task(self):
        w = self.cx.watcher()
        w.set(SID, True, [("later", None)], [])
        w.tick()
        self.assertEqual(self.ev.codex(), [])
        td = self.cx.task("later", src="official_tiny")
        w.next_reg = 0
        w.tick()
        self.assertEqual([e["task_dir"] for e in self.ev.codex()], [td])

    def test_max_tasks_and_slow_poll(self):
        names = ["t%02d" % i for i in range(NA.CODEX_MAX_TASKS + 3)]
        for i, n in enumerate(names):
            td = self.cx.task(n, src="official_tiny")
            os.utime(td + "/run/feed.jsonl", (1e9 + i, 1e9 + i))
            os.utime(td + "/run/state.json", (1e9 + i, 1e9 + i))
        w = self.cx.watcher()
        w.set(SID, True, [(n, None) for n in names], [])
        w.tick()
        kept = {os.path.basename(e["task_dir"]) for e in self.ev.codex()}
        self.assertEqual(kept, set(names[3:]))                 # 最近更新的 50 个
        # 已结束且 10 分钟没变化 → 10 秒一次；「没变化」从文件的 mtime 算起（agent 重启后不会先每秒轮询 10 分钟）
        for f in w.files.values():
            self.assertLess(f.last_change, 2e9)
            self.assertGreater(f.next_due - time.time(), 5)
        f = next(iter(w.files.values()))
        f.next_due, f.last_change = 0, time.time()
        w.poll_file(f, [], time.time())
        self.assertLess(f.next_due - time.time(), 2)

    def test_kill_keeps_tracking_watch_off_stops(self):
        # claude 退出后 kill 掉 remain-on-exit 的空壳：Codex 照样跟（连接还在就继续，§17.3）；删除会话时本机发 codex_watch off
        td = self.cx.task("sol_durfmt")
        w = self.cx.watcher()
        w.set(SID, True, [("sol_durfmt", None)], [])
        w.tick()
        self.assertTrue(w.tracked(SID, td))
        with mock.patch.object(NA, "CODEX", w), mock.patch.object(NA, "WATCHER", None), \
                mock.patch.object(NA, "tmux", return_value=(0, "", "")):
            NA.op_kill({"sid": SID})
            self.assertTrue(w.tracked(SID, td))
            self.assertEqual(NA.op_codex_watch({"sid": SID, "on": False}), {"can_ctl": False})
        self.assertNotIn(SID, w.sess)
        w.tick()
        self.assertEqual(w.files, {})

    def test_registry_read_failure_keeps_previous(self):
        td = self.cx.task("sol_durfmt")
        w = self.cx.watcher()
        w.set(SID, True, [("sol_durfmt", None)], [])
        w.tick()
        ver = w.reg_ver
        self.cx.task("official_tiny")        # 登记表变了，但这次读失败（NFS 抖动）
        orig = NA.read_nofollow
        for broken in (None, (0, b"{half line\n[1]\n")):
            with mock.patch.object(NA, "read_nofollow", side_effect=lambda p, o, n, b=broken: b
                                   if p.endswith("registry.jsonl") else orig(p, o, n)):
                w.next_reg = 0
                w.refresh_registry()
            self.assertEqual((w.reg_ver, list(w.reg)), (ver, [td]))
        with mock.patch.object(NA.os, "lstat", side_effect=OSError(116, "Stale file handle")):
            self.assertEqual(NA.codex_read_registry(w.reg_path()), (None, None))
        for _ in range(4):
            self.reassoc(w, later=10)
        self.assertEqual(self.ev.codex(removed=True), [])
        # 读到了 → 替换
        w.next_reg = 0
        w.refresh_registry()
        self.assertEqual((w.reg_ver, len(w.reg)), (ver + 1, 2))
        # 登记表确实不在了（ENOENT）→ 清空；任务连续几轮都不在后移除
        os.rename(w.reg_path(), w.reg_path() + ".bak")
        self.assertEqual(NA.codex_read_registry(w.reg_path()), (None, {}))
        w.next_reg = 0
        w.tick()
        self.assertEqual((w.reg, self.ev.codex(removed=True)), ({}, []))
        self.reassoc(w)
        self.reassoc(w)
        self.assertEqual([e["task_dir"] for e in self.ev.codex(removed=True)], [td])

    def test_transient_missing_files_not_removed(self):
        td = self.cx.task("sol_durfmt")
        w = self.cx.watcher()
        w.set(SID, True, [("sol_durfmt", None)], [])
        w.tick()
        os.rename(td + "/run", td + "/run.x")      # run/ 暂时看不到（NFS 抖动）
        self.reassoc(w)
        self.reassoc(w)
        os.rename(td + "/run.x", td + "/run")
        self.reassoc(w)
        self.assertEqual(self.ev.codex(removed=True), [])
        self.assertEqual(w.sess[SID].tasks[td].missing, 0)

    def test_shared_reads_between_sessions(self):
        td = self.cx.task("sol_durfmt")
        sid2 = "s" + "b" * 12
        feed = td + "/run/feed.jsonl"
        w = self.cx.watcher()
        w.set(SID, True, [("sol_durfmt", None)], [])
        w.set(sid2, True, [("sol_durfmt", None)], [])
        with mock.patch.object(NA, "read_nofollow", wraps=NA.read_nofollow) as rn:
            w.tick()
            self.assertEqual(len([c for c in rn.call_args_list if c.args[0] == feed]), 1)   # 两个会话只读一遍
        evs = self.ev.codex()
        self.assertEqual(sorted((e["sid"], len(e["records"]), e["reset"]) for e in evs),
                         sorted([(SID, 30, True), (sid2, 30, True)]))
        # 后加入的会话：单独补读末尾（到共享读取位置为止），带 reset 与 state
        sid3 = "s" + "c" * 12
        w.set(sid3, True, [("sol_durfmt", None)], [])
        n = len(self.ev.events)
        w.tick()
        e3 = [e for e in self.ev.events[n:] if e.get("sid") == sid3]
        self.assertEqual((len(e3), len(e3[0]["records"]), e3[0]["reset"], e3[0]["load"], e3[0]["state"]["status"]),
                         (1, 30, True, True, "waiting_answer"))
        # 追加：读一遍，三个会话都收到增量
        with open(feed, "a") as f:
            f.write(json.dumps({"seq": 31, "actor": "codex", "kind": "info", "text": "x"}) + "\n")
        self.due(w)
        n = len(self.ev.events)
        with mock.patch.object(NA, "read_nofollow", wraps=NA.read_nofollow) as rn:
            w.tick()
            self.assertEqual(len([c for c in rn.call_args_list if c.args[0] == feed]), 1)
        self.assertEqual(sorted((e["sid"], [r["seq"] for r in e["records"]], e["reset"]) for e in self.ev.events[n:]),
                         sorted([(x, [31], False) for x in (SID, sid2, sid3)]))

    def test_load_batches(self):
        td = self.cx.task("big", src="")
        with open(td + "/run/feed.jsonl", "w") as f:
            for i in range(1, 701):
                f.write(json.dumps({"seq": i, "actor": "codex", "kind": "info", "text": "y"}) + "\n")
        w = self.cx.watcher()
        w.set(SID, True, [("big", None)], [])
        w.tick()
        evs = self.ev.codex()
        self.assertEqual([len(e["records"]) for e in evs], [300, 300, 100])
        self.assertEqual([(e["reset"], e.get("load"), e.get("partial")) for e in evs],
                         [(True, True, True), (False, True, True), (False, True, None)])

    def test_ctl_recheck_tightened(self):
        # 提示按名字（唯一）关联到 td；之后登记表里出现了同名的另一个任务 → 名字不再唯一，ctl 当场复核不放行
        td = self.cx.task("dup", src="sol_durfmt")
        w = self.cx.watcher()
        w.set(SID, True, [("dup", "/nowhere")], [])
        w.tick()
        self.assertTrue(w.tracked(SID, td))
        _s, reg = NA.codex_read_registry(w.reg_path())
        self.assertTrue(w.still_wanted(SID, td, reg))
        other = os.path.join(self.cx.home, "proj2")
        os.makedirs(other + "/dup/run")
        self.cx.reg.append({"task_id": "dup", "task_dir": other + "/dup"})
        self.cx.write_reg()
        _s, reg = NA.codex_read_registry(w.reg_path())
        self.assertFalse(w.still_wanted(SID, td, reg))
        with mock.patch.object(NA, "CODEX", w):
            r = NA.op_codex_ctl({"sid": SID, "task_dir": td, "action": "steer", "text": "x"})
        self.assertEqual(r["status"], 404)

    def test_forbidden_dirs_never_read(self):
        # 登记表里指向 homes/ 的条目：即使有 run/feed.jsonl 也不读
        bad = os.path.join(self.cx.chome, "homes", "evil")
        os.makedirs(bad + "/run")
        shutil.copy(FIX / "official_tiny" / "feed.jsonl", bad + "/run/feed.jsonl")
        self.cx.reg.append({"task_id": "evil", "task_dir": bad})
        self.cx.write_reg()
        w = self.cx.watcher()
        w.set(SID, True, [("evil", None), (bad, None)], [])
        with mock.patch.object(NA, "read_nofollow", wraps=NA.read_nofollow) as rn:
            w.tick()
        self.assertEqual(self.ev.codex(), [])
        self.assertFalse([c for c in rn.call_args_list if "homes" in str(c)])


# ============================================================================ 4b. 与真 codexd 的契约（SPEC §17.7）
class RealCodexdContractTests(unittest.TestCase):
    """fixtures/codex/ccr_link/ 是 2026-12-03 用真 codexctl + 真 codex_drive.py + codexd 自带的假 app-server、临时 CODEXD_HOME 跑出来的
    （已脱敏）：Claude 会话 X 执行 start 与一条指挥者插话，会话 Y 执行 show；再用本程序的 argv（codex_ctl_argv，去掉 CLAUDE_*）
    发一条以 - 开头的用户插话、一条以 @ 开头的用户排队。锁定：登记表合并 claude_session_ids、commander 记录的 file / decision_id、
    驱动 deliver 记录的 extra.files。"""
    X = "aaaaaaaa-1111-4222-8333-444444444444"
    Y = "bbbbbbbb-1111-4222-8333-444444444444"
    Z = "cccccccc-1111-4222-8333-444444444444"
    FIX_TD = "/home/user/codexd_demo/tasks/ccrlink"

    def setUp(self):
        self.cx = TmpCodexd(self)
        self.ev = Emits(self)
        p = mock.patch.dict(os.environ, {"PATH": "/usr/bin:/bin"})
        p.start()
        self.addCleanup(p.stop)
        self.td = os.path.join(self.cx.home, "tasks", "ccrlink")
        os.makedirs(os.path.join(self.td, "run"))
        for f in ("feed.jsonl", "state.json"):
            shutil.copy(FIX / "ccr_link" / f, os.path.join(self.td, "run", f))
        reg = (FIX / "ccr_link" / "registry.jsonl").read_text(encoding="utf-8").replace(self.FIX_TD, self.td)
        with open(os.path.join(self.cx.chome, "registry.jsonl"), "w", encoding="utf-8") as f:
            f.write(reg)

    def test_registry_merges_session_ids(self):
        reg = NA.codex_parse_registry((FIX / "ccr_link" / "registry.jsonl").read_bytes())
        self.assertEqual(list(reg), [self.FIX_TD])                          # 两行同一任务：以最后一行为准
        self.assertEqual(reg[self.FIX_TD]["claude_session_ids"], [self.X, self.Y])

    def test_feed_contract_fields(self):
        recs = fixture_records("ccr_link")
        cm = [r for r in recs if r["actor"] == "commander"]
        self.assertEqual([(r["kind"], r["extra"].get("by"), r["extra"].get("decision_id")) for r in cm],
                         [("start", "Opus", None), ("steer", "Opus", None), ("steer", "用户", "U1"), ("queue", "用户", "U2")])
        self.assertEqual([r["extra"].get("claude_session_id") for r in cm], [self.X, self.X, None, None])  # 本程序调 codexctl 不带 CLAUDE_*
        files = [r["extra"].get("file") for r in cm[1:]]
        self.assertFalse(files[0].endswith("-user.md"))
        self.assertTrue(files[1].endswith("-user.md") and files[2].endswith("-user.md"))
        dl = [r for r in recs if r["actor"] == "driver" and r["kind"] == "deliver"]
        self.assertEqual([r["extra"]["files"] for r in dl], [[f] for f in files])
        self.assertTrue(dl[1]["text"].startswith("[用户插话] -先别删文件"))   # 前导空格（避开 argparse）已被驱动去掉

    def test_associate_by_session_ids_only(self):
        w = self.cx.watcher()
        w.set("sX", True, [], [self.X])
        w.set("sY", True, [], [self.Y])
        w.set("sZ", True, [], [self.Z])
        w.tick()
        evs = {e["sid"]: e for e in self.ev.codex(False)}
        self.assertEqual(set(evs), {"sX", "sY"})
        for e in evs.values():
            self.assertEqual((e["task_dir"], e["task_id"], e["by_session"], e["matched"]), (self.td, "ccrlink", True, []))
            self.assertEqual(len(e["records"]), 23)
            self.assertEqual(e["state"]["status"], "done")


# ============================================================================ 5. 本地 Tracker：摘要与缓存
def agent_event(name, td="/home/user/tasks/" + "x", records=None, state=None, reset=True, **kw):
    ev = {"ev": "codex", "sid": SID, "task_dir": td, "task_id": name, "matched": [], "by_session": False,
          "can_ctl": True, "records": fixture_records(name) if records is None else records,
          "state": fixture_state(name) if state is None else state, "reset": reset, "truncated_head": False}
    ev.update(kw)
    return ev


class TrackerTests(unittest.TestCase):
    def test_summary_waiting(self):
        tr = CX.Tracker()
        t, new, start, reset, ev = tr.apply_event(agent_event("sol_durfmt", "/t/sol"))
        self.assertEqual((len(new), start, reset, ev), (30, 0, True, []))
        self.assertTrue(all(isinstance(r["t"], float) for r in new))
        s = tr.summary(t.key, now=CX.iso_ts("2026-12-03T15:59:40+08:00"))
        self.assertEqual(set(s), SUMMARY_KEYS)
        self.assertEqual(s["key"], CX.task_key("/t/sol"))
        self.assertEqual((s["status"], s["stale"], s["round"], s["model"], s["effort"], s["profile"]),
                         ("waiting_answer", False, 1, "gpt-6.2-sol", "high", "proxy"))
        self.assertEqual(s["tokens"], {"total": 91928, "last": 24031, "context_window": 475000})
        self.assertEqual((s["total"], s["base"], s["gen"], s["can_ctl"], s["subthreads"]), (30, 0, 1, True, 0))
        [q] = s["pending_questions"]
        self.assertEqual(set(q), QUESTION_KEYS)
        self.assertEqual((q["qid"], q["recommend"], q["blocking"], q["from_subagent"], len(q["options"])),
                         ("Q1", "A", True, False, 2))
        self.assertTrue(q["question"].startswith("遇到非法输入时"))
        self.assertAlmostEqual(q["asked_at"], CX.iso_ts("2026-12-03T15:57:26.330+08:00"))
        self.assertAlmostEqual(s["heartbeat_at"], CX.iso_ts("2026-12-03T15:59:28+08:00"))
        self.assertEqual(rw(tr.counts(now=CX.iso_ts("2026-12-03T15:59:40+08:00"))), {"running": 0, "waiting": 1})
        self.assertTrue(s["tracking"])
        # 心跳早于 120 秒前，但本机刚收到过它的数据（Mac 与服务器时钟有偏差也不误报）→ 不算失联
        late = CX.iso_ts("2026-12-03T16:02:00+08:00")
        t.rx_t = late - 10
        self.assertFalse(tr.summary(t.key, now=late)["stale"])
        # 心跳早于 120 秒前，且本机也 120 秒没收到新数据 → 可能失联（不计入 running / waiting）
        t.rx_t = late - CX.STALE_AFTER - 1
        self.assertTrue(tr.summary(t.key, now=late)["stale"])
        self.assertEqual(rw(tr.counts(now=late)), {"running": 0, "waiting": 0})
        # 不再跟踪（连接关闭）：数据冻结，不判失联；agent 再报一次就回到 tracking
        self.assertEqual(tr.set_tracking(False), [t.key])
        self.assertEqual(tr.set_tracking(False), [])
        s = tr.summary(t.key, now=late)
        self.assertEqual((s["tracking"], s["stale"]), (False, False))
        # 不再跟踪的任务不计入 running / waiting（与前端 codexCounts 一致），但任务还在（counts 不是 None）
        t.rx_t = late - 10
        self.assertEqual(rw(tr.counts(now=late)), {"running": 0, "waiting": 0})
        ev = agent_event("sol_durfmt", "/t/sol", records=[], reset=False)
        ev["state"] = None
        tr.apply_event(ev)
        self.assertTrue(tr.summary(t.key)["tracking"])
        self.assertEqual(rw(tr.counts(now=late)), {"running": 0, "waiting": 1})

    def test_waiting_rules(self):
        """等回答 = 未失联且（status == waiting_answer 或有待答提问）；running 不含等回答的，只算 starting/running/waiting_job。"""
        tr = CX.Tracker()
        now = time.time()
        iso = time.strftime("%Y-%m-%dT%H:%M:%S+00:00", time.gmtime(now))
        base = dict(fixture_state("sol_durfmt"), heartbeat_at=iso, updated_at=iso)
        # status=waiting_answer 但 state 没给 qid → 按 feed 推导（Q1 问了还没答）
        t = tr.apply_event(agent_event("sol_durfmt", "/t/a", state=dict(base, pending_questions=[])))[0]
        self.assertEqual([q["qid"] for q in tr.summary(t.key)["pending_questions"]], ["Q1"])
        # status=waiting_answer、feed 里也没有待答的 → 仍算 waiting
        t2 = tr.apply_event(agent_event("x", "/t/b", records=[], state=dict(base, pending_questions=[])))[0]
        self.assertEqual(tr.summary(t2.key)["pending_questions"], [])
        self.assertTrue(t2.waiting(now))
        # status=running 但有待答提问（state 已给）→ waiting
        tr.apply_event(agent_event("x", "/t/c", records=[], state=dict(base, status="running", pending_questions=["Q2"])))
        # running / waiting_job / starting → running；done（即使 feed 里有没答的提问）→ 都不算、也没有待答提问
        for i, st in enumerate(("running", "waiting_job", "starting")):
            tr.apply_event(agent_event("x", "/t/r%d" % i, records=[], state=dict(base, status=st, pending_questions=[])))
        td = tr.apply_event(agent_event("sol_durfmt", "/t/d", state=dict(base, status="done", pending_questions=[])))[0]
        self.assertEqual(tr.summary(td.key)["pending_questions"], [])
        self.assertEqual(rw(tr.counts(now)), {"running": 3, "waiting": 3})

    def test_summary_done_and_detail(self):
        tr = CX.Tracker()
        t = tr.apply_event(agent_event("official_tiny", "/t/tiny"))[0]
        s = tr.summary(t.key)
        self.assertEqual((s["status"], s["outcome"], s["stale"], s["pending_questions"]), ("done", "succeeded", False, []))
        self.assertEqual(s["files_modified"], ["hello.txt", "../tasks/official_tiny/run/codex_report.r1.md"])
        self.assertIsNone(s["profile"])
        d = tr.detail(t.key, 30)
        self.assertEqual((d["start"], len(d["entries"]), d["more"], d["total"], d["gen"]), (30, 2, False, 32, 1))
        d = tr.detail(t.key, 0, limit=10)
        self.assertEqual((d["start"], len(d["entries"]), d["more"]), (0, 10, True))
        self.assertIsNone(tr.detail("ffffffffffff"))

    def test_feed_newer_than_state(self):
        tr = CX.Tracker()
        t = tr.apply_event(agent_event("sol_durfmt", "/t/sol"))[0]
        later = [{"seq": 31, "ts": "2026-12-03T16:00:00.000+08:00", "actor": "commander", "kind": "answer", "text": "A",
                  "extra": {"qid": "Q1", "by": "用户"}},
                 {"seq": 32, "ts": "2026-12-03T16:00:01.000+08:00", "actor": "driver", "kind": "state_change",
                  "text": "", "extra": {"from": "waiting_answer", "to": "running", "current": "继续"}},
                 {"seq": 30, "ts": "2026-12-03T16:00:02.000+08:00", "actor": "codex", "kind": "info", "text": "重复的 seq"}]
        _t, new, start, reset, _ = tr.apply_event(agent_event("sol_durfmt", "/t/sol", records=later, state=None,
                                                              reset=False))
        self.assertEqual(([r["seq"] for r in new], start, reset), ([31, 32], 30, False))
        s = tr.summary(t.key, now=CX.iso_ts("2026-12-03T16:00:05+08:00"))
        self.assertEqual((s["status"], s["pending_questions"], s["gen"]), ("running", [], 1))
        self.assertEqual(rw(tr.counts(now=CX.iso_ts("2026-12-03T16:00:05+08:00"))), {"running": 1, "waiting": 0})

    def test_feed_only_without_state(self):
        tr = CX.Tracker()
        ev = agent_event("sol_durfmt", "/t/sol")
        ev["state"] = None
        t = tr.apply_event(ev)[0]
        s = tr.summary(t.key)
        self.assertEqual((s["status"], s["model"], s["effort"], s["workdir"][-6:]),
                         ("waiting_answer", "gpt-6.2-sol", "high", "wd_sol"))
        self.assertEqual([q["qid"] for q in s["pending_questions"]], ["Q1"])
        self.assertEqual(s["last_progress"], "[2] 开始确认两项接口对非法输入的返回契约，等待指挥者选择后实现。")

    def test_cache_limits_reset_and_removed(self):
        tr = CX.Tracker()
        recs = [{"seq": i, "actor": "codex", "kind": "info", "text": "r"} for i in range(1, 31)]
        with mock.patch.object(CX, "MAX_RECORDS", 10):
            t, new, start, _r, _e = tr.apply_event(agent_event("x", "/t/a", records=recs, state={}))
        self.assertEqual((len(t.records), t.base, t.total, start, len(new)), (10, 20, 30, 20, 10))
        s = tr.summary(t.key)
        self.assertTrue(s["truncated_head"])
        self.assertEqual(tr.detail(t.key, 0)["start"], 20)     # 已丢掉的从缓存最早的开始给
        # reset → 新的 gen
        t2 = tr.apply_event(agent_event("x", "/t/a", records=recs[:2], state={}))[0]
        self.assertEqual((t2.gen, t2.total), (2, 2))
        self.assertEqual(tr.apply_event({"task_dir": "/t/a", "removed": True}), ("removed", CX.task_key("/t/a")))
        self.assertIsNone(tr.apply_event({"task_dir": "/t/a", "removed": True}))
        self.assertIsNone(tr.apply_event({"task_dir": "rel"}))
        self.assertIsNone(tr.counts())

    def test_hidden(self):
        """从托盘列表移除（§17.4 codex_hidden）：只允许已结束 / 不再跟踪的任务；记 seq + total；与 Task 对象无关（reset 后还在）；
        持久化格式校验与 200 条上限。"""
        tr = CX.Tracker()
        tiny = tr.apply_event(agent_event("official_tiny", "/t/tiny"))[0]
        sol = tr.apply_event(agent_event("sol_durfmt", "/t/sol"))[0]
        self.assertIsNone(tr.summary(tiny.key)["hidden"])
        self.assertEqual(tr.summary(tiny.key)["last_seq"], tiny.last_seq)
        self.assertIsInstance(tiny.last_seq, int)
        self.assertEqual(tr.set_hidden(tiny.key, True), ("ok", {"seq": tiny.last_seq, "total": 32}))
        self.assertEqual(tr.summary(tiny.key)["hidden"], {"seq": tiny.last_seq, "total": 32})
        self.assertEqual(tr.detail(tiny.key)["summary"]["hidden"], {"seq": tiny.last_seq, "total": 32})
        self.assertEqual([x["hidden"] is not None for x in tr.summaries() if x["key"] == tiny.key], [True])
        # 在等回答的任务不让移除；不再跟踪（数据冻结）的可以
        self.assertEqual(tr.set_hidden(sol.key, True), ("active", None))
        tr.set_tracking(False)
        self.assertEqual(tr.set_hidden(sol.key, True)[0], "ok")
        self.assertEqual(tr.set_hidden("ffffffffffff", True), ("not_found", None))
        # 撤销；没有的 key 撤销 → not_found；任务不在了但还记着的 → 能撤销
        self.assertEqual(tr.set_hidden(sol.key, False), ("ok", None))
        self.assertIsNone(tr.summary(sol.key)["hidden"])
        self.assertEqual(tr.set_hidden("ffffffffffff", False), ("not_found", None))
        # reset（重连后从头重读，新的 Task 对象 / gen）后仍记着；任务暂时不再关联也记着
        t2 = tr.apply_event(agent_event("official_tiny", "/t/tiny"))[0]
        self.assertNotEqual(t2.gen, tiny.gen)
        self.assertEqual(tr.summary(t2.key)["hidden"], {"seq": tiny.last_seq, "total": 32})
        self.assertEqual(tr.summary(t2.key)["last_seq"], tiny.last_seq)       # seq 跨重读稳定（前端据此判断）
        tr.apply_event({"task_dir": "/t/tiny", "removed": True})
        self.assertIn(tiny.key, tr.hidden)
        self.assertEqual(tr.set_hidden(tiny.key, False), ("ok", None))
        # 持久化：dump / load，坏 key、坏值丢掉；上限 200（保留最新的）
        good = {"%012x" % i: {"seq": i, "total": i + 1} for i in range(CX.MAX_HIDDEN + 5)}
        bad = {"ZZZ": {"seq": 1, "total": 1}, "0123456789AB": {"seq": 1, "total": 1}, "aaaaaaaaaaaa": {"seq": "1", "total": 1},
               "bbbbbbbbbbbb": {"seq": 1}, "cccccccccccc": {"seq": True, "total": 1}, "dddddddddddd": [1],
               "eeeeeeeeeeee": {"seq": None, "total": 3, "x": 1}}
        tr2 = CX.Tracker()
        tr2.load_hidden(dict(bad, **good))
        self.assertEqual(len(tr2.hidden), CX.MAX_HIDDEN)
        self.assertNotIn("eeeeeeeeeeee", tr2.hidden)             # 排在前面，被上限挤掉
        self.assertEqual(list(tr2.hidden)[-1], "%012x" % (CX.MAX_HIDDEN + 4))
        tr3 = CX.Tracker()
        tr3.load_hidden(bad)
        self.assertEqual(tr3.dump_hidden(), {"eeeeeeeeeeee": {"seq": None, "total": 3}})
        tr3.load_hidden(None)
        self.assertEqual(tr3.dump_hidden(), {})
        # 新移除的排到最后（上限挤掉最早的）
        tr2.tasks[tiny.key] = t2
        tr2.set_hidden(tiny.key, True)
        self.assertEqual((len(tr2.hidden), list(tr2.hidden)[-1]), (CX.MAX_HIDDEN, tiny.key))

    def test_evict_over_50(self):
        tr = CX.Tracker()
        for i in range(CX.MAX_TASKS + 2):
            st = {"status": "done" if i < 5 else "running", "updated_at": "2026-12-03T15:%02d:00+08:00" % i}
            res = tr.apply_event(agent_event("x", "/t/%d" % i, records=[], state=st))
        self.assertEqual(len(tr.tasks), CX.MAX_TASKS)
        self.assertEqual(res[4], [CX.task_key("/t/1")])
        self.assertNotIn(CX.task_key("/t/0"), tr.tasks)

    def test_anchors_from_transcript(self):
        tr = CX.Tracker()
        main = [{"type": "assistant", "cwd": "/p", "message": {"content": [
            {"type": "tool_use", "id": "toolu_1", "name": "Bash", "input": {"command": "codexctl start tasks/a"}},
            {"type": "tool_use", "id": "toolu_x", "name": "Read", "input": {"command": "codexctl start tasks/a"}}]}},
                {"type": "user", "message": {"content": "codexctl start tasks/q"}}]
        changed, keys = tr.absorb_entries(main)
        self.assertEqual((changed, keys), (True, set()))
        self.assertEqual(tr.hint_list(), [{"task": "tasks/a", "cwd": "/p"}])
        t = tr.apply_event(agent_event("a", "/p/tasks/a", records=[], state={}, matched=[["tasks/a", "/p"]]))[0]
        self.assertEqual(tr.summary(t.key)["anchors"],
                         [{"tool_use_id": "toolu_1", "agent_id": None, "action": "start"}])
        sub = [{"type": "assistant", "cwd": "/p", "message": {"content": [
            {"type": "tool_use", "id": "toolu_2", "name": "Bash", "input": {"command": "cd /p && codexctl steer tasks/a hi"}}]}}]
        changed, keys = tr.absorb_entries(sub, "agent7")
        self.assertEqual((changed, keys), (False, {t.key}))      # 提示没变，锚点多了一个
        self.assertEqual([(a["tool_use_id"], a["agent_id"], a["action"]) for a in tr.summary(t.key)["anchors"]],
                         [("toolu_1", None, "start"), ("toolu_2", "agent7", "steer")])
        self.assertEqual(tr.absorb_entries(sub, "agent7"), (False, set()))   # 重复：没变化


class PolicyFieldsTests(unittest.TestCase):
    """通用版 codexd 的沙箱 / 审批策略 / 审查者（§17.8）：agent 转发 state.json 的这几项，摘要先取 effective_*；原版没有 → null。"""

    def test_clean_state_forwards_policy(self):
        st = NA.codex_clean_state({"status": "running", "sandbox": "workspace-write", "approval_policy": None,
                                   "approvals_reviewer": "auto_review", "effective_sandbox": "workspaceWrite",
                                   "effective_network_access": False,
                                   "effective_approval_policy": '{"granular":{"sandbox_approval":true}}',
                                   "effective_approvals_reviewer": "auto_review", "secret_thing": "x"})
        self.assertEqual(st["sandbox"], "workspace-write")
        self.assertEqual(st["effective_sandbox"], "workspaceWrite")
        self.assertIs(st["effective_network_access"], False)
        self.assertNotIn("secret_thing", st)

    def test_policy_fields(self):
        pf = CX.policy_fields
        none = {"effective_sandbox": None, "effective_approval_policy": None, "effective_approvals_reviewer": None,
                "effective_network_access": None, "sandbox": None, "approval_policy": None, "approvals_reviewer": None}
        self.assertEqual(pf({}), none)
        # 只有显式指定值（驱动还没开会话）→ effective_* 都是 null（chip 不显示），指定值照转
        self.assertEqual(pf({"sandbox": "workspace-write", "approval_policy": "on-request", "approvals_reviewer": "user"}),
                         dict(none, sandbox="workspace-write", approval_policy="on-request", approvals_reviewer="user"))
        # 实际生效值与指定值各自独立；细粒度策略（紧凑 JSON / 对象）取键名；沙箱对象取 type
        self.assertEqual(pf({"sandbox": "read-only", "effective_sandbox": "workspaceWrite", "effective_network_access": True,
                             "effective_approval_policy": '{"granular":{"sandbox_approval":true}}',
                             "effective_approvals_reviewer": "auto_review"}),
                         dict(none, effective_sandbox="workspaceWrite", effective_approval_policy="granular",
                              effective_approvals_reviewer="auto_review", effective_network_access=True, sandbox="read-only"))
        self.assertEqual(pf({"effective_sandbox": {"type": "readOnly", "networkAccess": True}})["effective_sandbox"], "readOnly")
        self.assertEqual(pf({"approval_policy": {"granular": {}}})["approval_policy"], "granular")
        self.assertEqual(pf({"effective_sandbox": "  ", "effective_approval_policy": 3, "effective_approvals_reviewer": "x" * 300,
                             "effective_network_access": "yes"}),
                         dict(none, effective_approvals_reviewer="x" * 100))

    def test_summary_and_auto_review_not_pending(self):
        """摘要带上策略；auto_review 记录不算待处理、不进 attn（不提醒）。"""
        tr = CX.Tracker()
        state = fixture_state("sol_durfmt")
        state.update({"status": "running", "pending_questions": [], "effective_sandbox": "workspaceWrite",
                      "effective_approval_policy": "on-request", "effective_approvals_reviewer": "auto_review"})
        recs = [{"v": 1, "seq": 1, "ts": "2026-12-03T15:59:00+08:00", "actor": "codex", "kind": "auto_review",
                 "text": "自动审查已拒绝：运行 rm -rf /", "extra": {"status": "denied", "command": "rm -rf /", "review_id": "r1"}}]
        t, new, *_ = tr.apply_event(agent_event("sol_durfmt", "/t/sol", records=recs, state=state))
        s = tr.summary(t.key, now=CX.iso_ts("2026-12-03T15:59:10+08:00"))
        self.assertEqual((s["effective_sandbox"], s["effective_approval_policy"], s["effective_approvals_reviewer"], s["sandbox"]),
                         ("workspaceWrite", "on-request", "auto_review", None))
        self.assertEqual((s["pending_approvals"], s["pending_questions"]), ([], []))
        c = tr.counts(now=CX.iso_ts("2026-12-03T15:59:10+08:00"))
        self.assertEqual((c["waiting"], c.get("approvals", 0)), (0, 0))
        # 原版 codexd（fixture 的 state 没有这几项）→ 全是 null，前端不显示 chip
        t2, *_ = tr.apply_event(agent_event("sol_durfmt", "/t/sol2"))
        s2 = tr.summary(t2.key)
        self.assertEqual({k: s2[k] for k in ("effective_sandbox", "effective_approval_policy", "effective_approvals_reviewer",
                                             "effective_network_access", "sandbox", "approval_policy", "approvals_reviewer")},
                         dict.fromkeys(("effective_sandbox", "effective_approval_policy", "effective_approvals_reviewer",
                                        "effective_network_access", "sandbox", "approval_policy", "approvals_reviewer")))


class CtlPureTests(unittest.TestCase):
    def test_validate(self):
        v = CX.validate_ctl
        self.assertEqual(v({"action": "steer", "text": "hi"}), ("steer", "hi", None))
        self.assertEqual(v({"action": "interrupt"}), ("interrupt", None, None))
        self.assertEqual(v({"action": "answer", "text": "A", "qid": "q3"}), ("answer", "A", "Q3"))
        for bad in ({"action": "wait"}, {"action": "stop", "text": "x"}, {"action": "start"}, {"action": "steer"},
                    {"action": "queue", "text": "  "}, {"action": "answer", "text": "A"},
                    {"action": "answer", "text": "A", "qid": "Q1; rm"}, {"action": "steer", "text": "x" * 20001},
                    {"action": "steer", "text": 3}, {"action": "steer", "text": "a\x00b"}, []):
            with self.assertRaises(ValueError):
                v(bad)

    def test_outcome(self):
        o = CX.ctl_outcome
        self.assertEqual(o({"rc": 0, "stdout": "已投放 /t/run/ctl/steer-1.md\n注意：驱动当前不在运行（status=done），这条消息要等…\n",
                            "stderr": ""}, "steer", None),
                         (200, {"ok": True, "message": "已投放 /t/run/ctl/steer-1.md",
                                "warning": "注意：驱动当前不在运行（status=done），这条消息要等…"}))
        self.assertEqual(o({"rc": 0, "stdout": "已投放 x\n", "stderr": ""}, "queue", None)[1]["warning"], None)
        self.assertEqual(o({"rc": 3, "stdout": "", "stderr": "codexctl answer：Q3 已经回答过（…）"}, "answer", "Q3"),
                         (409, {"error": "Q3 已经回答过"}))
        self.assertEqual(o({"rc": 2, "stdout": "", "stderr": "codexctl steer：任务目录不存在：x\n"}, "steer", None),
                         (500, {"error": "codexctl steer：任务目录不存在：x"}))
        self.assertEqual(o({"status": 503, "reason": "服务器上没找到 codexctl"}, "steer", None)[0], 503)
        self.assertEqual(o({"status": 409, "reason": "Q1 已经回答过"}, "answer", "Q1"), (409, {"error": "Q1 已经回答过"}))
        self.assertEqual(o(None, "steer", None)[0], 500)


# ============================================================================ 6. agent：codex_ctl（假 codexctl）
FAKE_CTL = """#!/bin/sh
if [ -n "$CTL_GRAND" ]; then sleep 60 & echo $! > "$CTL_GRAND"; fi
python3 - "$@" <<'PY'
import json, os, sys
with open(os.environ["CTL_LOG"], "a") as f:
    f.write(json.dumps({"argv": sys.argv[1:], "sid_env": os.environ.get("CLAUDE_CODE_SESSION_ID"),
                        "stdin_tty": os.isatty(0)}, ensure_ascii=False) + "\\n")
a = sys.argv[1:]
if os.environ.get("CTL_SLEEP"):
    import time; time.sleep(float(os.environ["CTL_SLEEP"]))
if os.environ.get("CTL_RC") == "3":
    sys.stderr.write("codexctl %s：Q1 已经回答过\\n" % a[0]); sys.exit(3)
print("已投放 %s/run/ctl/%s-x.md" % (a[4], a[0]))
print("注意：驱动当前不在运行（status=done），这条消息要等 codexctl resume 后才会被处理")
PY
"""


def _gone(pid):
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return True
    except PermissionError:
        return False
    # 僵尸（父进程是 sh，已经被杀）也算没了
    try:
        out = subprocess.run(["ps", "-o", "stat=", "-p", str(pid)], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                             timeout=5).stdout.decode().strip()
    except (OSError, subprocess.SubprocessError):
        return True
    return out == "" or out.startswith("Z")


class AgentCtlTests(unittest.TestCase):
    def setUp(self):
        self.cx = TmpCodexd(self)
        self.td = self.cx.task("sol_durfmt")
        self.bin = os.path.join(self.cx.base, "bin")
        os.makedirs(self.bin)
        self.exe = os.path.join(self.bin, "codexctl")
        with open(self.exe, "w") as f:
            f.write(FAKE_CTL)
        os.chmod(self.exe, 0o755)
        self.log = os.path.join(self.cx.base, "ctl.log")
        env = {"PATH": self.bin + ":/usr/bin:/bin", "CTL_LOG": self.log, "CLAUDE_CODE_SESSION_ID": UUID1,
               "HOME": self.cx.home, "CODEXD_HOME": self.cx.chome}
        p = mock.patch.dict(os.environ, env)
        p.start()
        self.addCleanup(p.stop)
        Emits(self)
        self.w = self.cx.watcher()
        self.w.set(SID, True, [("sol_durfmt", None)], [])
        self.w.tick()
        p2 = mock.patch.object(NA, "CODEX", self.w)
        p2.start()
        self.addCleanup(p2.stop)

    def calls(self):
        if not os.path.exists(self.log):
            return []
        with open(self.log, encoding="utf-8") as f:
            return [json.loads(x) for x in f]

    def ctl(self, **p):
        return NA.op_codex_ctl(dict({"sid": SID, "task_dir": self.td}, **p))

    def test_argv_and_prefix(self):
        self.assertTrue(self.w.can_ctl())
        r = self.ctl(action="steer", text="@notes.md 先别动")
        self.assertEqual(r["rc"], 0, r)
        self.assertIn("已投放", r["stdout"])
        r = self.ctl(action="queue", text="-x 最后写汇报")
        r = self.ctl(action="interrupt")
        r = self.ctl(action="interrupt", text="换方向")
        r = self.ctl(action="answer", qid="Q1", text="A：抛出 ValueError")
        argvs = [c["argv"] for c in self.calls()]
        self.assertEqual(argvs, [
            ["steer", "--by", "用户", self.td, " @notes.md 先别动"],
            ["queue", "--by", "用户", self.td, " -x 最后写汇报"],
            ["interrupt", "--by", "用户", self.td],
            ["interrupt", "--by", "用户", self.td, "换方向"],
            ["answer", "--by", "用户", self.td, "Q1", "A：抛出 ValueError"],
        ])
        self.assertTrue(all(c["sid_env"] is None for c in self.calls()))   # 不把 Claude 的会话 id 带给 codexctl
        self.assertFalse(any(c["stdin_tty"] for c in self.calls()))
        self.assertEqual(NA.codex_ctl_argv("/x/codexctl", "steer", "/t", "hi"),
                         ["/x/codexctl", "steer", "--by", "用户", "/t", "hi"])

    def test_rejections(self):
        for action in ("wait", "start", "resume", "handoff", "stop", "rework", "ps", "show", "watch", "feeds"):
            with self.assertRaises(NA.OpError):
                self.ctl(action=action, text="x")
            with self.assertRaises(NA.OpError):
                NA.codex_ctl_argv("/x", action, "/t", "x")
        with self.assertRaises(NA.OpError):
            self.ctl(action="steer", text="")
        with self.assertRaises(NA.OpError):
            self.ctl(action="answer", qid="1", text="x")
        with self.assertRaises(NA.OpError):
            self.ctl(action="steer", text="x" * (NA.CODEX_MSG_MAX + 1))
        self.assertEqual(self.ctl(action="steer", text="x", task_dir="/elsewhere")["status"], 404)
        self.assertEqual(NA.op_codex_ctl({"sid": "sffffffffffff", "task_dir": self.td, "action": "steer",
                                          "text": "x"})["status"], 404)
        # 已回答：answers/Q1.json 存在
        os.makedirs(self.td + "/run/answers")
        with open(self.td + "/run/answers/Q1.json", "w") as f:
            f.write("{}")
        self.assertEqual(self.ctl(action="answer", qid="Q1", text="A"), {"status": 409, "reason": "Q1 已经回答过"})
        # 不在登记表里了
        self.cx.reg = []
        self.cx.write_reg()
        self.assertEqual(self.ctl(action="steer", text="x")["status"], 404)
        self.assertEqual(self.calls(), [])

    def test_grandchild_holding_pipe(self):
        """codexctl 自己正常退出，但留下的孙进程拿着输出管道：超时后整个进程组被杀，不会一直挂着。"""
        pidf = os.path.join(self.cx.base, "grand.pid")
        with mock.patch.dict(os.environ, {"CTL_GRAND": pidf}), mock.patch.object(NA, "CODEX_CTL_TIMEOUT", 1):
            t0 = time.time()
            r = self.ctl(action="steer", text="x")
        self.assertEqual(r["status"], 504)
        self.assertLess(time.time() - t0, 5)
        with open(pidf) as f:
            pid = int(f.read())
        self.assertTrue(wait_until(lambda: not os.path.exists("/proc/%d" % pid) and _gone(pid), 3))

    def test_rc3_timeout_and_missing(self):
        with mock.patch.dict(os.environ, {"CTL_RC": "3"}):
            r = self.ctl(action="answer", qid="Q1", text="A")
        self.assertEqual(r["rc"], 3)
        self.assertEqual(CX.ctl_outcome(r, "answer", "Q1"), (409, {"error": "Q1 已经回答过"}))
        with mock.patch.dict(os.environ, {"CTL_SLEEP": "5"}), mock.patch.object(NA, "CODEX_CTL_TIMEOUT", 1):
            t0 = time.time()
            r = self.ctl(action="steer", text="x")
        self.assertEqual(r["status"], 504)
        self.assertLess(time.time() - t0, 4.5)
        with mock.patch.dict(os.environ, {"PATH": "/usr/bin:/bin"}):
            self.assertIsNone(NA.codex_find_ctl(self.cx.home))
            self.assertEqual(self.ctl(action="steer", text="x")["status"], 503)
        # 退而试 ~/slurm_jobs/codexd/codexctl（必须可执行）
        alt = os.path.join(self.cx.home, "slurm_jobs", "codexd")
        os.makedirs(alt)
        shutil.copy(self.exe, alt + "/codexctl")
        with mock.patch.dict(os.environ, {"PATH": "/usr/bin:/bin"}):
            self.assertEqual(NA.codex_find_ctl(self.cx.home), alt + "/codexctl")
            os.chmod(alt + "/codexctl", 0o644)
            self.assertIsNone(NA.codex_find_ctl(self.cx.home))


# ============================================================================ 7. 红线（源码约束）
class RedLineSourceTests(unittest.TestCase):
    SRC = AGENT.read_text(encoding="utf-8")

    def funcs(self):
        tree = ast.parse(self.SRC)
        out = {}
        for n in ast.walk(tree):
            if isinstance(n, (ast.FunctionDef, ast.ClassDef)):
                out[n.name] = n
        return out

    def test_whitelist_and_no_forbidden_subcommands(self):
        self.assertEqual(NA.CODEX_CTL_ACTIONS, ("steer", "queue", "interrupt", "answer", "approve"))
        self.assertEqual(CX.CTL_ACTIONS, NA.CODEX_CTL_ACTIONS)
        self.assertEqual(NA.CODEX_CTL_BY, "用户")
        f = self.funcs()
        forbidden = {"wait", "start", "resume", "handoff", "stop", "rework", "ps", "show", "watch", "feeds"}
        for name in ("op_codex_ctl", "codex_ctl_argv", "codex_ctl_params"):
            consts = {n.value for n in ast.walk(f[name]) if isinstance(n, ast.Constant) and isinstance(n.value, str)}
            self.assertFalse(consts & forbidden, (name, consts & forbidden))
        seg = ast.get_source_segment(self.SRC, f["op_codex_ctl"])
        self.assertIn("subprocess.Popen(argv, stdin=subprocess.DEVNULL", seg)
        self.assertIn("start_new_session=True", seg)
        self.assertIn("os.killpg(proc.pid, signal.SIGKILL)", seg)
        self.assertNotIn("shell", seg)
        self.assertNotIn("wait.cursor", self.SRC)

    def test_codex_reads_only_whitelisted_files(self):
        f = self.funcs()
        names = [n for n in f if n.startswith(("codex", "Cx", "CodexWatcher", "FakeCodex", "op_codex"))]
        self.assertIn("CodexWatcher", names)
        for name in names:
            seg = ast.get_source_segment(self.SRC, f[name])
            self.assertNotIn("open(", seg.replace("os.open(", "").replace("read_nofollow(", "").replace("Popen(", ""), name)
            self.assertNotIn("config.toml", seg)
            self.assertNotIn("raw/", seg)
        # run/ 下只认这两个文件名
        self.assertIn('if name not in ("feed.jsonl", "state.json"):', ast.get_source_segment(self.SRC, f["codex_run_file"]))
        self.assertIn("O_NOFOLLOW", ast.get_source_segment(self.SRC, f["read_nofollow"]))

    def test_fake_only_when_ccr_fake(self):
        self.assertIn('self.fake = FAKE if fake is None else fake', self.SRC)
        self.assertIn('FAKE = os.environ.get("CCR_FAKE") == "1"', self.SRC)
        # 假任务的代码在单独的文件里（不随 agent 源码发到服务器），不读写文件、不起子进程
        self.assertNotIn("class FakeCodex", self.SRC)
        for bad in ("open(", "subprocess", "\nimport ccr", "\nfrom ccr", "\nfrom ."):
            self.assertNotIn(bad, FAKE_SRC, bad)
        self.assertEqual((FC.CODEX_FAKE_TASK, FC.CODEX_CTL_BY, FC.CODEX_ENDED),
                         (NA.CODEX_FAKE_TASK, NA.CODEX_CTL_BY, NA.CODEX_ENDED))
        self.assertEqual(NA._fake_codex_cls().__name__, "FakeCodex")

    def test_agent_fits_remote_command(self):
        # 服务器上的 agent 源码经 ssh 参数传（zlib + base64），留足余量
        self.assertLess(len(agent_link.build_agent_remote_command("1").encode()), agent_link.MAX_REMOTE_COMMAND * 3 // 4)


# ============================================================================ 8. fake 模式
class FakeCodexTests(unittest.TestCase):
    def setUp(self):
        p = mock.patch.dict(os.environ, {"CCR_FAKE_CODEX_SPEED": "0.01"})
        p.start()
        self.addCleanup(p.stop)
        self.fk = FC.FakeCodex(SID, "/tmp/fakehome")
        self.recs = []
        self.state = None

    def run_until(self, pred, limit=3.0):
        deadline = time.time() + limit
        while time.time() < deadline:
            recs, st = self.fk.tick(time.time())
            self.recs += recs
            if st is not None:
                self.state = st
            if pred():
                return True
            time.sleep(0.01)
        return False

    def kinds(self):
        return [(r["actor"], r["kind"]) for r in self.recs]

    def test_full_flow(self):
        # 先停在命令审批（§17.8）：不点就一直等着（绝不自动批准），点了「批准」才跑这条命令、接着干活
        self.assertTrue(self.run_until(lambda: (self.state or {}).get("status") == "waiting_approval"))
        ap = next(r for r in self.recs if r["kind"] == "approval")
        self.assertEqual((ap["actor"], ap["extra"]["aid"], ap["extra"]["method"], ap["extra"]["decisions"]),
                         ("codex", "A1", "item/commandExecution/requestApproval",
                          ["accept", "acceptForSession", "decline", "cancel"]))
        self.assertIn("hypothesis", ap["extra"]["command"])
        self.assertEqual(self.state["pending_approvals"], ["A1"])
        self.assertFalse(self.run_until(lambda: (self.state or {}).get("status") != "waiting_approval", 0.5))
        self.assertEqual(self.fk.approve("A1", "maybe")["rc"], 2)
        self.assertEqual(self.fk.approve("A9", "accept")["rc"], 3)
        self.assertEqual(self.fk.approve("A1", "accept")["rc"], 0)
        self.assertEqual(self.fk.approve("A1", "accept")["rc"], 3)
        dec = next(r for r in self.recs + self.fk.out if r["kind"] == "approval_decision")
        self.assertEqual((dec["actor"], dec["extra"]), ("commander", {"aid": "A1", "decision": "accept", "by": "用户"}))
        self.assertTrue(self.run_until(lambda: (self.state or {}).get("status") == "waiting_answer"))
        self.assertTrue(any(r["kind"] == "command_start" and "hypothesis" in r["text"] for r in self.recs))
        self.assertEqual(self.state["pending_approvals"], [])
        k = self.kinds()
        for need in (("driver", "start"), ("commander", "start"), ("driver", "state_change"), ("driver", "turn_start"),
                     ("codex", "agent_message"), ("codex", "reasoning"), ("codex", "command_start"),
                     ("codex", "command_end"), ("codex", "file_change"), ("codex", "tool_call"), ("codex", "subagent"),
                     ("codex_subagent", "turn_start"), ("codex_subagent", "command_end"), ("codex", "token_usage"),
                     ("codex", "question")):
            self.assertIn(need, k)
        self.assertEqual([r["seq"] for r in self.recs], list(range(1, len(self.recs) + 1)))
        self.assertTrue(any(r["kind"] == "command_end" and r["extra"]["exit_code"] == 1 for r in self.recs))
        self.assertTrue(any(r["kind"] == "file_change" and r["extra"]["diff"].startswith("---") for r in self.recs))
        q = next(r for r in self.recs if r["kind"] == "question")
        self.assertEqual((q["extra"]["qid"], q["extra"]["recommend"], len(q["extra"]["options"])), ("Q1", "A", 2))
        self.assertEqual(self.state["pending_questions"], ["Q1"])
        # 插话 → commander steer（by 用户）+ driver deliver + Codex 回应
        r = self.fk.ctl("steer", "先跑 lint", None)
        self.assertEqual((r["rc"], r["stdout"].startswith("已投放")), (0, True))
        r = self.fk.ctl("queue", "最后写汇报", None)
        self.assertTrue(self.run_until(lambda: ("driver", "deliver") in self.kinds()))
        st = next(x for x in self.recs if x["kind"] == "steer")
        self.assertEqual((st["actor"], st["extra"]["by"], st["text"]), ("commander", "用户", "先跑 lint"))
        # 回答 → commander answer + tool_result + 继续干活 → 排队消息在本轮结束后送达 → done
        r = self.fk.ctl("answer", "A", "Q1")
        self.assertEqual(r["rc"], 0)
        self.assertEqual(self.fk.ctl("answer", "A", "Q1")["rc"], 3)
        self.assertEqual(self.fk.ctl("answer", "A", "Q9")["rc"], 2)
        self.assertTrue(self.run_until(lambda: (self.state or {}).get("status") == "done"))
        k = self.kinds()
        for need in (("commander", "answer"), ("driver", "tool_result"), ("codex", "turn_end"), ("driver", "done"),
                     ("driver", "exit")):
            self.assertIn(need, k)
        self.assertTrue(any(r["kind"] == "agent_message" and r["extra"]["phase"] == "final_answer" for r in self.recs))
        self.assertTrue(any(r["kind"] == "turn_start" and r["text"].startswith("[用户排队消息]") for r in self.recs))
        done = next(r for r in self.recs if r["kind"] == "done")
        self.assertEqual(done["extra"]["outcome"], "succeeded")
        self.assertEqual(self.state["outcome"], "succeeded")
        # 结束后再插话：照样投放，但带「注意」
        r = self.fk.ctl("steer", "再看看", None)
        self.assertIn("注意", r["stdout"])

    def test_lock_under_concurrency(self):
        """ctl() 在 agent 的异步线程里、tick() 在 codex 线程里：加了锁，seq 不重复、不丢。"""
        stop = threading.Event()

        def ticker():
            while not stop.is_set():
                recs, st = self.fk.tick(time.time())
                self.recs += recs
        th = threading.Thread(target=ticker)
        th.start()
        try:
            for i in range(200):
                self.fk.ctl("steer" if i % 2 else "queue", "m%d" % i, None)
            time.sleep(0.3)
        finally:
            stop.set()
            th.join(5)
        recs, _ = self.fk.tick(time.time() + 1000)
        self.recs += recs
        seqs = [r["seq"] for r in self.recs]
        self.assertEqual(seqs, list(range(1, len(seqs) + 1)))
        self.assertEqual(len([r for r in self.recs if r["kind"] in ("steer", "queue")]), 200)

    def test_decline_and_cancel(self):
        self.assertTrue(self.run_until(lambda: (self.state or {}).get("status") == "waiting_approval"))
        self.assertEqual(self.fk.approve("A1", "decline")["rc"], 0)
        self.assertTrue(self.run_until(lambda: (self.state or {}).get("status") == "waiting_answer"))
        self.assertFalse(any(r["kind"] == "command_start" and "hypothesis" in r["text"] for r in self.recs))
        self.assertTrue(any(r["kind"] == "agent_message" and "不装 hypothesis" in r["text"] for r in self.recs))
        # 拒绝并打断本轮：本轮结束（interrupted），之后插话开新一轮
        fk = FC.FakeCodex(SID, "/tmp/fakehome2")
        recs, st = [], [None]

        def until(pred):
            for _ in range(300):
                r, x = fk.tick(time.time())
                recs.extend(r)
                st[0] = x or st[0]
                if pred():
                    return True
                time.sleep(0.01)
            return False
        self.assertTrue(until(lambda: (st[0] or {}).get("status") == "waiting_approval"))
        self.assertEqual(fk.approve("A1", "cancel")["rc"], 0)
        self.assertTrue(until(lambda: any(r["kind"] == "turn_end" and r["extra"]["status"] == "interrupted" for r in recs)))
        # 打断本轮时没批的审批失效（驱动写 expired）
        fk3 = FC.FakeCodex(SID, "/tmp/fakehome3")
        recs3 = []
        for _ in range(300):
            r, x = fk3.tick(time.time())
            recs3.extend(r)
            if x and x.get("status") == "waiting_approval":
                break
            time.sleep(0.01)
        fk3.ctl("interrupt", None, None)
        for _ in range(200):
            r, x = fk3.tick(time.time())
            recs3.extend(r)
            if any(y["kind"] == "approval_decision" for y in recs3):
                break
            time.sleep(0.01)
        exp = next(y for y in recs3 if y["kind"] == "approval_decision")
        self.assertEqual(exp["extra"], {"aid": "A1", "decision": "expired", "by": "驱动"})
        self.assertEqual(fk3.approve("A1", "accept")["rc"], 3)

    def test_interrupt_then_steer(self):
        self.assertTrue(self.run_until(lambda: ("codex", "file_change") in self.kinds()))
        self.fk.ctl("interrupt", None, None)
        self.assertTrue(self.run_until(lambda: any(r["kind"] == "turn_end" for r in self.recs)))
        te = next(r for r in self.recs if r["kind"] == "turn_end")
        self.assertEqual(te["extra"]["status"], "interrupted")
        n = len(self.recs)
        self.run_until(lambda: False, 0.4)
        self.assertFalse([r for r in self.recs[n:] if r["kind"] == "question"])   # 剧本已取消
        self.fk.ctl("steer", "换个思路", None)
        self.assertTrue(self.run_until(lambda: (self.state or {}).get("status") == "done"))
        self.assertTrue(any(r["kind"] == "turn_start" and r["text"].startswith("[用户插话]") for r in self.recs))


class FakeEnvTests(unittest.TestCase):
    def test_fake_codex_env_passed_to_fake_agent(self):
        # fake_env 去掉 app 环境里的 CCR_*；fake 的 Codex 演示任务的三个开关要原样带给 fake agent
        env = {"CCR_FAKE_CODEX": "0", "CCR_FAKE_CODEX_SPEED": "0.1", "CCR_FAKE_CODEX_HISTORY": "200", "CCR_OTHER": "x"}
        with mock.patch.dict(os.environ, env):
            fe = agent_link.fake_env({"fake": True, "data_dir": tempfile.gettempdir()})
        self.assertEqual({k: fe.get(k) for k in env}, dict(env, CCR_OTHER=None))
        with mock.patch.dict(os.environ, {"CCR_FAKE_CODEX_HISTORY": "3"}):
            fk = FC.FakeCodex(SID, "/tmp/h")
        recs, _ = fk.tick(time.time())
        self.assertEqual([r["text"] for r in recs[:3]], ["（演示）更早的记录 %d / 3" % i for i in (1, 2, 3)])


class FakeAgentProcessTests(unittest.TestCase):
    """fake 模式的 node agent 子进程：codex_watch → 假任务事件；codex_ctl 在独立线程执行、有可见反馈。"""

    def test_agent_fake_codex(self):
        base = os.path.realpath(tempfile.mkdtemp(prefix="ccrcxf"))
        self.addCleanup(shutil.rmtree, base, True)
        env = {"PATH": "/usr/bin:/bin", "HOME": base, "CCR_FAKE": "1", "CCR_FAKE_CODEX_SPEED": "0.02",
               "TMUX_TMPDIR": base}
        p = subprocess.Popen([sys.executable, "-I", "-u", str(AGENT)], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                             stderr=subprocess.PIPE, env=env)
        evs, resp = [], queue.Queue()

        def rd():
            for line in p.stdout:
                m = json.loads(line)
                (evs.append if "ev" in m else resp.put)(m)
        threading.Thread(target=rd, daemon=True).start()

        def call(i, op, **kw):
            p.stdin.write((json.dumps(dict(kw, id=i, op=op)) + "\n").encode())
            p.stdin.flush()
            return resp.get(timeout=10)
        try:
            r = call(1, "codex_watch", sid=SID, hints=[{"task": "fake_codex_demo", "cwd": "/x"}], session_ids=[UUID1])
            self.assertEqual(r["result"], {"can_ctl": True})
            self.assertTrue(wait_until(lambda: any((e.get("state") or {}).get("status") == "waiting_approval"
                                                   for e in list(evs)), 10))
            first = next(e for e in evs if e["ev"] == "codex")
            self.assertEqual((first["reset"], first["task_id"], first["matched"]),
                             (True, "fake_codex_demo", [["fake_codex_demo", "/x"]]))
            td = first["task_dir"]
            self.assertTrue(td.startswith(base))
            # 审批（§17.8）：参数不合法 → ok:false；合法 → fake 回写
            self.assertFalse(call(10, "codex_ctl", sid=SID, task_dir=td, action="approve", aid="1", decision="accept")["ok"])
            self.assertFalse(call(11, "codex_ctl", sid=SID, task_dir=td, action="approve", aid="A1", decision="a b")["ok"])
            r = call(12, "codex_ctl", sid=SID, task_dir=td, action="approve", aid="A1", decision="accept")
            self.assertEqual(r["result"]["rc"], 0, r)
            self.assertEqual(call(13, "codex_ctl", sid=SID, task_dir=td, action="approve", aid="A1",
                                  decision="accept")["result"]["rc"], 3)
            self.assertTrue(wait_until(lambda: any((e.get("state") or {}).get("status") == "waiting_answer"
                                                   for e in list(evs)), 10))
            r = call(2, "codex_ctl", sid=SID, task_dir=td, action="answer", qid="Q1", text="A")
            self.assertEqual(r["result"]["rc"], 0, r)
            self.assertFalse(call(3, "codex_ctl", sid=SID, task_dir=td, action="stop")["ok"])
            self.assertTrue(wait_until(lambda: any((e.get("state") or {}).get("status") == "done"
                                                   for e in list(evs)), 10))
            self.assertEqual(call(4, "codex_ctl", sid=SID, task_dir="/x", action="steer", text="x")["result"]["status"], 404)
        finally:
            p.stdin.close()
            p.wait(10)
            p.stdout.close()
            p.stderr.close()


class RealAgentProcessTests(unittest.TestCase):
    """真实模式（非 fake）的 agent 子进程 + 临时 CODEXD_HOME + 假 codexctl：完整的读 → 事件 → ctl 链路。"""

    def test_agent_real_mode_with_fake_codexctl(self):
        cx = TmpCodexd(self)
        td = cx.task("sol_durfmt")
        binp = os.path.join(cx.base, "bin")
        os.makedirs(binp)
        with open(binp + "/codexctl", "w") as f:
            f.write(FAKE_CTL)
        os.chmod(binp + "/codexctl", 0o755)
        log = os.path.join(cx.base, "ctl.log")
        env = {"PATH": binp + ":/usr/bin:/bin", "HOME": cx.home, "CODEXD_HOME": cx.chome, "CTL_LOG": log}
        p = subprocess.Popen([sys.executable, "-I", "-u", str(AGENT)], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                             stderr=subprocess.PIPE, env=env)
        evs, resp = [], queue.Queue()

        def rd():
            for line in p.stdout:
                m = json.loads(line)
                (evs.append if "ev" in m else resp.put)(m)
        threading.Thread(target=rd, daemon=True).start()

        def call(i, op, **kw):
            p.stdin.write((json.dumps(dict(kw, id=i, op=op)) + "\n").encode())
            p.stdin.flush()
            return resp.get(timeout=40)
        try:
            # codexctl 找不找得到在后台线程里查（不在 agent 主循环里 which / stat）：首次回复可能还是 false，随后的任务事件里是 true
            self.assertIn(call(1, "codex_watch", sid=SID, hints=[{"task": "tasks/sol_durfmt", "cwd": "~"}])["result"],
                          ({"can_ctl": False}, {"can_ctl": True}))
            self.assertTrue(wait_until(lambda: any(e.get("ev") == "codex" for e in list(evs)), 10))
            e = next(x for x in evs if x.get("ev") == "codex")
            self.assertEqual((e["task_dir"], len(e["records"]), e["state"]["status"], e["can_ctl"]),
                             (td, 30, "waiting_answer", True))
            r = call(2, "codex_ctl", sid=SID, task_dir=td, action="steer", text="@看看 decisions.md")
            self.assertEqual(r["result"]["rc"], 0, r)
            with open(log, encoding="utf-8") as f:
                self.assertEqual(json.loads(f.readline())["argv"], ["steer", "--by", "用户", td, " @看看 decisions.md"])
            call(3, "codex_watch", sid=SID, on=False)
        finally:
            p.stdin.close()
            p.wait(10)
            p.stdout.close()
            p.stderr.close()


# ============================================================================ 9. 本地：会话接线（SSE / 回放 / meta / 推送提示 / ctl）
class SessionCodexTests(SessionBase):
    def setUp(self):
        super().setUp()
        self.ctl_calls = []
        self.ctl_result = {"rc": 0, "stdout": "已投放 /t/run/ctl/steer-1.md\n", "stderr": ""}
        orig = StubLink.request
        test = self

        def request(link, op, timeout=30, **p):
            if op in ("codex_watch", "codex_ctl"):
                with link.rem.lock:
                    link.rem.log.append((op, dict(p)))
                if op == "codex_watch":
                    return {"can_ctl": True}
                test.ctl_calls.append(("begin", p.get("action"), time.time()))
                time.sleep(test.ctl_delay)
                test.ctl_calls.append(("end", p.get("action"), time.time()))
                if isinstance(test.ctl_result, Exception):
                    raise test.ctl_result
                return test.ctl_result
            return orig(link, op, timeout, **p)
        self.ctl_delay = 0.0
        p = mock.patch.object(StubLink, "request", request)
        p.start()
        self.addCleanup(p.stop)

    def mgr(self, **kw):
        m = super().mgr(**kw)
        m.cx_debounce = 0.05
        return m

    def feed(self, m, sid, ev):
        m._on_link_event("12345", dict(ev, sid=sid))

    def watches(self):
        return [p for op, p in self.rem.log if op == "codex_watch"]

    def test_events_replay_meta_and_api(self):
        m = self.mgr()
        sid = self.start(m)
        sub = m.subscribe()
        td = "/home/user/tasks/sol_durfmt"
        self.feed(m, sid, agent_event("sol_durfmt", td))
        key = CX.task_key(td)
        live = []
        while True:
            e = sub.get(timeout=0.3)
            if e is None:
                break
            if e["kind"] == "codex":
                live.append(e)
        sub.close()
        self.assertEqual(len(live), 1)
        d = live[0]["data"]
        self.assertEqual(set(d), {"type", "key", "gen", "summary", "entries", "start", "reset"})
        self.assertEqual((d["type"], d["key"], d["gen"], d["start"], d["reset"], len(d["entries"])),
                         ("codex", key, 1, 0, True, 30))
        self.assertEqual(set(d["summary"]), SUMMARY_KEYS)
        # 回放：只留最新摘要，不带记录
        evs = [e for e in m.session_events(sid) if e["kind"] == "codex"]
        self.assertEqual(len(evs), 1)
        self.assertEqual((evs[0]["data"]["entries"], evs[0]["data"]["start"], evs[0]["data"]["reset"]), ([], 30, False))
        self.assertEqual(len([e for e in m.events_since(0) if e["kind"] == "codex"]), 1)
        # meta.codex（等回答 → waiting；心跳早就过期了 → 失联，不计）
        meta = m.get_meta(sid)
        self.assertEqual(rw(meta["codex"]), {"running": 0, "waiting": 1})   # 刚收到数据：不算失联
        # API
        lst = m.list_codex(sid)["tasks"]
        self.assertEqual([t["key"] for t in lst], [key])
        det = m.get_codex(sid, key, 28)
        self.assertEqual((det["start"], len(det["entries"]), det["gen"], det["more"]), (28, 2, 1, False))
        self.assertIsNone(m.get_codex(sid, "zzz"))
        with self.assertRaises(KeyError):
            m.list_codex("s999999999999")
        # 新记录 → 增量事件（实时推送带条目；回放只留最新摘要）；removed
        n0 = m.gseq
        sub = m.subscribe()
        self.addCleanup(sub.close)
        self.feed(m, sid, agent_event("sol_durfmt", td, records=[{"seq": 31, "actor": "codex", "kind": "info",
                                                                   "text": "x"}], state=None, reset=False))
        self.feed(m, sid, {"ev": "codex", "task_dir": td, "removed": True})
        live = []
        while True:
            x = sub.get(timeout=0.3)
            if x is None:
                break
            if x["kind"] == "codex":
                live.append(x["data"])
        self.assertEqual(len(live), 2)
        self.assertEqual((live[0]["start"], [r["seq"] for r in live[0]["entries"]], live[0]["summary"]["total"]),
                         (30, [31], 31))
        self.assertEqual(live[1], {"type": "codex", "key": key, "removed": True})
        self.assertEqual([x for x in m.session_events(sid) if x["kind"] == "codex"], [])
        self.assertIsNone(m.get_meta(sid)["codex"])     # 没有任务：null（不能省略这个键）

    def test_meta_counts(self):
        m = self.mgr()
        sid = self.start(m)
        now = time.time()
        iso = time.strftime("%Y-%m-%dT%H:%M:%S+00:00", time.gmtime(now))
        st = dict(fixture_state("sol_durfmt"), heartbeat_at=iso, updated_at=iso)
        self.feed(m, sid, agent_event("sol_durfmt", "/t/a", state=st))
        st2 = dict(fixture_state("sol_durfmt"), heartbeat_at=iso, updated_at=iso, status="running", pending_questions=[])
        self.feed(m, sid, agent_event("sol_durfmt", "/t/b", records=[], state=st2))
        self.assertEqual(rw(m.get_meta(sid)["codex"]), {"running": 1, "waiting": 1})
        self.assertNotIn("codex", self.rem.log[-1][1])   # 不影响「在干活」等其它字段
        self.assertFalse(m.get_meta(sid)["working"] and m.get_meta(sid)["state"] == "idle")

    def test_hints_and_session_ids_pushed(self):
        m = self.mgr()
        sid = self.start(m)
        self.assertTrue(wait_until(lambda: self.watches(), 3))          # watch 之后带上 session id 推一次
        self.assertIn(UUID1, self.watches()[-1]["session_ids"])
        tr = [{"type": "assistant", "uuid": "a1", "cwd": "/proj", "message": {"content": [
            {"type": "tool_use", "id": "toolu_A", "name": "Bash",
             "input": {"command": "cd tasks && codexctl start t1 --model m"}}]}}]
        self.feed(m, sid, {"ev": "transcript", "session_id": UUID1, "entries": tr, "reset": False})
        self.assertTrue(wait_until(lambda: any(w["hints"] for w in self.watches()), 3))
        self.assertEqual(self.watches()[-1]["hints"], [{"task": "t1", "cwd": "/proj/tasks"}])
        # 子代理里的命令（锚点带 agent_id）
        sub = [{"type": "assistant", "uuid": "a2", "cwd": "/proj", "message": {"content": [
            {"type": "tool_use", "id": "toolu_B", "name": "Bash", "input": {"command": "codexctl steer /abs/t2 hi"}}]}}]
        self.feed(m, sid, {"ev": "subagent", "session_id": UUID1, "agent_id": "ag1", "meta": None, "entries": sub,
                           "reset": True})
        self.assertTrue(wait_until(lambda: len(self.watches()[-1]["hints"]) == 2, 3))
        # agent 报告关联 → 摘要里有锚点
        self.feed(m, sid, agent_event("x", "/abs/t2", records=[], state={"status": "running"},
                                      matched=[["/abs/t2", None]]))
        s = m.list_codex(sid)["tasks"][0]
        self.assertEqual(s["anchors"], [{"tool_use_id": "toolu_B", "agent_id": "ag1", "action": "steer"}])
        # /clear 换了 claude session id → 记住（最多 20 个）并推给 agent；持久化到 sessions.json
        self.feed(m, sid, {"ev": "transcript", "session_id": CID2, "entries": [], "reset": True})
        self.assertTrue(wait_until(lambda: CID2 in self.watches()[-1]["session_ids"], 3))
        self.assertEqual(self.watches()[-1]["session_ids"][:2], [UUID1, CID2])
        m.flush()
        data = json.loads((pathlib.Path(self.tmp) / "sessions.json").read_text())
        rec = next(r for r in data["sessions"] if r["meta"]["sid"] == sid)
        self.assertEqual(rec["claude_session_ids"][:2], [UUID1, CID2])
        m.shutdown()
        n = len(self.watches())
        m2 = self.mgr()
        self.assertEqual(m2._sessions[sid].claude_ids[:2], [UUID1, CID2])
        self.assertTrue(wait_until(lambda: len(self.watches()) > n, 3))     # 重新附着后又推了一次
        self.assertEqual(self.watches()[-1]["session_ids"][:2], [UUID1, CID2])
        # 删除会话：kill（agent 的 op_kill 同时停 Codex 跟踪）；连接还在时再显式发 codex_watch off
        sid2 = self.start(m2)
        k = len(self.rem.log)
        m2.remove(sid2, force=True)
        ops = [(op, p.get("sid"), p.get("on")) for op, p in self.rem.log[k:]]
        self.assertIn(("kill", sid2, None), ops)
        self.assertIn(("codex_watch", sid2, False), ops)
        self.assertEqual(m2._sessions[sid].claude_ids[:2], [UUID1, CID2])

    def live_codex(self, sub):
        out = []
        while True:
            e = sub.get(timeout=0.3)
            if e is None:
                return out
            if e["kind"] == "codex":
                out.append(e["data"])

    def test_meta_codex_null_without_tasks(self):
        m = self.mgr()
        sid = self.start(m)
        meta = m.get_meta(sid)
        self.assertIn("codex", meta)
        self.assertIsNone(meta["codex"])

    def test_load_pushes_only_tail(self):
        """首次加载 / reset：本机缓存全部，SSE 只推最后 50 条（start = total − 条数）；分批的等最后一批再推；增量照旧全推。"""
        m = self.mgr()
        sid = self.start(m)
        sub = m.subscribe()
        self.addCleanup(sub.close)
        recs = [{"seq": i, "actor": "codex", "kind": "info", "text": "r%d" % i} for i in range(1, 136)]
        e1 = agent_event("x", "/t/big", records=recs[:100], state={"status": "running"}, load=True, partial=True)
        e2 = agent_event("x", "/t/big", records=recs[100:130], state={}, reset=False, load=True)
        e2["state"] = None
        self.feed(m, sid, e1)
        self.feed(m, sid, e2)
        live = self.live_codex(sub)
        self.assertEqual(len(live), 1)
        d = live[0]
        self.assertEqual((d["reset"], d["start"], len(d["entries"]), d["entries"][0]["seq"], d["summary"]["total"]),
                         (True, 80, 50, 81, 130))
        # 增量：全部推
        e3 = agent_event("x", "/t/big", records=recs[130:], state={}, reset=False)
        e3["state"] = None
        self.feed(m, sid, e3)
        live = self.live_codex(sub)
        self.assertEqual([(d["reset"], d["start"], len(d["entries"])) for d in live], [(False, 130, 5)])
        # 前面的按需 GET
        det = m.get_codex(sid, CX.task_key("/t/big"), 0)
        self.assertEqual((det["start"], len(det["entries"]), det["total"]), (0, 135, 135))
        # 小于 50 条的首次加载：全推
        self.feed(m, sid, agent_event("official_tiny", "/t/tiny"))
        live = self.live_codex(sub)
        self.assertEqual([(d["reset"], d["start"], len(d["entries"])) for d in live], [(True, 0, 32)])

    def test_tracking_follows_link_and_exited_sessions(self):
        m = self.mgr()
        sid = self.start(m)
        sid2 = self.start(m)             # 另一个存活会话让连接保持
        now = time.time()
        iso = time.strftime("%Y-%m-%dT%H:%M:%S+00:00", time.gmtime(now))
        self.feed(m, sid, agent_event("sol_durfmt", "/t/sol", state=dict(fixture_state("sol_durfmt"), heartbeat_at=iso)))
        key = CX.task_key("/t/sol")
        self.assertTrue(m.list_codex(sid)["tasks"][0]["tracking"])
        # claude 退出了：会话仍在列表里
        s = m._get(sid)
        m._mark_exited(s, 0)
        with s.lock:
            s.attached = False
        link = m._links["12345"]
        sub = m.subscribe()
        self.addCleanup(sub.close)
        link.set_state("down", "测试断开")
        link.sync()
        summ = m.list_codex(sid)["tasks"][0]
        self.assertEqual((summ["tracking"], summ["stale"]), (False, False))
        live = self.live_codex(sub)
        self.assertTrue(any(d.get("key") == key and d["summary"]["tracking"] is False for d in live))
        # 重连：已退出的会话也补发 codex_watch（连接还在就继续跟）
        n = len(self.watches())
        link.set_state("ready")
        self.assertTrue(wait_until(lambda: any(w["sid"] == sid for w in self.watches()[n:]), 5))
        # agent 重新报了 → 又在跟
        ev = agent_event("sol_durfmt", "/t/sol", records=[], reset=False)
        ev["state"] = None
        self.feed(m, sid, ev)
        self.assertTrue(m.list_codex(sid)["tasks"][0]["tracking"])

    def _with_task(self, m, sid, can=True):
        st = dict(fixture_state("sol_durfmt"))
        self.feed(m, sid, agent_event("sol_durfmt", "/t/sol", state=st, can_ctl=can))
        return CX.task_key("/t/sol")

    def test_ctl(self):
        m = self.mgr()
        sid = self.start(m)
        key = self._with_task(m, sid)
        self.assertEqual(m.codex_ctl(sid, key, {"action": "steer", "text": "hi"}),
                         {"ok": True, "message": "已投放 /t/run/ctl/steer-1.md", "warning": None})
        op, p = [x for x in self.rem.log if x[0] == "codex_ctl"][-1]
        self.assertEqual(p, {"sid": sid, "task_dir": "/t/sol", "action": "steer", "text": "hi", "qid": None})
        with self.assertRaises(ValueError):
            m.codex_ctl(sid, key, {"action": "stop"})
        with self.assertRaises(S.OpError) as cm:
            m.codex_ctl(sid, "0" * 12, {"action": "steer", "text": "x"})
        self.assertEqual(cm.exception.http_status, 404)
        self.ctl_result = {"rc": 3, "stdout": "", "stderr": "codexctl answer：Q1 已经回答过"}
        with self.assertRaises(S.OpError) as cm:
            m.codex_ctl(sid, key, {"action": "answer", "qid": "Q1", "text": "A"})
        self.assertEqual((cm.exception.http_status, str(cm.exception)), (409, "Q1 已经回答过"))
        self.ctl_result = {"status": 503, "reason": "没找到 codexctl，只能查看"}
        with self.assertRaises(S.OpError) as cm:
            m.codex_ctl(sid, key, {"action": "queue", "text": "x"})
        self.assertEqual(cm.exception.http_status, 503)
        self.ctl_result = {"rc": 2, "stdout": "", "stderr": "codexctl steer：坏了\n更多"}
        with self.assertRaises(S.OpError) as cm:
            m.codex_ctl(sid, key, {"action": "steer", "text": "x"})
        self.assertEqual((cm.exception.http_status, str(cm.exception)), (500, "codexctl steer：坏了"))
        self.ctl_result = type("AgentError", (Exception,), {})("boom")
        with self.assertRaises(S.OpError) as cm:
            m.codex_ctl(sid, key, {"action": "steer", "text": "x"})
        self.assertEqual(cm.exception.http_status, 500)
        # can_ctl=false → 503（不发给 agent）
        n = len(self.ctl_calls)
        key2 = None
        self.feed(m, sid, agent_event("sol_durfmt", "/t/ro", can_ctl=False))
        key2 = CX.task_key("/t/ro")
        with self.assertRaises(S.OpError) as cm:
            m.codex_ctl(sid, key2, {"action": "steer", "text": "x"})
        self.assertEqual(cm.exception.http_status, 503)
        self.assertEqual(len(self.ctl_calls), n)
        # 已经在 feed 里回答过、state 也已更新 → 本地就拒绝
        self.feed(m, sid, agent_event("sol_durfmt", "/t/sol", reset=False, state=dict(fixture_state("sol_durfmt"),
                                      pending_questions=[], updated_at="2026-12-03T16:10:00+08:00"),
                                      records=[{"seq": 31, "ts": "2026-12-03T16:00:00+08:00", "actor": "commander",
                                                "kind": "answer", "text": "A", "extra": {"qid": "Q1"}}]))
        with self.assertRaises(S.OpError) as cm:
            m.codex_ctl(sid, key, {"action": "answer", "qid": "Q1", "text": "A"})
        self.assertEqual((cm.exception.http_status, str(cm.exception)), (409, "Q1 已经回答过"))

    def test_hide(self):
        """POST …/codex/<key>/hide：只改本程序的显示状态（不发任何 agent 操作）、重发摘要（SSE）、持久化到 sessions.json。"""
        m = self.mgr()
        sid = self.start(m)
        self.feed(m, sid, agent_event("official_tiny", "/t/tiny"))
        self.feed(m, sid, agent_event("sol_durfmt", "/t/sol"))
        key, key2 = CX.task_key("/t/tiny"), CX.task_key("/t/sol")
        last = m.list_codex(sid)["tasks"]
        seq = next(x for x in last if x["key"] == key)["last_seq"]
        n_ops = len(self.rem.log)
        sub = m.subscribe()
        self.addCleanup(sub.close)
        self.assertEqual(m.codex_hide(sid, key, {"hidden": True}), {"ok": True, "hidden": {"seq": seq, "total": 32}})
        live = self.live_codex(sub)
        self.assertEqual([(d["key"], d["summary"]["hidden"], d["entries"], d["reset"]) for d in live],
                         [(key, {"seq": seq, "total": 32}, [], False)])
        # 回放（新窗口）里的最新摘要也带 hidden
        rp = [e["data"] for e in m.session_events(sid) if e["kind"] == "codex" and e["data"]["key"] == key]
        self.assertEqual(rp[-1]["summary"]["hidden"], {"seq": seq, "total": 32})
        self.assertEqual(m.get_codex(sid, key)["summary"]["hidden"], {"seq": seq, "total": 32})
        # 重复移除：不变、不重发
        m.codex_hide(sid, key, {"hidden": True})
        self.assertEqual(self.live_codex(sub), [])
        # 不碰 agent（不调用 codexctl / 不读写服务器文件）
        self.assertEqual([op for op, _p in self.rem.log[n_ops:] if op != "codex_watch"], [])
        # 错误：在等回答 → 409；没有这个任务 / 坏 key → 404；body 不对 → ValueError（400）；会话不存在 → KeyError
        with self.assertRaises(S.OpError) as cm:
            m.codex_hide(sid, key2, {"hidden": True})
        self.assertEqual(cm.exception.http_status, 409)
        for k in ("ffffffffffff", "zz", "0123456789AB", None):
            with self.assertRaises(S.OpError) as cm:
                m.codex_hide(sid, k, {"hidden": True})
            self.assertEqual(cm.exception.http_status, 404)
        for body in ({}, {"hidden": 1}, {"hidden": "true"}, None, []):
            with self.assertRaises(ValueError):
                m.codex_hide(sid, key, body)
        with self.assertRaises(KeyError):
            m.codex_hide("s999999999999", key, {"hidden": True})
        self.assertIsNone(m.list_codex(sid)["tasks"][0 if last[0]["key"] == key2 else 1]["hidden"])
        # 持久化：重启 SessionManager 后仍在（任务还没重新报上来时也记着；报上来后摘要直接带 hidden）
        m.flush()
        data = json.loads((pathlib.Path(self.tmp) / "sessions.json").read_text())
        rec = next(r for r in data["sessions"] if r["meta"]["sid"] == sid)
        self.assertEqual(rec["codex_hidden"], {key: {"seq": seq, "total": 32}})
        m.shutdown()
        m2 = self.mgr()
        self.assertEqual(m2._sessions[sid].codex.dump_hidden(), {key: {"seq": seq, "total": 32}})
        self.feed(m2, sid, agent_event("official_tiny", "/t/tiny"))
        self.assertEqual(m2.get_codex(sid, key)["summary"]["hidden"], {"seq": seq, "total": 32})
        # 撤销 → null，SSE 再推一次；再撤销（已经没有了）→ 照样 200
        sub2 = m2.subscribe()
        self.addCleanup(sub2.close)
        self.assertEqual(m2.codex_hide(sid, key, {"hidden": False}), {"ok": True, "hidden": None})
        self.assertEqual([d["summary"]["hidden"] for d in self.live_codex(sub2)], [None])
        self.assertEqual(m2.codex_hide(sid, key, {"hidden": False}), {"ok": True, "hidden": None})
        m2.flush()
        data = json.loads((pathlib.Path(self.tmp) / "sessions.json").read_text())
        rec = next(r for r in data["sessions"] if r["meta"]["sid"] == sid)
        self.assertEqual(rec["codex_hidden"], {})
        # sessions.json 里的坏数据：丢掉，不影响恢复
        m2.shutdown()
        for r in data["sessions"]:
            r["codex_hidden"] = {"../x": {"seq": 1, "total": 1}, key: {"seq": "x", "total": 1}}
        (pathlib.Path(self.tmp) / "sessions.json").write_text(json.dumps(data))
        m3 = self.mgr()
        self.assertEqual(m3._sessions[sid].codex.dump_hidden(), {})

    def test_ctl_serialized_per_task(self):
        m = self.mgr()
        sid = self.start(m)
        key = self._with_task(m, sid)
        self.ctl_delay = 0.3
        errs = []

        def go(text):
            try:
                m.codex_ctl(sid, key, {"action": "steer", "text": text})
            except Exception as e:  # noqa: BLE001
                errs.append(e)
        ts = [threading.Thread(target=go, args=("m%d" % i,)) for i in range(3)]
        for t in ts:
            t.start()
        for t in ts:
            t.join(5)
        self.assertEqual(errs, [])
        seq = [c[0] for c in self.ctl_calls]
        self.assertEqual(seq, ["begin", "end"] * 3)           # 上一条没返回不发下一条


# ============================================================================ 10. HTTP 路由
class ServerCodexApiTests(TS.Base):
    def setUp(self):
        super().setUp()
        self.mgr.metas["s1"] = {"sid": "s1"}
        mgr = self.mgr
        self.ctl_error = None

        def list_codex(sid):
            mgr._need(sid)
            return {"tasks": [{"key": "0123456789ab"}]}

        def get_codex(sid, key, start=0):
            mgr._need(sid)
            mgr.calls.append(("get_codex", sid, key, start))
            return {"summary": {"key": key}, "entries": [], "start": start, "gen": 1} if key == "0123456789ab" else None

        def codex_ctl(sid, key, body):
            mgr._need(sid)
            mgr.calls.append(("codex_ctl", sid, key, body))
            if self.ctl_error is not None:
                raise self.ctl_error
            CX.validate_ctl(body)
            return {"ok": True, "message": "已投放 x", "warning": None}
        def codex_hide(sid, key, body):
            mgr._need(sid)
            mgr.calls.append(("codex_hide", sid, key, body))
            if self.ctl_error is not None:
                raise self.ctl_error
            if not isinstance(body, dict) or not isinstance(body.get("hidden"), bool):
                raise ValueError("hidden 必须是 true 或 false")
            return {"ok": True, "hidden": {"seq": 3, "total": 4} if body["hidden"] else None}
        mgr.list_codex, mgr.get_codex, mgr.codex_ctl, mgr.codex_hide = list_codex, get_codex, codex_ctl, codex_hide

    def test_routes(self):
        for prefix in ("/api/sessions/s1", "/api/session/s1"):
            st, js, _, _ = self.req("GET", prefix + "/codex")
            self.assertEqual((st, js), (200, {"tasks": [{"key": "0123456789ab"}]}))
            st, js, _, _ = self.req("GET", prefix + "/codex/0123456789ab?start=5")
            self.assertEqual((st, js["start"]), (200, 5))
            st, js, _, _ = self.req("POST", prefix + "/codex/0123456789ab/ctl", {"action": "steer", "text": "hi"})
            self.assertEqual((st, js), (200, {"ok": True, "message": "已投放 x", "warning": None}))
        self.assertErr(self.req("GET", "/api/sessions/s1/codex/0123456789ab?start=x"), 400)
        self.assertErr(self.req("GET", "/api/sessions/s1/codex/0123456789ab?start=-1"), 400)
        self.assertErr(self.req("GET", "/api/sessions/s1/codex/ffffffffffff"), 404)
        for bad in ("/api/sessions/s1/codex/../x", "/api/sessions/s1/codex/0123456789AB", "/api/sessions/s1/codex/zz"):
            self.assertErr(self.req("GET", bad), 404)
        self.assertEqual(self.req("GET", "/api/sessions/nope/codex")[1]["error"], "会话不存在")
        self.assertErr(self.req("POST", "/api/sessions/s1/codex/0123456789ab/ctl", {"action": "wait"}), 400)
        self.assertErr(self.req("POST", "/api/sessions/s1/codex/0123456789ab/ctl", {"action": "steer"}), 400)
        self.assertErr(self.req("POST", "/api/sessions/s1/codex/0123456789ab/other", {}), 404)
        self.assertErr(self.req("DELETE", "/api/sessions/s1/codex/0123456789ab/ctl"), 405)
        for status, code in ((404, "not_found"), (409, "rejected"), (503, "no_codexctl"), (500, "codexctl_failed")):
            self.ctl_error = S.OpError("原因 %d" % status, code=code, status=status)
            res = self.req("POST", "/api/sessions/s1/codex/0123456789ab/ctl", {"action": "steer", "text": "x"})
            self.assertErr(res, status)
            self.assertEqual(res[1], {"error": "原因 %d" % status, "code": code})
        self.assertErr(self.req("GET", "/api/sessions/s1/codex", auth=False), 401)
        self.assertErr(self.req("POST", "/api/sessions/s1/codex/0123456789ab/ctl", {"action": "steer", "text": "x"},
                                auth=False), 401)

    def test_hide_route(self):
        """POST …/codex/<key>/hide {"hidden": bool}（从托盘列表移除 / 撤销，§17.4）：复数与单数别名、400 / 404 / 409 / 401 / 405。"""
        for prefix in ("/api/sessions/s1", "/api/session/s1"):
            st, js, _, _ = self.req("POST", prefix + "/codex/0123456789ab/hide", {"hidden": True})
            self.assertEqual((st, js), (200, {"ok": True, "hidden": {"seq": 3, "total": 4}}))
            st, js, _, _ = self.req("POST", prefix + "/codex/0123456789ab/hide", {"hidden": False})
            self.assertEqual((st, js), (200, {"ok": True, "hidden": None}))
        self.assertIn(("codex_hide", "s1", "0123456789ab", {"hidden": True}), self.mgr.calls)
        self.assertErr(self.req("POST", "/api/sessions/s1/codex/0123456789ab/hide", {"hidden": "yes"}), 400)
        self.assertErr(self.req("POST", "/api/sessions/s1/codex/0123456789ab/hide", {}), 400)
        for bad in ("/api/sessions/s1/codex/0123456789AB/hide", "/api/sessions/s1/codex/zz/hide", "/api/sessions/s1/codex/../hide"):
            self.assertErr(self.req("POST", bad, {"hidden": True}), 404)
        self.assertEqual(self.req("POST", "/api/sessions/nope/codex/0123456789ab/hide", {"hidden": True})[1]["error"], "会话不存在")
        self.assertErr(self.req("GET", "/api/sessions/s1/codex/0123456789ab/hide"), 404)
        self.assertErr(self.req("DELETE", "/api/sessions/s1/codex/0123456789ab/hide"), 405)
        for status, code in ((404, "not_found"), (409, "active")):
            self.ctl_error = S.OpError("原因 %d" % status, code=code, status=status)
            res = self.req("POST", "/api/sessions/s1/codex/0123456789ab/hide", {"hidden": True})
            self.assertErr(res, status)
            self.assertEqual(res[1], {"error": "原因 %d" % status, "code": code})
        self.ctl_error = None
        self.assertErr(self.req("POST", "/api/sessions/s1/codex/0123456789ab/hide", {"hidden": True}, auth=False), 401)


if __name__ == "__main__":
    unittest.main()
