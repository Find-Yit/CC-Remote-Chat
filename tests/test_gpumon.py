"""GPU 监控本机后端（ccr/gpumon.py，SPEC §16）：空闲判定、提醒合并 / 每段只提醒一次 / 静音、接口契约字段、
fake 模式、进程启停（注入的假 ssh）、配置校验、HTTP 路由与手机远程口放行。全部用可注入的时钟，不连远端。"""
import json
import logging
import os
import pathlib
import subprocess
import sys
import tempfile
import threading
import time
import unittest

from ccr import config as C
from ccr import gpumon as G
from ccr import gpumon_remote as R
from tests import test_server as TS

T0 = 1_800_000_000.0
_LOG = logging.getLogger("ccr.gpumon")


def setUpModule():
    _LOG.setLevel(logging.CRITICAL)   # 测试里故意制造的失败不要刷屏


def tearDownModule():
    _LOG.setLevel(logging.NOTSET)


class Clock:
    def __init__(self, t=T0):
        self.t = t

    def __call__(self):
        return self.t

    def adv(self, dt):
        self.t += dt


# ============================================================================ 空闲判定
class IdleTrackerTests(unittest.TestCase):
    def feed(self, tr, t0, n, util, step=2.0):
        r = None
        for i in range(n):
            r = tr.update(t0 + i * step, util)
        return r

    def test_idle_from_first_seen(self):
        tr = G.IdleTracker()
        self.assertEqual(tr.update(T0, 0), T0)            # 第一次看到就是 0%：从这一刻算（启动前的时间不算）
        self.assertEqual(self.feed(tr, T0 + 2, 100, 0), T0)

    def test_busy_then_idle_uses_window(self):
        tr = G.IdleTracker()
        self.assertIsNone(self.feed(tr, T0, 60, 100))      # 2 分钟满载
        t1 = T0 + 120
        got = None
        for i in range(40):
            got = tr.update(t1 + i * 2, 0)
            if got is not None:
                break
        # 60 秒均值 < 5% 要到大约 57 秒后；起点 = 窗口里最早的样本（≈ 刚变空闲时）
        self.assertIsNotNone(got)
        self.assertGreater(t1 + i * 2 - t1, 50)
        self.assertLess(abs(got - t1), 5)

    def test_threshold_is_strict_5_percent(self):
        tr = G.IdleTracker()
        self.assertIsNone(self.feed(tr, T0, 40, 5))       # 正好 5% 不算空闲
        tr = G.IdleTracker()
        self.assertIsNotNone(self.feed(tr, T0, 40, 4))

    def test_busy_resets(self):
        tr = G.IdleTracker()
        self.feed(tr, T0, 40, 0)
        self.assertIsNone(self.feed(tr, T0 + 80, 30, 50))
        self.assertIsNotNone(self.feed(tr, T0 + 140, 60, 0))

    def test_gap_over_5min_restarts(self):
        tr = G.IdleTracker()
        self.feed(tr, T0, 30, 0)
        self.assertEqual(tr.idle_since, T0)
        self.assertEqual(tr.touch_gap(T0 + 58 + 200), T0)   # 中断不到 5 分钟：照旧
        self.assertIsNone(tr.touch_gap(T0 + 58 + 301))      # 超过 5 分钟：不算空闲
        t = T0 + 58 + 400
        self.assertEqual(tr.update(t, 0), t)                # 数据回来：重新计时
        tr2 = G.IdleTracker()
        self.feed(tr2, T0, 30, 0)
        self.assertEqual(tr2.update(T0 + 58 + 299, 0), T0)   # 中断 < 5 分钟不重新计时

    def test_none_util_keeps_state(self):
        tr = G.IdleTracker()
        self.feed(tr, T0, 10, 0)
        self.assertEqual(tr.update(T0 + 30, None), T0)


# ============================================================================ 提醒
class _C:
    def __init__(self, jobid, node, index, idle_since, n=4, name="train"):
        self.jobid, self.node, self.index, self.idle_since = jobid, node, index, idle_since
        self.alerted = None
        self.job_name = name
        self.node_gpus = n


class AlertTests(unittest.TestCase):
    def test_merge_and_once_per_segment(self):
        now = T0 + 3600
        cards = [_C("1", "n1", 0, now - 25 * 60), _C("1", "n1", 2, now - 21 * 60), _C("1", "n1", 1, None),
                 _C("1", "n2", 0, now - 30 * 60, n=1), _C("2", "n3", 0, now - 19 * 60)]
        a = G.collect_alerts(now, cards, 20, set())
        self.assertEqual(a, [{"jobid": "1", "name": "train", "node": "n1", "gpus": [0, 2], "ngpus": 4, "idle_min": 21},
                             {"jobid": "1", "name": "train", "node": "n2", "gpus": [0], "ngpus": 1, "idle_min": 30}])
        self.assertEqual(G.collect_alerts(now + 60, cards, 20, set()), [{"jobid": "2", "name": "train", "node": "n3",
                                                                           "gpus": [0], "ngpus": 4, "idle_min": 20}])
        self.assertEqual(G.collect_alerts(now + 600, cards, 20, set()), [])   # 同一段空闲不再提醒
        # 变忙 → 再空闲满 20 分钟才再提醒
        cards[0].idle_since = None
        G.collect_alerts(now + 700, cards, 20, set())
        cards[0].idle_since = now + 800
        self.assertEqual(G.collect_alerts(now + 800 + 19 * 60, cards, 20, set()), [])
        a = G.collect_alerts(now + 800 + 20 * 60, cards, 20, set())
        self.assertEqual([(x["node"], x["gpus"]) for x in a], [("n1", [0])])

    def test_new_segment_without_seeing_busy(self):
        # 数据中断后重新计时（idle_since 换了）= 新的一段
        c = _C("1", "n", 0, T0)
        self.assertEqual(len(G.collect_alerts(T0 + 1200, [c], 20, set())), 1)
        c.idle_since = T0 + 2000
        self.assertEqual(G.collect_alerts(T0 + 2100, [c], 20, set()), [])
        self.assertEqual(len(G.collect_alerts(T0 + 2000 + 1200, [c], 20, set())), 1)

    def test_muted_and_disabled(self):
        c = _C("1", "n", 0, T0)
        self.assertEqual(G.collect_alerts(T0 + 3600, [c], 20, {"1"}), [])
        self.assertIsNone(c.alerted)                     # 静音时不标记：取消静音后照常提醒
        self.assertEqual(G.collect_alerts(T0 + 3600, [c], 0, set()), [])
        self.assertEqual(len(G.collect_alerts(T0 + 3600, [c], 20, set())), 1)


# ============================================================================ 配置
class ConfigTests(unittest.TestCase):
    def test_defaults_and_validation(self):
        self.assertEqual(C.DEFAULT_CONFIG["gpu_idle_alert_min"], 20)
        self.assertIs(C.DEFAULT_CONFIG["gpu_gpm"], True)
        self.assertEqual(C.validate_partial({"gpu_idle_alert_min": 0}), {"gpu_idle_alert_min": 0})
        self.assertEqual(C.validate_partial({"gpu_idle_alert_min": 5}), {"gpu_idle_alert_min": 5})
        self.assertEqual(C.validate_partial({"gpu_idle_alert_min": 240.0}), {"gpu_idle_alert_min": 240})
        for bad in (4, 241, -1, 1.5, "20", True, None):
            with self.assertRaises(ValueError, msg=repr(bad)):
                C.validate_partial({"gpu_idle_alert_min": bad})
        self.assertEqual(C.validate_partial({"gpu_gpm": False}), {"gpu_gpm": False})
        with self.assertRaises(ValueError):
            C.validate_partial({"gpu_gpm": 1})
        pub = C.public_config(dict(C.DEFAULT_CONFIG))
        self.assertIn("gpu_idle_alert_min", pub)
        self.assertIn("gpu_gpm", pub)

    def test_remote_access_allows(self):
        try:
            from ccr import remote_access as RA
        except ImportError:   # 开源版没有手机远程访问
            self.skipTest("no remote_access")
        for m, segs in (("GET", ["gpu"]), ("GET", ["gpu", "summary"]), ("POST", ["gpu", "mute"]),
                        ("POST", ["gpu", "rescan"])):
            self.assertIsNone(RA.RemoteAccess.forbidden(m, segs))
        self.assertIsNone(RA.RemoteAccess.forbidden_config({"gpu_idle_alert_min": 30, "gpu_gpm": False}))


# ============================================================================ 监控（注入时钟）
def line(obj):
    return json.dumps(obj).encode("utf-8")


class _Notifier:
    def __init__(self):
        self.calls = []

    def alert_sound(self, tag):
        self.calls.append(tag)


class MonitorTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dir = pathlib.Path(self.tmp.name)
        self.clock = Clock()
        self.cfg = {"host": "srv", "gpu_idle_alert_min": 20, "gpu_gpm": True}
        self.notifier = _Notifier()
        self.spawned = []
        self.m = G.GpuMonitor(lambda: dict(self.cfg), self.dir, notifier=self.notifier, clock=self.clock,
                              popen=self._popen)
        self.m.poke = lambda: None   # 没有后台线程时 poke 会同步 tick（会去起 ssh）；这里只测数据处理

    def _popen(self, argv, **kw):
        self.spawned.append(argv)
        raise OSError("测试里不起 ssh")

    def feed(self, *objs):
        for o in objs:
            self.m.ingest_line(line(o))

    def jobs(self, *extra):
        js = [{"jobid": "123456", "state": "RUNNING", "nnodes": 1, "nodes": "n1", "elapsed": "1:00",
               "left": "2:00", "ngpus": 2, "name": "train"}] + list(extra)
        self.feed({"g": "hello", "v": 1}, {"g": "jobs", "jobs": js})

    def test_queue_watch(self):
        self.jobs()
        view = lambda: self.m.snapshot()["jobs"][0]["queue"]
        self.assertIsNone(view())
        self.feed(dict(g="hello", gpuq="1.0"))
        self.assertFalse(view()["alive"])
        data = dict(daemon=dict(heartbeat=T0-70), updated_at=300,
                    tasks=[dict(state="running", submitted_at=80, started_at=100)])
        msg = dict(g="q", j="123456", state=data)
        self.feed(msg)
        self.assertFalse(view()["alive"])
        data["daemon"]["heartbeat"] += 1
        self.feed(msg)
        self.assertTrue(view()["alive"])
        t = view()["tasks"][0]
        self.assertEqual((t["waited"], t["ran"]), (20, 200))
        self.clock.adv(31)
        self.feed(msg)
        self.assertFalse(view()["alive"])
        self.assertEqual(self.m.summary()["queue_running"], 1)
        self.feed(dict(msg, state=None))
        self.assertEqual(view()["tasks"], [])

    def sample(self, util=(50, 0), jobid="123456", node="n1", gpm=True):
        rows = []
        for i, u in enumerate(util):
            r = {"index": i, "util": u, "power_w": 100 + i, "temp_c": 40, "fb_used_mb": 1000 * i}
            if gpm:
                r.update({"sm_active": 30, "tensor": 20, "tensor_hmma": 20})
            rows.append(r)
        self.feed({"g": "s", "j": jobid, "h": node, "t": 1.0, "r": rows})

    def test_contract_fields(self):
        self.jobs()
        self.feed({"g": "step", "j": "123456", "ev": "start"})
        snap = self.m.snapshot()
        self.assertEqual(snap["jobs"][0]["state"], "starting")
        self.assertIsNone(snap["jobs"][0]["started_at"])
        self.sample()
        self.feed({"g": "i", "j": "123456", "h": "n1", "gpus": [
            {"index": 0, "uuid": "GPU-a", "name": "H100", "power_limit_w": 700.0, "fb_total_mb": 81559,
             "throttle_mask": 4, "temp_margin_c": 47}, {"index": 1, "uuid": "GPU-b"}],
            "procs": [{"uuid": "GPU-a", "pid": 12, "name": "python", "mem_mb": 70000}, {"uuid": "GPU-x", "pid": 1}]})
        snap = self.m.snapshot()
        for k in ("enabled", "state", "error", "alert_min", "idle", "alerts", "interval", "gpm", "now", "jobs"):
            self.assertIn(k, snap)
        self.assertEqual((snap["enabled"], snap["state"], snap["interval"], snap["gpm"]), (True, "running", 2, True))
        job = snap["jobs"][0]
        self.assertEqual(set(job), {"jobid", "name", "nodes", "ngpus", "elapsed", "left", "muted", "state", "error",
                                    "started_at", "gpus", "queue"})
        self.assertEqual((job["jobid"], job["name"], job["state"], job["started_at"]), ("123456", "train", "running", T0))
        g = job["gpus"][0]
        want = {"key", "node", "index", "uuid", "name", "t", "util", "mem_util", "power_w", "power_limit_w", "temp_c",
                "mem_temp_c", "temp_margin_c", "fb_used_mb", "fb_total_mb", "sm_clock_mhz", "mem_clock_mhz",
                "sm_active", "sm_occupancy", "tensor", "tensor_hmma", "tensor_imma", "tensor_dfma", "dram", "fp16",
                "fp32", "fp64", "throttle", "procs", "idle_since", "history"}
        self.assertEqual(set(g), want)
        self.assertEqual((g["key"], g["uuid"], g["power_limit_w"], g["throttle"], g["util"], g["tensor"], g["mem_util"]),
                         ("123456/n1/0", "GPU-a", 700.0, ["sw_power_cap"], 50, 20, None))
        self.assertEqual(g["procs"], [{"pid": 12, "name": "python", "mem_mb": 70000}])
        self.assertEqual(set(g["history"]), {"t", "util", "tensor", "sm_active", "power_w", "temp_c", "fb_used_mb"})
        self.assertEqual(job["gpus"][1]["procs"], [])
        self.assertIsNone(job["gpus"][1]["throttle"])
        self.assertEqual(job["gpus"][1]["idle_since"], T0)
        json.dumps(snap)   # 可序列化

    def test_history_window_since_and_gpm_off(self):
        self.jobs()
        for _ in range(400):
            self.sample()
            self.clock.adv(2)
        snap = self.m.snapshot()   # 默认 600 秒
        h = snap["jobs"][0]["gpus"][0]["history"]
        self.assertEqual(len(h["t"]), 300)
        self.assertTrue(all(len(v) == 300 for v in h.values()))
        self.assertEqual(len(self.m.snapshot(window=60)["jobs"][0]["gpus"][0]["history"]["t"]), 30)
        self.assertEqual(len(self.m.snapshot(window=5)["jobs"][0]["gpus"][0]["history"]["t"]), 30)     # 最少 60 秒
        self.assertEqual(len(self.m.snapshot(window=99999)["jobs"][0]["gpus"][0]["history"]["t"]), 400)  # 最多 1800
        inc = self.m.snapshot(since=self.clock.t - 7)["jobs"][0]["gpus"][0]["history"]["t"]
        self.assertEqual(len(inc), 3)
        self.assertTrue(all(t > self.clock.t - 7 for t in inc))
        # 历史只留 30 分钟
        for _ in range(600):
            self.sample()
            self.clock.adv(2)
        self.assertLessEqual(len(self.m._cards["123456/n1/0"].hist), 901)
        self.cfg["gpu_gpm"] = False
        g = self.m.snapshot()["jobs"][0]["gpus"][0]
        self.assertIsNone(g["tensor"])
        self.assertIsNone(g["sm_active"])
        self.assertTrue(all(v is None for v in g["history"]["tensor"]))
        self.assertEqual(g["util"], 50)

    def test_alert_flow_sound_and_ids(self):
        self.m._spawn = lambda *a, **k: None   # 只测提醒：tick 里不去起 ssh
        self.jobs()
        for i in range(20 * 30 + 5):
            self.sample((50, 0))
            self.m.tick()
            self.clock.adv(2)
        s = self.m.summary()
        self.assertEqual(s["idle"], 1)
        self.assertEqual(len(s["alerts"]), 1)
        a = s["alerts"][0]
        self.assertEqual({k: a[k] for k in ("jobid", "name", "node", "gpus", "ngpus", "idle_min")},
                         {"jobid": "123456", "name": "train", "node": "n1", "gpus": [1], "ngpus": 2, "idle_min": 20})
        self.assertEqual(a["id"], int(a["t"] * 1000))
        self.assertEqual(self.notifier.calls, ["gpu"])
        # 第二张卡也空闲：新 Alert，id 递增；声音 60 秒内最多一次
        for i in range(20 * 30 + 5):
            self.sample((0, 0))
            self.m.tick()
            self.clock.adv(0.05)
        al = self.m.summary()["alerts"]
        self.assertEqual(len(al), 1)            # 0 号卡 60 秒均值刚降下来，还没满 20 分钟
        for i in range(20 * 30 + 5):
            self.sample((0, 0))
            self.m.tick()
            self.clock.adv(2)
        al = self.m.summary()["alerts"]
        self.assertEqual([x["gpus"] for x in al], [[1], [0]])
        self.assertGreater(al[1]["id"], al[0]["id"])
        self.assertEqual(self.notifier.calls, ["gpu", "gpu"])
        # 静音：不计数
        self.m.mute("123456", True)
        self.assertEqual(self.m.summary()["idle"], 0)
        self.assertTrue(self.m.snapshot()["jobs"][0]["muted"])
        self.assertEqual(json.loads((self.dir / "gpu.json").read_text())["muted"].keys(), {"123456"})
        self.m.mute("123456", False)
        self.assertEqual(self.m.summary()["idle"], 2)
        # alert_min = 0：不计数
        self.cfg["gpu_idle_alert_min"] = 0
        self.assertEqual(self.m.summary()["idle"], 0)

    def test_alert_id_monotonic_same_ms(self):
        self.m._spawn = lambda *a, **k: None
        self.m._last_alert_id = int(self.clock.t * 1000) + 5
        self.jobs()
        self.m._cards.clear()
        self.sample((0, 0))
        c = self.m._cards["123456/n1/0"]
        c.idle_since = c.tracker.idle_since = c.tracker.first_seen = self.clock.t - 1300
        self.m.tick()
        self.assertEqual(self.m.summary()["alerts"][0]["id"], int(self.clock.t * 1000) + 6)

    def test_alerts_capped(self):
        self.m._spawn = lambda *a, **k: None
        self.m._alerts = [{"id": i, "t": 0, "jobid": "1", "name": "", "node": "n", "gpus": [0], "ngpus": 1,
                           "idle_min": 20} for i in range(25)]
        self.jobs()
        self.sample((0, 0))
        c = self.m._cards["123456/n1/0"]
        c.idle_since = c.tracker.idle_since = c.tracker.first_seen = self.clock.t - 1300
        self.m.tick()
        self.assertEqual(len(self.m.summary()["alerts"]), 20)

    def test_job_vanishes_and_step_errors(self):
        self.jobs({"jobid": "2", "state": "RUNNING", "nnodes": 2, "nodes": "n[1-2]", "elapsed": "", "left": "",
                   "ngpus": 8, "name": "multi"})
        self.sample(jobid="2", node="n1")
        self.sample(jobid="2", node="n2")
        snap = self.m.snapshot()
        multi = [j for j in snap["jobs"] if j["jobid"] == "2"][0]
        self.assertEqual([g["key"] for g in multi["gpus"]], ["2/n1/0", "2/n1/1", "2/n2/0", "2/n2/1"])
        self.feed({"g": "step", "j": "123456", "ev": "exit", "rc": 1, "err": "srun: error: x", "retry_in": 60})
        job = [j for j in self.m.snapshot()["jobs"] if j["jobid"] == "123456"][0]
        self.assertEqual(job["state"], "error")
        self.assertIn("srun: error: x", job["error"])
        self.assertIn("60 秒后重试", job["error"])
        self.feed({"g": "step", "j": "123456", "ev": "start"})
        self.assertEqual([j for j in self.m.snapshot()["jobs"] if j["jobid"] == "123456"][0]["state"], "starting")
        self.feed({"g": "jobs", "jobs": []})
        snap = self.m.snapshot()
        self.assertEqual(snap["jobs"], [])
        self.assertEqual(self.m._cards, {})

    def test_noise_and_unknown_jobs_ignored(self):
        self.jobs()
        self.m.ingest_line(b"Welcome to the cluster")
        self.m.ingest_line(b'{"g": broken')
        self.feed({"g": "s", "j": "999", "h": "x", "r": [{"index": 0, "util": 1}]})
        self.feed({"g": "s", "j": "123456", "h": "n1", "r": [{"index": -1}, {"index": "0"}, "x"]})
        self.assertEqual(self.m._noise, 2)
        self.assertEqual(self.m._cards, {})
        self.feed({"g": "err", "msg": "squeue 失败（rc=1）：timeout"})
        self.assertIn("squeue", self.m.summary()["error"])
        self.jobs()
        self.assertIsNone(self.m.summary()["error"])

    def test_want_rules(self):
        self.assertTrue(self.m._want(self.cfg, self.clock.t))
        self.cfg["gpu_idle_alert_min"] = 0
        self.assertFalse(self.m._want(self.cfg, self.clock.t))
        self.m.snapshot()   # 有人在看 → 120 秒内保持运行
        self.assertTrue(self.m._want(self.cfg, self.clock.t + 100))
        self.assertFalse(self.m._want(self.cfg, self.clock.t + 121))
        self.m.summary()    # summary 不算"有人在看"
        self.assertFalse(self.m._want(self.cfg, self.clock.t + 121))
        self.cfg["host"] = ""
        self.assertFalse(self.m._want(self.cfg, self.clock.t))
        s = self.m.summary()
        self.assertEqual((s["enabled"], s["state"]), (False, "off"))

    def test_spawn_failure_backoff(self):
        self.m.tick()
        self.assertEqual(len(self.spawned), 1)
        argv = self.spawned[0]
        self.assertEqual(argv[0], "ssh")
        self.assertIn("srv", argv)
        self.assertTrue(argv[-1].startswith("bash -lc "))
        self.assertIn(R.SUPERVISOR_MARK, argv[-1])
        s = self.m.summary()
        self.assertEqual(s["state"], "error")
        self.assertIn("5 秒后重试", s["error"])
        self.m.tick()
        self.assertEqual(len(self.spawned), 1)     # 退避中
        self.clock.adv(5)
        self.m.tick()
        self.assertEqual(len(self.spawned), 2)
        self.assertIn("15 秒后重试", self.m.summary()["error"])
        self.cfg["gpu_idle_alert_min"] = 0          # 不需要了 → off
        self.m.tick()
        self.assertEqual(self.m.summary()["state"], "off")

    def test_mute_validation_and_persistence(self):
        with self.assertRaises(ValueError):
            self.m.mute("abc", True)
        with self.assertRaises(ValueError):
            self.m.mute("1", "yes")
        self.m.mute("123_4", True)
        m2 = G.GpuMonitor(lambda: dict(self.cfg), self.dir, clock=self.clock, popen=self._popen)
        self.assertEqual(m2.mutes.ids(), {"123_4"})
        # 作业消失 7 天后清理
        self.clock.adv(6 * 86400)
        m2.mutes.seen(set())
        self.assertEqual(m2.mutes.ids(), {"123_4"})
        self.clock.adv(2 * 86400)
        m2.mutes.seen(set())
        self.assertEqual(m2.mutes.ids(), set())
        self.assertEqual(json.loads((self.dir / "gpu.json").read_text()), {"muted": {}})


# ============================================================================ 进程启停（假 ssh：本机 python 模拟总管）
FAKE_SUP = r"""
import json, sys, time
print("Last login: noise", flush=True)
print(json.dumps({"g": "hello", "v": 1, "pid": 1}), flush=True)
print(json.dumps({"g": "jobs", "jobs": [{"jobid": "7", "state": "RUNNING", "nnodes": 1, "nodes": "n", "ngpus": 1,
                                       "name": "t", "elapsed": "", "left": ""}]}), flush=True)
print(json.dumps({"g": "s", "j": "7", "h": "n", "r": [{"index": 0, "util": 3}]}), flush=True)
got = []
for line in sys.stdin:
    got.append(line.strip())
    if '"rescan"' in line:
        print(json.dumps({"g": "jobs", "jobs": []}), flush=True)
print(json.dumps({"g": "bye", "why": "stdin EOF " + str(len(got))}), flush=True)
"""


class ProcessTests(unittest.TestCase):
    def test_spawn_stdin_protocol_and_stop(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        clock = Clock(time.time())
        cfg = {"host": "srv", "gpu_idle_alert_min": 20, "gpu_gpm": True}
        argvs = []

        def popen(argv, **kw):
            argvs.append(argv)
            return subprocess.Popen([sys.executable, "-I", "-u", "-c", FAKE_SUP], **kw)

        m = G.GpuMonitor(lambda: dict(cfg), tmp.name, clock=clock, popen=popen)
        m.tick()
        proc = m._proc
        self.assertIsNotNone(proc)
        end = time.time() + 10
        while time.time() < end and not m._cards:
            time.sleep(0.05)
        self.assertEqual(m.summary()["state"], "running")
        self.assertEqual(list(m._cards), ["7/n/0"])
        self.assertEqual(m._noise, 1)
        m.rescan()
        end = time.time() + 10
        while time.time() < end and m._cards:
            time.sleep(0.05)
        self.assertEqual(m._cards, {})
        # gpm 变了 → 重启（关 stdin、等退出、再起）
        cfg["gpu_gpm"] = False
        m.tick()
        self.assertEqual(proc.poll(), 0)
        self.assertEqual(len(argvs), 2)
        self.assertIn(R.SUPERVISOR_MARK + " 0 2", argvs[1][-1])
        p2 = m._proc
        m.stop()
        self.assertIsNotNone(p2.poll())
        self.assertIsNone(m._proc)

    def test_fake_mode(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        clock = Clock()
        cfg = {"host": "h", "fake": True, "gpu_idle_alert_min": 20, "gpu_gpm": True}
        n = _Notifier()
        m = G.GpuMonitor(lambda: dict(cfg), tmp.name, notifier=n, clock=clock,
                         popen=lambda *a, **k: self.fail("fake 模式不应 ssh"))
        m.tick()
        snap = m.snapshot()
        self.assertEqual([j["state"] for j in snap["jobs"]], ["starting", "starting"])
        for _ in range(10):
            clock.adv(1)
            m.tick()
        snap = m.snapshot()
        self.assertEqual([(j["jobid"], j["name"], j["nodes"], j["ngpus"], j["state"]) for j in snap["jobs"]],
                         [("900001", "fake-train", "node01", 4, "running"), ("900002", "fake-eval", "node02", 1, "running")])
        g = snap["jobs"][0]["gpus"]
        self.assertEqual(len(g), 4)
        self.assertGreaterEqual(len(g[0]["history"]["t"]), 290)       # 补了 10 分钟历史
        self.assertEqual((g[2]["util"], g[2]["fb_used_mb"], g[2]["procs"]), (0, 4, []))
        self.assertIsNotNone(g[0]["tensor"])
        self.assertEqual(g[0]["procs"][0]["name"], "python")
        self.assertEqual(g[2]["idle_since"], clock.t - 10 + 3 - 19 * 60)   # 回拨到 阈值 − 1 分钟
        self.assertEqual(m.summary()["alerts"], [])
        for _ in range(70):
            clock.adv(1)
            m.tick()
        al = m.summary()["alerts"]
        self.assertEqual(len(al), 1)
        self.assertEqual((al[0]["jobid"], al[0]["gpus"], al[0]["ngpus"]), ("900001", [2], 4))
        self.assertEqual(n.calls, ["gpu"])
        self.assertEqual(m.summary()["idle"], 1)
        m.stop()


# ============================================================================ HTTP 路由
class GpuRouteTests(TS.Base):
    def setUp(self):
        super().setUp()
        self.clock = Clock(time.time())
        self.cfg = {"host": "h", "fake": True, "gpu_idle_alert_min": 20, "gpu_gpm": True}
        d = pathlib.Path(self.tmp.name) / "gpu"
        self.gm = G.GpuMonitor(lambda: dict(self.cfg), d, clock=self.clock)
        self.gm.tick()
        self.srv.gpumon = self.gm

    def test_queue_controls(self):
        post = lambda **kw: self.req("POST", "/api/gpu/queue", {"jobid": "900001", **kw})
        get = lambda: self.req("GET", "/api/gpu")[1]
        a, b = get()["jobs"]
        self.assertIsNone(b["queue"])
        self.assertFalse(a["queue"]["alive"])
        self.assertEqual((get()["queue_running"], get()["queue_waiting"]), (1, 2))
        for body in [dict(op="oops"), dict(op="start", jobid="x;"), dict(op="hold", task="1234567"),
                     dict(op="cancel", task=True), dict(op="rename", task=12, value="a\nb"),
                     dict(op="prio", task=12, value=True), dict(op="prio", task=13, value=100),
                     dict(op="reserve", value=[64]), dict(op="unreserve", value=[False])]:
            self.assertErr(post(**body), 400)
        for body in [dict(op="start"), dict(op="prio", task=13, value="top"),
                     dict(op="reserve", value=[2]), dict(op="hold", task="14"), dict(op="cancel", task=12)]:
            self.assertTrue(post(**body)[1]["ok"])
        queue = get()["jobs"][0]["queue"]
        self.assertTrue(queue["alive"])
        self.assertEqual(queue["config"]["reserved"], [2])
        self.assertEqual(next(t for t in queue["tasks"] if t["seq"] == 13)["position"], 1)
        self.assertEqual((get()["queue_running"], get()["queue_waiting"]), (0, 1))
        path = "/api/gpu/queue/log?jobid=900001&task=13"
        self.assertIn("#13", self.req("GET", path)[1]["log"])
        self.assertErr(self.req("GET", path + "&n=201"), 400)
        self.srv.gpumon = None
        self.assertErr(post(op="start"), 404)
        self.assertErr(self.req("GET", path), 404)

    def test_queue_session_link(self):
        from types import SimpleNamespace
        self.mgr._lock = threading.Lock()
        self.mgr._sessions = {"a": SimpleNamespace(sid="a", lock=threading.Lock(),
                              claude_ids=["previous", "current"], display_title=lambda: "关联会话")}
        self.gm._jobs["900001"].queue.data["tasks"][0]["session_id"] = "previous"
        tasks = self.req("GET", "/api/gpu")[1]["jobs"][0]["queue"]["tasks"]
        self.assertEqual((tasks[0]["ccr_sid"], tasks[0]["ccr_title"]), ("a", "关联会话"))
        self.assertIsNone(tasks[1]["ccr_sid"])

    def test_queue_remote(self):
        from unittest.mock import patch
        import shlex
        self.cfg["fake"] = False
        def call(**kw):
            return self.gm.queue_request(dict(jobid="900001", **kw))
        with patch.object(G.remote, "run_remote", return_value=(0, '{"ok":true}', "")) as run:
            name = "名字 ' $x ; echo"
            call(op="rename", task=1, value=name)
            argv = run.call_args.args[1]
            self.assertEqual(shlex.split(shlex.join(argv)), argv)
            self.assertEqual(argv[-3:], ["--", "1", name])
            self.assertIn("--by", argv)
            self.assertEqual(run.call_args.kwargs["timeout"], 30)
            call(op="prio", task="1", value=-1)
            self.assertEqual(run.call_args.args[1][-1], "=-1")
            call(op="prio", task="1", value="-1")
            self.assertEqual(run.call_args.args[1][-1], "-1")
            call(op="start")
            self.assertEqual(run.call_args.kwargs["timeout"], 90)
            run.return_value = (0, json.dumps(dict(ok=True, log="中"*40000)), "")
            result = self.gm.queue_request(dict(jobid="900001", task=1), logs=True)
            self.assertLessEqual(len(json.dumps(result, ensure_ascii=False).encode()), 65536)
            run.return_value = (1, '{"ok":false,"msg":"任务已结束"}', "")
            self.assertEqual(call(op="cancel", task=1)["msg"], "任务已结束")

    def test_routes(self):
        st, js, _, _ = self.req("GET", "/api/gpu/summary")
        self.assertEqual(st, 200)
        self.assertEqual(set(js), {"enabled", "state", "error", "alert_min", "idle", "alerts", "queue_running", "queue_waiting"})
        st, js, _, _ = self.req("GET", "/api/gpu?window=60")
        self.assertEqual(st, 200)
        self.assertEqual(len(js["jobs"]), 2)
        self.assertEqual(js["interval"], 2)
        self.assertErr(self.req("GET", "/api/gpu?window=abc"), 400)
        self.assertErr(self.req("GET", "/api/gpu?since=nan"), 400)
        self.assertErr(self.req("GET", "/api/gpu/nope"), 404)
        st, js, _, _ = self.req("POST", "/api/gpu/mute", {"jobid": "900001", "muted": True})
        self.assertEqual((st, js), (200, {"ok": True}))
        self.assertTrue([j for j in self.req("GET", "/api/gpu")[1]["jobs"] if j["jobid"] == "900001"][0]["muted"])
        self.assertErr(self.req("POST", "/api/gpu/mute", {"jobid": "x;rm", "muted": True}), 400)
        self.assertErr(self.req("POST", "/api/gpu/mute", {"jobid": "1", "muted": 1}), 400)
        st, js, _, _ = self.req("POST", "/api/gpu/rescan", {})
        self.assertEqual((st, js), (200, {"ok": True}))
        self.assertErr(self.req("GET", "/api/gpu/summary", auth=False), 401)
        self.assertErr(self.req("POST", "/api/gpu/rescan", {}, auth=False), 401)

    def test_without_monitor(self):
        self.srv.gpumon = None
        st, js, _, _ = self.req("GET", "/api/gpu/summary")
        self.assertEqual((st, js["enabled"], js["state"]), (200, False, "off"))
        st, js, _, _ = self.req("GET", "/api/gpu")
        self.assertEqual((st, js["jobs"]), (200, []))
        self.assertErr(self.req("POST", "/api/gpu/rescan", {}), 404)

    def test_config_post_pokes(self):
        pokes = []
        self.gm.poke = lambda: pokes.append(1)
        st, js, _, _ = self.req("POST", "/api/config", {"gpu_idle_alert_min": 30})
        self.assertEqual((st, js["gpu_idle_alert_min"]), (200, 30))
        self.assertEqual(len(pokes), 1)
        self.assertErr(self.req("POST", "/api/config", {"gpu_idle_alert_min": 3}), 400)
        self.req("POST", "/api/config", {"notify_enabled": True})
        self.assertEqual(len(pokes), 1)


# ============================================================================ 提示音挂钩
class NotifyHookTests(unittest.TestCase):
    def test_alert_sound(self):
        from ccr import notify as N
        played = []
        cfg = {"notify_enabled": True, "notify_sound": "Blow"}
        n = N.Notifier(lambda: dict(cfg), play=lambda p: played.append(p) or True)
        if not os.path.exists(os.path.join(N.SOUND_DIR, "Blow.aiff")):
            self.skipTest("没有系统声音")
        self.assertTrue(n.alert_sound("gpu").endswith("Blow.aiff"))
        self.assertEqual(len(played), 1)
        cfg["notify_enabled"] = False
        self.assertIsNone(n.alert_sound("gpu"))
        cfg.update(notify_enabled=True, notify_dry_run=True)
        self.assertIsNotNone(n.alert_sound("gpu"))
        self.assertEqual(len(played), 1)      # --no-sound：只记日志


if __name__ == "__main__":
    unittest.main()
