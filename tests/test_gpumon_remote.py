"""GPU 监控远端脚本（ccr/gpumon_remote.py，SPEC §16）：解析纯函数（真机录的 fixtures/gpu，已脱敏）、命令构造，
以及在本机用假的 squeue / srun / nvidia-smi 端到端跑一遍总管 + 采样器（stdin EOF 后清理干净）。"""
import json
import os
import pathlib
import shlex
import subprocess
import sys
import tempfile
import textwrap
import threading
import time
import unittest

from ccr import gpumon_remote as R

FIX = pathlib.Path(__file__).resolve().parent.parent / "fixtures" / "gpu"


def fx(name):
    return (FIX / name).read_text(encoding="utf-8")


def feed_all(parser, text):
    out = []
    for line in text.splitlines():
        out += parser.feed(line)
    return out


class DmonTests(unittest.TestCase):
    def test_gpm_4gpu_rounds(self):
        p = R.DmonParser()
        rounds = feed_all(p, fx("dmon_gpm_4gpu.txt")) + p.flush()
        self.assertEqual(len(rounds), 5)
        self.assertTrue(all(len(r) == 4 for r in rounds))
        self.assertEqual(p.bad, 0)
        r0 = rounds[0][0]
        self.assertEqual((r0["index"], r0["power_w"], r0["temp_c"], r0["util"], r0["fb_used_mb"]), (0, 154, 37, 0, 73093))
        # 前两轮 GPM 列是 "-" → None；第三轮起有值
        self.assertIsNone(rounds[0][1]["tensor"])
        self.assertIsNone(rounds[1][1]["sm_active"])
        g1 = rounds[2][1]
        self.assertEqual((g1["sm_active"], g1["sm_occupancy"], g1["tensor"], g1["tensor_hmma"], g1["dram"], g1["fp32"]),
                         (97, 18, 53, 53, 22, 3))
        self.assertEqual(rounds[2][3]["util"], 0)
        self.assertEqual(rounds[2][3]["fb_used_mb"], 4)
        # 不认识的列（enc / dec / bar1 / gract …）不出现
        self.assertNotIn("enc", g1)
        self.assertNotIn("gract", g1)

    def test_expect_flushes_immediately(self):
        p = R.DmonParser(expect=4)
        lines = fx("dmon_gpm_4gpu.txt").splitlines()
        got = []
        for i, line in enumerate(lines):
            got += p.feed(line)
            if i == 5:   # 2 行表头 + 4 行数据：第一轮收齐就交出（不用等下一轮的第一行）
                self.assertEqual(len(got), 1)
        self.assertEqual(len(got), 5)

    def test_header_reprint_and_column_names(self):
        text = fx("dmon_gpm_4gpu.txt")
        head = text.splitlines()[:2]
        # 重印表头（真机约每 44 行一次）：先交出当前轮
        lines = text.splitlines()[:4] + head + text.splitlines()[6:8]
        p = R.DmonParser()
        rounds = feed_all(p, "\n".join(lines))
        self.assertEqual([len(r) for r in rounds], [2])
        self.assertEqual(len(p.flush()), 1)

    def test_column_order_independent(self):
        # 按表头列名解析：换个顺序照样对
        text = "# gpu sm pwr\n# Idx % W\n 0 55 300\n 1 - 72\n"
        p = R.DmonParser(expect=2)
        rounds = feed_all(p, text)
        self.assertEqual(rounds, [[{"index": 0, "util": 55, "power_w": 300}, {"index": 1, "util": None, "power_w": 72}]])

    def test_short_and_long_rows(self):
        text = "# gpu pwr gtemp sm\n# Idx W C %\n 0 100 40\n 1 1 2 3 4 5\n 2 - - -\n"
        p = R.DmonParser()
        rounds = feed_all(p, text) + p.flush()
        self.assertEqual(p.bad, 1)                         # 比列名多的行丢弃
        self.assertEqual(rounds[0][0], {"index": 0, "power_w": 100, "temp_c": 40})   # 缺列 = 没有该键
        self.assertEqual(rounds[0][1], {"index": 2, "power_w": None, "temp_c": None, "util": None})

    def test_rows_before_header_and_noise(self):
        p = R.DmonParser()
        self.assertEqual(p.feed(" 0 1 2"), [])
        self.assertEqual(p.feed(""), [])
        self.assertEqual(p.bad, 1)
        p.feed("# gpu pwr")
        self.assertEqual(p.feed("abc 12"), [])
        self.assertEqual(p.bad, 2)

    def test_nogpm_1gpu(self):
        p = R.DmonParser()
        rounds = feed_all(p, fx("dmon_nogpm_1gpu.txt")) + p.flush()
        self.assertEqual(len(rounds), 3)            # 单卡：序号重复即一轮
        self.assertEqual(rounds[1][0]["util"], 100)
        self.assertNotIn("tensor", rounds[0][0])

    def test_unknown_metric_column(self):
        # 驱动不认识的 GPM 编号：列名 "id=99"，值 "-"；不影响其它列
        p = R.DmonParser(expect=4)
        rounds = feed_all(p, fx("dmon_unknown_metric.txt"))
        self.assertEqual(len(rounds), 1)
        self.assertEqual(rounds[0][0]["util"], 100)

    def test_parse_num(self):
        self.assertEqual(R.parse_num("12"), 12)
        self.assertEqual(R.parse_num("700.00"), 700.0)
        self.assertEqual(R.parse_num("0x0000000000000004"), 4)
        for s in ("-", "N/A", "[N/A]", "[Not Supported]", "", "abc", "nan", None):
            self.assertIsNone(R.parse_num(s), s)


class QueryTests(unittest.TestCase):
    KEYS = ["index", "uuid", "name", "power_limit_w", "fb_total_mb", "throttle_mask", "temp_margin_c"]

    def test_query_gpu(self):
        rows = R.parse_query_csv(fx("query_gpu_4gpu.csv"), self.KEYS)
        self.assertEqual(len(rows), 4)
        self.assertEqual(rows[1], {"index": 1, "uuid": "GPU-00000001-0000-0000-0000-000000000000",
                                   "name": "NVIDIA H100 80GB HBM3", "power_limit_w": 700.0, "fb_total_mb": 81559,
                                   "throttle_mask": 4, "temp_margin_c": 7})
        self.assertEqual(rows[3]["throttle_mask"], 1)

    def test_old_throttle_name(self):
        rows = R.parse_query_csv(fx("query_gpu_throttle_oldname.csv"), ["index", "throttle_mask"])
        self.assertEqual([r["throttle_mask"] for r in rows], [0, 4, 4, 1])

    def test_bad_field(self):
        self.assertEqual(R.bad_query_field(fx("query_gpu_bad_field.txt")), "bogus_field.x")
        self.assertIsNone(R.bad_query_field("ok"))

    def test_name_with_comma_and_na(self):
        rows = R.parse_query_csv("0, GPU-1, Foo, Bar GPU, [N/A], 100, [Not Supported], 5\nbad\n",
                                 ["index", "uuid", "name", "power_limit_w", "fb_total_mb", "throttle_mask",
                                  "temp_margin_c"])
        self.assertEqual(rows, [{"index": 0, "uuid": "GPU-1", "name": "Foo, Bar GPU", "power_limit_w": None,
                                 "fb_total_mb": 100, "throttle_mask": None, "temp_margin_c": 5}])

    def test_compute_apps(self):
        apps = R.parse_compute_apps(fx("compute_apps.csv"))
        self.assertEqual(len(apps), 3)
        self.assertEqual(apps[0], {"uuid": "GPU-00000000-0000-0000-0000-000000000000", "pid": 41000, "name": "python",
                                   "mem_mb": 73084})
        # 带单位（没加 nounits）、名字里有逗号
        apps = R.parse_compute_apps("GPU-x, 12, a, b, 100 MiB\nNo running processes found\n")
        self.assertEqual(apps, [{"uuid": "GPU-x", "pid": 12, "name": "a, b", "mem_mb": 100}])

    def test_decode_throttle(self):
        self.assertEqual(R.decode_throttle(0), [])
        self.assertEqual(R.decode_throttle(4), ["sw_power_cap"])
        self.assertEqual(R.decode_throttle(0x1 | 0x20 | 0x40 | 0x1000), ["idle", "sw_thermal", "hw_thermal"])
        self.assertEqual(R.decode_throttle(0x1ff), [n for _b, n in R.THROTTLE_BITS])
        for bad in (None, "4", True, -1, 1.5):
            self.assertIsNone(R.decode_throttle(bad))


class SqueueTests(unittest.TestCase):
    def test_fixture(self):
        jobs = R.parse_squeue_jobs(fx("squeue_O.txt"))
        self.assertEqual([j["jobid"] for j in jobs], ["900101", "900102", "900103"])
        self.assertEqual(jobs[0], {"jobid": "900101", "state": "RUNNING", "nnodes": 1, "nodes": "node01",
                                   "elapsed": "57:32", "left": "3-23:02:28", "ngpus": 4, "name": "train"})
        self.assertEqual(jobs[2]["ngpus"], 1)

    def test_filter_multinode_and_odd_names(self):
        text = ("1|RUNNING|2|node[01-02]|1:00|2:00|cpu=8,node=2,gres/gpu=16|multi|name\n"
                "2|PENDING|1||0:00|1:00|gres/gpu=4|pend\n"
                "3|RUNNING|1|node05|1:00|2:00|cpu=4,mem=10G,node=1|cpu-only\n"
                "4_7|RUNNING|1|node06|1:00|2:00|gres/gpu:a100=2,gres/gpu:h200=1|arr\n"
                "bad|RUNNING|1|x|1|1|gres/gpu=1|x\n"
                "5|RUNNING\n")
        jobs = R.parse_squeue_jobs(text)
        self.assertEqual([j["jobid"] for j in jobs], ["1", "2", "3", "4_7"])
        self.assertEqual(jobs[0]["name"], "multi|name")
        self.assertEqual(jobs[0]["nnodes"], 2)
        self.assertEqual(jobs[0]["nodes"], "node[01-02]")
        self.assertEqual(jobs[3]["ngpus"], 3)        # 只有带型号的条目：加起来
        g = R.gpu_jobs(jobs)
        self.assertEqual([j["jobid"] for j in g], ["1", "4_7"])

    def test_gres_count(self):
        self.assertEqual(R.gres_gpu_count("cpu=40,mem=880G,node=1,billing=40,gres/gpu=4,gres/gpu:h200=4"), 4)
        self.assertEqual(R.gres_gpu_count(""), 0)
        self.assertEqual(R.gres_gpu_count("gres/gpu=x"), 0)


class CommandTests(unittest.TestCase):
    def test_supervisor_command(self):
        cmd = R.build_supervisor_command(True, 2)
        self.assertTrue(cmd.startswith("bash -lc "))
        inner = shlex.split(cmd)[2]
        argv = shlex.split(inner)
        self.assertEqual(argv[:5], ["exec", "python3", "-I", "-u", "-c"])
        self.assertEqual(argv[5], R.BOOT)
        self.assertEqual(argv[6], R.script_blob())
        self.assertEqual(argv[7:], [R.SUPERVISOR_MARK, "1", "2"])
        self.assertLess(len(cmd), R.MAX_REMOTE_COMMAND)
        self.assertEqual(shlex.split(shlex.split(R.build_supervisor_command(False, 2))[2])[-2:], ["0", "2"])
        with self.assertRaises(ValueError):
            R.build_supervisor_command(True, 0)

    def test_blob_roundtrip(self):
        import base64
        import zlib
        self.assertEqual(zlib.decompress(base64.b64decode(R.script_blob())).decode("utf-8"), R.REMOTE_SCRIPT)
        self.assertRegex(R.script_blob(), r"^[A-Za-z0-9+/=]+$")

    def test_queue_files(self):
        from unittest.mock import Mock
        with tempfile.TemporaryDirectory() as tmp:
            home = pathlib.Path(tmp) / ".gpuq"
            state = home / "jobs/900001/state.json"
            state.parent.mkdir(parents=True)
            out, cache = Mock(), {}
            poll = lambda: R._NS["queue_poll"](home, "900001", cache, out)
            poll()
            poll()
            self.assertEqual(out.emit.call_count, 1)
            state.write_text(json.dumps(dict(tasks=[dict(name="x"*800, state="waiting", env="secret")]*65)))
            poll()
            poll()
            msg = out.emit.call_args.args[0]
            self.assertEqual(msg["g"], "q")
            self.assertEqual(len(msg["state"]["tasks"]), 60)
            self.assertEqual(msg["state"]["queue_waiting"], 65)
            self.assertNotIn("secret", str(msg))
            state.write_text("{")
            poll()
            self.assertEqual(out.emit.call_count, 2)
            state.write_text('{"tasks":[]}')
            poll()
            state.unlink()
            poll()
            self.assertEqual(out.emit.call_count, 4)
            self.assertIsNone(out.emit.call_args.args[0]["state"])

    def test_remote_script_is_readonly(self):
        # 远端不写文件：脚本里不出现 open(…, "w")、os.remove 之类
        self.assertNotRegex(R.REMOTE_SCRIPT, r"(?<![\w.])open\(")
        for bad in ("os.remove", "os.unlink", "mkdir", "shutil", "scancel", "os.environ["):
            self.assertNotIn(bad, R.REMOTE_SCRIPT, bad)
        compile(R.REMOTE_SCRIPT, "<remote>", "exec")


# ============================================================================ 端到端（假 squeue / srun / nvidia-smi）
FAKE_SQUEUE = """#!/usr/bin/env python3
import sys
sys.stdout.write(open(%(sq)r).read())
"""
FAKE_SRUN = """#!/usr/bin/env python3
import os, sys
a = sys.argv[1:]
with open(%(log)r, "a") as f:
    f.write(repr(a) + "\\n")
i = a.index("-J")
assert a[i + 1] == "ccr-gpumon"
assert "--overlap" in a
rest = a[i + 2:]
with open(%(pids)r, "a") as f:
    f.write("%%d\\n" %% os.getpid())
os.execvp(rest[0], rest)
"""
FAKE_SMI = """#!/usr/bin/env python3
import sys, time
a = sys.argv[1:]
FIX = %(fix)r
if a and a[0] == "dmon":
    lines = open(FIX + "/dmon_gpm_4gpu.txt").read().splitlines()
    print(lines[0]); print(lines[1]); sys.stdout.flush()
    while True:
        for ln in lines[2:]:
            print(ln)
        sys.stdout.flush()
        time.sleep(0.3)
elif any(x.startswith("--query-gpu") for x in a):
    sys.stdout.write(open(FIX + "/query_gpu_4gpu.csv").read())
elif any(x.startswith("--query-compute-apps") for x in a):
    sys.stdout.write(open(FIX + "/compute_apps.csv").read())
"""


class EndToEndTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        d = pathlib.Path(self.tmp.name)
        self.bin = d / "bin"
        self.bin.mkdir()
        sq = d / "squeue.txt"
        sq.write_text("900101|RUNNING|1|node01|1:00|2:00|gres/gpu=4|train\n"
                      "900102|RUNNING|1|node02|1:00|2:00|cpu=4|cpu-only\n", encoding="utf-8")
        self.log = d / "srun.log"
        self.pids = d / "pids"
        py = sys.executable
        for name, src in (("squeue", FAKE_SQUEUE % {"sq": str(sq)}),
                          ("srun", FAKE_SRUN % {"log": str(self.log), "pids": str(self.pids)}),
                          ("nvidia-smi", FAKE_SMI % {"fix": str(FIX)})):
            p = self.bin / name
            p.write_text(src.replace("#!/usr/bin/env python3", "#!" + py), encoding="utf-8")
            p.chmod(0o755)
        os.symlink(py, self.bin / "python3")

    def tearDown(self):
        self.tmp.cleanup()

    def test_supervisor_sampler_and_cleanup(self):
        home = pathlib.Path(self.tmp.name) / ".gpuq"
        home.mkdir()
        (home / "VERSION").write_text("1.0")
        env = dict(os.environ, HOME=self.tmp.name, PATH=str(self.bin) + os.pathsep + os.environ.get("PATH", ""))
        argv = [sys.executable, "-I", "-u", "-c", R.BOOT, R.script_blob(), R.SUPERVISOR_MARK, "1", "2"]
        p = subprocess.Popen(argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env)
        msgs = []
        done = threading.Event()

        def rd():
            for line in p.stdout:
                try:
                    msgs.append(json.loads(line))
                except ValueError:
                    pass
            done.set()
        threading.Thread(target=rd, daemon=True).start()
        p.stdin.write(b'{"op":"hb"}\n')
        p.stdin.flush()
        end = time.time() + 20
        while time.time() < end:
            if any(m.get("g") == "s" for m in msgs) and any(m.get("g") == "i" for m in msgs):
                break
            time.sleep(0.1)
        kinds = [m.get("g") for m in msgs]
        self.assertEqual(kinds[0], "hello")
        self.assertEqual(msgs[0]["gpuq"], "1.0")
        self.assertIn(dict(g="q", j="900101", state=None), msgs)
        jobs = [m for m in msgs if m.get("g") == "jobs"][0]["jobs"]
        self.assertEqual([j["jobid"] for j in jobs], ["900101"])     # 没有 GPU 的作业不开 step
        s = [m for m in msgs if m.get("g") == "s"][0]
        self.assertEqual(s["j"], "900101")
        self.assertEqual([r["index"] for r in s["r"]], [0, 1, 2, 3])
        info = [m for m in msgs if m.get("g") == "i"][0]
        self.assertEqual(len(info["gpus"]), 4)
        self.assertEqual(len(info["procs"]), 3)
        srun_argv = eval(self.log.read_text().splitlines()[0])   # noqa: S307  测试自己写的 repr
        self.assertEqual(srun_argv[:9], ["--jobid=900101", "--overlap", "-N", "1", "-n", "1", "--ntasks-per-node=1",
                                         "-J", "ccr-gpumon"])
        self.assertIn(R.SAMPLER_MARK, srun_argv)
        # 关 stdin → 总管清理（关各 srun 的 stdin → 采样器退出）→ bye → 退出
        p.stdin.close()
        self.assertEqual(p.wait(15), 0)
        self.assertTrue(done.wait(5))
        self.assertEqual(msgs[-1].get("g"), "bye")
        self.assertIn("stdin EOF", msgs[-1].get("why"))
        time.sleep(0.5)
        for pid in [int(x) for x in self.pids.read_text().split()]:
            with self.assertRaises(OSError, msg="采样器进程 %d 还在" % pid):
                os.kill(pid, 0)
        p.stderr.close()
        p.stdout.close()


if __name__ == "__main__":
    unittest.main()
