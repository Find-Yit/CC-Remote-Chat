"""项目里久未活动的会话自动归档（docs/SPEC_V2_TUI.md §15.4）。

用户需求：「项目中，如果一个聊天已经存在了 30 天还在会话的项目中并且没有任何聊天，就自动归档到历史会话，不要出现在会话中。」

- 只看「项目」里的会话（meta.in_project=True）；「聊天」区的不动。
- 最近活动 = max(created_at, chat_at, touched_at)：
  - chat_at：transcript 主线（非 isSidechain）user / assistant / system 条目的 timestamp 最大值（node agent 转发的条目，
    重新附着时整份重发也不会把它变新——用的是条目自己的时间）；
  - touched_at：最近一次用户操作（经 agent 发键 / 粘贴 / 启动 claude，见 TOUCH_OPS，SessionManager._req 里的挂钩）。
  - **不用** meta.last_activity：重新附着（每次部署 / 重启 app）时 transcript 整份重发会把它刷成「现在」，
    常驻的会话就永远不会到期。
  两个字段随 sessions.json 的会话记录持久化（"activity"）。
- 到期（≥ auto_archive_days 天，config.json，默认 30，0 = 关闭）且此刻空闲才归档：不在回复、没有对话框 / 待审批 / 信任框、
  没有运行中的子代理、claude 输入框里没有文字 / 图片 / 排队消息、没有进行中的操作（op、操作锁、启动中、关闭中）。
- 归档 = SessionManager.remove(sid, closer=…)：与「删除会话」同一条路（侧栏移除、app/removed、迟到事件不复活），
  只是关闭方式换成**不发任何按键**（红线：按键只来自用户操作）——
  claude 还在运行 → 结束它的 tmux 会话（agent 的 kill = tmux kill-session，等同用户关掉终端窗口；本机与服务器都经 agent）；
  已退出 / 作业已结束 → 直接移走；连接断开且作业还在 / 本机 agent 断开 → 这次跳过（远端可能还在跑，下次再看）。
- 归档记录 <数据目录>/archived.json（0600）：claude 会话 id、运行位置、目录、标题、最后活动、归档时间。
  「历史会话」据此给对应条目标「已归档」，不在最近 N 条里的也补进列表（续接走原有流程）。
- 后端定时检查：启动 FIRST_DELAY（5 分钟）后第一次，之后每 INTERVAL（1 小时）一次；不在启动瞬间动手。
  每归档一个写一行日志（标题、运行位置、最后活动时间、原因）；一批结束后 bootstrap 的 auto_archive.last 带上这一批，
  前端据 app/removed 的 data.archived（在线时）或 bootstrap（之后打开时）提示一次。
"""
from __future__ import annotations

import datetime
import json
import logging
import os
import pathlib
import threading
import time
from typing import Callable, Optional

log = logging.getLogger("ccr.autoarchive")

DEFAULT_DAYS = 30
MIN_DAYS = 7
MAX_DAYS = 365
FIRST_DELAY = 300.0      # 启动后多久第一次检查（秒）
INTERVAL = 3600.0        # 之后每隔多久检查一次
INDEX_MAX = 500          # archived.json 最多记这么多条（最早的先丢）
HISTORY_EXTRA_MAX = 200  # 历史列表最多补进这么多条已归档的
LAST_TTL = 3 * 86400.0   # bootstrap 里的「最近一批」保留多久（之后打开窗口不再提示）
DAY = 86400.0
# 经 agent 的这些操作 = 用户操作（发键 / 粘贴 / 启动 claude）：SessionManager._req 里记 touched_at
TOUCH_OPS = frozenset(("keys", "paste", "start"))
_CHAT_TYPES = ("user", "assistant", "system")
_TS_MIN, _TS_MAX = 1e9, 1e11


class Skip(Exception):
    """这次不归档（条件不再满足 / 连不上）。SessionManager.remove 只吞 OpError，所以它会原样抛出、会话保持不动。"""


# ---------------------------------------------------------------------------- 设置
def validate_days(v) -> int:
    """config.json 的 auto_archive_days：0（关闭）或 MIN_DAYS–MAX_DAYS 的整数。"""
    if isinstance(v, bool) or not isinstance(v, (int, float)) or v != v or int(v) != v:
        raise ValueError("必须是整数天数（0 = 关闭，或 %d–%d）" % (MIN_DAYS, MAX_DAYS))
    v = int(v)
    if v != 0 and not (MIN_DAYS <= v <= MAX_DAYS):
        raise ValueError("取值 0（关闭）或 %d–%d 天" % (MIN_DAYS, MAX_DAYS))
    return v


def parse_delays(text) -> dict:
    """app.py 的隐藏参数 --archive-delays "first=5,interval=60"（秒，自测用）→ AutoArchiver 的关键字参数；非法项忽略。"""
    out = {}
    for part in str(text or "").split(","):
        k, _, v = part.strip().partition("=")
        if k in ("first", "interval"):
            try:
                f = float(v)
            except ValueError:
                continue
            if 1 <= f <= 86400:
                out["first_delay" if k == "first" else "interval"] = f
    return out


def days_of(cfg: Optional[dict]) -> int:
    try:
        return validate_days((cfg or {}).get("auto_archive_days", DEFAULT_DAYS))
    except ValueError:
        return DEFAULT_DAYS


# ---------------------------------------------------------------------------- 活动时间（_Session 上的 chat_at / touched_at）
def parse_ts(v) -> Optional[float]:
    """transcript 的 timestamp（ISO 8601，通常带 Z）→ 秒；不合法 → None。"""
    if not isinstance(v, str) or not 10 <= len(v) <= 40:
        return None
    try:
        d = datetime.datetime.fromisoformat(v.replace("Z", "+00:00") if v.endswith("Z") else v)
    except ValueError:
        return None
    if d.tzinfo is None:
        d = d.replace(tzinfo=datetime.timezone.utc)
    t = d.timestamp()
    return t if _TS_MIN < t < _TS_MAX else None


def note_transcript(s, entries, now: Optional[float] = None) -> None:
    """调用方持有 s.lock。transcript 主线条目里最晚的时间 → s.chat_at（只升不降；比现在晚一天以上的忽略：时钟错乱）。"""
    best = getattr(s, "chat_at", None)
    lim = (time.time() if now is None else now) + DAY
    for e in entries or ():
        if not isinstance(e, dict) or e.get("isSidechain"):
            continue
        t = e.get("type")
        if t not in _CHAT_TYPES and not (t == "attachment" and isinstance(e.get("attachment"), dict)):
            continue
        ts = parse_ts(e.get("timestamp"))
        if ts is not None and ts <= lim and (best is None or ts > best):
            best = ts
    s.chat_at = best


def touch(s, now: Optional[float] = None) -> None:
    """用户操作（发键 / 粘贴 / 启动 claude）。s 可以是 None（会话已不在）。"""
    if s is not None:
        s.touched_at = time.time() if now is None else now


def last_active(s) -> float:
    vals = [getattr(s, k, None) for k in ("created_at", "chat_at", "touched_at")]
    return max([float(v) for v in vals if isinstance(v, (int, float)) and not isinstance(v, bool)] or [0.0])


def dump(s) -> dict:
    """sessions.json 会话记录里的 "activity"。"""
    return {"chat_at": getattr(s, "chat_at", None), "touched_at": getattr(s, "touched_at", None)}


def _ts(v) -> Optional[float]:
    return float(v) if isinstance(v, (int, float)) and not isinstance(v, bool) and _TS_MIN < v < _TS_MAX else None


def load(s, d) -> None:
    """从 sessions.json 的 "activity" 恢复。升级前的记录没有它：touched_at 先取 meta.last_activity——它是真实最近活动的
    上界（重新附着时 transcript 重发也会刷新它），宁可晚归档，也不会把升级前刚聊过、现在已退出的会话当成很久没动。"""
    if not isinstance(d, dict):
        s.chat_at = None
        s.touched_at = _ts(getattr(s, "last_activity", None))
        return
    s.chat_at = _ts(d.get("chat_at"))
    s.touched_at = _ts(d.get("touched_at"))


# ---------------------------------------------------------------------------- 判断（纯函数）
def blocker(s, now: float, days: int, screen: Optional[dict] = None) -> Optional[str]:
    """不能归档的原因（英文短码，日志 / 测试用）；可以归档 → None。只读字段，调用方可以不持锁（之后在操作锁里会再核对一次）。
    screen：给了就用它（刚抓的一帧）判断输入框，否则用 s.screen_state。"""
    if getattr(s, "removed", False):
        return "removed"
    if not days:
        return "off"
    if not getattr(s, "in_project", True):
        return "chat"
    if now - last_active(s) < days * DAY:
        return "recent"
    op = getattr(s, "op", None)
    if (isinstance(op, dict) and op.get("state") == "running") or getattr(s, "starting", False) \
            or getattr(s, "closing", False):
        return "op"
    live = bool(getattr(s, "attached", False)) and not getattr(s, "exited", False)
    if not live:
        return None   # 已退出 / 作业已结束：直接移走
    st = s.state
    if st == "busy":
        return "busy"
    if st in ("waiting", "trust") or s.dialog_kind or s.status == "waiting":
        return "dialog"
    if s.status == "busy":
        return "busy"
    if st != "idle":
        return "state:" + str(st)
    try:
        running = int(s.subs.counts(False).get("running") or 0)
    except Exception:  # noqa: BLE001
        running = 0
    if running > 0:
        return "subagents"
    sc = screen if screen is not None else getattr(s, "screen_state", None)
    if not isinstance(sc, dict):
        return "no_screen"
    if sc.get("busy"):
        return "busy"
    if sc.get("dialog"):
        return "dialog"
    inp = sc.get("input") or {}
    if not inp.get("visible"):
        return "no_input"
    if (inp.get("text") or "").strip() or inp.get("images") or inp.get("placeholder"):
        return "input"
    hints = sc.get("hints") or {}
    if hints.get("queued"):
        return "input"
    if sc.get("agents_focus") or sc.get("popup"):
        return "input"
    return None


def fmt_time(t: Optional[float]) -> str:
    if not t:
        return "—"
    return time.strftime("%Y-%m-%d %H:%M", time.localtime(t))


# ---------------------------------------------------------------------------- 归档记录（archived.json）
class ArchiveIndex:
    def __init__(self, path: pathlib.Path):
        self.path = pathlib.Path(path)
        self._lock = threading.Lock()
        self.items: list = []
        self.last: Optional[dict] = None
        self._load()

    def _load(self) -> None:
        try:
            with open(self.path, "r", encoding="utf-8") as f:
                d = json.load(f)
        except (OSError, ValueError):
            return
        if not isinstance(d, dict):
            return
        items = d.get("items")
        if isinstance(items, list):
            self.items = [x for x in items if isinstance(x, dict) and isinstance(x.get("claude_session_id"), str)
                          and isinstance(x.get("target"), str)][-INDEX_MAX:]
        last = d.get("last")
        if isinstance(last, dict) and isinstance(last.get("id"), int) and isinstance(last.get("at"), (int, float)):
            self.last = {"id": last["id"], "at": float(last["at"]), "count": int(last.get("count") or 0),
                         "days": int(last.get("days") or DEFAULT_DAYS)}

    def _save_locked(self) -> None:
        from .config import atomic_write_json   # 延迟导入（config 不依赖本模块，避免循环）
        try:
            atomic_write_json(self.path, {"version": 1, "items": self.items, "last": self.last})
        except OSError:
            log.exception("写入 %s 失败", self.path)

    def add(self, entries: list, last: Optional[dict]) -> None:
        with self._lock:
            ids = {(e["target"], e["claude_session_id"]) for e in entries if e.get("claude_session_id")}
            self.items = [x for x in self.items if (x.get("target"), x.get("claude_session_id")) not in ids]
            self.items.extend(e for e in entries if e.get("claude_session_id"))
            self.items = self.items[-INDEX_MAX:]
            if last is not None:
                self.last = last
            self._save_locked()

    def snapshot(self) -> tuple:
        with self._lock:
            return [dict(x) for x in self.items], (dict(self.last) if self.last else None)


def merge_history(res: dict, archived: list, local: bool, active_ids=frozenset()) -> dict:
    """GET /api/history 的结果里：已归档的条目标 archived/archived_at；没在列表里的（不在最近 N 条里）补在后面。
    active_ids：侧栏里还在的 claude 会话（之后又续接了的）——不标、不补。"""
    if not isinstance(res, dict) or not isinstance(res.get("sessions"), list):
        return res
    target = "local" if local else "server"
    mine = {}
    for x in archived:
        cid = x.get("claude_session_id")
        if x.get("target") == target and isinstance(cid, str) and cid not in active_ids:
            mine[cid] = x
    if not mine:
        return res
    out = []
    seen = set()
    for it in res["sessions"]:
        if isinstance(it, dict) and it.get("claude_session_id") in mine:
            a = mine[it["claude_session_id"]]
            it = dict(it, archived=True, archived_at=a.get("archived_at"))
            seen.add(it["claude_session_id"])
        out.append(it)
    extra = [a for cid, a in mine.items() if cid not in seen and a.get("has_chat") is not False]   # 确定没有对话记录的不补
    extra.sort(key=lambda a: -(a.get("last_active") or 0))
    for a in extra[:HISTORY_EXTRA_MAX]:
        out.append({"claude_session_id": a["claude_session_id"], "cwd": a.get("cwd") or "", "title": a.get("title") or "",
                    "mtime": a.get("last_active"), "size": None, "archived": True, "archived_at": a.get("archived_at")})
    return dict(res, sessions=out)


# ---------------------------------------------------------------------------- 定时检查
class AutoArchiver:
    """mgr = ccr.session.SessionManager。clock 可注入（测试）。start() 起后台线程；run_once() 可直接调用（测试 / 线程里）。"""

    def __init__(self, mgr, get_config: Callable[[], dict], data_dir, *, clock: Callable[[], float] = time.time,
                 first_delay: float = FIRST_DELAY, interval: float = INTERVAL):
        self.mgr = mgr
        self.get_config = get_config
        self.clock = clock
        self.first_delay = float(first_delay)
        self.interval = float(interval)
        self.index = ArchiveIndex(pathlib.Path(data_dir).expanduser() / "archived.json")
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._run_lock = threading.Lock()

    # -- 线程 ------------------------------------------------------------------
    def start(self) -> None:
        if self._thread is not None:
            return
        self._thread = threading.Thread(target=self._loop, name="ccr-autoarchive", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()

    def _loop(self) -> None:
        delay = self.first_delay
        while not self._stop.wait(max(1.0, delay)):
            try:
                self.run_once()
            except Exception:  # noqa: BLE001
                log.exception("自动归档检查失败")
            delay = self.interval

    # -- 对外 ------------------------------------------------------------------
    def days(self) -> int:
        return days_of(self.get_config())

    def public(self) -> dict:
        """bootstrap 的 auto_archive：{days, last:{id, at, count, days}|null}（last 只保留 LAST_TTL）。"""
        _items, last = self.index.snapshot()
        if last and self.clock() - last["at"] > LAST_TTL:
            last = None
        return {"days": self.days(), "last": last}

    def merge_history(self, res: dict, local: bool) -> dict:
        items, _last = self.index.snapshot()
        try:
            active = {m.get("claude_session_id") for m in self.mgr.list_sessions()}
        except Exception:  # noqa: BLE001
            active = set()
        return merge_history(res, items, local, frozenset(x for x in active if x))

    def run_once(self, now: Optional[float] = None) -> list:
        """检查一遍，归档到期的会话。返回归档了的记录列表。"""
        with self._run_lock:
            now = self.clock() if now is None else float(now)
            days = self.days()
            if not days:
                return []
            with self.mgr._lock:
                ss = list(self.mgr._sessions.values())
            batch = int(now * 1000)
            done = []
            for s in ss:
                why = blocker(s, now, days)
                if why is not None:
                    continue
                if s.oplock.locked():
                    continue
                rec = self._archive(s, now, days, batch)
                if rec is not None:
                    done.append(rec)
            if done:
                last = {"id": batch, "at": now, "count": len(done), "days": days}
                self.index.add(done, last)
                log.info("自动归档：本次归档 %d 个 %d 天没有活动的项目会话（可在历史会话里续接）", len(done), days)
            return done

    # -- 归档一个 --------------------------------------------------------------
    def _archive(self, s, now: float, days: int, batch: int) -> Optional[dict]:
        mgr = self.mgr
        info = {"killed": False}

        def closer(sess, force=False):
            self._close(sess, now, days, info)

        with s.lock:
            s.archived = {"batch": batch, "days": days}   # app/removed 的 data.archived（前端据此提示一次）
        try:
            mgr.remove(s.sid, closer=closer)
        except Skip as e:
            with s.lock:
                s.archived = None
            log.debug("自动归档跳过 %s：%s", s.sid, e)
            return None
        except Exception as e:  # noqa: BLE001  OpError（操作锁超时 / 连不上…）等：这次不动，下次再看
            with s.lock:
                s.archived = None
            log.info("自动归档跳过 %s：%s", s.sid, e)
            return None
        with s.lock:
            title = s.display_title()
            # 有没有对话记录：见过主线条目 = 有；transcript 已从头读过却一条都没有 = 没有（CLI 只在有消息时才写文件）；
            # 升级前的记录 / 没附着过 = 不知道（None，历史里照样补上）
            has_chat = True if s.chat_at else (False if s.claude_session_id in s.tx_loaded else None)
            rec = {"sid": s.sid, "claude_session_id": s.claude_session_id,
                   "target": "local" if s.jobid == "local" else "server", "jobid": s.jobid, "cwd": s.cwd,
                   "title": title, "last_active": last_active(s), "archived_at": now, "has_chat": has_chat}
        log.info("自动归档：「%s」（%s%s，目录 %s，最后活动 %s，已 %d 天没有活动%s%s）", title,
                 "本机" if rec["target"] == "local" else "服务器", "" if rec["target"] == "local" else " 作业 " + str(s.jobid),
                 s.cwd, fmt_time(rec["last_active"]), int((now - rec["last_active"]) // DAY),
                 "；claude 仍在运行，已结束它的 tmux 会话（没有发送任何按键）" if info["killed"] else "；claude 已退出",
                 "" if rec["claude_session_id"] and rec["has_chat"] is not False else "；没有对话记录（历史里不会出现）")
        return rec

    def _close(self, s, now: float, days: int, info: dict) -> None:
        """在 SessionManager.remove 的操作锁里调用（代替 _close_session）：**不发任何按键**。"""
        mgr = self.mgr
        why = blocker(s, now, days)
        if why is not None:
            raise Skip(why)
        if not s.live():
            with s.lock:
                s.attached = False
            return
        jobid = s.jobid
        local = jobid == "local"
        if mgr._link_state(jobid) != "ready":
            if not local and mgr._job_ended(jobid):
                mgr._force_local_exit(s, "")   # 作业已结束：远端早就没有了，只在本地标记
                return
            raise Skip("link_down")
        st = mgr._fresh(s)   # 只读：现抓一帧再核对（输入框里有没有字、有没有对话框）
        why = blocker(s, now, days, screen=st)
        if why is not None:
            raise Skip(why)
        mgr.notifier.mute(s.sid)
        with s.lock:
            s.closing = True   # _mark_exited 不要把「No conversation found」当成需要自动重启
        try:
            mgr._req(jobid, "kill", sid=s.sid, timeout=20)   # = tmux kill-session（等同关掉终端窗口），不是按键
            info["killed"] = True
            mgr._mark_exited(s, s.exit_status)
            with s.lock:
                s.attached = False
            mgr._dirty.set()
            mgr._maybe_stop_keeper(jobid)
        finally:
            with s.lock:
                s.closing = False
