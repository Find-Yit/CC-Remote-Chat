"""codexctl 自动化测试（用假驱动 fake_drive.py，不跑真 Codex）。运行：~/slurm_jobs/codexd/tests/run_tests.sh"""
import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import unittest

TESTS = os.path.dirname(os.path.realpath(__file__))
ROOT = os.path.dirname(TESTS)
CTL = os.path.join(ROOT, "codexctl")
sys.path.insert(0, ROOT)
import common as C  # noqa: E402


class Base(unittest.TestCase):
    policy_extra = ""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="codexd_test_")
        self.home = os.path.join(self.tmp, "home")
        os.makedirs(self.home)
        self.wd = os.path.join(self.tmp, "wd")   # 默认工作目录（codexctl 的 cwd）：不能包含 CODEXD_HOME
        os.makedirs(self.wd)
        self.env = dict(os.environ, CODEXD_HOME=self.home, CODEXD_DRIVER=os.path.join(TESTS, "fake_drive.py"),
                        CODEXD_START_CHECK="0.3", CODEXD_POLL_INTERVAL="0.2", CODEXD_SUPERVISE_INTERVAL="0.5",
                        CODEXD_STOP_GRACE="2", CODEXD_KILL_WAIT="2", CODEXD_SQUEUE=os.path.join(TESTS, "fake_squeue.sh"),
                        CODEXD_USAGE_RESUME_DELAY="0")   # 线上默认恢复时间过后再等 60 秒才自动续接
        self.env.pop("CLAUDE_CODE_SESSION_ID", None)   # 在 Claude Code 里跑测试时不把真实会话 id 记进临时登记表
        os.environ["CODEXD_HOME"] = self.home
        with open(os.path.join(self.home, "policy.toml"), "w") as f:
            f.write(C.DEFAULT_POLICY_TOML + self.policy_extra)
        self.pids = []

    def tearDown(self):
        for td in getattr(self, "tds", []):
            for p in self.all_pids(td):
                try:
                    os.killpg(p, signal.SIGKILL)
                except OSError:
                    pass
        shutil.rmtree(self.tmp, ignore_errors=True)

    def all_pids(self, td):
        out = []
        p = os.path.join(td, "run", "launches.jsonl")
        if os.path.exists(p):
            for line in open(p):
                out.append(json.loads(line)["pid"])
        return out

    def task(self, name, script, task_md="# 任务\n做点事。\n"):
        td = os.path.join(self.tmp, "tasks", name)
        os.makedirs(td)
        with open(os.path.join(td, "task.md"), "w") as f:
            f.write(task_md)
        with open(os.path.join(td, "fake_script.json"), "w") as f:
            json.dump(script, f, ensure_ascii=False)
        self.tds = getattr(self, "tds", []) + [td]
        return td

    def ctl(self, *args, ok=True, timeout=60):
        r = subprocess.run([CTL, *args], capture_output=True, text=True, env=self.env, cwd=self.wd, timeout=timeout)
        if ok is True and r.returncode != 0:
            self.fail(f"codexctl {args} rc={r.returncode}\nstdout={r.stdout}\nstderr={r.stderr}")
        return r

    def state(self, td):
        return json.load(open(os.path.join(td, "run", "state.json")))

    def until(self, pred, timeout=15, msg="条件"):
        t_end = time.time() + timeout
        while time.time() < t_end:
            try:
                if pred():
                    return
            except (OSError, ValueError, KeyError):
                pass
            time.sleep(0.1)
        self.fail(f"等待超时：{msg}")

    def received(self, td):
        p = os.path.join(td, "run", "fake_received.log")
        return open(p, encoding="utf-8").read() if os.path.exists(p) else ""


class TestStartPsShow(Base):
    def test_start_errors_and_registry(self):
        r = self.ctl("start", os.path.join(self.tmp, "nope"), ok=False)
        self.assertEqual(r.returncode, 2)
        self.assertIn("不存在", r.stderr)
        empty = os.path.join(self.tmp, "tasks", "empty")
        os.makedirs(empty)
        r = self.ctl("start", empty, ok=False)
        self.assertIn("task.md", r.stderr)

        td = self.task("T1", {"start": [{"op": "hang"}]})
        r = self.ctl("start", td, "--model", "m1", "--effort", "low", "--sandbox", "workspace-write",
                     "--approval", "on-request", "--workdir", self.wd)
        self.assertIn("已启动", r.stdout)
        reg = [json.loads(x) for x in open(os.path.join(self.home, "registry.jsonl"))]
        self.assertEqual(reg[0]["task_dir"], os.path.realpath(td))
        self.until(lambda: self.state(td)["status"] == "running", msg="假驱动 running")
        args = json.loads(open(os.path.join(td, "run", "fake_args.jsonl")).readline())
        self.assertEqual(args["argv"][args["argv"].index("--sandbox") + 1], "workspace-write")
        self.assertEqual(args["argv"][args["argv"].index("--approval") + 1], "on-request")
        self.assertIsNone(args["env_task"])        # 驱动本身不带 CODEXD_TASK_DIR（只给 app-server）
        self.assertIsNone(args["omp"])             # 默认不加 OMP/MKL 线程数
        self.assertEqual(args["pgid"], args["pid"])   # 自成会话 / 进程组
        st = self.state(td)
        self.assertEqual((st["sandbox"], st["approval_policy"]), ("workspace-write", "on-request"))
        dj = json.load(open(os.path.join(td, "run", "driver.json")))
        self.assertEqual(dj["pid"], args["pid"])
        # 重复启动被拒绝
        r = self.ctl("start", td, ok=False)
        self.assertEqual(r.returncode, 3)
        self.assertIn("仍在运行", r.stderr)
        # ps / show
        r = self.ctl("ps")
        self.assertIn("T1", r.stdout)
        self.assertIn("running", r.stdout)
        self.assertIn("m1/low", r.stdout)
        self.assertNotIn("@", r.stdout.splitlines()[1])
        r = self.ctl("show", "T1")
        self.assertIn("存活", r.stdout)
        self.assertLessEqual(len(r.stdout.splitlines()), 60)
        self.ctl("stop", "T1", "测试结束")

    def test_concurrency_limit(self):
        with open(os.path.join(self.home, "policy.toml"), "a") as f:
            f.write("")
        txt = open(os.path.join(self.home, "policy.toml")).read().replace("max_running = 4", "max_running = 1")
        open(os.path.join(self.home, "policy.toml"), "w").write(txt)
        a = self.task("A", {"start": [{"op": "hang"}]})
        b = self.task("B", {"start": [{"op": "hang"}]})
        self.ctl("start", a)
        r = self.ctl("start", b, ok=False)
        self.assertEqual(r.returncode, 3)
        self.assertIn("上限 1", r.stderr)
        self.ctl("stop", a)
        self.ctl("start", b)
        self.ctl("stop", b)

    def test_corrupt_and_missing(self):
        td = self.task("T2", {"start": [{"op": "done"}]})
        self.ctl("start", td)
        self.until(lambda: self.state(td)["status"] == "done")
        open(os.path.join(td, "run", "state.json"), "w").write("{broken")
        r = self.ctl("show", td, ok=False)
        self.assertEqual(r.returncode, 2)
        self.assertIn("已损坏", r.stderr)
        r = self.ctl("ps", "--all")
        self.assertIn("state损坏", r.stdout)
        for cmd in (["answer", "T2", "Q1", "x"], ["resume", "T2"], ["handoff", "T2"]):
            r = self.ctl(*cmd, ok=False)
            self.assertNotEqual(r.returncode, 0)
            self.assertNotIn("Traceback", r.stderr)
        r = self.ctl("steer", "nosuch", "hi", ok=False)
        self.assertIn("找不到任务", r.stderr)
        self.assertNotIn("Traceback", r.stderr)


class TestAnswerSteer(Base):
    def test_question_answer_roundtrip(self):
        td = self.task("Q", {"start": [
            {"op": "progress", "step": "s1", "note": "读数据"},
            {"op": "ask", "id": "Q1", "question": "验证集用 seed 0 还是旧划分？", "options": ["A: seed 0", "B: 旧划分"],
             "recommend": "B", "why": "可比", "impact": "影响主表"},
            {"op": "ask", "id": "Q2", "question": "学习率？", "options": ["A: 1e-3", "B: 1e-4"], "recommend": None},
            {"op": "done", "summary": "完成三件事"}]})
        self.ctl("start", td)
        r = self.ctl("wait", "--timeout", "15")   # 进度事件不返回，只在提问上返回
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("有阻塞提问待答", r.stdout)
        self.assertIn("Q1", r.stdout)
        self.assertLessEqual(len(r.stdout.splitlines()), 15)
        r = self.ctl("show", "Q")
        self.assertIn("验证集用 seed 0", r.stdout)
        self.assertIn("推荐：B", r.stdout)
        r = self.ctl("answer", "Q", "Q9", "x", ok=False)
        self.assertIn("没有问题 Q9", r.stderr)
        self.ctl("answer", "Q", "Q1", "沿用旧划分 splits/v2")
        self.until(lambda: "answer Q1 沿用旧划分" in self.received(td), msg="假驱动拿到答案")
        r = self.ctl("answer", "Q", "Q1", "again", ok=False)
        self.assertEqual(r.returncode, 3)
        r = self.ctl("wait", "Q", "--timeout", "15")
        self.assertIn("Q2", r.stdout)
        ansf = os.path.join(self.tmp, "ans.txt")
        open(ansf, "w").write("用 1e-4\n第二行")
        self.ctl("answer", "Q", "2", "@" + ansf, "--by", "用户")
        r = self.ctl("wait", "--timeout", "15")
        self.assertIn("本轮完成", r.stdout)
        dec = open(os.path.join(td, "decisions.md"), encoding="utf-8").read().splitlines()
        self.assertTrue(dec[0].startswith("D1 [第1轮 提问] 问：Q1 验证集用 seed 0"), dec[0])
        self.assertIn("答：沿用旧划分 splits/v2 决定人：Claude", dec[0])
        self.assertTrue(dec[1].startswith("U1 [第1轮 用户回答] 问：Q2"), dec[1])   # --by 用户 记 U 条目（§17.7）
        self.assertIn("决定人：用户", dec[1])
        a2 = json.load(open(os.path.join(td, "run", "answers", "Q2.json")))
        self.assertEqual(a2["answer"], "用 1e-4\n第二行")
        self.assertEqual(a2["decision_id"], "U1")
        # 事件都已读：再等应超时
        r = self.ctl("wait", "--timeout", "1.5", ok=False)
        self.assertEqual(r.returncode, 124)

    def test_steer_queue_interrupt(self):
        td = self.task("S", {"start": [{"op": "wait_ctl", "count": 3, "timeout": 20}, {"op": "done"}]})
        self.ctl("start", td)
        self.ctl("steer", "S", "先别跑全量")
        mf = os.path.join(self.tmp, "m.md")
        open(mf, "w").write("本轮结束后检查日志")
        self.ctl("queue", "S", "@" + mf)
        self.ctl("interrupt", "S", "方向不对")
        self.until(lambda: self.state(td)["status"] == "done", msg="假驱动处理完 3 个控制文件")
        got = self.received(td)
        self.assertIn("steer 先别跑全量", got)
        self.assertIn("queue 本轮结束后检查日志", got)
        self.assertIn("interrupt 方向不对", got)
        done = os.listdir(os.path.join(td, "run", "ctl", "done"))
        self.assertEqual(len(done), 3)
        self.assertEqual([x for x in os.listdir(os.path.join(td, "run", "ctl")) if x != "done"], [])
        r = self.ctl("steer", "S", "", ok=False)
        self.assertIn("为空", r.stderr)


class TestStop(Base):
    def test_graceful_stop(self):
        td = self.task("G", {"start": [{"op": "hang"}]})
        self.ctl("start", td)
        self.until(lambda: self.state(td)["status"] == "running")
        r = self.ctl("stop", "G", "改方向")
        self.assertIn("自行退出", r.stdout)
        self.assertEqual(self.state(td)["status"], "stopped")
        self.assertIn("stop 改方向", self.received(td))
        self.assertIn("S1 [中断", open(os.path.join(td, "decisions.md"), encoding="utf-8").read())
        r = self.ctl("stop", "G")
        self.assertIn("不做改动", r.stdout)

    def test_forced_stop_kills_group(self):
        td = self.task("F", {"start": [{"op": "hang"}], "ignore_stop": True, "spawn_child": True})
        self.ctl("start", td)
        self.until(lambda: os.path.exists(os.path.join(td, "run", "fake_child.pid")))
        child = int(open(os.path.join(td, "run", "fake_child.pid")).read())
        pid = json.load(open(os.path.join(td, "run", "driver.json")))["pid"]
        t0 = time.time()
        r = self.ctl("stop", "F", "不响应")
        self.assertGreaterEqual(time.time() - t0, 2)
        self.assertIn("强制结束", r.stdout)
        self.assertIsNone(C.proc_starttime(pid) if C.proc_state(pid) != "Z" else None)
        self.until(lambda: C.proc_state(child) in (None, "Z"), 5, "子进程被整组结束")
        self.assertEqual(self.state(td)["status"], "stopped")


class TestLostAndCircuit(Base):
    def test_lost_after_kill9(self):
        td = self.task("L", {"start": [{"op": "hang"}]})
        self.ctl("start", td)
        self.until(lambda: self.state(td)["status"] == "running")
        pid = self.state(td)["driver_pid"]
        r = self.ctl("ps")
        self.assertNotIn("失联", r.stdout.splitlines()[1])
        os.kill(pid, signal.SIGKILL)
        time.sleep(0.3)
        r = self.ctl("ps")
        self.assertIn("失联!", r.stdout)
        r = self.ctl("wait", "--timeout", "10")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("驱动崩溃", r.stdout)       # 同一作业内被杀 = 崩溃，不自动续接
        self.assertEqual(self.state(td)["status"], "lost")
        # 人工续接
        with open(os.path.join(td, "fake_script.json"), "w") as f:
            json.dump({"resume": [{"op": "done", "summary": "续接完成"}]}, f)
        self.ctl("resume", "L", "继续")
        self.until(lambda: self.state(td)["status"] == "done")
        last = json.loads(open(os.path.join(td, "run", "fake_args.jsonl")).read().splitlines()[-1])
        self.assertIn("--resume", last["argv"])
        self.assertEqual(last["argv"][last["argv"].index("--prompt") + 1], "继续")

    def test_lost_migration_auto_resume(self):
        td = self.task("M", {"start": [{"op": "set", "fields": {"driver_slurm_job": "99999"}}, {"op": "hang"}],
                             "resume": [{"op": "hang"}]})
        self.ctl("start", td)
        self.until(lambda: self.state(td).get("driver_slurm_job") == "99999")
        pid = self.state(td)["driver_pid"]
        os.kill(pid, signal.SIGKILL)
        r = self.ctl("wait", "--timeout", "3", ok=False)
        self.assertEqual(r.returncode, 124, r.stdout)  # 自动续接，不唤醒
        self.until(lambda: self.state(td)["status"] == "running" and self.state(td)["driver_pid"] != pid)
        st = self.state(td)
        self.assertEqual(st["auto_resume_count"], 1)
        self.assertIn("已结束", open(os.path.join(td, "run", "events.log"), encoding="utf-8").read())
        self.ctl("stop", "M")

    def test_circuit_breaker(self):
        td = self.task("B", {"start": [{"op": "circuit", "n": 3}], "resume": [{"op": "done"}]})
        self.ctl("start", td)
        self.until(lambda: self.state(td)["status"] == "failed")
        r = self.ctl("ps")
        self.assertIn("熔断(3连败)", r.stdout)
        r = self.ctl("show", "B")
        self.assertIn("circuit_open", r.stdout)
        r = self.ctl("wait", "--timeout", "10")
        self.assertIn("连续失败熔断", r.stdout)
        self.ctl("resume", "B")      # 人工放行
        self.until(lambda: self.state(td)["status"] == "done")
        self.assertEqual(self.state(td)["consecutive_failures"], 0)


class TestWaitFilter(Base):
    def test_progress_ignored_and_per_task_cursor(self):
        a = self.task("WA", {"start": [{"op": "progress", "note": "p1"}, {"op": "progress", "note": "p2"}, {"op": "hang"}]})
        b = self.task("WB", {"start": [{"op": "done", "summary": "B 完成"}]})
        self.ctl("start", a)
        self.until(lambda: "p2" in open(os.path.join(a, "run", "progress.log")).read())
        r = self.ctl("wait", "--timeout", "1.5", ok=False)
        self.assertEqual(r.returncode, 124)        # 只有进度事件，不返回
        self.ctl("start", b)
        self.until(lambda: self.state(b)["status"] == "done")
        r = self.ctl("wait", "WA", "--timeout", "1.5", ok=False)
        self.assertEqual(r.returncode, 124)        # 只等 WA，不消费 WB 的事件
        r = self.ctl("wait", "--any", "--timeout", "5")
        self.assertIn("WB", r.stdout)
        self.assertIn("本轮完成", r.stdout)
        r = self.ctl("wait", "--timeout", "1", ok=False)
        self.assertEqual(r.returncode, 124)
        cur = json.load(open(os.path.join(self.home, "wait.cursor")))
        evs = C.read_events(0)
        self.assertEqual(cur["seq"], max(e["seq"] for e in evs))
        self.ctl("stop", a)


class TestUsageLimit(Base):
    def test_wait_reset_auto_resume(self):
        td = self.task("U", {"start": [{"op": "usage_limit", "reset_in_sec": 2}], "resume": [{"op": "done"}]})
        self.ctl("start", td)
        self.until(lambda: self.state(td)["status"] == "failed")
        r = self.ctl("resume", "U", ok=False)
        self.assertEqual(r.returncode, 3)
        self.assertIn("才恢复", r.stderr)
        r = self.ctl("wait", "--timeout", "10")
        self.assertIn("Codex 额度用完", r.stdout)
        self.assertIn("自动续接", r.stdout)
        r = self.ctl("wait", "--timeout", "8")      # 恢复时间到后自动续接 → 完成
        self.assertIn("本轮完成", r.stdout, r.stdout + r.stderr)
        last = json.loads(open(os.path.join(td, "run", "fake_args.jsonl")).read().splitlines()[-1])
        self.assertIn("--resume", last["argv"])

    def test_handoff_policy_removed(self):
        """通用版没有备用通道：on_usage_limit 只接受 notify / wait_reset。"""
        txt = open(os.path.join(self.home, "policy.toml")).read().replace(
            'on_usage_limit = "wait_reset"', 'on_usage_limit = "handoff:other"')
        open(os.path.join(self.home, "policy.toml"), "w").write(txt)
        td = self.task("H", {"start": [{"op": "hang"}]})
        r = self.ctl("start", td, ok=False)
        self.assertEqual(r.returncode, 2)
        self.assertIn("notify / wait_reset", r.stderr)
        r = self.ctl("handoff", "H", "--profile", "x", ok=False)
        self.assertEqual(r.returncode, 2)


class TestHandoff(Base):
    def test_handoff_package_size(self):
        big_task = "# 任务卡\n" + "\n".join(f"第 {i} 节：要求说明" * 3 for i in range(200))
        td = self.task("HO", {"start": [{"op": "write_raw", "n_msgs": 30, "n_fail": 20, "msg_len": 200}] +
                              [{"op": "progress", "note": f"步骤 {i} " + "进度" * 30} for i in range(120)] +
                              [{"op": "circuit", "n": 3}]}, task_md=big_task)
        with open(os.path.join(td, "decisions.md"), "w") as f:
            for i in range(300):
                f.write(f"D{i + 1} [第1轮 提问] 问：问题 {i} " + "细节" * 40 + " 答：沿用 决定人：Claude\n")
        self.ctl("start", td)
        self.until(lambda: self.state(td)["status"] == "failed", 30)
        open(os.path.join(td, "run", "codex_report.r1.md"), "w").write("# 第1轮汇报\n" + "结论很长。" * 3000)
        r = self.ctl("handoff", "HO", "--no-start")
        hp = os.path.join(td, "run", "handoff.r2.md")
        self.assertTrue(os.path.exists(hp), r.stdout)
        txt = open(hp, encoding="utf-8").read()
        tok = C.estimate_tokens(txt)
        self.assertLessEqual(tok, 15000)
        self.assertGreater(tok, 8000)
        for must in ("## 1. task.md 全文", "第 0 节", "## 2. decisions.md", "D300", "## 3. 最近一轮 Codex 汇报",
                     "## 4. progress.log", "步骤 119", "第 29 条消息", "python train.py --bad 19", "## 完整历史",
                     "handoff.r*.md"):
            self.assertIn(must, txt, must)
        self.assertNotIn("`ls`", txt)       # 成功的命令不进失败摘要
        # 真正启动新会话
        with open(os.path.join(td, "fake_script.json"), "w") as f:
            json.dump({"start": [{"op": "done"}]}, f)
        r = self.ctl("handoff", "HO")
        self.assertIn("handoff.r3.md", r.stdout)
        self.until(lambda: self.state(td)["status"] == "done")
        st = self.state(td)
        self.assertNotIn("profile", st)
        self.assertNotIn("to_profile", st["handoff_history"][-1])
        self.assertEqual(st["round"], 2)       # 轮次接着上一会话编号


class TestPolicyParse(unittest.TestCase):
    def test_mini_toml_matches_tomllib(self):
        try:
            import tomllib
        except ImportError:
            self.skipTest("无 tomllib")
        self.assertEqual(C._mini_toml(C.DEFAULT_POLICY_TOML), tomllib.loads(C.DEFAULT_POLICY_TOML))


if __name__ == "__main__":
    unittest.main(verbosity=2)
