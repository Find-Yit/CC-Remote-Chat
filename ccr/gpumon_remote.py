"""GPU 监控的远端部分（SPEC §16）：登录节点上的「总管」supervisor + 计算节点作业 step 里的采样器。

- 远端代码全部在 REMOTE_SCRIPT 常量里（只用标准库，兼容 python3.6+，**不写任何文件**、只读）。
  本模块在导入时把同一份 REMOTE_SCRIPT exec 到私有命名空间，导出其中的纯函数（dmon / query-gpu / compute-apps /
  squeue 的解析），本地单测与远端执行用的是完全相同的代码（与 ccr/history.py 同一做法）。
- 传输：REMOTE_SCRIPT 经 zlib + base64 变成一个只含 [A-Za-z0-9+/=] 的参数（shlex.quote 不会膨胀），
  远端用一行引导代码 BOOT 解码后 exec：
      ssh … "bash -lc 'exec python3 -I -u -c <BOOT> <b64> ccr-gpumon-supervisor <gpm> <interval>'"
  总管再把**同一个** <b64> 原样交给 srun（argv 列表、不经 shell）：
      srun --jobid=J --overlap -N n -n n --ntasks-per-node=1 -J ccr-gpumon python3 -I -u -c <BOOT> <b64> ccr-gpumon-sampler …
  argv 里的 ccr-gpumon-supervisor / ccr-gpumon-sampler 是标记，便于 pgrep 核对清理结果。
- 协议：每行一个 JSON 对象，固定带 "g" 键（bash -lc 的杂讯行一律忽略）：
    采样器 → 总管（总管转发时加 "j": jobid）
      {"g":"s","h":节点,"t":远端时间,"r":[{index, util, power_w, …}, …]}    一轮 dmon（每张卡一行）
      {"g":"i","h":节点,"t":…,"gpus":[{index,uuid,name,power_limit_w,fb_total_mb,throttle_mask,temp_margin_c}],
       "procs":[{uuid,pid,name,mem_mb}]}                                      每 15 秒一次的静态信息 + 进程
      {"g":"w","h":节点,"msg":中文}                                           告警（如驱动不支持 --gpm-metrics）
    总管 → 本机
      {"g":"hello","v":1,"pid":…}  {"g":"jobs","t":…,"jobs":[…]}  {"g":"step","j":…,"ev":"start|exit",…}
      {"g":"err","msg":中文}（squeue 失败等）
    本机 → 总管（stdin）：{"op":"hb"} 心跳（每 15 秒）、{"op":"rescan"} 立即重查 squeue。
- 退出（§16.3）：总管 stdin EOF 或 90 秒没收到心跳 → 关掉各 srun 的 stdin（采样器读到 EOF 自己退出），
  5 秒后 SIGTERM、再 5 秒 SIGKILL。采样器：stdin EOF、或 60 秒没收到总管的心跳（总管每 10 秒往 srun 的 stdin
  写一个换行；真机实测 srun 被 kill -9 时 step 不会自己结束，靠这个兜底）、stdout 写失败、运行满 12 小时 → 结束
  dmon 并退出。
"""
from __future__ import annotations

import base64
import shlex
import zlib
from typing import Any, Dict, List, Optional

__all__ = ["REMOTE_SCRIPT", "BOOT", "STEP_NAME", "SUPERVISOR_MARK", "SAMPLER_MARK", "script_blob",
           "build_supervisor_command", "decode_throttle", "THROTTLE_BITS",
           "DmonParser", "parse_num", "parse_query_csv", "bad_query_field", "parse_compute_apps",
           "parse_squeue_jobs", "gres_gpu_count", "gpu_jobs", "SQUEUE_FIELDS"]

REMOTE_SCRIPT = r'''
import json, os, pathlib, pwd, re, signal, socket, subprocess, sys, threading, time
from collections import deque

PROTO = 1
STEP_NAME = "ccr-gpumon"
SUPERVISOR_MARK = "ccr-gpumon-supervisor"
SAMPLER_MARK = "ccr-gpumon-sampler"
BOOT = ("import sys,zlib,base64;exec(compile(zlib.decompress(base64.b64decode(sys.argv[1])),"
        "'<ccr-gpumon>','exec'))")
GPM_METRICS = "1,2,3,5,6,7,9,10,11,12,13"
INFO_EVERY = 15            # 采样器：query-gpu + compute-apps 的间隔（秒）
SAMPLER_HB_TIMEOUT = 60    # 采样器：这么久没从 stdin 收到总管的心跳 → 退出
STEP_HB_EVERY = 10         # 总管：往每个 srun 的 stdin 写心跳的间隔
HB_TIMEOUT = 90            # 总管：这么久没收到本机心跳 → 清理退出
SCAN_EVERY = 60            # 总管：squeue 间隔
MAX_LIFE = 12 * 3600       # 采样器最长运行时间（到点退出，总管立即重开）
BACKOFF = (60, 120, 300)   # 采样 step 失败后的重试间隔
STOP_GRACE = 5             # 清理：关 stdin 后等这么久再 SIGTERM，再等这么久 SIGKILL
SQUEUE_FIELDS = "JobID:|,State:|,NumNodes:|,NodeList:|,TimeUsed:|,TimeLeft:|,tres-alloc:|,Name:"

# dmon 列名 → 字段名（按表头列名解析，不按列序号；不认识的列忽略）
DMON_COLS = {
    "gpu": "index", "pwr": "power_w", "gtemp": "temp_c", "mtemp": "mem_temp_c",
    "sm": "util", "mem": "mem_util", "mclk": "mem_clock_mhz", "pclk": "sm_clock_mhz", "fb": "fb_used_mb",
    "smutil": "sm_active", "smocc": "sm_occupancy", "mmaact": "tensor", "dfmat": "tensor_dfma",
    "hmmat": "tensor_hmma", "immat": "tensor_imma", "dram": "dram", "fp64": "fp64", "fp32": "fp32", "fp16": "fp16",
}
# query-gpu 字段（nvidia-smi 名 → 我们的键）；驱动不认识某字段时按 QUERY_ALTS 换旧名，或去掉（index 除外）
QUERY_FIELDS = (("index", "index"), ("uuid", "uuid"), ("name", "name"), ("power.limit", "power_limit_w"),
                ("memory.total", "fb_total_mb"), ("clocks_event_reasons.active", "throttle_mask"),
                ("temperature.gpu.tlimit", "temp_margin_c"))
QUERY_ALTS = {"clocks_event_reasons.active": "clocks_throttle_reasons.active"}
_BAD_FIELD_RE = re.compile(r'Field "([^"]+)" is not a valid field')
_JOBID_RE = re.compile(r"^\d{1,12}(_\d{1,8})?$")
_NA = ("", "-", "N/A", "[N/A]", "[Not Supported]", "Not Supported", "[Unknown Error]", "Unknown Error")


def parse_num(tok):
    """dmon / csv 的数值："-"、N/A 等 → None；整数优先，其次浮点；0x 开头按十六进制。"""
    if tok is None:
        return None
    s = str(tok).strip()
    if s in _NA:
        return None
    try:
        if s[:2].lower() == "0x":
            return int(s, 16)
        return int(s)
    except ValueError:
        pass
    try:
        v = float(s)
    except ValueError:
        return None
    if v != v or v in (float("inf"), float("-inf")):
        return None
    return v


class DmonParser:
    """nvidia-smi dmon 的流式解析：feed(一行) → 已完成的轮（list，每轮是 [每张卡的 dict]）。

    - 列名行（"# gpu pwr …"）定义列；单位行（"# Idx W …"）忽略；dmon 会周期性重印表头，重印时先交出当前轮。
    - 一轮结束：已知卡数（expect，来自 query-gpu）且收齐；或者同一张卡的序号再次出现（新一轮开始）。
    - 数据行比列名多 → 丢弃（计入 bad）；比列名少 → 缺的列视为没有（之后统一为 None）。
    """

    def __init__(self, expect=None):
        self.cols = None
        self.expect = expect
        self.cur = []
        self.seen = set()
        self.bad = 0

    def _flush(self):
        if not self.cur:
            return []
        rnd = self.cur
        self.cur, self.seen = [], set()
        return [rnd]

    def flush(self):
        return self._flush()

    def feed(self, line):
        s = (line or "").strip()
        if not s:
            return []
        if s.startswith("#"):
            toks = s[1:].split()
            if toks and toks[0].lower() == "gpu":
                self.cols = [t.lower() for t in toks]
                return self._flush()
            return []
        if self.cols is None:
            self.bad += 1
            return []
        toks = s.split()
        if len(toks) > len(self.cols):
            self.bad += 1
            return []
        row = {}
        for name, tok in zip(self.cols, toks):
            f = DMON_COLS.get(name)
            if f is not None:
                row[f] = parse_num(tok)
        idx = row.get("index")
        if not isinstance(idx, int) or isinstance(idx, bool) or idx < 0:
            self.bad += 1
            return []
        out = []
        if idx in self.seen:
            out = self._flush()
        self.cur.append(row)
        self.seen.add(idx)
        if self.expect and len(self.cur) >= self.expect:
            out += self._flush()
        return out


def bad_query_field(text):
    """nvidia-smi 报「Field "x" is not a valid field to query」时返回 x，否则 None。"""
    m = _BAD_FIELD_RE.search(text or "")
    return m.group(1) if m else None


def parse_query_csv(text, keys):
    """--query-gpu …  --format=csv,noheader,nounits 的输出 → [dict]（键 = keys）。
    name 里理论上可能有逗号：多出来的段并回 name；段数不够的行丢弃。throttle_mask 是十六进制。"""
    out = []
    keys = list(keys)
    for line in (text or "").splitlines():
        if not line.strip():
            continue
        parts = [p.strip() for p in line.split(",")]
        if len(parts) > len(keys) and "name" in keys:
            k = keys.index("name")
            extra = len(parts) - len(keys)
            parts = parts[:k] + [", ".join(parts[k:k + extra + 1])] + parts[k + extra + 1:]
        if len(parts) != len(keys):
            continue
        d = {}
        for k, v in zip(keys, parts):
            if k in ("uuid", "name"):
                d[k] = None if v in _NA else v[:200]
            else:
                d[k] = parse_num(v)
        if isinstance(d.get("index"), int):
            out.append(d)
    return out


def parse_compute_apps(text):
    """--query-compute-apps=gpu_uuid,pid,process_name,used_memory --format=csv,noheader,nounits → [dict]。
    进程名里可能有逗号：取第 3 段到倒数第 2 段拼回去。"""
    out = []
    for line in (text or "").splitlines():
        parts = [p.strip() for p in line.split(",")]
        if len(parts) < 4:
            continue
        pid = parse_num(parts[1])
        if not isinstance(pid, int):
            continue
        mem = parse_num(parts[-1].replace("MiB", "").strip())
        out.append({"uuid": parts[0][:80], "pid": pid, "name": ", ".join(parts[2:-1])[:200],
                    "mem_mb": mem if isinstance(mem, (int, float)) else None})
    return out


def gres_gpu_count(tres):
    """tres-alloc（cpu=40,mem=880G,node=1,billing=40,gres/gpu=4,gres/gpu:h200=4）里的 GPU 数：
    有 gres/gpu=N 用它，否则把各型号 gres/gpu:<型号>=N 加起来；没有 → 0。"""
    total = None
    typed = 0
    for part in (tres or "").split(","):
        k, _, v = part.partition("=")
        k = k.strip()
        n = parse_num(v)
        if not isinstance(n, int):
            continue
        if k == "gres/gpu":
            total = n
        elif k.startswith("gres/gpu:"):
            typed += n
    return total if total is not None else typed


def parse_squeue_jobs(text):
    """squeue -h -O <SQUEUE_FIELDS> 的输出（字段以 | 分隔，Name 在最后，名字里可以有 |）→ [dict]。"""
    jobs = []
    for line in (text or "").splitlines():
        if not line.strip():
            continue
        parts = line.split("|", 7)
        if len(parts) < 8:
            continue
        parts = [p.strip() for p in parts]
        jobid = parts[0]
        if not _JOBID_RE.match(jobid):
            continue
        nn = parse_num(parts[2])
        jobs.append({"jobid": jobid, "state": parts[1], "nnodes": nn if isinstance(nn, int) and nn > 0 else 1,
                     "nodes": parts[3][:200], "elapsed": parts[4][:40], "left": parts[5][:40],
                     "ngpus": gres_gpu_count(parts[6]), "name": parts[7][:200]})
    return jobs


def gpu_jobs(jobs):
    """只留 RUNNING 且分到了 GPU 的作业。"""
    return [j for j in jobs if j.get("state") == "RUNNING" and (j.get("ngpus") or 0) > 0]


class _Out:
    """按行写 JSON 到 stdout（线程安全）；写失败调用 on_fail 一次。"""

    def __init__(self, on_fail):
        self.lock = threading.Lock()
        self.on_fail = on_fail
        self.failed = False

    def raw(self, data):
        with self.lock:
            if self.failed:
                return False
            try:
                sys.stdout.buffer.write(data)
                sys.stdout.buffer.flush()
                return True
            except (OSError, ValueError):
                self.failed = True
        self.on_fail()
        return False

    def emit(self, obj):
        return self.raw((json.dumps(obj, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8"))


def _short_host():
    return socket.gethostname().split(".")[0][:128]


def _tail(dq, n=5):
    return "；".join(list(dq)[-n:])[-600:]


# ============================================================================ 采样器（作业 step 里）
def _run(argv, timeout):
    try:
        p = subprocess.run(argv, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                           timeout=timeout, universal_newlines=True)
        return p.returncode, p.stdout or "", p.stderr or ""
    except subprocess.TimeoutExpired:
        return 124, "", "超时（%ds）" % timeout
    except OSError as e:
        return 127, "", str(e)


def _query_info(fields):
    """query-gpu（字段不被支持时换旧名 / 去掉后重试）。返回 (rows, 实际可用的字段表, 出错说明)。"""
    fields = list(fields)
    err = ""
    for _ in range(len(fields) + 1):
        argv = ["nvidia-smi", "--query-gpu=" + ",".join(f for f, _k in fields), "--format=csv,noheader,nounits"]
        rc, out, err = _run(argv, 20)
        if rc == 0:
            return parse_query_csv(out, [k for _f, k in fields]), fields, None
        bad = bad_query_field(out + "\n" + err)
        if bad is None:
            break
        nf = []
        for f, k in fields:
            if f == bad:
                if f in QUERY_ALTS:
                    nf.append((QUERY_ALTS[f], k))
                elif k == "index":
                    nf.append((f, k))
                continue
            nf.append((f, k))
        if nf == fields:
            break
        fields = nf
    return [], fields, ("query-gpu 失败：" + (err or "").strip()[-300:])


def sampler_main(args):
    gpm = bool(args) and args[0] == "1"
    interval = int(args[1]) if len(args) > 1 else 2
    life = float(args[2]) if len(args) > 2 else MAX_LIFE
    host = _short_host()
    stop = threading.Event()
    st = {"last_in": time.time(), "why": None, "p": None, "expect": None}
    t0 = time.time()

    def quit_(why):
        if st["why"] is None:
            st["why"] = why
        stop.set()

    out = _Out(lambda: quit_("stdout 写失败"))

    def rd_stdin():
        try:
            while True:
                line = sys.stdin.buffer.readline()
                if not line:
                    break
                st["last_in"] = time.time()
        except (OSError, ValueError):
            pass
        quit_("stdin EOF")

    def watchdog():
        while not stop.is_set():
            now = time.time()
            if now - st["last_in"] > SAMPLER_HB_TIMEOUT:
                quit_("%d 秒没有收到总管心跳" % SAMPLER_HB_TIMEOUT)
            elif now - t0 > life:
                quit_("运行满 %d 秒" % life)
            stop.wait(1.0)
        p = st["p"]
        if p is not None and p.poll() is None:
            try:
                p.terminate()
            except OSError:
                pass

    def info_loop():
        fields = QUERY_FIELDS
        while not stop.is_set():
            rows, fields, err = _query_info(fields)
            if rows:
                st["expect"] = len(rows)
            rc, aout, aerr = _run(["nvidia-smi", "--query-compute-apps=gpu_uuid,pid,process_name,used_memory",
                                   "--format=csv,noheader,nounits"], 20)
            msg = {"g": "i", "h": host, "t": round(time.time(), 3), "gpus": rows,
                   "procs": parse_compute_apps(aout) if rc == 0 else []}
            if err:
                msg["err"] = err
            out.emit(msg)
            stop.wait(INFO_EVERY)

    for fn in (rd_stdin, watchdog, info_loop):
        threading.Thread(target=fn, daemon=True).start()

    use_gpm = gpm
    fails = 0
    try:
        while not stop.is_set():
            argv = ["nvidia-smi", "dmon", "-s", "pucm", "-d", str(interval)]
            if use_gpm:
                argv += ["--gpm-metrics", GPM_METRICS]
            errq = deque(maxlen=20)
            try:
                p = subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                     universal_newlines=True, bufsize=1)
            except OSError as e:
                out.emit({"g": "w", "h": host, "msg": "无法运行 nvidia-smi：%s" % e})
                sys.exit(3)
            st["p"] = p

            def drain(f=p.stderr, q=errq):
                for ln in f:
                    if ln.strip():
                        q.append(ln.strip()[:300])
            threading.Thread(target=drain, daemon=True).start()
            parser = DmonParser(st["expect"])
            rounds = 0
            for line in p.stdout:
                if st["expect"] and not parser.expect:
                    parser.expect = st["expect"]
                for rnd in parser.feed(line):
                    rounds += 1
                    out.emit({"g": "s", "h": host, "t": round(time.time(), 3),
                              "r": [{k: v for k, v in r.items() if v is not None} for r in rnd]})
                if stop.is_set():
                    break
            try:
                p.wait(5)
            except subprocess.TimeoutExpired:
                p.kill()
            if stop.is_set():
                break
            err = _tail(errq, 3)
            if rounds == 0 and use_gpm:
                use_gpm = False
                out.emit({"g": "w", "h": host, "msg": "nvidia-smi dmon 不支持 --gpm-metrics（%s），改为不采集张量核等 GPM 指标"
                          % (err or "rc=%s" % p.returncode)})
                continue
            fails = 0 if rounds > 30 else fails + 1
            out.emit({"g": "w", "h": host, "msg": "nvidia-smi dmon 退出（rc=%s）：%s" % (p.returncode, err)})
            if fails >= 5:
                sys.exit(3)
            stop.wait(5)
    finally:
        p = st["p"]
        if p is not None and p.poll() is None:
            try:
                p.kill()
            except OSError:
                pass
    sys.stderr.write("ccr-gpumon 采样器退出：%s\n" % (st["why"] or "dmon 结束"))
    sys.stderr.flush()


# ============================================================================ 总管（登录节点）
class _Step:
    def __init__(self, job):
        self.job = job
        self.proc = None
        self.started = 0.0
        self.got_data = False
        self.fails = 0
        self.retry_at = 0.0
        self.err = deque(maxlen=20)
        self.stopping = False


# §16.10 只转发面板需要的字段，不转发环境、完整 argv 或将来新增的私有字段。
def queue_fields(obj, fields):
    out = {}
    for key in fields.split():
        val = obj.get(key)
        if isinstance(val, str):
            out[key] = val[:512]
        elif isinstance(val, list):
            out[key] = [i for i in val[:64] if type(i) is int]
        elif val is None or isinstance(val, (int, float)):
            out[key] = val
    return out


def queue_poll(home, jid, cache, out):
    if not re.fullmatch(r"[0-9]+(?:_[0-9]+)?", jid):
        return
    path = home / "jobs" / jid / "state.json"
    try:
        stat = path.stat()
        stamp = (stat.st_mtime_ns, stat.st_size)
        if cache.get(jid) == stamp:
            return
        with path.open("rb") as f:
            data = json.load(f)
        state = queue_fields(data, "v job version updated_at")
        state["daemon"] = queue_fields(data.get("daemon") or {}, "host pid started_at heartbeat stopping error")
        state["config"] = queue_fields(data.get("config") or {},
            "free_grace_s reserve_after_min busy_mem_mib threads_per_gpu reserved")
        state["gpus"] = [queue_fields(g, "index uuid mem_used_mib mem_total_mib util state task foreign_pids free_since usable usable_in_s")
                         for g in data.get("gpus", [])[:64]]
        tasks = data.get("tasks", [])
        state["queue_running"] = sum(t.get("state") == "running" for t in tasks)
        state["queue_waiting"] = sum(t.get("state") == "waiting" for t in tasks)
        tasks = sorted(tasks, key=lambda t: ({"running": 0, "waiting": 1, "held": 2}.get(t.get("state"), 3),
                                              t.get("position") or 0))
        state["tasks"] = [queue_fields(t, "seq uid name note session_id by priority gpus assigned state position reason reserving submitted_at started_at ended_at rc cmd cwd")
                          for t in tasks[:60]]
    except FileNotFoundError:
        if jid in cache and cache[jid] is None:
            return
        stamp = state = None
    except (OSError, ValueError, TypeError, AttributeError, RecursionError):
        return
    cache[jid] = stamp
    out.emit({"g": "q", "j": jid, "state": state})


def supervisor_main(args, blob):
    gpm = "1" if args and args[0] == "1" else "0"
    interval = str(int(args[1])) if len(args) > 1 else "2"
    life = str(int(float(args[2]))) if len(args) > 2 else str(MAX_LIFE)
    stop = threading.Event()
    rescan = threading.Event()
    reread = threading.Event()
    st = {"hb": time.time(), "why": None}

    def quit_(why):
        if st["why"] is None:
            st["why"] = why
        stop.set()

    out = _Out(lambda: quit_("stdout 写失败"))
    try:
        user = pwd.getpwuid(os.getuid()).pw_name
    except KeyError:
        user = os.environ.get("USER") or ""

    def rd_stdin():
        try:
            while True:
                line = sys.stdin.buffer.readline()
                if not line:
                    break
                st["hb"] = time.time()
                try:
                    msg = json.loads(line.decode("utf-8", "replace"))
                except ValueError:
                    continue
                if isinstance(msg, dict) and msg.get("op") == "rescan":
                    rescan.set()
                if isinstance(msg, dict) and msg.get("op") == "queue":
                    reread.set()
        except (OSError, ValueError):
            pass
        quit_("stdin EOF")

    threading.Thread(target=rd_stdin, daemon=True).start()
    steps = {}

    def reader(step, f):
        jid = step.job["jobid"]
        for raw in iter(f.readline, b""):
            s = raw.strip()
            if not s.startswith(b'{"g"'):
                continue
            try:
                msg = json.loads(s.decode("utf-8", "replace"))
            except ValueError:
                continue
            if not isinstance(msg, dict):
                continue
            msg["j"] = jid
            if msg.get("g") == "s":
                step.got_data = True
            out.emit(msg)

    def err_reader(step, f):
        for raw in iter(f.readline, b""):
            s = raw.decode("utf-8", "replace").strip()
            if s:
                step.err.append(s[:300])

    def start_step(step):
        job = step.job
        n = str(max(1, int(job.get("nnodes") or 1)))
        argv = ["srun", "--jobid=" + job["jobid"], "--overlap", "-N", n, "-n", n, "--ntasks-per-node=1",
                "-J", STEP_NAME, "python3", "-I", "-u", "-c", BOOT, blob, SAMPLER_MARK, gpm, interval, life]
        step.err.clear()
        step.got_data = False
        step.stopping = False
        try:
            step.proc = subprocess.Popen(argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        except OSError as e:
            step.proc = None
            step.fails += 1
            step.retry_at = time.time() + BACKOFF[min(step.fails - 1, len(BACKOFF) - 1)]
            out.emit({"g": "step", "j": job["jobid"], "ev": "exit", "rc": None, "err": "无法运行 srun：%s" % e,
                      "retry_in": BACKOFF[min(step.fails - 1, len(BACKOFF) - 1)]})
            return
        step.started = time.time()
        threading.Thread(target=reader, args=(step, step.proc.stdout), daemon=True).start()
        threading.Thread(target=err_reader, args=(step, step.proc.stderr), daemon=True).start()
        out.emit({"g": "step", "j": job["jobid"], "ev": "start", "t": round(step.started, 3)})

    def stop_procs(procs):
        """关 stdin（采样器读到 EOF 自己退出、srun 随之结束）→ 等 STOP_GRACE 秒 → SIGTERM → 再等 → SIGKILL。"""
        for p in procs:
            try:
                p.stdin.close()
            except (OSError, ValueError):
                pass
        for sig in (None, signal.SIGTERM, signal.SIGKILL):
            if sig is not None:
                for p in procs:
                    if p.poll() is None:
                        try:
                            p.send_signal(sig)
                        except OSError:
                            pass
            end = time.time() + STOP_GRACE
            while time.time() < end and any(p.poll() is None for p in procs):
                time.sleep(0.1)
            if all(p.poll() is not None for p in procs):
                return

    def stop_step_async(step):
        step.stopping = True
        if step.proc is not None:
            threading.Thread(target=stop_procs, args=([step.proc],), daemon=True).start()

    def scan():
        rc, sout, serr = _run(["squeue", "-u", user, "-h", "-t", "RUNNING", "-O", SQUEUE_FIELDS], 45)
        if rc != 0:
            out.emit({"g": "err", "msg": "squeue 失败（rc=%s）：%s" % (rc, (serr or sout).strip()[-300:])})
            return None
        return gpu_jobs(parse_squeue_jobs(sout))

    home = pathlib.Path.home() / ".gpuq"
    cache = {}
    next_queue = 0
    try:
        with (home / "VERSION").open("r") as f:
            version = f.read(64).strip() or None
    except (OSError, ValueError):
        version = None
    out.emit({"g": "hello", "gpuq": version, "v": PROTO, "pid": os.getpid(), "py": sys.version.split()[0]})
    next_scan = 0.0
    next_hb = 0.0
    try:
        while not stop.is_set():
            now = time.time()
            if now - st["hb"] > HB_TIMEOUT:
                quit_("%d 秒没有收到本机心跳" % HB_TIMEOUT)
                break
            if rescan.is_set() or now >= next_scan:
                rescan.clear()
                next_scan = now + SCAN_EVERY
                jobs = scan()
                if jobs is not None:
                    out.emit({"g": "jobs", "t": round(now, 3), "jobs": jobs})
                    cur = {j["jobid"]: j for j in jobs}
                    for jid in list(steps):
                        if jid not in cur:
                            cache.pop(jid, None)
                            stop_step_async(steps.pop(jid))
                    for jid, j in cur.items():
                        if jid in steps:
                            steps[jid].job = j
                        else:
                            steps[jid] = _Step(j)
            now = time.time()
            if now >= next_queue or reread.is_set():
                reread.clear()
                next_queue = now + 2
                for jid in steps:
                    queue_poll(home, jid, cache, out)
            for jid, step in steps.items():
                p = step.proc
                if p is not None and p.poll() is not None:
                    rc = p.returncode
                    ran = now - step.started
                    step.proc = None
                    if rc == 0 and ran >= float(life) * 0.9:
                        step.fails = 0
                        step.retry_at = now
                        delay = 0
                    else:
                        step.fails = 1 if (step.got_data and ran > 600) else step.fails + 1
                        delay = BACKOFF[min(step.fails - 1, len(BACKOFF) - 1)]
                        step.retry_at = now + delay
                    time.sleep(0.2)   # 让 stderr 读完
                    out.emit({"g": "step", "j": jid, "ev": "exit", "rc": rc, "err": _tail(step.err),
                              "ran": round(ran, 1), "retry_in": delay})
                if step.proc is None and now >= step.retry_at:
                    start_step(step)
            if now >= next_hb:
                next_hb = now + STEP_HB_EVERY
                for step in steps.values():
                    if step.proc is not None and step.proc.poll() is None:
                        try:
                            step.proc.stdin.write(b"\n")
                            step.proc.stdin.flush()
                        except (OSError, ValueError):
                            pass
            stop.wait(1.0)
            if rescan.is_set():
                continue
    finally:
        procs = [s.proc for s in steps.values() if s.proc is not None]
        stop_procs(procs)
        try:
            out.emit({"g": "bye", "why": st["why"] or "退出"})
        except Exception:
            pass


def _entry(argv):
    # argv = ['-c', <b64>, <标记>, 参数…]
    mode = argv[2] if len(argv) > 2 else ""
    # SIGPIPE 保持 Python 默认的忽略：stdout 断了是 OSError → 走正常的清理（关 srun 的 stdin 等）
    if mode == SUPERVISOR_MARK:
        signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))   # 走 finally 清理
        supervisor_main(argv[3:], argv[1])
    elif mode == SAMPLER_MARK:
        sampler_main(argv[3:])
    else:
        sys.stderr.write("ccr-gpumon：未知模式 %r\n" % mode)
        sys.exit(2)


if __name__ == "__main__":
    _entry(sys.argv)
'''

# 本地 exec 同一份脚本，导出纯函数（__name__ 不是 "__main__"，不会执行 _entry）。
_NS: Dict[str, Any] = {"__name__": "ccr_gpumon_remote_lib"}
exec(compile(REMOTE_SCRIPT, "<ccr.gpumon_remote.REMOTE_SCRIPT>", "exec"), _NS)

BOOT: str = _NS["BOOT"]
STEP_NAME: str = _NS["STEP_NAME"]
SUPERVISOR_MARK: str = _NS["SUPERVISOR_MARK"]
SAMPLER_MARK: str = _NS["SAMPLER_MARK"]
SQUEUE_FIELDS: str = _NS["SQUEUE_FIELDS"]
DmonParser = _NS["DmonParser"]
parse_num = _NS["parse_num"]
parse_query_csv = _NS["parse_query_csv"]
bad_query_field = _NS["bad_query_field"]
parse_compute_apps = _NS["parse_compute_apps"]
parse_squeue_jobs = _NS["parse_squeue_jobs"]
gres_gpu_count = _NS["gres_gpu_count"]
gpu_jobs = _NS["gpu_jobs"]

# 远端 sshd 用 `$SHELL -c <命令>` 执行，单个参数上限 128 KiB（与 agent_link.MAX_REMOTE_COMMAND 相同）
MAX_REMOTE_COMMAND = 120 * 1024

_blob_cache: Dict[str, str] = {}


def script_blob() -> str:
    """REMOTE_SCRIPT 的 zlib + base64（只含 [A-Za-z0-9+/=]，作为 argv 传给远端、shlex.quote 不膨胀）。"""
    b = _blob_cache.get("b")
    if b is None:
        b = base64.b64encode(zlib.compress(REMOTE_SCRIPT.encode("utf-8"), 9)).decode("ascii")
        _blob_cache["b"] = b
    return b


def build_supervisor_command(gpm: bool, interval: int = 2, max_life: Optional[int] = None) -> str:
    """传给 ssh 的远端命令字符串：bash -lc（squeue / srun 只在登录 shell 里有）里 exec 总管。两层 shlex.quote。"""
    interval = int(interval)
    if not 1 <= interval <= 60:
        raise ValueError("采样间隔不合法")
    args = [SUPERVISOR_MARK, "1" if gpm else "0", str(interval)]
    if max_life is not None:
        args.append(str(int(max_life)))
    inner = "exec python3 -I -u -c %s %s %s" % (shlex.quote(BOOT), shlex.quote(script_blob()),
                                                 " ".join(shlex.quote(a) for a in args))
    cmd = "bash -lc " + shlex.quote(inner)
    if len(cmd.encode("utf-8")) > MAX_REMOTE_COMMAND:
        raise ValueError("GPU 监控远端命令过长（%d 字节）" % len(cmd.encode("utf-8")))
    return cmd


# ---------------------------------------------------------------- 限速原因（本地）
# nvidia-smi clocks_event_reasons（旧名 clocks_throttle_reasons）的位 → 英文名（前端翻成中文）
THROTTLE_BITS = ((0x1, "idle"), (0x2, "app_clock"), (0x4, "sw_power_cap"), (0x8, "hw_slowdown"),
                 (0x10, "sync_boost"), (0x20, "sw_thermal"), (0x40, "hw_thermal"), (0x80, "hw_power_brake"),
                 (0x100, "display_clock"))


def decode_throttle(mask) -> Optional[List[str]]:
    """限速位 → 英文名列表（按位序）；mask 不是整数（不支持 / 没数据）→ None；未知位忽略。"""
    if not isinstance(mask, int) or isinstance(mask, bool) or mask < 0:
        return None
    return [name for bit, name in THROTTLE_BITS if mask & bit]
