#!/usr/bin/env python3
"""单节点 Slurm 作业内的共享 GPU 队列。只依赖 Python 3.8+ 标准库。"""
import argparse
import concurrent.futures
import contextlib
import fcntl
import json
import logging
from logging.handlers import RotatingFileHandler
import math
import os
from pathlib import Path
import re
import secrets
import shlex
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time

VERSION = "1.0"
SCRIPT = Path(__file__).resolve()
HOST = socket.gethostname()
DEFAULTS = dict(free_grace_s=60, reserve_after_min=30, busy_mem_mib=1024,
                threads_per_gpu="auto", reserved=[])
ACTIVE = ("running", "waiting", "held")
ACTIONS = ("prio", "hold", "release", "rename", "cancel")
DENIED = "只有用户能做：在 CC Remote Chat 的 GPU 面板里操作，或在自己的终端运行 gpuq "


def require(condition, msg):
    if not condition:
        raise ValueError(msg)


def read(path, default=None):
    try:
        return json.loads(path.read_bytes())
    except FileNotFoundError:
        return default


def atomic(path, value, mode=0o600):
    data = value if isinstance(value, bytes) else json.dumps(value).encode()
    with tempfile.NamedTemporaryFile(dir=path.parent, suffix=".tmp", delete=False) as f:
        try:
            f.write(data)
            os.fchmod(f.fileno(), mode)
            f.close()
            os.replace(f.name, path)
        finally:
            Path(f.name).unlink(missing_ok=True)


def install(home):
    app = home / "app" / VERSION / "gpuq.py"
    wrapper = home / "bin" / "gpuq"
    for p in (app, wrapper):
        p.parent.mkdir(parents=True, exist_ok=True)
    atomic(app, SCRIPT.read_bytes())
    cmd = shlex.join([sys.executable, "-I", "-B", str(app)])
    default = 'if [ -z "$GPUQ_HOME" ]; then export GPUQ_HOME=' + shlex.quote(str(home)) + '; fi\n'
    atomic(wrapper, ('#!/bin/sh\n' + default + 'exec ' + cmd + ' "$@"\n').encode(), 0o755)
    atomic(home / "VERSION", (VERSION + "\n").encode())
    return dict(ok=True, msg=f"已安装 gpuq {VERSION} 到 {wrapper}")


# 独立安装，保持与 ccr/history.py、ccr/titles.py 的清洗和排序一致。
TITLE_MAX = 80
# 整块去掉（连同内容）的标签
_DROP_TAGS = ("system-reminder", "command-message", "local-command-stdout", "local-command-stderr",
              "local-command-caveat", "bash-stdout", "bash-stderr", "user-prompt-submit-hook",
              "task-notification", "persisted-output", "ide_opened_file", "ide_selection")
_DROP_RE = re.compile(r"<(" + "|".join(re.escape(t) for t in _DROP_TAGS) + r")(?:\s[^>]*)?>.*?</\1\s*>",
                      re.S)
# 去掉标签本身、保留内容（如 <command-name>/foo</command-name> -> /foo；CLI 2.1.336 长粘贴的 <pasted_content id="…">…</pasted_content id="…">）
_TAG_RE = re.compile(r"</?(?:command-[A-Za-z0-9_-]+|bash-input|local-command-[A-Za-z0-9_-]+|pasted_content)(?:\s[^>]*)?>")
_UNCLOSED_RE = re.compile(r"<(?:" + "|".join(re.escape(t) for t in _DROP_TAGS) + r")(?:\s[^>]*)?>.*\Z", re.S)
_WS_RE = re.compile(r"\s+")
_SKIP_PREFIXES = ("[Request interrupted", "Caveat: The messages below")


def clean_title_text(text):
    """去掉 Claude Code 注入的标签，压缩空白，截到 80 字。返回 '' 表示不可用作标题。"""
    if not isinstance(text, str):
        return ""
    t = _DROP_RE.sub(" ", text)
    t = _UNCLOSED_RE.sub(" ", t)
    t = _TAG_RE.sub(" ", t)
    t = _WS_RE.sub(" ", t).strip()
    if not t:
        return ""
    for p in _SKIP_PREFIXES:
        if t.startswith(p):
            return ""
    if len(t) > TITLE_MAX:
        t = t[:TITLE_MAX - 1] + "…"
    return t


def message_text(content):
    """user message.content -> 纯文本（跳过 tool_result / image）。"""
    if isinstance(content, str):
        return content
    parts = []
    if isinstance(content, list):
        for b in content:
            if isinstance(b, dict) and b.get("type") == "text" and isinstance(b.get("text"), str):
                parts.append(b["text"])
    return "\n".join(parts)


def is_system_injected(d):
    """CLI 自己注入的"用户"消息（如子代理结束的 <task-notification>）：promptSource=system 或 origin.kind 非 human。"""
    if not isinstance(d, dict):
        return False
    origin = d.get("origin") if isinstance(d.get("origin"), dict) else {}
    kind = origin.get("kind")
    if d.get("promptSource") == "system":
        return True
    return isinstance(kind, str) and kind not in ("", "human") and d.get("promptSource") != "typed"


def title(lines):
    found = {}
    fields = {"custom-title": "customTitle", "ai-title": "aiTitle", "summary": "summary"}
    for line in lines:
        try:
            e = json.loads(line)
        except (ValueError, RecursionError):
            continue
        if not isinstance(e, dict) or e.get("isSidechain"):
            continue
        kind = e.get("type")
        if kind == "user":
            msg = e.get("message")
            if (e.get("isMeta") or e.get("isCompactSummary") or is_system_injected(e)
                    or not isinstance(msg, dict)):
                continue
            raw = message_text(msg.get("content"))
            text = clean_title_text(raw)
            if text:
                found.setdefault("cmd" if "<command-name>" in raw else "user", text)
        elif isinstance(kind, str) and kind in fields:
            text = clean_title_text(e.get(fields[kind]))
            if text:
                found[kind] = text
    return next((found[k][:60] for k in (*fields, "user", "cmd") if k in found), "")


def chat_title(sid):
    if not sid or not re.fullmatch(r"[\w-]+", sid):
        return ""
    with contextlib.suppress(OSError):
        for path in (Path.home() / ".claude/projects").glob("*/" + sid + ".jsonl"):
            with path.open("rb") as f:
                if path.stat().st_size <= 20 * 1024**2:
                    return title(f)
                size = 2 * 1024**2
                head = f.read(size)
                f.seek(-size, 2)
                return title((head + b"\n" + f.read(size)).splitlines())
    return ""


def number(s):
    if s in ("N/A", "[N/A]", "[Not Supported]", "-"):
        return None
    require(s.isdecimal(), "nvidia-smi 数值异常")
    return int(s)


def parse_smi(cards, apps):
    result = {}
    indices = set()
    for line in cards.strip().splitlines():
        index, uuid, used, total, util = map(str.strip, line.split(","))
        i = number(index)
        require(i is not None and i not in indices and uuid.startswith("GPU-")
                and uuid not in result, "GPU 编号或 UUID 异常")
        indices.add(i)
        result[uuid] = dict(index=i, uuid=uuid, mem_used_mib=number(used),
                            mem_total_mib=number(total), util=number(util), foreign_pids=[])
    require(result, "没有 GPU 数据")
    for line in apps.strip().splitlines():
        uuid, pid, used = map(str.strip, line.split(","))
        number(used)
        require(uuid in result and number(pid), "计算进程信息异常")
        result[uuid]["foreign_pids"].append(int(pid))
    return sorted(result.values(), key=lambda g: g["index"])


def sample():
    def query(arg):
        return subprocess.check_output(["nvidia-smi", arg, "--format=csv,noheader,nounits"],
                                       timeout=20, text=True, stderr=subprocess.DEVNULL)
    return parse_smi(query("--query-gpu=index,uuid,memory.used,memory.total,utilization.gpu"),
                     query("--query-compute-apps=gpu_uuid,pid,used_memory"))


def classify(cards, previous, tasks, cfg, now):
    old = {g["uuid"]: g for g in previous}
    owners = {i: t["seq"] for t in tasks if t["state"] == "running" for i in t["assigned"]}
    released = {}
    for t in tasks:
        if t["ended_at"]:
            for i in t["assigned"]:
                released[i] = max(released.get(i, 0), t["ended_at"])
    for g in cards:
        i = g["index"]
        prev = old.get(g["uuid"], {})
        used = g["mem_used_mib"]
        if i in owners:
            state = "task"
            g["foreign_pids"] = []
        elif i in cfg["reserved"]:
            state = "reserved"
        elif g["foreign_pids"] or used is None or used >= cfg["busy_mem_mib"]:
            state = "busy"
        else:
            state = "free"
        since = delay = None
        if state == "free":
            since = prev.get("free_since")
            if since is None:
                since = now
            own = i in released and 0 <= since - released[i] <= 30
            delay = 0 if own else max(0, math.ceil(since + cfg["free_grace_s"] - now))
        g.update(state=state, task=owners.get(i), free_since=since,
                 usable=delay == 0, usable_in_s=delay)
    return cards


def waiting(tasks):
    return sorted((t for t in tasks if t["state"] == "waiting"),
                  key=lambda t: (-t["priority"], t["seq"]))


def plan(tasks, gpus, cfg, now):
    """返回 seq → 调度决定，不改输入。"""
    pool = [g for g in gpus if g["index"] not in cfg["reserved"] and g["state"] != "reserved"]
    free = sorted(g["index"] for g in pool if g["state"] == "free" and g["usable"])
    blocker = None
    decisions = {}
    for pos, t in enumerate(waiting(tasks), 1):
        n = t["gpus"]
        d = decisions[t["seq"]] = dict(position=pos, reason="", reserving=False, assigned=[])
        if blocker:
            d["reason"] = f"被 #{blocker} 的保留挡住"
        elif n > len(pool):
            d["reason"] = f"需要 {n} 张卡，队列能用的一共 {len(pool)} 张"
        elif n <= len(free):
            d["assigned"], free = free[:n], free[n:]
        elif now - t["submitted_at"] >= cfg["reserve_after_min"] * 60:
            blocker = t["seq"]
            d.update(reserving=True, reason="为它保留空卡中（较低优先级不再插空）")
        else:
            d["reason"] = f"等 {n} 张空卡（现在能用 {len(free)} 张）"
    return decisions


def child_env(captured, daemon, task, job, threads, total):
    env = {k: v for k, v in captured.items()
           if k not in ("CUDA_VISIBLE_DEVICES", "NVIDIA_VISIBLE_DEVICES", "CLAUDECODE")
           and not k.startswith(("CLAUDE_", "TMUX", "SLURM_"))}
    env.update({k: v for k, v in daemon.items()
                if k.startswith("SLURM_") and not k.startswith("SLURM_CPU_BIND")})
    env.update(CUDA_VISIBLE_DEVICES=",".join(map(str, task["assigned"])),
               CUDA_DEVICE_ORDER="PCI_BUS_ID", GPUQ_TASK=str(task["seq"]), GPUQ_JOB=job)
    if threads == "auto":
        cpus = len(os.sched_getaffinity(0)) if hasattr(os, "sched_getaffinity") else os.cpu_count()
        threads = max(1, (cpus or 1) // total)
    if threads and "OMP_NUM_THREADS" not in env:
        env["OMP_NUM_THREADS"] = env["MKL_NUM_THREADS"] = str(threads * task["gpus"])
    return env


def proc_start(pid):
    if sys.platform.startswith("linux"):
        try:
            fields = Path(f"/proc/{pid}/stat").read_text(errors="replace").rsplit(")", 1)[1].split()
            return None if fields[0] == "Z" else fields[19]
        except (OSError, IndexError):
            return None
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return None


def present(pid, start):
    return bool(pid and start and proc_start(pid) == start)


def group_signal(run, sig):
    pgid = run.get("pgid")
    if not pgid or pgid <= 1:
        return False
    current = proc_start(pgid)
    if current and current != run["child_start"]:
        return False
    try:
        os.killpg(pgid, sig)
        return True
    except ProcessLookupError:
        return False


def runner(folder):
    # 调度器先持久化分配，再通过管道放行。调度器中途崩溃则不会启动未登记的任务。
    with os.fdopen(int(os.environ.pop("GPUQ_GATE")), "rb") as gate:
        if not gate.read(1):
            return 1
    task = read(folder / "record.json")
    spec = read(folder / "spec.json")
    run = read(folder / "run.json")
    rc = 127
    with (folder / "log").open("ab") as log:
        try:
            env = child_env(read(folder / "env.json"), os.environ, task, folder.parents[1].name,
                            run["threads"], run["total"])
            child = subprocess.Popen(spec["argv"], cwd=spec["cwd"], env=env,
                                     start_new_session=True, stdout=log, stderr=log)
        except (ValueError, OSError) as exc:
            print(f"任务启动失败：{exc}", file=sys.stderr)
        else:
            run.update(pid=child.pid, pgid=child.pid, child_start=proc_start(child.pid))
            try:
                atomic(folder / "run.json", run)
            except OSError:
                # 登记失败不能把还在占卡的子进程报告为已结束。
                print("写入进程信息失败，继续等待任务退出", file=sys.stderr)
            rc = child.wait()
    atomic(folder / "exit.json", dict(rc=rc, signal=-rc if rc < 0 else None, ended_at=time.time()))
    return 0


def validate(spec, total):
    n, p = spec["gpus"], spec["priority"]
    require(type(n) is int and n >= 1 and (not total or n <= total), "申请卡数超出范围")
    require(type(p) is int and -99 <= p <= 99, "优先级应为 -99 到 99 的整数")
    require(spec["argv"] and spec["argv"][0], "命令不能为空")
    require(Path(spec["cwd"]).is_dir(), "工作目录不存在")


def lookup(tasks, ref):
    matches = [t for t in tasks if t["seq"] is not None
               and ref in (str(t["seq"]), "#" + str(t["seq"]))]
    if not matches:
        matches = [t for t in tasks if ref and t["uid"].startswith(ref)]
    require(len(matches) == 1, "任务不存在或编号不唯一")
    return matches[0]


def priority(value, task, tasks):
    if value == "top":
        return max((t["priority"] for t in waiting(tasks)), default=0) + 1
    if isinstance(value, str):
        # CLI 的 -N 表示下调，=-N 可显式设置绝对负值。
        require(re.fullmatch(r"=?[+-]?[0-9]+", value), "优先级无效")
        value = int(value.lstrip("=")) + (task["priority"] if value.startswith(("+", "-")) else 0)
    require(type(value) is int and -99 <= value <= 99, "优先级超出范围")
    return value


def settings(items):
    cfg = {}
    for item in items:
        k, _, v = item.partition("=")
        require(k in DEFAULTS and k != "reserved", "未知配置项")
        if k == "threads_per_gpu" and v == "auto":
            cfg[k] = v
        elif k in ("free_grace_s", "reserve_after_min"):
            require(re.fullmatch(r"[0-9]+(?:\.[0-9]+)?", v) and math.isfinite(float(v)), "时间无效")
            cfg[k] = float(v)
        else:
            require(v.isdecimal(), "参数应为非负整数")
            cfg[k] = int(v)
    return cfg


def indices(value):
    if not value:
        return set()
    require(re.fullmatch(r"[0-9]+(,[0-9]+)*", value), "卡号无效")
    return set(map(int, value.split(",")))


def authorize(op, sid, task=None):
    if sid is not None and op != "submit":
        require(op in ACTIONS and task and task["session_id"] == sid, DENIED + op)


def alive(state):
    d = state.get("daemon") or {}
    return bool(d.get("heartbeat") and abs(time.time() - d["heartbeat"]) < 45)


def records(root):
    result = []
    for path in (root / "tasks").glob("*/record.json"):
        try:
            result.append(checked_record(path.parent))
        except Exception:
            logging.exception("任务记录损坏 %s", path)
    return result


def timestamp(value):
    return type(value) in (int, float) and 0 <= value < 10**12


def checked_record(folder):
    record = read(folder / "record.json")
    require(isinstance(record, dict) and record.get("uid") == folder.name and
            type(record.get("seq")) is int and record.get("state") in LABEL
            and type(record.get("priority")) is int and type(record.get("gpus")) is int
            and isinstance(record.get("assigned"), list) and "ended_at" in record
            and all(type(i) is int for i in record["assigned"])
            and timestamp(record.get("submitted_at"))
            and all(record.get(k) is None or timestamp(record[k])
                    for k in ("started_at", "ended_at", "cancel_at", "term_at", "kill_at")),
            "record.json 缺失或损坏")
    return record


def client_tasks(root, state):
    """更新中的状态以任务目录为准，排位和等待原因由最近一轮调度提供。"""
    tasks = {}
    for path in (root / "inbox").glob("*.json"):
        try:
            req = read(path, {})
        except (OSError, ValueError, RecursionError):
            continue
        uid = req.get("uid", "") if isinstance(req, dict) else ""
        if isinstance(uid, str) and re.fullmatch(r"\d{8}-\d{6}-[0-9a-f]{6}", uid):
            tasks[uid] = dict(uid=uid, seq=None, state="waiting", position=None,
                              reason="编号待分配", reserving=False)
    tasks.update({t["uid"]: t for t in records(root)})
    for t in state["tasks"]:
        current = tasks.get(t["uid"])
        if not current or current["seq"] is None:
            tasks[t["uid"]] = t
        elif current["state"] == t["state"] == "waiting":
            current.update({k: t[k] for k in ("position", "reason", "reserving")})
    return list(tasks.values())


class Scheduler:
    def __init__(self, root):
        self.root = root
        previous = read(root / "state.json", {})
        d = previous.get("daemon") or {}
        if alive(previous) and (d["host"], d["pid"]) != (HOST, os.getpid()):
            # 同节点已有独占锁且旧 pid 已消失时允许立即接管。
            require(d["host"] == HOST and not proc_start(d["pid"]), "已有调度器在运行")
        self.cfg = {**DEFAULTS, **(read(root / "config.json") or {})}
        atomic(root / "config.json", self.cfg)
        restored = {t["uid"]: t for t in previous.get("tasks", [])}
        restored.update({t["uid"]: t for t in records(root)})
        self.tasks = list(restored.values())
        self.seq = max([previous.get("seq", 0)] + [t["seq"] for t in self.tasks])
        self.cards = previous.get("gpus", [])
        for g in self.cards:
            g.update(usable=False, free_since=None)
        self.info = dict(pid=os.getpid(), host=HOST, started_at=time.time(),
                         heartbeat=time.time(), stopping=False, error=None)
        self.next_cleanup = 0
        self.last = None
        self.children = []
        self.wakeup = threading.Event()
        self.quit = self.reload = self.drain = False

    def folder(self, task):
        return self.root / "tasks" / task["uid"]

    def save(self, task):
        atomic(self.folder(task) / "record.json", task)

    def event(self, event, by="daemon", **data):
        with (self.root / "events.jsonl").open("a") as f:
            print(json.dumps(dict(event=event, by=by, at=time.time(), **data)), file=f)

    def cancel(self, t):
        if t["state"] == "running":
            t.setdefault("cancel_at", time.time())
        else:
            t.update(state="cancelled", ended_at=time.time(), position=None, reserving=False, reason="")
        self.save(t)

    def handle(self, req):
        op, sid = req["op"], req.get("session_id")
        by = "claude" if sid is not None else "user"
        t = lookup(self.tasks, req["task"]) if op in ACTIONS else None
        authorize(op, sid, t)
        if op == "submit":
            uid = req["uid"]
            require(re.fullmatch(r"\d{8}-\d{6}-[0-9a-f]{6}", uid), "任务标识无效")
            t = next((x for x in self.tasks if x["uid"] == uid), None)
            if not t:
                spec = read(self.root / "tasks" / uid / "spec.json")
                require(isinstance(spec, dict), "spec.json 缺失或损坏")
                validate(spec, len(self.cards))
                require(sid == spec["session_id"], "会话不匹配")
                require(timestamp(spec.get("submitted_at")) and
                        all(isinstance(spec.get(k), str) for k in ("name", "note", "cmd", "host"))
                        and isinstance(spec["argv"], list) and all(isinstance(x, str) for x in spec["argv"]),
                        "spec.json 字段损坏")
                self.seq += 1
                t = {k: spec[k] for k in ("name", "note", "session_id", "priority", "gpus", "cmd", "cwd")}
                submitted = spec["submitted_at"] if spec["host"] == HOST else time.time()
                t.update(uid=uid, seq=self.seq, by=by, state="waiting", submitted_at=submitted,
                         assigned=[], started_at=None, ended_at=None, rc=None, reason="",
                         reserving=False, position=None)
                self.save(t)
                self.tasks.append(t)
                self.event("submitted", by, seq=self.seq, uid=uid)
            pos = waiting(self.tasks).index(t) + 1 if t["state"] == "waiting" else None
            return dict(ok=True, seq=t["seq"], uid=uid, position=pos,
                        msg=f"已提交 #{t['seq']}（排位 {pos}） {uid}")
        if t:
            require(t["state"] in ACTIVE, "任务已结束")
            if op == "cancel":
                self.cancel(t)
            elif op == "rename":
                name = req["value"]
                require(name.strip() and len(name) <= 60 and name.isprintable(), "任务名无效")
                t["name"] = name
            elif op == "prio":
                t["priority"] = priority(req["value"], t, self.tasks)
            else:
                require(t["state"] == ("held" if op == "release" else "waiting"), "任务状态不允许")
                t.update(state="waiting" if op == "release" else "held",
                         position=None, reason="", reserving=False)
            self.save(t)
            self.event(op, by, seq=t["seq"], value=req.get("value"))
        elif op in ("config", "pool"):
            if op == "config":
                self.cfg.update(settings(req["items"]))
            else:
                add, remove = indices(req["reserve"]), indices(req["unreserve"])
                require(not self.cards or add <= {g["index"] for g in self.cards}, "卡号超出范围")
                self.cfg["reserved"] = sorted((set(self.cfg["reserved"]) | add) - remove)
            atomic(self.root / "config.json", self.cfg)
            self.event(op, by, config=self.cfg)
            return dict(ok=True, config=self.cfg, msg=json.dumps(self.cfg))
        elif op == "stop":
            self.drain = True
            if req["now"]:
                for task in self.tasks:
                    if task["state"] == "running":
                        self.cancel(task)
                        self.event("cancel", by, seq=task["seq"])
        elif op == "reload":
            self.reload = True
        else:
            raise ValueError("未知操作")
        return dict(ok=True, msg="操作成功")

    def inbox(self):
        if time.monotonic() >= self.next_cleanup:
            self.next_cleanup = time.monotonic() + 3600
            cutoff = time.time() - 86400
            for reply in (self.root / "replies").glob("*.json"):
                with contextlib.suppress(FileNotFoundError):
                    if reply.stat().st_mtime < cutoff:
                        reply.unlink()
        for path in sorted((self.root / "inbox").glob("*.json")):
            try:
                answer = self.handle(read(path))
            except Exception as exc:
                logging.exception("请求处理失败 %s", path.name)
                answer = dict(ok=False, msg=f"请求失败：{exc}")
            try:
                atomic(self.root / "replies" / path.name, answer)
            except Exception:
                logging.exception("无法写回复 %s", path.name)
            finally:
                path.unlink(missing_ok=True)

    def launch(self, t, assigned):
        folder = self.folder(t)
        checked_record(folder)
        with (folder / "runner.log").open("ab") as log:
            r, w = os.pipe()
            try:
                p = subprocess.Popen([sys.executable, "-I", "-B", str(SCRIPT), "_runner", str(folder)],
                                     stdin=subprocess.DEVNULL, stdout=log, stderr=log,
                                     start_new_session=True, pass_fds=(r,),
                                     env=dict(os.environ, GPUQ_GATE=str(r)))
                self.children.append(p)
                t.update(state="running", started_at=time.time(), assigned=assigned,
                         position=None, reason="", reserving=False)
                atomic(folder / "run.json", dict(runner_pid=p.pid, runner_start=proc_start(p.pid),
                       assigned=assigned, started_at=t["started_at"], total=len(self.cards),
                       threads=self.cfg["threads_per_gpu"], pid=None, pgid=None))
                self.save(t)
                os.write(w, b"1")
            finally:
                os.close(r)
                os.close(w)
        self.event("started", seq=t["seq"], assigned=assigned)

    def reap(self):
        self.children = [p for p in self.children if p.poll() is None]
        for t in self.tasks:
            if t["state"] != "running":
                continue
            try:
                self.reap_one(t)
            except Exception as exc:
                self.fail_task(t, "lost", f"回收失败（run.json / record.json / exit.json）：{exc}")

    def fail_task(self, t, state, reason):
        logging.exception("任务 #%s %s", t["seq"], reason)
        t.update(state=state, reason=reason, ended_at=time.time(), position=None, reserving=False)
        try:
            self.save(t)
            self.event("finished", seq=t["seq"], state=state, rc=None, reason=reason)
        except Exception:
            logging.exception("任务失败信息写入失败")

    def reap_one(self, t):
        folder = self.folder(t)
        checked_record(folder)
        run = read(folder / "run.json")
        require(isinstance(run, dict) and "pgid" in run and type(run.get("runner_pid")) is int
                and run["runner_pid"] > 1 and "runner_start" in run
                and (run["pgid"] is None or (type(run["pgid"]) is int and run["pgid"] > 1
                     and run.get("pid") == run["pgid"] and "child_start" in run)), "run.json 缺失或损坏")
        result = read(folder / "exit.json")
        cancel = t.get("cancel_at")
        if cancel and run["pgid"] and group_signal(run, 0):
            now = time.time()
            if "term_at" not in t:
                group_signal(run, signal.SIGTERM)
                t["term_at"] = now
                self.save(t)
            elif now - t["term_at"] >= 30 and "kill_at" not in t:
                group_signal(run, signal.SIGKILL)
                t["kill_at"] = now
                self.save(t)
            return
        if not result:
            if present(run["runner_pid"], run["runner_start"]) or group_signal(run, 0):
                return
            result = read(folder / "exit.json", {})
        require(isinstance(result, dict) and (not result or
                (timestamp(result.get("ended_at")) and type(result.get("rc")) is int)),
                "exit.json 损坏")
        rc = result.get("rc")
        state = "lost" if rc is None else "failed" if rc else "done"
        t.update(state="cancelled" if cancel else state, rc=rc,
                 ended_at=result.get("ended_at", time.time()))
        if state == "lost":
            t["reason"] = "进程已消失且没有有效退出记录"
        self.save(t)
        self.event("finished", seq=t["seq"], state=t["state"], rc=rc)

    def publish(self, force=False):
        now = time.time()
        active = [t for t in self.tasks if t["state"] in ACTIVE]
        recent = sorted((t for t in self.tasks if (t["ended_at"] or 0) >= now - 86400),
                        key=lambda t: -t["ended_at"])[:30]
        self.info["stopping"] = self.drain or self.quit or self.reload
        state = dict(v=1, version=VERSION, job=self.root.name, seq=self.seq, daemon=self.info,
                     tasks=active + recent, config=self.cfg, gpus=self.cards)
        if not force and now - self.info["heartbeat"] < 5 and json.dumps(state) == self.last:
            return
        self.info["heartbeat"] = now
        self.last = json.dumps(state)
        atomic(self.root / "state.json", dict(state, updated_at=now))

    def safe_publish(self):
        try:
            self.publish(True)
        except Exception:
            logging.exception("写入调度状态失败")
            self.info["heartbeat"] = time.time()  # 防止写盘失败导致忙循环
            self.last = None

    def tick(self):
        self.inbox()
        self.reap()
        try:
            # 两条查询各可阻塞 20 秒，等待期间仍刷新心跳。
            future = self.sampler.submit(sample)
            while not future.done():
                concurrent.futures.wait([future], timeout=self.until_heartbeat())
                if not future.done():
                    self.publish(True)
            cards = future.result()
            self.info["error"] = None
        except (OSError, ValueError, subprocess.SubprocessError) as exc:
            self.info["error"] = f"GPU 采样失败：{exc}"
            logging.warning(self.info["error"])
            for g in self.cards:
                g.update(usable=False, free_since=None, usable_in_s=None)
            cards = None
        now = time.time()
        if cards:
            self.cards = classify(cards, self.cards, self.tasks, self.cfg, now)
        if cards and not (self.quit or self.drain or self.reload):
            decisions = plan(self.tasks, self.cards, self.cfg, now)
            for t in waiting(self.tasks):
                d = decisions[t["seq"]]
                if self.quit:
                    break
                if d["assigned"]:
                    try:
                        self.launch(t, d["assigned"])
                    except Exception as exc:
                        self.fail_task(t, "failed", f"启动失败：{exc}")
                else:
                    t.update(d)
            self.cards = classify(cards, self.cards, self.tasks, self.cfg, now)
        for pos, t in enumerate(waiting(self.tasks), 1):
            t["position"] = pos
            if not cards or self.drain:
                t.update(reason=self.info["error"] or "调度器正在排空", reserving=False)
        self.publish()

    def terminate(self, *_):
        self.quit = True
        self.wakeup.set()

    def until_heartbeat(self):
        return max(0, self.info["heartbeat"] + 5 - time.time())

    def loop(self, tick):
        signal.signal(signal.SIGTERM, self.terminate)
        with concurrent.futures.ThreadPoolExecutor(max_workers=1) as self.sampler:
            return self.run(tick)

    def run(self, tick):
        self.event("daemon_start", "user", pid=os.getpid())
        logging.info("调度器启动")
        while not self.quit:
            try:
                self.tick()
            except Exception as exc:
                self.info["error"] = f"调度异常：{exc}"
                logging.exception("调度异常")
                self.safe_publish()
            if self.drain and not any(t["state"] == "running" for t in self.tasks):
                (self.root / "STOPPED").touch()
                break
            if self.reload or self.quit:
                break
            deadline = time.monotonic() + tick
            while not self.quit and time.monotonic() < deadline:
                self.wakeup.wait(min(deadline - time.monotonic(), self.until_heartbeat()))
                if not self.until_heartbeat():
                    self.safe_publish()
        self.publish(True)
        self.event("daemon_stop", "user" if self.drain or self.reload else "daemon")
        logging.info("调度器退出")
        return 75 if self.reload else 0


def daemon(root, tick):
    lock = f"/tmp/gpuq-{os.getuid()}-{root.name}.lock"
    with open(lock, "a", opener=lambda p, flags: os.open(p, flags | os.O_NOFOLLOW, 0o600)) as f:
        try:
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise ValueError("已有调度器在运行")
        logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s",
                            handlers=[RotatingFileHandler(root / "daemon.log", maxBytes=5_000_000,
                                                          backupCount=1)])
        return Scheduler(root).loop(tick)


def tail(path, n):
    try:
        with path.open("rb") as f:
            pos = end = f.seek(0, 2)
            data = b""
            while pos and data.count(b"\n") <= n and len(data) < 2**20:
                size = min(pos, 16384)
                pos -= size
                f.seek(pos)
                data = f.read(size) + data
            return b"".join(data.splitlines(True)[-n:]).decode(errors="replace"), end
    except FileNotFoundError:
        return "", 0


def start(root, here):
    require(here or not ("SLURM_STEP_ID" in os.environ or "SLURM_JOB_ID" in os.environ),
            "在计算节点上起的调度器会随当前 step 一起结束；请在登录节点运行，或在作业脚本里用 gpuq start --here")
    job = root.name
    wrapper = root.parents[1] / "bin/gpuq"
    exe = [str(wrapper)] if wrapper.exists() else [sys.executable, "-I", "-B", str(SCRIPT)]
    stopped = root / "STOPPED"
    loop = ("while :; do " + shlex.join(exe + ["daemon", "--job", job]) +
            "; [ -e " + shlex.quote(str(stopped)) + " ] && break; sleep 5; done")
    cmd = ["bash", "-c", loop]
    if not here:
        query = shlex.join(["squeue", "-h", "-j", job, "-o", "%T|%N"])
        result = subprocess.check_output(["bash", "-lc", query], text=True, timeout=15)
        nodes = next((s[8:].strip() for s in result.splitlines() if s.startswith("RUNNING|")), "")
        require(nodes, "作业未在运行")
        first = re.sub(r"\[([0-9]+)[^]]*\]", r"\1", nodes).split(",")[0]
        cmd = ["srun", "--jobid=" + job, "--overlap", "--cpu-bind=none", "-N1", "-n1",
               "-J", "gpuq", "-w", first] + cmd
        cmd = ["bash", "-lc", 'unset ${!SLURM_CPU_BIND@}; exec ' + shlex.join(cmd)]
    before = read(root / "state.json", {})
    if alive(before) and not stopped.exists():
        return dict(ok=True, msg="调度器已在运行")
    if not (root / "state.json").exists():
        atomic(root / "state.json", dict(v=1, job=job, tasks=[], gpus=[]))
    stopped.unlink(missing_ok=True)
    env = {k: v for k, v in os.environ.items() if not k.startswith("SLURM_CPU_BIND")}
    log = root / "srun.log"
    with log.open("ab") as f:
        p = subprocess.Popen(["nohup"] + cmd, env=env, stdin=subprocess.DEVNULL,
                             stdout=f, stderr=f, start_new_session=True)
    deadline = time.monotonic() + 60
    while time.monotonic() < deadline:
        state = read(root / "state.json", {})
        if alive(state) and not state["daemon"]["stopping"]:
            return dict(ok=True, msg="调度器已启动")
        if p.poll() is not None:
            break
        time.sleep(.2)
    raise ValueError("调度器启动失败或超时\n" + tail(log, 10)[0])


def submit(root, args, sid, state):
    cwd = Path(args.cwd).expanduser().resolve()
    cmd = shlex.join(args.argv)[:300]
    spec = dict(gpus=args.gpus, priority=args.priority, argv=args.argv, cmd=cmd, cwd=str(cwd),
                note=args.note, host=HOST, submitted_at=time.time(), session_id=sid,
                by="claude" if sid is not None else "user")
    validate(spec, len(state.get("gpus", [])))
    spec["name"] = (args.name or os.getenv("GPUQ_NAME") or chat_title(sid)
                    or f"{cwd.name}: {cmd[:40]}")[:60]
    uid = time.strftime("%Y%m%d-%H%M%S-") + secrets.token_hex(3)
    folder = root / "tasks" / uid
    folder.mkdir(mode=0o700)
    atomic(folder / "spec.json", spec)
    atomic(folder / "env.json", dict(os.environ))
    return uid


def request(root, req, timeout):
    name = f"{time.time_ns()}-{secrets.token_hex(8)}.json"
    reply = root / "replies" / name
    reply.touch(mode=0o600, exist_ok=False)
    atomic(root / "inbox" / name, req)
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if reply.stat().st_size:
            answer = read(reply)
            reply.unlink()
            return answer
        time.sleep(.05)
    if req["op"] == "submit":
        return dict(ok=True, uid=req["uid"], seq=None,
                    msg="已提交（编号待分配）：调度器没在运行，任务会在调度器启动后排队。"
                        "请让用户在 CC Remote Chat 的 GPU 面板点『启动调度器』，"
                        f"或在登录节点运行 gpuq start --job {root.name}\n{req['uid']}")
    return dict(ok=False, msg="等待回复超时，调度器没在运行，请求会在它启动后生效")


def duration(seconds):
    minutes, s = divmod(max(0, int(seconds)), 60)
    return f"{minutes // 60}:{minutes % 60:02}:{s:02}"


LABEL = dict(waiting="等待", held="暂缓", running="运行中", failed="失败",
             done="完成", cancelled="已取消", lost="丢失")


def listing(state):
    d = state.get("daemon") or {}
    now = state.get("updated_at", 0)
    status = "未运行"
    if alive(state):
        status = ("正在停止" if d["stopping"] else "正常") + (
            f"（{d['host']}，已运行 {duration(now - d['started_at'])}）")
    cards = []
    for g in state.get("gpus", []):
        desc = dict(task=f"#{g['task']}", reserved="保留", busy="外部占用", free="空闲")[g["state"]]
        if g["usable_in_s"]:
            desc += f"({g['usable_in_s']} 秒后可用)"
        cards.append(f"{g['index']} {desc}")
    print(f"作业 {state['job']} · 调度器 {status} · {len(cards)} 卡：", "  ".join(cards))
    if d.get("error"):
        print(d["error"])
    print(" #   状态    优先级 卡数 GPU   名字                   时长         说明")
    tasks = state.get("tasks", [])
    for t in sorted(tasks, key=lambda t: (ACTIVE.index(t["state"]) if t["state"] in ACTIVE else 3,
                                          t["position"] or t["seq"])):
        gpu = ",".join(map(str, t["assigned"])) or "-"
        elapsed = ("运行 " if t["started_at"] else "等 ") + duration(
            (t["ended_at"] or now) - (t["started_at"] or t["submitted_at"]))
        print(f"{t['seq']:3}  {LABEL[t['state']]:5} {t['priority']:3}  {t['gpus']:3}  {gpu:5} "
              f"{t['name'][:22]:22} {elapsed:12} {t['reason']}")


def observe(root, args, tasks):
    if args.op == "wait":
        pending = [lookup(tasks, ref) for ref in args.tasks]
        deadline = time.monotonic() + args.timeout if args.timeout is not None else math.inf
        rc = 0
        while pending:
            for t in pending[:]:
                folder = root / "tasks" / t["uid"]
                current = read(folder / "record.json", t)
                if current["state"] in ACTIVE:
                    continue
                pending.remove(t)
                print(f"#{current['seq']} {LABEL[current['state']]} 退出码 {current['rc']}", flush=True)
                if len(args.tasks) == 1:
                    print(tail(folder / "log", 10)[0], end="")
                    code = current["rc"]
                    if code is None or current["state"] in ("cancelled", "lost"):
                        return 1
                    return 128 - code if code < 0 else code
                if current["state"] != "done":
                    rc = 1
            if pending:
                if time.monotonic() >= deadline:
                    return 124
                time.sleep(.2)
        return rc
    task = lookup(tasks, args.task)
    folder = root / "tasks" / task["uid"]
    if args.op == "show":
        return {**read(folder / "spec.json"), **task}
    require(1 <= args.n <= 2000, "行数应为 1 到 2000")
    path = folder / "log"
    data, offset = tail(path, args.n)
    if args.json:
        return dict(ok=True, log=data)
    print(data, end="", flush=True)
    while args.follow:
        finished = read(folder / "record.json", task)["state"] not in ACTIVE
        if path.exists():
            with path.open("rb") as f:
                f.seek(offset)
                print(f.read().decode(errors="replace"), end="", flush=True)
                offset = f.tell()
        if finished:
            break
        time.sleep(.3)
    return 0


class Parser(argparse.ArgumentParser):
    def error(self, message):
        raise ValueError("参数错误，请用 gpuq <子命令> --help 查看用法：" + message)


def parse(argv):
    p = Parser(prog="gpuq", description=__doc__, allow_abbrev=False)
    p.add_argument("op", choices=["install", "submit", "ls", "top", "status", "show", "logs",
                                  "wait", "start", "stop", "reload", "pool", "config",
                                  "daemon", "_runner", *ACTIONS])
    p.add_argument("--job", default=os.getenv("SLURM_JOB_ID"))
    p.add_argument("--json", action="store_true")
    p.add_argument("--by", choices=["user"])
    p.add_argument("--timeout", type=float)
    op = argv[0] if argv else ""
    if op == "submit":
        p.add_argument("-g", "--gpus", type=int, required=True)
        p.add_argument("-p", "--priority", type=int, default=0)
        p.add_argument("-n", "--name")
        p.add_argument("--note", default="")
        p.add_argument("--cwd", default=".")
        i = argv.index("--") if "--" in argv else len(argv)
        p.set_defaults(argv=argv[i+1:])
        argv = argv[:i]
    elif op in (*ACTIONS, "show", "logs", "_runner"):
        p.add_argument("task")
        if op in ("prio", "rename"):
            p.add_argument("value")
        elif op == "logs":
            p.add_argument("-n", type=int, default=40)
            p.add_argument("-f", "--follow", action="store_true")
    elif op == "wait":
        p.add_argument("tasks", nargs="+")
    elif op == "pool":
        p.add_argument("--reserve")
        p.add_argument("--unreserve")
    elif op == "config":
        p.add_argument("items", nargs="*")
    elif op == "install":
        p.add_argument("--prefix")
    elif op == "daemon":
        p.add_argument("--tick", type=float, default=2)
    elif op in ("ls", "stop", "start"):
        p.add_argument({"ls": "--all", "stop": "--now", "start": "--here"}[op], action="store_true")
    return p.parse_intermixed_args(argv)


def execute(a):
    sid = os.getenv("CLAUDE_CODE_SESSION_ID")
    op = a.op
    if op not in ("ls", "status", "show", "logs", "top", "wait", *ACTIONS):
        authorize(op, sid)
    home = Path(getattr(a, "prefix", None) or os.getenv("GPUQ_HOME") or "~/.gpuq").expanduser().resolve()
    if op == "install":
        return install(home)
    if op == "_runner":
        return runner(Path(a.task))
    require(a.job and re.fullmatch("[0-9]+(_[0-9]+)?", a.job), "请指定有效的 --job 作业号")
    require(a.timeout is None or (math.isfinite(a.timeout) and a.timeout >= 0), "超时秒数无效")
    root = home / "jobs" / a.job
    state = read(root / "state.json", dict(job=a.job, tasks=[], gpus=[]))
    if op == "status":
        return dict(ok=True, alive=alive(state), daemon=state.get("daemon"),
                    msg="调度器正常" if alive(state) else "调度器未运行")
    if op in ("ls", "top"):
        if op == "ls" and a.all:
            latest = {t["uid"]: t for t in state["tasks"]}
            state["tasks"] = [latest.get(t["uid"], t) for t in records(root)]
        if a.json:
            return state
        while True:
            if op == "top":
                print("\033[2J\033[H", end="")
            listing(state)
            if op == "ls":
                return 0
            time.sleep(2)
            state = read(root / "state.json", state)
    if op in ("show", "logs", "wait"):
        return observe(root, a, client_tasks(root, state))
    for part in ("", "inbox", "replies", "tasks"):
        (root / part).mkdir(mode=0o700, parents=True, exist_ok=True)
    root.chmod(0o700)
    if op == "daemon":
        require(math.isfinite(a.tick) and a.tick > 0, "调度间隔无效")
        return daemon(root, a.tick)
    if op == "start":
        return start(root, a.here)
    req = dict(op=op, session_id=sid)
    if op == "submit":
        req.update(uid=submit(root, a, sid, state))
    elif op in ACTIONS:
        if sid is not None:
            target = lookup(client_tasks(root, state), a.task)
            if target["seq"] is None:
                target = read(root / "tasks" / target["uid"] / "spec.json")
            authorize(op, sid, target)
        req.update(task=a.task, value=getattr(a, "value", None))
    elif op == "pool":
        indices(a.reserve)
        indices(a.unreserve)
        req.update(reserve=a.reserve, unreserve=a.unreserve)
    elif op == "config":
        settings(a.items)
        req.update(items=a.items)
    elif op == "stop":
        req.update(now=a.now)
    return request(root, req, 10 if a.timeout is None else a.timeout)


def main(argv):
    try:
        args = parse(argv)
        result = execute(args)
    except KeyboardInterrupt:
        return 0
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        result = dict(ok=False, msg=f"操作失败：{exc}")
    if isinstance(result, int):
        return result
    ok = result.get("ok", True)
    if "--json" in argv[:argv.index("--") if "--" in argv else len(argv)]:
        print(json.dumps(result, ensure_ascii=False))
    elif "msg" in result:
        print(result["msg"], file=sys.stdout if ok else sys.stderr)
    else:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))

