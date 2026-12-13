"""服务器 Slurm 作业的 GPU 监控 + 后台空闲提醒（SPEC §16）。

- 远端：一条长连 ssh（remote.ssh_base_argv，复用 ControlMaster）在登录节点上运行「总管」，总管给每个带 GPU 的
  RUNNING 作业开一个常驻采样 step（srun --overlap -J ccr-gpumon，nvidia-smi dmon 每 2 秒一轮），见 ccr/gpumon_remote.py。
  stdin 发心跳 / rescan，stdout 收 JSON 行。**完全不碰 claude**：不发键、不读写 ~/.claude*；远端只读、不写文件。
- 何时运行：config.host 非空，且（gpu_idle_alert_min > 0，或最近 VIEW_TTL 秒内有人调用过 GET /api/gpu）。
  否则关掉总管的 stdin（远端自己清理 step）。fake 模式（config.fake）不 ssh，用假数据源（FakeSource）。
- 数据：每张卡（key = <jobid>/<node>/<index>）保留最近 HISTORY_SEC 秒的历史；时间一律用**本机收到的时间**
  （真机实测计算节点与登录节点的时钟差十几秒，用远端时间会让「since」与空闲计时错位）。
- 空闲判定（IdleTracker，纯逻辑）：util（dmon 的 sm 列）60 秒滑动均值 < 5% = 空闲；idle_since = 这段连续空闲的起点
  （不早于开始看到这张卡的时刻）；均值 ≥ 5% → None；数据中断 > 5 分钟 → 重新计时。
- 提醒（collect_alerts，纯逻辑）：同一作业同一节点上同一时刻越过阈值的卡合并成一条 Alert；每段空闲只提醒一次；
  静音的作业不提醒、不计数。新 Alert 写 INFO 日志、经 Notifier.alert_sound 放提示音（总开关 notify_enabled、
  GPU 提醒自身 60 秒最多一次、--no-sound 只记日志）。
- 静音：<data>/gpu.json {"muted": {"<jobid>": <最近一次看到该作业的时间>}}，作业消失 7 天后清理；原子写。
- 线程：一个后台线程每秒 tick（启停、心跳、看门狗、提醒、fake 出数）；ssh 的 stdout / stderr 各一个读线程。
  HTTP 线程只读快照（锁内拷贝），不做任何阻塞操作（启动 ssh 在后台线程里）。
"""
from __future__ import annotations

import collections
import copy
import re
import json
import logging
import math
import os
import pathlib
import signal
import subprocess
import threading
import time
from typing import Any, Callable, Dict, List, Optional

from . import config as ccr_config
from . import gpumon_remote as R
from . import remote

log = logging.getLogger("ccr.gpumon")

INTERVAL = 2                 # 采样间隔（秒，固定）
HISTORY_SEC = 1800           # 每张卡保留的历史（秒）
VIEW_TTL = 120.0             # 最近这么久有人 GET /api/gpu 就保持运行
HB_EVERY = 15.0              # 往总管 stdin 写心跳的间隔
WATCHDOG = 150.0             # 这么久没从总管收到任何行 → 当作断了，重连
BACKOFF = (5.0, 15.0, 60.0, 300.0)   # ssh / 总管失败后的重连间隔
STOP_WAIT = 5.0              # 停止：关 stdin 后最多等这么久，再杀 ssh
IDLE_UTIL = 5.0              # 60 秒均值低于这个 % = 空闲
IDLE_WINDOW = 60.0
IDLE_GAP_RESET = 300.0       # 数据中断这么久 → 重新计时
MAX_ALERTS = 20
ALERT_SOUND_GAP = 60.0
MUTE_KEEP = 7 * 86400        # 静音的作业从 squeue 消失这么久后清理
WINDOW_DEFAULT, WINDOW_MIN, WINDOW_MAX = 600, 60, 1800
ALERT_MIN_RANGE = (5, 240)
MAX_LINE = 4 * 1024 * 1024

# /api/gpu 每张卡的数值字段（dmon 一轮里的字段；没有 = None）
SAMPLE_FIELDS = ("util", "mem_util", "power_w", "temp_c", "mem_temp_c", "fb_used_mb", "sm_clock_mhz",
                 "mem_clock_mhz", "sm_active", "sm_occupancy", "tensor", "tensor_hmma", "tensor_imma",
                 "tensor_dfma", "dram", "fp16", "fp32", "fp64")
GPM_FIELDS = ("sm_active", "sm_occupancy", "tensor", "tensor_hmma", "tensor_imma", "tensor_dfma", "dram",
              "fp16", "fp32", "fp64")
HIST_FIELDS = ("util", "tensor", "sm_active", "power_w", "temp_c", "fb_used_mb")


# ============================================================================ 配置
def validate_alert_min(v) -> int:
    """config.json 的 gpu_idle_alert_min：0（关闭后台提醒）或 5–240 的整数分钟。"""
    if isinstance(v, bool) or not isinstance(v, (int, float)) or v != v or int(v) != v:
        raise ValueError("必须是整数分钟（0 = 关闭，或 %d–%d）" % ALERT_MIN_RANGE)
    v = int(v)
    if v != 0 and not (ALERT_MIN_RANGE[0] <= v <= ALERT_MIN_RANGE[1]):
        raise ValueError("取值 0（关闭）或 %d–%d 分钟" % ALERT_MIN_RANGE)
    return v


def _alert_min(cfg: dict) -> int:
    try:
        return validate_alert_min(cfg.get("gpu_idle_alert_min", 20))
    except ValueError:
        return 20


def _num(v):
    if isinstance(v, bool) or not isinstance(v, (int, float)):
        return None
    if isinstance(v, float) and (v != v or math.isinf(v)):
        return None
    return v


# ============================================================================ 空闲判定（纯逻辑）
class IdleTracker:
    """一张卡的空闲判定（§16.4）。update(t, util) 每次采样调用，返回当前 idle_since（None = 不空闲）。"""

    __slots__ = ("win", "idle_since", "first_seen", "last_t")

    def __init__(self):
        self.win: collections.deque = collections.deque()   # (t, util)
        self.idle_since: Optional[float] = None
        self.first_seen: Optional[float] = None
        self.last_t: Optional[float] = None

    def update(self, t: float, util) -> Optional[float]:
        if self.last_t is not None and t - self.last_t > IDLE_GAP_RESET:
            self.win.clear()               # 数据中断太久：重新计时（中断前的空闲不算）
            self.idle_since = None
            self.first_seen = None
        if self.first_seen is None:
            self.first_seen = t
        self.last_t = t
        u = _num(util)
        if u is None:
            return self.idle_since          # 这一轮没有利用率：保持原判定
        self.win.append((t, float(u)))
        while self.win and self.win[0][0] <= t - IDLE_WINDOW:
            self.win.popleft()
        mean = sum(x for _t, x in self.win) / len(self.win)
        if mean < IDLE_UTIL:
            if self.idle_since is None:
                self.idle_since = max(self.win[0][0], self.first_seen)
        else:
            self.idle_since = None
        return self.idle_since

    def touch_gap(self, now: float) -> Optional[float]:
        """没有新数据时（tick 里）：中断超过 IDLE_GAP_RESET → 不再算空闲（数据回来后重新计时）。"""
        if self.last_t is not None and now - self.last_t > IDLE_GAP_RESET:
            self.idle_since = None
        return self.idle_since


def collect_alerts(now: float, cards, alert_min: int, muted) -> List[dict]:
    """越过阈值、这段空闲还没提醒过的卡 → 按 (jobid, node) 合并成 Alert（不含 id/t），并把这些卡标记为已提醒。

    cards：可迭代的卡对象，要有 jobid / node / index / idle_since / alerted（已提醒的那段空闲的 idle_since）属性，
    以及 job_name、node_gpus（该作业在该节点上的卡数）。muted：静音的 jobid 集合。纯逻辑（只改 card.alerted）。"""
    if not alert_min or alert_min <= 0:
        return []
    groups: Dict[tuple, list] = {}
    for c in cards:
        if c.idle_since is None:
            c.alerted = None
            continue
        if c.alerted is not None and c.alerted != c.idle_since:
            c.alerted = None                 # 新的一段空闲
        if c.jobid in muted or c.alerted is not None:
            continue
        if now - c.idle_since >= alert_min * 60:
            groups.setdefault((c.jobid, c.node), []).append(c)
    out = []
    for (jobid, node), cs in sorted(groups.items()):
        cs.sort(key=lambda c: c.index)
        for c in cs:
            c.alerted = c.idle_since
        out.append({"jobid": jobid, "name": cs[0].job_name, "node": node, "gpus": [c.index for c in cs],
                    "ngpus": cs[0].node_gpus, "idle_min": int(min(now - c.idle_since for c in cs) // 60)})
    return out


# ============================================================================ 静音
class MuteStore:
    """<data>/gpu.json：{"muted": {"<jobid>": <最近一次看到该作业（或静音）的时间>}}。"""

    def __init__(self, path: pathlib.Path, clock: Callable[[], float] = time.time):
        self.path = pathlib.Path(path)
        self._clock = clock
        self._lock = threading.Lock()
        self.muted: Dict[str, float] = {}
        self._saved: Dict[str, float] = {}
        try:
            with open(self.path, "r", encoding="utf-8") as f:
                raw = json.load(f)
            m = raw.get("muted") if isinstance(raw, dict) else None
            if isinstance(m, dict):
                for k, v in m.items():
                    try:
                        remote.validate_jobid(k)
                    except ValueError:
                        continue
                    if _num(v) is not None:
                        self.muted[k] = float(v)
        except (OSError, ValueError):
            pass
        self._saved = dict(self.muted)

    def _save_locked(self) -> None:
        try:
            ccr_config.atomic_write_json(self.path, {"muted": dict(self.muted)})
            self._saved = dict(self.muted)
        except OSError as e:
            log.warning("GPU 监控：保存静音设置失败：%s", e)

    def ids(self) -> set:
        with self._lock:
            return set(self.muted)

    def set(self, jobid: str, on: bool) -> None:
        with self._lock:
            if on:
                self.muted[jobid] = self._clock()
            elif jobid in self.muted:
                del self.muted[jobid]
            else:
                return
            self._save_locked()

    def seen(self, present) -> None:
        """squeue 里看到的作业：刷新时间；不在的、超过 MUTE_KEEP 的清理。只在有清理或时间旧了一天以上时写盘。"""
        now = self._clock()
        with self._lock:
            dirty = False
            for j in list(self.muted):
                if j in present:
                    self.muted[j] = now
                    if now - self._saved.get(j, 0) > 86400:
                        dirty = True
                elif now - self.muted[j] > MUTE_KEEP:
                    del self.muted[j]
                    dirty = True
            if dirty:
                self._save_locked()


# ============================================================================ 卡与作业
class _Card:
    __slots__ = ("key", "jobid", "node", "index", "uuid", "name", "power_limit_w", "fb_total_mb", "temp_margin_c",
                 "throttle", "procs", "t", "vals", "hist", "tracker", "idle_since", "alerted", "job_name",
                 "node_gpus")

    def __init__(self, jobid: str, node: str, index: int):
        self.key = "%s/%s/%d" % (jobid, node, index)
        self.jobid, self.node, self.index = jobid, node, index
        self.uuid = self.name = None
        self.power_limit_w = self.fb_total_mb = self.temp_margin_c = None
        self.throttle = None
        self.procs: list = []
        self.t: Optional[float] = None
        self.vals: dict = {}
        self.hist: collections.deque = collections.deque()   # (t, util, tensor, sm_active, power_w, temp_c, fb_used_mb)
        self.tracker = IdleTracker()
        self.idle_since: Optional[float] = None
        self.alerted: Optional[float] = None
        self.job_name = ""
        self.node_gpus = 0

    def add_sample(self, t: float, row: dict) -> None:
        self.t = t
        self.vals = {k: _num(row.get(k)) for k in SAMPLE_FIELDS}
        self.hist.append((t,) + tuple(self.vals.get(k) for k in HIST_FIELDS))
        while self.hist and self.hist[0][0] < t - HISTORY_SEC:
            self.hist.popleft()
        self.idle_since = self.tracker.update(t, self.vals.get("util"))

    def view(self, since: Optional[float], start: float, gpm: bool) -> dict:
        d = {"key": self.key, "node": self.node, "index": self.index, "uuid": self.uuid, "name": self.name,
             "t": self.t}
        for k in SAMPLE_FIELDS:
            d[k] = None if (not gpm and k in GPM_FIELDS) else self.vals.get(k)
        d["power_limit_w"] = self.power_limit_w
        d["fb_total_mb"] = self.fb_total_mb
        d["temp_margin_c"] = self.temp_margin_c
        d["throttle"] = list(self.throttle) if self.throttle is not None else None
        d["procs"] = [dict(p) for p in self.procs]
        d["idle_since"] = self.idle_since
        h = {k: [] for k in ("t",) + HIST_FIELDS}
        for row in self.hist:
            t = row[0]
            if (since is not None and t <= since) or t < start:
                continue
            h["t"].append(t)
            for i, k in enumerate(HIST_FIELDS):
                v = row[i + 1]
                h[k].append(None if (not gpm and k in GPM_FIELDS) else v)
        d["history"] = h
        return d


class _Job:
    __slots__ = ("jobid", "name", "nodes", "nnodes", "queue", "ngpus", "elapsed", "left", "state", "error", "started_at")

    def __init__(self, info: dict):
        self.queue = QueueState()
        self.jobid = info["jobid"]
        self.state = "starting"
        self.error = None
        self.started_at = None
        self.update(info)

    def update(self, info: dict) -> None:
        self.name = str(info.get("name") or "")
        self.nodes = str(info.get("nodes") or "")
        self.nnodes = int(info.get("nnodes") or 1)
        self.ngpus = int(info.get("ngpus") or 0)
        self.elapsed = str(info.get("elapsed") or "")
        self.left = str(info.get("left") or "")


# ============================================================================ 假数据（--fake）
FAKE_JOBS = (
    {"jobid": "900001", "name": "fake-train", "nodes": "node01", "nnodes": 1, "ngpus": 4},
    {"jobid": "900002", "name": "fake-eval", "nodes": "node02", "nnodes": 1, "ngpus": 1},
)
FAKE_IDLE = ("900001", "node01", 2)   # 恒 0%、显存 4 MB 的那张卡


def _fmt_dur(sec: float) -> str:
    sec = int(max(0, sec))
    d, r = divmod(sec, 86400)
    h, r = divmod(r, 3600)
    m, s = divmod(r, 60)
    if d:
        return "%d-%02d:%02d:%02d" % (d, h, m, s)
    if h:
        return "%d:%02d:%02d" % (h, m, s)
    return "%d:%02d" % (m, s)


class FakeSource:
    """假的总管：产生与真实总管相同格式的消息（经 GpuMonitor._handle 进入，与真实数据走同一条路）。"""
    START_DELAY = 3.0     # 模拟 srun 进入作业（真机约 1–2 秒，首个 GPM 值约 5 秒）
    PREFILL = 600.0       # 启动时补 10 分钟历史，前端一打开就有曲线

    def __init__(self, clock: Callable[[], float]):
        self._clock = clock
        self.t0 = clock()
        self.next_t: Optional[float] = None
        self.next_info = 0.0
        self.prefilled = False

    def _rows(self, jobid: str, node: str, n: int, t: float) -> list:
        rows = []
        for i in range(n):
            if (jobid, node, i) == FAKE_IDLE:
                rows.append({"index": i, "power_w": 72, "temp_c": 29, "mem_temp_c": 38, "util": 0, "mem_util": 0,
                             "mem_clock_mhz": 2619, "sm_clock_mhz": 345, "fb_used_mb": 4, "sm_active": 0,
                             "sm_occupancy": 0, "tensor": 0, "tensor_dfma": 0, "tensor_hmma": 0, "tensor_imma": 0,
                             "dram": 0, "fp64": 0, "fp32": 0, "fp16": 0})
                continue
            ph = i * 1.7 + (0.5 if jobid == "900002" else 0.0)
            w = 0.5 + 0.5 * math.sin(t / 37.0 + ph)          # 0..1 慢起伏
            j = 0.5 + 0.5 * math.sin(t / 5.0 + ph * 3)        # 0..1 快抖动
            util = int(round(70 + 30 * w)) if jobid == "900001" else int(round(20 + 75 * w))
            sm = int(round(util * (0.55 + 0.35 * j)))
            tensor = int(round(sm * (0.4 + 0.3 * w)))
            power = int(round(180 + 500 * w * (util / 100.0)))
            rows.append({"index": i, "power_w": power, "temp_c": int(round(38 + 30 * w)),
                         "mem_temp_c": int(round(40 + 18 * w)), "util": util, "mem_util": int(round(20 + 40 * j)),
                         "mem_clock_mhz": 2619, "sm_clock_mhz": int(round(1400 + 500 * j)),
                         "fb_used_mb": 60000 + 1000 * i + int(500 * j), "sm_active": sm,
                         "sm_occupancy": int(round(sm * 0.2)), "tensor": tensor, "tensor_dfma": 0,
                         "tensor_hmma": tensor, "tensor_imma": 0, "dram": int(round(15 + 25 * j)),
                         "fp64": 0, "fp32": int(round(3 * j)), "fp16": 0})
        return rows

    def _info(self, jobid: str, node: str, n: int, t: float) -> dict:
        gpus, procs = [], []
        for i in range(n):
            uuid = "GPU-%s-0000-0000-0000-%012d" % (jobid[-6:].rjust(8, "0"), i)
            idle = (jobid, node, i) == FAKE_IDLE
            mask = 0x1 if idle else (0x4 if int(t / 30 + i) % 3 == 0 else 0)
            gpus.append({"index": i, "uuid": uuid, "name": "NVIDIA H100 80GB HBM3", "power_limit_w": 700.0,
                         "fb_total_mb": 81559, "throttle_mask": mask, "temp_margin_c": 60 if idle else 18 + 5 * i})
            if not idle:
                procs.append({"uuid": uuid, "pid": 41000 + int(jobid[-2:]) * 10 + i, "name": "python",
                              "mem_mb": 60000 + 1000 * i})
        return {"g": "i", "j": jobid, "h": node, "t": t, "gpus": gpus, "procs": procs}

    def jobs_msg(self, now: float) -> dict:
        jobs = []
        for j in FAKE_JOBS:
            el = now - self.t0 + (3600 * 5 if j["jobid"] == "900001" else 1200)
            jobs.append(dict(j, state="RUNNING", elapsed=_fmt_dur(el), left=_fmt_dur(86400 * 2 - el)))
        return {"g": "jobs", "t": now, "jobs": jobs}

    def poll(self, now: float) -> list:
        """到点就产生消息（每 INTERVAL 秒一轮；每 15 秒一次 info）。返回 [(本机时间, msg)]。"""
        out = []
        if now - self.t0 < self.START_DELAY:
            return out
        first = not self.prefilled
        if first:
            self.prefilled = True
            t = now - self.PREFILL
            while t < now:
                for j in FAKE_JOBS:
                    out.append((t, {"g": "s", "j": j["jobid"], "h": j["nodes"], "t": t,
                                    "r": self._rows(j["jobid"], j["nodes"], j["ngpus"], t)}))
                t += INTERVAL
            self.next_t = now
        if self.next_t is not None and now >= self.next_t:
            do_info = first or now >= self.next_info
            if do_info:
                self.next_info = now + 15.0
            for j in FAKE_JOBS:
                if do_info:
                    out.append((now, self._info(j["jobid"], j["nodes"], j["ngpus"], now)))
                out.append((now, {"g": "s", "j": j["jobid"], "h": j["nodes"], "t": now,
                                  "r": self._rows(j["jobid"], j["nodes"], j["ngpus"], now)}))
            self.next_t = now + INTERVAL
        return out


# ============================================================================ 监控
class GpuMonitor:
    def __init__(self, get_config: Callable[[], dict], data_dir, *, notifier=None,
                 clock: Callable[[], float] = time.time, popen: Optional[Callable] = None,
                 interval: float = 1.0):
        self._get_config = get_config
        self.data_dir = pathlib.Path(data_dir)
        self.notifier = notifier
        self._clock = clock
        self._popen = popen or subprocess.Popen
        self.interval = float(interval)
        self.mutes = MuteStore(self.data_dir / "gpu.json", clock=clock)
        self._lock = threading.Lock()
        self._wlock = threading.Lock()
        self._wake = threading.Event()
        self._stopping = False
        self._thread: Optional[threading.Thread] = None
        # 连接
        self._proc = None
        self._proc_key = None          # (host, gpm, fake)：变了就重启
        self._fake: Optional[FakeSource] = None
        self._state = "off"
        self._error: Optional[str] = None
        self._fails = 0
        self._retry_at = 0.0
        self._last_rx = 0.0
        self._last_hb = 0.0
        self._stderr: collections.deque = collections.deque(maxlen=30)
        self._noise = 0
        self._last_view = -1e18
        # 数据
        self._gpuq = None
        self._jobs: Dict[str, _Job] = {}
        self._cards: Dict[str, _Card] = {}
        self._alerts: list = []
        self._last_alert_id = 0
        self._last_sound = -1e18
        self._fake_backdated = False
        self.history: list = []        # 调试 / 测试：最近的启停与提醒记录

    # ------------------------------------------------------------ 生命周期
    def start(self) -> "GpuMonitor":
        if self._thread is None:
            self._thread = threading.Thread(target=self._loop, name="ccr-gpumon", daemon=True)
            self._thread.start()
        return self

    def poke(self) -> None:
        """设置变了 / 有人来看：让后台线程马上 tick。没有后台线程时直接 tick。"""
        if self._thread is None:
            self.tick()
        else:
            self._wake.set()

    def stop(self) -> None:
        """后端退出：停后台线程、关总管（关 stdin → 等 → 杀 ssh）。"""
        self._stopping = True
        self._wake.set()
        t = self._thread
        if t is not None and t is not threading.current_thread():
            t.join(3.0)
        self._shutdown_proc("后端退出")

    def _loop(self) -> None:
        while not self._stopping:
            try:
                self.tick()
            except Exception:  # noqa: BLE001  监控出错不能影响后端
                log.exception("GPU 监控出错")
            self._wake.wait(self.interval)
            self._wake.clear()

    def _note(self, what: str, **kw) -> None:
        self.history.append(dict(kw, what=what, t=self._clock()))
        del self.history[:-50]

    # ------------------------------------------------------------ 判断
    def _cfg(self) -> dict:
        try:
            return dict(self._get_config() or {})
        except Exception:  # noqa: BLE001
            return {}

    @staticmethod
    def enabled_in(cfg: dict) -> bool:
        return bool((cfg.get("host") or "").strip())

    def _want(self, cfg: dict, now: float) -> bool:
        if not self.enabled_in(cfg):
            return False
        return _alert_min(cfg) > 0 or now - self._last_view < VIEW_TTL

    def tick(self) -> None:
        if self._stopping:
            return
        cfg = self._cfg()
        now = self._clock()
        want = self._want(cfg, now)
        key = ((cfg.get("host") or "").strip(), cfg.get("gpu_gpm", True) is not False, bool(cfg.get("fake")))
        running = self._proc is not None or self._fake is not None
        if running and (not want or key != self._proc_key):
            self._shutdown_proc("设置已变" if want else "不需要监控")
            running = False
            if want:
                self._retry_at = 0.0
        if want and not running and now >= self._retry_at:
            self._spawn(cfg, key, now)
        elif not want:
            with self._lock:
                if self._state != "off":
                    self._state, self._error = "off", None
                    self._fails = 0
                    self._retry_at = 0.0
                    self._clear_data_locked()
        if self._fake is not None:
            for t, msg in self._fake.poll(now):
                self._handle(msg, t)
            self._fake_backdate(cfg, now)
        elif self._proc is not None:
            self._check_proc(now)
        sound = None
        with self._lock:
            for c in self._cards.values():
                c.idle_since = c.tracker.touch_gap(now)
            new = collect_alerts(now, self._cards.values(), _alert_min(cfg), self.mutes.ids())
            for a in new:
                aid = max(int(now * 1000), self._last_alert_id + 1)
                self._last_alert_id = aid
                a = dict(a, id=aid, t=now)
                self._alerts.append(a)
                del self._alerts[:-MAX_ALERTS]
                log.info("GPU 空闲提醒：作业 %s（%s）节点 %s：GPU %s 已空闲 %d 分钟（共 %d 张）", a["jobid"], a["name"],
                         a["node"], ",".join(str(g) for g in a["gpus"]), a["idle_min"], a["ngpus"])
                self._note("alert", jobid=a["jobid"], gpus=a["gpus"])
                if now - self._last_sound >= ALERT_SOUND_GAP:
                    self._last_sound = now
                    sound = a
        if sound is not None and self.notifier is not None:
            fn = getattr(self.notifier, "alert_sound", None)
            if callable(fn):
                try:
                    fn("gpu")
                except Exception:  # noqa: BLE001
                    log.exception("GPU 提醒提示音出错")

    def _fake_backdate(self, cfg: dict, now: float) -> None:
        """fake：2 号卡的 idle_since 回拨到 (阈值 − 1 分钟)，前端自测约 1 分钟就能看到一次提醒。"""
        if self._fake_backdated:
            return
        key = "%s/%s/%d" % FAKE_IDLE
        with self._lock:
            c = self._cards.get(key)
            if c is None or c.idle_since is None:
                return
            n = _alert_min(cfg) or 20
            t = now - (n - 1) * 60
            c.tracker.idle_since = c.tracker.first_seen = min(t, c.idle_since)
            c.idle_since = c.tracker.idle_since
            self._fake_backdated = True

    # ------------------------------------------------------------ 进程
    def _spawn(self, cfg: dict, key, now: float) -> None:
        with self._lock:
            self._state, self._error = "starting", None
            self._last_rx = now
            self._last_hb = 0.0
            self._stderr.clear()
            for j in self._jobs.values():
                j.state, j.error, j.started_at = "starting", None, None
        self._proc_key = key
        if cfg.get("fake"):
            self._fake = FakeSource(self._clock)
            self._fake_backdated = False
            self._handle({"g": "hello", "v": 1, "pid": 0}, now)
            self._handle(self._fake.jobs_msg(now), now)
            for j in FAKE_JOBS:
                self._handle({"g": "step", "j": j["jobid"], "ev": "start", "t": now}, now)
            log.info("GPU 监控（演示模式）：已启动假数据源")
            self._note("start", fake=True)
            return
        try:
            argv = remote.ssh_base_argv(cfg) + [R.build_supervisor_command(key[1], INTERVAL)]
        except ValueError as e:
            self._fail(now, "无法构造 ssh 命令：%s" % e)
            return
        try:
            p = self._popen(argv, shell=False, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                            stderr=subprocess.PIPE, bufsize=0, close_fds=True, start_new_session=True)
        except OSError as e:
            self._fail(now, "无法运行 ssh：%s" % e)
            return
        self._proc = p
        self._note("start", pid=getattr(p, "pid", None))
        log.info("GPU 监控：已启动远端总管（ssh pid %s，GPM %s）", getattr(p, "pid", "?"), "开" if key[1] else "关")
        threading.Thread(target=self._read_out, args=(p,), name="ccr-gpumon-out", daemon=True).start()
        threading.Thread(target=self._read_err, args=(p,), name="ccr-gpumon-err", daemon=True).start()
        self._send({"op": "hb"})
        self._last_hb = now

    def _fail(self, now: float, msg: str) -> None:
        self._fails += 1
        delay = BACKOFF[min(self._fails - 1, len(BACKOFF) - 1)]
        self._retry_at = now + delay
        with self._lock:
            self._state = "error"
            self._error = "%s（%d 秒后重试）" % (msg, int(delay))
            for j in self._jobs.values():
                j.state, j.started_at = "starting", None
        log.warning("GPU 监控：%s；%d 秒后重试", msg, int(delay))
        self._note("fail", msg=msg[:200])

    def _send(self, obj: dict) -> bool:
        p = self._proc
        if p is None or p.stdin is None:
            return False
        data = (json.dumps(obj, separators=(",", ":")) + "\n").encode("utf-8")
        try:
            with self._wlock:
                p.stdin.write(data)
                p.stdin.flush()
            return True
        except (OSError, ValueError):
            return False

    def _check_proc(self, now: float) -> None:
        p = self._proc
        if p is None:
            return
        rc = p.poll()
        if rc is not None:
            self._proc = None
            time.sleep(0.05)
            tail = "；".join(list(self._stderr)[-3:])[-400:]
            if rc == 255:
                msg = "ssh 连接失败" + ("：" + tail if tail else "")
            else:
                msg = "远端监控进程退出（rc=%s）" % rc + ("：" + tail if tail else "")
            self._close_pipes(p)
            self._fail(now, msg)
            return
        if now - self._last_rx > WATCHDOG:
            self._shutdown_proc("看门狗")
            self._fail(now, "服务器 %d 秒没有响应" % int(WATCHDOG))
            return
        if now - self._last_hb >= HB_EVERY:
            self._last_hb = now
            self._send({"op": "hb"})

    @staticmethod
    def _close_pipes(p) -> None:
        for f in (getattr(p, "stdin", None), getattr(p, "stdout", None), getattr(p, "stderr", None)):
            try:
                if f is not None:
                    f.close()
            except (OSError, ValueError):
                pass

    def _shutdown_proc(self, why: str) -> None:
        if self._fake is not None:
            self._fake = None
            log.info("GPU 监控（演示模式）：已停止（%s）", why)
            self._note("stop", reason=why)
        p, self._proc = self._proc, None
        if p is None:
            return
        try:
            with self._wlock:
                if p.stdin is not None:
                    p.stdin.close()   # 总管读到 EOF：关掉各 srun 的 stdin，采样器自己退出
        except (OSError, ValueError):
            pass
        try:
            p.wait(STOP_WAIT)
        except subprocess.TimeoutExpired:
            for sig in (signal.SIGTERM, signal.SIGKILL):
                try:
                    os.killpg(p.pid, sig)
                except OSError:
                    try:
                        p.send_signal(sig)
                    except OSError:
                        pass
                try:
                    p.wait(2.0)
                    break
                except subprocess.TimeoutExpired:
                    continue
        self._close_pipes(p)
        log.info("GPU 监控：已停止远端总管（%s）", why)
        self._note("stop", reason=why)

    def _read_out(self, p) -> None:
        f = p.stdout
        buf = b""
        try:
            while True:
                chunk = os.read(f.fileno(), 65536)
                if not chunk:
                    break
                buf += chunk
                while True:
                    nl = buf.find(b"\n")
                    if nl < 0:
                        break
                    line, buf = buf[:nl], buf[nl + 1:]
                    self.ingest_line(line, p)
                if len(buf) > MAX_LINE:
                    buf = b""
        except (OSError, ValueError):
            pass

    def _read_err(self, p) -> None:
        try:
            for raw in iter(p.stderr.readline, b""):
                s = raw.decode("utf-8", "replace").strip()
                if s:
                    self._stderr.append(s[:300])
        except (OSError, ValueError):
            pass

    # ------------------------------------------------------------ 消息
    def ingest_line(self, line, proc=None) -> None:
        """总管的一行输出。只认 {"g":…} 开头的 JSON 行，其它（bash -lc 的杂讯）计数后忽略。"""
        if proc is not None and proc is not self._proc:
            return   # 已经换了连接：旧连接残留的行不要
        if isinstance(line, bytes):
            line = line.decode("utf-8", "replace")
        s = line.strip()
        now = self._clock()
        self._last_rx = now
        if not s.startswith('{"g"'):
            if s:
                self._noise += 1
            return
        try:
            msg = json.loads(s)
        except ValueError:
            self._noise += 1
            return
        if isinstance(msg, dict):
            self._handle(msg, now)

    def _handle(self, msg: dict, now: float) -> None:
        g = msg.get("g")
        with self._lock:
            if g == "q":
                job = self._jobs.get(str(msg.get("j")))
                if job:
                    job.queue.receive(msg.get("state"), now)
            elif g == "hello":
                self._gpuq = msg.get("gpuq")
                for job in self._jobs.values():
                    job.queue = QueueState()
                self._state, self._error = "running", None
                self._fails = 0
            elif g == "jobs":
                self._on_jobs_locked(msg.get("jobs"), now)
                if self._error and self._state == "running":
                    self._error = None
            elif g == "err":
                if self._state == "running":
                    self._error = str(msg.get("msg") or "")[:400] or None
                log.warning("GPU 监控：%s", str(msg.get("msg") or "")[:300])
            elif g == "step":
                self._on_step_locked(msg, now)
            elif g == "s":
                self._on_sample_locked(msg, now)
            elif g == "i":
                self._on_info_locked(msg)
            elif g == "w":
                log.info("GPU 监控（作业 %s 节点 %s）：%s", msg.get("j"), msg.get("h"), str(msg.get("msg") or "")[:300])
            elif g == "bye":
                log.info("GPU 监控：远端总管退出（%s）", str(msg.get("why") or "")[:100])

    def _on_jobs_locked(self, jobs, now: float) -> None:
        if not isinstance(jobs, list):
            return
        cur = {}
        for j in jobs:
            if not isinstance(j, dict):
                continue
            try:
                jid = remote.validate_jobid(str(j.get("jobid")))
            except ValueError:
                continue
            cur[jid] = dict(j, jobid=jid)
        for jid in list(self._jobs):
            if jid not in cur:
                del self._jobs[jid]
        for k in [k for k, c in self._cards.items() if c.jobid not in cur]:
            del self._cards[k]
        for jid, info in cur.items():
            if jid in self._jobs:
                self._jobs[jid].update(info)
            else:
                self._jobs[jid] = _Job(info)
            if self._fake and jid == "900001" and not isinstance(self._jobs[jid].queue, DemoQueue):
                self._jobs[jid].queue = DemoQueue(now)
        for c in self._cards.values():
            c.job_name = self._jobs[c.jobid].name
        self.mutes.seen(set(cur))

    def _on_step_locked(self, msg: dict, now: float) -> None:
        job = self._jobs.get(str(msg.get("j")))
        if job is None:
            return
        if msg.get("ev") == "start":
            job.state, job.error, job.started_at = "starting", None, None
        elif msg.get("ev") == "exit":
            rc = msg.get("rc")
            err = str(msg.get("err") or "").strip()
            retry = msg.get("retry_in")
            if retry == 0:
                job.state, job.error = "starting", None   # 计划内的重开（运行满 12 小时）
                return
            text = "采样进程退出（rc=%s）" % rc + ("：" + err[-300:] if err else "")
            if isinstance(retry, (int, float)):
                text += "；%d 秒后重试" % int(retry)
            job.state, job.error, job.started_at = "error", text, None
            log.warning("GPU 监控：作业 %s %s", job.jobid, text)

    def _card_locked(self, jobid: str, node: str, index: int) -> Optional[_Card]:
        job = self._jobs.get(jobid)
        if job is None or not isinstance(index, int) or isinstance(index, bool) or not (0 <= index < 1024):
            return None
        node = str(node or "?")[:128]
        key = "%s/%s/%d" % (jobid, node, index)
        c = self._cards.get(key)
        if c is None:
            c = self._cards[key] = _Card(jobid, node, index)
            c.job_name = job.name
            n = sum(1 for x in self._cards.values() if x.jobid == jobid and x.node == node)
            for x in self._cards.values():
                if x.jobid == jobid and x.node == node:
                    x.node_gpus = n
        return c

    def _on_sample_locked(self, msg: dict, now: float) -> None:
        jobid = str(msg.get("j"))
        job = self._jobs.get(jobid)
        rows = msg.get("r")
        if job is None or not isinstance(rows, list):
            return
        if job.state != "running":
            job.state, job.error = "running", None
        if job.started_at is None:
            job.started_at = now
        for row in rows:
            if not isinstance(row, dict):
                continue
            c = self._card_locked(jobid, msg.get("h"), row.get("index"))
            if c is not None:
                c.add_sample(now, row)

    def _on_info_locked(self, msg: dict) -> None:
        jobid = str(msg.get("j"))
        if jobid not in self._jobs:
            return
        by_uuid = {}
        for g in msg.get("gpus") or []:
            if not isinstance(g, dict):
                continue
            c = self._card_locked(jobid, msg.get("h"), g.get("index"))
            if c is None:
                continue
            c.uuid = g.get("uuid") if isinstance(g.get("uuid"), str) else None
            c.name = g.get("name") if isinstance(g.get("name"), str) else None
            c.power_limit_w = _num(g.get("power_limit_w"))
            c.fb_total_mb = _num(g.get("fb_total_mb"))
            c.temp_margin_c = _num(g.get("temp_margin_c"))
            c.throttle = R.decode_throttle(g.get("throttle_mask"))
            c.procs = []
            if c.uuid:
                by_uuid[c.uuid] = c
        for pr in msg.get("procs") or []:
            if not isinstance(pr, dict):
                continue
            c = by_uuid.get(pr.get("uuid"))
            pid = pr.get("pid")
            if c is None or not isinstance(pid, int):
                continue
            c.procs.append({"pid": pid, "name": str(pr.get("name") or "")[:200], "mem_mb": _num(pr.get("mem_mb"))})

    def _clear_data_locked(self) -> None:
        self._jobs.clear()
        self._cards.clear()

    # ------------------------------------------------------------ 接口（HTTP 线程调用，快速返回）
    def summary(self) -> dict:
        cfg = self._cfg()
        now = self._clock()
        with self._lock:
            return self._summary_locked(cfg, now)

    def _summary_locked(self, cfg: dict, now: float) -> dict:
        enabled = self.enabled_in(cfg)
        amin = _alert_min(cfg)
        state = self._state if enabled else "off"
        if enabled and state == "off" and self._want(cfg, now):
            state = "starting"   # 已决定要跑、后台线程还没来得及起
        idle = 0
        if amin > 0:
            muted = self.mutes.ids()
            idle = sum(1 for c in self._cards.values()
                       if c.idle_since is not None and now - c.idle_since >= amin * 60 and c.jobid not in muted)
        counts = [job.queue.counts() for job in self._jobs.values()]
        return {"queue_running": sum(c[0] for c in counts), "queue_waiting": sum(c[1] for c in counts),
                "enabled": enabled, "state": state, "error": self._error if enabled else None,
                "alert_min": amin, "idle": idle, "alerts": [dict(a, gpus=list(a["gpus"])) for a in self._alerts]}

    def snapshot(self, window=None, since=None) -> dict:
        """GET /api/gpu：算一次「有人在看」（保证监控在跑）。window 60–1800 秒；since 只要 t > since 的历史点。"""
        now = self._clock()
        first = now - self._last_view >= VIEW_TTL
        self._last_view = now
        if first:
            self.poke()
        cfg = self._cfg()
        try:
            w = int(window) if window is not None else WINDOW_DEFAULT
        except (TypeError, ValueError):
            w = WINDOW_DEFAULT
        w = max(WINDOW_MIN, min(WINDOW_MAX, w))
        s = _num(since)
        gpm = cfg.get("gpu_gpm", True) is not False
        with self._lock:
            out = self._summary_locked(cfg, now)
            muted = self.mutes.ids()
            jobs = []
            for job in sorted(self._jobs.values(), key=lambda j: j.jobid):
                cards = sorted((c for c in self._cards.values() if c.jobid == job.jobid),
                               key=lambda c: (c.node, c.index))
                jobs.append({"jobid": job.jobid, "name": job.name, "nodes": job.nodes, "ngpus": job.ngpus,
                             "queue": job.queue.view(self._gpuq, now),
                             "elapsed": job.elapsed, "left": job.left, "muted": job.jobid in muted,
                             "state": job.state, "error": job.error, "started_at": job.started_at,
                             "gpus": [c.view(s, now - w, gpm) for c in cards]})
        out.update({"interval": INTERVAL, "gpm": gpm, "now": now, "jobs": jobs})
        return out

    def queue_request(self, body, *, logs=False):
        jid, args = queue_args(body, logs)
        cfg = self._cfg()
        if cfg.get("fake"):
            with self._lock:
                job = self._jobs.get(jid)
                if job and isinstance(job.queue, DemoQueue):
                    return job.queue.action(body, logs, self._clock())
            return dict(ok=False, msg="该作业没有队列")
        if not self.enabled_in(cfg):
            return dict(ok=False, msg="未配置服务器")
        # 只有固定脚本做 HOME 展开，参数由 run_remote 分别引用后交给 "$@"。
        argv = ["bash", "-c", 'exec "$HOME/.gpuq/bin/gpuq" "$@"', "gpuq", *args]
        try:
            rc, out, err = remote.run_remote(cfg, argv, timeout=90 if args[0] == "start" else 30)
            result = json.loads(out.strip().splitlines()[-1])
            if not isinstance(result, dict):
                raise ValueError()
        except (ValueError, IndexError, OSError, subprocess.SubprocessError):
            return dict(ok=False, msg="队列命令执行失败，请检查连接和 gpuq 安装")
        if rc or result.get("ok") is not True:
            return dict(ok=False, msg=str(result.get("msg") or "队列操作失败")[:512])
        if logs:
            # 按 JSON 转义后的 UTF-8 大小截取末尾，给响应外壳留出空间。
            raw = str(result.get("log") or "")[-65536:]
            lo, hi = 0, len(raw)
            while lo < hi:
                mid = (lo + hi) // 2
                if len(json.dumps(raw[mid:], ensure_ascii=False).encode("utf-8")) > 65500:
                    lo = mid + 1
                else:
                    hi = mid
            return dict(ok=True, log=raw[lo:])
        self._send({"op": "queue", "j": jid})
        return dict(ok=True, msg=str(result.get("msg") or "操作成功")[:512])

    def mute(self, jobid, muted) -> dict:
        jid = remote.validate_jobid(jobid if isinstance(jobid, str) else str(jobid))
        if not isinstance(muted, bool):
            raise ValueError("muted 必须是布尔值")
        self.mutes.set(jid, muted)
        log.info("GPU 监控：作业 %s 的空闲提醒%s", jid, "已静音" if muted else "已恢复")
        return {"ok": True}

    def rescan(self) -> dict:
        """立即重查 squeue；监控没在跑则启动（并算一次「有人在看」）。"""
        self._last_view = self._clock()
        if self._proc is not None:
            self._send({"op": "rescan"})
        elif self._fake is not None:
            with self._lock:
                self._on_jobs_locked(self._fake.jobs_msg(self._clock())["jobs"], self._clock())
        self.poke()
        return {"ok": True}


def disabled_summary() -> dict:
    """没有 GpuMonitor 实例时（测试桩）：接口照常返回，enabled=False。"""
    return {"enabled": False, "queue_running": 0, "queue_waiting": 0, "state": "off", "error": None, "alert_min": 0, "idle": 0, "alerts": []}


# §16.10 队列控制只从 HTTP 显式请求进入。run_remote 已经在 bash -lc 下逐参数引用。
def queue_args(body, logs=False):
    if not isinstance(body, dict):
        raise ValueError("参数必须是对象")
    jid = remote.validate_jobid(body.get("jobid"))
    op = "logs" if logs else body.get("op")
    task, value = body.get("task"), body.get("value")
    fields = {"jobid"} if logs else {"jobid", "op"}
    args = [op, "--job", jid, "--by", "user", "--json"]
    if op in ("reserve", "unreserve"):
        fields.add("value")
        if not isinstance(value, list) or not value or len(value) > 64 or not all(
                type(i) is int and 0 <= i <= 63 for i in value):
            raise ValueError("请指定 0–63 的卡号列表")
        args = ["pool", *args[1:], "--" + op, ",".join(map(str, value))]
    elif op != "start":
        if op not in ("prio", "hold", "release", "cancel", "rename") and not logs:
            raise ValueError("未知的队列操作")
        fields.add("task")
        if type(task) not in (int, str) or not re.fullmatch("[0-9]{1,6}", str(task)):
            raise ValueError("任务编号必须是 1–6 位数字")
        if logs:
            fields.add("n")
            n = str(body.get("n", 40))
            if not re.fullmatch("[0-9]{1,3}", n) or not 1 <= int(n) <= 200:
                raise ValueError("行数应为 1–200")
            args.extend([str(task), "-n", n])
        elif op == "prio":
            fields.add("value")
            if type(value) is int and -99 <= value <= 99:
                value = "=" + str(value)
            elif value not in ("top", "+1", "-1"):
                raise ValueError("优先级无效")
            args.extend([str(task), value])
        elif op == "rename":
            fields.add("value")
            if not isinstance(value, str) or not value.strip() or len(value) > 60 or not value.isprintable():
                raise ValueError("名字应为 1–60 个可打印字符")
            args.extend(["--", str(task), value])
        else:
            args.append(str(task))
    if set(body) - fields:
        raise ValueError("队列参数多余")
    return jid, args


class QueueState:
    def __init__(self):
        self.data = {}
        self.heartbeat = self.changed = None

    def receive(self, data, now):
        self.data = data or {}
        hb = _num((self.data.get("daemon") or {}).get("heartbeat"))
        if hb is None or self.heartbeat is None:
            self.changed = None
        elif hb != self.heartbeat:
            self.changed = now
        self.heartbeat = hb

    def counts(self):
        tasks = self.data.get("tasks", [])
        return [self.data.get("queue_" + k) if type(self.data.get("queue_" + k)) is int
                else sum(t.get("state") == k for t in tasks) for k in ("running", "waiting")]

    def view(self, installed, now):
        if not installed and not self.data:
            return None
        alive = (now - self.changed < 30 if self.changed is not None else
                 self.heartbeat is not None and abs(now - self.heartbeat) < 60)
        data = copy.deepcopy(self.data)
        end = _num(data.get("updated_at")) or 0
        for t in data.get("tasks", []):
            finish = _num(t.get("ended_at")) or end
            start = _num(t.get("started_at"))
            t.update(ccr_sid=None, ccr_title=None,
                     waited=max(0, (start or finish) - (_num(t.get("submitted_at")) or finish)),
                     ran=max(0, finish - start) if start is not None else 0)
        return dict(installed=bool(installed or data), alive=alive, daemon=data.get("daemon") or {},
                    config=data.get("config") or {}, gpus=data.get("gpus", []), tasks=data.get("tasks", []),
                    updated_at=end, queue_running=self.counts()[0], queue_waiting=self.counts()[1])


class DemoQueue(QueueState):
    def __init__(self, now):
        super().__init__()
        self.started = None
        self.free_at = now + 45
        tasks = []
        for seq, name, status, n, priority in [
                (12, "修复训练 · 第三轮", "running", 2, 0), (14, "大模型评测", "waiting", 4, 5),
                (13, "线性探针", "waiting", 1, 0), (15, "特征提取", "held", 1, 2),
                (11, "整理样本", "done", 1, 0), (10, "参数检查", "failed", 1, 0)]:
            tasks.append(dict(seq=seq, name=name, note="演示任务", state=status, gpus=n, priority=priority,
                              uid="demo-%d" % seq, by="user", session_id=None, position=None,
                              cmd="python train.py --seed %d" % seq, cwd="/home/u/demo",
                              submitted_at=now - (2400 if seq == 14 else 900),
                              started_at=now - 800 if status in ("running", "done", "failed") else None,
                              ended_at=now - 200 if seq < 12 else None, rc={10: 1, 11: 0}.get(seq),
                              reason="", reserving=False, assigned=[0, 1] if seq == 12 else []))
        self.data = dict(tasks=tasks, config=dict(reserved=[], free_grace_s=60, reserve_after_min=30,
                                                 busy_mem_mib=1024, threads_per_gpu="auto"))

    def view(self, installed, now):
        d = self.data
        d.update(updated_at=now, daemon=dict(host="node01", started_at=self.started,
                                           heartbeat=now if self.started is not None else None,
                                           stopping=False, error=None))
        self.heartbeat = d["daemon"]["heartbeat"]
        reserved = d["config"]["reserved"]
        owners = {i: t["seq"] for t in d["tasks"] if t["state"] == "running" for i in t["assigned"]}
        d["gpus"] = []
        for i in range(4):
            state = ("task" if i in owners else "reserved" if i in reserved else "busy" if i == 3 else "free")
            delay = max(0, math.ceil(self.free_at - now)) if i == 2 else 0
            d["gpus"].append(dict(index=i, state=state, task=owners.get(i), usable_in_s=delay,
                                  usable=state == "free" and not delay))
        blocker = None
        usable = sum(g["usable"] for g in d["gpus"])
        pending = sorted((t for t in d["tasks"] if t["state"] == "waiting"),
                         key=lambda t: (-t["priority"], t["seq"]))
        for pos, t in enumerate(pending, 1):
            t.update(position=pos, reserving=False, reason="")
            if blocker:
                t["reason"] = f"被 #{blocker} 的保留挡住"
            elif t["gpus"] > 4 - len(reserved):
                t["reason"] = f"需要 {t['gpus']} 张卡，队列能用的一共 {4-len(reserved)} 张"
            elif t["gpus"] > usable and now - t["submitted_at"] >= 1800:
                blocker = t["seq"]
                t.update(reserving=True, reason="为它保留空卡中（较低优先级不再插空）")
            elif t["gpus"] > usable:
                t["reason"] = f"等 {t['gpus']} 张空卡（现在能用 {usable} 张）"
        return super().view(True, now)

    def action(self, body, logs, now):
        op = body.get("op")
        value = body.get("value")
        if op == "start":
            self.started = now
        elif op in ("reserve", "unreserve"):
            if max(value) >= 4:
                return dict(ok=False, msg="卡号超出范围")
            cfg = self.data["config"]
            s = set(cfg["reserved"])
            cfg["reserved"] = sorted(s.union(value) if op == "reserve" else s.difference(value))
        else:
            tasks = self.data["tasks"]
            t = next((t for t in tasks if t["seq"] == int(body["task"])), None)
            if not t:
                return dict(ok=False, msg="任务不存在")
            if logs:
                return dict(ok=True, log="任务 #%d · %s\n" % (t["seq"], t["name"]))
            if (t["state"] not in ("running", "waiting", "held") or
                    op == "hold" and t["state"] != "waiting" or op == "release" and t["state"] != "held"):
                return dict(ok=False, msg="任务状态不允许")
            if op == "prio":
                if value == "top":
                    value = max((x["priority"] for x in tasks if x["state"] == "waiting"), default=0) + 1
                elif isinstance(value, str):
                    value = t["priority"] + int(value)
                    if not -99 <= value <= 99:
                        return dict(ok=False, msg="优先级超出范围")
                t["priority"] = value
            elif op == "rename":
                t["name"] = value
            else:
                t.update(state={"hold": "held", "release": "waiting", "cancel": "cancelled"}[op],
                         position=None, reason="", reserving=False)
                if op == "cancel":
                    t["ended_at"] = now
        return dict(ok=True, msg="操作成功")
