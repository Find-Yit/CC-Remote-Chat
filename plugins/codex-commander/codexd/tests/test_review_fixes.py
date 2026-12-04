"""代码审查发现的问题的回归测试：真驱动 + 假 app-server，经 codexctl 操作。
前 5 个（R1–R5）由审查的复现脚本改写成断言：修复前全部失败，修复后通过。其余对应审查的次要问题。"""
import json
import os
import signal
import sys
import time
import unittest

TESTS = os.path.dirname(os.path.realpath(__file__))
sys.path.insert(0, TESTS)
from test_driver import DriverBase, DONE, C, ROOT  # noqa: E402

HANG = [{"op": "hang"}]
MYJOB = os.environ.get("SLURM_JOB_ID", "1")


def ask(blocking=True, timeout=60):
    return {"op": "tool", "tool": "ask_commander", "timeout": timeout,
            "args": {"blocking": blocking, "questions": [{"question": "阈值？"}]}}


class RBase(DriverBase):
    def start_hang(self, name, turns, job="999001", **script):
        td, fd, wd = self.task(name, turns, **script)
        self.env["SLURM_JOB_ID"] = job
        self.start(td, fd, wd)
        st = self.wait_state(td, lambda s: s.get("status") == "running" and s.get("turn_id"), 20)
        return td, fd, wd, st

    def terminal(self, td, timeout=20):
        return self.wait_state(td, lambda s: s.get("status") in C.TERMINAL_STATUSES and s.get("exit_code") is not None,
                               timeout, "终止态")

    def launch_modes(self, td):
        return [json.loads(x)["mode"] for x in open(os.path.join(td, "run", "launches.jsonl"))]

    def ctl_left(self, td):
        d = os.path.join(td, "run", "ctl")
        return sorted(x for x in os.listdir(d) if x != "done")

    def kill9(self, st):
        os.kill(st["driver_pid"], signal.SIGKILL)
        end = time.time() + 10
        while time.time() < end and C.proc_state(st["appserver_pid"]) not in (None, "Z"):
            time.sleep(0.1)


class TR1JobEndSignal(RBase):
    """R1（严重）：interactive 作业到期时 Slurm 对整个 cgroup 发 SIGTERM——不能当成指挥者停止。"""

    def test_r1_sigterm_is_lost_then_autoresume_in_new_job(self):
        td, fd, wd, st = self.start_hang("r1", [HANG, [DONE]])
        os.kill(st["appserver_pid"], signal.SIGTERM)
        os.kill(st["driver_pid"], signal.SIGTERM)
        st2 = self.terminal(td)
        self.assertEqual(st2["status"], "lost", self.dump(td))
        self.assertEqual(st2["exit_code"], 143)
        self.assertTrue(st2["lost"]["pending"])
        self.assertEqual(st2["lost"]["signal"], "SIGTERM")
        self.assertEqual(st2["lost"]["prev_status"], "running")
        self.assertNotIn("stopped", open(os.path.join(td, "run", "events.log")).read().split())
        self.assertNotIn("S1", open(os.path.join(td, "decisions.md")).read() if os.path.exists(
            os.path.join(td, "decisions.md")) else "")
        r = self.ctl(td, fd, "ps")
        self.assertIn("失联", r.stdout)
        # 新的 interactive 作业里跑 wait：旧作业 999001 已结束 → 按策略自动续接，任务做完后唤醒（done）
        self.env["SLURM_JOB_ID"] = "999002"
        r = self.ctl(td, fd, "wait", "--any", "--timeout", "30", check=False)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr + self.dump(td))
        self.assertIn("done", r.stdout)
        st3 = self.done(td)
        self.assertEqual(self.launch_modes(td), ["start", "auto_resume"])
        self.assertEqual(st3["round"], 2)
        self.assertEqual(st3["thread_id"], st["thread_id"])
        self.assertIn("自动续接", self.turn_texts(fd)[1])
        self.assertNotIn("lost", [e["type"] for e in self.wakes(td)])

    def test_r1_sigterm_while_job_alive_wakes_lost(self):
        # 作业还在（例如有人手动 kill 驱动）：结束窗口过后唤醒主会话，不自动续接
        self.env.update(FAKE_SQUEUE_ALIVE="999005", CODEXD_SIGNAL_SETTLE="1")
        td, fd, wd, st = self.start_hang("r1c", [HANG, [DONE]], job="999005")
        os.kill(st["driver_pid"], signal.SIGTERM)
        st2 = self.terminal(td)
        self.assertEqual((st2["status"], st2["exit_code"]), ("lost", 143))
        r = self.ctl(td, fd, "wait", "--any", "--timeout", "15", check=False)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("驱动失联", r.stdout)
        self.assertIn("仍在运行", r.stdout)
        st3 = self.state(td)
        self.assertEqual(st3["status"], "lost")
        self.assertFalse(st3["lost"]["pending"])
        self.assertEqual(self.launch_modes(td), ["start"])
        # 指挥者决定不再续接：stop 把 lost 标为 stopped，不投放 stop 文件
        r = self.ctl(td, fd, "stop", "r1c", "不续了")
        self.assertIn("stopped", r.stdout)
        self.assertEqual(self.state(td)["status"], "stopped")
        self.assertEqual(self.ctl_left(td), [])

    def test_r1_sigterm_with_pending_stop_is_commander_stop(self):
        # codexctl stop 超时后强杀前一定先投放 ctl/stop：此时收到 SIGTERM 仍按指挥者停止处理
        td, fd, wd, st = self.start_hang("r1s", [HANG, [DONE]])
        os.kill(st["driver_pid"], signal.SIGSTOP)
        with open(os.path.join(td, "run", "ctl", "stop"), "w") as f:
            f.write("指挥者要停\n")
        os.kill(st["driver_pid"], signal.SIGTERM)
        os.kill(st["driver_pid"], signal.SIGCONT)
        st2 = self.terminal(td)
        self.assertEqual((st2["status"], st2["exit_code"]), ("stopped", 130), self.dump(td))
        self.assertIn("指挥者要停", st2["current"])
        self.assertEqual(self.ctl_left(td), [])

    def test_r1b_sigkill_still_autoresumes(self):
        td, fd, wd, st = self.start_hang("r1b", [HANG, [DONE]])
        self.kill9(st)
        self.env["SLURM_JOB_ID"] = "999002"
        r = self.ctl(td, fd, "wait", "--any", "--timeout", "30", check=False)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.done(td)
        self.assertEqual(self.launch_modes(td), ["start", "auto_resume"])


class TR2R3StaleCtl(RBase):
    def test_r2_stop_on_dead_driver_leaves_no_stop_then_resume_finishes(self):
        td, fd, wd, st = self.start_hang("r2", [HANG, [{"op": "sleep", "sec": 1}, DONE]], job=MYJOB)
        self.kill9(st)
        r = self.ctl(td, fd, "stop", "r2", "清理崩溃任务")
        self.assertIn("状态已标为 stopped", r.stdout)
        self.assertEqual(self.ctl_left(td), [], "驱动已死时不应留下 ctl/stop")
        r = self.ctl(td, fd, "resume", "r2", "继续做")
        self.assertIn("已续接", r.stdout)
        st2 = self.done(td)
        self.assertEqual(st2["round"], 2)

    def test_r2_leftover_stop_archived_on_resume(self):
        # 旧版本/别的节点留下的 ctl/stop：resume 前作废归档，并告诉指挥者
        td, fd, wd, st = self.start_hang("r2b", [HANG, [{"op": "sleep", "sec": 1}, DONE]], job=MYJOB)
        self.kill9(st)
        with open(os.path.join(td, "run", "ctl", "stop"), "w") as f:
            f.write("很早以前的停止\n")
        r = self.ctl(td, fd, "resume", "r2b", "继续做")
        self.assertIn("作废残留的停止请求", r.stdout)
        self.done(td)
        self.assertTrue(any(x.startswith("stale-") and x.endswith("-stop")
                            for x in os.listdir(os.path.join(td, "run", "ctl", "done"))))

    def test_r2_driver_discards_stop_older_than_itself(self):
        # 不经 codexctl 直接起驱动时的兜底：早于驱动进程启动的 stop 作废
        td, fd, wd = self.task("r2c", [[DONE]])
        os.makedirs(os.path.join(td, "run", "ctl"))
        p = os.path.join(td, "run", "ctl", "stop")
        with open(p, "w") as f:
            f.write("旧的\n")
        os.utime(p, (time.time() - 60, time.time() - 60))
        r = self.run_direct(td, fd, wd)
        self.assertEqual(r.returncode, 0, r.stderr + self.dump(td))
        self.assertEqual(self.state(td)["status"], "done")
        self.assertIn("作废残留的 stop", open(os.path.join(td, "run", "events.log")).read())

    def test_r3_interrupt_on_dead_driver_refused_and_leftover_archived(self):
        td, fd, wd, st = self.start_hang("r3", [HANG, [{"op": "sleep", "sec": 1}, DONE]], job=MYJOB)
        self.kill9(st)
        r = self.ctl(td, fd, "interrupt", "r3", "旧的打断", check=False)
        self.assertEqual(r.returncode, 3, r.stdout + r.stderr)
        self.assertEqual(self.ctl_left(td), [])
        with open(os.path.join(td, "run", "ctl", "interrupt"), "w") as f:
            f.write("别处留下的打断\n")
        r = self.ctl(td, fd, "resume", "r3", "继续做")
        self.assertIn("作废残留的打断请求", r.stdout)
        st2 = self.done(td)
        self.assertEqual(len(self.methods(fd, "turn/interrupt")), 0)
        self.assertEqual(st2["round"], 2)


class TR4ForceAnswer(RBase):
    def test_r4_force_answer_delivered_as_correction(self):
        td, fd, wd = self.task("r4", [[ask(), {"op": "wait_steer", "count": 1, "timeout": 15}, DONE]])
        self.start(td, fd, wd)
        self.wait_state(td, lambda s: s.get("status") == "waiting_answer", 20)
        self.ctl(td, fd, "answer", "r4", "Q1", "0.5")
        self.wait_state(td, lambda s: "Q1" in (s.get("delivered_answers") or []), 10)
        r = self.ctl(td, fd, "answer", "r4", "Q1", "改成 0.9", "--force")
        self.assertIn("指挥者更正 Q1", r.stdout)
        st = self.done(td)
        steers = ["".join(x.get("text", "") for x in p.get("input") or []) for p in self.methods(fd, "turn/steer")]
        self.assertEqual(len(steers), 1, steers)
        self.assertIn("[指挥者更正 Q1]", steers[0])
        self.assertIn("改成 0.9", steers[0])
        dec = open(os.path.join(td, "decisions.md")).read()
        self.assertIn("改答", dec)
        self.assertEqual(st["delivered_answer_ids"]["Q1"], "D2")
        self.assertIn("改答更正 Q1 已送达", open(os.path.join(td, "run", "events.log")).read())

    def test_r4_force_answer_after_done_delivered_on_resume(self):
        td, fd, wd = self.task("r4b", [[ask(blocking=False), {"op": "sleep", "sec": 1.5}, DONE], [DONE]])
        self.start(td, fd, wd)
        self.wait_state(td, lambda s: "Q1" in (s.get("pending_questions") or []), 20)
        self.ctl(td, fd, "answer", "r4b", "Q1", "用 A")
        self.done(td)
        r = self.ctl(td, fd, "answer", "r4b", "Q1", "改用 B", "--force")
        self.assertIn("codexctl resume", r.stdout)
        self.ctl(td, fd, "resume", "r4b")
        self.done(td)
        last = self.turn_texts(fd)[-1]
        self.assertIn("[指挥者更正 Q1]", last)
        self.assertIn("改用 B", last)


class TR5StaleReport(RBase):
    def test_r5_not_reported_after_resume_uses_this_round_only(self):
        td, fd, wd = self.task("r5", [
            [{"op": "msg", "text": "第一轮最终消息", "phase": "final_answer"}, DONE],
            [{"op": "msg", "text": "第二轮做了新的事", "phase": "final_answer"}],
            [{"op": "msg", "text": "第三轮还是没报", "phase": "final_answer"}]])
        self.start(td, fd, wd)
        self.done(td)
        self.ctl(td, fd, "resume", "r5", "再改一下")
        st = self.terminal(td, 30)
        self.assertEqual((st["status"], st["outcome"], st["round"]), ("done", "not_reported", 3))
        body = open(os.path.join(td, "run", "codex_report.r3.md")).read()
        self.assertIn("第三轮", body)
        self.assertNotIn("第一轮最终消息", body)
        ev = [e for e in self.events(td) if e["type"] == "done"]
        self.assertTrue(ev[-1]["summary"].startswith("NOT_REPORTED"), ev[-1]["summary"])
        self.assertEqual(st["files_modified"], [])


class TMinor(RBase):
    hold = "0.02"

    def test_waiting_answer_autoresume_does_not_open_turn(self):
        # 次要 6：失联前在等阻塞提问的回答 → 自动续接后直接回到等回答，不开"从断点继续"的新轮
        td, fd, wd = self.task("q6", [[ask(timeout=5)], [DONE]])
        self.env["SLURM_JOB_ID"] = "999001"
        self.start(td, fd, wd)
        st = self.wait_state(td, lambda s: s.get("status") == "waiting_answer" and not s.get("turn_id"), 20)
        r = self.ctl(td, fd, "wait", "--any", "--timeout", "5")   # 先把提问事件取走
        self.assertIn("Q1", r.stdout)
        n_turns = len(self.turn_texts(fd))
        self.kill9(st)
        self.env["SLURM_JOB_ID"] = "999002"
        r = self.ctl(td, fd, "wait", "--any", "--timeout", "4", check=False)
        self.assertEqual(r.returncode, 124, r.stdout)
        self.assertEqual(self.launch_modes(td), ["start", "auto_resume"])
        st2 = self.wait_state(td, lambda s: s.get("status") == "waiting_answer" and s.get("driver_pid"), 10)
        self.assertEqual(len(self.turn_texts(fd)), n_turns)
        self.ctl(td, fd, "answer", "q6", "Q1", "0.3")
        self.done(td)
        self.assertIn("[指挥者答复 Q1] 0.3", self.turn_texts(fd)[-1])

    def test_usage_limit_autoresume_capped_and_not_counted(self):
        # 次要 7/8：额度用完不计入连续失败；同一个恢复时间最多自动续接 2 次，之后唤醒一次
        with open(os.path.join(self.home, "policy.toml"), "a") as f:
            f.write('[usage_limit]\non_usage_limit = "wait_reset"\n')
        msg = "You’ve hit your usage limit. Visit the usage page or try again at Dec 3rd, 2020 1:00 AM."
        fail = [{"op": "fail", "info": "usageLimitExceeded", "message": msg}]
        td, fd, wd = self.task("q8", [fail, fail, fail, [DONE]])
        self.env["CODEXD_USAGE_RESUME_DELAY"] = "0"
        self.start(td, fd, wd)
        st = self.terminal(td)
        self.assertEqual((st["status"], st["consecutive_failures"]), ("failed", 0))
        outs = []
        for _ in range(4):
            r = self.ctl(td, fd, "wait", "--any", "--timeout", "25", check=False)
            outs.append(r.stdout)
            if r.returncode != 0 or "不再自动续接" in r.stdout:
                break
        # 唤醒只有两次：第一次额度用完；同一恢复时间自动续接 2 次仍失败后的"不再自动续接"
        self.assertEqual(len(outs), 2, outs)
        self.assertIn("Codex 额度用完", outs[0])
        self.assertIn("不再自动续接", outs[1])
        self.assertEqual(self.launch_modes(td), ["start", "auto_resume", "auto_resume"])
        r = self.ctl(td, fd, "wait", "--any", "--timeout", "3", check=False)
        self.assertEqual(r.returncode, 124, r.stdout)
        self.assertEqual(self.launch_modes(td), ["start", "auto_resume", "auto_resume"])
        self.assertEqual(self.state(td)["consecutive_failures"], 0)

    def test_stop_preempts_steer_backlog(self):
        # 次要 9：积压的插话和 stop 同时在收件箱里时先处理 stop
        td, fd, wd, st = self.start_hang("q9", [HANG, [DONE]], job=MYJOB)
        pid = st["driver_pid"]
        os.kill(pid, signal.SIGSTOP)
        ctl = os.path.join(td, "run", "ctl")
        for n, body in (("steer-20261203T000000_000001.md", "插话一"), ("steer-20261203T000000_000002.md", "插话二"),
                        ("stop", "停\n")):
            with open(os.path.join(ctl, n), "w") as f:
                f.write(body)
        os.kill(pid, signal.SIGCONT)
        st2 = self.terminal(td)
        self.assertEqual(st2["status"], "stopped")
        self.assertEqual(self.methods(fd, "turn/steer"), [])

    def test_start_force_obsoletes_old_questions(self):
        # 次要 16：start --force 开的新会话不继承旧会话未答的阻塞提问
        td, fd, wd = self.task("q16", [[ask(timeout=5)], [DONE]])
        self.start(td, fd, wd)
        self.wait_state(td, lambda s: s.get("status") == "waiting_answer" and not s.get("turn_id"), 20)
        self.ctl(td, fd, "stop", "q16", "重开")
        self.ctl(td, fd, "start", td, "--workdir", wd, "--force")
        st = self.done(td)
        self.assertEqual(st["pending_questions"], [])
        q = json.load(open(os.path.join(td, "run", "questions", "Q1.json")))
        self.assertTrue(q["obsolete"])
        self.assertNotIn("Q1", self.turn_texts(fd)[-1])
        r = self.ctl(td, fd, "answer", "q16", "Q1", "晚到的答案", check=False)
        self.assertEqual(r.returncode, 3)

    def test_slurm_unknown_forever_pings_codex(self):
        # 次要 15：squeue 一直"无法判断"时不能永远等下去
        with open(os.path.join(self.home, "policy.toml"), "a") as f:
            pass
        bad = os.path.join(self.tmp, "bad_squeue.sh")
        with open(bad, "w") as f:
            f.write("#!/bin/bash\necho 'slurm_load_jobs error: Socket timed out' >&2; exit 1\n")
        os.chmod(bad, 0o755)
        td, fd, wd = self.task("q15", [[{"op": "tool", "tool": "wait_for_job", "args": {
            "kind": "slurm", "id": "424242", "log_path": "x.log"}}], [DONE]])
        self.env["CODEXD_SQUEUE"] = bad
        with open(os.path.join(self.home, "policy.toml"), "w") as f:
            f.write("[driver]\nslurm_poll_sec = 0.1\nheartbeat_sec = 1\n")
        self.start(td, fd, wd)
        self.done(td, timeout=40)
        self.assertIn("无法判断", self.turn_texts(fd)[-1])


class TUnit(unittest.TestCase):
    """不起进程的小单元测试。"""

    def test_answer_steer_failure_not_retried_every_tick(self):
        # 次要 10：答复插话失败后本轮不再每 0.5 秒重试
        import tempfile
        import shutil
        sys.path.insert(0, ROOT)
        import codex_drive as D
        tmp = tempfile.mkdtemp(prefix="codexd_unit_")
        try:
            os.environ["CODEXD_HOME"] = os.path.join(tmp, "home")
            td = os.path.join(tmp, "t")
            for sub in ("questions", "answers"):
                os.makedirs(os.path.join(td, "run", sub))
            C.atomic_write_json(os.path.join(td, "run", "questions", "Q1.json"), {"id": "Q1", "question": "?"})
            C.atomic_write_json(os.path.join(td, "run", "answers", "Q1.json"), {"id": "Q1", "answer": "a", "decision_id": "D1"})
            d = D.Driver(D.parse_args([td]))
            d.st = {"task_id": "t", "round": 1}
            d.policy = C.load_policy()
            d.turn_id = "turn-x"
            calls = []
            d.steer = lambda parts, what: calls.append(parts) or False
            for _ in range(5):
                d.check_answers()
            self.assertEqual(len(calls), 1)
            d.turn_gen += 1          # 下一轮：可以再试
            d.check_answers()
            self.assertEqual(len(calls), 2)
            # 版本比较：送达 D1 后改答为 D2 → 作为更正再送
            d.turn_id = None
            d.mark_delivered([("Q1", {"decision_id": "D1", "answer": "a"})])
            self.assertEqual(d.undelivered_answers(), [])
            C.atomic_write_json(os.path.join(td, "run", "answers", "Q1.json"),
                                {"id": "Q1", "answer": "b", "decision_id": "D2", "corrects": "D1"})
            items = d.undelivered_answers()
            self.assertEqual([(q, c) for q, _, c in items], [("Q1", True)])
            self.assertIn("[指挥者更正 Q1]", d.answer_texts(items)[0])
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def test_usage_suggestion_generic(self):
        # 通用版：额度用完的建议里没有备用通道
        sys.path.insert(0, ROOT)
        import codexctl as X
        src = open(os.path.join(ROOT, "codexctl.py"), encoding="utf-8").read()
        self.assertNotIn("--profile", src)
        s = X.event_suggestion({"type": "usage_limit", "task_id": "T"}, {"usage_limit": {"on_usage_limit": "wait_reset"}})
        self.assertIn("自动续接", s)
        s = X.event_suggestion({"type": "usage_limit", "task_id": "T"}, {"usage_limit": {"on_usage_limit": "notify"}})
        self.assertIn("codexctl resume T", s)
        self.assertNotIn("--profile", s)

    def test_prctl_resolved_before_fork(self):
        # 次要 12：preexec 里不再 import/dlopen
        sys.path.insert(0, ROOT)
        import codex_drive as D
        import inspect
        if sys.platform.startswith("linux"):
            self.assertIsNotNone(D._PRCTL)
        else:   # macOS 没有 prctl：不设 preexec，靠 app-server 在 stdin 关闭后退出
            self.assertIsNone(D._PRCTL)
        self.assertNotIn("import", inspect.getsource(D._pdeathsig))


if __name__ == "__main__":
    unittest.main(verbosity=2)
