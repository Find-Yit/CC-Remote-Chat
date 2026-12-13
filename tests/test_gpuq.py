"""独立 gpuq。所有子进程只看到临时 HOME、假 GPU 和假 Slurm。"""
import contextlib
import json
import os
from pathlib import Path
import secrets
import signal
import subprocess
import sys
import tempfile
import time
import unittest

from ccr.titles import TitleTracker
from tools.gpuq import gpuq as q


class Rules(unittest.TestCase):
    def test_sample(self):
        card = "0, GPU-A, 0, 80000, N/A"
        self.assertIsNone(q.parse_smi(card, "")[0]["util"])
        self.assertEqual(q.parse_smi(card, "GPU-A, 23, [N/A]")[0]["foreign_pids"], [23])
        for data, apps in [("", ""), (card + "\nbad", ""), (card, "GPU-A,bad,1"),
                           (card, "GPU-B,1,1"), (card, "GPU-A,12,?"), (card, "bad")]:
            with self.assertRaises(ValueError):
                q.parse_smi(data, apps)

    def test_grace(self):
        def check(now, old, tasks=(), used=0, apps=""):
            return q.classify(q.parse_smi(f"0,GPU-A,{used},9000,0", apps), old, tasks, q.DEFAULTS, now)
        for busy in [check(1, [], used=1024), check(1, [], used="N/A"),
                     check(1, [], apps="GPU-A,11,0")]:
            self.assertEqual(busy[0]["state"], "busy")
            free = check(10, busy)
            self.assertFalse(check(69, free)[0]["usable"])
            self.assertTrue(check(70, free)[0]["usable"])
        ended = [dict(state="done", assigned=[0], ended_at=10)]
        self.assertTrue(check(40, [], ended)[0]["usable"])
        self.assertFalse(check(41, [], ended)[0]["usable"])

    def test_schedule(self):
        cards = [dict(index=i, state="free", usable=i < 2) for i in reversed(range(4))]
        tasks = [dict(seq=i, gpus=n, priority=p, state="waiting", submitted_at=1)
                 for i, n, p in [(3, 1, 2), (1, 1, 0), (2, 1, 2), (4, 4, 9)]]
        tasks.append(dict(state="held"))
        d = q.plan(tasks, cards, q.DEFAULTS, 1800)
        self.assertEqual(list(d), [4, 2, 3, 1])
        self.assertEqual([x["assigned"] for x in d.values()], [[], [0], [1], []])
        self.assertIn("现在能用 2 张", d[4]["reason"])
        d = q.plan(tasks, cards, q.DEFAULTS, 1801)
        self.assertTrue(d[4]["reserving"])
        self.assertEqual(d[2]["reason"], "被 #4 的保留挡住")
        d = q.plan(tasks, cards, dict(q.DEFAULTS, reserved=[0]), 1801)
        self.assertIn("一共 3 张", d[4]["reason"])
        self.assertEqual(d[2]["assigned"], [1])
        self.assertNotIn("reason", tasks[0])

    def test_env(self):
        captured = dict(CLAUDECODE="1", CLAUDE_X="x", TMUX_PANE="x", SLURM_STEP_ID="old",
                        CUDA_VISIBLE_DEVICES="0", NVIDIA_VISIBLE_DEVICES="2", PATH="bin")
        daemon = dict(SLURM_STEP_ID="new", SLURM_CPU_BIND_LIST="x", X="x")
        task = dict(assigned=[1, 3], seq=5, gpus=2)
        env = q.child_env(captured, daemon, task, "900001", 3, 4)
        self.assertEqual(env, dict(PATH="bin", CUDA_VISIBLE_DEVICES="1,3", SLURM_STEP_ID="new",
                                   CUDA_DEVICE_ORDER="PCI_BUS_ID", GPUQ_JOB="900001", GPUQ_TASK="5",
                                   OMP_NUM_THREADS="6", MKL_NUM_THREADS="6"))
        self.assertNotIn("OMP_NUM_THREADS", q.child_env({}, {}, task, "1", 0, 4))
        self.assertNotIn("MKL_NUM_THREADS", q.child_env(dict(OMP_NUM_THREADS="1"), {}, task, "1", 4, 4))
        self.assertEqual(q.child_env({}, {}, task, "1", "auto", 100000)["OMP_NUM_THREADS"], "2")

    def test_transcripts(self):
        files = list((Path(__file__).resolve().parents[1] / "fixtures").glob("transcript*.jsonl"))
        self.assertTrue(files)
        for path in files:
            tracker = TitleTracker()
            lines = path.read_bytes().splitlines()
            for line in lines:
                with contextlib.suppress(ValueError):
                    tracker.absorb([json.loads(line)])
            self.assertEqual(q.title(lines), (tracker.title() or "")[:60], path.name)

    def test_inputs(self):
        self.assertEqual(q.priority("=-5", dict(priority=3), []), -5)
        self.assertEqual(q.priority("-5", dict(priority=3), []), -2)
        for val in ["x=0", "threads_per_gpu=-1", "free_grace_s=nan", "reserved=2"]:
            with self.assertRaises(ValueError):
                q.settings([val])
        for op in ["daemon", "start", "stop", "pool", "config", "reload", "install"]:
            with self.assertRaisesRegex(ValueError, "只有用户"):
                q.authorize(op, "sid")
        base = dict(gpus=1, priority=0, cwd=".", argv=["ok"])
        for changes in [dict(gpus=0), dict(gpus=5), dict(priority=100), dict(argv=[]),
                        dict(cwd=__file__)]:
            with self.assertRaises(ValueError):
                q.validate(dict(base, **changes), 4)


class Queue(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.home = Path(temp.name).resolve()
        self.job = str(900000000 + secrets.randbelow(90000000))
        self.root = self.home / "jobs" / self.job
        self.env = dict(HOME=str(self.home), GPUQ_HOME=str(self.home), SLURM_JOB_ID=self.job,
                        PATH=str(self.home) + ":/usr/bin:/bin", SLURM_STEP_ID="gpuq")
        self.processes = []
        self.cmd = [sys.executable, "-I", "-B", str(q.SCRIPT)]
        self.script("nvidia-smi", """import sys,json,os
data=json.load(open(os.environ["HOME"]+"/cards"))
print(data["apps" if sys.argv[1].startswith("--query-compute") else "cards"])
""")
        self.script("squeue", 'print("RUNNING|node[01-02]")')
        self.script("srun", """import os,sys,json
with open(os.environ["HOME"]+"/calls","a") as f:
    print(json.dumps([os.getpgrp(),sys.argv[1:],list(os.environ)]),file=f)
os.environ.update(SLURM_STEP_ID="gpuq")
os.execvp("bash", sys.argv[sys.argv.index("bash"):])
""")
        # 不执行真实的 login profile。
        self.script("bash", """import os,sys
os.execv("/bin/bash", ["bash", "-c", sys.argv[2]])
""")
        self.gpus()

    def tearDown(self):
        groups = [p.pid for p in self.processes if p.poll() is None]
        if (self.home / "calls").exists():
            groups.extend(json.loads(s)[0] for s in (self.home / "calls").read_text().splitlines())
        # 只有真的 daemon 子进程能启动 runner。纯逻辑用例中的进程号不参与清理。
        for path in self.root.glob("tasks/*/run.json") if self.processes else ():
            run = q.read(path)
            if q.present(run["runner_pid"], run["runner_start"]):
                groups.append(run["runner_pid"])
            if run["pgid"] and q.group_signal(run, 0):
                groups.append(run["pgid"])
        for pid in groups:
            if pid and pid > 1 and pid != os.getpgrp():
                with contextlib.suppress(ProcessLookupError):
                    os.killpg(pid, signal.SIGKILL)
        for p in self.processes:
            p.wait(timeout=5)
        Path(f"/tmp/gpuq-{os.getuid()}-{self.job}.lock").unlink(missing_ok=True)

    def script(self, name, code):
        path = self.home / name
        path.write_text(f"#!{sys.executable} -I\n" + code)
        path.chmod(0o700)

    def gpus(self, busy=0):
        q.atomic(self.home / "cards", dict(
            cards="\n".join(f"{i},GPU-{i},0,8192,0" for i in range(4)),
            apps="\n".join(f"GPU-{i},123,0" for i in range(4-busy, 4))))

    def cli(self, *args, env=None, rc=0):
        p = subprocess.run(self.cmd + list(args), env=env or self.env, cwd=self.home,
                           capture_output=True, text=True, timeout=15)
        self.assertEqual(p.returncode, rc, (args, p.stdout, p.stderr))
        return p.stdout + p.stderr

    def submit(self, n, code, *args, env=None):
        return json.loads(self.cli("submit", "-g", str(n), "--json", *args, "--",
                                   sys.executable, "-c", code, env=env))

    def until(self, fn):
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            value = fn()
            if value:
                return value
            time.sleep(.05)
        self.fail(f"等待超时 {self.state()}")

    def state(self):
        return q.read(self.root / "state.json", {})

    def launch(self, grace=0):
        if not self.root.exists():
            self.root.mkdir(parents=True)
            q.atomic(self.root / "config.json", dict(q.DEFAULTS, free_grace_s=grace))
        p = subprocess.Popen(self.cmd + ["daemon", "--tick", "0.2"], env=self.env,
                             cwd=self.home, start_new_session=True)
        self.processes.append(p)
        self.until(lambda: self.state().get("daemon", {}).get("pid") == p.pid or p.poll() is not None)
        self.assertIsNone(p.poll())
        return p

    def task(self, seq, state):
        return self.until(lambda: next((t for t in self.state()["tasks"]
                                        if t["seq"] == seq and t["state"] == state), None))

    def test_gpu_assignment(self):
        self.gpus(2)
        self.launch(.8)
        self.submit(4, "print('big')")
        env = dict(self.env, SLURM_STEP_ID="keeper", CLAUDECODE="1", PRIVATE_TEST="hidden")
        small = self.submit(2, """import os
print(os.environ['CUDA_VISIBLE_DEVICES'], os.environ['SLURM_STEP_ID'], 'CLAUDECODE' in os.environ)
print('last')
""", env=env)
        self.assertIn("0,1 gpuq False", self.cli("wait", "2"))
        self.assertEqual(self.cli("logs", "#2", "-n", "1"), "last\n")
        folder = self.root / "tasks" / small["uid"]
        self.assertEqual((folder / "env.json").stat().st_mode & 0o777, 0o600)
        self.assertEqual(self.root.stat().st_mode & 0o777, 0o700)
        self.task(2, "done")
        state = self.state()
        for obj, keys in [
            (state, "v job version updated_at daemon config gpus tasks"),
            (state["daemon"], "pid host started_at heartbeat stopping error"),
            (state["config"], "free_grace_s reserve_after_min busy_mem_mib threads_per_gpu reserved"),
            (state["gpus"][0], "index uuid mem_used_mib mem_total_mib util state task foreign_pids free_since usable usable_in_s"),
            (state["tasks"][0], "seq uid name note session_id by priority gpus assigned state position reason reserving submitted_at started_at ended_at rc cmd cwd")]:
            self.assertFalse(set(keys.split()) - obj.keys())
        self.assertNotIn("hidden", str(state) + (self.root / "events.jsonl").read_text()
                         + self.cli("show", small["uid"][:-2]))
        self.assertEqual(state["tasks"][0]["state"], "waiting")
        released = time.time()
        self.gpus()
        self.assertGreaterEqual(self.task(1, "done")["started_at"] - released, .8)

    def test_order_permissions(self):
        self.gpus(4)
        self.launch()
        sid = dict(self.env, CLAUDE_CODE_SESSION_ID="session")
        path = self.home / ".claude/projects/fake/session.jsonl"
        path.parent.mkdir(parents=True)
        path.write_text('{"type":"custom-title","customTitle":"会话标题"}')
        self.submit(4, "pass", env=sid)
        self.assertEqual(self.task(1, "waiting")["name"], "会话标题")
        self.cli("hold", "1", env=sid)
        self.task(1, "held")
        self.submit(4, "pass")
        self.submit(4, "pass", "-n", "取消")
        self.assertIn("只有用户", self.cli("cancel", "2", "--by", "user", env=sid, rc=1))
        self.cli("cancel", "3")
        self.cli("release", "1", env=sid)
        self.cli("prio", "2", "top")
        self.cli("wait", "1", "--timeout", ".1", rc=124)
        self.gpus()
        self.cli("wait", "1", "2")
        self.assertLess(self.task(2, "done")["started_at"], self.task(1, "done")["started_at"])
        self.task(3, "cancelled")

    def test_takeover(self):
        p = self.launch()
        self.cli("daemon", rc=1)
        self.submit(1, """import time,os
while not os.path.exists('go'): time.sleep(.05)
raise SystemExit(7)
""")
        t = self.task(1, "running")
        path = self.root / "tasks" / t["uid"] / "run.json"
        pid = self.until(lambda: q.read(path)["pid"])
        p.kill()
        p.wait(timeout=5)
        self.launch()
        self.assertEqual(q.read(path)["pid"], pid)
        (self.home / "go").touch()
        self.cli("wait", "1", rc=7)
        self.assertEqual(self.task(1, "failed")["rc"], 7)

    def test_cancel_group(self):
        self.launch()
        self.submit(1, """import subprocess,time,sys
p=subprocess.Popen([sys.executable,'-c','import time;time.sleep(60)'])
with open('grandchild','w') as f: print(p.pid,file=f)
time.sleep(60)
""")
        path = self.home / "grandchild"
        self.until(lambda: path.exists() and path.stat().st_size)
        pid = int(path.read_text())
        self.cli("cancel", "1")
        self.cli("wait", "1", rc=1)
        self.task(1, "cancelled")
        self.until(lambda: not q.proc_start(pid))

    def test_pending(self):
        result = self.submit(1, "pass", "--timeout", "0")
        self.assertIn("已提交（编号待分配）", result["msg"])
        self.cli("wait", result["uid"], "--timeout", "0", rc=124)
        self.assertIsNone(json.loads(self.cli("show", result["uid"], "--json"))["seq"])
        self.assertEqual(len(list((self.root / "inbox").glob("*.json"))), 1)
        self.launch()
        self.cli("config", "free_grace_s=0")
        self.task(1, "done")

    def test_install_start(self):
        self.cli("install")
        self.cmd = [str(self.home / "bin/gpuq")]
        self.assertFalse(json.loads(self.cli("status", "--json"))["alive"])
        self.assertIn("当前 step", self.cli("start", rc=1))
        login = dict(self.env, SLURM_CPU_BIND_LIST="bad")
        del login["SLURM_JOB_ID"], login["SLURM_STEP_ID"]
        for _ in range(2):
            self.cli("start", "--job", self.job, "--json", env=login)
        _, args, keys = json.loads((self.home / "calls").read_text())
        self.assertEqual(args[:9], ["--jobid=" + self.job, "--overlap", "--cpu-bind=none",
                                    "-N1", "-n1", "-J", "gpuq", "-w", "node01"])
        self.assertFalse(any(k.startswith("SLURM_CPU_BIND") for k in keys))
        self.cli("stop")
        self.until(lambda: (self.root / "STOPPED").exists())


    def test_error_pool_reload_stop(self):
        p = self.launch()
        q.atomic(self.home / "cards", dict(cards="bad", apps=""))
        self.until(lambda: self.state()["daemon"]["error"])
        self.submit(4, "pass")
        self.cli("pool", "--reserve", "0")
        self.gpus()
        self.until(lambda: not self.state()["daemon"]["error"])
        self.assertIn("一共 3 张", self.task(1, "waiting")["reason"])
        self.cli("reload")
        self.assertEqual(p.wait(timeout=5), 75)
        p = self.launch()
        self.assertEqual(self.state()["config"]["reserved"], [0])
        self.cli("pool", "--unreserve", "0")
        self.task(1, "done")
        self.submit(1, "import time; time.sleep(60)")
        self.task(2, "running")
        self.cli("stop", "--now")
        self.assertEqual(p.wait(timeout=5), 0)
        self.task(2, "cancelled")
        self.assertTrue(self.state()["daemon"]["stopping"])

    def test_history(self):
        self.root.mkdir(parents=True)
        s = q.Scheduler(self.root)
        now = time.time()
        s.tasks = [dict(seq=i, state="done", ended_at=now-i) for i in range(1, 35)]
        s.tasks += [dict(seq=35, state="failed", ended_at=now-86500),
                    dict(seq=36, state="held", ended_at=None)]
        s.publish()
        self.assertEqual([t["seq"] for t in self.state()["tasks"]], [36] + list(range(1, 31)))
        s.tasks = s.tasks[-2:]
        s.publish()
        self.assertEqual(len(self.state()["tasks"]), 1)

    def test_names_and_validation(self):
        env = dict(self.env, GPUQ_NAME="环境名")
        for args, expected in [(("-n", "指定"), "指定"), ((), "环境名")]:
            uid = self.submit(1, "pass", "--timeout", "0", *args, env=env)["uid"]
            self.assertEqual(q.read(self.root / "tasks" / uid / "spec.json")["name"], expected)
        self.cli("status", "--job", "../", rc=1)
        self.cli("submit", "-g", "1", rc=1)
        self.cli("stop", "--by", "user", env=dict(env, CLAUDE_CODE_SESSION_ID="a"), rc=1)


    def test_term_once(self):
        self.launch()
        self.submit(1, """import signal,time,pathlib
def term(*args):
    with open("count","a") as f: f.write("T")
signal.signal(signal.SIGTERM,term)
pathlib.Path('ready').touch()
while not pathlib.Path('count').exists(): time.sleep(.02)
time.sleep(1)
""")
        self.until((self.home / "ready").exists)
        self.cli("cancel", "1")
        self.task(1, "cancelled")
        self.assertEqual((self.home / "count").read_text(), "T")

    def test_faults(self):
        uid = self.submit(1, "pass", "--timeout", "0")["uid"]
        (self.root / "tasks" / uid / "spec.json").unlink()
        (self.root / "inbox/bad.json").write_text("{")
        q.atomic(self.root / "config.json", {"free_grace_s": 0})
        p = self.launch()
        self.assertEqual(self.state()["config"]["busy_mem_mib"], 1024)
        replies = list((self.root / "replies").glob("*.json"))
        self.assertEqual(len(replies), 2)
        self.assertTrue(all(not q.read(path)["ok"] for path in replies))
        self.assertFalse(list((self.root / "inbox").glob("*.json")))
        uid = self.submit(1, "import time; time.sleep(2)")["uid"]
        self.task(1, "running")
        path = self.root / "tasks" / uid / "run.json"
        self.until(lambda: q.read(path)["pgid"])
        run = q.read(path)
        try:
            path.write_text("{")
            self.assertIn("run.json", self.task(1, "lost")["reason"])
        finally:
            q.atomic(path, run)
        self.submit(1, "pass")
        self.task(2, "done")
        self.assertIsNone(p.poll())

    def test_launch_failure(self):
        from unittest.mock import patch
        self.submit(1, "pass", "--timeout", "0")
        s = q.Scheduler(self.root)
        s.cfg["free_grace_s"] = 0
        with q.concurrent.futures.ThreadPoolExecutor(1) as s.sampler, \
                patch.object(q, "sample", return_value=q.parse_smi("0,GPU-A,0,9,0", "")), \
                patch.object(q.subprocess, "Popen", side_effect=OSError("runner")), \
                self.assertLogs(level="ERROR"):
            s.tick()
        self.assertIn("runner", self.task(1, "failed")["reason"])
        self.cli("wait", "1", rc=1)

    def test_placeholder(self):
        from unittest.mock import patch
        self.assertFalse(q.alive({"daemon": None}))
        self.root.mkdir(parents=True)
        def check(*args, **kw):
            self.assertEqual(self.state(), dict(v=1, job=self.job, tasks=[], gpus=[]))
            raise OSError("测试停止")
        for here in (True, False):
            with patch.dict(os.environ, {}, clear=True), \
                    patch.object(q.subprocess, "check_output", return_value="RUNNING|node01"), \
                    patch.object(q.subprocess, "Popen", side_effect=check), self.assertRaises(OSError):
                q.start(self.root, here)
            self.assertIn("未运行", self.cli("ls"))
            self.assertFalse(json.loads(self.cli("status", "--json"))["alive"])
            (self.root / "state.json").unlink()

    def test_wait_signal_cleanup(self):
        self.submit(1, "import os,signal; os.kill(os.getpid(),signal.SIGTERM)", "--timeout", "0")
        old = self.root / "replies/old.json"
        old.touch()
        os.utime(old, (1, 1))
        q.atomic(self.root / "config.json", {"free_grace_s": 0})
        self.launch()
        self.assertFalse(old.exists())
        self.assertTrue(list(old.parent.glob("*.json")))
        self.cli("wait", "1", rc=143)

    def test_cancel_escalation_and_record_recovery(self):
        from unittest.mock import patch
        uid = self.submit(1, "pass", "--timeout", "0")["uid"]
        s = q.Scheduler(self.root)
        s.inbox()
        task = s.tasks[0]
        task.update(state="running", cancel_at=1, assigned=[0])
        s.save(task)
        folder = s.folder(task)
        fake_run = dict(runner_pid=101, runner_start=True, pid=102, pgid=102, child_start=True)
        original = q.read
        def read(path, default=None):
            return fake_run if path.name == "run.json" else original(path, default)
        with patch.object(q, "read", read), patch.object(q, "group_signal", return_value=True) as send:
            s.reap()
            s.reap()
            task["term_at"] -= 31
            s.reap()
            s.reap()
            self.assertEqual([c.args[1] for c in send.call_args_list if c.args[1]],
                             [signal.SIGTERM, signal.SIGKILL])
        self.assertIn("kill_at", q.read(folder / "record.json"))
        (folder / "record.json").unlink()
        with self.assertLogs(level="ERROR"):
            s.reap()
        self.assertEqual(task["state"], "lost")
        self.assertIn("record.json", task["reason"])

    def test_tick_recovers(self):
        from unittest.mock import patch
        self.root.mkdir(parents=True)
        s = q.Scheduler(self.root)
        def tick():
            if not s.info["error"]:
                raise RuntimeError("测试异常")
            s.quit = True
            self.assertIn("测试异常", self.state()["daemon"]["error"])
        with patch.object(s, "tick", side_effect=tick) as call, self.assertLogs(level="ERROR"):
            s.run(.01)
        self.assertEqual(call.call_count, 2)
