#!/usr/bin/env python3
"""cc-remote-chat v2 计算节点 agent（docs/SPEC_V2_TUI.md 第 2 节）。

独立脚本：只用标准库、兼容 Python 3.8+、不 import ccr。真实模式下源码作为
`python3 -I -u -c <源码>` 的参数在计算节点（srun step）里执行；本地 fake 模式直接运行本文件。
本机模式（命令行参数 `--local`，见 SPEC §9）：app 在本地 Mac 上直接运行本文件，驱动本机的交互式 claude；
用 argv 标志而不是环境变量传递，避免任何 CCR_* 变量经 tmux server 漏进 claude 的环境。

协议：stdin/stdout 每行一个 JSON。
  请求 {"id":int,"op":str,...} -> 响应 {"id":int,"ok":true,"result":...} / {"id":int,"ok":false,"error":"..."}
  事件（无 id）{"ev":str,...}

红线：除 ~/.cc-remote-chat/keys/<指纹>.json（用户选择了 API key 时由 start 写入，0600、O_NOFOLLOW，
内容严格为 {"env":{"ANTHROPIC_AUTH_TOKEN":…[,"ANTHROPIC_BASE_URL":…]}}，见 write_key_file）外不写任何文件，
绝不写 ~/.claude*；
Codex 任务（codexd，SPEC §17）：只读登记表与任务的 run/state.json、run/feed.jsonl；用户在界面上点「插话 / 排队 / 打断 / 回答」时
调用用户自己的 codexctl（子命令白名单、--by 用户、argv 列表），由 codexctl 写 codexd 自己的文件，本脚本不直接写；
不设置任何环境变量；tmux 一律 -L ccr -f /dev/null（本机模式可由 --tmux-label 换成别的名字，内置模式用 ccr-app）；
claude 参数逐项白名单；按键白名单；文本经 load-buffer 的 stdin 传入，绝不经 shell 拼接。
明文 API key 只经 stdin 的 JSON 请求到达，不进 argv/env/日志/错误信息（argv 里只有 key 文件路径）。
fake 分支只在环境变量 CCR_FAKE=1 时启用（真实模式经 ssh 启动时不会有该变量）。
"""
import glob
import hashlib
import json
import os
import re
import select
import shlex
import shutil
import signal
import socket
import stat
import subprocess
import sys
import threading
import time
import unicodedata

IDLE_EXIT = 90.0
MAX_LINE = 8 * 1024 * 1024
MAX_PASTE = 200000
MAX_KEYS = 40
MAX_STR = 20000
MAX_BATCH = 300
MAX_TRANSCRIPT_READ = 16 * 1024 * 1024
KEEPER = "_ccr_keeper"
PREFIX = "ccr-"

SID_RE = re.compile(r"s[0-9a-f]{12}\Z")
UUID_RE = re.compile(r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}\Z")
MODEL_RE = re.compile(r"[A-Za-z0-9._:\[\]][A-Za-z0-9._:\-\[\]]{0,79}\Z")
PERMISSION_MODES = ("acceptEdits", "auto", "bypassPermissions", "manual", "dontAsk", "plan")
EFFORTS = ("low", "medium", "high", "xhigh", "max")
# flag -> 取值校验（None = 不带值）
ARG_SPEC = {
    "--resume": lambda v: bool(UUID_RE.match(v)),
    "--model": lambda v: bool(MODEL_RE.match(v)),
    "--permission-mode": lambda v: v in PERMISSION_MODES,
    "--dangerously-skip-permissions": None,
    "--effort": lambda v: v in EFFORTS,
    # 只允许 agent 自己生成的 key 文件路径（validate_args(allow_settings=True)）；本地传入的 --settings 一律拒绝
    "--settings": lambda v: settings_path_ok(v),
}
# API key（start 的 api_key 字段）与 key 文件
API_KEY_RE = re.compile(r"[A-Za-z0-9._-]{8,256}\Z")
BASE_URL_RE = re.compile(r"https?://[A-Za-z0-9.-]+(:[0-9]{1,5})?(/[A-Za-z0-9._~/-]*)?\Z")
MAX_BASE_URL = 200
KEY_DIR_PARTS = (".cc-remote-chat", "keys")
MAX_KEY_FILE = 4096
# C-b：把正在运行的 Bash 命令转入后台（CLI 提示 "ctrl+b ctrl+b (twice)"：send-keys 不经过 tmux 前缀键，一次即可）；
# C-x C-s：立即发送排队的消息（中断当前生成）。只由用户点击/和弦触发（§0.5）。
# C-v：claude 自己的"粘贴剪贴板图片"（CLI 在 macOS 上自己读系统剪贴板，输入框出现 [Image #N]）。只在用户于本机会话的
# 输入框里按 ⌘V 粘贴图片时由 session.paste_image 发送（本程序不读剪贴板；服务器会话不发：远端 claude 读不到这台 Mac 的剪贴板）。
# x / C-k：停止子代理（CLI 2.1.332 底部子代理列表里 x = 停止选中的子代理；输入框里 Ctrl+X Ctrl+K 两次 = 停止全部后台
# 子代理）。只给 session 的 stop_subagent / stop_all_subagents 用（session / server 的通用按键白名单里没有），
# 而且必须带对应的 guard（KEY_GUARDS）：x 打进输入框就是一个字，C-k 在输入框里是删到行尾。
KEYS = frozenset("Enter Escape Up Down Left Right Tab BTab BSpace Space C-c C-u C-b C-x C-s C-v C-k "
                 "1 2 3 4 5 6 7 8 9 s y n x".split())
KEY_GUARDS = {"x": "agents_sel", "C-k": "input_empty"}
KEY_ALONE = {"x": ["x"], "C-k": ["C-x", "C-k"]}   # 这些键只能以这个固定序列单独发送
SESSION_FIELDS = ("pid", "sessionId", "status", "cwd", "kind", "entrypoint")
TRANSCRIPT_TYPES = ("user", "assistant", "system", "custom-title", "ai-title", "summary")   # 后三种只用来取会话标题
# 子代理（<transcript 目录>/<sessionId>/subagents/agent-<id>.jsonl + .meta.json）
SUBAGENT_TYPES = ("user", "assistant")
SUBAGENT_FILE_RE = re.compile(r"agent-([A-Za-z0-9_-]{1,64})\.(jsonl|meta\.json)\Z")
MAX_SUBAGENTS = 50                 # 每个会话最多跟踪最近活动的 50 个子代理
MAX_SUBAGENT_FILES = 5000          # 目录里最多看这么多个文件名（防御）
MAX_META_BYTES = 64 * 1024
MAX_META_KEYS = 40
MAX_META_STR = 2000
MAX_SUB_ENTRY_BYTES = 256 * 1024   # 单条子代理记录序列化后的上限（超出则更狠地截断字符串）
MAX_SUB_READ = 4 * 1024 * 1024     # 每个子代理每次轮询最多读这么多字节
SUB_SCAN_INTERVAL = 2.0            # 目录扫描间隔；已结束的子代理也只在扫描时检查
# 图片引用（可视化）：大图片块的 base64 不随条目转发，换成 ccr_ref 引用，本地需要时用 blob op 按引用重读
INLINE_IMAGE_MAX = 16384           # base64 短于它的图片继续内联
MAX_BLOB_LINE = 48 * 1024 * 1024   # blob op 重读一行的上限（按块读到换行为止，不会先读满）
BLOB_CHUNK = 256 * 1024            # blob op 每次读多少
MAX_BLOB_WORKERS = 2               # blob op 在独立线程里执行，最多同时 2 个（不占用主循环：按键/截屏/ping 不排队）
MAX_BLOB_QUEUE = 16                # 排队中的 blob 请求上限（超出直接回 busy）
MAX_BLOB_DATA = 16 * 1024 * 1024   # 单张图片 base64 上限
MAX_REF_BLOCKS = 200               # 每条记录最多检查这么多个内容块
MAX_KNOWN_SESSIONS = 32            # 每个会话记住最近这么多个 claude sessionId（blob 授权）
AGENT_ID_RE = re.compile(r"[A-Za-z0-9_-]{1,64}\Z")
REF_PATH_RE = re.compile(r"[0-9]{1,4}(?:-[0-9]{1,4})?\Z")
REF_HASH_RE = re.compile(r"[0-9a-f]{16}\Z")
O_NOFOLLOW = getattr(os, "O_NOFOLLOW", 0)
O_NONBLOCK = getattr(os, "O_NONBLOCK", 0)
O_DIRECTORY = getattr(os, "O_DIRECTORY", 0)

FAKE = os.environ.get("CCR_FAKE") == "1"
# 本机模式：只由命令行参数 --local 开启（真实远端以 `python3 -I -u -c <源码>` 运行，sys.argv == ["-c"]）
LOCAL = "--local" in sys.argv[1:]
# 本机模式下 claude 由用户的登录 shell 以"登录 + 交互式"启动（= 在终端.app 里敲 claude）；
# 只接受 POSIX 风格的 shell（命令串里用了 "$@"），否则退回 /bin/zsh。
LOCAL_SHELLS = ("zsh", "bash", "sh", "ksh", "dash", "mksh")
LOCAL_SHELL_FALLBACK = ("/bin/zsh", "/bin/bash")
LOCAL_TMUX_CANDIDATES = ("/opt/homebrew/bin/tmux", "/usr/local/bin/tmux")
DEFAULT_TMUX_LABEL = "ccr"
TMUX_LABEL_RE = re.compile(r"[A-Za-z0-9_-]{1,32}\Z")
# macOS 14 起系统自带 tmux-256color 的 terminfo；12/13 没有，本机会话改用 screen-256color（见 op_start）
TMUX_TERMINFO = "/usr/share/terminfo/74/tmux-256color"


def parse_local_opts(argv):
    """本机模式的可选参数（只由本地 app 经 argv 传入，内置模式用）：
    --tmux=<绝对路径>：用这个 tmux（.app 里自带的那份），不在 PATH / Homebrew 里找；
    --tmux-label=<名字>：tmux -L 的套接字名（默认 ccr）。
    返回 (tmux 路径或 None, 标签)；取值不合法抛 ValueError（宁可起不来，也不能退回默认的 -L ccr）。"""
    path, label = None, DEFAULT_TMUX_LABEL
    for a in argv:
        if a.startswith("--tmux="):
            path = a[len("--tmux="):]
            if not path.startswith("/") or "\x00" in path or "/../" in path + "/":
                raise ValueError("--tmux 必须是绝对路径")
        elif a.startswith("--tmux-label="):
            label = a[len("--tmux-label="):]
            if not TMUX_LABEL_RE.match(label):
                raise ValueError("--tmux-label 不合法")
    return path, label


try:
    ARG_TMUX, TMUX_LABEL = parse_local_opts(sys.argv[1:]) if LOCAL else (None, DEFAULT_TMUX_LABEL)
except ValueError as _e:
    sys.stderr.write("node_agent：%s\n" % _e)
    sys.exit(2)
if FAKE and os.environ.get("CCR_FAKE_IDLE_EXIT"):  # 仅 fake 测试：缩短空闲退出时间
    IDLE_EXIT = max(0.5, float(os.environ["CCR_FAKE_IDLE_EXIT"]))


class OpError(Exception):
    def __init__(self, msg, code=None):
        Exception.__init__(self, msg)
        self.code = code   # 可选的机器可读错误码（随响应 "code" 字段返回）


# ------------------------------------------------------------------ 输出
_out_lock = threading.Lock()


def emit(obj):
    data = (json.dumps(obj, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8", "replace")
    with _out_lock:
        try:
            sys.stdout.buffer.write(data)
            sys.stdout.buffer.flush()
        except (OSError, ValueError):
            pass


# ------------------------------------------------------------------ tmux
_tmux = {"path": None, "version": None}


def home_dir():
    return os.path.expanduser("~")


def resolve_tmux():
    if _tmux["path"]:
        return _tmux["path"]
    path = None
    if LOCAL and ARG_TMUX:   # 本地 app 指定的 tmux（内置模式）：只用它，不再到别处找
        if not _executable(ARG_TMUX):
            raise OpError("找不到指定的 tmux：%s" % ARG_TMUX)
        path = ARG_TMUX
    elif FAKE:
        path = os.environ.get("CCR_FAKE_TMUX") or shutil.which("tmux")
    elif LOCAL:
        path = local_tmux()
    else:
        cand = os.path.join(home_dir(), ".local", "x86_64", "bin", "tmux")
        if os.path.isfile(cand) and os.access(cand, os.X_OK):
            path = cand
        else:
            try:
                r = subprocess.run(["bash", "-lc", "command -v tmux"], stdin=subprocess.DEVNULL,
                                   stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=20)
                lines = [x.strip() for x in r.stdout.decode("utf-8", "replace").splitlines() if x.strip()]
                if r.returncode == 0 and lines and lines[-1].startswith("/"):
                    path = lines[-1]
            except (OSError, subprocess.TimeoutExpired):
                path = None
    if not path:
        raise OpError("本机找不到 tmux（可用 brew install tmux 安装）" if LOCAL else "计算节点上找不到 tmux")
    _tmux["path"] = path
    return path


def _executable(p):
    return isinstance(p, str) and p.startswith("/") and os.path.isfile(p) and os.access(p, os.X_OK)


def local_tmux():
    """本机 tmux：PATH 里的 tmux，其次 Homebrew（Apple 芯片 / Intel）的默认位置；找不到返回 None。"""
    p = shutil.which("tmux")
    if p and not p.startswith("/"):
        p = os.path.abspath(p)
    if _executable(p):
        return p
    for c in LOCAL_TMUX_CANDIDATES:
        if _executable(c):
            return c
    return None


def _listed_shells():
    try:
        with open("/etc/shells", "rb") as f:
            raw = f.read(64 * 1024).decode("utf-8", "replace")
    except OSError:
        return set()
    return set(x.strip() for x in raw.splitlines() if x.strip() and not x.strip().startswith("#"))


def local_shell():
    """本机启动 claude 用的 shell：$SHELL（必须是 /etc/shells 里列出的绝对路径、POSIX 风格、可执行），否则 /bin/zsh。"""
    sh = os.environ.get("SHELL") or ""
    if sh in _listed_shells() and os.path.basename(sh) in LOCAL_SHELLS and _executable(sh):
        return sh
    for c in LOCAL_SHELL_FALLBACK:
        if _executable(c):
            return c
    return LOCAL_SHELL_FALLBACK[0]


def tmux(args, input_bytes=None, timeout=15):
    """运行 tmux -L ccr -f /dev/null <args>（标签见 TMUX_LABEL），返回 (rc, stdout, stderr)（文本）。"""
    argv = [resolve_tmux(), "-L", TMUX_LABEL, "-f", "/dev/null"] + list(args)
    try:
        r = subprocess.run(argv, input=input_bytes if input_bytes is not None else b"",
                           stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=timeout)
    except subprocess.TimeoutExpired:
        return 124, "", "tmux 命令超时"
    except OSError as e:
        return 127, "", "无法执行 tmux：%s" % e
    return r.returncode, r.stdout.decode("utf-8", "replace"), r.stderr.decode("utf-8", "replace")


def tmux_version():
    if _tmux["version"] is None:
        try:
            r = subprocess.run([resolve_tmux(), "-V"], stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                               stderr=subprocess.PIPE, timeout=10)
            _tmux["version"] = r.stdout.decode("utf-8", "replace").strip()
        except (OSError, subprocess.TimeoutExpired):
            _tmux["version"] = ""
    return _tmux["version"]


def tmux_err(stderr, what):
    msg = (stderr or "").strip().splitlines()
    tail = msg[-1] if msg else ""
    if "can't find" in tail or "no server running" in tail or "no such" in tail.lower():
        return OpError("会话不存在或已结束")
    return OpError("%s失败：%s" % (what, tail[:300] or "未知错误"))


def list_session_names():
    rc, out, err = tmux(["list-sessions", "-F", "#{session_name}"])
    if rc != 0:
        return None  # server 未运行
    return [x for x in out.splitlines() if x]


def server_gone(stderr):
    """tmux 报错是否**确定**表示 server 不存在（其它错误如超时只是暂时失败）。"""
    e = stderr or ""
    return "no server running" in e or ("error connecting to" in e and (
        "No such file" in e or "Connection refused" in e))


def list_panes():
    """{session_name: (pane_pid, pane_dead, exit_status)}（每个会话取第一个 pane）；失败（含 server 未运行）返回 None。"""
    return list_panes_ex()[0]


def list_panes_ex():
    """(panes|None, server_gone)：失败时第二项表示是否确定是 server 不存在（区别于 tmux 暂时失败/超时）。"""
    rc, out, err = tmux(["list-panes", "-a", "-F",
                         "#{session_name}\t#{pane_pid}\t#{pane_dead}\t#{pane_dead_status}"])
    if rc != 0:
        return None, server_gone(err)
    return _parse_panes(out), False


def _parse_panes(out):
    res = {}
    for line in out.splitlines():
        parts = line.split("\t")
        if len(parts) < 4 or parts[0] in res:
            continue
        try:
            pid = int(parts[1])
        except ValueError:
            pid = None
        try:
            st = int(parts[3]) if parts[3] != "" else None
        except ValueError:
            st = None
        dead = parts[2] == "1"
        res[parts[0]] = (pid, dead, st if dead else None)
    return res


def server_alive():
    return list_session_names() is not None


def check_sid(params):
    sid = params.get("sid")
    if not isinstance(sid, str) or not SID_RE.match(sid):
        raise OpError("无效的会话 id")
    return sid


def target(sid):
    return "=" + PREFIX + sid + ":"


# ------------------------------------------------------------------ 进程树 / session json
def child_map():
    """{ppid: [pid,...]}：Linux 用 /proc，否则 ps -A -o pid=,ppid=。"""
    m = {}
    if os.path.isdir("/proc/self"):
        for d in os.listdir("/proc"):
            if not d.isdigit():
                continue
            try:
                with open("/proc/%s/stat" % d, "rb") as f:
                    s = f.read().decode("utf-8", "replace")
                ppid = int(s[s.rindex(")") + 2:].split()[1])
            except (OSError, ValueError, IndexError):
                continue
            m.setdefault(ppid, []).append(int(d))
        return m
    try:
        r = subprocess.run(["ps", "-A", "-o", "pid=,ppid="], stdin=subprocess.DEVNULL,
                           stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=10)
    except (OSError, subprocess.TimeoutExpired):
        return m
    for line in r.stdout.decode("utf-8", "replace").splitlines():
        parts = line.split()
        if len(parts) == 2 and parts[0].isdigit() and parts[1].isdigit():
            m.setdefault(int(parts[1]), []).append(int(parts[0]))
    return m


def descendants(pid, cmap=None):
    cmap = child_map() if cmap is None else cmap
    out, todo, seen = [], [pid], set()
    while todo and len(out) < 2000:
        p = todo.pop(0)
        if p in seen:
            continue
        seen.add(p)
        out.append(p)
        todo.extend(cmap.get(p, ()))
    return out


def sessions_dir():
    return os.path.join(home_dir(), ".claude", "sessions")


def read_session_json(pid):
    try:
        with open(os.path.join(sessions_dir(), "%d.json" % pid), "rb") as f:
            raw = f.read(1024 * 1024)
        d = json.loads(raw.decode("utf-8", "replace"))
    except (OSError, ValueError):
        return None
    if not isinstance(d, dict):
        return None
    return {k: d.get(k) for k in SESSION_FIELDS}


def find_claude(pane_pid, cmap=None):
    """在 pane 进程树（含 pane_pid 自身）里找有 ~/.claude/sessions/<pid>.json 的进程。"""
    if not pane_pid:
        return None, None
    for p in descendants(pane_pid, cmap):
        d = read_session_json(p)
        if d is not None:
            return p, d
    return None, None


def pid_alive(pid):
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except OSError:
        return True


def find_transcript(session_id, cwd=None):
    if not isinstance(session_id, str) or not UUID_RE.match(session_id):
        return None
    base = os.path.join(home_dir(), ".claude", "projects")
    if isinstance(cwd, str) and cwd:
        p = os.path.join(base, re.sub(r"[^A-Za-z0-9]", "-", cwd), session_id + ".jsonl")
        if os.path.isfile(p):
            return p
    hits = glob.glob(os.path.join(glob.escape(base), "*", session_id + ".jsonl"))
    if not hits:
        return None
    hits.sort(key=lambda h: os.path.getmtime(h) if os.path.exists(h) else 0, reverse=True)
    return hits[0]


def truncate_strings(obj, flag, limit=MAX_STR):
    if isinstance(obj, str):
        if len(obj) > limit:
            flag[0] = True
            return obj[:limit]
        return obj
    if isinstance(obj, list):
        return [truncate_strings(x, flag, limit) for x in obj]
    if isinstance(obj, dict):
        return {k: truncate_strings(v, flag, limit) for k, v in obj.items()}
    return obj


def _json_len(obj):
    try:
        return len(json.dumps(obj, ensure_ascii=False, separators=(",", ":")).encode("utf-8", "replace"))
    except (TypeError, ValueError):
        return 0


def _b64_size(data):
    pad = 2 if data.endswith("==") else 1 if data.endswith("=") else 0
    return max(0, len(data) * 3 // 4 - pad)


def _ref_block(block, ref_base, path):
    """大图片块（base64 ≥ INLINE_IMAGE_MAX）→ ccr_ref 引用块；不需要替换返回 None。

    ref = <kind>.<标识>.<该行字节偏移>.<块路径>.<data 的 sha256 前 16 位>：
      kind=m（主 transcript，标识 = sessionId）/ a（子代理，标识 = sessionId.agentId）；
      块路径 = message.content 下标，tool_result 内的图片为 "i-j"（content[i].content[j]）。"""
    if not isinstance(block, dict) or block.get("type") != "image":
        return None
    src = block.get("source")
    if not isinstance(src, dict) or src.get("type") != "base64":
        return None
    data = src.get("data")
    if not isinstance(data, str) or len(data) < INLINE_IMAGE_MAX:
        return None
    kind, ident, offset = ref_base
    digest = hashlib.sha256(data.encode("ascii", "replace")).hexdigest()[:16]
    ref = "%s.%s.%d.%s.%s" % (kind, ident, offset, "-".join(str(i) for i in path), digest)
    mt = src.get("media_type")
    out = dict(block)
    out["source"] = {"type": "ccr_ref", "media_type": mt if isinstance(mt, str) and len(mt) <= 64 else None,
                     "ref": ref, "bytes": _b64_size(data)}
    return out


def _drop_tur_dups(tur):
    """toolUseResult 里与 message.content 重复的图片 base64（Read 图片的 file.base64、MCP 截图列表）
    以及超长的 originalFile/originalFileContents（显示用不到，diff 用 structuredPatch）直接丢掉。"""
    if isinstance(tur, dict):
        out = None
        f = tur.get("file")
        if isinstance(f, dict) and isinstance(f.get("base64"), str):
            f = dict(f)
            del f["base64"]
            f["ccr_dropped"] = "base64"
            out = dict(tur, file=f)
        for k in ("originalFile", "originalFileContents"):
            v = tur.get(k)
            if isinstance(v, str) and len(v) > MAX_STR:
                out = dict(out if out is not None else tur)
                out[k] = None
                out.setdefault("ccr_dropped", k)
        return tur if out is None else out
    if isinstance(tur, list):
        changed = False
        items = []
        for x in tur[:MAX_REF_BLOCKS]:
            src = x.get("source") if isinstance(x, dict) and x.get("type") == "image" else None
            if isinstance(src, dict) and src.get("type") == "base64":
                x = dict(x, source={"type": "ccr_dropped", "media_type": src.get("media_type")})
                changed = True
            items.append(x)
        return items + tur[MAX_REF_BLOCKS:] if changed else tur
    return tur


def refify_entry(d, ref_base):
    """把条目里的大图片换成引用（message.content 的图片块、tool_result 内的图片块、转发的 attachment 的 prompt 块），
    并丢掉 toolUseResult 里的重复数据。"""
    msg = d.get("message")
    if isinstance(msg, dict) and isinstance(msg.get("content"), list):
        content = list(msg["content"])
        changed = False
        for i, b in enumerate(content[:MAX_REF_BLOCKS]):
            nb = _ref_block(b, ref_base, (i,))
            if nb is None and isinstance(b, dict) and b.get("type") == "tool_result" and isinstance(b.get("content"), list):
                inner = list(b["content"])
                hit = False
                for j, x in enumerate(inner[:MAX_REF_BLOCKS]):
                    nx = _ref_block(x, ref_base, (i, j))
                    if nx is not None:
                        inner[j] = nx
                        hit = True
                if hit:
                    nb = dict(b, content=inner)
            if nb is not None:
                content[i] = nb
                changed = True
        if changed:
            d = dict(d, message=dict(msg, content=content))
    att = d.get("attachment") if d.get("type") == "attachment" else None
    if isinstance(att, dict) and isinstance(att.get("prompt"), list):   # 回复中发送、带图片的消息（note_attachment）
        blocks = list(att["prompt"])
        changed = False
        for i, b in enumerate(blocks[:MAX_REF_BLOCKS]):
            nb = _ref_block(b, ref_base, (i,))
            if nb is not None:
                blocks[i] = nb
                changed = True
        if changed:
            d = dict(d, attachment=dict(att, prompt=blocks))
    if "toolUseResult" in d:
        tur = _drop_tur_dups(d["toolUseResult"])
        if tur is not d["toolUseResult"]:
            d = dict(d, toolUseResult=tur)
    return d


def _queued_prompt(prompt):
    """queued_command 的 prompt（字符串；带图片时是 [文字块, 图片块…]）→ 字符串 / 块列表；没有内容返回 None。
    块列表只保留 text（只留 text 字段）与 image（refify_entry 把大图换成引用），其它块换成只有 type 的占位：
    下标与原行一一对应，图片引用的块路径（op_blob）据此回到原行的 attachment.prompt[i]。"""
    if isinstance(prompt, str):
        return prompt if prompt.strip() else None
    if not isinstance(prompt, list):
        return None
    out = []
    has = False
    for b in prompt[:MAX_REF_BLOCKS]:
        if isinstance(b, dict) and b.get("type") == "text" and isinstance(b.get("text"), str):
            out.append({"type": "text", "text": b["text"]})
            has = has or bool(b["text"].strip())
        elif isinstance(b, dict) and b.get("type") == "image":
            out.append(b)
            has = True
        else:
            t = b.get("type") if isinstance(b, dict) else None
            out.append({"type": t[:32] if isinstance(t, str) else "unknown"})
    return out if has else None


def note_attachment(d):
    """主 transcript 的 attachment 条目 → 精简版；只认 CLI 在回复中途吸收的排队命令（`attachment.type == "queued_command"`，
    CLI 2.1.330–2.1.332 实测这两种都**只**写成 attachment、不另写 user 条目），其它 attachment（环境、技能清单…）返回 None：
    - 子代理/后台任务通知：`commandMode` 或 `origin.kind` 为 task-notification（prompt 只取文字）；
    - 用户在回复进行中发出的消息：`commandMode == "prompt"` 且 `origin.kind` 为 human / 缺省（CLI 自己标了 isMeta 的不转发），
      或 peer（别的会话发来的，CLI 记为 isMeta，前端显示为系统行）；prompt 是字符串或 [文字块, 图片块…]。
      带 `source_uuid`（≤64 字符）供前端去重：压缩后 CLI 会把 peer 交接消息原样再写一遍。
    只保留 type/uuid/parentUuid/timestamp/isSidechain 与 attachment 的 type/commandMode/origin.kind(/name)/prompt(/source_uuid)。"""
    a = d.get("attachment")
    if not isinstance(a, dict) or a.get("type") != "queued_command":
        return None
    origin = a.get("origin") if isinstance(a.get("origin"), dict) else {}
    kind = origin.get("kind") if isinstance(origin.get("kind"), str) else None
    if a.get("commandMode") == "task-notification" or kind == "task-notification":
        mode = "task-notification"
        prompt = a.get("prompt")
        if isinstance(prompt, list):   # 防御：内容块形式只取文字
            prompt = "\n".join(str(b.get("text") or "") for b in prompt if isinstance(b, dict) and b.get("type") == "text")
        if not isinstance(prompt, str) or not prompt.strip():
            return None
    elif a.get("commandMode") == "prompt" and kind in (None, "human", "peer"):
        if a.get("isMeta") and kind != "peer":
            return None
        mode = "prompt"
        prompt = _queued_prompt(a.get("prompt"))
        if prompt is None:
            return None
    else:
        return None
    out = {k: d[k] for k in ("type", "uuid", "parentUuid", "timestamp", "isSidechain") if k in d}
    att = {"type": "queued_command", "commandMode": mode, "prompt": prompt}
    if kind:
        att["origin"] = {"kind": kind[:64]}
        if kind == "peer" and isinstance(origin.get("name"), str) and origin["name"].strip():
            att["origin"]["name"] = origin["name"][:80]
    su = a.get("source_uuid")
    if mode == "prompt" and isinstance(su, str) and 0 < len(su) <= 64:
        att["source_uuid"] = su
    out["attachment"] = att
    return out


def filter_entry(line, types=TRANSCRIPT_TYPES, sidechain=False, max_bytes=None, ref=None):
    """解析一行 transcript；只保留 types 里的类型（主 transcript 另外跳过 isSidechain）。
    主 transcript（types 为默认值）另外转发回复中途吸收的子代理通知与用户消息（attachment，见 note_attachment）。

    给了 ref=(kind, 标识, 该行字节偏移) 时先把大图片换成引用（refify_entry），再截断：
    字符串字段超过 MAX_STR 截断并加 "truncated":true；给了 max_bytes 时（子代理），
    整条序列化后仍超限则把字符串进一步截到 2000 / 200 字符（工具结果等大文本）。"""
    try:
        d = json.loads(line.decode("utf-8", "replace"))
    except ValueError:
        return None
    if (isinstance(d, dict) and d.get("type") == "attachment" and types is TRANSCRIPT_TYPES
            and not d.get("isSidechain")):
        d = note_attachment(d)
        if d is None:
            return None
    elif not isinstance(d, dict) or d.get("type") not in types or (d.get("isSidechain") and not sidechain):
        return None
    if ref is not None:
        d = refify_entry(d, ref)
    flag = [False]
    d = truncate_strings(d, flag)
    if max_bytes is not None:
        for limit in (2000, 200):
            if _json_len(d) <= max_bytes:
                break
            d = truncate_strings(d, flag, limit)
    if flag[0]:
        d["truncated"] = True
    return d


def lstat_regular(path):
    """(size, mtime_ns)；不存在、是软链接或不是普通文件时返回 None。"""
    try:
        st = os.lstat(path)
    except OSError:
        return None
    if not stat.S_ISREG(st.st_mode):
        return None
    return st.st_size, st.st_mtime_ns


def read_nofollow(path, offset, limit):
    """以 O_NOFOLLOW 只读打开普通文件，从 offset 读至多 limit 字节 → (size, data)；失败返回 None。"""
    try:
        fd = os.open(path, os.O_RDONLY | O_NOFOLLOW | O_NONBLOCK)
    except OSError:
        return None
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            return None
        size = st.st_size
        chunks = []
        left = min(max(0, size - offset), max(0, limit))
        if left:
            os.lseek(fd, offset, os.SEEK_SET)
            while left > 0:
                b = os.read(fd, min(left, 1024 * 1024))
                if not b:
                    break
                chunks.append(b)
                left -= len(b)
        return size, b"".join(chunks)
    except OSError:
        return None
    finally:
        os.close(fd)


def subagents_dir(transcript_path, session_id):
    """由已知 sessionId 推出 <transcript 目录>/<sessionId>/subagents；任一级不是真实目录（含软链接）返回 None。"""
    if not transcript_path or not isinstance(session_id, str) or not UUID_RE.match(session_id):
        return None
    d1 = os.path.join(os.path.dirname(transcript_path), session_id)
    d2 = os.path.join(d1, "subagents")
    for d in (d1, d2):
        try:
            st = os.lstat(d)
        except OSError:
            return None
        if not stat.S_ISDIR(st.st_mode):
            return None
    return d2


def list_subagents(dirpath):
    """{agent_id: 最近修改时间}：只看名字匹配 agent-<id>.(jsonl|meta.json) 的普通文件（不跟随软链接）。"""
    out = {}
    try:
        it = os.scandir(dirpath)
    except OSError:
        return out
    n = 0
    with it:
        for e in it:
            n += 1
            if n > MAX_SUBAGENT_FILES:
                break
            m = SUBAGENT_FILE_RE.match(e.name)
            if not m:
                continue
            try:
                if not e.is_file(follow_symlinks=False):
                    continue
                mt = e.stat(follow_symlinks=False).st_mtime
            except OSError:
                continue
            aid = m.group(1)
            out[aid] = max(out.get(aid, 0.0), mt)
    return out


def clean_meta(d):
    """meta.json 只转发小的标量字段（字符串截断）。"""
    if not isinstance(d, dict):
        return None
    out = {}
    for k, v in d.items():
        if len(out) >= MAX_META_KEYS:
            break
        if not isinstance(k, str) or len(k) > 64:
            continue
        if isinstance(v, str):
            out[k] = v[:MAX_META_STR]
        elif v is None or isinstance(v, (bool, int, float)):
            out[k] = v
    return out


def split_lines_at(data, start):
    """data（文件偏移 start 起）里的完整行 → ([(该行起始偏移, 行)], 剩余半行)。"""
    cut = data.rfind(b"\n")
    if cut < 0:
        return [], data
    out = []
    pos = start
    for x in data[:cut].split(b"\n"):
        if x.strip():
            out.append((pos, x))
        pos += len(x) + 1
    return out, data[cut + 1:]


def read_lines_at(path, offset, buf, limit):
    """增量读取 → (新 offset, 剩余半行, [(行起始偏移, 完整行)], size)；读失败返回 None。"""
    r = read_nofollow(path, offset, limit)
    if r is None:
        return None
    size, chunk = r
    lines, rest = split_lines_at(buf + chunk, offset - len(buf))
    offset += len(chunk)
    if len(rest) > 64 * 1024 * 1024:  # 防御：异常超长的半行
        rest = b""
    return offset, rest, lines, size


def read_lines(path, offset, buf, limit):
    """增量读取 → (新 offset, 剩余半行, [完整行], size)；读失败返回 None。"""
    r = read_lines_at(path, offset, buf, limit)
    if r is None:
        return None
    return r[0], r[1], [x for _, x in r[2]], r[3]


# ------------------------------------------------------------------ watch
class Watched(object):
    def __init__(self, sid):
        self.sid = sid
        self.pane_pid = None    # 代际信息：首次看到的 pane_pid（随 exited 事件发出，本地据此丢弃旧代际的事件）
        self.screen = None
        self.last_change = 0.0
        self.next_due = 0.0
        self.busy = False
        self.claude_pid = None
        self.next_scan = 0.0
        self.session = None
        self.session_id = None
        self.tpath = None
        self.toffset = 0
        self.tbuf = b""
        self.tsize = 0
        self.next_tfind = 0.0
        self.subs = {}          # agent_id -> SubTail
        self.next_subscan = 0.0


class SubTail(object):
    """一个子代理的增量读取状态。"""

    def __init__(self, agent_id):
        self.agent_id = agent_id
        self.offset = 0
        self.buf = b""
        self.size = 0
        self.jsig = None        # jsonl 的 (size, mtime_ns)
        self.msig = None        # meta.json 的 (size, mtime_ns)
        self.meta = None        # 最近一次发出的 meta
        self.sent = False       # 是否已发过首个（reset）事件
        self.mtime = 0.0


class Watcher(object):
    def __init__(self):
        self.lock = threading.Lock()
        self.items = {}
        self.wake = threading.Event()
        self.stopping = False
        self.list_fails = 0      # list-panes 连续"非确定"失败次数（超时等）
        self.thread = threading.Thread(target=self.run, name="ccr-watch")
        self.thread.daemon = True
        self.thread.start()

    def set(self, sid, on):
        """on=True 总是换成全新的 Watched（屏幕缓存/transcript 位置从头来过，保证会发出首帧与 reset）。"""
        with self.lock:
            if on:
                self.items[sid] = Watched(sid)
            else:
                self.items.pop(sid, None)
        self.wake.set()

    def stop(self):
        self.stopping = True
        self.wake.set()
        self.thread.join(5)

    def run(self):
        while not self.stopping:
            with self.lock:
                items = list(self.items.values())
            now = time.time()
            due = [w for w in items if w.next_due <= now]
            if due:
                try:
                    self.tick(due)
                except Exception as e:  # 监视线程不能死
                    sys.stderr.write("watch error: %r\n" % (e,))
            with self.lock:
                items = list(self.items.values())
            if items:
                delay = max(0.02, min(w.next_due for w in items) - time.time())
            else:
                delay = 5.0
            self.wake.wait(min(delay, 5.0))
            self.wake.clear()

    def tick(self, due):
        panes, gone = list_panes_ex()
        if panes is None and not gone:
            # tmux 暂时失败（超时等）：不据此判定退出；连续两次才算（本地还会再用 list 核实）
            self.list_fails += 1
            if self.list_fails < 2:
                for w in due:
                    w.next_due = time.time() + 1.0
                return
            self.list_fails = 0
        else:
            self.list_fails = 0
        cmap = None
        for w in due:
            with self.lock:
                if self.items.get(w.sid) is not w:
                    continue
            info = panes.get(PREFIX + w.sid) if panes is not None else None
            if info is not None and w.pane_pid is None:
                w.pane_pid = info[0]
            if info is None or info[1]:
                self.poll_session(w, info[0] if info else None, cmap, final=True)
                with self.lock:
                    current = self.items.get(w.sid) is w
                    if current:
                        del self.items[w.sid]
                if current:  # 期间被 kill/start/watch 换掉的旧 Watched 不再发 exited
                    emit({"ev": "exited", "sid": w.sid, "exit_status": info[2] if info else None,
                          "pane_pid": info[0] if info else w.pane_pid})
                continue
            if w.claude_pid is None and time.time() >= w.next_scan and cmap is None:
                cmap = child_map()
            self.poll_session(w, info[0], cmap)
            self.poll_screen(w)
            now = time.time()
            fast = w.busy or (w.session or {}).get("status") == "busy" or now - w.last_change < 3.0
            w.next_due = now + (0.25 if fast else 1.0)

    def poll_screen(self, w):
        rc, out, err = tmux(["capture-pane", "-p", "-J", "-t", target(w.sid)])
        if rc != 0:
            return
        w.busy = "esc to interrupt" in out
        if out != w.screen:
            w.screen = out
            w.last_change = time.time()
            emit({"ev": "screen", "sid": w.sid, "text": out, "ts": time.time()})

    def poll_session(self, w, pane_pid, cmap, final=False):
        now = time.time()
        d = None
        if w.claude_pid is not None:
            d = read_session_json(w.claude_pid)
            if d is None and not pid_alive(w.claude_pid):
                w.claude_pid = None
        if d is None and w.claude_pid is None and pane_pid and not final and now >= w.next_scan:
            w.next_scan = now + 1.0
            pid, d = find_claude(pane_pid, cmap if cmap is not None else child_map())
            w.claude_pid = pid
        if d is not None and d != w.session:
            w.session = d
            emit({"ev": "session", "sid": w.sid, "data": d})
        sess_id = (w.session or {}).get("sessionId")
        if isinstance(sess_id, str) and UUID_RE.match(sess_id):
            self.poll_transcript(w, sess_id, (w.session or {}).get("cwd"))

    def poll_transcript(self, w, sess_id, cwd):
        reset = self.poll_main_transcript(w, sess_id, cwd)
        self.poll_subagents(w, sess_id, reset)

    def poll_main_transcript(self, w, sess_id, cwd):
        """返回本次是否 reset（首次 / 切换 sessionId / 文件被截断重写）。"""
        reset = False
        if sess_id != w.session_id:
            w.session_id = sess_id
            w.tpath, w.toffset, w.tbuf, w.tsize, w.next_tfind = None, 0, b"", 0, 0.0
            reset = True
            note_session(w.sid, sess_id)
        if w.tpath is None and time.time() >= w.next_tfind:
            w.next_tfind = time.time() + 1.0
            w.tpath = find_transcript(sess_id, cwd)
        entries = []
        if w.tpath is not None:
            try:
                size = os.path.getsize(w.tpath)
            except OSError:
                size = None
            if size is not None:
                if size < w.tsize:  # 文件被截断/重写：从头再来
                    w.toffset, w.tbuf, reset = 0, b"", True
                w.tsize = size
                if size > w.toffset:
                    try:
                        with open(w.tpath, "rb") as f:
                            f.seek(w.toffset)
                            chunk = f.read(min(size - w.toffset, MAX_TRANSCRIPT_READ))
                    except OSError:
                        chunk = b""
                    lines, w.tbuf = split_lines_at(w.tbuf + chunk, w.toffset - len(w.tbuf))
                    w.toffset += len(chunk)
                    for pos, line in lines:
                        e = filter_entry(line, ref=("m", sess_id, pos))
                        if e is not None:
                            entries.append(e)
                    if len(w.tbuf) > 64 * 1024 * 1024:  # 防御：异常超长的半行
                        w.tbuf = b""
        if not entries and not reset:
            return False
        first = True
        i = 0
        while first or i < len(entries):
            batch = entries[i:i + MAX_BATCH]
            i += MAX_BATCH
            emit({"ev": "transcript", "sid": w.sid, "session_id": sess_id, "entries": batch,
                  "reset": bool(reset and first)})
            first = False
        return reset

    # -------------------------------------------------------------- 子代理
    def poll_subagents(self, w, sess_id, reset):
        """监视 <transcript 目录>/<sessionId>/subagents/（只读、不跟随软链接）。

        主 transcript reset（首次 / 换 sessionId / 重写）时子代理一并从头重发：每个子代理的首个事件 reset=true。
        未结束的子代理每次 tick 检查；已结束的只在目录扫描（SUB_SCAN_INTERVAL）时检查。"""
        if reset:
            w.subs = {}
            w.next_subscan = 0.0
        if w.tpath is None:
            return
        now = time.time()
        scan = now >= w.next_subscan
        d = None
        if scan:
            w.next_subscan = now + SUB_SCAN_INTERVAL
            d = subagents_dir(w.tpath, sess_id)
            found = list_subagents(d) if d else {}
            keep = sorted(found, key=lambda a: (found[a], a), reverse=True)[:MAX_SUBAGENTS]
            subs = {}
            for aid in keep:
                t = w.subs.get(aid) or SubTail(aid)
                t.mtime = found[aid]
                subs[aid] = t
            w.subs = subs
        if not w.subs:
            return
        if d is None:
            d = subagents_dir(w.tpath, sess_id)
            if d is None:
                return
        order = sorted(w.subs.values(), key=lambda t: (t.mtime, t.agent_id))
        for t in order:
            if not scan and t.sent and t.offset >= t.size and (t.meta or {}).get("finished") is True:
                continue
            self.poll_subagent(w, sess_id, d, t)

    def poll_subagent(self, w, sess_id, d, t):
        meta_changed = False
        mpath = os.path.join(d, "agent-%s.meta.json" % t.agent_id)
        msig = lstat_regular(mpath)
        if msig is not None and msig != t.msig:
            r = read_nofollow(mpath, 0, MAX_META_BYTES + 1)
            meta = None
            if r is not None and len(r[1]) <= MAX_META_BYTES:
                try:
                    meta = clean_meta(json.loads(r[1].decode("utf-8", "replace")))
                except ValueError:
                    meta = None   # 可能正在写：下次再读
            if meta is not None:
                t.msig = msig
                if meta != t.meta:
                    t.meta = meta
                    meta_changed = True
        reset = not t.sent
        entries = []
        jpath = os.path.join(d, "agent-%s.jsonl" % t.agent_id)
        jsig = lstat_regular(jpath)
        if jsig is not None and jsig != t.jsig:
            if jsig[0] < t.size:  # 被截断/重写：从头再来
                t.offset, t.buf, t.size = 0, b"", 0
                reset = True
            res = read_lines_at(jpath, t.offset, t.buf, MAX_SUB_READ)
            if res is not None:
                t.offset, t.buf, lines, t.size = res
                if t.offset >= t.size:
                    t.jsig = jsig      # 读完了才记签名（没读完下次继续）
                for pos, line in lines:
                    e = filter_entry(line, SUBAGENT_TYPES, sidechain=True, max_bytes=MAX_SUB_ENTRY_BYTES,
                                     ref=("a", "%s.%s" % (sess_id, t.agent_id), pos))
                    if e is not None and not e.get("isMeta"):
                        entries.append(e)
        if not entries and not meta_changed and not reset:
            return
        first = True
        i = 0
        while first or i < len(entries):
            batch = entries[i:i + MAX_BATCH]
            i += MAX_BATCH
            emit({"ev": "subagent", "sid": w.sid, "session_id": sess_id, "agent_id": t.agent_id,
                  "meta": t.meta if first and (meta_changed or reset) else None, "entries": batch,
                  "reset": bool(reset and first)})
            first = False
        t.sent = True


# ------------------------------------------------------------------ API key 文件（唯一允许写的文件）
def key_dir_path():
    return os.path.join(os.path.normpath(home_dir()), *KEY_DIR_PARTS)


def settings_path_ok(v):
    """--settings 的值必须正好是 <HOME>/.cc-remote-chat/keys/<16 位 hex>.json。"""
    return isinstance(v, str) and re.match(re.escape(key_dir_path()) + r"/[0-9a-f]{16}\.json\Z", v) is not None


def base_url_ok(v):
    return isinstance(v, str) and len(v) <= MAX_BASE_URL and BASE_URL_RE.match(v) is not None


def key_fingerprint(key, base_url=None):
    """文件名 = sha256(key + "\\n" + base_url)[:16]（base_url 为空按 ""）：同一 key+地址复用同一文件，不泄漏名称。"""
    return hashlib.sha256((key + "\n" + (base_url or "")).encode("ascii")).hexdigest()[:16]


def key_env(key, base_url=None):
    env = {"ANTHROPIC_AUTH_TOKEN": key}
    if base_url:
        env["ANTHROPIC_BASE_URL"] = base_url
    return {"env": env}


def key_file_content(key, base_url=None):
    return json.dumps(key_env(key, base_url), separators=(",", ":")).encode("ascii")


def key_settings_ok(obj, key=None, base_url=False):
    """内容必须**严格**是 {"env":{"ANTHROPIC_AUTH_TOKEN":<key>[,"ANTHROPIC_BASE_URL":<url>]}}：
    不能有任何其它设置（hooks、permissions、其它环境变量…）。给了 key 时还要求与期望内容完全一致
    （base_url=None 表示不能有 ANTHROPIC_BASE_URL；base_url=False 表示不检查期望值）。"""
    if not isinstance(obj, dict) or list(obj) != ["env"]:
        return False
    env = obj["env"]
    if not isinstance(env, dict) or not env or not set(env) <= {"ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_BASE_URL"}:
        return False
    v = env.get("ANTHROPIC_AUTH_TOKEN")
    if not isinstance(v, str) or not API_KEY_RE.match(v):
        return False
    if "ANTHROPIC_BASE_URL" in env and not base_url_ok(env["ANTHROPIC_BASE_URL"]):
        return False
    if key is not None and v != key:
        return False
    return base_url is False or env.get("ANTHROPIC_BASE_URL") == (base_url or None)


def _open_private_dir(parent_fd, name, where, strict):
    """在 parent_fd 下打开（不存在则以 0700 创建）目录 name：O_NOFOLLOW 拒绝软链接，校验属主与权限。
    strict：权限必须正好是 0700（keys 目录）；否则只要求其他人不可写（~/.cc-remote-chat）。"""
    created = False
    try:
        os.mkdir(name, 0o700, dir_fd=parent_fd)
        created = True
    except FileExistsError:
        pass
    try:
        fd = os.open(name, os.O_RDONLY | O_DIRECTORY | O_NOFOLLOW, dir_fd=parent_fd)
    except OSError:
        raise OpError("%s 不是目录（拒绝软链接）" % where)
    try:
        st = os.fstat(fd)
        if created and stat.S_IMODE(st.st_mode) != 0o700:   # umask 可能去掉了属主位
            os.fchmod(fd, 0o700)
            st = os.fstat(fd)
        if not stat.S_ISDIR(st.st_mode):
            raise OpError("%s 不是目录" % where)
        if st.st_uid != os.getuid():
            raise OpError("%s 的属主不是当前用户，拒绝写入 API key" % where)
        mode = stat.S_IMODE(st.st_mode)
        if strict and mode != 0o700:
            raise OpError("%s 的权限是 %03o（应为 700），拒绝写入 API key" % (where, mode))
        if not strict and mode & 0o022:
            raise OpError("%s 可被其他用户写入（权限 %03o），拒绝写入 API key" % (where, mode))
    except BaseException:
        os.close(fd)
        raise
    return fd


def open_key_dir():
    """返回 ~/.cc-remote-chat/keys 的目录 fd（逐级 O_NOFOLLOW 打开；HOME 本身允许是软链接）。"""
    hfd = os.open(os.path.normpath(home_dir()), os.O_RDONLY | O_DIRECTORY)
    try:
        bfd = _open_private_dir(hfd, KEY_DIR_PARTS[0], "~/.cc-remote-chat", strict=False)
    finally:
        os.close(hfd)
    try:
        return _open_private_dir(bfd, KEY_DIR_PARTS[1], "~/.cc-remote-chat/keys", strict=True)
    finally:
        os.close(bfd)


def read_key_file(dfd, name):
    """O_NOFOLLOW 读取 key 文件并解析；不存在 → None。不是属主自己的 0600 普通单链接文件 → OpError。"""
    try:
        fd = os.open(name, os.O_RDONLY | O_NOFOLLOW | O_NONBLOCK, dir_fd=dfd)
    except FileNotFoundError:
        return None
    except OSError:
        raise OpError("API key 文件不是普通文件（拒绝软链接）")
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_nlink != 1 or st.st_uid != os.getuid():
            raise OpError("API key 文件不是当前用户的普通文件，拒绝使用")
        if stat.S_IMODE(st.st_mode) != 0o600 or st.st_size > MAX_KEY_FILE:
            return {"bad": True}
        raw = os.read(fd, MAX_KEY_FILE + 1)
    finally:
        os.close(fd)
    try:
        return json.loads(raw.decode("utf-8"))
    except ValueError:
        return {"bad": True}


def write_key_file(key, base_url=None):
    """把 key（及可选 base_url）写进 ~/.cc-remote-chat/keys/<指纹>.json（0600），返回绝对路径。
    同一 key+地址复用同一文件：内容已完全一致就不重写。"""
    if not isinstance(key, str) or not API_KEY_RE.match(key):
        raise OpError("API key 格式不正确")
    if base_url is not None and not base_url_ok(base_url):
        raise OpError("base_url 格式不正确")
    name = key_fingerprint(key, base_url) + ".json"
    data = key_file_content(key, base_url)
    dfd = open_key_dir()
    try:
        if not key_settings_ok(read_key_file(dfd, name), key, base_url):
            fd = os.open(name, os.O_CREAT | os.O_WRONLY | os.O_TRUNC | O_NOFOLLOW, 0o600, dir_fd=dfd)
            try:
                st = os.fstat(fd)
                if not stat.S_ISREG(st.st_mode) or st.st_uid != os.getuid():
                    raise OpError("API key 文件不是当前用户的普通文件，拒绝写入")
                if stat.S_IMODE(st.st_mode) != 0o600:
                    os.fchmod(fd, 0o600)
                view = memoryview(data)
                while view:
                    view = view[os.write(fd, view):]
                os.fsync(fd)
            finally:
                os.close(fd)
            if not key_settings_ok(read_key_file(dfd, name), key, base_url):   # 写后复核：严格只有这两个 env
                raise OpError("API key 文件写入后校验失败")
    finally:
        os.close(dfd)
    path = os.path.join(key_dir_path(), name)
    if not settings_path_ok(path):
        raise OpError("API key 文件路径不合法")
    return path


# ------------------------------------------------------------------ ops
def validate_args(args, allow_settings=False):
    """claude 参数逐项白名单。allow_settings=False（本地传入的 args）时 --settings 一律拒绝：
    它只能由 op_start 根据 api_key 写好 key 文件后自己追加，再以 allow_settings=True 复核。"""
    if not isinstance(args, list) or len(args) > 12:
        raise OpError("claude 参数格式不正确")
    out, seen, i = [], set(), 0
    while i < len(args):
        a = args[i]
        if not isinstance(a, str) or a not in ARG_SPEC or (a == "--settings" and not allow_settings):
            raise OpError("不允许的 claude 参数：%s" % (str(a)[:60],))
        if a in seen:
            raise OpError("claude 参数重复：%s" % a)
        seen.add(a)
        check = ARG_SPEC[a]
        if check is None:
            out.append(a)
            i += 1
            continue
        if i + 1 >= len(args):
            raise OpError("claude 参数 %s 缺少取值" % a)
        v = args[i + 1]
        if not isinstance(v, str) or not check(v):
            raise OpError("claude 参数 %s 的取值不合法" % a)
        out.extend([a, v])
        i += 2
    return out


def resolve_cwd(cwd):
    if not isinstance(cwd, str) or not cwd or len(cwd) > 4096:
        raise OpError("工作目录不合法")
    if "\x00" in cwd or "\n" in cwd or "\r" in cwd:
        raise OpError("工作目录不能包含换行或 NUL")
    if cwd == "~" or cwd.startswith("~/"):
        cwd = home_dir() + cwd[1:]
    if not cwd.startswith("/"):
        raise OpError("工作目录必须是绝对路径")
    cwd = os.path.normpath(cwd)
    if not os.path.isdir(cwd):
        raise OpError("工作目录不存在：%s" % cwd)
    return cwd


def claude_command():
    """启动 claude 的命令前缀（后面只接 §0.2 白名单参数，作为 "$@" 原样传给 claude，不经 shell 拼接）。
    远端：bash -l -i -c；本机：<登录 shell> -l -i -c。都是"登录 + 交互式"，= 用户在终端里登录后敲 claude：
    ~/.profile → ~/.bashrc 完整执行（实测远端 ~/.bashrc 对非交互 shell 会提前 return，conda 初始化等都在其后；
    以前用 bash -lc 时 claude 的 Bash 工具拿到的是 /usr/bin/python 而不是用户平时的 conda python）。"""
    if FAKE:
        cmd = os.environ.get("CCR_CLAUDE_CMD") or ""
        argv = shlex.split(cmd)
        if not argv:
            raise OpError("fake 模式缺少 CCR_CLAUDE_CMD")
        return argv
    if LOCAL:
        return [local_shell(), "-l", "-i", "-c", "exec claude \"$@\"", "claude"]
    return ["bash", "-l", "-i", "-c", "exec claude \"$@\"", "claude"]


def op_hello(p):
    names = list_session_names()
    # slurm_node：本 step 所在的 Slurm 节点名（只读 SLURMD_NODENAME；多节点作业据此用 srun -w 钉住节点）
    # local：本机模式（--local），本地据此确认 agent 跑在哪里
    return {"node": socket.gethostname(),
            "slurm_node": None if LOCAL else (os.environ.get("SLURMD_NODENAME") or None),
            "tmux_path": resolve_tmux(), "tmux_version": tmux_version(),
            "server_alive": names is not None, "home": home_dir(), "sessions": names or [], "local": LOCAL}


def op_list(p):
    panes, gone = list_panes_ex()
    if panes is None:
        if gone:
            return []
        # 暂时失败（超时等）不能当作"没有会话"，否则本地会把仍在运行的会话判为已退出
        raise OpError("读取 tmux 会话列表失败（tmux 暂时无响应），请稍后重试", code="tmux_busy")
    cmap = None
    res = []
    for name in sorted(panes):
        if not name.startswith(PREFIX) or not SID_RE.match(name[len(PREFIX):]):
            continue
        pid, dead, st = panes[name]
        cpid, sess = None, None
        if pid and not dead:
            if cmap is None:
                cmap = child_map()
            cpid, sess = find_claude(pid, cmap)
        if sess is not None:
            sess = {k: sess.get(k) for k in ("sessionId", "status", "cwd", "kind", "entrypoint")}
        res.append({"sid": name[len(PREFIX):], "name": name, "pane_pid": pid, "pane_dead": dead,
                    "exit_status": st, "claude_pid": cpid, "session": sess})
    return res


def tmux_literal(s):
    """作为 tmux 命令参数原样传递：-c 会做 format 展开（# 要写成 ##）；以 ; 结尾的参数会被当成命令分隔符
    （结尾写成 \\; 即得到字面的 ;）。"""
    s = "##".join(s.split("#"))
    if s.endswith(";"):
        s = s[:-1] + "\\;"
    return s


def default_terminal_args(local=None, terminfo=TMUX_TERMINFO):
    """本机会话：系统没有 tmux-256color 的 terminfo（macOS 12/13）时，新会话改用 screen-256color，
    否则 claude 里的 shell / less 等不认识 TERM。macOS 14+（文件存在）与远端都返回 []，命令与以前相同。
    不打包 terminfo、不设 TERMINFO_DIRS。"""
    if LOCAL if local is None else local:
        if not os.path.exists(terminfo):
            return ["set-option", "-g", "default-terminal", "screen-256color", ";"]
    return []


def op_start(p):
    sid = check_sid(p)
    cwd = resolve_cwd(p.get("cwd"))
    args = validate_args(p.get("args", []))   # 本地传入的 --settings 一律拒绝
    api_key = p.get("api_key")   # 可选：明文只在这个 stdin 请求里，绝不进 argv/env/日志/错误信息
    if api_key is not None and (not isinstance(api_key, str) or not API_KEY_RE.match(api_key)):
        raise OpError("API key 格式不正确（只能包含字母、数字和 . _ -，长度 8–256）")
    base_url = p.get("base_url")   # 可选：为空 = 沿用 settings.json 的 ANTHROPIC_BASE_URL
    if base_url is not None and (api_key is None or not base_url_ok(base_url)):
        raise OpError("base_url 格式不正确（或缺少 api_key）")
    names = list_session_names()
    if names is None:
        raise OpError("tmux 常驻进程未启动")
    name = PREFIX + sid
    if name in names:
        raise OpError("会话已存在：%s" % name)
    if api_key is not None:
        try:
            path = write_key_file(api_key, base_url)
        except OSError as e:
            raise OpError("写入 API key 文件失败：%s" % (e.strerror or type(e).__name__))
        args = validate_args(args + ["--settings", path], allow_settings=True)
    if WATCHER is not None:
        WATCHER.set(sid, False)  # 同一 sid 重启：丢掉旧代际的 Watched（旧屏幕缓存/迟到的 exited）
    argv = default_terminal_args() + ["set-option", "-g", "history-limit", "10000", ";",
            "new-session", "-d", "-P", "-F", "#{pane_pid}", "-s", name, "-x", "200", "-y", "50",
            "-c", tmux_literal(cwd)]
    argv += claude_command() + args
    argv += [";", "set-option", "-t", target(sid), "remain-on-exit", "on"]
    rc, out, err = tmux(argv)
    if rc != 0:
        raise OpError("启动 claude 失败：%s" % ((err.strip().splitlines() or ["未知错误"])[-1][:300]))
    pane_pid = None
    for line in out.splitlines():
        if line.strip().isdigit():
            pane_pid = int(line.strip())
            break
    return {"pane_pid": pane_pid}


def op_paste(p):
    sid = check_sid(p)
    text = p.get("text")
    enter = p.get("enter", False)
    if not isinstance(text, str):
        raise OpError("text 必须是字符串")
    if not isinstance(enter, bool):
        raise OpError("enter 必须是布尔值")
    if len(text) > MAX_PASTE:
        raise OpError("文本过长（最多 %d 字符）" % MAX_PASTE)
    if "\x00" in text:
        raise OpError("文本不能包含 NUL")
    guard = p.get("guard")   # 可选：粘贴前就地重抓屏复核（拖入图片路径时用：不往刚弹出的对话框里粘）
    if guard is not None:
        validate_guard(guard)
    if text == "" and not enter:
        return {}
    if guard is not None:
        rc, out, err = tmux(["capture-pane", "-p", "-J", "-t", target(sid)])
        if rc != 0:
            raise tmux_err(err, "读取屏幕")
        why = check_guard(out, guard)
        if why:
            raise OpError("未粘贴：%s" % why, code="guard")
    if text:
        buf = "ccrp-" + sid
        rc, out, err = tmux(["load-buffer", "-b", buf, "-"], input_bytes=text.encode("utf-8", "surrogatepass"))
        if rc != 0:
            raise tmux_err(err, "写入粘贴缓冲区")
        rc, out, err = tmux(["paste-buffer", "-p", "-d", "-b", buf, "-t", target(sid)])
        if rc != 0:
            tmux(["delete-buffer", "-b", buf])
            raise tmux_err(err, "粘贴")
    if enter:
        if text:
            time.sleep(0.08)
        rc, out, err = tmux(["send-keys", "-t", target(sid), "Enter"])
        if rc != 0:
            raise tmux_err(err, "发送回车")
    return {}


# ---- 发键前的屏幕守卫（guard）：本地已核对过屏幕，agent 在 send-keys 之前再抓一次屏、就地复核，
#      把"核对 → 按键"之间的竞态窗口从一次往返缩短到几毫秒（防止 Enter 打进刚弹出的权限框）。
G_RULE_RE = re.compile(r"^─{20,}(?: [^─\n]{1,200} ─{1,8})?\s*$")   # 与 tui_parse._RULE_RE 相同（含 /rename 后嵌着会话名的上边线）
G_TOP_RE = re.compile(r"^▔{20,}\s*$")
G_OPT_RE = re.compile(r"^\s*(❯\s*)?\d{1,2}\.\s+\S")
G_DIALOG_RE = re.compile(r"Esc to cancel|Enter to select|Enter to confirm|Do you want to")
G_AGENT_ROW_RE = re.compile(r"^\s*(?:❯\s+)?[●◯○◉◐⏺]\s+\S")   # 与 tui_parse._FOOTER_AGENT_ROW_RE 相同（2.1.332：⏺、焦点行 "❯ "）
G_POPUP_RE = re.compile(r"^\s{2,4}(❯\s)?\s*(/[\w:.\-]+)(?:\s{2,}.*)?$")
G_HINT_RE = re.compile(r"^\s{10,}\S")
POPUP_CMD_RE = re.compile(r"/[\w:.\-]{1,64}\Z")
GUARD_KEYS = ("lines", "input_box", "input_nonempty", "input_images_only", "popup", "tail", "hint",
              "input_images", "cursor_image", "cursor_space", "input_empty", "footer_focus", "agents_sel")
# 底部子代理列表（停止子代理，SPEC §4.2「子代理：停止」）用的 guard，规则与 ccr.tui_parse 的 agents_focus / tasks_focus /
# agents_panel 一致（tests 对全部真机画面逐帧比对）：
#   input_empty：输入框在底部且是空的（CLI 的排队占位文字也不算空）；
#   footer_focus：焦点在输入框下方（子代理列表的操作提示行顶替了模式行，或模式行末尾是任务胶囊的 "· enter to view tasks"）；
#   agents_sel {pos, count, name}：焦点在子代理列表的某个子代理上、提示行是 "enter to view · x to stop…"（按 x = 停止它），
#     列表一共 count 行（含 main），选中的是第 pos 行（main = 0），该行的类型名是 name，且不是已停止的行。
G_FOCUS_HINT_RE = re.compile(r"^(?:↑/↓ to select|enter to view)\b")    # 与 tui_parse._AGENTS_FOCUS_RE 相同
G_STOP_HINT_RE = re.compile(r"^enter to view · x to stop\b")
G_TASKS_FOCUS_RE = re.compile(r"·\s*enter to view tasks\s*$")           # 与 tui_parse._TASKS_FOCUS_RE 相同
G_AGENT_PARSE_RE = re.compile(r"^(?:\s*|(❯)\s+)([●◯○◉◐⏺])\s+(\S.*)$")     # 与 tui_parse._AGENT_ROW_RE 相同
G_AGENT_STOPPED_RE = re.compile(r"^stopped\s+·\s+\d")
# guard.input_images_only：输入框里只有图片占位 "[Image #N]"（至少一个，没有别的文字）。与 ccr.tui_parse.IMAGE_TOKEN_RE 一致
G_IMAGES_ONLY_RE = re.compile(r"\s*(?:\[Image #\d{1,6}\]\s*)+")
G_IMAGE_RE = re.compile(r"\[Image #(\d{1,6})\]")
# 删除单张图片（SPEC §4.2「图片」）用的 guard，都要求 input_box：
#   input_images：输入框里的图片编号（按出现顺序）正好是这个列表；
#   cursor_image：终端光标在输入框里、紧跟在 "[Image #N]" 后面（此时按退格 = 只删这一张，CLI 2.1.332 实测整块删除）；
#   cursor_space：终端光标在输入框里、前一个字符是空格（删掉图片后多出来的空格）。
# 光标位置 = tmux 的 #{cursor_x} #{cursor_y}（CLI 把隐藏的硬件光标停在输入框插入点上），配不带 -J 的 capture-pane
# （行号 = 终端行号），两者在同一条 tmux 命令里取，见 capture_with_cursor。规则与 ccr.tui_parse.input_caret 逐字一致。
G_CURSOR_GUARDS = ("cursor_image", "cursor_space")
MAX_GUARD_IMAGES = 50
INPUT_PREFIX_CELLS = 2
# guard.hint：屏幕上（输入框之上，不含对话框）此刻仍有该 CLI 提示行。**白名单**：只接受这两个固定 id，
# 不接受任意正则。整行匹配，与 ccr.tui_parse.HINT_BACKGROUND_RE / HINT_SEND_NOW_RE 一致。
GUARD_HINTS = {
    "background": re.compile(
        r"^\s*\(?\s*ctrl\+b(?:\s+ctrl\+b)?(?:\s+\(twice\))?\s+to run in background\s*\)?\s*$", re.I),
    "send_now": re.compile(r"^\s*(?:⎿\s+)?(?:Queued\s+·\s+)?ctrl\+x\s+ctrl\+s\s+to send now\s*$", re.I),
    # 第一次 Ctrl+X Ctrl+K 之后 CLI 在输入框上方右对齐显示的确认提示（2.1.332 实测）；第二次（3 秒内）才真的停止全部后台子代理
    "kill_agents": re.compile(r"^\s*Press ctrl\+x ctrl\+k again to stop background agents\s*$"),
}
MAX_GUARD_LINES = 20
MAX_GUARD_AGENTS = 60
SHA1_RE = re.compile(r"[0-9a-f]{40}\Z")


# 右侧 diff 面板（CLI 2.1.331 起，fullscreen 渲染器下在 git 仓库里改文件后自动出现在屏幕右侧，左栏 + "│" + 面板）：
# 复核前先裁掉，与 ccr.tui_parse.strip_side_panel **逐字一致**（本地按裁后的行算 tail sha1 / guard.lines，
# 两端不一致会让所有对话框操作都 409；tests 对全部 fixtures 与面板画面逐帧比对两份实现）。
PANEL_MIN_COL = 40
PANEL_MAX_TOP = 2
PANEL_MIN_ROWS = 3
PANEL_SLOP = 2
PANEL_HEAD_ROWS = 4
PANEL_FILES_RE = re.compile(r"^(\d+) files? changed\b(?:\s+\+(\d+))?(?:\s+-(\d+))?")
PANEL_HEAD_RE = re.compile(r"(?:^|\s)/diff to close(?:\s|$)|(?:^|\s)source: \S.*▾\s*$")
PANEL_CLOSE_RE = re.compile(r"^\s*✕\s*$")


def _cell_width(ch):
    if unicodedata.combining(ch) or unicodedata.category(ch) in ("Mn", "Me", "Cf"):
        return 0
    return 2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1


def _bar_cols(line):
    out = []
    col = 0
    for i, ch in enumerate(line):
        if ch == "│":
            out.append((col, i))
        col += _cell_width(ch)
    return out


def strip_side_panel(lines):
    """裁掉右侧 diff 面板（判定规则见 ccr.tui_parse._split_side_panel）；没有面板时原样返回同一个列表。"""
    top = min(PANEL_MAX_TOP + 1, len(lines))
    if not any("│" in lines[i] for i in range(top)):
        return lines
    cache = {}

    def bars(r):
        if r not in cache:
            cache[r] = _bar_cols(lines[r]) if "│" in lines[r] else []
        return cache[r]

    for s in range(top):
        for c, _ in bars(s):
            if c < PANEL_MIN_COL:
                continue
            cuts = []
            r = s
            while r < len(lines):
                bc = bars(r)
                best = min(bc, key=lambda x: (abs(x[0] - c), -x[0])) if bc else None
                if best is None or abs(best[0] - c) > PANEL_SLOP:
                    break
                cuts.append(best[1])
                r += 1
            if len(cuts) < PANEL_MIN_ROWS:
                continue
            heads = [lines[s + k][cuts[k] + 1:] for k in range(min(PANEL_HEAD_ROWS, len(cuts)))]
            if any("│" in h for h in heads):
                continue
            if not (any(PANEL_FILES_RE.match(h) for h in heads) or PANEL_CLOSE_RE.match(heads[0])
                    or any(PANEL_HEAD_RE.search(h) for h in heads)):
                continue
            out = list(lines[:s])
            out += [lines[s + k][:cut].rstrip() for k, cut in enumerate(cuts)]
            out += lines[s + len(cuts):]
            return out
    return lines


def screen_lines(text):
    """rstrip、NBSP→空格、去掉末尾空行、裁掉右侧 diff 面板（与 ccr.tui_parse.screen_lines 逐字一致）。"""
    lines = [l.rstrip() for l in re.sub("\xa0", " ", re.sub("\r", "", text or "")).split("\n")]
    while lines and not lines[-1].strip():
        lines.pop()
    out = strip_side_panel(lines)
    if out is not lines:
        while out and not out[-1].strip():
            out.pop()
    return out


def find_input_box(lines):
    """(上横线, 下横线) 或 None：输入框必须在屏幕底部（下横线之后只有 ≤4 行状态栏/模式行，可另有子代理行）。"""
    rules = [i for i, l in enumerate(lines) if G_RULE_RE.match(l)]
    for k in range(len(rules) - 1, 0, -1):
        lo, hi = rules[k - 1], rules[k]
        if hi - lo >= 2 and lines[lo + 1].startswith("❯"):
            ne = [l for l in lines[hi + 1:] if l.strip()]
            for l in ne:
                if G_RULE_RE.match(l) or G_TOP_RE.match(l) or G_OPT_RE.match(l) or G_DIALOG_RE.search(l):
                    return None
            if len([l for l in ne if not G_AGENT_ROW_RE.match(l)]) > 4:
                return None
            return lo, hi
    return None


def popup_selected(lines, lo):
    """输入框上横线之上 slash 补全列表的高亮命令（"  ❯ /model   …"）；没有补全列表返回 None。"""
    k = lo - 1
    skipped = 0
    while k >= 0 and skipped < 4 and (not lines[k].strip() or G_HINT_RE.match(lines[k])):
        k -= 1
        skipped += 1
    while k >= 0 and lines[k].strip():
        m = G_POPUP_RE.match(lines[k])
        if not m:
            if G_HINT_RE.match(lines[k]):   # 上一项说明的折行（实测 2.1.332：长说明折到说明列）：属于列表，接着往上找
                k -= 1
                continue
            break
        if m.group(1):
            return m.group(2)
        k -= 1
    return None


def _cells_to_index(s, cells):
    """显示列 → 字符下标（落在宽字符中间或超出文字 → None）。与 ccr.tui_parse._cells_to_index 一致。"""
    w = 0
    for i, ch in enumerate(s):
        if w == cells:
            return i
        w += _cell_width(ch)
        if w > cells:
            return None
    return len(s) if w == cells else None


def _input_body(row):
    i = _cells_to_index(row, INPUT_PREFIX_CELLS)
    return row[i:] if i is not None else ""


def caret_before(lines, box, cursor):
    """光标所在输入框行里、光标之前的输入文字；光标不在输入框文字区 → None（与 ccr.tui_parse.input_caret 的 before 一致）。"""
    if box is None or not isinstance(cursor, (tuple, list)) or len(cursor) != 2:
        return None
    cx, cy = cursor
    lo, hi = box
    if not lo < cy < hi or cx < INPUT_PREFIX_CELLS:
        return None
    body = _input_body(lines[cy])
    col = cx - INPUT_PREFIX_CELLS
    w = sum(_cell_width(ch) for ch in body)
    if col >= w:
        return body + " " * (col - w)
    i = _cells_to_index(body, col)
    return None if i is None else body[:i]


def capture_with_cursor(sid):
    """同一条 tmux 命令里先读光标 (#{cursor_x} #{cursor_y})、再抓屏（不带 -J：行号 = 终端行号）→ (屏幕文字, (x, y))。"""
    rc, out, err = tmux(["display-message", "-p", "-t", target(sid), "#{cursor_x} #{cursor_y}", ";",
                         "capture-pane", "-p", "-t", target(sid)])
    if rc != 0:
        raise tmux_err(err, "读取屏幕")
    head, _, text = out.partition("\n")
    m = re.match(r"^(\d{1,5}) (\d{1,5})$", head.strip())
    if not m:
        raise OpError("读不到终端光标位置")
    return text, (int(m.group(1)), int(m.group(2)))


def validate_guard(g):
    if not isinstance(g, dict) or not set(g) <= set(GUARD_KEYS):
        raise OpError("guard 格式不正确")
    if "input_images" in g:
        v = g["input_images"]
        if not isinstance(v, list) or len(v) > MAX_GUARD_IMAGES or not all(
                isinstance(i, int) and not isinstance(i, bool) and 0 <= i < 10 ** 6 for i in v):
            raise OpError("guard.input_images 不合法")
    if "cursor_image" in g and (isinstance(g["cursor_image"], bool) or not isinstance(g["cursor_image"], int)
                                or not 0 <= g["cursor_image"] < 10 ** 6):
        raise OpError("guard.cursor_image 不合法")
    if not isinstance(g.get("cursor_space", False), bool):
        raise OpError("guard.cursor_space 必须是布尔值")
    if any(k in g for k in ("input_images",) + G_CURSOR_GUARDS) and g.get("input_box") is not True:
        raise OpError("guard.input_images / cursor_* 需要 input_box")
    lines = g.get("lines", [])
    if not isinstance(lines, list) or len(lines) > MAX_GUARD_LINES or not all(
            isinstance(x, str) and len(x) <= 4000 and "\x00" not in x for x in lines):
        raise OpError("guard.lines 不合法")
    for k in ("input_box", "input_nonempty", "input_images_only"):
        if not isinstance(g.get(k, False), bool):
            raise OpError("guard.%s 必须是布尔值" % k)
    if "popup" in g and g["popup"] is not None and not (
            isinstance(g["popup"], str) and POPUP_CMD_RE.match(g["popup"])):
        raise OpError("guard.popup 不合法")
    if "tail" in g:
        t = g["tail"]
        if not isinstance(t, dict) or set(t) != {"n", "sha1"} or isinstance(t["n"], bool) or \
                not isinstance(t["n"], int) or not 1 <= t["n"] <= 1000 or \
                not (isinstance(t["sha1"], str) and SHA1_RE.match(t["sha1"])):
            raise OpError("guard.tail 不合法")
    if "hint" in g and (not isinstance(g["hint"], str) or g["hint"] not in GUARD_HINTS):
        raise OpError("guard.hint 不合法")
    for k in ("input_empty", "footer_focus"):
        if not isinstance(g.get(k, False), bool):
            raise OpError("guard.%s 必须是布尔值" % k)
    if "agents_sel" in g:
        a = g["agents_sel"]
        if not isinstance(a, dict) or set(a) != {"pos", "count", "name"} or \
                any(isinstance(a[k], bool) or not isinstance(a[k], int) for k in ("pos", "count")) or \
                not 1 <= a["pos"] < a["count"] <= MAX_GUARD_AGENTS or not isinstance(a["name"], str) or \
                not 0 < len(a["name"]) <= 100 or re.search(r"[\x00-\x1f\x7f]", a["name"]):
            raise OpError("guard.agents_sel 不合法")
    return g


def footer_agents(lines, box):
    """输入框下横线之后的底部区域 → (列表焦点提示行 | None, 任务胶囊是否聚焦, 子代理行 [(选中, 类型名, 已停止)])。
    子代理行只认焦点提示行之后的（焦点在列表上时提示行顶替了模式行，与 ccr.tui_parse.parse_screen 一致）；
    没有焦点提示行时返回 []。"""
    hint = None
    tasks = False
    rows = []
    for l in lines[box[1] + 1:]:
        t = l.strip()
        if not t:
            continue
        if hint is None:
            if G_FOCUS_HINT_RE.match(t):
                hint = t
            elif G_TASKS_FOCUS_RE.search(t):
                tasks = True
            continue
        m = G_AGENT_PARSE_RE.match(l)
        if m:
            parts = re.split(r"\s{2,}", m.group(3).strip())
            info = parts[-1] if len(parts) > 1 else ""
            rows.append((bool(m.group(1)), parts[0], bool(G_AGENT_STOPPED_RE.match(info))))
    return hint, tasks, rows


# CLI 2.1.353 主代理的安全检查框里每秒倒数的一行（"⚠ Claude Code will automatically block this request in 1:49, …"）：
# 算 tail sha1 前把倒数换成固定占位，否则用户点「Yes」时倒数刚好跳一下就会报"对话框已变化"（其它字的变化仍会让 guard 失败）。
# **与 ccr.tui_parse.GUARD_COUNTDOWN_RE / guard_tail_sha1 逐字一致**（tests 逐帧比对两份实现）。
G_COUNTDOWN_RE = re.compile(r"^(\s*⚠\s.*?\bautomatically (?:block|deny|reject) this request in )[^,]*")


def tail_sha1(lines, n):
    tail = lines[-n:]
    return hashlib.sha1("\n".join(G_COUNTDOWN_RE.sub(r"\1#", l) for l in tail).encode("utf-8", "replace")).hexdigest()


def needs_cursor(g):
    return isinstance(g, dict) and ("cursor_image" in g or g.get("cursor_space") is True)


def check_guard(text, g, cursor=None):
    """None = 通过；否则返回中文原因。
    lines：这些行都还在；input_box：输入框在底部（没有对话框）；popup：补全列表没出现或高亮项就是它；
    tail：屏幕最后 n 行（对话框区域）的 sha1 没变（对话框没被换成另一个）；
    input_images / cursor_image / cursor_space：见 G_CURSOR_GUARDS 上方说明（cursor = 终端光标 (x, y)，text 不带 -J）。"""
    lines = screen_lines(text)
    have = set(lines)
    if "tail" in g:
        n = g["tail"]["n"]
        if len(lines) < n or tail_sha1(lines, n) != g["tail"]["sha1"]:
            return "对话框已变化"
    for want in g.get("lines") or ():
        if re.sub("\xa0", " ", want).rstrip() not in have:
            return "屏幕内容已变化"
    box = find_input_box(lines) if (g.get("input_box") or "popup" in g or "hint" in g) else None
    if g.get("input_box"):
        if box is None:
            return "输入框不可见（可能弹出了对话框）"
        if g.get("input_nonempty") and not "".join(lines[box[0] + 1:box[1]]).lstrip("❯").strip():
            return "输入框是空的"
        if g.get("input_images_only") and not G_IMAGES_ONLY_RE.fullmatch(
                " ".join(lines[box[0] + 1:box[1]]).lstrip("❯")):
            return "输入框里不只有图片"
        if "input_images" in g and [int(x) for x in G_IMAGE_RE.findall("\n".join(lines[box[0] + 1:box[1]]))] != \
                g["input_images"]:
            return "输入框里的图片已变化"
        if needs_cursor(g):
            before = caret_before(lines, box, cursor)
            if before is None:
                return "终端光标不在输入框里"
            if "cursor_image" in g and not before.endswith("[Image #%d]" % g["cursor_image"]):
                return "光标前不是 [Image #%d]" % g["cursor_image"]
            if g.get("cursor_space") and not before.endswith(" "):
                return "光标前不是空格"
    if "popup" in g and box is not None:
        sel = popup_selected(lines, box[0])
        if sel is not None and sel != g["popup"]:
            return "补全列表高亮的是 %s" % sel
    if "hint" in g:
        if box is None:
            return "输入框不可见（可能弹出了对话框）"
        pat = GUARD_HINTS[g["hint"]]
        if not any(pat.match(l) for l in lines[:box[0]]):
            return "屏幕上已经没有对应的提示"
    if g.get("input_empty") or g.get("footer_focus") or "agents_sel" in g:
        box = find_input_box(lines)
        if box is None:
            return "输入框不可见（可能弹出了对话框）"
        if g.get("input_empty") and "".join(lines[box[0] + 1:box[1]]).lstrip("❯").strip():
            return "输入框里有文字"
        hint, tasks, rows = footer_agents(lines, box)
        if g.get("footer_focus") and hint is None and not tasks:
            return "焦点不在子代理列表 / 任务胶囊上"
        if "agents_sel" in g:
            a = g["agents_sel"]
            if hint is None or not G_STOP_HINT_RE.match(hint):
                return "子代理列表的提示行不是「x to stop」"
            if len(rows) != a["count"]:
                return "子代理列表的行数已变化"
            if [i for i, r in enumerate(rows) if r[0]] != [a["pos"]]:
                return "列表里选中的不是目标子代理"
            if rows[a["pos"]][1] != a["name"]:
                return "选中行的类型不是 %s" % a["name"]
            if rows[a["pos"]][2]:
                return "选中的子代理已经停止"
    return None


def check_key_policy(keys, guard):
    """x / C-k（停止子代理用）只能以固定序列单独发送，且必须带对应的 guard（KEY_GUARDS）。"""
    for k in keys:
        if k in KEY_ALONE and keys != KEY_ALONE[k]:
            raise OpError("按键 %s 只能以 %s 单独发送" % (k, " ".join(KEY_ALONE[k])))
        if k in KEY_GUARDS and not (isinstance(guard, dict) and guard.get(KEY_GUARDS[k])):
            raise OpError("按键 %s 必须带 guard.%s" % (k, KEY_GUARDS[k]))


def op_keys(p):
    sid = check_sid(p)
    keys = p.get("keys")
    if not isinstance(keys, list) or not keys:
        raise OpError("keys 必须是非空列表")
    if len(keys) > MAX_KEYS:
        raise OpError("一次最多发送 %d 个按键" % MAX_KEYS)
    for k in keys:
        if not isinstance(k, str) or k not in KEYS:
            raise OpError("不允许的按键：%s" % (str(k)[:20],))
    guard = p.get("guard")
    check_key_policy(keys, guard)
    if guard is not None:
        validate_guard(guard)
        if needs_cursor(guard):
            out, cur = capture_with_cursor(sid)
        else:
            rc, out, err = tmux(["capture-pane", "-p", "-J", "-t", target(sid)])
            if rc != 0:
                raise tmux_err(err, "读取屏幕")
            cur = None
        why = check_guard(out, guard, cur)
        if why:
            raise OpError("未发送按键：%s" % why, code="guard")
    for i, k in enumerate(keys):
        if i:
            time.sleep(0.04)
        rc, out, err = tmux(["send-keys", "-t", target(sid), k])
        if rc != 0:
            raise tmux_err(err, "发送按键")
    return {}


def op_capture(p):
    sid = check_sid(p)
    h = p.get("history", 0)
    if isinstance(h, bool) or not isinstance(h, int) or h < 0 or h > 100000:
        raise OpError("history 必须是 0–100000 的整数")
    cursor = p.get("cursor", False)
    if not isinstance(cursor, bool):
        raise OpError("cursor 必须是布尔值")
    if cursor:   # 删除单张图片时定位输入框里的光标：不带 -J（行号 = 终端行号），与光标在同一条 tmux 命令里取
        if h:
            raise OpError("cursor 不能与 history 同时使用")
        text, (x, y) = capture_with_cursor(sid)
        return {"text": text, "cursor": {"x": x, "y": y}}
    argv = ["capture-pane", "-p", "-J", "-t", target(sid)]
    if h > 0:
        argv += ["-S", "-%d" % h]
    rc, out, err = tmux(argv)
    if rc != 0:
        raise tmux_err(err, "读取屏幕")
    return {"text": out}


def op_watch(p):
    sid = check_sid(p)
    on = p.get("on", True)
    if not isinstance(on, bool):
        raise OpError("on 必须是布尔值")
    WATCHER.set(sid, on)
    return {}


def op_kill(p):
    sid = check_sid(p)
    if WATCHER is not None:
        WATCHER.set(sid, False)  # 先停监视：kill 自己造成的退出不再发 exited
    rc, out, err = tmux(["kill-session", "-t", "=" + PREFIX + sid])
    if rc != 0 and not ("can't find" in err or "no server" in err or "error connecting" in err):
        raise tmux_err(err, "结束会话")
    return {}


def op_stop_keeper(p):
    panes, gone = list_panes_ex()
    if panes is None:
        if gone:
            return {"stopped": True, "remaining": 0}
        raise OpError("读取 tmux 会话列表失败（tmux 暂时无响应），未停止常驻进程", code="tmux_busy")
    ours = [n for n in panes if n.startswith(PREFIX)]
    remaining = len([n for n in ours if not panes[n][1]])
    if remaining:
        return {"stopped": False, "remaining": remaining}
    # 只剩已退出（remain-on-exit 保留的死 pane）会话：一并清掉，否则 server 不会退出
    for n in ours:
        tmux(["kill-session", "-t", "=" + n])
    rc, out, err = tmux(["kill-session", "-t", "=" + KEEPER])
    if rc != 0 and "can't find" not in err and "no server" not in err and "error connecting" not in err:
        raise tmux_err(err, "停止常驻进程")
    return {"stopped": True, "remaining": 0}


# ------------------------------------------------------------------ blob：按引用重读大图片（只读）
_known_lock = threading.Lock()
_known = {}   # sid -> [该会话监视期间见过的 claude sessionId…]（blob 授权：只读这些 sessionId 的 transcript）


def note_session(sid, session_id):
    with _known_lock:
        lst = [x for x in _known.get(sid, ()) if x != session_id] + [session_id]
        _known[sid] = lst[-MAX_KNOWN_SESSIONS:]


def known_sessions(sid):
    with _known_lock:
        return list(_known.get(sid, ()))


def parse_ref(ref):
    """ccr_ref 引用 → (kind, sessionId, agentId|None, offset, [块路径], hash16)；不合法抛 OpError。"""
    if not isinstance(ref, str) or len(ref) > 200:
        raise OpError("图片引用不合法")
    parts = ref.split(".")
    if parts[0] == "m" and len(parts) == 5:
        kind, sess, agent, off, path, digest = parts[0], parts[1], None, parts[2], parts[3], parts[4]
    elif parts[0] == "a" and len(parts) == 6:
        kind, sess, agent, off, path, digest = parts
        if not AGENT_ID_RE.match(agent):
            raise OpError("图片引用不合法")
    else:
        raise OpError("图片引用不合法")
    if not UUID_RE.match(sess) or not off.isdigit() or len(off) > 15 or not REF_PATH_RE.match(path) \
            or not REF_HASH_RE.match(digest):
        raise OpError("图片引用不合法")
    return kind, sess, agent, int(off), [int(x) for x in path.split("-")], digest


def _watched_tpath(sid, sess):
    w = WATCHER.items.get(sid) if WATCHER is not None else None
    if w is not None and w.session_id == sess and w.tpath:
        return w.tpath
    return None


def read_line_at(path, offset, limit, chunk=BLOB_CHUNK):
    """O_NOFOLLOW 只读打开普通文件，从 offset 起按块读到第一个换行为止 → (size, 该行不含换行)；
    超过 limit 仍没有换行、或到文件尾都没有换行 → (size, None)；打开失败 / 不是普通文件返回 None。
    远端 transcript 在 NFS 上：只读需要的那一行，不先读满上限。"""
    try:
        fd = os.open(path, os.O_RDONLY | O_NOFOLLOW | O_NONBLOCK)
    except OSError:
        return None
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            return None
        size = st.st_size
        if offset >= size:
            return size, None
        os.lseek(fd, offset, os.SEEK_SET)
        parts = []
        total = 0
        while total <= limit:
            b = os.read(fd, min(chunk, limit + 1 - total))
            if not b:
                return size, None
            nl = b.find(b"\n")
            if nl >= 0:
                parts.append(b[:nl])
                return size, b"".join(parts)
            parts.append(b)
            total += len(b)
        return size, None
    except OSError:
        return None
    finally:
        os.close(fd)


def op_blob(p):
    """{sid, ref, session_id?} → {media_type, data}：按引用重读该行、校验 sha256 后返回图片 base64。

    只读该会话自己的文件：ref 里的 sessionId 必须是该 sid 监视期间见过的（或本地随请求给出的当前
    claude sessionId），路径只由 find_transcript / subagents_dir 推出（~/.claude/projects/*/<uuid>.jsonl
    及其 <uuid>/subagents/agent-<id>.jsonl），O_NOFOLLOW 打开普通文件，绝不接受任意路径。"""
    sid = check_sid(p)
    kind, sess, agent, offset, path, digest = parse_ref(p.get("ref"))
    allowed = set(known_sessions(sid))
    hint = p.get("session_id")
    if isinstance(hint, str) and UUID_RE.match(hint):
        allowed.add(hint)
    if sess not in allowed:
        raise OpError("该图片不属于这个会话", code="forbidden")
    tpath = _watched_tpath(sid, sess) or find_transcript(sess)
    if tpath is None:
        raise OpError("找不到该会话的 transcript", code="not_found")
    if kind == "a":
        d = subagents_dir(tpath, sess)
        if d is None:
            raise OpError("找不到子代理目录", code="not_found")
        fpath = os.path.join(d, "agent-%s.jsonl" % agent)
    else:
        fpath = tpath
    r = read_line_at(fpath, offset, MAX_BLOB_LINE)
    if r is None or offset >= r[0]:
        raise OpError("读取 transcript 失败", code="not_found")
    if r[1] is None:
        raise OpError("该行过长或不完整", code="too_large")
    try:
        obj = json.loads(r[1].decode("utf-8", "replace"))
        if isinstance(obj, dict) and obj.get("type") == "attachment":   # 回复中发送、带图片的消息：attachment.prompt[i]（refify_entry）
            if len(path) != 1:
                raise KeyError("path")
            blk = obj["attachment"]["prompt"][path[0]]
        else:
            blk = obj["message"]["content"][path[0]]
            if len(path) == 2:
                blk = blk["content"][path[1]]
        src = blk["source"]
        b64 = src["data"]
    except (ValueError, KeyError, IndexError, TypeError):
        raise OpError("引用的图片已不在原位置", code="mismatch")
    if not isinstance(b64, str) or blk.get("type") != "image" or src.get("type") != "base64":
        raise OpError("引用的图片已不在原位置", code="mismatch")
    if hashlib.sha256(b64.encode("ascii", "replace")).hexdigest()[:16] != digest:
        raise OpError("图片内容校验失败", code="mismatch")
    if len(b64) > MAX_BLOB_DATA:
        raise OpError("图片过大", code="too_large")
    mt = src.get("media_type")
    return {"media_type": mt if isinstance(mt, str) and len(mt) <= 64 else None, "data": b64}


# ------------------------------------------------------------------ Codex 任务（codexd，SPEC §17）
# 只读：<CODEXD_HOME>/registry.jsonl 与登记表里任务目录下的 run/state.json、run/feed.jsonl（O_NOFOLLOW、普通文件、有上限）。
# 绝不读 ~/.codexd/homes/**、~/.codex/**、run/raw/、任何 config.toml；写只经 codexctl（子命令白名单 + --by 用户，见 op_codex_ctl）。
# 跟踪与 tmux 监视（Watcher）分开：单独一个线程，NFS 上的 stat 不拖慢抓屏；会话退出后只要连接还在就继续跟。
CODEX_FEED_TAIL = 4 * 1024 * 1024      # 第一次只读 feed 最后这么多（从下一个换行开始，truncated_head）
CODEX_FEED_READ = 4 * 1024 * 1024      # 每个任务每次最多读这么多
CODEX_STATE_MAX = 256 * 1024
CODEX_REG_MAX = 8 * 1024 * 1024
CODEX_REG_INTERVAL = 5.0               # 登记表每 5 秒 stat 一次，变了才重读
CODEX_ASSOC_INTERVAL = 5.0             # 关联每 5 秒重算一次（刚 start 的任务 run/ 文件可能还没生成）
CODEX_TICK = 1.0
CODEX_SLOW = 10.0                      # 已结束且 10 分钟没变化的任务：每 10 秒才 stat 一次
CODEX_QUIET = 600.0
CODEX_MAX_TASKS = 50                   # 每个会话最多跟 50 个任务（最近更新的优先）
CODEX_MAX_HINTS = 200
CODEX_MAX_IDS = 20
CODEX_TEXT_MAX = 20000
CODEX_EXTRA_STR = 4000
CODEX_DIFF_MAX = 20000
CODEX_REC_MAX = 64 * 1024              # 单条记录序列化上限（超了只留 actor/kind/seq/ts 与前 2000 字符 text）
CODEX_BATCH = 300
CODEX_BATCH_BYTES = 512 * 1024
CODEX_MISS_ROUNDS = 3                  # 任务从关联里消失：连续 3 轮或 5 秒都不在才发 removed
CODEX_MISS_SECS = 5.0
CODEX_ENDED = ("done", "failed", "stopped", "blocked", "lost")
CODEX_CTL_ACTIONS = ("steer", "queue", "interrupt", "answer", "approve")   # 白名单；绝不调用 wait/start/resume/stop/ps/show…
CODEX_CTL_BY = "用户"
CODEX_CTL_TIMEOUT = 30
CODEX_CTL_OUT = 2000
CODEX_MSG_MAX = 20000
CODEX_QID_RE = re.compile(r"Q[0-9]{1,6}\Z")
CODEX_AID_RE = re.compile(r"A[0-9]{1,6}\Z")                      # 审批请求编号（通用版 codexd，§17.8）
CODEX_DECISION_RE = re.compile(r"[A-Za-z][A-Za-z0-9_]{0,39}\Z")  # accept / acceptForSession / decline / cancel …
# 调 codexctl 时从环境里去掉的变量：CLAUDECODE 与所有 CLAUDE_CODE_ 开头的（通用版 codexctl 见到它们就拒绝 approve，
# 也不该把 Claude 的会话 id 带给用户自己的操作，§17.0）
CODEX_CTL_ENV_DROP = ("CLAUDECODE",)
CODEX_CTL_ENV_DROP_PREFIX = ("CLAUDE_CODE_",)
CODEX_STATE_KEYS = ("task_id", "status", "round", "thread_id", "turn_id", "model", "effort", "profile", "plan_only",
                    "workdir", "current", "last_progress", "tokens", "error", "waiting_job", "outcome", "summary",
                    "files_modified", "pending_questions", "started_at", "updated_at", "last_event_at",
                    "heartbeat_at", "driver_host", "driver_slurm_job", "exit_code", "model_provider",
                    "channel_profile", "consecutive_failures", "prev_status", "driver_exited_at",
                    "pending_approvals", "sandbox", "approval_policy", "approvals_reviewer",
                    "effective_sandbox", "effective_network_access", "effective_approval_policy",
                    "effective_approvals_reviewer")
CODEX_FAKE_TASK = "fake_codex_demo"
_codex_ctl_sem = threading.BoundedSemaphore(2)


def codexd_home():
    """CODEXD_HOME（必须是绝对路径），否则 ~/.codexd。"""
    h = os.environ.get("CODEXD_HOME") or ""
    if h.startswith("/") and "\x00" not in h:
        return os.path.normpath(h)
    return os.path.join(home_dir(), ".codexd")


def _codex_under(p, root):
    root = root.rstrip("/")
    return p == root or p.startswith(root + "/")


def codex_dir_ok(td, home=None, chome=None):
    """登记表里的任务目录能不能读：绝对路径、规范形式（不含 . / ..）、不在 <CODEXD_HOME>/homes 与 ~/.codex 下。"""
    if not isinstance(td, str) or not td.startswith("/") or len(td) > 4096 or "\x00" in td or "\n" in td:
        return False
    if os.path.normpath(td) != td or td == "/":
        return False
    parts = td.split("/")
    if ".." in parts or "." in parts or ".codex" in parts:
        return False
    home = home or home_dir()
    chome = chome or codexd_home()
    if _codex_under(td, os.path.join(chome, "homes")) or _codex_under(td, os.path.join(home, ".codex")):
        return False
    return True


def codex_run_file(td, name):
    """<任务目录>/run/<name>（name 只能是 feed.jsonl / state.json）；run 必须是真实目录（不跟随软链接）。"""
    if name not in ("feed.jsonl", "state.json"):
        return None
    run = td + "/run"
    try:
        st = os.lstat(run)
    except OSError:
        return None
    if not stat.S_ISDIR(st.st_mode):
        return None
    return run + "/" + name


def codex_lstat(path):
    """(ino, size, mtime_ns, mtime)；不存在 / 软链接 / 不是普通文件 → None。"""
    if not path:
        return None
    try:
        st = os.lstat(path)
    except OSError:
        return None
    if not stat.S_ISREG(st.st_mode):
        return None
    return st.st_ino, st.st_size, st.st_mtime_ns, st.st_mtime


def _codex_str(v, n):
    return v[:n] if isinstance(v, str) else None


def codex_parse_registry(data):
    """registry.jsonl 的内容 → {task_dir: {"task_id","task_dir","claude_session_ids"}}（同一 task_dir 以最后一行为准）。"""
    out = {}
    for line in data.split(b"\n"):
        if not line.strip():
            continue
        try:
            e = json.loads(line.decode("utf-8", "replace"))
        except (ValueError, RecursionError):
            continue
        if not isinstance(e, dict):
            continue
        td = e.get("task_dir")
        if not isinstance(td, str) or not td.startswith("/") or len(td) > 4096:
            continue
        ids = e.get("claude_session_ids")
        ids = [x for x in ids if isinstance(x, str) and UUID_RE.match(x)][:100] if isinstance(ids, list) else []
        tid = _codex_str(e.get("task_id"), 200) or os.path.basename(td)
        out.pop(td, None)   # 保持"最后登记"的顺序
        out[td] = {"task_id": tid, "task_dir": td, "claude_session_ids": ids}
    return out


def codex_read_registry(path):
    """读登记表 → (sig, entries)。不存在 / 不是普通文件 → (None, {})；
    读失败（NFS 抖动：ESTALE、超时、EINTR…，或读到的全是坏行）→ (None, None)，调用方保留上一份。
    超过 8 MB 只读最后 8 MB（从下一行开始）。"""
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        return None, {}
    except OSError:
        return None, None
    if not stat.S_ISREG(st.st_mode):
        return None, {}
    sig = (st.st_ino, st.st_size, st.st_mtime_ns)
    off = max(0, st.st_size - CODEX_REG_MAX)
    r = read_nofollow(path, max(0, off - 1), CODEX_REG_MAX + 1)
    if r is None:
        return None, None
    data = r[1]
    if off > 0:
        nl = data.find(b"\n")
        data = data[nl + 1:] if nl >= 0 else b""
    reg = codex_parse_registry(data)
    if not reg and data.strip():
        return None, None    # 有内容却一条都解析不出来：多半读到了写了一半的东西，下次再读
    return sig, reg


def codex_expand(p, home):
    if not isinstance(p, str):
        return None
    if p == "~":
        return home
    if p.startswith("~/"):
        return home.rstrip("/") + p[1:]
    if p.startswith("~"):
        return None    # ~user：放弃
    return p


def codex_by_id(reg):
    by_id = {}
    for td, e in reg.items():
        by_id.setdefault(e["task_id"], []).append(td)
    return by_id


def codex_resolve_hint(task, cwd, reg, by_id, home):
    """一条「任务提示」（transcript 里 codexctl <子命令> <任务> 的 <任务> 原文 + 解析用的 cwd）→ 登记表里的任务目录集合（至多一个）。
    先按路径解析（相对路径按 cwd）：命中登记表就只用它。没命中且 <任务> 是个名字时才按 task_id 找：
    task_id 常与目录名相同、不同项目里容易重名——对应多个目录时放弃，除非其中正好只有一个在 cwd 下。"""
    if not isinstance(task, str) or not task or len(task) > 1024 or "\x00" in task:
        return set()
    c = codex_expand(cwd, home) if isinstance(cwd, str) else None
    c = os.path.normpath(c) if c and c.startswith("/") else None
    p = codex_expand(task, home)
    if p is not None and not p.startswith("/"):
        p = c.rstrip("/") + "/" + p if c else None
    if p is not None:
        p = os.path.normpath(p)
        if p in reg:
            return {p}
        try:
            rp = os.path.realpath(p)    # 登记表里是 realpath（codexctl 解析任务目录时用 realpath）
        except (OSError, ValueError):
            rp = None
        if rp in reg:
            return {rp}
    if "/" in task or task in (".", "..") or task.startswith("~"):
        return set()
    tds = by_id.get(task) or []
    if len(tds) == 1:
        return {tds[0]}
    if c and len(tds) > 1:
        under = [td for td in tds if _codex_under(td, c)]
        if len(under) == 1:
            return {under[0]}
    return set()


def _codex_clip(v, limit, flag, depth=0):
    if isinstance(v, str):
        if len(v) > limit:
            flag[0] = True
            return v[:limit]
        return v
    if depth > 6:
        flag[0] = True
        return None
    if isinstance(v, list):
        if len(v) > 200:
            flag[0] = True
        return [_codex_clip(x, limit, flag, depth + 1) for x in v[:200]]
    if isinstance(v, dict):
        out = {}
        for k, x in v.items():
            if len(out) >= 100:
                flag[0] = True
                break
            if not isinstance(k, str):
                continue
            out[k[:100]] = _codex_clip(x, CODEX_DIFF_MAX if k == "diff" else limit, flag, depth + 1)
        return out
    if v is None or isinstance(v, (bool, int, float)):
        return v
    return None


def codex_record(line):
    """feed.jsonl 的一行 → 裁剪后的记录（§17.3）；不是 JSON 对象返回 None。"""
    try:
        d = json.loads(line.decode("utf-8", "replace") if isinstance(line, bytes) else line)
    except (ValueError, RecursionError):
        return None
    if not isinstance(d, dict):
        return None
    flag = [False]
    out = {}
    for k, v in d.items():
        if not isinstance(k, str) or len(out) >= 40:
            continue
        if k == "text":
            out["text"] = _codex_clip(v, CODEX_TEXT_MAX, flag) if isinstance(v, str) else ("" if v is None else str(v)[:CODEX_TEXT_MAX])
        elif k == "extra":
            out["extra"] = _codex_clip(v, CODEX_EXTRA_STR, flag) if isinstance(v, dict) else {}
        else:
            out[k[:100]] = _codex_clip(v, CODEX_EXTRA_STR, flag)
    if flag[0]:
        out["clipped"] = True
    if _json_len(out) > CODEX_REC_MAX:
        small = {k: out.get(k) for k in ("actor", "kind", "seq", "ts", "round", "turn_id", "thread_id", "task")
                 if isinstance(out.get(k), (str, int, float)) and not isinstance(out.get(k), bool)}
        txt = out.get("text")
        small["text"] = txt[:2000] if isinstance(txt, str) else ""
        small["extra"] = {}
        small["clipped"] = True
        out = small
    return out


def codex_clean_state(d):
    """state.json → 只转发界面要用的字段（字符串截断、列表限长）；subthreads 只给个数。"""
    if not isinstance(d, dict):
        return None
    flag = [False]
    out = {}
    for k in CODEX_STATE_KEYS:
        if k in d:
            out[k] = _codex_clip(d[k], CODEX_EXTRA_STR, flag)
    sub = d.get("subthreads")
    out["subthreads"] = len(sub) if isinstance(sub, list) else None
    return out


def codex_parse_lines(lines, last_seq=None):
    """完整行 → (记录, 最后的 seq)；seq 不增的（重复）丢掉。"""
    out = []
    for line in lines:
        if not line.strip():
            continue
        rec = codex_record(line)
        if rec is None:
            continue
        seq = rec.get("seq")
        if isinstance(seq, int) and not isinstance(seq, bool):
            if last_seq is not None and seq <= last_seq:
                continue
            last_seq = seq
        out.append(rec)
    return out, last_seq


class CxFile(object):
    """一个任务目录的读取状态。多个会话关联同一个任务时共享：文件只读一遍，再分别发事件。"""

    def __init__(self, td):
        self.task_dir = td
        self.ino = None
        self.offset = 0
        self.buf = b""
        self.fsig = None
        self.skip_partial = False
        self.ssig = None
        self.state = None
        self.truncated_head = False
        self.last_seq = None
        self.loaded = False        # 读过第一次了（之后新加入的会话要单独补读末尾）
        self.next_due = 0.0
        self.last_change = None    # 最近一次有新内容的时间；第一次 stat 时取文件的 mtime


class CxView(object):
    """某个会话眼里的一个任务：关联信息与「发到哪了」。"""

    def __init__(self, td):
        self.task_dir = td
        self.task_id = None
        self.matched = []
        self.by_session = False
        self.sent = False
        self.sent_assoc = None
        self.missing = 0           # 连续几轮关联时不在了（到 3 轮或 5 秒才真的移除）
        self.missing_since = None


class CxSess(object):
    def __init__(self, sid):
        self.sid = sid
        self.hints = []          # [(task, cwd)]
        self.ids = frozenset()   # 该 app 会话用过的 claude session id
        self.tasks = {}          # task_dir -> CxView
        self.dirty = True
        self.reg_ver = -1
        self.next_assoc = 0.0
        self.fake = None
        self.fake_file = None


class CodexWatcher(object):
    """所有会话的 Codex 任务跟踪（一个后台线程，每秒一轮）。home / chome 可注入（测试）。"""

    def __init__(self, home=None, chome=None, fake=None, tick=CODEX_TICK, autostart=True):
        self.autostart = autostart   # False：不起后台线程（测试里手动调 tick）
        self.home = home
        self.chome = chome
        self.fake = FAKE if fake is None else fake
        self.tick_s = tick
        self.lock = threading.Lock()
        self.sess = {}
        self.files = {}              # task_dir -> CxFile（各会话共享）
        self.wake = threading.Event()
        self.stopping = False
        self.thread = None
        self.reg_sig = None
        self.reg = {}
        self.by_id = {}
        self.reg_ver = 0
        self.next_reg = 0.0
        self.resolve_cache = {}
        # codexctl 找不找得到：只在本线程里查（which / stat 可能卡在 NFS 上，不能在 agent 主循环里做）；首次未知当 false
        self.ctl_ok = bool(self.fake)
        self.next_ctl = 0.0

    def _home(self):
        return self.home or home_dir()

    def _chome(self):
        return self.chome or codexd_home()

    def reg_path(self):
        return os.path.join(self._chome(), "registry.jsonl")

    def set(self, sid, on, hints=(), ids=()):
        with self.lock:
            if not on:
                self.sess.pop(sid, None)
            else:
                cs = self.sess.get(sid)
                if cs is None:
                    cs = self.sess[sid] = CxSess(sid)
                cs.hints = list(hints)[:CODEX_MAX_HINTS]
                cs.ids = frozenset(list(ids)[:CODEX_MAX_IDS])
                cs.dirty = True
                for v in cs.tasks.values():
                    v.sent_assoc = None   # 本机重推过：每个任务再报一次（不带记录），本机据此知道还在跟
                if self.fake and cs.fake is None and os.environ.get("CCR_FAKE_CODEX", "1") != "0":
                    cs.fake = _fake_codex_cls()(sid, self._home())
            if self.thread is None and not self.stopping and self.autostart:
                self.thread = threading.Thread(target=self.run, name="ccr-codex")
                self.thread.daemon = True
                self.thread.start()
        self.wake.set()

    def poke(self, sid, td):
        with self.lock:
            f = self.files.get(td)
            if f is not None:
                f.next_due = 0.0
        self.wake.set()

    def tracked(self, sid, td):
        with self.lock:
            cs = self.sess.get(sid)
            v = cs.tasks.get(td) if cs else None
            return v is not None and v.missing == 0

    def still_wanted(self, sid, td, reg):
        """codex_ctl 的就地复核：按**刚读的**登记表重新解析这个会话的提示 / session id，td 仍归它。"""
        with self.lock:
            cs = self.sess.get(sid)
            if cs is None:
                return False
            hints, ids = list(cs.hints), cs.ids
        e = reg.get(td)
        if e is None:
            return False
        if ids and ids.intersection(e["claude_session_ids"]):
            return True
        by_id = codex_by_id(reg)
        home = self._home()
        return any(td in codex_resolve_hint(task, cwd, reg, by_id, home) for task, cwd in hints)

    def fake_for(self, sid):
        with self.lock:
            cs = self.sess.get(sid)
            return cs.fake if cs else None

    def stop(self):
        self.stopping = True
        self.wake.set()
        if self.thread is not None:
            self.thread.join(5)

    def run(self):
        while not self.stopping:
            try:
                self.tick()
            except Exception as e:  # 线程不能死
                sys.stderr.write("codex watch error: %r\n" % (e,))
            self.wake.wait(self.tick_s)
            self.wake.clear()

    def can_ctl(self):
        return bool(self.ctl_ok)

    def refresh_ctl(self, now, force=False):
        if self.fake or (not force and now < self.next_ctl):
            return
        self.next_ctl = now + 60.0
        self.ctl_ok = codex_find_ctl(self._home()) is not None

    def refresh_registry(self, force=False):
        now = time.time()
        if not force and now < self.next_reg:
            return
        self.next_reg = now + CODEX_REG_INTERVAL
        path = self.reg_path()
        sig = codex_lstat(path)
        sig = sig[:3] if sig else None
        if sig is not None and sig == self.reg_sig and not force:
            return
        sig2, reg = codex_read_registry(path)
        if reg is None:
            return    # 读失败：保留上一份，不重算关联（下一轮再试）
        self.reg_sig = sig2
        if reg != self.reg:
            self.reg = reg
            self.by_id = codex_by_id(reg)
            self.resolve_cache = {}
            self.reg_ver += 1

    def tick(self):
        with self.lock:
            sessions = list(self.sess.values())
            if not sessions:
                self.files = {}
        if not sessions:
            return
        now = time.time()
        if self.fake:
            for cs in sessions:
                self.tick_fake(cs, now)
            return
        self.refresh_ctl(now)
        self.refresh_registry()
        for cs in sessions:
            if cs.dirty or cs.reg_ver != self.reg_ver or now >= cs.next_assoc:
                self.associate(cs, now)
        subs = {}
        for cs in sessions:
            for td, v in list(cs.tasks.items()):
                subs.setdefault(td, []).append((cs, v))
        for td in list(self.files):
            if td not in subs:
                with self.lock:
                    self.files.pop(td, None)
        for td, views in subs.items():
            with self.lock:
                f = self.files.get(td)
                if f is None:
                    f = self.files[td] = CxFile(td)
            self.poll_file(f, views, now)

    # ---------------------------------------------------------- 关联（§17.2）
    def resolve(self, task, cwd):
        k = (task, cwd)
        if k not in self.resolve_cache:
            if len(self.resolve_cache) > 2000:
                self.resolve_cache = {}
            self.resolve_cache[k] = codex_resolve_hint(task, cwd, self.reg, self.by_id, self._home())
        return self.resolve_cache[k]

    def associate(self, cs, now):
        with self.lock:
            hints, ids = list(cs.hints), cs.ids
            cs.dirty = False
        cs.reg_ver = self.reg_ver
        cs.next_assoc = now + CODEX_ASSOC_INTERVAL
        want = {}
        for task, cwd in hints:
            for td in self.resolve(task, cwd):
                want.setdefault(td, [[], False])[0].append([task, cwd])
        if ids:
            for td, e in self.reg.items():
                if ids.intersection(e["claude_session_ids"]):
                    want.setdefault(td, [[], False])[1] = True
        home, chome = self._home(), self._chome()
        cand = []
        for td in want:
            if not codex_dir_ok(td, home, chome):
                continue
            fs = codex_lstat(codex_run_file(td, "feed.jsonl"))
            ss = codex_lstat(codex_run_file(td, "state.json"))
            if fs is None and ss is None:
                continue   # 不是 codexd 任务（或还没生成 run/ 文件）
            cand.append((max(x[3] for x in (fs, ss) if x is not None), td))
        cand.sort(reverse=True)
        keep = [td for _, td in cand[:CODEX_MAX_TASKS]]
        for td in list(cs.tasks):
            if td in keep:
                continue
            v = cs.tasks[td]
            v.missing += 1
            if v.missing_since is None:
                v.missing_since = now
            # 一次不在不算（NFS 抖动、登记表正在重写）：连续 3 轮或 5 秒都不在才移除
            if v.missing >= CODEX_MISS_ROUNDS or now - v.missing_since >= CODEX_MISS_SECS:
                with self.lock:
                    del cs.tasks[td]
                emit({"ev": "codex", "sid": cs.sid, "task_dir": td, "removed": True})
        for td in keep:
            v = cs.tasks.get(td)
            if v is None:
                with self.lock:
                    v = cs.tasks[td] = CxView(td)
            v.missing, v.missing_since = 0, None
            v.task_id = (self.reg.get(td) or {}).get("task_id") or os.path.basename(td)
            v.matched = want[td][0][:20]
            v.by_session = want[td][1]

    # ---------------------------------------------------------- 增量读
    def read_feed(self, t):
        """→ (records, reset)。只读完整行；inode 变了或文件变短 → 从头读（reset）；第一次只读末尾 4 MB。"""
        path = codex_run_file(t.task_dir, "feed.jsonl")
        sig = codex_lstat(path)
        if sig is None:
            return [], False
        ino, size = sig[0], sig[1]
        reset = False
        if t.ino is not None and (ino != t.ino or size < t.offset):
            t.ino, t.offset, t.buf, t.fsig, t.last_seq = None, 0, b"", None, None
            reset = True
        if t.ino is None:
            t.ino = ino
            t.truncated_head = size > CODEX_FEED_TAIL
            t.offset = size - CODEX_FEED_TAIL if t.truncated_head else 0
            t.skip_partial = t.truncated_head
        if sig[:3] == t.fsig:
            return [], reset
        start = t.offset - 1 if t.skip_partial else t.offset
        r = read_nofollow(path, start, CODEX_FEED_READ + (1 if t.skip_partial else 0))
        if r is None:
            return [], reset
        data = r[1]
        if t.skip_partial:
            # 从前一个字节读起：它是换行 = 这里正好是行首；否则丢掉第一个换行之前的半行
            nl = data.find(b"\n")
            if nl < 0:
                t.offset = start + len(data)
                return [], reset
            data = data[nl + 1:]
            t.offset = start + nl + 1 + len(data)
            t.skip_partial = False
        else:
            t.offset += len(data)
        buf = t.buf + data
        cut = buf.rfind(b"\n")
        if cut < 0:
            t.buf = buf if len(buf) <= 64 * 1024 * 1024 else b""
            lines = []
        else:
            lines = buf[:cut].split(b"\n")
            t.buf = buf[cut + 1:]
        if t.offset >= r[0]:
            t.fsig = sig[:3]   # 读完了才记签名（没读完下次继续）
        out, t.last_seq = codex_parse_lines(lines, t.last_seq)
        return out, reset

    def read_tail(self, f):
        """给后加入的会话补读：共享读取位置（已消化的完整行）之前的最后 4 MB → (records, truncated_head)。"""
        end = f.offset - len(f.buf)
        if f.ino is None or end <= 0:
            return [], f.truncated_head
        path = codex_run_file(f.task_dir, "feed.jsonl")
        sig = codex_lstat(path)
        if sig is None or sig[0] != f.ino:
            return [], f.truncated_head
        start = max(0, end - CODEX_FEED_TAIL)
        r = read_nofollow(path, max(0, start - 1), end - max(0, start - 1))
        if r is None:
            return [], f.truncated_head
        data = r[1]
        if start > 0:
            nl = data.find(b"\n")
            data = data[nl + 1:] if nl >= 0 else b""
        lines = data.split(b"\n")
        if data and not data.endswith(b"\n"):
            lines = lines[:-1]
        out, _ = codex_parse_lines(lines)
        return out, start > 0 or f.truncated_head

    def read_state(self, t):
        """state.json 变了（签名）才重读；返回是否变化。"""
        path = codex_run_file(t.task_dir, "state.json")
        sig = codex_lstat(path)
        if sig is None or sig[:3] == t.ssig:
            return False
        if sig[1] > CODEX_STATE_MAX:
            t.ssig = sig[:3]
            return False
        r = read_nofollow(path, 0, CODEX_STATE_MAX + 1)
        if r is None or len(r[1]) > CODEX_STATE_MAX:
            return False
        try:
            st = codex_clean_state(json.loads(r[1].decode("utf-8", "replace")))
        except (ValueError, RecursionError):
            return False   # 可能正在写（驱动是原子写，一般不会）：下次再读
        t.ssig = sig[:3]
        if st is None or st == t.state:
            return False
        t.state = st
        return True

    def poll_file(self, f, views, now):
        """到点了就读一次（共享），再按各会话的进度发事件；后加入的会话单独补读末尾。"""
        polled = now >= f.next_due
        records, fresh, state_changed = [], False, False
        if polled:
            if f.last_change is None:
                ms = [x[3] for x in (codex_lstat(codex_run_file(f.task_dir, n)) for n in ("feed.jsonl", "state.json"))
                      if x is not None]
                f.last_change = max(ms) if ms else now
            first = not f.loaded
            try:
                records, reset = self.read_feed(f)
                state_changed = self.read_state(f)
            except OSError:
                records, reset, state_changed = [], False, False
            f.loaded = True
            fresh = first or reset
            if (records or state_changed) and not first:   # 第一次读到的是旧内容，不算「有变化」
                f.last_change = now
            status = (f.state or {}).get("status")
            quiet = status in CODEX_ENDED and now - f.last_change > CODEX_QUIET
            f.next_due = now + (CODEX_SLOW if quiet else self.tick_s)
        for cs, v in views:
            if fresh:
                self.send(cs, v, f, records, state_changed, True, f.truncated_head)
            elif not v.sent:
                if not f.loaded:
                    continue
                tail, th = self.read_tail(f)
                self.send(cs, v, f, tail, True, True, th)
            else:
                self.send(cs, v, f, records, state_changed, False, f.truncated_head)

    def send(self, cs, v, f, records, state_changed, reset, truncated_head):
        assoc = (tuple(tuple(x) for x in v.matched), v.by_session, self.can_ctl())
        if not records and not state_changed and not reset and assoc == v.sent_assoc:
            return
        base = {"ev": "codex", "sid": cs.sid, "task_dir": v.task_dir, "task_id": v.task_id,
                "matched": [list(x) for x in assoc[0]], "by_session": assoc[1], "can_ctl": assoc[2]}
        batches = []
        cur, size = [], 0
        for r in records:
            n = _json_len(r)
            if cur and (len(cur) >= CODEX_BATCH or size + n > CODEX_BATCH_BYTES):
                batches.append(cur)
                cur, size = [], 0
            cur.append(r)
            size += n
        if cur or not batches:
            batches.append(cur)
        last = len(batches) - 1
        for i, b in enumerate(batches):
            ev = dict(base, records=b, reset=bool(reset and i == 0), truncated_head=bool(truncated_head),
                      state=f.state if i == 0 and (state_changed or reset) else None)
            if reset:
                ev["load"] = True      # 首次加载 / 从头重读的这一批（本机只把末尾几十条推给前端）
            if i < last:
                ev["partial"] = True   # 后面还有同一次读到的
            emit(ev)
            if i < last:
                time.sleep(0)          # 分批之间让出（别让大批数据长时间占着输出，推迟抓屏 / 发键的响应）
        v.sent = True
        v.sent_assoc = assoc

    # ---------------------------------------------------------- fake（§17.3 末尾）
    def tick_fake(self, cs, now):
        fk = cs.fake
        if fk is None:
            return
        v = cs.tasks.get(fk.task_dir)
        if v is None:
            v = cs.tasks[fk.task_dir] = CxView(fk.task_dir)
            v.task_id = CODEX_FAKE_TASK
            cs.fake_file = CxFile(fk.task_dir)
        with self.lock:
            hints = list(cs.hints)
        v.matched = [[a, b] for a, b in hints if a == CODEX_FAKE_TASK or a == fk.task_dir][:20]
        records, st = fk.tick(now)
        f = cs.fake_file
        if st is not None:
            f.state = st
        self.send(cs, v, f, records, st is not None, not v.sent, False)


def codex_find_ctl(home=None):
    """找用户自己的 codexctl（§17.0 / §17.8），都必须按目标判断是可执行的普通文件：
    1. ~/.codexd/bin/codexctl（通用版：指向 ~/.codexd/app/<版本>/codexctl 的软链接；本机 agent 的 PATH 被重置为系统默认，
       所以必须显式查）；2. agent 的 PATH 里的 codexctl（服务器上是 ~/.local/bin/codexctl → 原版）；
    3. ~/slurm_jobs/codexd/codexctl（原版）。"""
    h = home or home_dir()
    cands = [os.path.join(h, ".codexd", "bin", "codexctl")]
    w = shutil.which("codexctl")
    if w:
        cands.append(w)
    cands.append(os.path.join(h, "slurm_jobs", "codexd", "codexctl"))
    for c in cands:
        try:
            st = os.stat(c)    # 软链接：按目标判断
        except OSError:
            continue
        if stat.S_ISREG(st.st_mode) and os.access(c, os.X_OK):
            return os.path.abspath(c)
    return None


def codex_ctl_env(environ=None):
    """调 codexctl 用的环境：去掉 CLAUDECODE 与所有 CLAUDE_CODE_ 开头的变量（§17.0；通用版 codexctl 见到它们拒绝 approve）。"""
    src = os.environ if environ is None else environ
    return {k: v for k, v in src.items()
            if k not in CODEX_CTL_ENV_DROP and not k.startswith(CODEX_CTL_ENV_DROP_PREFIX)}


def codex_msg_arg(text):
    """codexctl 把以 @ 开头的消息当文件路径、以 - 开头的会被当成选项：前面补一个空格。"""
    return " " + text if text[:1] in ("@", "-") else text


def codex_ctl_argv(exe, action, task_dir, text=None, qid=None, aid=None, decision=None):
    """[codexctl, <action>, --by, 用户, <task_dir>, (Q<n> | A<n> <decision>), (消息)]；action 必须在白名单。"""
    if action not in CODEX_CTL_ACTIONS:
        raise OpError("不允许的 codexctl 操作")
    argv = [exe, action, "--by", CODEX_CTL_BY, task_dir]
    if action == "approve":
        if not (isinstance(aid, str) and CODEX_AID_RE.match(aid)
                and isinstance(decision, str) and CODEX_DECISION_RE.match(decision)):
            raise OpError("审批参数不合法")
        return argv + [aid, decision]
    if action == "answer":
        argv.append(qid)
    if text:
        argv.append(codex_msg_arg(text))
    return argv


def codex_ctl_params(p):
    """校验 codex_ctl 的参数 → (task_dir, action, text|None, qid|None, aid|None, decision|None)；不合法抛 OpError。"""
    td = p.get("task_dir")
    action = p.get("action")
    text = p.get("text")
    qid = p.get("qid")
    if action not in CODEX_CTL_ACTIONS:
        raise OpError("不允许的 codexctl 操作（只能是 steer / queue / interrupt / answer / approve）")
    if not isinstance(td, str) or not td.startswith("/") or len(td) > 4096 or "\x00" in td:
        raise OpError("任务目录不合法")
    if action == "approve":
        aid, decision = p.get("aid"), p.get("decision")
        if not isinstance(aid, str) or not CODEX_AID_RE.match(aid):
            raise OpError("审批编号不合法（应为 A<n>）")
        if not isinstance(decision, str) or not CODEX_DECISION_RE.match(decision):
            raise OpError("审批决定不合法")
        return td, action, None, None, aid, decision
    if text is not None and not isinstance(text, str):
        raise OpError("text 必须是字符串")
    if text is not None and ("\x00" in text or len(text) > CODEX_MSG_MAX):
        raise OpError("消息不合法（1–%d 字符，不能含 NUL）" % CODEX_MSG_MAX)
    if text is not None and not text.strip():
        text = None
    if action in ("steer", "queue", "answer") and not text:
        raise OpError("消息不能为空")
    if action == "answer":
        if not isinstance(qid, str) or not CODEX_QID_RE.match(qid):
            raise OpError("问题编号不合法（应为 Q<n>）")
    else:
        qid = None
    return td, action, text, qid, None, None


def op_codex_watch(p):
    """{sid, on, hints:[{task,cwd}], session_ids:[uuid]}：设置该会话要跟的 Codex 任务线索（覆盖式）。"""
    sid = check_sid(p)
    on = p.get("on", True)
    if not isinstance(on, bool):
        raise OpError("on 必须是布尔值")
    hints = []
    for h in p.get("hints") or []:
        if len(hints) >= CODEX_MAX_HINTS:
            break
        if not isinstance(h, dict):
            continue
        task, cwd = h.get("task"), h.get("cwd")
        if not isinstance(task, str) or not task or len(task) > 1024 or "\x00" in task or "\n" in task:
            continue
        if cwd is not None and (not isinstance(cwd, str) or len(cwd) > 4096 or "\x00" in cwd or "\n" in cwd):
            cwd = None
        hints.append((task, cwd))
    ids = [x for x in (p.get("session_ids") or []) if isinstance(x, str) and UUID_RE.match(x)][:CODEX_MAX_IDS]
    CODEX.set(sid, on, hints, ids)
    # 只用后台线程缓存的结果（which / stat 可能卡在 NFS 上）；首次未知当 false，查到后随任务事件更新
    return {"can_ctl": CODEX.can_ctl() if on else False}


def op_codex_ctl(p):
    """用户在 Codex 面板里点「插话 / 排队 / 打断 / 回答 / 审批」→ 就地复核后执行 codexctl（§17.0 / §17.8）。
    返回 {rc, stdout, stderr}；策略拒绝回 {status, reason}（本地据此给 HTTP 状态）。"""
    sid = check_sid(p)
    td, action, text, qid, aid, decision = codex_ctl_params(p)
    if CODEX.fake:
        fk = CODEX.fake_for(sid)
        if fk is None or td != fk.task_dir:
            return {"status": 404, "reason": "这个会话没有关联这个 Codex 任务"}
        res = fk.ctl(action, text, qid) if action != "approve" else fk.approve(aid, decision)
        CODEX.wake.set()
        return res
    if not CODEX.tracked(sid, td):
        return {"status": 404, "reason": "这个会话没有关联这个 Codex 任务"}
    _sig, reg = codex_read_registry(CODEX.reg_path())     # 就地复核：任务仍在登记表里、仍按关联规则归这个会话
    if reg is None:
        return {"status": 503, "reason": "暂时读不到 codexd 登记表，请稍后重试"}
    if (td not in reg or not codex_dir_ok(td, CODEX._home(), CODEX._chome())
            or not CODEX.still_wanted(sid, td, reg)):
        return {"status": 404, "reason": "任务已不在 codexd 登记表里，或已不再与这个会话关联"}
    if action == "answer":
        # 就地复核仍待答：run/answers/Q<n>.json 不存在（只 lstat，不读；原版 codexd 用这个文件）。
        # approve 不做文件预检（§17.8）：通用版 codexd 的决定文件位置不在任务的 run/ 里（防 Codex 在沙箱里伪造批准），
        # 已决定 / 已失效只靠 codexctl 自己拒绝（退出码 3 → 409）。
        try:
            os.lstat(td + "/run/answers/" + qid + ".json")
            return {"status": 409, "reason": "%s 已经回答过" % qid}
        except OSError:
            pass
    exe = codex_find_ctl(CODEX._home())
    if exe is None:
        return {"status": 503, "reason": "没找到 codexctl，只能查看"}
    argv = codex_ctl_argv(exe, action, td, text, qid, aid, decision)
    env = codex_ctl_env()
    try:
        # 自己一个进程组：超时后连同孙进程一起杀掉（否则拿着管道的孙进程会让 communicate 一直等）
        proc = subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                env=env, cwd=CODEX._home(), start_new_session=True)
    except OSError as e:
        return {"status": 503, "reason": "无法运行 codexctl：%s" % (e.strerror or e)}
    try:
        out, err = proc.communicate(timeout=CODEX_CTL_TIMEOUT)
    except subprocess.TimeoutExpired:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except OSError:
            pass
        try:
            proc.communicate(timeout=5)
        except subprocess.TimeoutExpired:
            for fp in (proc.stdout, proc.stderr):
                try:
                    fp.close()
                except OSError:
                    pass
            try:
                proc.wait(1)
            except subprocess.TimeoutExpired:
                pass
        CODEX.poke(sid, td)
        return {"status": 504, "reason": "codexctl 超时（%d 秒），消息可能已经投放，请看任务面板" % CODEX_CTL_TIMEOUT}
    CODEX.poke(sid, td)
    return {"rc": proc.returncode, "stdout": out.decode("utf-8", "replace")[:CODEX_CTL_OUT],
            "stderr": err.decode("utf-8", "replace")[:CODEX_CTL_OUT]}


_FAKE_CODEX = []


def _fake_codex_cls():
    """FakeCodex 在 ccr/fake_codex.py（fake 专用，不随 agent 源码发到服务器）；fake 模式下 agent 按文件路径运行，有 __file__。"""
    if not _FAKE_CODEX:
        import importlib.util
        path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "fake_codex.py")
        spec = importlib.util.spec_from_file_location("ccr_fake_codex", path)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        _FAKE_CODEX.append(mod.FakeCodex)
    return _FAKE_CODEX[0]


CODEX = None


# ------------------------------------------------------------------ 服务器文件预览（只读，规则见 SPEC §2 file_stat / file_read）
FILE_DENY = ("/dev", "/proc", "/sys", "/private/var/db", "/var/db", "/private/var/root", "/var/root",
             "/Library/Keychains", "/System/Library/Keychains")
FILE_BROAD = ("/", "/home", "/Users", "/tmp", "/private", "/private/tmp", "/var", "/private/var", "/Volumes", "/opt",
              "/usr", "/etc", "/mnt", "/srv", "/data", "/scratch", "/work", "/media", "/root")
FILE_CHUNK = 4 * 1024 * 1024
FILE_OPS = frozenset(("file_stat", "file_read"))


class FileDenied(Exception):
    def __init__(self, status, msg):
        Exception.__init__(self, msg)
        self.status = status


def _ident(p):
    try:
        st = os.stat(p)
        return (st.st_dev, st.st_ino)
    except (OSError, ValueError, TypeError):
        return None


def _lineage(p):
    out = []
    while True:
        i = _ident(p)
        if i is not None:
            out.append(i)
        q = os.path.dirname(p)
        if q == p:
            return out
        p = q


class FileCtx(object):
    def __init__(self):
        h = home_dir()
        self.home = h
        self.deny = FILE_DENY + (os.path.join(h, "Library"),)
        self.deny_ids = set(filter(None, map(_ident, self.deny)))
        self.broad = set(filter(None, map(_ident, FILE_BROAD + (h, os.path.dirname(h)))))

    def abspath(self, p, cwd=None):
        if not isinstance(p, str) or not p or len(p) > 4096 or any(ord(c) < 32 or ord(c) == 127 for c in p):
            raise FileDenied(400, "路径不合法")
        if p == "~" or p.startswith("~/"):
            p = self.home + p[1:]
        elif not p.startswith("/"):
            if not isinstance(cwd, str) or not cwd:
                raise FileDenied(400, "相对路径需要会话目录")
            p = self.abspath(cwd) + "/" + p
        segs = [s for s in p.split("/") if s]
        if "." in segs or ".." in segs:
            raise FileDenied(403, "路径里不能有 . 或 .. 段")
        return "/" + "/".join(segs)

    def check(self, p):
        why = None
        if any(s.startswith(".") for s in p.split("/")):
            why = "不预览隐藏文件/目录（以 . 开头的路径段）"
        else:
            f = p.casefold()
            if any(f == r.casefold() or f.startswith(r.casefold() + "/") for r in self.deny) \
                    or self.deny_ids.intersection(_lineage(p)):
                why = "不预览系统敏感目录"
        if why:
            raise FileDenied(403, why)

    def resolve(self, p, cwd=None):
        ab = self.abspath(p, cwd)
        self.check(ab)
        real = os.path.realpath(ab)
        self.check(real)
        try:
            return ab, real, os.lstat(real)
        except OSError:
            raise FileDenied(404, "文件不存在")

    def root(self, real, cwd):
        line = _lineage(real)
        try:
            c = os.path.realpath(self.abspath(cwd)) if cwd else None
        except FileDenied:
            c = None
        ci = _ident(c) if c else None
        if ci is not None and ci not in self.broad and ci in line:
            return c
        parent = os.path.dirname(real)
        return real if parent == real or _ident(parent) in self.broad else parent


def _fd_path(fd):
    try:
        return os.readlink("/proc/self/fd/%d" % fd)
    except OSError:
        pass
    try:
        import fcntl
        raw = fcntl.fcntl(fd, fcntl.F_GETPATH, bytes(1024))
        return os.fsdecode(raw.split(bytes(1))[0]) or None
    except (AttributeError, ImportError, OSError, ValueError):
        return None


def _sig(st):
    return [st.st_size, st.st_mtime_ns, st.st_dev, st.st_ino]


def op_file_stat(p):
    paths = p.get("paths")
    if not isinstance(paths, list) or len(paths) > 200:
        raise OpError("paths 必须是至多 200 个路径的数组")
    cwd = p.get("cwd") if isinstance(p.get("cwd"), str) else None
    ctx = FileCtx()
    out = []
    for x in paths:
        r = {"path": x if isinstance(x, str) else None, "exists": False}
        out.append(r)
        try:
            ab, real, st = ctx.resolve(x, cwd)
            r["abs"] = ab
            if stat.S_ISDIR(st.st_mode):
                r.update(exists=True, real=real, type="dir", mtime=st.st_mtime)
            elif not stat.S_ISREG(st.st_mode):
                raise FileDenied(403, "不预览设备/管道等特殊文件")
            else:
                r.update(exists=True, real=real, type="file", size=st.st_size, mtime=st.st_mtime, sig=_sig(st),
                         root=ctx.root(real, cwd), readable=os.access(real, os.R_OK))
        except FileDenied as e:
            r["reason"] = str(e)
    return {"home": ctx.home, "results": out}


def op_file_read(p):
    """策略拒绝 / 不存在 / 过大 → {status, reason}（不当作 agent 错误）"""
    import base64
    ctx = FileCtx()
    try:
        _ab, real, st = ctx.resolve(p.get("path"))
        root = ctx.abspath(p.get("root"))
        ctx.check(root)
        ri = _ident(root)
        if ri is None or ri not in _lineage(real) or (ri in ctx.broad and ri != _ident(real)):
            raise FileDenied(403, "该文件不在此预览地址的授权目录内")
        if not stat.S_ISREG(st.st_mode):
            raise FileDenied(404 if stat.S_ISDIR(st.st_mode) else 403, "不是普通文件")
        mx, off, n = p.get("max_size"), p.get("offset", 0), p.get("length", FILE_CHUNK)
        if not all(isinstance(v, int) and not isinstance(v, bool) and v >= 0 for v in (mx, off, n)):
            raise FileDenied(400, "参数不合法")
        if st.st_size > mx:
            raise FileDenied(413, "文件过大")
        try:
            fd = os.open(real, os.O_RDONLY | O_NOFOLLOW | O_NONBLOCK)
        except OSError as e:
            raise FileDenied(403 if e.errno in (1, 13) else 404, "没有读取权限" if e.errno in (1, 13) else "无法打开文件")
        try:
            fst = os.fstat(fd)
            if not stat.S_ISREG(fst.st_mode) or (fst.st_dev, fst.st_ino) != (st.st_dev, st.st_ino):
                raise FileDenied(409, "文件已变化，请重试")
            now = _fd_path(fd)
            if now is not None:
                ctx.check(now)
                if ri not in _lineage(now):
                    raise FileDenied(403, "该文件不在此预览地址的授权目录内")
            res = {"real": real, "size": fst.st_size, "mtime": fst.st_mtime, "sig": _sig(fst)}
            if p.get("sig") == res["sig"]:
                res["same"] = True
                return res
            os.lseek(fd, off, os.SEEK_SET)
            left, parts = min(n, FILE_CHUNK), []
            while left > 0:
                b = os.read(fd, min(left, 1 << 20))
                if not b:
                    break
                parts.append(b)
                left -= len(b)
            res.update(offset=off, data=base64.b64encode(b"".join(parts)).decode("ascii"))
            return res
        finally:
            os.close(fd)
    except FileDenied as e:
        return {"status": e.status, "reason": str(e)}


OPS = {
    "hello": op_hello, "ping": lambda p: {}, "list": op_list, "start": op_start, "paste": op_paste,
    "keys": op_keys, "capture": op_capture, "watch": op_watch, "kill": op_kill,
    "stop_keeper": op_stop_keeper, "blob": op_blob, "file_stat": op_file_stat, "file_read": op_file_read,
    "codex_watch": op_codex_watch, "codex_ctl": op_codex_ctl,
}


# 慢操作（blob：读 NFS 上的大行 + 回传可能数 MB 的 base64）放到独立线程，信号量限制并发；
# 主循环继续处理 ping/keys/capture…。响应仍经 emit（同一把输出锁，保证每行完整写出）。
ASYNC_OPS = frozenset(("blob", "codex_ctl")) | FILE_OPS
_async_sem = threading.BoundedSemaphore(MAX_BLOB_WORKERS)
_file_sem = threading.BoundedSemaphore(MAX_BLOB_WORKERS)   # 文件预览/下载另用一组，不挤占图片
_async_lock = threading.Lock()
_async_pending = [0]


def respond(rid, fn, req):
    try:
        res = fn(req)
        emit({"id": rid, "ok": True, "result": res})
    except OpError as e:
        resp = {"id": rid, "ok": False, "error": str(e)}
        if getattr(e, "code", None):
            resp["code"] = e.code
        emit(resp)
    except Exception as e:  # 兜底：任何异常都要回响应
        emit({"id": rid, "ok": False, "error": "agent 内部错误：%r" % (e,)})


def _run_async(rid, fn, req):
    op = req.get("op")
    sem = _file_sem if op in FILE_OPS else (_codex_ctl_sem if op == "codex_ctl" else _async_sem)
    try:
        with sem:
            respond(rid, fn, req)
    finally:
        with _async_lock:
            _async_pending[0] -= 1


def handle(line):
    try:
        req = json.loads(line.decode("utf-8", "replace"))
    except ValueError:
        emit({"ev": "error", "error": "无法解析的请求"})
        return
    if not isinstance(req, dict):
        emit({"ev": "error", "error": "请求必须是 JSON 对象"})
        return
    rid = req.get("id")
    if isinstance(rid, bool) or not isinstance(rid, int):
        emit({"ev": "error", "error": "请求缺少整数 id"})
        return
    fn = OPS.get(req.get("op"))
    if fn is None:
        emit({"id": rid, "ok": False, "error": "未知操作：%s" % (str(req.get("op"))[:40],)})
        return
    if req.get("op") in ASYNC_OPS:
        with _async_lock:
            if _async_pending[0] >= MAX_BLOB_QUEUE:
                emit({"id": rid, "ok": False, "error": "图片请求过多，请稍后重试", "code": "busy"})
                return
            _async_pending[0] += 1
        t = threading.Thread(target=_run_async, args=(rid, fn, req), name="ccr-async")
        t.daemon = True
        try:
            t.start()
        except RuntimeError:
            with _async_lock:
                _async_pending[0] -= 1
            emit({"id": rid, "ok": False, "error": "agent 忙，请稍后重试", "code": "busy"})
        return
    respond(rid, fn, req)


WATCHER = None


def main():
    global WATCHER, CODEX
    WATCHER = Watcher()
    CODEX = CodexWatcher()
    fd = sys.stdin.fileno()
    buf = b""
    last = time.time()
    try:
        while True:
            left = IDLE_EXIT - (time.time() - last)
            if left <= 0:
                break
            r, _, _ = select.select([fd], [], [], min(left, 5.0))
            if not r:
                continue
            chunk = os.read(fd, 1024 * 1024)
            if not chunk:
                break
            buf += chunk
            while True:
                nl = buf.find(b"\n")
                if nl < 0:
                    break
                line, buf = buf[:nl], buf[nl + 1:]
                if line.strip():
                    last = time.time()
                    handle(line)
            if len(buf) > MAX_LINE:
                emit({"ev": "error", "error": "请求过长"})
                buf = b""
    except KeyboardInterrupt:
        pass
    finally:
        WATCHER.stop()
        CODEX.stop()


if __name__ == "__main__":
    main()
