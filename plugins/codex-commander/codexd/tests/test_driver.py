"""codex_drive.py 集成测试：真驱动 + 假 app-server（fake_appserver.py 回放剧本），经 codexctl 操作。
运行：tests/run_tests.sh（与其它测试一起跑；HOME / CODEXD_HOME / CODEX_HOME 都是临时目录）。"""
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
DRIVE = os.path.join(ROOT, "codex_drive.py")
sys.path.insert(0, ROOT)
import common as C  # noqa: E402

FAST_POLICY = """
[retry]
max_retries = 3
backoff_minutes = [0.01, 0.01, 0.01]
[circuit]
max_consecutive_failures = 3
[driver]
ask_hold_minutes = %(hold)s
ask_hold_max_samples = 3
heartbeat_sec = 1
job_poll_sec = 0.2
slurm_poll_sec = 0.5
"""

DONE = {"op": "tool", "tool": "report_done", "args": {"outcome": "succeeded", "summary": "做了事。发现正常。没剩下。",
                                                      "files_modified": ["a.txt"]}}


def alive(pid):
    st = C.proc_state(pid)
    return st is not None and st != "Z"


class DriverBase(unittest.TestCase):
    hold = "0.5"

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="codexd_drv_")
        self.home = os.path.join(self.tmp, "home")
        self.codex_home = os.path.join(self.tmp, "codex_home")   # 假的 CODEX_HOME：驱动绝不能往里写东西
        os.makedirs(self.home)
        os.makedirs(self.codex_home)
        with open(os.path.join(self.home, "policy.toml"), "w") as f:
            f.write(FAST_POLICY % {"hold": self.hold})
        self.env = C.clean_env(extra=dict(
            CODEXD_HOME=self.home, CODEXD_CODEX_BIN=os.path.join(TESTS, "fake_appserver.py"),
            CODEX_HOME=self.codex_home, CODEXD_START_CHECK="0.5", CODEXD_POLL_INTERVAL="0.2",
            CODEXD_SUPERVISE_INTERVAL="0.5", CODEXD_STOP_GRACE="20", CODEXD_KILL_WAIT="2",
            CODEXD_SQUEUE=os.path.join(TESTS, "fake_squeue.sh")))
        for k in ("CODEXD_DRIVER", "CODEX_SQLITE_HOME", "CODEXD_FS_TYPE", "CODEXD_SLURM", "OMP_NUM_THREADS"):
            self.env.pop(k, None)
        os.environ["CODEXD_HOME"] = self.home
        self.tasks = []

    def tearDown(self):
        for td, fd in self.tasks:
            pids = []
            for p in (os.path.join(td, "run", "launches.jsonl"), os.path.join(fd, "launches.jsonl")):
                if os.path.exists(p):
                    pids += [json.loads(x)["pid"] for x in open(p)]
            for pid in pids:
                try:
                    if os.getpgid(pid) == pid:
                        os.killpg(pid, signal.SIGKILL)
                except OSError:
                    pass
        shutil.rmtree(self.tmp, ignore_errors=True)

    # ---------------------------------------------------------------- 工具
    def task(self, name, turns, **script):
        td = os.path.join(self.tmp, "tasks", name)
        fd = os.path.join(self.tmp, "fake", name)
        wd = os.path.join(self.tmp, "wd", name)
        for d in (td, fd, wd):
            os.makedirs(d)
        with open(os.path.join(td, "task.md"), "w") as f:
            f.write("# 任务\n测试。\n")
        script["turns"] = turns
        with open(os.path.join(fd, "script.json"), "w") as f:
            json.dump(script, f, ensure_ascii=False)
        self.tasks.append((td, fd))
        return td, fd, wd

    def ctl(self, td, fd, *args, check=True, timeout=90):
        env = dict(self.env, CODEXD_FAKE_DIR=fd)
        r = subprocess.run([CTL] + list(args), capture_output=True, text=True, env=env, timeout=timeout, cwd=self.tmp)
        if check and r.returncode != 0:
            self.fail(f"codexctl {args} rc={r.returncode}\n{r.stdout}\n{r.stderr}\n" + self.dump(td))
        return r

    def start(self, td, fd, wd, *extra):
        return self.ctl(td, fd, "start", td, "--workdir", wd, *extra)

    def run_direct(self, td, fd, wd, *extra, timeout=60):
        env = dict(self.env, CODEXD_FAKE_DIR=fd)
        return subprocess.run([sys.executable, DRIVE, td, "--workdir", wd] + list(extra), env=env, capture_output=True,
                              text=True, timeout=timeout)

    def server_launches(self, fd):
        """假 app-server 的启动记录。"""
        p = os.path.join(fd, "launches.jsonl")
        return [json.loads(l) for l in open(p)]

    def state(self, td):
        return C.read_state(td, missing_ok=True) or {}

    def wait_state(self, td, pred, timeout=30, what=""):
        end = time.time() + timeout
        st = {}
        while time.time() < end:
            try:
                st = self.state(td)
            except C.CtlError:
                st = {}
            if pred(st):
                return st
            time.sleep(0.1)
        self.fail(f"等待状态超时 {what}: {json.dumps({k: st.get(k) for k in ('status', 'round', 'current', 'error')}, ensure_ascii=False)}\n"
                  + self.dump(td))

    def dump(self, td):
        out = []
        for n in ("events.log", "driver.log"):
            p = os.path.join(td, "run", n)
            if os.path.exists(p):
                out.append(f"--- {n}\n" + "\n".join(C.tail_lines(p, 25)))
        return "\n".join(out)

    def received(self, fd):
        p = os.path.join(fd, "received.jsonl")
        return [json.loads(x) for x in open(p)] if os.path.exists(p) else []

    def methods(self, fd, m):
        return [r["params"] for r in self.received(fd) if r.get("method") == m]

    def turn_texts(self, fd):
        return ["".join(x.get("text", "") for x in p.get("input") or []) for p in self.methods(fd, "turn/start")]

    def tool_results(self, fd, tool=None):
        return [r for r in self.received(fd) if "tool_result" in r and (tool is None or r["tool_result"] == tool)]

    def events(self, td=None):
        evs = C.read_events(0)
        return [e for e in evs if td is None or e.get("task_dir") == os.path.realpath(td)]

    def wakes(self, td):
        return [e for e in self.events(td) if e.get("wake", e["type"] in C.WAKE_TYPES) and e["type"] in C.WAKE_TYPES]

    def done(self, td, timeout=30, outcome="succeeded"):
        st = self.wait_state(td, lambda s: s.get("status") in C.TERMINAL_STATUSES and s.get("exit_code") is not None,
                             timeout, "终止态")
        self.assertEqual(st["status"], "done", self.dump(td))
        self.assertEqual(st.get("outcome"), outcome)
        self.assertEqual(st.get("exit_code"), 0)
        return st

    def assert_procs_gone(self, td, fd):
        time.sleep(0.5)
        for p in (os.path.join(td, "run", "launches.jsonl"), os.path.join(fd, "launches.jsonl")):
            if os.path.exists(p):
                for x in open(p):
                    pid = json.loads(x)["pid"]
                    self.assertFalse(alive(pid), f"进程 {pid} 还活着 ({p})")


class T01Normal(DriverBase):
    def test_normal_completion(self):
        td, fd, wd = self.task("normal", [[
            {"op": "msg", "text": "开始干活"},
            {"op": "tool", "tool": "report_progress", "args": {"step": "1", "note": "步骤一完成 acc=0.9"}},
            {"op": "tool", "tool": "report_progress", "sub": True, "args": {"step": "1b", "note": "子代理进度"}},
            {"op": "cmd", "command": "echo hi > a.txt", "shell": True},
            {"op": "cmd", "command": "false", "shell": True},
            {"op": "msg", "text": "全部完成：FINAL_MARK_123", "phase": "final_answer"}, DONE]])
        self.start(td, fd, wd, "--model", "fake-luna", "--effort", "low")
        st = self.done(td)
        self.assertEqual(st["round"], 1)
        self.assertEqual(st["files_modified"], ["a.txt"])
        self.assertEqual(st["summary"], "做了事。发现正常。没剩下。")
        self.assertEqual(st["tokens"]["context_window"], 258400)
        for k in ("driver_host", "heartbeat_at", "workdir", "codex_home", "thread_id"):
            self.assertTrue(st.get(k), k)
        if sys.platform == "darwin":
            self.assertTrue(st.get("driver_boot_id"))
        self.assertIsNone(st.get("sqlite_home"))   # 本地盘：用 Codex 默认状态库
        self.assertEqual(st["workdir"], os.path.realpath(wd))
        rep = open(os.path.join(td, "run", "codex_report.r1.md")).read()
        self.assertIn("FINAL_MARK_123", rep)
        prog = open(os.path.join(td, "run", "progress.log")).read()
        self.assertIn("步骤一完成", prog)
        self.assertIn("子代理", prog)
        self.assertTrue(os.path.exists(os.path.join(wd, "a.txt")))
        # 握手与 thread/start 参数
        init = self.methods(fd, "initialize")[0]
        self.assertTrue(init["capabilities"]["experimentalApi"])
        self.assertIn("item/agentMessage/delta", init["capabilities"]["optOutNotificationMethods"])
        self.assertEqual(init["clientInfo"]["name"], "codexd")
        ts = self.methods(fd, "thread/start")[0]
        self.assertNotIn("sandbox", ts)          # 沙箱与审批沿用用户自己的 Codex 配置
        self.assertNotIn("approvalPolicy", ts)
        self.assertEqual(ts["cwd"], os.path.realpath(wd))
        self.assertEqual(ts["model"], "fake-luna")
        self.assertEqual(ts["config"]["model_reasoning_effort"], "low")
        self.assertEqual(sorted(t["name"] for t in ts["dynamicTools"]),
                         ["ask_commander", "report_done", "report_progress", "wait_for_job"])
        self.assertIn("normal", ts["developerInstructions"])
        self.assertIn("codexd-detach", ts["developerInstructions"])
        self.assertNotIn("{task_dir}", ts["developerInstructions"])
        tst = self.methods(fd, "turn/start")[0]
        self.assertNotIn("summary", tst)          # 不覆盖用户的推理摘要设置
        self.assertNotIn("sandboxPolicy", tst)
        self.assertNotIn("approvalPolicy", tst)
        self.assertIn("当前轮次 r1", tst["additionalContext"]["codexd_round"]["value"])
        self.assertIn("report 参数", tst["additionalContext"]["codexd_round"]["value"])
        self.assertLessEqual(len(tst["additionalContext"]["codexd_round"]["value"].encode()), 4000)
        self.assertIn("task.md", self.turn_texts(fd)[0])
        # 事件：只有 1 个唤醒事件 done；进度不进全局队列
        wk = self.wakes(td)
        self.assertEqual([e["type"] for e in wk], ["done"])
        self.assertFalse([e for e in self.events(td) if e["type"] == "progress"])
        r = self.ctl(td, fd, "wait", "normal", "--timeout", "10")
        self.assertIn("本轮完成", r.stdout)
        # 交接包能从 raw/ 取到真实的 Codex 消息和失败命令
        r = self.ctl(td, fd, "handoff", td, "--no-start", "--reason", "测试")
        pk = open(os.path.join(td, "run", "handoff.r2.md")).read()
        self.assertIn("FINAL_MARK_123", pk)
        self.assertIn("开始干活", pk)
        self.assertIn("false", pk)
        self.assert_procs_gone(td, fd)
        # 默认状态库：不设 CODEX_SQLITE_HOME，没有模板、没有每任务目录；app-server 参数只有 thread_unload_delay_secs
        la = self.server_launches(fd)[0]
        self.assertIsNone(la["sqlite"])
        self.assertEqual(la["argv"], ["app-server", "-c", "thread_unload_delay_secs=0"])
        self.assertEqual(la["codex_home"], self.codex_home)
        self.assertFalse(os.path.exists(os.path.join(self.home, "sqlite_template")))
        self.assertFalse(os.path.exists(os.path.join(self.home, "homes")))
        self.assertEqual(os.listdir(self.codex_home), [])   # 绝不读写 CODEX_HOME


class T02BlockingAnswered(DriverBase):
    hold = "1"

    def test_blocking_answer_within_hold(self):
        td, fd, wd = self.task("blk", [[
            {"op": "tool", "tool": "ask_commander", "timeout": 60, "args": {"blocking": True, "questions": [
                {"question": "用哪种颜色？", "options": ["红", "蓝"], "recommend": "蓝", "why": "好看", "impact": "小"}]}},
            DONE]])
        self.start(td, fd, wd)
        self.wait_state(td, lambda s: s.get("status") == "waiting_answer", 20, "waiting_answer")
        q = json.load(open(os.path.join(td, "run", "questions", "Q1.json")))
        self.assertEqual(q["recommend"], "蓝")
        self.assertTrue(q["blocking"])
        self.assertEqual(q["round"], 1)
        r = self.ctl(td, fd, "wait", "blk", "--timeout", "10")
        self.assertIn("Q1", r.stdout)
        self.ctl(td, fd, "answer", "blk", "Q1", "用蓝色", "--by", "测试")
        self.done(td)
        res = self.tool_results(fd, "ask_commander")[0]
        self.assertIn("[指挥者答复 Q1] 用蓝色", res["text"])
        self.assertEqual(len(self.methods(fd, "turn/start")), 1)
        self.assertEqual(self.state(td)["delivered_answers"], ["Q1"])


class T03BlockingTimeout(DriverBase):
    hold = "0.04"

    def test_blocking_timeout_next_round(self):
        td, fd, wd = self.task("blkto", [
            [{"op": "tool", "tool": "ask_commander", "args": {"blocking": True, "questions": [{"question": "阈值取多少？"}]}},
             {"op": "msg", "text": "好的，结束本轮等待答复"}],
            [DONE]])
        self.start(td, fd, wd)
        st = self.wait_state(td, lambda s: s.get("status") == "waiting_answer" and not s.get("turn_id")
                             and len(self.tool_results(fd)) == 1, 20, "超时后空闲等回答")
        self.assertIn("请立即结束本轮", self.tool_results(fd)[0]["text"])
        time.sleep(1)
        self.assertEqual(self.state(td)["status"], "waiting_answer")
        self.assertEqual(len(self.methods(fd, "turn/start")), 1)
        self.ctl(td, fd, "answer", "blkto", "Q1", "取 0.5")
        st = self.done(td)
        self.assertEqual(st["round"], 2)
        self.assertIn("[指挥者答复 Q1] 取 0.5", self.turn_texts(fd)[1])

    def test_hold_returns_early_when_model_keeps_sampling(self):
        self.hold = "5"
        with open(os.path.join(self.home, "policy.toml"), "w") as f:
            f.write(FAST_POLICY % {"hold": "5"})
        td, fd, wd = self.task("blksample", [
            [{"op": "tool", "tool": "ask_commander", "tokens_while_waiting": 6, "token_interval": 0.2,
              "args": {"blocking": True, "questions": [{"question": "Q?"}]}}]])
        t0 = time.time()
        self.start(td, fd, wd)
        self.wait_state(td, lambda s: len(self.tool_results(fd)) == 1, 20, "提前返回")
        self.assertLess(time.time() - t0, 15)
        self.assertIn("请立即结束本轮", self.tool_results(fd)[0]["text"])
        self.wait_state(td, lambda s: s.get("status") == "waiting_answer" and not s.get("turn_id"), 10)
        self.ctl(td, fd, "stop", "blksample", "测试结束")


class T04NonBlocking(DriverBase):
    def test_nonblocking_answer_steered(self):
        td, fd, wd = self.task("nb", [[
            {"op": "tool", "tool": "ask_commander", "args": {"blocking": False, "questions": [{"question": "文件名？"}]}},
            {"op": "wait_steer", "count": 1, "timeout": 30}, DONE]])
        self.start(td, fd, wd)
        self.wait_state(td, lambda s: os.path.exists(os.path.join(td, "run", "questions", "Q1.json"))
                        and len(self.tool_results(fd)) == 1, 20)
        self.assertIn("已记录 Q1", self.tool_results(fd)[0]["text"])
        r = self.ctl(td, fd, "wait", "nb", "--timeout", "2", check=False)
        self.assertEqual(r.returncode, 124, r.stdout)   # 非阻塞提问不唤醒
        self.assertEqual(self.state(td)["status"], "running")
        self.ctl(td, fd, "answer", "nb", "Q1", "answer_A.txt")
        self.done(td)
        steers = self.methods(fd, "turn/steer")
        self.assertTrue(any("[指挥者答复 Q1] answer_A.txt" in "".join(x["text"] for x in s["input"]) for s in steers))
        self.assertEqual(len(self.methods(fd, "turn/start")), 1)


class T05WaitForJob(DriverBase):
    def test_wait_for_job_new_round(self):
        td, fd, wd = self.task("job", [
            [{"op": "cmd", "shell": True, "save_as": "JOBPID",
              "command": f"{sys.executable} {ROOT}/codexd-detach --log job.log -- bash -c 'echo start; sleep 2; echo JOB_OK'"},
             {"op": "tool", "tool": "wait_for_job", "args": {"kind": "pid", "id": "$JOBPID", "log_path": "job.log",
                                                             "expected_minutes": 1, "done_hint": "JOB_OK"}},
             {"op": "msg", "text": "已交给驱动"}],
            [DONE]])
        self.start(td, fd, wd)
        st = self.wait_state(td, lambda s: s.get("status") == "waiting_job", 20, "waiting_job")
        self.assertEqual(st["waiting_job"]["kind"], "pid")
        self.assertIn("驱动已接管", self.tool_results(fd)[0]["text"])
        st = self.done(td, timeout=30)
        self.assertEqual(st["round"], 2)
        t2 = self.turn_texts(fd)[1]
        self.assertIn("已结束", t2)
        self.assertIn("JOB_OK", t2)
        self.assertIn("出现完成标志", t2)
        ev = [e for e in self.events(td) if e["type"] == "waiting_job"]
        self.assertTrue(ev and ev[0]["wake"] is False)
        self.assertEqual([e["type"] for e in self.wakes(td)], ["done"])


class T06SteerQueueInterrupt(DriverBase):
    def test_steer_queue_interrupt(self):
        td, fd, wd = self.task("ctl", [
            [{"op": "wait_steer", "count": 1, "timeout": 30}, {"op": "wait_file", "path": "$GO", "timeout": 30}],
            [{"op": "hang"}],
            [DONE]])
        go = os.path.join(self.tmp, "go_flag")
        with open(os.path.join(fd, "script.json")) as f:
            s = json.load(f)
        s["turns"][0][1]["path"] = go
        with open(os.path.join(fd, "script.json"), "w") as f:
            json.dump(s, f)
        self.start(td, fd, wd)
        self.wait_state(td, lambda s: s.get("status") == "running" and s.get("turn_id"), 20)
        self.ctl(td, fd, "steer", "ctl", "插话A：换成方案二")
        self.wait_state(td, lambda s: self.methods(fd, "turn/steer"), 10, "steer 送达")
        st = self.state(td)
        sp = self.methods(fd, "turn/steer")[0]
        self.assertEqual(sp["expectedTurnId"], st["turn_id"])
        self.assertIn("插话A", sp["input"][0]["text"])
        self.ctl(td, fd, "queue", "ctl", "排队B：做完再看看日志")
        time.sleep(1)
        self.assertEqual(len(self.methods(fd, "turn/start")), 1)   # 排队消息等本轮结束
        open(go, "w").close()
        self.wait_state(td, lambda s: len(self.methods(fd, "turn/start")) == 2 and s.get("turn_id"), 15, "排队消息开新一轮")
        self.assertIn("排队B", self.turn_texts(fd)[1])
        self.ctl(td, fd, "interrupt", "ctl", "方向不对")
        st = self.wait_state(td, lambda s: not s.get("turn_id") and "打断" in (s.get("current") or ""), 15, "打断后空闲")
        self.assertEqual(len(self.methods(fd, "turn/interrupt")), 1)
        self.assertEqual(st["status"], "running")
        self.ctl(td, fd, "queue", "ctl", "继续C")
        self.done(td)
        self.assertIn("继续C", self.turn_texts(fd)[2])
        self.assertEqual(sorted(os.listdir(os.path.join(td, "run", "ctl"))), ["done"])
        acks = [e for e in self.events(td) if e["type"] == "steer_ack"]
        self.assertTrue(acks and acks[0]["wake"] is False)

    def test_steer_when_idle_becomes_new_round(self):
        td, fd, wd = self.task("ctlidle", [
            [{"op": "tool", "tool": "ask_commander", "args": {"blocking": True, "questions": [{"question": "x?"}]}}],
            [DONE]])
        with open(os.path.join(self.home, "policy.toml"), "w") as f:
            f.write(FAST_POLICY % {"hold": "0.02"})
        self.start(td, fd, wd)
        self.wait_state(td, lambda s: s.get("status") == "waiting_answer" and not s.get("turn_id")
                        and self.tool_results(fd), 20)
        self.ctl(td, fd, "steer", "ctlidle", "先别管问题，直接收尾")
        self.done(td)
        self.assertIn("[指挥者插话] 先别管问题", self.turn_texts(fd)[1])


class T07StopResume(DriverBase):
    def test_stop_then_resume(self):
        td, fd, wd = self.task("stop", [[{"op": "hang"}], [DONE]])
        self.start(td, fd, wd)
        st = self.wait_state(td, lambda s: s.get("status") == "running" and s.get("turn_id"), 20)
        thread = st["thread_id"]
        t0 = time.time()
        r = self.ctl(td, fd, "stop", "stop", "测试停止")
        self.assertLess(time.time() - t0, 20, r.stdout)
        self.assertIn("自行退出", r.stdout)
        st = self.state(td)
        self.assertEqual(st["status"], "stopped")
        self.assertEqual(st["exit_code"], 130)
        self.assertEqual(len(self.methods(fd, "turn/interrupt")), 1)
        self.assert_procs_gone(td, fd)
        self.assertIn("S1", open(os.path.join(td, "decisions.md")).read())
        self.ctl(td, fd, "resume", "stop")
        st = self.done(td)
        self.assertEqual(st["thread_id"], thread)
        self.assertEqual(self.methods(fd, "thread/resume")[0]["threadId"], thread)
        self.assertEqual(st["round"], 2)
        self.assertIn("会话已续接", self.turn_texts(fd)[1])
        self.assertEqual(len(self.methods(fd, "thread/start")), 1)


class T08Errors(DriverBase):
    def test_transient_retry(self):
        td, fd, wd = self.task("retry", [[{"op": "fail", "info": "serverOverloaded", "message": "server overloaded"}], [DONE]])
        self.start(td, fd, wd)
        st = self.done(td)
        self.assertEqual(st["consecutive_failures"], 0)
        self.assertIsNone(st.get("error"))
        self.assertIn("自动重试", self.turn_texts(fd)[1])
        ev = [e for e in self.events(td) if e["type"] == "retry"]
        self.assertTrue(ev and ev[0]["wake"] is False)
        self.assertEqual([e["type"] for e in self.wakes(td)], ["done"])

    def test_concurrency_message_is_transient(self):
        td, fd, wd = self.task("conc", [[{"op": "fail", "info": None, "message": "Concurrency limit exceeded for user"}], [DONE]])
        self.start(td, fd, wd)
        self.done(td)

    def test_circuit_breaker(self):
        f = {"op": "fail", "info": {"responseStreamDisconnected": {"httpStatusCode": None}}, "message": "stream disconnected"}
        td, fd, wd = self.task("circuit", [[f], [f], [f], [DONE]])
        r = self.run_direct(td, fd, wd)
        self.assertEqual(r.returncode, 3, r.stderr)
        st = self.state(td)
        self.assertEqual(st["status"], "failed")
        self.assertEqual(st["error"]["class"], "circuit_open")
        self.assertEqual(st["consecutive_failures"], 3)
        self.assertEqual([e["type"] for e in self.wakes(td)], ["circuit_open"])
        r = self.ctl(td, fd, "show", td)
        self.assertIn("circuit_open", r.stdout)

    def test_usage_limit_exit3(self):
        msg = "You’ve hit your usage limit. Visit https://chatgpt.com/settings/usage to purchase more credits or try again at Dec 9th, 2026 2:06 PM."
        td, fd, wd = self.task("usage", [[{"op": "fail", "info": "usageLimitExceeded", "message": msg}]])
        r = self.run_direct(td, fd, wd)
        self.assertEqual(r.returncode, 3, r.stderr)
        st = self.state(td)
        self.assertEqual(st["status"], "failed")
        self.assertEqual(st["error"]["class"], "usage_limit")
        self.assertTrue(st["error"]["reset_at"].startswith("2026-12-09T14:06:00"), st["error"])
        ev = [e for e in self.wakes(td) if e["type"] == "usage_limit"]
        self.assertNotIn("profile", ev[0])
        self.assertEqual(ev[0]["reset_at"], st["error"]["reset_at"])
        # 没有备用通道：CODEX_HOME 就是用户的，不另建目录、不加 -c 覆盖
        la = self.server_launches(fd)[0]
        self.assertEqual(la["codex_home"], self.codex_home)
        self.assertEqual(la["argv"], ["app-server", "-c", "thread_unload_delay_secs=0"])
        self.assertFalse(os.path.exists(os.path.join(self.home, "homes")))

    def test_usage_limit_official_reads_ratelimits(self):
        td, fd, wd = self.task("usage2", [[{"op": "fail", "info": "usageLimitExceeded", "message": "You’ve hit your usage limit."}]],
                               ratelimits={"primary": {"usedPercent": 100, "windowDurationMins": 10080, "resetsAt": 1796796374},
                                           "secondary": None})
        r = self.run_direct(td, fd, wd)
        self.assertEqual(r.returncode, 3)
        st = self.state(td)
        self.assertEqual(C.parse_iso(st["error"]["reset_at"]).timestamp(), 1796796374)

    def test_context_window_compacts_then_retries(self):
        td, fd, wd = self.task("ctxwin", [[{"op": "fail", "info": "contextWindowExceeded", "message": "context too long"}], [DONE]])
        self.start(td, fd, wd)
        self.done(td)
        self.assertEqual(len(self.methods(fd, "thread/compact/start")), 1)
        self.assertIn("上下文超长", self.turn_texts(fd)[1])

    def test_fatal_error_fails(self):
        td, fd, wd = self.task("fatal", [[{"op": "fail", "info": "unauthorized", "message": "401 unauthorized"}]])
        r = self.run_direct(td, fd, wd)
        self.assertEqual(r.returncode, 3)
        st = self.state(td)
        self.assertEqual(st["error"]["class"], "auth")
        self.assertEqual([e["type"] for e in self.wakes(td)], ["failed"])

    def test_server_lost_restart_and_resume(self):
        td, fd, wd = self.task("lost", [[{"op": "msg", "text": "x"}, {"op": "exit", "code": 1}], [DONE]])
        self.start(td, fd, wd)
        st = self.done(td)
        self.assertEqual(len(self.server_launches(fd)), 2)
        self.assertEqual(self.methods(fd, "thread/resume")[0]["threadId"], st["thread_id"])
        self.assertIn("已重启并续接", self.turn_texts(fd)[1])

    def test_cross_provider_resume_error(self):
        td, fd, wd = self.task("xprov", [[DONE]],
                               resume_error="failed to load configuration: Cannot change this thread's model provider from `custom` to `openai` on resume.")
        r = self.run_direct(td, fd, wd)
        self.assertEqual(r.returncode, 0)
        r = self.run_direct(td, fd, wd, "--resume")
        self.assertEqual(r.returncode, 3)
        st = self.state(td)
        self.assertEqual(st["status"], "failed")
        self.assertIn("handoff", st["error"]["message"])


class T09KillResume(DriverBase):
    def test_sigkill_driver_then_resume(self):
        td, fd, wd = self.task("kill", [[{"op": "hang"}], [DONE]])
        self.start(td, fd, wd)
        st = self.wait_state(td, lambda s: s.get("status") == "running" and s.get("turn_id"), 20)
        os.kill(st["driver_pid"], signal.SIGKILL)
        srv = st["appserver_pid"]
        self.assertEqual(self.server_launches(fd)[0]["pid"], srv)
        end = time.time() + 10
        while time.time() < end and alive(srv):
            time.sleep(0.1)
        self.assertFalse(alive(srv), "驱动被 SIGKILL 后 app-server 应随之退出")
        r = self.ctl(td, fd, "ps")
        self.assertIn("失联", r.stdout)
        self.ctl(td, fd, "resume", "kill")
        st2 = self.done(td)
        self.assertEqual(st2["thread_id"], st["thread_id"])
        self.assertEqual(st2["round"], 2)
        self.assertIn("会话已续接", self.turn_texts(fd)[1])


class T10NotReported(DriverBase):
    def test_supplement_round_then_reported(self):
        td, fd, wd = self.task("norep", [[{"op": "msg", "text": "做完了", "phase": "final_answer"}], [DONE]])
        self.start(td, fd, wd)
        st = self.done(td)
        self.assertEqual(st["round"], 2)
        self.assertIn("report_done", self.turn_texts(fd)[1])

    def test_not_reported_after_supplement(self):
        td, fd, wd = self.task("norep2", [[{"op": "msg", "text": "做完了 NR_MARK", "phase": "final_answer"}],
                                          [{"op": "msg", "text": "真的做完了", "phase": "final_answer"}]])
        self.start(td, fd, wd)
        st = self.done(td, outcome="not_reported")
        self.assertEqual(st["round"], 2)
        self.assertIn("NOT_REPORTED", st["summary"])
        self.assertTrue(os.path.exists(os.path.join(td, "run", "codex_report.r2.md")))
        ev = [e for e in self.wakes(td)]
        self.assertEqual([(e["type"], e.get("outcome")) for e in ev], [("done", "not_reported")])


class T11RoundsNeverReset(DriverBase):
    def test_force_restart_keeps_round(self):
        td, fd, wd = self.task("rounds", [[DONE], [DONE]])
        self.start(td, fd, wd)
        self.done(td)
        self.start(td, fd, wd, "--force", "--prompt", "再来一次")
        st = self.done(td)
        self.assertEqual(st["round"], 2)
        self.assertTrue(os.path.exists(os.path.join(td, "run", "codex_report.r2.md")))
        self.assertEqual(self.turn_texts(fd)[1], "再来一次")
        self.assertEqual(len(self.methods(fd, "thread/start")), 2)
        self.assertIn("rounds", self.methods(fd, "thread/start")[1]["developerInstructions"])


if __name__ == "__main__":
    unittest.main()
