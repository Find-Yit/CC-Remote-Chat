"""Codex 任务（codexd）汇总（纯数据、无 I/O；由 ccr.session 在 s.lock 下调用。SPEC §17）。

数据来源（都是 codexd 自己写的文件，经 node agent 只读转发，见 node_agent.CodexWatcher）：
- `<CODEXD_HOME>/registry.jsonl`（agent 用它把「任务提示」解析成任务目录）；
- 任务的 `run/feed.jsonl`（逐条记录，`{"v","ts","seq","task","round","turn_id","thread_id","actor","kind","text","extra"}`）
  与 `run/state.json`（驱动原子写的当前状态）。

本模块负责：
1. 从 Claude 的 transcript（主会话 + 子代理）里 Bash tool_use 的 `input.command` 解析 `codexctl <子命令> <任务>`
   （§17.2 第 2 条：跟踪 `cd`、去掉 `VAR=… setsid nohup timeout N` 等前缀、heredoc 正文不算、带变量的放弃），
   得到「任务提示」{task, cwd}（交给 agent 结合登记表解析）和锚点（哪条 tool_use 操作过这个任务）；
2. 每个任务缓存记录（最多 5000 条 / 8 MB）、按 §17.4 的固定字段名生成摘要；
3. codexctl 操作参数校验与结果映射（纯函数）。
"""
from __future__ import annotations

import collections
import hashlib
import json
import re
import shlex
import time
from typing import Dict, List, Optional, Tuple

from .subagents import iso_ts

MAX_TASKS = 50                    # 每个会话最多 50 个任务（最近更新的优先）
MAX_RECORDS = 5000                # 每个任务最多缓存的记录
MAX_BYTES = 8 * 1024 * 1024       # 每个任务缓存记录的（序列化）字节上限
MAX_DETAIL = 2000                 # GET 一次最多返回的记录数
MAX_HINTS = 200                   # 交给 agent 的任务提示上限
MAX_ANCHORS = 20                  # 每条提示最多记住的锚点
MAX_CMD = 100000                  # 只解析这么长的 Bash 命令
MAX_IDS = 20                      # 该 app 会话记住的 claude session id 个数（§17.2 第 1 条）
STALE_AFTER = 120.0               # 心跳早于 120 秒前、且本机这么久没收到它的新数据 → 可能失联
PUSH_TAIL = 50                    # 首次加载 / 从头重读的那一批：SSE 只推最后这么多条（前面的前端按需 GET）
MAX_HIDDEN = 200                  # 每个会话记住的「从托盘列表移除」的任务个数（§17.4 codex_hidden）
RUN_STATES = ("starting", "running", "waiting_job")
# waiting_approval：通用版 codexd 的 Codex 在等用户审批（§17.8）
ACTIVE = ("starting", "running", "waiting_answer", "waiting_job", "waiting_approval")
ENDED = ("done", "failed", "stopped", "blocked", "lost")
CTL_ACTIONS = ("steer", "queue", "interrupt", "answer", "approve")
MSG_MAX = 20000
KEY_RE = re.compile(r"^[0-9a-f]{12}\Z")
QID_RE = re.compile(r"^[Qq]?([0-9]{1,6})\Z")
AID_RE = re.compile(r"^A[0-9]{1,6}\Z")
DECISION_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_]{0,39}\Z")
MAX_APPROVALS = 200               # 每个任务记住的审批请求 / 决定条数
# transcript 里认作「操作过这个任务」的 codexctl 子命令（§17.2）；ps / wait / help / watch / feeds 不带任务
HINT_SUBCMDS = ("start", "resume", "handoff", "steer", "queue", "answer", "interrupt", "stop", "rework", "show")
_VALUE_OPTS = frozenset(("--model", "--effort", "--profile", "--prompt", "--workdir", "--by", "--defect-ids",
                         "--reason", "--since", "--last", "--interval", "--timeout"))
_ASSIGN_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")
_SHELLS = ("bash", "sh", "zsh", "dash", "ksh")
_KEYWORDS = ("then", "do", "else", "elif", "if", "while", "until", "!", "{", "}", "time")
_SIMPLE_WRAPPERS = ("setsid", "nohup", "exec", "command", "builtin", "nice", "stdbuf", "ionice", "caffeinate")


def task_key(task_dir: str) -> str:
    return hashlib.sha1(task_dir.encode("utf-8", "replace")).hexdigest()[:12]


def _jlen(o) -> int:
    try:
        return len(json.dumps(o, ensure_ascii=False, separators=(",", ":")))
    except (TypeError, ValueError):
        return 0


def _str(v, n=None) -> Optional[str]:
    if not isinstance(v, str):
        return None
    return v[:n] if n is not None else v


def _num(v) -> Optional[float]:
    if isinstance(v, bool) or not isinstance(v, (int, float)):
        return None
    return v


# ============================================================================ Bash 命令解析（§17.2 第 2 条）
class _Word:
    __slots__ = ("text", "var", "quoted")

    def __init__(self):
        self.text: List[str] = []
        self.var = False       # 含变量 / 命令替换（无法静态解析）
        self.quoted = False

    @property
    def value(self) -> str:
        return "".join(self.text)


def _skip_paren(s: str, i: int) -> int:
    """s[i] == "(" → 匹配的 ")" 之后的位置（粗略：不管引号）。"""
    depth = 0
    n = len(s)
    while i < n:
        c = s[i]
        if c == "(":
            depth += 1
        elif c == ")":
            depth -= 1
            if depth == 0:
                return i + 1
        i += 1
    return n


def tokenize(s: str) -> List[List[_Word]]:
    """shell 命令 → 简单命令列表（每个是词列表）。引号感知；在 ; & && || | ( ) 换行 处断开；
    重定向的目标丢掉；heredoc 正文（<<WORD … WORD）跳过；# 注释跳过。"""
    cmds: List[List[_Word]] = []
    words: List[_Word] = []
    cur: Optional[_Word] = None
    skip_next = [False]
    heredocs: List[Tuple[str, bool]] = []
    n = len(s)
    i = 0

    def end_word():
        nonlocal cur
        if cur is not None:
            if skip_next[0]:
                skip_next[0] = False
            else:
                words.append(cur)
            cur = None

    def end_cmd():
        nonlocal words
        end_word()
        skip_next[0] = False
        if words:
            cmds.append(words)
        words = []

    def word() -> _Word:
        nonlocal cur
        if cur is None:
            cur = _Word()
        return cur

    while i < n:
        c = s[i]
        if c == "\\":
            if i + 1 < n and s[i + 1] == "\n":
                i += 2
                continue
            w = word()
            if i + 1 < n:
                w.text.append(s[i + 1])
            i += 2
            continue
        if c == "'":
            w = word()
            w.quoted = True
            j = s.find("'", i + 1)
            j = n if j < 0 else j
            w.text.append(s[i + 1:j])
            i = j + 1
            continue
        if c == '"':
            w = word()
            w.quoted = True
            i += 1
            while i < n and s[i] != '"':
                ch = s[i]
                if ch == "\\" and i + 1 < n and s[i + 1] in '"\\$`\n':
                    if s[i + 1] != "\n":
                        w.text.append(s[i + 1])
                    i += 2
                    continue
                if ch == "$" or ch == "`":
                    if ch == "$" and not w.text and s.startswith("$HOME", i) and not (
                            i + 5 < n and (s[i + 5].isalnum() or s[i + 5] == "_")):
                        w.text.append("~")
                        i += 5
                        continue
                    if ch == "$" and not w.text and s.startswith("${HOME}", i):
                        w.text.append("~")
                        i += 7
                        continue
                    w.var = True
                w.text.append(ch)
                i += 1
            i += 1
            continue
        if c == "$":
            w = word()
            if not w.text and s.startswith("${HOME}", i):
                w.text.append("~")
                i += 7
                continue
            if not w.text and s.startswith("$HOME", i) and not (i + 5 < n and (s[i + 5].isalnum() or s[i + 5] == "_")):
                w.text.append("~")
                i += 5
                continue
            w.var = True
            if i + 1 < n and s[i + 1] == "(":
                j = _skip_paren(s, i + 1)
                w.text.append(s[i:j])
                i = j
                continue
            w.text.append("$")
            i += 1
            continue
        if c == "`":
            w = word()
            w.var = True
            j = s.find("`", i + 1)
            j = n if j < 0 else j
            i = j + 1
            continue
        if c == "#" and cur is None:
            j = s.find("\n", i)
            i = n if j < 0 else j
            continue
        if c == "\n":
            end_cmd()
            i += 1
            while heredocs:   # 跳过 heredoc 正文（直到单独一行的结束词）
                delim, dash = heredocs.pop(0)
                while i < n:
                    j = s.find("\n", i)
                    line = s[i:] if j < 0 else s[i:j]
                    i = n if j < 0 else j + 1
                    if (line.lstrip("\t") if dash else line).strip() == delim:
                        break
            continue
        if c in " \t\r":
            end_word()
            i += 1
            continue
        if c in "<>" or (c == "&" and i + 1 < n and s[i + 1] == ">"):
            # 重定向：前面紧挨着的纯数字是 fd（2>…），丢掉；目标词丢掉
            if cur is not None and not cur.quoted and cur.value.isdigit():
                cur = None
            else:
                end_word()
            if s.startswith("<<<", i):
                i += 3
                skip_next[0] = True
                continue
            if s.startswith("<<", i):
                i += 2
                dash = i < n and s[i] == "-"
                if dash:
                    i += 1
                while i < n and s[i] in " \t":
                    i += 1
                m = re.match(r"'([^'\n]*)'|\"([^\"\n]*)\"|\\?([A-Za-z0-9_.\-]+)", s[i:])
                if m:
                    delim = m.group(1) if m.group(1) is not None else (
                        m.group(2) if m.group(2) is not None else m.group(3))
                    heredocs.append((delim, dash))
                    i += m.end()
                continue
            j = i + 1
            while j < n and s[j] in "<>&|":
                j += 1
            # >&2、2>&1、<&- 这类：目标是 fd，直接吃掉
            if s[j - 1] == "&" and j < n and (s[j].isdigit() or s[j] == "-"):
                while j < n and (s[j].isdigit() or s[j] == "-"):
                    j += 1
                i = j
                continue
            i = j
            skip_next[0] = True
            continue
        if c in ";&|()":
            end_cmd()
            j = i + 1
            while j < n and s[j] in ";&|":
                j += 1
            i = j
            continue
        word().text.append(c)
        i += 1
    end_cmd()
    return cmds


def _basename(p: str) -> str:
    return p.rstrip("/").rsplit("/", 1)[-1] if p else ""


def _join(cur: Optional[str], arg: str) -> Optional[str]:
    """cd 的目标 → 新的当前目录（字符串拼接，不规范化：~ 由 agent 展开后再规范化）。"""
    if arg.startswith("/") or arg == "~" or arg.startswith("~/"):
        return arg
    if arg.startswith("~"):
        return None
    if not cur:
        return None
    return cur.rstrip("/") + "/" + arg if cur != "/" else "/" + arg


def _strip_prefix(ws: List[_Word]) -> List[_Word]:
    """去掉 VAR=val、setsid / nohup / env / timeout N / exec 等前缀与 if/then/do 等关键字。"""
    i = 0
    n = len(ws)
    while i < n:
        v = ws[i].value
        if not ws[i].quoted and v in _KEYWORDS:
            i += 1
            continue
        if _ASSIGN_RE.match(v):
            i += 1
            continue
        name = _basename(v)
        if name in _SIMPLE_WRAPPERS:
            i += 1
            while i < n and ws[i].value.startswith("-"):
                if name == "nice" and ws[i].value == "-n":
                    i += 1
                i += 1
            continue
        if name == "env":
            i += 1
            while i < n:
                x = ws[i].value
                if x in ("-u", "--unset", "-C", "--chdir", "-S"):
                    i += 2
                elif x.startswith("-") or _ASSIGN_RE.match(x):
                    i += 1
                else:
                    break
            continue
        if name == "timeout":
            i += 1
            while i < n and ws[i].value.startswith("-"):
                if ws[i].value in ("-s", "-k", "--signal", "--kill-after"):
                    i += 1
                i += 1
            i += 1   # 时长
            continue
        break
    return ws[i:]


def _codexctl_hint(args: List[_Word], cwd: Optional[str]) -> Optional[dict]:
    sub = None
    i = 0
    while i < len(args):
        v = args[i].value
        i += 1
        if v.startswith("-"):
            continue
        sub = v
        break
    if sub not in HINT_SUBCMDS or args[i - 1].var:
        return None
    task = None
    while i < len(args):
        w = args[i]
        v = w.value
        if v.startswith("--") and "=" in v:
            i += 1
        elif v in _VALUE_OPTS:
            i += 2
        elif v.startswith("-") and v != "-":
            i += 1
        else:
            task = w
            break
    if task is None or task.var:
        return None
    t = task.value.strip()
    if not t or len(t) > 1024 or "\n" in t or "\x00" in t:
        return None
    absolute = t.startswith("/") or t == "~" or t.startswith("~/")
    c = None if absolute else cwd
    if c is not None and (len(c) > 4096 or "\n" in c or "\x00" in c):
        c = None
    return {"task": t, "cwd": c, "action": sub}


def _process(cmds: List[List[_Word]], cwd: Optional[str], out: List[dict], depth: int) -> Optional[str]:
    cur = cwd
    for words in cmds:
        ws = _strip_prefix(words)
        while ws:
            prog = ws[0]
            if prog.var:
                break
            name = _basename(prog.value)
            if name in ("cd", "pushd"):
                args = [w for w in ws[1:] if not (w.value.startswith("-") and w.value != "-")]
                if not args:
                    cur = "~"
                elif args[0].var or args[0].value == "-":
                    cur = None
                else:
                    cur = _join(cur, args[0].value)
                break
            if name == "popd":
                cur = None
                break
            if name in _SHELLS:
                j = 1
                has_c = False
                while j < len(ws) and ws[j].value.startswith("-") and len(ws[j].value) > 1:
                    if not ws[j].value.startswith("--") and "c" in ws[j].value[1:]:
                        has_c = True
                    j += 1
                if has_c:
                    if j < len(ws) and depth < 3:
                        _process(tokenize(ws[j].value), cur, out, depth + 1)
                    break
                ws = ws[j:]    # bash <脚本> 参数…：按脚本名继续
                continue
            if name.startswith("python"):
                j = 1
                while j < len(ws) and ws[j].value.startswith("-"):
                    j += 1
                if j < len(ws) and _basename(ws[j].value) == "codexctl.py":
                    ws = ws[j:]
                    continue
                break
            if name in ("codexctl", "codexctl.py"):
                h = _codexctl_hint(ws[1:], cur)
                if h is not None:
                    out.append(h)
            break
    return cur


def extract_hints(command, cwd: Optional[str] = None) -> List[dict]:
    """Bash 命令 → [{task, cwd, action}]（§17.2 第 2 条）。task 是 <任务> 原文（$HOME 换成 ~，~ 留给 agent 展开）；
    cwd = 解析相对路径用的目录（条目的 cwd + 命令里前面的 cd；绝对路径 / ~ 开头的任务为 None）。"""
    if not isinstance(command, str) or "codexctl" not in command or len(command) > MAX_CMD:
        return []
    if cwd is not None and (not isinstance(cwd, str) or not cwd.startswith(("/", "~"))):
        cwd = None
    out: List[dict] = []
    try:
        _process(tokenize(command), cwd, out, 0)
    except (RecursionError, ValueError, IndexError):
        return []
    seen = set()
    res = []
    for h in out:
        k = (h["task"], h["cwd"], h["action"])
        if k not in seen:
            seen.add(k)
            res.append(h)
    return res[:20]


# ============================================================================ codexctl 操作（纯函数）
def validate_ctl(body) -> Tuple[str, Optional[str], Optional[str]]:
    """POST …/codex/<key>/ctl 的 body → (action, text|None, qid|None)；不合法抛 ValueError（400）。
    approve 的 aid / decision 另由 validate_approve 取（这里对 approve 返回 (approve, None, None)）。"""
    if not isinstance(body, dict):
        raise ValueError("请求体必须是 JSON 对象")
    action = body.get("action")
    if action not in CTL_ACTIONS:
        raise ValueError("action 必须是 steer / queue / interrupt / answer / approve")
    if action == "approve":
        validate_approve(body)
        return action, None, None
    text = body.get("text")
    if text is not None and not isinstance(text, str):
        raise ValueError("text 必须是字符串")
    if text is not None and ("\x00" in text or len(text) > MSG_MAX):
        raise ValueError("消息太长（最多 %d 字符）或含非法字符" % MSG_MAX)
    if text is not None and not text.strip():
        text = None
    if action in ("steer", "queue", "answer") and not text:
        raise ValueError("消息不能为空")
    qid = None
    if action == "answer":
        m = QID_RE.match(body.get("qid") if isinstance(body.get("qid"), str) else "")
        if not m:
            raise ValueError("qid 不合法（应为 Q<n>）")
        qid = "Q%d" % int(m.group(1))
    return action, text, qid


def validate_approve(body) -> Tuple[str, str]:
    """approve 的 body → (aid, decision)：aid = A<n>，decision 是一个单词（是否在该请求允许的 decisions 里由调用方核对）。"""
    aid = body.get("aid") if isinstance(body, dict) else None
    decision = body.get("decision") if isinstance(body, dict) else None
    if not isinstance(aid, str) or not AID_RE.match(aid):
        raise ValueError("aid 不合法（应为 A<n>）")
    if not isinstance(decision, str) or not DECISION_RE.match(decision):
        raise ValueError("decision 不合法")
    return aid, decision


def _first_line(s) -> str:
    for line in (s or "").splitlines():
        if line.strip():
            return line.strip()
    return ""


def ctl_outcome(res, action: str, qid: Optional[str], aid: Optional[str] = None) -> Tuple[int, dict]:
    """agent 的 codex_ctl 结果 → (HTTP 状态, body)。§17.4：200 {ok,message,warning}；409 已回答 / 已决定；503；500。"""
    if not isinstance(res, dict):
        return 500, {"error": "codexctl 没有返回结果"}
    if "status" in res and "rc" not in res:
        st = res.get("status")
        st = st if isinstance(st, int) and 400 <= st <= 599 else 500
        return st, {"error": (_str(res.get("reason"), 500) or "操作被拒绝")}
    rc = res.get("rc")
    out = _str(res.get("stdout")) or ""
    err = _str(res.get("stderr")) or ""
    if rc == 0:
        lines = [x.strip() for x in out.splitlines() if x.strip()]
        warn = next((x for x in lines if "注意" in x), None)
        msg = next((x for x in lines if x != warn), None) or "已发送"
        return 200, {"ok": True, "message": msg[:500], "warning": warn[:500] if warn else None}
    if rc == 3:
        if action == "answer" and qid:
            return 409, {"error": "%s 已经回答过" % qid}
        if action == "approve" and aid:
            return 409, {"error": "%s 已经决定过或已失效" % aid}
        return 409, {"error": (_first_line(err) or "codexctl 拒绝了这个操作")[:500]}
    return 500, {"error": (_first_line(err) or _first_line(out) or "codexctl 失败（退出码 %s）" % rc)[:500]}


# ============================================================================ 审批请求（通用版 codexd，§17.8）
_EMPTY_APPROVAL = {"aid": None, "method": None, "text": None, "command": None, "cwd": None, "reason": None, "changes": [],
                   "diff": None, "permissions": None, "message": None, "decisions": [], "thread_id": None,
                   "from_subagent": None, "asked_at": None}


def _approval_of(r: dict, ex: dict, t: Optional[float]) -> dict:
    """feed 里的 approval 记录 → 摘要里 pending_approvals 的一项（字段固定，取不到为 null / []）。"""
    ch = ex.get("changes")
    changes = [{"path": c["path"][:1000], "kind": _str(c.get("kind"), 40)} for c in ch
               if isinstance(c, dict) and isinstance(c.get("path"), str)][:200] if isinstance(ch, list) else []
    dec = ex.get("decisions")
    decisions = [d[:40] for d in dec if isinstance(d, str) and DECISION_RE.match(d[:40])][:10] if isinstance(dec, list) else []
    perms = ex.get("permissions")
    if perms is not None and not isinstance(perms, (dict, list, str)):
        perms = None
    fs = ex.get("from_subagent")
    return {
        "aid": ex["aid"][:10], "method": _str(ex.get("method"), 200), "text": _str(r.get("text"), 4000),
        "command": _str(ex.get("command"), 20000), "cwd": _str(ex.get("cwd"), 4096), "reason": _str(ex.get("reason"), 4000),
        "changes": changes, "diff": _str(ex.get("diff"), 20000), "permissions": perms,
        "message": _str(ex.get("message"), 4000), "decisions": decisions,
        "thread_id": _str(ex.get("thread_id"), 200) or _str(r.get("thread_id"), 200),
        # 通用版 codexd 只在子代理的请求上写 from_subagent=true（主线程的不写）：actor 是 codex 时没写就是 false
        "from_subagent": fs if isinstance(fs, bool) else {"codex_subagent": True, "codex": False}.get(r.get("actor")),
        "asked_at": t,
    }


def _policy_str(v) -> Optional[str]:
    """沙箱 / 审批策略 / 审批者：字符串原样（≤100 字符）；对象（如细粒度审批策略 {"granular": {…}}，
    或驱动存成紧凑 JSON 字符串的同一个对象）取第一个键名；沙箱对象 {"type": …} 取 type；其它 null。"""
    if isinstance(v, str):
        t = v.strip()
        if t.startswith("{"):
            try:
                v = json.loads(t)
            except ValueError:
                return t[:100] or None
        else:
            return t[:100] or None
    if isinstance(v, dict) and v:
        if isinstance(v.get("type"), str) and v["type"]:
            return v["type"][:100]
        k = next(iter(v))
        return str(k)[:100] if isinstance(k, str) and k else None
    return None


def policy_fields(st: dict) -> dict:
    """state.json → 摘要里的沙箱 / 审批策略 / 审查者（§17.8，键名与通用版 codexd 一致）：
    effective_sandbox / effective_approval_policy / effective_approvals_reviewer = 驱动从 thread/start、thread/resume 响应里记下的
    **实际生效值**（面板头部 chip 只看这三项）；effective_network_access = bool；
    sandbox / approval_policy / approvals_reviewer = 用户启动时**显式指定**的值（没指定 = 沿用 Codex 配置 → null）。
    原版 codexd 都没有 → 全是 null。"""
    out = {}
    for k in ("sandbox", "approval_policy", "approvals_reviewer"):
        out["effective_" + k] = _policy_str(st.get("effective_" + k))
    na = st.get("effective_network_access")
    out["effective_network_access"] = na if isinstance(na, bool) else None
    for k in ("sandbox", "approval_policy", "approvals_reviewer"):
        out[k] = _policy_str(st.get(k))
    return out


_SHELL_RE = re.compile(r"^\s*(?:/(?:usr/)?(?:local/)?bin/)?(?:bash|sh|zsh|dash)\s+-[a-zA-Z]*c\s+")   # 同 codexdata.js 的 SHELL_RE


def strip_shell(cmd: str) -> str:
    """去掉 `bash -lc '…'` 外壳（Codex 的命令几乎都包一层；与前端 codexdata.stripShell 一致），去不掉就原样返回。"""
    m = _SHELL_RE.match(cmd)
    if not m:
        return cmd
    try:
        parts = shlex.split(cmd[m.end():])
    except ValueError:
        return cmd
    return parts[0] if len(parts) == 1 else cmd


def approval_line(a: dict) -> str:
    """审批请求的一行说明（通知正文 / 日志）：命令（去掉 bash -lc 外壳）/ 改动的文件 / MCP 消息 / 原始摘要。"""
    if a.get("command"):
        return "执行 " + " ".join(strip_shell(str(a["command"])).split())
    ch = a.get("changes") or []
    if ch:
        names = [str(c.get("path") or "").rsplit("/", 1)[-1] for c in ch[:3]]
        return "改动 " + "、".join(names) + (" 等 %d 个文件" % len(ch) if len(ch) > 3 else "")
    if a.get("message"):
        return " ".join(str(a["message"]).split())
    return " ".join(str(a.get("text") or a.get("method") or a.get("aid") or "").split())


# ============================================================================ 单个任务
class Task:
    def __init__(self, task_dir: str, gen: int):
        self.task_dir = task_dir
        self.key = task_key(task_dir)
        self.gen = gen
        self.task_id: Optional[str] = None
        self.state: Optional[dict] = None
        self.records: List[dict] = []
        self.sizes: List[int] = []
        self.base = 0                 # 因缓存上限从前面丢掉的记录数
        self.nbytes = 0
        self.truncated_head = False
        self.matched: List[Tuple[str, Optional[str]]] = []
        self.by_session = False
        self.can_ctl = False
        self.last_seq: Optional[int] = None
        # 从 feed 推出的（state.json 缺失或比 feed 旧时的后备）
        self.f_status: Optional[Tuple[str, float]] = None
        self.f_tokens: Optional[Tuple[dict, float]] = None
        self.f_start: dict = {}
        self.f_round = None
        self.f_current: Optional[str] = None
        self.f_progress: Optional[str] = None
        self.f_done: Optional[dict] = None
        self.questions: Dict[str, dict] = {}
        self.answers: Dict[str, float] = {}
        # 审批（通用版 codexd，§17.8）：aid → 最新的同 aid 请求内容；aid → 决定 {decision, by, t}
        self.approvals: Dict[str, dict] = {}
        self.approval_done: Dict[str, dict] = {}
        self.first_t: Optional[float] = None
        self.last_t: Optional[float] = None
        self.seen_t = time.time()     # 本地最近一次收到这个任务的事件
        self.rx_t = time.time()       # 本地最近一次收到它的新记录 / state 变化（本机时钟，判失联用）
        self.tracking = True          # agent 还在跟它（连接关闭、会话被 kill、没再补发 codex_watch → False，数据冻结）

    @property
    def total(self) -> int:
        return self.base + len(self.records)

    def absorb(self, records) -> List[dict]:
        out = []
        for r in records if isinstance(records, list) else []:
            if not isinstance(r, dict):
                continue
            seq = r.get("seq")
            if isinstance(seq, int) and not isinstance(seq, bool):
                if self.last_seq is not None and seq <= self.last_seq:
                    continue
                self.last_seq = seq
            r = dict(r)
            t = iso_ts(r.get("ts"))
            r["t"] = t
            self._derive(r, t)
            size = _jlen(r)
            self.records.append(r)
            self.sizes.append(size)
            self.nbytes += size
            out.append(r)
        drop = 0
        while (len(self.records) - drop > MAX_RECORDS or self.nbytes > MAX_BYTES) and drop < len(self.records) - 1:
            self.nbytes -= self.sizes[drop]
            drop += 1
        if drop:
            del self.records[:drop]
            del self.sizes[:drop]
            self.base += drop
            self.truncated_head = True
        if out and len(out) > len(self.records):
            out = out[-len(self.records):]
        return out

    def _derive(self, r: dict, t: Optional[float]) -> None:
        if t is not None:
            self.first_t = t if self.first_t is None else min(self.first_t, t)
            self.last_t = t if self.last_t is None else max(self.last_t, t)
        kind, actor = r.get("kind"), r.get("actor")
        ex = r.get("extra") if isinstance(r.get("extra"), dict) else {}
        tt = t if t is not None else 0.0
        if isinstance(r.get("round"), int) and not isinstance(r.get("round"), bool) and r["round"] > 0:
            self.f_round = r["round"]
        if kind == "state_change" and isinstance(ex.get("to"), str):
            self.f_status = (ex["to"][:40], tt)
            if isinstance(ex.get("current"), str):
                self.f_current = ex["current"][:500]
        elif kind == "token_usage" and actor == "codex":
            tok = {k: ex.get(k) for k in ("total", "last", "context_window") if _num(ex.get(k)) is not None}
            if tok:
                self.f_tokens = (tok, tt)
        elif kind == "start" and actor == "driver":
            for k in ("model", "effort", "profile", "workdir"):
                if isinstance(ex.get(k), str):
                    self.f_start[k] = ex[k][:500]
        elif kind == "turn_start" and actor == "driver":
            for k in ("model", "effort"):
                if isinstance(ex.get(k), str):
                    self.f_start[k] = ex[k][:500]
        elif kind == "question" and isinstance(ex.get("qid"), str):
            q = ex["qid"][:20]
            self.questions[q] = {
                "qid": q,
                "question": _str(r.get("text"), 4000) or _str(ex.get("question"), 4000),
                "options": [x[:1000] for x in ex.get("options") if isinstance(x, str)][:20]
                if isinstance(ex.get("options"), list) else [],
                "recommend": _str(ex.get("recommend"), 1000),
                "why": _str(ex.get("why"), 4000),
                "impact": _str(ex.get("impact"), 4000),
                "blocking": ex.get("blocking") if isinstance(ex.get("blocking"), bool) else None,
                "from_subagent": ex.get("from_subagent") if isinstance(ex.get("from_subagent"), bool) else None,
                "asked_at": t,
                # 通用版 codexd：Codex 官方提问（item/tool/requestUserInput）是 "requestUserInput"；ask_commander 的没有（§17.8）
                "source": _str(ex.get("source"), 40),
            }
            while len(self.questions) > 200:
                self.questions.pop(next(iter(self.questions)))
        elif kind == "approval" and isinstance(ex.get("aid"), str) and AID_RE.match(ex["aid"][:10]):
            a = ex["aid"][:10]
            self.approvals.pop(a, None)
            self.approval_done.pop(a, None)   # 同一编号再次请求（编号在任务内唯一，正常不会发生）= 新请求
            self.approvals[a] = _approval_of(r, ex, t)
            while len(self.approvals) > MAX_APPROVALS:
                self.approvals.pop(next(iter(self.approvals)))
        elif kind == "approval_decision" and isinstance(ex.get("aid"), str):
            self.approval_done[ex["aid"][:10]] = {"decision": _str(ex.get("decision"), 40), "by": _str(ex.get("by"), 100),
                                                  "t": tt}
            while len(self.approval_done) > MAX_APPROVALS:
                self.approval_done.pop(next(iter(self.approval_done)))
        elif kind == "answer" and actor == "commander" and isinstance(ex.get("qid"), str):
            self.answers[ex["qid"][:20]] = tt
            while len(self.answers) > 200:
                self.answers.pop(next(iter(self.answers)))
        elif kind == "tool_call" and ex.get("name") == "report_progress" and isinstance(r.get("text"), str):
            self.f_progress = r["text"][:500]
        elif kind == "done":
            self.f_done = {"outcome": _str(ex.get("outcome"), 100), "summary": _str(r.get("text"), 4000),
                           "files_modified": [x[:500] for x in ex.get("files_modified") if isinstance(x, str)][:200]
                           if isinstance(ex.get("files_modified"), list) else []}

    # ------------------------------------------------------------ 摘要（§17.4，字段名固定）
    def _sv(self, k, n=4000):
        v = (self.state or {}).get(k)
        return v[:n] if isinstance(v, str) else (v if _num(v) is not None else None)

    def status(self) -> Optional[str]:
        st = self.state or {}
        s = st.get("status") if isinstance(st.get("status"), str) else None
        upd = iso_ts(st.get("updated_at"))
        if self.f_status is not None and (s is None or upd is None or self.f_status[1] > upd):
            return self.f_status[0]
        return s

    def stale(self, now: float) -> bool:
        """可能失联：还在跟、状态是进行中、heartbeat_at 早于 120 秒前，**且**本机也 120 秒没收到它任何新数据
        （后者用本机时钟，Mac 与服务器时钟有偏差时不会误报；心跳每次更新 state.json，本机都会收到）。"""
        if not self.tracking or self.status() not in ACTIVE:
            return False
        hb = iso_ts((self.state or {}).get("heartbeat_at"))
        return hb is not None and now - hb > STALE_AFTER and now - self.rx_t > STALE_AFTER

    def waiting(self, now: float) -> bool:
        """在等你（与前端口径一致）：未失联、未结束，且 status ∈ waiting_answer / waiting_approval 或有待答提问 / 待批审批。"""
        st = self.status()
        if st in ENDED or self.stale(now):
            return False
        return st in ("waiting_answer", "waiting_approval") or bool(self.pending()) or bool(self.pending_approvals())

    def approving(self, now: float) -> bool:
        """在等审批：未失联、未结束，且 status == waiting_approval 或有待批的审批请求。"""
        st = self.status()
        if st in ENDED or self.stale(now):
            return False
        return st == "waiting_approval" or bool(self.pending_approvals())

    def pending_approvals(self) -> List[dict]:
        """待批的审批请求（§17.8）：aid 来自 state.pending_approvals（state 没有这个字段 = 原版 codexd 或旧 state → 按 feed 推：
        有请求、还没有 approval_decision 的）。feed 里已有决定（用户批准 / 拒绝、驱动记的失效）的一律不算——审批编号在任务内唯一、
        决定不可更改，所以不必像提问那样比较时间（state.updated_at 只到秒，比时间反而会把刚批完的又算回待批）。任务已结束恒为 []。"""
        st = self.state or {}
        if self.status() in ENDED:
            return []
        pa = st.get("pending_approvals")
        if isinstance(pa, list) and self.state is not None:
            aids = [x[:10] for x in pa if isinstance(x, str)][:50]
            aids = [a for a in aids if a not in self.approval_done]
        else:
            aids = None
        if not aids and (aids is None or self.status() == "waiting_approval"):
            aids = [a for a in self.approvals if a not in self.approval_done]
        out = []
        for a in aids:
            d = self.approvals.get(a)
            out.append(dict(d, decisions=list(d["decisions"]), changes=[dict(c) for c in d["changes"]]) if d else
                       dict(_EMPTY_APPROVAL, aid=a, decisions=[], changes=[]))
        return out

    def attn_ids(self, now: float) -> List[str]:
        """要用户处理的东西的编号（A<n> 审批、Q<n> 提问）：只看还在跟、没失联、没结束的任务（提示音 / 系统通知用，§17.8）。"""
        if not self.tracking or not self.waiting(now):
            return []
        return [a["aid"] for a in self.pending_approvals()] + [q["qid"] for q in self.pending()]

    def pending(self) -> List[dict]:
        st = self.state or {}
        status = self.status()
        if status in ENDED:
            return []
        upd = iso_ts(st.get("updated_at"))
        pq = st.get("pending_questions")
        if isinstance(pq, list) and self.state is not None:
            qids = [x[:20] for x in pq if isinstance(x, str)][:50]
            # state 还没跟上：feed 里比 state 新的 commander answer 已经答了
            qids = [q for q in qids if not (q in self.answers and (upd is None or self.answers[q] > upd))]
        else:
            qids = None
        if not qids and (qids is None or status == "waiting_answer"):
            # 没有 state，或 status=waiting_answer 但 state 没给 qid：按 feed 推（问了还没答的）
            qids = [q for q in self.questions if q not in self.answers]
        out = []
        for q in qids:
            d = self.questions.get(q)
            out.append(dict(d) if d else {"qid": q, "question": None, "options": [], "recommend": None, "why": None,
                                          "impact": None, "blocking": None, "from_subagent": None, "asked_at": None,
                                          "source": None})
        return out

    def summary(self, anchors: List[dict], now: Optional[float] = None) -> dict:
        now = time.time() if now is None else now
        st = self.state or {}
        tokens = None
        stok = st.get("tokens") if isinstance(st.get("tokens"), dict) else None
        supd = iso_ts(st.get("updated_at"))
        if self.f_tokens is not None and (stok is None or supd is None or self.f_tokens[1] > supd):
            tokens = self.f_tokens[0]
        elif stok is not None:
            tokens = stok
        tokens = {k: _num((tokens or {}).get(k)) for k in ("total", "last", "context_window")} if tokens else None
        err = st.get("error") if isinstance(st.get("error"), dict) else None
        if err is not None:
            err = {"class": _str(err.get("class"), 200), "message": _str(err.get("message"), 4000),
                   "reset_at": err.get("reset_at") if isinstance(err.get("reset_at"), (str, int, float)) else None}
        wj = st.get("waiting_job") if isinstance(st.get("waiting_job"), dict) else None
        done = self.f_done or {}
        fm = st.get("files_modified")
        fm = [x[:500] for x in fm if isinstance(x, str)][:200] if isinstance(fm, list) else done.get("files_modified") or []
        sub = st.get("subthreads")
        rnd = st.get("round") if isinstance(st.get("round"), int) and not isinstance(st.get("round"), bool) else self.f_round

        def pick(k, n=4000):
            v = self._sv(k, n)
            return v if v is not None else self.f_start.get(k)

        def ts(k):
            return iso_ts(st.get(k))

        return {
            "key": self.key,
            "task_id": _str(st.get("task_id"), 200) or self.task_id,
            "task_dir": self.task_dir,
            "workdir": pick("workdir"),
            "status": self.status(),
            "stale": self.stale(now),
            "round": rnd,
            "turn_id": self._sv("turn_id", 200),
            "model": pick("model", 200),
            "effort": pick("effort", 50),
            "profile": pick("profile", 200),
            "current": self._sv("current") or self.f_current,
            "last_progress": self._sv("last_progress") or self.f_progress,
            "tokens": tokens,
            "error": err,
            "waiting_job": wj,
            "outcome": self._sv("outcome", 100) or done.get("outcome"),
            "summary": self._sv("summary") or done.get("summary"),
            "files_modified": fm,
            "pending_questions": self.pending(),
            "pending_approvals": self.pending_approvals(),
            # 实际生效的沙箱 / 审批策略 / 审批者（通用版 codexd 的 state.json，app-server 原样字符串，如 workspaceWrite /
            # on-request / auto_review；原版没有 → null，§17.8）
            **policy_fields(st),
            "started_at": ts("started_at") or self.first_t,
            "updated_at": ts("updated_at") or self.last_t,
            "last_event_at": ts("last_event_at") or self.last_t,
            "heartbeat_at": ts("heartbeat_at"),
            "subthreads": sub if isinstance(sub, int) and not isinstance(sub, bool) else None,
            "total": self.total,
            "base": self.base,
            "gen": self.gen,
            "truncated_head": self.truncated_head,
            "can_ctl": self.can_ctl,
            "tracking": self.tracking,
            "anchors": anchors,
            "last_seq": self.last_seq,
            "hidden": None,       # Tracker.summary 填（§17.4 codex_hidden）
        }

    def sort_key(self) -> float:
        return iso_ts((self.state or {}).get("updated_at")) or self.last_t or 0.0


# ============================================================================ 每个会话的汇总
class Tracker:
    def __init__(self):
        self.tasks: "collections.OrderedDict[str, Task]" = collections.OrderedDict()
        # 任务提示 (task, cwd) -> 锚点 {tool_use_id: {"tool_use_id","agent_id","action"}}（插入顺序 = 新近）
        self.hints: "collections.OrderedDict[Tuple[str, Optional[str]], collections.OrderedDict]" = \
            collections.OrderedDict()
        self._gen = 0
        # 用户在托盘里「从列表移除」的任务（只影响本程序的显示，§17.4）：key → {"seq": 移除时最后一条记录的 seq（feed 没有 seq 时 None）,
        # "total": 移除时的记录总数}；与 Task 对象无关（任务 reset / 暂时不再关联 / app 重启后都还在），随 sessions.json 持久化
        self.hidden: "collections.OrderedDict[str, dict]" = collections.OrderedDict()

    # ------------------------------------------------------------ 从托盘列表移除（只是本程序的显示）
    @staticmethod
    def _clean_hidden(v) -> Optional[dict]:
        if not isinstance(v, dict):
            return None
        seq, total = v.get("seq"), v.get("total")
        if seq is not None and not (isinstance(seq, int) and not isinstance(seq, bool) and 0 <= seq < 2 ** 53):
            return None
        if not (isinstance(total, int) and not isinstance(total, bool) and 0 <= total < 2 ** 53):
            return None
        return {"seq": seq, "total": total}

    def load_hidden(self, obj) -> None:
        """sessions.json 里的 codex_hidden → self.hidden（key 必须是合法 task key，值不合法的丢掉，最多 MAX_HIDDEN 条）。"""
        self.hidden = collections.OrderedDict()
        if not isinstance(obj, dict):
            return
        for k, v in obj.items():
            c = self._clean_hidden(v)
            if isinstance(k, str) and KEY_RE.match(k) and c is not None:
                self.hidden[k] = c
        while len(self.hidden) > MAX_HIDDEN:
            self.hidden.popitem(last=False)

    def dump_hidden(self) -> dict:
        return {k: dict(v) for k, v in self.hidden.items()}

    def set_hidden(self, key: str, on: bool) -> Tuple[str, Optional[dict]]:
        """用户点托盘行的 ×（on=True）/ 撤销（on=False）。返回 ("ok", 新的 hidden 值) / ("not_found", None) /
        ("active", None)（还在跑 / 等回答 / 可能失联的任务不让移除：× 只出现在已结束或不再跟踪的任务上，与前端 statusOf 口径一致）。
        记下移除时的 seq / total：之后有了新记录（seq 变大）、feed 被替换（seq 变了）或任务又跑起来，前端就让它重新出现。"""
        t = self.tasks.get(key)
        if not on:
            if t is None and key not in self.hidden:
                return "not_found", None
            self.hidden.pop(key, None)
            return "ok", None
        if t is None:
            return "not_found", None
        if t.tracking and t.status() not in ENDED:
            return "active", None
        h = {"seq": t.last_seq, "total": t.total}
        self.hidden.pop(key, None)
        self.hidden[key] = h
        while len(self.hidden) > MAX_HIDDEN:
            self.hidden.popitem(last=False)
        return "ok", dict(h)

    def _summ(self, t: "Task", now: Optional[float] = None) -> dict:
        d = t.summary(self.anchors(t), now)
        h = self.hidden.get(t.key)
        d["hidden"] = dict(h) if h is not None else None
        return d

    # ------------------------------------------------------------ 提示与锚点
    def absorb_entries(self, entries, agent_id: Optional[str] = None) -> Tuple[bool, set]:
        """transcript 条目（主会话 agent_id=None / 子代理）→ (提示列表是否变了, 锚点变了的任务 key)。
        只看 assistant 条目里 name == "Bash" 的 tool_use；锚点 tool_use_id = 该 tool_use 块的 id。"""
        hints_changed = False
        touched = set()
        for e in entries if isinstance(entries, list) else []:
            if not isinstance(e, dict) or e.get("type") != "assistant":
                continue
            msg = e.get("message") if isinstance(e.get("message"), dict) else {}
            content = msg.get("content")
            if not isinstance(content, list):
                continue
            cwd = e.get("cwd") if isinstance(e.get("cwd"), str) else None
            for b in content:
                if not (isinstance(b, dict) and b.get("type") == "tool_use" and b.get("name") == "Bash"
                        and isinstance(b.get("id"), str) and b["id"]):
                    continue
                inp = b.get("input") if isinstance(b.get("input"), dict) else {}
                for h in extract_hints(inp.get("command"), cwd):
                    k = (h["task"], h["cwd"])
                    anchors = self.hints.get(k)
                    if anchors is None:
                        anchors = self.hints[k] = collections.OrderedDict()
                        hints_changed = True
                    else:
                        self.hints.move_to_end(k)
                    tid = b["id"][:200]
                    a = {"tool_use_id": tid, "agent_id": agent_id, "action": h["action"]}
                    if anchors.get(tid) != a:
                        anchors[tid] = a
                        while len(anchors) > MAX_ANCHORS:
                            anchors.popitem(last=False)
                        touched.add(k)
            while len(self.hints) > MAX_HINTS:
                self.hints.popitem(last=False)
                hints_changed = True
        keys = {t.key for t in self.tasks.values() if any(tuple(m) in touched for m in t.matched)}
        return hints_changed, keys

    def hint_list(self) -> List[dict]:
        return [{"task": k[0], "cwd": k[1]} for k in self.hints]

    def anchors(self, t: Task) -> List[dict]:
        out = []
        seen = set()
        for m in t.matched:
            for a in (self.hints.get(tuple(m)) or {}).values():
                if a["tool_use_id"] not in seen:
                    seen.add(a["tool_use_id"])
                    out.append(dict(a))
        return out[-MAX_ANCHORS:]

    # ------------------------------------------------------------ agent 事件
    def apply_event(self, ev: dict):
        """node agent 的 codex 事件 → None（忽略）/ ("removed", key) / (Task, 新记录, 起始下标, reset, 被淘汰的 key)。"""
        td = ev.get("task_dir")
        if not isinstance(td, str) or not td.startswith("/") or len(td) > 4096:
            return None
        key = task_key(td)
        if ev.get("removed"):
            if self.tasks.pop(key, None) is None:
                return None
            return ("removed", key)
        reset = bool(ev.get("reset"))
        t = self.tasks.get(key)
        if t is None or reset:
            self._gen += 1
            nt = Task(td, self._gen)
            if t is not None and not isinstance(ev.get("state"), dict):
                nt.state = t.state
            self.tasks[key] = t = nt
        t.seen_t = time.time()
        t.tracking = True
        if reset or ev.get("records") or isinstance(ev.get("state"), dict):
            t.rx_t = t.seen_t
        if isinstance(ev.get("task_id"), str):
            t.task_id = ev["task_id"][:200]
        m = ev.get("matched")
        if isinstance(m, list):
            t.matched = [(x[0], x[1]) for x in m if isinstance(x, list) and len(x) == 2
                         and isinstance(x[0], str) and (x[1] is None or isinstance(x[1], str))][:20]
        if isinstance(ev.get("by_session"), bool):
            t.by_session = ev["by_session"]
        if isinstance(ev.get("can_ctl"), bool):
            t.can_ctl = ev["can_ctl"]
        if isinstance(ev.get("state"), dict):
            t.state = ev["state"]
        if ev.get("truncated_head") is True:
            t.truncated_head = True
        new = t.absorb(ev.get("records"))
        start = t.total - len(new)
        evicted = self._evict()
        return t, new, start, reset, evicted

    def _evict(self) -> List[str]:
        out = []
        while len(self.tasks) > MAX_TASKS:
            done = [(x.sort_key(), k) for k, x in self.tasks.items() if x.status() not in ACTIVE]
            victim = min(done)[1] if done else min((x.sort_key(), k) for k, x in self.tasks.items())[1]
            self.tasks.pop(victim, None)
            out.append(victim)
        return out

    # ------------------------------------------------------------ 查询
    def summary(self, key: str, now: Optional[float] = None) -> Optional[dict]:
        t = self.tasks.get(key)
        return self._summ(t, now) if t else None

    def summaries(self, now: Optional[float] = None) -> List[dict]:
        out = [self._summ(t, now) for t in self.tasks.values()]
        out.sort(key=lambda s: s.get("updated_at") or 0.0, reverse=True)
        return out

    def counts(self, now: Optional[float] = None) -> Optional[dict]:
        """会话 meta.codex：{"running", "waiting", "approvals", "attn"}；没有任务返回 None（meta 里是 null）。
        waiting = 在等你的任务数（未失联、未结束且 status ∈ waiting_answer / waiting_approval，或有待答提问 / 待批审批）；
        approvals = 待批的审批请求条数（§17.8）；running = 未失联、不在等你、status ∈ starting/running/waiting_job；
        attn = 最早的一件要你处理的事 {kind: "approval"|"question", task_id, text}（系统通知正文用），没有为 null。
        agent 已不再跟（tracking=false，数据冻结）的任务都不算（与前端 codexdata.codexCounts 一致）。"""
        if not self.tasks:
            return None
        now = time.time() if now is None else now
        running = waiting = approvals = 0
        first = None
        for t in self.tasks.values():
            if not t.tracking:
                continue
            if t.waiting(now):
                waiting += 1
                tid = _str((t.state or {}).get("task_id"), 200) or t.task_id
                for a in t.pending_approvals():
                    approvals += 1
                    c = (0, a.get("asked_at") or 0.0, {"kind": "approval", "task_id": tid,
                                                       "text": approval_line(a)[:200]})
                    first = c if first is None or c[:2] < first[:2] else first
                for q in t.pending():
                    c = (1, q.get("asked_at") or 0.0, {"kind": "question", "task_id": tid,
                                                       "text": (q.get("question") or q["qid"])[:200]})
                    first = c if first is None or c[:2] < first[:2] else first
            elif t.status() in RUN_STATES and not t.stale(now):
                running += 1
        return {"running": running, "waiting": waiting, "approvals": approvals, "attn": first[2] if first else None}

    def set_tracking(self, on: bool) -> List[str]:
        """agent 不再跟（连接关闭、会话被 kill）/ 又在跟了 → 变了的任务 key（调用方重发摘要）。"""
        out = []
        for k, t in self.tasks.items():
            if t.tracking != on:
                t.tracking = on
                if on:
                    t.rx_t = time.time()
                out.append(k)
        return out

    def push_tail(self, key: str, limit: int = PUSH_TAIL) -> Tuple[List[dict], int]:
        """首次加载 / reset 时推给前端的：缓存里最后 limit 条与其起始下标。"""
        t = self.tasks.get(key)
        if t is None:
            return [], 0
        entries = list(t.records[-limit:]) if limit > 0 else []
        return entries, t.total - len(entries)

    def stale_flags(self, now: Optional[float] = None) -> Dict[str, bool]:
        now = time.time() if now is None else now
        return {k: t.stale(now) for k, t in self.tasks.items()}

    def detail(self, key: str, start: int = 0, limit: int = MAX_DETAIL, now: Optional[float] = None) -> Optional[dict]:
        t = self.tasks.get(key)
        if t is None:
            return None
        start = max(int(start), t.base)
        i = start - t.base
        entries = t.records[i:i + limit]
        return {"summary": self._summ(t, now), "entries": list(entries), "start": start, "gen": t.gen,
                "more": i + len(entries) < len(t.records), "total": t.total, "base": t.base}
