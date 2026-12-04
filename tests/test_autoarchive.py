"""项目里久未活动的会话自动归档（ccr/autoarchive.py，SPEC §15.4）。

时钟可注入（AutoArchiver(clock=…) / run_once(now=…)）；会话用 tests.test_session 的 StubLink + SimTUI。
覆盖：不该归档的各种情况（忙、对话框、子代理、输入框有字、op 进行中、聊天区、天数未到、设置关闭、连接断开）、
已退出 / 作业已结束的会话直接移走、运行中的会话只结束 tmux 会话（kill）且**一个键都不发**、服务器与本机会话、
归档后不复活、历史里能找到（已归档标记 / 补进列表）、最近活动的来源与持久化、设置校验。
"""
import json
import pathlib
import threading
import time
import unittest

from ccr import autoarchive as A
from ccr import config as C
from tests.test_server import Base as SrvBase, UUID as SRV_UUID
from tests.test_session import Base, UUID1, wait_until

DAY = 86400.0
UUID_B = "22222222-3333-4444-5555-666666666666"


def drain(sub, t=0.3):
    out = []
    while True:
        e = sub.get(timeout=t)
        if e is None:
            return out
        out.append(e)


def iso(t):
    return time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(t)) + ".123Z"


class ArchBase(Base):
    def setUp(self):
        super().setUp()
        self.cfg["auto_archive_days"] = 30

    def arch(self, m, **kw):
        return A.AutoArchiver(m, lambda: dict(self.cfg), pathlib.Path(self.tmp), **kw)

    def later(self, days=31):
        return time.time() + days * DAY

    def no_keys_since(self, n, sid=None):
        ops = [(op, p) for op, p in self.rem.log[n:] if sid is None or p.get("sid") == sid]
        return [op for op, _ in ops if op in ("keys", "paste", "start")]

    def project(self, m, **kw):
        kw.setdefault("project", True)
        return self.start(m, **kw)

    def chat(self, m, sid, when=None):
        """transcript 里来一段带时间戳的对话（node agent 转发的主线条目）。"""
        meta = m.get_meta(sid)
        ts = iso(time.time() if when is None else when)
        m._on_link_event(meta["jobid"], {"ev": "transcript", "sid": sid, "session_id": meta["claude_session_id"] or UUID1,
                                         "reset": False, "entries": [
            {"type": "user", "uuid": "u-" + ts, "timestamp": ts, "message": {"role": "user", "content": "你好"}},
            {"type": "assistant", "uuid": "a-" + ts, "timestamp": ts, "message": {"role": "assistant", "content": []}}]})


class TestPure(unittest.TestCase):
    def test_validate_days(self):
        for v in (0, 7, 30, 365, 30.0):
            self.assertEqual(A.validate_days(v), int(v))
        for v in (1, 6, 366, -1, True, False, "30", None, 7.5, float("nan")):
            with self.assertRaises(ValueError, msg=repr(v)):
                A.validate_days(v)
        self.assertEqual(A.days_of({}), 30)
        self.assertEqual(A.days_of({"auto_archive_days": 0}), 0)
        self.assertEqual(A.days_of({"auto_archive_days": "x"}), 30)

    def test_config_field(self):
        self.assertEqual(C.DEFAULT_CONFIG["auto_archive_days"], 30)
        self.assertEqual(C.validate_partial({"auto_archive_days": 0}), {"auto_archive_days": 0})
        self.assertEqual(C.validate_partial({"auto_archive_days": 90}), {"auto_archive_days": 90})
        for bad in (3, 400, "30", True):
            with self.assertRaises(ValueError):
                C.validate_partial({"auto_archive_days": bad})
        self.assertIn("auto_archive_days", C.public_config(dict(C.DEFAULT_CONFIG)))

    def test_parse_ts_and_delays(self):
        self.assertAlmostEqual(A.parse_ts("2026-11-28T12:00:00.000Z"), 1795867200.0, places=3)
        self.assertAlmostEqual(A.parse_ts("2026-11-28T20:00:00+08:00"), 1795867200.0, places=3)
        for bad in (None, 3, "", "yesterday", "1970-01-01T00:00:00Z"):
            self.assertIsNone(A.parse_ts(bad))
        self.assertEqual(A.parse_delays("first=5,interval=60"), {"first_delay": 5.0, "interval": 60.0})
        self.assertEqual(A.parse_delays("first=0,interval=x,zzz=3"), {})
        self.assertEqual(A.parse_delays(None), {})

    def test_note_transcript(self):
        class S:
            chat_at = None
        s = S()
        t0 = time.time() - 40 * DAY
        A.note_transcript(s, [{"type": "user", "timestamp": iso(t0)},
                              {"type": "assistant", "timestamp": iso(t0 + 60)},
                              {"type": "assistant", "isSidechain": True, "timestamp": iso(t0 + 9 * DAY)},   # 子代理
                              {"type": "summary", "timestamp": iso(t0 + 8 * DAY)},                         # 只取标题用
                              {"type": "custom-title", "timestamp": iso(t0 + 8 * DAY)},
                              {"type": "user", "timestamp": iso(time.time() + 5 * DAY)},                   # 时钟错乱
                              {"type": "user"}, "坏的", None])
        self.assertAlmostEqual(s.chat_at, t0 + 60, delta=1)
        A.note_transcript(s, [{"type": "user", "timestamp": iso(t0 + 1)}])   # 重新附着时整份重发：只升不降
        self.assertAlmostEqual(s.chat_at, t0 + 60, delta=1)
        A.note_transcript(s, [{"type": "attachment", "attachment": {"type": "queued_command"}, "timestamp": iso(t0 + 2 * DAY)}])
        self.assertAlmostEqual(s.chat_at, t0 + 2 * DAY, delta=1)

    def test_merge_history(self):
        res = {"sessions": [{"claude_session_id": "a", "title": "A", "mtime": 9}, {"claude_session_id": "b", "mtime": 8}]}
        arch = [{"claude_session_id": "b", "target": "server", "archived_at": 100, "last_active": 8},
                {"claude_session_id": "c", "target": "server", "title": "老的", "cwd": "/w", "archived_at": 100, "last_active": 2},
                {"claude_session_id": "d", "target": "server", "title": "更老", "cwd": "/w", "archived_at": 100, "last_active": 1},
                {"claude_session_id": "e", "target": "local", "archived_at": 100, "last_active": 5},
                {"claude_session_id": "f", "target": "server", "archived_at": 100, "last_active": 3},
                {"claude_session_id": "g", "target": "server", "archived_at": 100, "last_active": 3, "has_chat": False}]
        out = A.merge_history(res, arch, False, frozenset({"f"}))
        ids = [(x["claude_session_id"], bool(x.get("archived"))) for x in out["sessions"]]
        self.assertEqual(ids, [("a", False), ("b", True), ("c", True), ("d", True)])   # f 又在侧栏里了、g 没有对话：不补
        self.assertEqual(out["sessions"][2]["mtime"], 2)
        self.assertIsNone(out["sessions"][2]["size"])
        loc = A.merge_history({"sessions": []}, arch, True)
        self.assertEqual([x["claude_session_id"] for x in loc["sessions"]], ["e"])
        self.assertIs(A.merge_history(res, [], False), res)


class TestArchive(ArchBase):
    def test_running_session_killed_without_keys(self):
        m = self.mgr()
        sid = self.project(m, title="很久没动的项目会话")
        keep = self.project(m, title="聊天区", project=False, resume=UUID_B)   # 另一个 claude 会话
        self.chat(m, sid)
        sub = m.subscribe()
        n = len(self.rem.log)
        ar = self.arch(m)
        done = ar.run_once(now=self.later())
        self.assertEqual([r["sid"] for r in done], [sid])
        self.assertNotIn(sid, self.rem.tuis)                       # tmux 会话已结束
        self.assertIn(keep, self.rem.tuis)                         # 聊天区的不动
        self.assertIn(("kill", {"sid": sid}), [(op, {"sid": p.get("sid")}) for op, p in self.rem.log[n:] if op == "kill"])
        self.assertEqual(self.no_keys_since(n), [])                # 一个键都没发（红线）
        self.assertEqual([x["sid"] for x in m.list_sessions()], [keep])
        evs = [e for e in drain(sub) if e["sid"] == sid]
        rm = [e for e in evs if e["kind"] == "app" and e["data"]["type"] == "removed"]
        self.assertEqual(len(rm), 1)
        self.assertEqual(rm[0]["data"]["archived"]["days"], 30)
        self.assertEqual(done[0]["claude_session_id"], UUID1)
        self.assertEqual(done[0]["target"], "server")
        self.assertEqual(ar.public()["last"]["count"], 1)
        # 归档记录写盘（0600），新的实例能读到
        p = pathlib.Path(self.tmp) / "archived.json"
        self.assertEqual(p.stat().st_mode & 0o777, 0o600)
        d = json.loads(p.read_text())
        self.assertEqual([x["claude_session_id"] for x in d["items"]], [UUID1])
        self.assertEqual(self.arch(m).public()["last"]["count"], 1)
        # 不复活：迟到的 agent 事件、exited、直接 emit 都不再发布
        old = m._sessions.get(sid)
        self.assertIsNone(old)
        m._on_link_event("12345", {"ev": "exited", "sid": sid, "exit_status": 0})
        m._on_link_event("12345", {"ev": "transcript", "sid": sid, "session_id": UUID1, "reset": True, "entries": []})
        self.assertEqual([e for e in drain(sub) if e["sid"] == sid], [])
        self.assertEqual([e for e in m.events_since(0) if e["sid"] == sid], [])
        sub.close()
        # 历史：已归档的条目标出来；不在列表里的补上
        h = ar.merge_history({"sessions": []}, False)
        self.assertEqual([(x["claude_session_id"], x["archived"], x["title"]) for x in h["sessions"]],
                         [(UUID1, True, "很久没动的项目会话")])
        self.assertEqual(ar.merge_history({"sessions": []}, True)["sessions"], [])

    def test_local_session(self):
        m = self.mgr()
        sid = self.project(m, jobid="local", cwd="~/proj")
        self.chat(m, sid)
        n = len(self.rem.log)
        done = self.arch(m).run_once(now=self.later())
        self.assertEqual([(r["sid"], r["target"]) for r in done], [(sid, "local")])
        self.assertEqual(self.no_keys_since(n), [])
        self.assertIn("kill", [op for op, _ in self.rem.log[n:]])
        self.assertEqual(m.list_sessions(), [])
        h = self.arch(m).merge_history({"sessions": []}, True)
        self.assertEqual([x["claude_session_id"] for x in h["sessions"]], [UUID1])

    def test_no_conversation_not_added_to_history(self):
        m = self.mgr()
        sid = self.project(m)                       # 从头读过 transcript，一条对话都没有
        ar = self.arch(m)
        done = ar.run_once(now=self.later())
        self.assertEqual([(r["sid"], r["has_chat"]) for r in done], [(sid, False)])
        self.assertEqual(ar.merge_history({"sessions": []}, False)["sessions"], [])

    def test_exited_and_job_ended_removed_directly(self):
        m = self.mgr()
        a = self.project(m)
        m.close(a)
        self.assertEqual(m.get_meta(a)["state"], "exited")
        n = len(self.rem.log)
        done = self.arch(m).run_once(now=self.later())
        self.assertEqual([r["sid"] for r in done], [a])
        self.assertEqual([op for op, _ in self.rem.log[n:] if op in ("kill", "keys", "paste", "capture")], [])
        # 连接断开、作业已结束（squeue 查不到）：只在本地标记后移走，不向作业发请求
        b = self.project(m)
        self.rem.tuis.clear()
        self.rem.links[-1].set_state("down", "srun: error: job expired")
        self.assertTrue(wait_until(lambda: m.get_meta(b)["link"] == "down"))
        self.rem.job_state = True
        n = len(self.rem.log)
        done = self.arch(m).run_once(now=self.later())
        self.assertEqual([r["sid"] for r in done], [b])
        self.assertEqual(self.rem.log[n:], [])
        self.assertEqual(m.list_sessions(), [])

    def test_link_down_job_alive_skipped(self):
        m = self.mgr()
        sid = self.project(m)
        self.rem.links[0].set_state("down", "ssh: timeout")
        self.assertTrue(wait_until(lambda: m.get_meta(sid)["link"] == "down"))
        self.rem.job_state = False
        self.assertEqual(self.arch(m).run_once(now=self.later()), [])
        self.assertIn(sid, [x["sid"] for x in m.list_sessions()])
        self.assertNotIn("kill", [op for op, _ in self.rem.log])

    def test_local_link_down_skipped(self):
        m = self.mgr()
        sid = self.project(m, jobid="local")
        self.rem.links[0].set_state("down", "agent 退出")
        self.assertTrue(wait_until(lambda: m.get_meta(sid)["link"] == "down"))
        self.assertEqual(self.arch(m).run_once(now=self.later()), [])
        self.assertIn(sid, [x["sid"] for x in m.list_sessions()])

    def _refresh(self, m, sid):
        self.rem.links[-1]._emit_all()
        self.rem.links[-1].sync()

    def test_not_archived_cases(self):
        m = self.mgr()
        ar = self.arch(m)
        busy = self.project(m, title="忙")
        dlg = self.project(m, title="对话框")
        typed = self.project(m, title="输入框有字")
        chat = self.project(m, title="聊天", project=False)
        sub = self.project(m, title="子代理")
        op = self.project(m, title="操作中")
        locked = self.project(m, title="操作锁")
        self.tui(busy).busy = True
        self.tui(dlg).view, self.tui(dlg).sel = "perm", 0
        self._refresh(m, busy)
        self.assertTrue(wait_until(lambda: m.get_meta(busy)["state"] == "busy"))
        self.assertTrue(wait_until(lambda: m.get_meta(dlg)["state"] == "waiting"))
        self.tui(typed).input = "写了一半还没发"     # 缓存的画面还是空的：要在操作锁里现抓一帧才看得到
        m._on_link_event("12345", {"ev": "transcript", "sid": sub, "session_id": UUID1, "reset": False, "entries": [
            {"type": "assistant", "uuid": "a-agent", "timestamp": iso(time.time() - 40 * DAY), "message": {
                "role": "assistant", "content": [{"type": "tool_use", "id": "toolu_1", "name": "Agent",
                                                  "input": {"description": "查资料", "prompt": "x"}}]}}]})
        m._on_link_event("12345", {"ev": "subagent", "sid": sub, "agent_id": "ag1",
                                   "meta": {"agentType": "general-purpose", "description": "查资料"},
                                   "entries": [{"type": "user", "uuid": "su1", "message": {"role": "user", "content": "x"}}],
                                   "reset": True})
        self.assertTrue(wait_until(lambda: m.get_meta(sub)["subagents"]["running"] == 1), m.get_meta(sub)["subagents"])
        m._sessions[op].op = {"state": "running", "id": 1}
        m._sessions[locked].oplock.acquire()
        n = len(self.rem.log)
        try:
            self.assertEqual(ar.run_once(now=self.later()), [])
        finally:
            m._sessions[locked].oplock.release()
        self.assertEqual(sorted(x["sid"] for x in m.list_sessions()), sorted([busy, dlg, typed, chat, sub, op, locked]))
        self.assertEqual(self.no_keys_since(n), [])
        self.assertNotIn("kill", [o for o, _ in self.rem.log[n:]])
        self.assertIn("capture", [o for o, p in self.rem.log[n:] if p.get("sid") == typed])   # 现抓一帧核对
        self.assertEqual(self.tui(typed).input, "写了一半还没发")
        # 原因（短码）
        now = self.later()
        self.assertEqual(A.blocker(m._sessions[busy], now, 30), "busy")
        self.assertEqual(A.blocker(m._sessions[dlg], now, 30), "dialog")
        self.assertEqual(A.blocker(m._sessions[chat], now, 30), "chat")
        self.assertEqual(A.blocker(m._sessions[sub], now, 30), "subagents")
        self.assertEqual(A.blocker(m._sessions[op], now, 30), "op")
        # 只剩「操作锁」那个可以归档了（锁已放开）；其余照旧
        m._sessions[op].op = None
        done = ar.run_once(now=now)
        self.assertEqual(sorted(r["sid"] for r in done), sorted([locked, op]))

    def test_recent_activity_and_setting_off(self):
        m = self.mgr()
        sid = self.project(m)
        ar = self.arch(m)
        self.assertEqual(ar.run_once(now=time.time() + 29 * DAY), [])          # 天数未到
        self.cfg["auto_archive_days"] = 0
        self.assertEqual(ar.run_once(now=time.time() + 400 * DAY), [])         # 设置关闭
        self.cfg["auto_archive_days"] = 60
        self.assertEqual(ar.run_once(now=time.time() + 45 * DAY), [])          # 改成 60 天
        # 用户操作（发消息）刷新最近活动：从那一刻起重新计时
        self.cfg["auto_archive_days"] = 30
        s = m._sessions[sid]
        s.created_at -= 40 * DAY
        s.touched_at = s.chat_at = None
        self.assertIsNone(A.blocker(s, time.time(), 30))
        m.send_message(sid, "还在用")
        self.assertEqual(A.blocker(s, time.time(), 30), "recent")
        self.assertGreater(s.touched_at, time.time() - 60)
        self.assertEqual(ar.run_once(now=time.time() + 10 * DAY), [])
        # 假 claude 会回复「还在用」：等它回完（机器忙时回复慢，忙着的会话本来就不归档）
        # 还要等输入框清空：消息粘贴后、提交前会话也是 idle（输入框里还留着「还在用」时归档被 input 挡住，偶发失败）
        self.assertTrue(wait_until(lambda: m.get_meta(sid)["state"] == "idle" and not m.get_meta(sid).get("busy")
                                   and not ((s.screen_state or {}).get("input") or {}).get("text"), timeout=15))
        self.assertEqual(len(ar.run_once(now=time.time() + 31 * DAY)), 1)

    def test_transcript_time_not_refreshed_by_reattach(self):
        """chat_at 用条目自己的时间：app 重启后重新附着、transcript 整份重发，不会把很久以前的对话当成刚聊过。"""
        m1 = self.mgr()
        sid = self.project(m1)
        old = time.time() - 40 * DAY
        t = self.tui(sid)
        t.transcript[:] = [{"type": "user", "uuid": "u0", "timestamp": iso(old), "message": {"role": "user", "content": "hi"}},
                           {"type": "assistant", "uuid": "a0", "timestamp": iso(old + 30), "message": {"role": "assistant", "content": []}}]
        s = m1._sessions[sid]
        s.created_at = old - 60
        s.touched_at = old
        m1.flush()
        m1.shutdown()
        rec = json.loads((pathlib.Path(self.tmp) / "sessions.json").read_text())["sessions"][0]
        self.assertAlmostEqual(rec["activity"]["touched_at"], old, delta=1)
        m2 = self.mgr()
        self.assertTrue(wait_until(lambda: m2.get_meta(sid)["state"] == "idle"))
        s2 = m2._sessions[sid]
        self.assertTrue(wait_until(lambda: s2.chat_at is not None))
        self.assertAlmostEqual(s2.chat_at, old + 30, delta=2)
        self.assertGreater(s2.last_activity, time.time() - 60)             # last_activity 被重发刷新了（所以不用它）
        self.assertAlmostEqual(A.last_active(s2), old + 30, delta=2)
        n = len(self.rem.log)
        done = self.arch(m2).run_once()                                    # 真实时钟：已经 40 天
        self.assertEqual([r["sid"] for r in done], [sid])
        self.assertEqual(self.no_keys_since(n), [])

    def test_old_record_falls_back_to_last_activity(self):
        """升级前的 sessions.json 没有 activity：用 last_activity（上界）兜底，刚聊过、已退出的会话不会被误归档。"""
        m1 = self.mgr()
        sid = self.project(m1)
        m1.close(sid)
        m1.flush()
        m1.shutdown()
        p = pathlib.Path(self.tmp) / "sessions.json"
        d = json.loads(p.read_text())
        rec = d["sessions"][0]
        rec.pop("activity")
        rec["meta"]["created_at"] = time.time() - 90 * DAY
        rec["meta"]["last_activity"] = time.time() - 2 * DAY
        p.write_text(json.dumps(d))
        m2 = self.mgr()
        ar = self.arch(m2)
        self.assertEqual(ar.run_once(), [])
        self.assertEqual(len(ar.run_once(now=time.time() + 29 * DAY)), 1)

    def test_restart_counts_as_activity(self):
        m = self.mgr()
        sid = self.project(m)
        self.converse(m, sid)
        s = m._sessions[sid]
        s.created_at -= 50 * DAY
        s.touched_at = s.chat_at = None
        m.restart(sid)
        self.assertTrue(wait_until(lambda: m.get_meta(sid)["state"] == "idle"))
        self.assertEqual(A.blocker(s, time.time(), 30), "recent")

    def test_thread_runs_after_first_delay(self):
        m = self.mgr()
        sid = self.project(m)
        s = m._sessions[sid]
        s.created_at -= 40 * DAY
        s.touched_at = s.chat_at = None
        ar = self.arch(m, first_delay=1.0, interval=3600)
        ar.start()
        self.addCleanup(ar.stop)
        time.sleep(0.3)
        self.assertIn(sid, [x["sid"] for x in m.list_sessions()])         # 不在启动瞬间动手
        self.assertTrue(wait_until(lambda: not m.list_sessions(), 5))

    def test_concurrent_user_op_wins(self):
        """归档在操作锁里再核对一次：用户恰好在检查之后发了消息 / 打开了对话框 → 这次不动。"""
        m = self.mgr()
        sid = self.project(m)
        ar = self.arch(m)
        s = m._sessions[sid]
        orig = m._fresh

        def fresh(sess):
            self.tui(sid).view, self.tui(sid).sel = "perm", 0   # 恰在此时弹出权限框
            return orig(sess)
        m._fresh = fresh
        n = len(self.rem.log)
        self.assertEqual(ar.run_once(now=self.later()), [])
        self.assertIn(sid, [x["sid"] for x in m.list_sessions()])
        self.assertIsNone(s.archived)
        self.assertNotIn("kill", [o for o, _ in self.rem.log[n:]])


class TestPublic(ArchBase):
    def test_public_and_resumed_again(self):
        m = self.mgr()
        ar = self.arch(m)
        self.assertEqual(ar.public(), {"days": 30, "last": None})
        sid = self.project(m)
        ar.run_once(now=self.later())
        pub = ar.public()
        self.assertEqual((pub["days"], pub["last"]["count"]), (30, 1))
        ar.clock = lambda: time.time() + 40 * DAY                          # 3 天以后不再提示
        self.assertIsNone(ar.public()["last"])
        # 同一个 claude 会话又从历史续接了：历史里不再标「已归档」
        b = self.start(m, resume=UUID1, project=True)
        self.assertNotEqual(b, sid)
        self.assertEqual(ar.merge_history({"sessions": [{"claude_session_id": UUID1}]}, False)["sessions"],
                         [{"claude_session_id": UUID1}])


class _StubArchiver:
    def __init__(self):
        self.calls = []

    def public(self):
        return {"days": 30, "last": {"id": 1, "at": time.time(), "count": 2, "days": 30}}

    def merge_history(self, res, local):
        self.calls.append(local)
        return dict(res, sessions=res["sessions"] + [{"claude_session_id": "x", "archived": True}])


class TestServerHooks(SrvBase):
    def test_bootstrap_and_history(self):
        st, js, _, _ = self.req("GET", "/api/bootstrap")
        self.assertEqual(st, 200)
        self.assertNotIn("auto_archive", js)                              # 没有 archiver：与以前相同
        st, js, _, _ = self.req("GET", "/api/history")
        self.assertEqual([x["claude_session_id"] for x in js["sessions"]], [SRV_UUID])
        self.srv.archiver = ar = _StubArchiver()
        st, js, _, _ = self.req("GET", "/api/bootstrap")
        self.assertEqual(js["auto_archive"]["last"]["count"], 2)
        st, js, _, _ = self.req("GET", "/api/history")
        self.assertEqual((st, [x["claude_session_id"] for x in js["sessions"]]), (200, [SRV_UUID, "x"]))
        self.assertEqual(ar.calls, [False])


if __name__ == "__main__":
    unittest.main()
