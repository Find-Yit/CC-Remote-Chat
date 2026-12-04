"""codexd 公共模块：控制层 codexctl 与任务驱动 codex_drive.py 共用（只用 Python 标准库，兼容 3.9，macOS / Linux 通用）。

  atomic_write_text / atomic_write_json / read_json   原子写与带清楚报错的读取
  append_event(...)                                    往 $CODEXD_HOME/events.jsonl 追加带递增序号的事件（flock 加锁）
  append_events_log(task_dir, kind, text)              往 run/events.log 追加一行"时间 类型 一句话"
  load_policy()                                        读 $CODEXD_HOME/policy.toml（缺项用默认值）
  proc_starttime(pid) / host_info() / lock_held(p)     进程身份核对（ps lstart）、主机名、开机标识、Slurm 作业号、锁探测
  clean_env() / in_claude_env()                        去掉父代理会话变量 / 判断是否在 Claude Code 的工具环境里
  fs_type() / is_network_fs()                          CODEX_HOME 是否在网络盘上（决定要不要给 Codex 单独的状态库目录）
全局目录由环境变量 CODEXD_HOME 决定（默认 ~/.codexd），测试时指向临时目录。
"""
import datetime as _dt
import errno
import fcntl
import hashlib
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import unicodedata

# ---------------------------------------------------------------- 路径
def codexd_home():
    h = os.environ.get("CODEXD_HOME") or os.path.expanduser("~/.codexd")
    os.makedirs(h, exist_ok=True)
    return h

def home_path(name):
    return os.path.join(codexd_home(), name)

def run_dir(task_dir):
    return os.path.join(task_dir, "run")

def task_key(task_dir):
    """任务在 $CODEXD_HOME 下的目录名：<目录名>-<真实路径 sha1 前 10 位>（同名任务目录不会撞）。"""
    td = os.path.realpath(task_dir)
    base = re.sub(r"[^A-Za-z0-9._-]", "_", os.path.basename(td))[:60] or "task"
    return f"{base}-{hashlib.sha1(td.encode('utf-8')).hexdigest()[:10]}"

def approvals_home(task_dir):
    """审批的权威文件（请求副本 A<n>.request.json、决定 A<n>.json）：$CODEXD_HOME/approvals/<任务键>/。
    放在任务目录之外——任务目录通常在 Codex 可写的工作目录里，决定文件若在 run/ 下，沙箱里的 Codex 就能自己批自己。
    run/approvals/A<n>.request.json 只是给人看的镜像，驱动和 codexctl 都不信它。"""
    return os.path.join(codexd_home(), "approvals", task_key(task_dir))

def path_within(child, parent):
    """child 是否等于 parent 或在 parent 之下（都按真实路径比）。"""
    c, p = os.path.realpath(child), os.path.realpath(parent)
    return c == p or c.startswith(p.rstrip(os.sep) + os.sep)

def workdir_problem(workdir):
    """工作目录包含 $CODEXD_HOME 时返回原因（Codex 的沙箱会允许写工作目录，等于能改审批决定和登记表），否则 None。"""
    if workdir and path_within(codexd_home(), workdir):
        return (f"工作目录 {os.path.realpath(workdir)} 包含 codexd 的全局目录 {os.path.realpath(codexd_home())}："
                "Codex 的沙箱允许写工作目录，等于能改审批决定、登记表和事件，所以不在这里启动。"
                "请换成具体的项目子目录（--workdir DIR）")
    return None

# 状态分类
ACTIVE_STATUSES = ("starting", "running", "waiting_answer", "waiting_approval", "waiting_job")
TERMINAL_STATUSES = ("done", "blocked", "failed", "stopped", "lost")
ALL_STATUSES = ACTIVE_STATUSES + TERMINAL_STATUSES

# 需要大模型判断（唤醒主会话）的事件类型；其他类型（progress/retry/waiting_job/steer_ack/started/
# resumed/auto_resume/auto_handoff/answered/stop_requested …）只记录，不唤醒。
WAKE_TYPES = {
    "question": "有阻塞提问待答",
    "approval": "Codex 请求审批（只能由用户批）",
    "done": "本轮完成（report_done）",
    "blocked": "驱动因待答提问退出",
    "circuit_open": "连续失败熔断",
    "usage_limit": "Codex 额度用完",
    "lost": "驱动失联",
    "crashed": "驱动崩溃",
    "failed": "任务失败",
    "handoff_failed": "自动交接失败",
    "user_interrupted": "用户打断了本轮（或在审批里选了取消）",
}
INFO_TYPES = {
    "progress": "进度", "retry": "自动重试", "waiting_job": "等待作业", "steer_ack": "插话回执",
    "started": "已启动", "resumed": "已续接", "auto_resume": "自动续接", "auto_handoff": "自动交接",
    "answered": "已回答", "approval_decided": "审批已决定", "stop_requested": "请求停止", "stopped": "已停止", "handoff": "交接新会话", "rework": "返工",
    "driver_signaled": "驱动被外部信号终止（交给 wait 的监督判断）",
}

# ---------------------------------------------------------------- 时间
def now_iso():
    return _dt.datetime.now().astimezone().isoformat(timespec="seconds")

def parse_iso(s):
    if not s:
        return None
    try:
        d = _dt.datetime.fromisoformat(str(s).replace("Z", "+00:00"))
    except ValueError:
        return None
    if d.tzinfo is None:
        d = d.astimezone()
    return d

def ts_short(s):
    d = parse_iso(s)
    return d.strftime("%m-%d %H:%M") if d else "-"

def fmt_duration(sec):
    if sec is None or sec < 0:
        return "-"
    sec = int(sec)
    d, r = divmod(sec, 86400)
    h, r = divmod(r, 3600)
    m, _ = divmod(r, 60)
    if d:
        return f"{d}天{h}时"
    if h:
        return f"{h}时{m:02d}分"
    return f"{m}分"

# ---------------------------------------------------------------- 原子写 / 读
def atomic_write_text(path, text, mode=0o644):
    d = os.path.dirname(os.path.abspath(path))
    os.makedirs(d, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix="." + os.path.basename(path) + ".", suffix=".tmp", dir=d)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(text)
            f.flush()
            os.fsync(f.fileno())
        os.chmod(tmp, mode)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise

def atomic_write_json(path, obj):
    atomic_write_text(path, json.dumps(obj, ensure_ascii=False, indent=1) + "\n")

_NO_LINK = {getattr(errno, n) for n in ("EPERM", "ENOTSUP", "EOPNOTSUPP", "EXDEV", "ENOSYS", "EMLINK", "EACCES")
            if hasattr(errno, n)}

def claim_json(path, obj):
    """原子地「只在不存在时」写入 path（先写临时文件再 os.link，已存在则失败）。返回是否由本次写入。
    用于审批决定：用户的决定与驱动的「已失效」谁先写谁算，后来的拿到 False。
    文件系统不支持硬链接（exFAT、部分 SMB / FUSE）时退回 O_CREAT|O_EXCL（同样「谁先建谁算」；
    读的一方可能短暂读到半截内容，按「还没决定」处理后重读）。"""
    d = os.path.dirname(os.path.abspath(path))
    os.makedirs(d, exist_ok=True)
    data = json.dumps(obj, ensure_ascii=False, indent=1) + "\n"
    fd, tmp = tempfile.mkstemp(prefix="." + os.path.basename(path) + ".", suffix=".tmp", dir=d)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        os.chmod(tmp, 0o644)
        try:
            os.link(tmp, path)
            return True
        except FileExistsError:
            return False
        except OSError as e:
            if e.errno not in _NO_LINK:
                raise
        return _claim_excl(path, data)
    finally:
        try:
            os.unlink(tmp)
        except OSError:
            pass

def _claim_excl(path, data):
    try:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o644)
    except FileExistsError:
        return False
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(data)
        f.flush()
        os.fsync(f.fileno())
    return True

class CtlError(Exception):
    """给用户看的清楚报错（codexctl 打印后以退出码 2 结束）。"""
    def __init__(self, msg, code=2):
        super().__init__(msg)
        self.code = code

def read_json(path, what="文件"):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except FileNotFoundError:
        raise CtlError(f"{what}不存在：{path}")
    except (json.JSONDecodeError, UnicodeDecodeError) as e:
        raise CtlError(f"{what}已损坏（不是合法 JSON：{e}）：{path}")

def read_state(task_dir, missing_ok=False):
    p = os.path.join(run_dir(task_dir), "state.json")
    if missing_ok and not os.path.exists(p):
        return None
    for i in range(5):   # 网络文件系统上别人 os.replace 的瞬间偶尔短暂读到"不存在"，稍等重读
        try:
            st = read_json(p, "state.json ")
            break
        except CtlError:
            if i == 4 or not os.path.exists(os.path.dirname(p)):
                raise
            time.sleep(0.05)
    if not isinstance(st, dict):
        raise CtlError(f"state.json 已损坏（顶层不是对象）：{p}")
    return st

def write_state(task_dir, st):
    st["updated_at"] = now_iso()
    atomic_write_json(os.path.join(run_dir(task_dir), "state.json"), st)

def tail_lines(path, n, max_bytes=256 * 1024):
    """只读文件末尾 max_bytes 字节取最后 n 行（不读整个大文件）。"""
    try:
        with open(path, "rb") as f:
            f.seek(0, 2)
            size = f.tell()
            f.seek(max(0, size - max_bytes))
            data = f.read()
    except FileNotFoundError:
        return []
    lines = data.decode("utf-8", "replace").splitlines()
    if size > max_bytes and lines:
        lines = lines[1:]
    return lines[-n:] if n else lines

def append_line(path, line):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "a", encoding="utf-8") as f:
        fcntl.flock(f, fcntl.LOCK_EX)
        f.write(line.rstrip("\n") + "\n")

def append_events_log(task_dir, kind, text):
    one = " ".join(str(text).split())
    append_line(os.path.join(run_dir(task_dir), "events.log"),
                f"{_dt.datetime.now().strftime('%F %T')} {kind} {one}")

# ---------------------------------------------------------------- 全局事件队列
def append_event(task_dir, etype, summary, task_id=None, **extra):
    """追加一条事件到 events.jsonl，返回带 seq 的事件。seq 在锁内递增（events.seq 记最大值）。"""
    task_dir = os.path.realpath(task_dir) if task_dir else None
    lock = home_path("events.lock")
    with open(lock, "a") as lf:
        fcntl.flock(lf, fcntl.LOCK_EX)
        seqf = home_path("events.seq")
        try:
            with open(seqf) as f:
                seq = int(f.read().strip() or 0)
        except (FileNotFoundError, ValueError):
            seq = 0
            for line in tail_lines(home_path("events.jsonl"), 1):
                try:
                    seq = int(json.loads(line)["seq"])
                except Exception:
                    pass
        seq += 1
        ev = {"seq": seq, "time": now_iso(), "type": etype,
              "task_id": task_id or (os.path.basename(task_dir) if task_dir else None),
              "task_dir": task_dir, "summary": summary}
        ev.update(extra)
        with open(home_path("events.jsonl"), "a", encoding="utf-8") as f:
            f.write(json.dumps(ev, ensure_ascii=False) + "\n")
            f.flush()
            os.fsync(f.fileno())
        atomic_write_text(seqf, f"{seq}\n")
    return ev

def read_events(after_seq=0):
    out = []
    try:
        with open(home_path("events.jsonl"), encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    ev = json.loads(line)
                    if int(ev.get("seq", 0)) > after_seq:
                        out.append(ev)
                except (json.JSONDecodeError, ValueError, TypeError):
                    continue
    except FileNotFoundError:
        pass
    return out

# ---------------------------------------------------------------- 策略
DEFAULT_POLICY_TOML = """# codexd 策略（codexctl 和 codex_drive.py 共用；缺的项用默认值）
[retry]
max_retries = 3                 # 网络/并发错误自动退避重试次数
backoff_minutes = [1, 5, 15]    # 第 1/2/3 次重试前等待的分钟数

[circuit]
max_consecutive_failures = 3    # 连续几轮失败后熔断（status=failed, error.class=circuit_open）

[concurrency]
max_running = 4                 # 同时运行（驱动存活）的任务上限

[usage_limit]
# Codex 额度用完时：
#   "notify"      只通知主会话，不自动续接
#   "wait_reset"  通知一次，到恢复时间后由 codexctl wait 自动续接（默认）
on_usage_limit = "wait_reset"

[lost]
# 驱动失联后（只在 Slurm 集群上有意义：作业到期 / 节点重启导致驱动消失）：
#   "migration"  只有确认旧驱动所在的 Slurm 作业已结束/节点已重启时才自动续接
#   "never"      一律只通知
auto_resume = "migration"
max_auto_resumes = 3            # 同一任务自动续接次数上限，超过后只通知
heartbeat_stale_minutes = 10    # 驱动在别的机器上、又查不到其 Slurm 作业时，心跳超过这么久算失联（不自动续接）

[wait]
supervise_interval_sec = 60     # wait 检查失联的间隔
poll_interval_sec = 5           # wait 检查新事件的间隔

[stop]
grace_sec = 60                  # stop 投放后等驱动自己退出的秒数，超时按进程组 TERM→KILL

[driver]
ask_hold_minutes = 30           # 阻塞提问最多扣住多少分钟；超时让 Codex 结束本轮，答案下一轮送达
ask_hold_max_samples = 3        # 扣住期间模型采样（tokenUsage 通知）超过几次就提前让它结束本轮
max_answer_wait_hours = 0       # 结束本轮后等回答超过几小时就以 blocked（退出码 2）退出；0 = 一直等
job_poll_sec = 5                # wait_for_job：检查进程是否结束的间隔
slurm_poll_sec = 60             # wait_for_job：查 squeue 的间隔（只在有 Slurm 时）
job_overdue_factor = 3          # 作业超过 预计时间×此倍数（且至少多 30 分钟）时开一轮让 Codex 检查一次
heartbeat_sec = 30              # state.json 心跳间隔（≤60）
init_timeout_sec = 300          # app-server initialize 超时

[feed]
# 可视化用的统一时间线 run/feed.jsonl（每个任务一份，只追加）
reasoning_summary = ""          # 空 = 不传，沿用你自己的 Codex 配置；auto / concise / detailed / none = 每轮 turn/start 显式指定
stream_deltas = false           # true 时把逐字增量（Codex 回答/推理摘要）另写 run/feed.delta.jsonl（会变大，默认关）
max_output_chars = 3000         # 命令输出写进 feed 时最多保留的字符数（保留头尾，中间省略并注明）
max_text_chars = 20000          # Codex 回答、提问等正文最多保留的字符数
max_input_chars = 6000          # 每轮发给 Codex 的输入（turn_start）最多保留的字符数

[rework]
max_reworks = 2                 # codexctl rework 的返工上限（decisions.md 里最近一次"D<n> [重新计数]"之后的 W 行数）

# [env]
# 给 Codex app-server（以及 Codex 运行的命令）额外加的环境变量，默认一个都不加。例如共享服务器上限制线程数：
# OMP_NUM_THREADS = "4"
# MKL_NUM_THREADS = "4"
"""

def _mini_toml(text):
    """极简 TOML 解析（Python<3.11 无 tomllib 时用）：支持 [section]、字符串/整数/浮点/布尔/一维数组。"""
    out, cur = {}, None
    for raw in text.splitlines():
        line = raw.split("#", 1)[0].strip() if '"' not in raw else _strip_comment(raw)
        if not line:
            continue
        m = re.match(r"^\[([A-Za-z0-9_.-]+)\]$", line)
        if m:
            cur = out.setdefault(m.group(1), {})
            continue
        k, _, v = line.partition("=")
        k, v = k.strip(), v.strip()
        (cur if cur is not None else out)[k] = _toml_val(v)
    return out

def _strip_comment(raw):
    s, inq = [], False
    for ch in raw:
        if ch == '"':
            inq = not inq
        if ch == "#" and not inq:
            break
        s.append(ch)
    return "".join(s).strip()

def _toml_val(v):
    if v.startswith('"') and v.endswith('"'):
        return v[1:-1]
    if v in ("true", "false"):
        return v == "true"
    if v.startswith("[") and v.endswith("]"):
        inner = v[1:-1].strip()
        return [_toml_val(x.strip()) for x in inner.split(",") if x.strip()] if inner else []
    try:
        return int(v)
    except ValueError:
        try:
            return float(v)
        except ValueError:
            return v

def _parse_toml(text):
    try:
        import tomllib
        return tomllib.loads(text)
    except ImportError:
        return _mini_toml(text)

def ensure_policy_file():
    p = home_path("policy.toml")
    if not os.path.exists(p):
        atomic_write_text(p, DEFAULT_POLICY_TOML)
    return p

def load_policy():
    """返回嵌套字典 {section: {key: value}}，缺项用默认值补齐。文件损坏时抛 CtlError。"""
    base = _parse_toml(DEFAULT_POLICY_TOML)
    p = ensure_policy_file()
    try:
        with open(p, encoding="utf-8") as f:
            user = _parse_toml(f.read())
    except Exception as e:
        raise CtlError(f"策略文件解析失败：{p}（{e}）")
    for sec, kv in user.items():
        if isinstance(kv, dict):
            base.setdefault(sec, {}).update(kv)
    oul = str(base["usage_limit"].get("on_usage_limit", "wait_reset"))
    if oul not in ("notify", "wait_reset"):
        raise CtlError(f"策略文件 {p}：on_usage_limit 只能是 notify / wait_reset，现在是 {oul!r}")
    env = base.get("env") or {}
    if not isinstance(env, dict) or any(not isinstance(v, (str, int, float)) or isinstance(v, bool)
                                        for v in env.values()):
        raise CtlError(f"策略文件 {p}：[env] 里每一项都要是 名字 = \"值\"")
    base["env"] = {str(k): str(v) for k, v in env.items()}
    rs = str((base.get("feed") or {}).get("reasoning_summary") or "").strip().lower()
    if rs not in ("", "auto", "concise", "detailed", "none"):
        raise CtlError(f"策略文件 {p}：[feed] reasoning_summary 只能是空 / auto / concise / detailed / none，现在是 {rs!r}")
    return base

# ---------------------------------------------------------------- 进程身份（macOS / Linux 通用，不读 /proc）
_PS_ENV = None

def _ps_env():
    global _PS_ENV
    if _PS_ENV is None:
        _PS_ENV = dict(os.environ, LC_ALL="C", LANG="C")
    return _PS_ENV

def _ps(field, pid):
    try:
        pid = int(pid)
    except (TypeError, ValueError):
        return None
    if pid <= 0:
        return None
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return None
    except PermissionError:
        pass
    except OSError:
        return None
    try:
        r = subprocess.run(["ps", "-o", f"{field}=", "-p", str(pid)], capture_output=True, text=True,
                           timeout=15, env=_ps_env())
    except (OSError, subprocess.TimeoutExpired):
        return None
    out = " ".join((r.stdout or "").split())
    return out if r.returncode == 0 and out else None

# macOS：直接用 sysctl(KERN_PROC) 读内核的进程表（不用 ps：ps 是 setuid 程序，在 sandbox-exec 等受限环境里跑不了）。
# struct kinfo_proc 在 64 位 macOS 上是 648 字节：p_starttime@0（timeval）、p_stat@36、p_pid@40、
# kp_eproc.e_ppid@560、e_pgid@564。第一次使用时用本进程自检（pid/ppid/pgid 对得上才用），否则退回 ps。
_KP_SIZE = 648
_DARWIN = {"ok": None, "libc": None}


def _darwin_sysctl(mib):
    import ctypes
    if _DARWIN["libc"] is None:
        _DARWIN["libc"] = ctypes.CDLL(None, use_errno=True)
    libc = _DARWIN["libc"]
    arr = (ctypes.c_int * len(mib))(*mib)
    size = ctypes.c_size_t(0)
    if libc.sysctl(arr, len(mib), None, ctypes.byref(size), None, 0) != 0:
        return None
    for _ in range(5):
        buf = ctypes.create_string_buffer(size.value + _KP_SIZE * 32)
        size = ctypes.c_size_t(len(buf))
        if libc.sysctl(arr, len(mib), buf, ctypes.byref(size), None, 0) == 0:
            return buf.raw[:size.value]
        if ctypes.get_errno() != 12:   # ENOMEM = 进程表变大了，重试
            return None
    return None


def _darwin_parse(b, off=0):
    import struct
    sec, usec = struct.unpack_from("qi", b, off)
    stat = b[off + 36]
    pid = struct.unpack_from("i", b, off + 40)[0]
    ppid, pgid = struct.unpack_from("ii", b, off + 560)
    return {"pid": pid, "ppid": ppid, "pgid": pgid, "stat": "Z" if stat == 5 else ("T" if stat == 4 else "S"),
            "start": f"{sec}.{usec:06d}"}


def _darwin_ok():
    if _DARWIN["ok"] is None:
        ok = False
        if sys.platform == "darwin" and not os.environ.get("CODEXD_FORCE_PS"):
            try:
                b = _darwin_sysctl([1, 14, 1, os.getpid()])   # CTL_KERN, KERN_PROC, KERN_PROC_PID
                if b and len(b) == _KP_SIZE:
                    me = _darwin_parse(b)
                    ok = (me["pid"] == os.getpid() and me["ppid"] == os.getppid() and me["pgid"] == os.getpgrp()
                          and abs(float(me["start"]) - time.time()) < 10 * 365 * 86400)
            except Exception:
                ok = False
        _DARWIN["ok"] = ok
    return _DARWIN["ok"]


def _darwin_proc(pid):
    b = _darwin_sysctl([1, 14, 1, int(pid)])
    if not b or len(b) < _KP_SIZE:
        return None
    r = _darwin_parse(b)
    return r if r["pid"] == int(pid) else None


def proc_starttime(pid):
    """进程启动时间的标识字符串，用于防 PID 复用；进程不存在返回 None。
    macOS：内核记录的启动时刻 "秒.微秒"；Linux：`ps -o lstart=`（如 "Thu Dec 4 11:04:05 2026"，精度 1 秒，配合 pid 核对）。"""
    try:
        pid = int(pid)
    except (TypeError, ValueError):
        return None
    if pid <= 0:
        return None
    if _darwin_ok():
        r = _darwin_proc(pid)
        return r["start"] if r else None
    if sys.platform != "darwin" and not shutil.which("ps", path=_ps_env().get("PATH")):
        return _proc_lstart(pid)   # 精简容器里没有 procps：可选地读 /proc，格式与 ps lstart 相同
    return _ps("lstart", pid)


def _proc_lstart(pid):
    try:
        with open(f"/proc/{int(pid)}/stat") as f:
            fields = f.read().rsplit(")", 1)[1].split()
        with open("/proc/stat") as f:
            btime = next(int(x.split()[1]) for x in f if x.startswith("btime "))
        t = time.localtime(btime + int(fields[19]) / os.sysconf("SC_CLK_TCK"))
    except (OSError, ValueError, IndexError, StopIteration):
        return None
    return f"{time.strftime('%a %b', t)} {t.tm_mday} {time.strftime('%H:%M:%S %Y', t)}"


def start_epoch(s):
    """proc_starttime 的字符串 → Unix 秒；认不出返回 None。"""
    if not s:
        return None
    s = " ".join(str(s).split())
    if re.fullmatch(r"\d+\.\d+", s):
        return float(s)
    try:
        return time.mktime(time.strptime(s, "%a %b %d %H:%M:%S %Y"))
    except (ValueError, OverflowError):
        return None


lstart_epoch = start_epoch


def proc_start_epoch(pid):
    """进程启动时刻（Unix 秒；Linux 精度 1 秒，向下取整）；取不到返回 None。"""
    return start_epoch(proc_starttime(pid))


def proc_state(pid):
    """进程状态首字母（R/S/T/Z…；macOS 只区分 Z/T/S）；进程不存在返回 None。"""
    if _darwin_ok():
        try:
            r = _darwin_proc(int(pid))
        except (TypeError, ValueError):
            return None
        return r["stat"] if r else None
    s = _ps("stat", pid)
    return s[0] if s else None


def ps_table():
    """本机所有进程 [{pid, ppid, pgid, stat, start}]（macOS 读内核进程表，Linux 一次 ps）。失败返回 []。"""
    if _darwin_ok():
        b = _darwin_sysctl([1, 14, 0, 0])   # KERN_PROC_ALL
        if b:
            return [_darwin_parse(b, i) for i in range(0, len(b) - _KP_SIZE + 1, _KP_SIZE)]
    try:
        r = subprocess.run(["ps", "-A", "-o", "pid=,ppid=,pgid=,stat=,lstart="], capture_output=True, text=True,
                           timeout=30, env=_ps_env())
    except (OSError, subprocess.TimeoutExpired):
        return []
    out = []
    for line in (r.stdout or "").splitlines():
        f = line.split(None, 4)
        if len(f) < 5:
            continue
        try:
            out.append({"pid": int(f[0]), "ppid": int(f[1]), "pgid": int(f[2]), "stat": f[3],
                        "start": " ".join(f[4].split())})
        except ValueError:
            continue
    return out


def descendants(roots, table=None):
    """roots 的所有子孙进程 pid（不含 roots 本身；僵尸除外）。"""
    table = ps_table() if table is None else table
    kids = {}
    for p in table:
        kids.setdefault(p["ppid"], []).append(p)
    out, stack = set(), [int(r) for r in roots if r]
    while stack:
        for c in kids.get(stack.pop(), []):
            if c["pid"] not in out and not c["stat"].startswith("Z"):
                out.add(c["pid"])
                stack.append(c["pid"])
    return out


def group_members(pgid, table=None):
    table = ps_table() if table is None else table
    return [p["pid"] for p in table if p["pgid"] == pgid and not p["stat"].startswith("Z")]


def ancestors(pid=None, table=None):
    """pid（默认本进程）和它的所有祖先。"""
    table = ps_table() if table is None else table
    parent = {p["pid"]: p["ppid"] for p in table}
    cur = os.getpid() if pid is None else int(pid)
    out = {cur}
    while cur > 1 and cur in parent:
        cur = parent[cur]
        out.add(cur)
    return out

_BOOT_ID = None

def boot_id():
    """本次开机的标识：macOS 用 `sysctl -n kern.bootsessionuuid`（每次开机一个 UUID，不随校时变；
    老系统没有时退回 kern.boottime 秒数）；Linux 读内核的 boot_id（可选，读不到就 None）。
    测试可用环境变量 CODEXD_BOOT_ID 覆盖。"""
    global _BOOT_ID
    if os.environ.get("CODEXD_BOOT_ID"):
        return os.environ["CODEXD_BOOT_ID"]
    if _BOOT_ID is not None:
        return _BOOT_ID or None
    v = ""
    if sys.platform == "darwin":
        sysctl = "/usr/sbin/sysctl" if os.path.exists("/usr/sbin/sysctl") else "sysctl"
        try:
            r = subprocess.run([sysctl, "-n", "kern.bootsessionuuid"], capture_output=True, text=True, timeout=10)
            u = (r.stdout or "").strip()
            if r.returncode == 0 and re.fullmatch(r"[0-9A-Fa-f-]{16,}", u):
                v = f"darwin-{u.lower()}"
            else:
                r = subprocess.run([sysctl, "-n", "kern.boottime"], capture_output=True, text=True, timeout=10)
                m = re.search(r"sec\s*=\s*(\d+)", r.stdout or "")
                v = f"darwin-{m.group(1)}" if m else ""
        except (OSError, subprocess.TimeoutExpired):
            v = ""
    else:
        try:
            with open("/proc/sys/kernel/random/boot_id") as f:   # 只是可选来源：没有就当不知道
                v = f.read().strip()
        except OSError:
            v = ""
    _BOOT_ID = v
    return v or None

def short_host(h=None):
    return (h or socket.gethostname()).split(".")[0]

def host_info():
    return {"host": short_host(), "boot_id": boot_id(),
            "slurm_job": (os.environ.get("SLURM_JOB_ID") or None) if slurm_available() else None}

START_TOLERANCE_SEC = 2.0

def same_start(a, b):
    """两个 proc_starttime 标识是否指同一次启动：字符串相同，或都能换算成时刻且相差不超过 2 秒
    （Linux 的 lstart 由开机时刻 + 启动滴答算出，校时后会差 ±1 秒）。"""
    if a in (None, "") or b in (None, ""):
        return False
    a, b = " ".join(str(a).split()), " ".join(str(b).split())
    if a == b:
        return True
    ea, eb = start_epoch(a), start_epoch(b)
    return ea is not None and eb is not None and abs(ea - eb) <= START_TOLERANCE_SEC

def pid_matches(pid, start):
    """pid 在本机存活且启动时间吻合（±2 秒，防 PID 复用）；僵尸进程算已退出。"""
    if not pid or start in (None, ""):
        return False
    cur = proc_starttime(pid)
    return cur is not None and same_start(cur, start) and proc_state(pid) != "Z"

def lock_held(path):
    """别的进程是否持有 path 上的 flock（驱动运行期间一直持有 run/.driver.lock）。
    拿得到锁 = 没人持有（立即释放）；文件不存在 = 没人持有。只对本机进程有意义。"""
    try:
        fd = os.open(path, os.O_RDONLY)
    except OSError:
        return False
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
        except BlockingIOError:
            return True
        except OSError:
            return False
        fcntl.flock(fd, fcntl.LOCK_UN)
        return False
    finally:
        os.close(fd)

def slurm_available():
    """是否在 Slurm 集群上（能找到 squeue）。环境变量 CODEXD_SLURM=0/1 可强制（测试用）；
    CODEXD_SQUEUE 指向的命令也算。"""
    v = os.environ.get("CODEXD_SLURM")
    if v in ("0", "1"):
        return v == "1"
    cmd = os.environ.get("CODEXD_SQUEUE") or "squeue"
    return bool(shutil.which(cmd))

def slurm_job_state(jobid):
    """返回 'alive' / 'ended' / 'unknown'。命令可用环境变量 CODEXD_SQUEUE 覆盖（测试用）。没有 Slurm 时总是 unknown。"""
    if not jobid or not slurm_available():
        return "unknown"
    cmd = os.environ.get("CODEXD_SQUEUE", "squeue")
    try:
        r = subprocess.run([cmd, "-h", "-j", str(jobid), "-o", "%T"], capture_output=True, text=True, timeout=30)
    except (OSError, subprocess.TimeoutExpired):
        return "unknown"
    out = (r.stdout or "").strip()
    if r.returncode == 0 and out:
        return "alive"
    if r.returncode == 0 and not out:
        return "ended"
    if "Invalid job id" in (r.stderr or ""):
        return "ended"
    return "unknown"

# ---------------------------------------------------------------- 环境变量
# 启动驱动和 app-server 时去掉的「父代理会话」变量（参考 Orca parent-agent-session-env.ts）：
# 这些是启动者（Claude Code / Codex）自己的身份、消息通道和运行时选择，不属于独立启动的 Codex。
# 另外凡是 CLAUDECODE、CLAUDE_CODE_ 开头的一律去掉。
PARENT_AGENT_ENV_KEYS = (
    "CLAUDECODE", "CLAUDE_EFFORT", "CLAUDE_PID", "CLAUDE_AGENT_SDK_VERSION",
    "CODEX_THREAD_ID", "CODEX_SESSION_ID", "CODEX_TOOL_CALL_ID", "CODEX_VERSION", "CODEX_CI",
    "CODEX_PERMISSION_PROFILE", "CODEX_APPLY_PATCH_PRESERVE_LINE_ENDINGS", "CODEX_PLUGIN_METRICS_OUTPUT",
    "CODEX_WINDOWS_REGISTERED_CORE", "CODEX_SANDBOX", "CODEX_SANDBOX_NETWORK_DISABLED",
)

def is_claude_env_key(k):
    return k == "CLAUDECODE" or k.startswith("CLAUDE_CODE_")

# Claude Code 运行工具（Bash 等）时自己注入的变量：有其中任何一个，就说明是 Claude 在调用（codexctl approve 据此拒绝）。
# 用户长期 export 的 CLAUDE_CODE_USE_BEDROCK、CLAUDE_CODE_MAX_OUTPUT_TOKENS 等配置变量不算。
CLAUDE_RUNTIME_ENV_KEYS = ("CLAUDECODE", "CLAUDE_CODE_SESSION_ID", "CLAUDE_CODE_ENTRYPOINT")

def claude_runtime_keys(env=None):
    env = os.environ if env is None else env
    return [k for k in CLAUDE_RUNTIME_ENV_KEYS if env.get(k)]

def in_claude_env(env=None):
    """当前（或给定）环境是不是 Claude Code 的工具环境（有 CLAUDECODE / CLAUDE_CODE_SESSION_ID / CLAUDE_CODE_ENTRYPOINT）。"""
    return bool(claude_runtime_keys(env))

def clean_env(env=None, extra=None):
    """复制环境并去掉父代理会话变量；extra 里的键值再覆盖上去。"""
    e = dict(os.environ if env is None else env)
    for k in list(e):
        if is_claude_env_key(k) or k in PARENT_AGENT_ENV_KEYS:
            del e[k]
    if extra:
        e.update({str(k): str(v) for k, v in extra.items()})
    return e

def pid_namespace():
    """本进程所在 PID 命名空间的标识（Linux：PID 命名空间链接的内容，如 "pid:[4026531836]"）；取不到返回 None。
    驱动把它传给 app-server（CODEXD_PIDNS），codexd-detach 据此认出自己在 Codex 的 bubblewrap 沙箱里。只是可选来源。"""
    try:
        return os.readlink("/proc/self/ns/pid")
    except OSError:
        return None

# ---------------------------------------------------------------- 文件系统类型（网络盘上 SQLite 不可靠）
NETWORK_FS_TYPES = {
    "nfs", "nfs4", "nfsd", "smbfs", "smb", "smb2", "smb3", "cifs", "afpfs", "webdav", "davfs", "fuse.davfs",
    "sshfs", "fuse.sshfs", "osxfuse", "macfuse", "9p", "lustre", "gpfs", "beegfs", "ceph", "fuse.ceph",
    "glusterfs", "fuse.glusterfs", "afs", "ncpfs", "panfs", "fuse.s3fs", "fuse.rclone", "virtiofs", "vboxsf",
}

def _existing(path):
    p = os.path.abspath(os.path.expanduser(path))
    while p and not os.path.exists(p):
        q = os.path.dirname(p)
        if q == p:
            break
        p = q
    return p

def _fs_type_darwin(path):
    """macOS：解析 `mount` 输出，找挂载点最长匹配的那一行；返回 (类型, 是否 local)。"""
    try:
        r = subprocess.run(["mount"], capture_output=True, text=True, timeout=15)
    except (OSError, subprocess.TimeoutExpired):
        return None, None
    rp = os.path.realpath(path)
    best = None
    for line in (r.stdout or "").splitlines():
        m = re.match(r"^.* on (.+) \(([^,)]+)(.*)\)$", line)
        if not m:
            continue
        mp = m.group(1)
        if rp == mp or rp.startswith(mp.rstrip("/") + "/") or mp == "/":
            if best is None or len(mp) > len(best[0]):
                best = (mp, m.group(2).strip(), "local" in m.group(3))
    return (best[1], best[2]) if best else (None, None)

# Linux 上确定是本地盘的类型；其它（fuse / fuseblk / UNKNOWN (0x…) / 取不到）一律按网络盘处理：
# 多给一个任务级 CODEX_SQLITE_HOME 只影响 Codex 自己的线程列表，把 SQLite 放到网络盘上却可能写坏。
LINUX_LOCAL_FS_TYPES = {
    "ext2", "ext3", "ext4", "ext2/ext3", "xfs", "btrfs", "zfs", "f2fs", "jfs", "reiserfs", "bcachefs", "tmpfs", "ramfs",
    "overlay", "overlayfs", "squashfs", "vfat", "msdos", "exfat", "ntfs", "ntfs3", "hfsplus", "nilfs2", "devtmpfs",
}

def _fs_type_mountinfo(path):
    """可选：读挂载信息表 mountinfo，挂载点最长匹配的那一行的类型（带 fuse 子类型，如 fuse.sshfs）。"""
    try:
        with open("/proc/self/mountinfo", encoding="utf-8", errors="replace") as f:
            lines = f.read().splitlines()
    except OSError:
        return None
    rp = os.path.realpath(path)
    best = None
    for line in lines:
        left, sep, right = line.partition(" - ")
        if not sep:
            continue
        lf, rf = left.split(), right.split()
        if len(lf) < 5 or not rf:
            continue
        mp = re.sub(r"\\([0-7]{3})", lambda m: chr(int(m.group(1), 8)), lf[4])
        if rp == mp or rp.startswith(mp.rstrip("/") + "/") or mp == "/":
            if best is None or len(mp) > len(best[0]):
                best = (mp, rf[0])
    return best[1] if best else None

def _fs_type_linux(path):
    t = _fs_type_mountinfo(path)
    if t:
        return t
    for cmd in (["stat", "-f", "-c", "%T", path], ["df", "-PT", path]):
        try:
            r = subprocess.run(cmd, capture_output=True, text=True, timeout=15)
        except (OSError, subprocess.TimeoutExpired):
            continue
        if r.returncode != 0:
            continue
        out = (r.stdout or "").strip().splitlines()
        if cmd[0] == "stat" and out:
            return out[0].strip()
        if cmd[0] == "df" and len(out) >= 2 and len(out[1].split()) >= 2:
            return out[1].split()[1]
    return None

def fs_type(path):
    """path 所在文件系统的类型（小写，如 apfs / ext4 / nfs）；取不到返回 None。
    测试用环境变量 CODEXD_FS_TYPE 直接指定（例如 "nfs"）。"""
    forced = os.environ.get("CODEXD_FS_TYPE")
    if forced:
        return forced.strip().lower()
    p = _existing(path)
    if sys.platform == "darwin":
        t, local = _fs_type_darwin(p)
        if t and local is False and t.lower() not in NETWORK_FS_TYPES:
            return t.lower() + "(nonlocal)"
        return t.lower() if t else None
    t = _fs_type_linux(p)
    return t.lower() if t else None

def is_network_fs(path, probe=None, platform=None):
    """path 是否在网络文件系统上。probe 可注入（测试用），默认 fs_type。
    macOS 以 mount 的 local 标记为准；Linux 只有确定是本地盘类型（LINUX_LOCAL_FS_TYPES）才算本地，
    fuse / fuseblk / 认不出 / 取不到的一律按网络盘处理。"""
    t = (probe or fs_type)(path)
    plat = platform or sys.platform
    if not t:
        return plat != "darwin"
    t = t.lower()
    if t in NETWORK_FS_TYPES or t.endswith("(nonlocal)") or t.startswith("nfs") or t.startswith("smb"):
        return True
    if plat == "darwin":
        return False
    return t not in LINUX_LOCAL_FS_TYPES

def codex_home():
    """Codex 自己的 CODEX_HOME（默认 ~/.codex）。codexd 只用它判断文件系统类型，绝不读写里面的文件。"""
    return os.environ.get("CODEX_HOME") or os.path.expanduser("~/.codex")


# ---------------------------------------------------------------- 文本
def disp_width(s):
    return sum(2 if unicodedata.east_asian_width(c) in "WF" else 1 for c in s)

def clip(s, width):
    s = " ".join(str(s or "").split())
    if disp_width(s) <= width:
        return s
    out, w = [], 0
    for c in s:
        cw = 2 if unicodedata.east_asian_width(c) in "WF" else 1
        if w + cw > width - 1:
            break
        out.append(c)
        w += cw
    return "".join(out) + "…"

def pad(s, width):
    return s + " " * max(0, width - disp_width(s))

def estimate_tokens(text):
    """粗估 token 数：非 ASCII 字符约 1 token/字，ASCII 约 4 字符/token。"""
    non_ascii = sum(1 for c in text if ord(c) > 127)
    return non_ascii + (len(text) - non_ascii + 3) // 4


# ---------------------------------------------------------------- 登记表（codexctl 与驱动共用）
def registry_entries():
    """按 task_dir 去重（保留最后一次），保持首次登记顺序。"""
    seen, order = {}, []
    try:
        with open(home_path("registry.jsonl"), encoding="utf-8") as f:
            for line in f:
                try:
                    e = json.loads(line)
                    td = e["task_dir"]
                except (json.JSONDecodeError, KeyError, TypeError):
                    continue
                if td not in seen:
                    order.append(td)
                seen[td] = e
    except FileNotFoundError:
        pass
    return [seen[td] for td in order]

_UUID_RE = re.compile(r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$")

def claude_session_id():
    """当前进程所在的 Claude Code 会话 id（环境变量 CLAUDE_CODE_SESSION_ID，Bash 工具环境里有；
    Claude 子代理里是父会话 id）。不是 UUID 就当没有，返回 None。统一小写。"""
    v = (os.environ.get("CLAUDE_CODE_SESSION_ID") or "").strip()
    return v.lower() if _UUID_RE.match(v) else None

def register_task(td, claude_session_id=None, create=True):
    """登记任务目录。每条带 feed 路径，外部可视化程序据此发现所有任务的时间线。
    - 未登记：create=True 时追加一行（有 claude_session_id 就带上 claude_session_ids）。
    - 已登记：给了 claude_session_id 且该任务的列表里还没有 → 追加一行合并后的完整列表
      （沿用首次的 registered_at，保留最后一行的其他字段）；否则不动。
    读取方都是「同一 task_dir 以最后一行为准」，所以这里合并该 task_dir 所有行里出现过的 id，绝不让后写的行丢掉列表。
    返回是否写了一行。"""
    td = os.path.realpath(td)
    sid = claude_session_id
    p = home_path("registry.jsonl")
    with open(p + ".lock", "a") as lf:
        fcntl.flock(lf, fcntl.LOCK_EX)
        first_at, last, sids = None, None, []
        try:
            with open(p, encoding="utf-8") as f:
                for line in f:
                    try:
                        e = json.loads(line)
                        if e["task_dir"] != td:
                            continue
                    except (json.JSONDecodeError, KeyError, TypeError):
                        continue
                    if first_at is None:
                        first_at = e.get("registered_at")
                    last = e
                    for s in e.get("claude_session_ids") or []:
                        if isinstance(s, str) and s and s not in sids:
                            sids.append(s)
        except FileNotFoundError:
            pass
        if last is None:
            if not create:
                return False
            rec = {"task_id": os.path.basename(td), "task_dir": td, "feed": feed_path(td), "registered_at": now_iso()}
            if sid:
                rec["claude_session_ids"] = [sid]
        else:
            if not sid or sid in sids:
                return False
            rec = dict(last)
            rec.update({"task_id": last.get("task_id") or os.path.basename(td), "task_dir": td,
                        "feed": last.get("feed") or feed_path(td),
                        "registered_at": first_at or last.get("registered_at") or now_iso(),
                        "claude_session_ids": sids + [sid]})
        with open(p, "a", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")
        return True

# ---------------------------------------------------------------- 可视化时间线 run/feed.jsonl
FEED_VERSION = 1
FEED_ACTORS = ("codex", "codex_subagent", "commander", "driver")

def feed_path(task_dir):
    return os.path.join(run_dir(os.path.realpath(task_dir)), "feed.jsonl")

def now_iso_ms():
    return _dt.datetime.now().astimezone().isoformat(timespec="milliseconds")

def clip_text(s, limit, keep_head=None):
    """截断长正文：保留开头 keep_head 字符和结尾其余部分（默认头 1/3、尾 2/3），中间注明省略了多少。
    返回 (文本, 原长度, 是否截断)。"""
    s = "" if s is None else str(s)
    n = len(s)
    limit = int(limit or 0)
    if limit <= 0 or n <= limit:
        return s, n, False
    head = keep_head if keep_head is not None else limit // 3
    tail = max(0, limit - head)
    note = f"\n…[已截断：共 {n} 字符，省略中间 {n - head - tail} 字符；完整内容见 run/raw/]…\n"
    return s[:head] + note + (s[-tail:] if tail else ""), n, True

def _feed_last_seq(path):
    seq = 0
    for line in tail_lines(path, 50, max_bytes=1024 * 1024):
        try:
            seq = max(seq, int(json.loads(line).get("seq") or 0))
        except Exception:
            continue
    return seq

def feed_append(task_dir, actor, kind, text="", task=None, round=None, turn_id=None, thread_id=None, extra=None):
    """往 <task_dir>/run/feed.jsonl 追加一条记录（flock 加锁，seq 在任务内严格递增，一次 write 写完整行）。
    驱动、codexctl 等多个进程可以并发调用。返回写入的记录。"""
    td = os.path.realpath(task_dir)
    rd = run_dir(td)
    os.makedirs(rd, exist_ok=True)
    path = os.path.join(rd, "feed.jsonl")
    seqf = os.path.join(rd, ".feed.seq")
    with open(os.path.join(rd, ".feed.lock"), "a") as lf:
        fcntl.flock(lf, fcntl.LOCK_EX)
        seq = None
        try:
            with open(seqf) as f:
                seq = int(f.read().strip())
        except (FileNotFoundError, ValueError):
            seq = None
        if seq is None or (seq == 0 and os.path.exists(path)):
            seq = _feed_last_seq(path)
        seq += 1
        rec = {"v": FEED_VERSION, "ts": now_iso_ms(), "seq": seq, "task": task or os.path.basename(td),
               "round": round, "turn_id": turn_id, "thread_id": thread_id, "actor": actor, "kind": kind,
               "text": "" if text is None else str(text), "extra": extra or {}}
        line = (json.dumps(rec, ensure_ascii=False, default=str) + "\n").encode("utf-8")
        fd = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o644)
        try:
            os.write(fd, line)
        finally:
            os.close(fd)
        with open(seqf, "w") as f:
            f.write(f"{seq}\n")
    if seq == 1:
        try:
            register_task(td)
        except Exception:
            pass
    return rec

def read_feed(task_dir, after_seq=0):
    out = []
    try:
        with open(feed_path(task_dir), encoding="utf-8") as f:
            for line in f:
                try:
                    r = json.loads(line)
                except ValueError:
                    continue
                if int(r.get("seq") or 0) > after_seq:
                    out.append(r)
    except FileNotFoundError:
        pass
    return out
