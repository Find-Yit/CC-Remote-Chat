#!/usr/bin/env python3
"""codexctl：Codex 任务控制层（不调用任何大模型）。用法见 `codexctl help`。

子命令：start / ps / show / answer / approve / steer / queue / interrupt / stop / resume / handoff / wait / rework /
        watch / feeds
全局目录：$CODEXD_HOME（默认 ~/.codexd）：registry.jsonl、events.jsonl、events.seq、wait.cursor、policy.toml
任务目录：<task_dir>/run/ 下的文件约定见 README.md
退出码：0 成功；2 参数/文件错误；3 被拒绝（上限、已在运行、已决定等）；124 wait 超时。
"""
import argparse
import contextlib
import fcntl
import glob
import json
import os
import re
import signal
import subprocess
import sys
import time

HERE = os.path.dirname(os.path.realpath(__file__))
sys.path.insert(0, HERE)
import common as C  # noqa: E402
from common import CtlError  # noqa: E402

try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass


def envf(name, default):
    try:
        return float(os.environ.get(name, default))
    except ValueError:
        return float(default)


# ================================================================ 登记表与任务定位
def registry_entries():
    """按 task_dir 去重（保留最后一次），保持首次登记顺序。实现在 common.py（驱动也要登记）。"""
    return C.registry_entries()


# wait 的监督循环（自动续接/交接/标失联）不是 Claude 会话的操作：期间不记 claude_session_id
_AUTO = {"on": False}


def current_claude_session():
    return None if _AUTO["on"] else C.claude_session_id()


def register(td):
    """登记任务；当前 Claude 会话（CLAUDE_CODE_SESSION_ID）并进该任务的 claude_session_ids。"""
    C.register_task(td, claude_session_id=current_claude_session())


def note_claude_session(td):
    """带任务的子命令都调用：把当前 Claude 会话并进 registry 里该任务的 claude_session_ids。
    只补已登记或已有 run/ 的任务（只有 task.md 的目录由 start 登记）；失败只警告，不影响命令本身。"""
    sid = current_claude_session()
    if not sid:
        return
    try:
        C.register_task(td, claude_session_id=sid, create=os.path.isdir(C.run_dir(td)))
    except Exception as e:
        print(f"警告：登记 Claude 会话失败：{e!r}", file=sys.stderr)


DEFAULT_BY = os.environ.get("CODEXD_BY") or "Claude"
USER_BY = "用户"   # --by 用户 = 用户本人（经 CC Remote Chat 等）发的话：decisions.md 记 U 条目，ctl 文件名带 -user


def is_user_by(by):
    return (by or "").strip() == USER_BY


def unpad_user(msg, user=True):
    """CC Remote Chat 发以 @ / - 开头的消息时会在前面补一个空格（免得被当成选项或 @文件）。
    --by 用户 的消息送达和写 U 条目前去掉这个空格：只去一个，且只在第二个字符是 @ 或 - 时。"""
    if user and isinstance(msg, str) and len(msg) >= 2 and msg[0] == " " and msg[1] in "@-":
        return msg[1:]
    return msg


def feed_cmd(td, kind, text="", by=None, actor="commander", **extra):
    """codexctl 侧写 feed.jsonl（指挥者的操作，带决定人 by）。失败只警告，不影响命令本身。"""
    try:
        try:
            st = C.read_state(td, missing_ok=True) or {}
        except CtlError:
            st = {}
        if by is not None:
            extra["by"] = by
        sid = current_claude_session()
        if sid and "claude_session_id" not in extra:
            extra["claude_session_id"] = sid
        pol = {}
        try:
            pol = C.load_policy().get("feed") or {}
        except CtlError:
            pass
        body, n, cut = C.clip_text(text or "", int(pol.get("max_text_chars", 20000)))
        if cut:
            extra.update(chars=n, truncated=True)
        C.feed_append(td, actor, kind, body, task=tid(td), round=st.get("round"), turn_id=st.get("turn_id"),
                      thread_id=st.get("thread_id"), extra=extra)
    except Exception as e:
        print(f"警告：写 feed.jsonl 失败：{e!r}", file=sys.stderr)


def resolve_task(arg):
    """<task> 可以是任务目录路径，也可以是登记表里的任务名（目录名）。"""
    if not arg:
        raise CtlError("缺少任务参数")
    if os.path.isdir(arg):
        td = os.path.realpath(arg)
        if not os.path.isdir(C.run_dir(td)) and not os.path.isfile(os.path.join(td, "task.md")):
            raise CtlError(f"{td} 不是任务目录（没有 task.md，也没有 run/）")
        note_claude_session(td)
        return td
    if "/" in arg:
        raise CtlError(f"任务目录不存在：{arg}")
    hits = [e for e in registry_entries() if e.get("task_id") == arg]
    if not hits:
        raise CtlError(f"找不到任务 {arg!r}：它不是目录，也不在登记表 {C.home_path('registry.jsonl')} 中"
                       "（codexctl ps --all 查看已登记任务）")
    if len(hits) > 1:
        raise CtlError(f"任务名 {arg!r} 对应多个目录，请改用路径：\n  " + "\n  ".join(e["task_dir"] for e in hits))
    td = hits[0]["task_dir"]
    if not os.path.isdir(td):
        raise CtlError(f"任务 {arg!r} 已登记但目录不存在：{td}")
    note_claude_session(td)
    return td


def tid(td):
    return os.path.basename(td)


@contextlib.contextmanager
def task_lock(td, blocking=True, timeout=30):
    """同一任务的启动/续接/交接/失联标记互斥（run/.ctl.lock）。blocking=False 拿不到锁时 yield False。"""
    os.makedirs(C.run_dir(td), exist_ok=True)
    f = open(os.path.join(C.run_dir(td), ".ctl.lock"), "a")
    got = False
    try:
        t_end = time.time() + (timeout if blocking else 0)
        while True:
            try:
                fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
                got = True
                break
            except BlockingIOError:
                if time.time() >= t_end:
                    break
                time.sleep(0.2)
        if not got and blocking:
            raise CtlError(f"任务 {tid(td)} 正被另一个 codexctl 操作占用（{timeout} 秒内没拿到锁），稍后再试")
        yield got
    finally:
        if got:
            fcntl.flock(f, fcntl.LOCK_UN)
        f.close()


# ================================================================ 驱动存活判定
def read_driver_json(td):
    p = os.path.join(C.run_dir(td), "driver.json")
    try:
        with open(p, encoding="utf-8") as f:
            d = json.load(f)
        return d if isinstance(d, dict) else None
    except (OSError, json.JSONDecodeError):
        return None


def driver_candidates(td, st):
    dj = read_driver_json(td) or {}
    cands = []
    st = st or {}
    if st.get("driver_pid"):
        cands.append({"pid": st.get("driver_pid"), "start": st.get("driver_start"),
                      "host": st.get("driver_host") or dj.get("host"),
                      "boot_id": st.get("driver_boot_id") or dj.get("boot_id"),
                      "slurm_job": st.get("driver_slurm_job") or dj.get("slurm_job"),
                      "pgid": st.get("driver_pgid") or st.get("driver_pid"), "src": "state.json"})
    if dj.get("pid") and not any(c["pid"] == dj["pid"] and str(c["start"]) == str(dj.get("start")) for c in cands):
        cands.append({"pid": dj.get("pid"), "start": dj.get("start"), "host": dj.get("host"),
                      "boot_id": dj.get("boot_id"), "slurm_job": dj.get("slurm_job"),
                      "pgid": dj.get("pgid") or dj.get("pid"), "src": "driver.json"})
    return cands


def heartbeat_age(td, st):
    best = None
    for k in ("heartbeat_at", "updated_at", "last_event_at"):
        d = C.parse_iso((st or {}).get(k))
        if d and (best is None or d > best):
            best = d
    try:
        m = os.path.getmtime(os.path.join(C.run_dir(td), "state.json"))
        if best is None or m > best.timestamp():
            return time.time() - m
    except OSError:
        pass
    return None if best is None else time.time() - best.timestamp()


def driver_lock(td):
    return os.path.join(C.run_dir(td), ".driver.lock")


def driver_alive(td, lv):
    """stop 用：锁仍被持有，或 pid + 启动时间吻合（±2 秒），都算驱动还在。"""
    return C.lock_held(driver_lock(td)) or C.pid_matches(lv.get("pid"), lv.get("start"))


def liveness(td, st, policy=None):
    """返回 dict：state = alive_local | alive_remote | dead | unverified | unknown；
    dead 时 cause（中文一句话）和 migration（看起来是作业迁移/节点重启，允许自动续接）。"""
    me = C.host_info()
    cands = driver_candidates(td, st)
    stale_min = float(((policy or {}).get("lost") or {}).get("heartbeat_stale_minutes", 10))
    if not cands:
        age = heartbeat_age(td, st)
        if age is not None and age > stale_min * 60:
            return {"state": "unverified", "cause": f"state.json 没有驱动 pid，且 {C.fmt_duration(age)} 没更新"}
        return {"state": "unknown", "cause": "state.json 没有驱动 pid（可能还在启动）"}
    deads, unver = [], []
    for c in cands:
        host = C.short_host(c["host"]) if c.get("host") else me["host"]
        if host == me["host"]:
            # 先查锁（同一台机器上最可靠：驱动运行期间一直持有），再看启动时间，最后才看开机标识
            if C.lock_held(driver_lock(td)) or C.pid_matches(c["pid"], c["start"]):
                return {"state": "alive_local", "pid": int(c["pid"]), "pgid": int(c.get("pgid") or c["pid"]),
                        "start": str(c["start"]), "host": host}
            if c.get("boot_id") and me["boot_id"] and c["boot_id"] != me["boot_id"]:
                deads.append((c, f"节点 {host} 已重启，驱动不在了", True))
                continue
            job = c.get("slurm_job")
            if job and job != me["slurm_job"] and C.slurm_job_state(job) == "ended":
                deads.append((c, f"驱动所在的 Slurm 作业 {job} 已结束（像是作业到期后换了新作业）", True))
            else:
                where = f"作业 {job} 仍在" if job else ("不在 Slurm 作业里" if C.slurm_available() else "本机")
                deads.append((c, f"驱动进程 {c['pid']} 已退出（{where}），可能被内存超限杀掉或程序出错", False))
        else:
            js = C.slurm_job_state(c.get("slurm_job"))
            if js == "ended":
                deads.append((c, f"驱动在 {host} 上，其 Slurm 作业 {c.get('slurm_job')} 已结束", True))
            elif js == "alive":
                return {"state": "alive_remote", "pid": c["pid"], "host": host,
                        "cause": f"驱动在 {host} 的作业 {c.get('slurm_job')} 里"}
            else:
                age = heartbeat_age(td, st)
                if age is not None and age > stale_min * 60:
                    unver.append(f"驱动在 {host} 上，本机无法核对进程，状态已 {C.fmt_duration(age)} 没更新")
                else:
                    return {"state": "alive_remote", "pid": c["pid"], "host": host,
                            "cause": f"驱动在 {host} 上（心跳正常）"}
    if unver:
        return {"state": "unverified", "cause": unver[0]}
    c, cause, mig = deads[0]
    return {"state": "dead", "cause": cause, "migration": all(d[2] for d in deads), "pid": c["pid"]}


def is_running(lv):
    return lv["state"] in ("alive_local", "alive_remote")


def count_running(policy, exclude=None):
    n = []
    for e in registry_entries():
        td = e["task_dir"]
        if td == exclude or not os.path.isdir(td):
            continue
        try:
            st = C.read_state(td, missing_ok=True)
        except CtlError:
            continue
        if st and st.get("status") in C.ACTIVE_STATUSES and is_running(liveness(td, st, policy)):
            n.append(tid(td))
    return n


def check_concurrency(policy, td):
    lim = int(policy["concurrency"]["max_running"])
    running = count_running(policy, exclude=td)
    if len(running) >= lim:
        raise CtlError(f"同时运行的任务已达上限 {lim}（{', '.join(running)}）；等其中一个结束，"
                       f"或改 {C.home_path('policy.toml')} 的 max_running", code=3)


# ================================================================ 启动驱动
def driver_path():
    p = os.environ.get("CODEXD_DRIVER") or os.path.join(HERE, "codex_drive.py")
    if not os.path.isfile(p):
        raise CtlError(f"驱动程序不存在：{p}（驱动尚未安装？可用环境变量 CODEXD_DRIVER 指定）")
    return p


def load_msg(s, what="消息"):
    if s is None:
        return None
    if s.startswith("@"):
        p = s[1:]
        try:
            with open(p, encoding="utf-8") as f:
                s = f.read()
        except OSError as e:
            raise CtlError(f"读不了{what}文件 {p}：{e}")
    if not s.strip():
        raise CtlError(f"{what}为空")
    return s


def launch_after_feed(td, mode, drv_args, wd, kind, text, by, **extra):
    """先写 commander 的 start / resume / handoff 记录，再拉起驱动：feed 里这条一定排在驱动的任何记录之前。
    驱动的 pid / 主机在驱动自己的 start 记录里。拉起失败时补一条 driver 的 error 记录。"""
    feed_cmd(td, kind, text, by=by, **extra)
    try:
        return launch(td, mode, drv_args, wd)
    except CtlError as e:
        feed_cmd(td, "error", f"驱动没能启动：{e}", actor="driver", source="codexctl", fatal=True)
        raise


def launch(td, mode, drv_args, workdir):
    """脱离启动驱动（自成一个会话 / 进程组，stdin 接 /dev/null），写 run/driver.json，确认进程起来后返回 driver.json 内容。
    驱动的环境去掉父代理会话变量（CLAUDECODE、CLAUDE_CODE_* 等），不额外加 OMP/MKL 之类（要加写 policy [env]）。"""
    drv = driver_path()
    run = C.run_dir(td)
    os.makedirs(run, exist_ok=True)
    if not os.path.isdir(workdir):
        raise CtlError(f"工作目录不存在：{workdir}")
    bad = C.workdir_problem(workdir)
    if bad:
        raise CtlError(bad, code=2)
    cmd = [sys.executable, drv, td] + drv_args
    env = C.clean_env(extra={"PYTHONUNBUFFERED": "1", "CODEXD_HOME": C.codexd_home()})
    env.pop("CODEXD_TASK_DIR", None)
    logp = os.path.join(run, "driver.log")
    with open(logp, "ab") as log:
        log.write(f"\n==== {C.now_iso()} codexctl {mode}: {' '.join(cmd[1:])} ====\n".encode())
        log.flush()
        try:
            p = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT,
                                 cwd=workdir, env=env, start_new_session=True, close_fds=True)
        except OSError as e:
            try:
                st = C.read_state(td, missing_ok=True) or {}
                st.update({"status": "failed", "error": {"class": "driver_start_failed", "message": str(e)}})
                C.write_state(td, st)
            except CtlError:
                pass
            raise CtlError(f"启动驱动失败：{e}")
    start = C.proc_starttime(p.pid)
    dj = {"pid": p.pid, "pgid": p.pid, "start": start, **C.host_info(), "launched_at": C.now_iso(),
          "mode": mode, "workdir": workdir, "argv": cmd[1:]}
    C.atomic_write_json(os.path.join(run, "driver.json"), dj)
    C.append_line(os.path.join(run, "launches.jsonl"), json.dumps(dj, ensure_ascii=False))
    t_end = time.time() + envf("CODEXD_START_CHECK", 3)
    while time.time() < t_end and p.poll() is None:
        time.sleep(0.1)
    rc = p.poll()
    try:
        st = C.read_state(td, missing_ok=True) or {}
    except CtlError:
        st = {}
    # 驱动已经写过自己的状态（driver_pid 是这个进程）再退出，属于正常的快速结束（如立即熔断），不算启动失败
    wrote = st.get("driver_pid") == p.pid and st.get("status") not in (None, "starting")
    if rc is not None and rc != 0 and not wrote:
        tail = "\n    ".join(C.tail_lines(logp, 8))
        if st.get("status") == "starting":
            st["status"] = "failed"
            st["error"] = {"class": "driver_start_failed", "message": f"驱动启动后立即退出，退出码 {rc}"}
            C.write_state(td, st)
        C.append_events_log(td, "start_failed", f"驱动启动后立即退出 rc={rc}")
        raise CtlError(f"驱动启动后立即退出（退出码 {rc}），driver.log 最后几行：\n    {tail}")
    C.append_events_log(td, mode, f"驱动已启动 pid={p.pid} host={dj['host']} 参数：{' '.join(drv_args)[:200]}")
    return dj


def archive_stale_ctl(td, why):
    """启动/续接/交接前（持 task_lock、确认没有驱动在跑）把残留的 ctl/stop、ctl/interrupt 归档为 ctl/done/stale-*：
    它们是给已经不在的驱动的，留着会让新驱动一起来就被停掉/打断。插话和排队消息保留（续接后照常送达）。"""
    d = os.path.join(C.run_dir(td), "ctl")
    out = []
    for name in ("stop", "interrupt"):
        p = os.path.join(d, name)
        if not os.path.isfile(p):
            continue
        os.makedirs(os.path.join(d, "done"), exist_ok=True)
        dst = os.path.join(d, "done", f"stale-{stamp()}-{name}")
        try:
            t = time.strftime("%F %T", time.localtime(os.path.getmtime(p)))
            os.replace(p, dst)
        except OSError:
            continue
        out.append(f"{'停止' if name == 'stop' else '打断'}请求（投放于 {t}）")
        C.append_events_log(td, "ctl_stale", f"{why}前作废残留的 {name}（投放于 {t}，当时的驱动已不在），已移到 ctl/done/{os.path.basename(dst)}")
    return out


def note_stale(items):
    if items:
        print(f"注意：已作废残留的{'、'.join(items)}——它们是给已经不在的驱动的，不会作用于新驱动")


SANDBOX_MODES = ("read-only", "workspace-write", "danger-full-access")
APPROVAL_POLICIES = ("untrusted", "on-request", "never")
APPROVALS_REVIEWERS = ("user", "auto_review")   # 谁来批 Codex 的越权请求：user = 每次都问用户，auto_review = Codex 自带的自动审查


def drv_common_args(model, effort, workdir, prompt=None, plan_only=False, sandbox=None, approval=None, reviewer=None):
    a = []
    if model:
        a += ["--model", model]
    if effort:
        a += ["--effort", effort]
    if sandbox:
        a += ["--sandbox", sandbox]
    if approval:
        a += ["--approval", approval]
    if reviewer:
        a += ["--approvals-reviewer", reviewer]
    if plan_only:
        a += ["--plan-only"]
    if prompt is not None:
        a += ["--prompt", prompt]
    a += ["--workdir", workdir]
    return a


def fresh_state_fields(st):
    st.update({"status": "starting", "driver_pid": None, "driver_start": None, "turn_id": None,
               "current": "驱动启动中", "last_event_at": C.now_iso()})
    for k in ("driver_host", "driver_boot_id", "driver_slurm_job", "driver_pgid", "heartbeat_at", "lost"):
        st.pop(k, None)
    return st


# ================================================================ start
def cmd_start(a):
    td = os.path.realpath(a.task_dir)
    if not os.path.isdir(td):
        raise CtlError(f"任务目录不存在：{a.task_dir}")
    if not os.path.isfile(os.path.join(td, "task.md")):
        raise CtlError(f"缺少 {td}/task.md，先写任务卡")
    policy = C.load_policy()
    driver_path()
    workdir = os.path.realpath(a.workdir or os.getcwd())
    bad = C.workdir_problem(workdir)
    if bad:
        raise CtlError(bad, code=2)
    prompt = a.prompt
    if prompt and prompt.startswith("@"):
        load_msg(prompt, "提示")
        prompt = "@" + os.path.realpath(prompt[1:])
    with task_lock(td):
        old = C.read_state(td, missing_ok=True)
        if old:
            lv = liveness(td, old, policy)
            if is_running(lv):
                raise CtlError(f"任务 {tid(td)} 的驱动仍在运行（{lv.get('host')} pid {lv.get('pid')}）", code=3)
            if old.get("thread_id") and not a.force:
                raise CtlError(f"任务 {tid(td)} 已有会话（status={old.get('status')}，第 {old.get('round')} 轮）。"
                               "续接原会话用 codexctl resume，开新会话用 codexctl handoff；确定要丢掉上下文重开加 --force", code=3)
        check_concurrency(policy, td)
        register(td)
        stale = archive_stale_ctl(td, "启动")
        st = dict(old or {})
        if old and old.get("thread_id"):
            obsolete_old_questions(td, st, "start --force 丢掉旧会话重开")
        st.update({"task_id": tid(td), "round": int((old or {}).get("round") or 0), "thread_id": None,
                   "model": a.model, "effort": a.effort, "sandbox": a.sandbox, "approval_policy": a.approval,
                   "approvals_reviewer": a.approvals_reviewer,
                   "plan_only": bool(a.plan_only), "workdir": workdir, "started_at": C.now_iso(),
                   "error": None, "consecutive_failures": 0, "pending_questions": [], "pending_approvals": [],
                   "summary": None, "outcome": None, "files_modified": []})
        for k in ("profile", "channel_profile", "sqlite_home", "codex_home", "report_protocol", "effective_sandbox",
                  "effective_network_access", "effective_approval_policy", "effective_approvals_reviewer"):
            st.pop(k, None)
        fresh_state_fields(st)
        C.write_state(td, st)
        ptxt = a.prompt or ""
        if ptxt.startswith("@"):
            ptxt = f"（提示文件 {prompt[1:]}）\n" + (load_msg(a.prompt, "提示") or "")
        dj = launch_after_feed(td, "start", drv_common_args(a.model, a.effort, workdir, prompt, a.plan_only,
                                                             a.sandbox, a.approval, a.approvals_reviewer), workdir,
                               "start", ptxt or f"按任务卡 {td}/task.md 执行", a.by, model=a.model, effort=a.effort,
                               sandbox=a.sandbox, approval_policy=a.approval,
                               approvals_reviewer=a.approvals_reviewer, plan_only=bool(a.plan_only),
                               workdir=workdir, force=bool(a.force))
    C.append_event(td, "started", f"已启动（pid {dj['pid']}@{dj['host']}）")
    print(f"已启动任务 {tid(td)}：驱动 pid {dj['pid']}（{dj['host']}），日志 {C.run_dir(td)}/driver.log")
    note_stale(stale)
    return 0


def obsolete_old_questions(td, st, why):
    """start --force 开的新会话不认识旧会话的问题：未答的标为作废（不再算待答、不再让新会话等它），
    已答未送达的答案记为已送达（不再塞进新会话首轮）。handoff 不作废——交接包会列出待答问题，答案照常送达。"""
    run = C.run_dir(td)
    dl = list(st.get("delivered_answers") or [])
    ver = dict(st.get("delivered_answer_ids") or {})
    n_obs = 0
    for p in glob.glob(os.path.join(run, "questions", "Q*.json")):
        q = os.path.basename(p)[:-5]
        ap = os.path.join(run, "answers", q + ".json")
        if os.path.exists(ap):
            try:
                a = C.read_json(ap, "回答文件")
            except CtlError:
                a = {}
            if q not in dl:
                dl.append(q)
            ver[q] = str(a.get("decision_id") or a.get("answered_at") or "")
            continue
        try:
            rec = C.read_json(p, "问题文件")
        except CtlError:
            continue
        if isinstance(rec, dict) and not rec.get("obsolete"):
            rec.update({"obsolete": True, "obsoleted_at": C.now_iso(), "obsoleted_by": why})
            C.atomic_write_json(p, rec)
            n_obs += 1
    st["delivered_answers"], st["delivered_answer_ids"] = dl, ver
    if n_obs:
        C.append_events_log(td, "questions_obsolete", f"{why}：作废 {n_obs} 个未答的旧问题")


# ================================================================ resume / handoff
def do_resume(td, prompt, policy, auto=False, force=False, why="", by=None, kind="resume", reset_failures=False):
    """调用方持有 task_lock。"""
    driver_path()
    st = C.read_state(td)
    lv = liveness(td, st, policy)
    if is_running(lv):
        raise CtlError(f"任务 {tid(td)} 的驱动仍在运行（{lv.get('host')} pid {lv.get('pid')}），不需要续接", code=3)
    err = st.get("error") or {}
    if err.get("class") == "usage_limit" and not force:
        r = C.parse_iso(err.get("reset_at"))
        if r and r.timestamp() > time.time():
            raise CtlError(f"额度要到 {r.strftime('%F %H:%M')} 才恢复（到点后 codexctl wait 会按策略自动续接）；"
                           "确定现在就试加 --force", code=3)
    if not st.get("thread_id"):
        raise CtlError(f"任务 {tid(td)} 的 state.json 里没有会话 id（thread_id），无法续接原会话；用 codexctl handoff 开新会话", code=3)
    check_concurrency(policy, td)
    register(td)
    workdir = st.get("workdir") or (read_driver_json(td) or {}).get("workdir") or os.getcwd()
    bad = C.workdir_problem(workdir)
    if bad:
        raise CtlError(bad, code=2)
    prev = st.get("status")
    stale = archive_stale_ctl(td, "自动续接" if auto else "续接")
    fresh_state_fields(st)
    if auto:
        st["auto_resume_count"] = int(st.get("auto_resume_count") or 0) + 1
        if reset_failures:   # 额度恢复后的自动续接：额度用完不算失败，计数清零
            st["consecutive_failures"] = 0
    else:
        st["consecutive_failures"] = 0   # 人工放行：熔断计数清零
        st["auto_resume_count"] = 0
        st["error"] = None
    st["resumed_from"] = prev
    C.write_state(td, st)
    args = ["--resume"] + drv_common_args(st.get("model"), st.get("effort"), workdir, prompt,
                                          sandbox=st.get("sandbox"), approval=st.get("approval_policy"),
                                          reviewer=st.get("approvals_reviewer"))
    if kind == "resume":
        ptxt = prompt or ""
        if ptxt.startswith("@"):
            ptxt = f"（提示文件 {ptxt[1:]}）\n" + (read_text(ptxt[1:]) or "")
        dj = launch_after_feed(td, "auto_resume" if auto else "resume", args, workdir, "resume", ptxt,
                               by or ("codexctl 自动" if auto else DEFAULT_BY), auto=auto, prev_status=prev,
                               why=why or None)
    else:
        dj = launch(td, "auto_resume" if auto else "resume", args, workdir)
    C.append_event(td, "auto_resume" if auto else "resumed",
                   f"{'自动' if auto else ''}续接（原状态 {prev}{'，' + why if why else ''}），pid {dj['pid']}@{dj['host']}")
    dj["stale_ctl"] = stale
    return dj


def cmd_resume(a):
    td = resolve_task(a.task)
    policy = C.load_policy()
    prompt = a.prompt
    if prompt:
        if prompt.startswith("@"):
            load_msg(prompt, "提示")
            prompt = "@" + os.path.realpath(prompt[1:])
    with task_lock(td):
        dj = do_resume(td, prompt, policy, force=a.force, by=a.by)
    print(f"已续接任务 {tid(td)}：驱动 pid {dj['pid']}（{dj['host']}）")
    note_stale(dj.get("stale_ctl"))
    return 0


# raw/ 格式（codex_drive.py 写，P1 按 codex 0.171 实测确认）：每行 {"t": 时间, "d": "<"收/">"发/"!"杂项, "m": JSON-RPC 消息}；
# Codex 消息是 item/completed 的 params.item{type:"agentMessage", id, text, phase}，命令是
# params.item{type:"commandExecution", id, command(字符串), exitCode, aggregatedOutput}。下划线写法保留给旧 exec 日志。
RAW_MSG_TYPES = ("agentMessage", "agent_message", "AgentMessage")
RAW_CMD_TYPES = ("commandExecution", "command_execution", "CommandExecution")


def _walk(o, depth=0):
    if depth > 8:
        return
    if isinstance(o, dict):
        yield o
        for v in o.values():
            if isinstance(v, (dict, list)):
                yield from _walk(v, depth + 1)
    elif isinstance(o, list):
        for v in o:
            yield from _walk(v, depth + 1)


def scan_raw(td, max_files=3, max_bytes=4 * 1024 * 1024):
    """从 raw/ 下最新的几个文件末尾取 Codex 消息和失败命令（容错：同时认 app-server 的驼峰和 exec 的下划线格式）。"""
    files = sorted(glob.glob(os.path.join(C.run_dir(td), "raw", "*")), key=lambda p: os.path.getmtime(p))
    files = [p for p in files if os.path.isfile(p)][-max_files:]
    msgs, cmds = {}, {}
    for p in files:
        for line in C.tail_lines(p, 0, max_bytes=max_bytes):
            line = line.strip()
            if not line.startswith("{"):
                continue
            try:
                o = json.loads(line)
            except json.JSONDecodeError:
                continue
            if isinstance(o, dict) and o.get("d") in (">", "!"):
                continue   # 驱动发出的请求/杂项不是 Codex 的输出
            for d in _walk(o):
                t = d.get("type")
                if t in RAW_MSG_TYPES and isinstance(d.get("text"), str) and d["text"].strip():
                    k = d.get("id") or d["text"][:80]
                    msgs.pop(k, None)
                    msgs[k] = d["text"].strip()
                elif t in RAW_CMD_TYPES:
                    ec = d.get("exitCode", d.get("exit_code"))
                    if isinstance(ec, int) and ec != 0:
                        cmd = d.get("command")
                        if isinstance(cmd, list):
                            cmd = " ".join(map(str, cmd))
                        out = d.get("aggregatedOutput", d.get("aggregated_output")) or ""
                        k = d.get("id") or str(cmd)
                        cmds.pop(k, None)
                        cmds[k] = (ec, str(cmd or ""), str(out))
    return list(msgs.values()), list(cmds.values())


def fit(text, max_tokens, keep="tail"):
    if C.estimate_tokens(text) <= max_tokens:
        return text
    lines = text.splitlines()
    out, used = [], 0
    seq = reversed(lines) if keep == "tail" else lines
    for ln in seq:
        t = C.estimate_tokens(ln) + 1
        if used + t > max_tokens:
            break
        out.append(ln)
        used += t
    if keep == "tail":
        out.reverse()
        return "（……前面省略，见原文件……）\n" + "\n".join(out)
    return "\n".join(out) + "\n（……后面省略，见原文件……）"


def read_text(p):
    try:
        with open(p, encoding="utf-8", errors="replace") as f:
            return f.read()
    except OSError:
        return None


def latest_report(td):
    best = None
    for p in glob.glob(os.path.join(C.run_dir(td), "codex_report.r*.md")):
        m = re.search(r"codex_report\.r(\d+)\.md$", p)
        if m and (best is None or int(m.group(1)) > best[0]):
            best = (int(m.group(1)), p)
    return best


def pending_questions(td):
    qd, ad = os.path.join(C.run_dir(td), "questions"), os.path.join(C.run_dir(td), "answers")
    out = []
    for p in sorted(glob.glob(os.path.join(qd, "Q*.json")), key=lambda x: int(re.sub(r"\D", "", os.path.basename(x)) or 0)):
        q = os.path.basename(p)[:-5]
        if not os.path.exists(os.path.join(ad, q + ".json")) and not question_obsolete(p):
            out.append(q)
    return out


def question_obsolete(p):
    try:
        rec = C.read_json(p, "问题文件")
    except CtlError:
        return False
    return isinstance(rec, dict) and bool(rec.get("obsolete"))


def build_handoff(td, st, n, reason, budget=15000):
    run = C.run_dir(td)
    budgets = {"task": 7000, "decisions": 2500, "report": 2500, "progress": 1000, "msgs": 1500, "cmds": 800}
    task = read_text(os.path.join(td, "task.md")) or "（task.md 不存在）"
    dec = read_text(os.path.join(td, "decisions.md")) or "（还没有 decisions.md）"
    rep = latest_report(td)
    rep_txt = read_text(rep[1]) if rep else None
    prog = "\n".join(C.tail_lines(os.path.join(run, "progress.log"), 80)) or "（无）"
    msgs, cmds = scan_raw(td)
    msg_txt = "\n\n".join(f"- {C.clip(m, 600)}" for m in msgs[-8:]) or "（raw/ 里没有找到 Codex 消息）"
    cmd_txt = "\n".join(f"- exit={ec} `{C.clip(c, 200)}`" + (f" → {C.clip(o[-200:], 200)}" if o.strip() else "")
                        for ec, c, o in cmds[-10:]) or "（没有失败的命令）"
    pend = pending_questions(td)
    files = [f"{td}/task.md", f"{td}/decisions.md", f"{run}/codex_report.r*.md（各轮汇报）", f"{run}/progress.log",
             f"{run}/events.log", f"{run}/raw/（完整 JSON-RPC 记录，只 grep 不要整读）",
             f"{run}/questions/ 与 {run}/answers/", f"{run}/handoff.r*.md（历次交接包）"]

    def assemble(scale):
        b = {k: int(v * scale) for k, v in budgets.items()}
        parts = [
            f"# 交接包：任务 {tid(td)}，第 {n} 轮起换新会话",
            f"- 生成时间：{C.now_iso()}；原因：{reason}",
            f"- 上一会话：thread_id={st.get('thread_id') or '无'}，做到第 {st.get('round')} 轮，"
            f"最后状态 {st.get('status')}",
            "- 这是同一任务的延续，不是新任务：先读完本文件，再核对磁盘实际状态，从断点继续，"
            "不重做已完成的步骤。task.md 的约束和 decisions.md 最新条目优先；两者冲突以较新的决定为准。",
            f"- 待答问题：{', '.join(pend) if pend else '无'}",
            "", "## 1. task.md 全文", fit(task, b["task"], keep="head"),
            "", "## 2. decisions.md", fit(dec, b["decisions"]),
            "", f"## 3. 最近一轮 Codex 汇报（{os.path.basename(rep[1]) if rep else '无'}）",
            fit(rep_txt, b["report"]) if rep_txt else "（还没有 codex_report）",
            "", "## 4. progress.log（最近）", fit(prog, b["progress"]),
            "", "## 5. 上一会话最后几条 Codex 消息", fit(msg_txt, b["msgs"]),
            "", "## 6. 上一会话失败的命令（最近 10 条）", fit(cmd_txt, b["cmds"]),
            "", "## 完整历史（需要时按路径去读，不要整读大文件）"] + [f"- {x}" for x in files]
        return "\n".join(parts) + "\n"

    scale = 1.0
    txt = assemble(scale)
    while C.estimate_tokens(txt) > budget and scale > 0.1:
        scale *= 0.8
        txt = assemble(scale)
    return txt


def do_handoff(td, policy, model, effort, reason, no_start=False, auto=False, by=None):
    """调用方持有 task_lock。返回 (交接包路径, driver.json 或 None)。"""
    st = C.read_state(td)
    if is_running(liveness(td, st, policy)):
        raise CtlError(f"任务 {tid(td)} 的驱动仍在运行，先 codexctl stop 再交接", code=3)
    n = int(st.get("round") or 0) + 1
    while os.path.exists(os.path.join(C.run_dir(td), f"handoff.r{n}.md")):
        n += 1
    txt = build_handoff(td, st, n, reason)
    hp = os.path.join(C.run_dir(td), f"handoff.r{n}.md")
    C.atomic_write_text(hp, txt)
    C.append_events_log(td, "handoff", f"生成交接包 {os.path.basename(hp)}（约 {C.estimate_tokens(txt)} token），原因：{reason}")
    if no_start:
        feed_cmd(td, "handoff", reason, by=by or ("codexctl 自动" if auto else DEFAULT_BY), package=hp,
                 auto=auto, started=False)
        return hp, None
    driver_path()
    check_concurrency(policy, td)
    register(td)
    stale = archive_stale_ctl(td, "交接")
    if not auto:
        note_stale(stale)
    hist = list(st.get("handoff_history") or [])
    hist.append({"from_thread": st.get("thread_id"), "round": st.get("round"), "package": hp, "time": C.now_iso(),
                 "reason": reason})
    workdir = st.get("workdir") or (read_driver_json(td) or {}).get("workdir") or os.getcwd()
    bad = C.workdir_problem(workdir)
    if bad:
        raise CtlError(bad, code=2)
    st.update({"handoff_history": hist, "thread_id": None, "error": None,
               "consecutive_failures": 0, "model": model or st.get("model"), "effort": effort or st.get("effort")})
    for k in ("sqlite_home", "codex_home"):
        st.pop(k, None)
    fresh_state_fields(st)
    C.write_state(td, st)
    dj = launch_after_feed(td, "auto_handoff" if auto else "handoff",
                           drv_common_args(st.get("model"), st.get("effort"), workdir, "@" + hp,
                                           sandbox=st.get("sandbox"), approval=st.get("approval_policy"),
                                           reviewer=st.get("approvals_reviewer")), workdir,
                           "handoff", reason, by or ("codexctl 自动" if auto else DEFAULT_BY), package=hp,
                           auto=auto, started=True)
    C.append_event(td, "auto_handoff" if auto else "handoff",
                   f"已用交接包 {os.path.basename(hp)} 开新会话（{reason}）")
    return hp, dj


def cmd_handoff(a):
    td = resolve_task(a.task)
    policy = C.load_policy()
    with task_lock(td):
        hp, dj = do_handoff(td, policy, a.model, a.effort, a.reason or "人工交接（原会话不能续接）",
                            no_start=a.no_start, by=a.by)
    tok = C.estimate_tokens(read_text(hp) or "")
    print(f"交接包：{hp}（约 {tok} token）")
    if dj:
        print(f"已用新会话启动：驱动 pid {dj['pid']}（{dj['host']}）")
    return 0


# ================================================================ ps / show
def status_label(st, policy):
    s = st.get("status") or "?"
    err = st.get("error") or {}
    cls = err.get("class") if isinstance(err, dict) else None
    thr = int(policy["circuit"]["max_consecutive_failures"])
    cf = int(st.get("consecutive_failures") or 0)
    if cls == "circuit_open" or (s == "failed" and cf >= thr):
        return f"{s}·熔断({cf}连败)"
    if cls == "usage_limit":
        return f"{s}·额度(至{C.ts_short(err.get('reset_at'))})"
    if cls and s in ("failed", "lost", "blocked"):
        return f"{s}·{cls}"
    if s in C.ACTIVE_STATUSES and cf:
        return f"{s}·重试{cf}"
    return s


def lost_mark(td, st, policy):
    if st.get("status") == "lost":
        return "失联"
    if st.get("status") not in C.ACTIVE_STATUSES:
        return ""
    lv = liveness(td, st, policy)
    return {"dead": "失联!", "unverified": "疑似失联", "alive_remote": f"在{lv.get('host')}",
            "unknown": "未知"}.get(lv["state"], "")


def elapsed(td, st):
    dj = read_driver_json(td) or {}
    t0 = C.parse_iso(dj.get("launched_at")) or C.parse_iso(st.get("started_at"))
    if not t0:
        return None
    if st.get("status") in C.ACTIVE_STATUSES:
        return time.time() - t0.timestamp()
    t1 = C.parse_iso(st.get("updated_at"))
    return (t1.timestamp() - t0.timestamp()) if t1 else None


def model_label(st):
    m = st.get("model") or "默认"
    e = st.get("effort")
    return f"{m}{'/' + e if e else ''}"


def cmd_ps(a):
    policy = C.load_policy()
    rows = []
    for e in registry_entries():
        td = e["task_dir"]
        name = tid(td)
        if not os.path.isdir(td):
            if a.all:
                rows.append([name, "目录不存在", "", "", "", "", td, ""])
            continue
        try:
            st = C.read_state(td, missing_ok=True)
        except CtlError:
            rows.append([name, "state损坏", "", "", "", "", f"{td}/run/state.json 不是合法 JSON", ""])
            continue
        if st is None:
            rows.append([name, "无状态", "", "", "", "", "run/state.json 不存在", ""])
            continue
        pend = pending_questions(td)
        upd = C.parse_iso(st.get("updated_at"))
        recent = upd and time.time() - upd.timestamp() < 86400
        if not a.all and st.get("status") not in C.ACTIVE_STATUSES and not pend and not recent:
            continue
        err = st.get("error") if isinstance(st.get("error"), dict) else {}
        last = st.get("current") if st.get("status") in C.ACTIVE_STATUSES else (
            st.get("summary") or err.get("message") or st.get("current"))
        if isinstance(last, list):
            last = " ".join(map(str, last))
        pa = pending_approvals(td) if st.get("status") in C.ACTIVE_STATUSES else []
        np_ = (str(len(pend)) if pend else "") + (f"+{len(pa)}审批" if pa else "")
        rows.append([name, status_label(st, policy), str(st.get("round") or 0), C.fmt_duration(elapsed(td, st)),
                     model_label(st), np_, C.clip(last or "", 44), lost_mark(td, st, policy)])
    hdr = ["任务", "状态", "轮次", "已运行", "模型", "待答", "最近在做/摘要", "失联"]
    if not rows:
        print("（没有" + ("" if a.all else "运行中或 24 小时内有变化的") + "任务；codexctl ps --all 看全部）")
        return 0
    rows = [[C.clip(r[0], 26)] + r[1:] for r in rows]
    w = [max(C.disp_width(str(r[i])) for r in rows + [hdr]) for i in range(len(hdr))]
    for r in [hdr] + rows:
        print("  ".join(C.pad(str(r[i]), w[i]) for i in range(len(hdr))).rstrip())
    return 0


def fmt_question(q, qid, limit=8):
    out = []
    bl = q.get("blocking")
    tag = "阻塞" if bl or bl is None else "不阻塞"
    out.append(f"{qid} [{tag}，第{q.get('round', '?')}轮] {C.clip(q.get('question', ''), 300)}")
    opts = q.get("options") or []
    for o in opts[:4]:
        out.append(f"    {C.clip(o, 160)}")
    if len(opts) > 4:
        out.append(f"    （另有 {len(opts) - 4} 个选项）")
    rec = [f"推荐：{q.get('recommend')}"] if "recommend" in q else []
    if q.get("why"):
        rec.append(f"理由：{C.clip(q['why'], 120)}")
    if q.get("impact"):
        rec.append(f"影响：{C.clip(q['impact'], 120)}")
    if rec:
        out.append("    " + "；".join(rec))
    return out[:limit]


def cmd_show(a):
    td = resolve_task(a.task)
    policy = C.load_policy()
    st = C.read_state(td)
    lv = liveness(td, st, policy) if st.get("status") in C.ACTIVE_STATUSES else None
    L = []
    L.append(f"任务：{tid(td)}（{td}）")
    drv = "-"
    if lv:
        drv = {"alive_local": f"pid {lv.get('pid')}@{lv.get('host')} 存活", "alive_remote": lv.get("cause", ""),
               "dead": f"已不在：{lv.get('cause')}", "unverified": f"无法核对：{lv.get('cause')}",
               "unknown": lv.get("cause", "")}[lv["state"]]
    elif st.get("driver_pid"):
        drv = f"pid {st.get('driver_pid')}（已结束）"
    L.append(f"状态：{status_label(st, policy)}  第 {st.get('round') or 0} 轮  已运行 {C.fmt_duration(elapsed(td, st))}  驱动：{drv}")
    L.append(f"模型：{model_label(st)}{'  只做计划' if st.get('plan_only') else ''}  工作目录：{st.get('workdir') or '-'}")
    L.append(f"沙箱：{st.get('sandbox') or '沿用 Codex 配置'}{('（实际 ' + st['effective_sandbox'] + '）') if st.get('effective_sandbox') else ''}"
             f"  审批：{st.get('approval_policy') or '沿用 Codex 配置'}"
             f"{('（实际 ' + st['effective_approval_policy'] + '）') if st.get('effective_approval_policy') else ''}"
             f"  审查：{st.get('approvals_reviewer') or '沿用 Codex 配置'}"
             f"{('（实际 ' + st['effective_approvals_reviewer'] + '）') if st.get('effective_approvals_reviewer') else ''}")
    L.append(f"会话：thread {st.get('thread_id') or '-'}  turn {st.get('turn_id') or '-'}")
    L.append(f"时间：开始 {C.ts_short(st.get('started_at'))}  更新 {C.ts_short(st.get('updated_at'))}  最近事件 {C.ts_short(st.get('last_event_at'))}")
    L.append(f"当前：{C.clip(st.get('current') or '-', 200)}")
    err = st.get("error")
    if err:
        if isinstance(err, dict):
            L.append(f"错误：{err.get('class')}：{C.clip(err.get('message') or '', 160)}"
                     + (f"  恢复时间 {err.get('reset_at')}" if err.get("reset_at") else ""))
        else:
            L.append(f"错误：{C.clip(err, 200)}")
    L.append(f"连续失败：{st.get('consecutive_failures') or 0}（熔断阈值 {policy['circuit']['max_consecutive_failures']}）"
             + (f"  自动续接次数 {st.get('auto_resume_count')}" if st.get("auto_resume_count") else ""))
    if st.get("lost"):
        L.append(f"失联：{C.clip(st['lost'].get('cause'), 200)}（{C.ts_short(st['lost'].get('detected_at'))}）"
                 + ("；待 codexctl wait 判断：所在作业已结束就按策略自动续接，否则唤醒" if st["lost"].get("pending")
                    and st.get("status") == "lost" else ""))
    if st.get("outcome") or st.get("summary"):
        summ = st.get("summary")
        if isinstance(summ, list):
            summ = " ".join(map(str, summ))
        L.append(f"结果：{st.get('outcome') or '-'}  摘要：{C.clip(summ or '-', 300)}")
    fm = st.get("files_modified") or []
    if fm:
        L.append(f"改动文件 {len(fm)} 个：{C.clip(', '.join(map(str, fm[:6])), 200)}")
    if st.get("handoff_history"):
        h = st["handoff_history"][-1]
        L.append(f"最近交接：{os.path.basename(h.get('package', ''))}（{h.get('reason') or ''}）")
    pend = pending_questions(td)
    L.append(f"待答问题：{', '.join(pend) if pend else '无'}")
    pa = pending_approvals(td) if st.get("status") in C.ACTIVE_STATUSES else []
    if pa:
        L.append(f"待用户审批：{', '.join(pa)}（只能由用户决定，Claude 不要尝试批准）")
        for aid in pa[:3]:
            rq = read_approval_request(td, aid) or {}
            L.append(f"    {aid} {C.clip(rq.get('text') or '', 160)}  可选：{'/'.join(rq.get('decisions') or [])}")
    L.append("--- progress.log 最后 5 行 ---")
    L += [C.clip(x, 200) for x in C.tail_lines(os.path.join(C.run_dir(td), "progress.log"), 5)] or ["（无）"]
    L.append("--- events.log 最后 10 行 ---")
    L += [C.clip(x, 200) for x in C.tail_lines(os.path.join(C.run_dir(td), "events.log"), 10)] or ["（无）"]
    if pend:
        L.append("--- 待答问题全文 ---")
        for q in pend:
            p = os.path.join(C.run_dir(td), "questions", q + ".json")
            try:
                L += fmt_question(C.read_json(p, "问题文件"), q)
            except CtlError as e:
                L.append(f"{q}：{e}")
    if len(L) > 60:
        L = L[:59] + [f"……（已截断，问题全文见 {C.run_dir(td)}/questions/）"]
    print("\n".join(L))
    return 0


# ================================================================ answer / steer / queue / interrupt
def next_decision_no(text):
    nums = [int(m) for m in re.findall(r"(?m)^D(\d+)\b", text or "")]
    return (max(nums) if nums else 0) + 1


def cmd_answer(a):
    td = resolve_task(a.task)
    m = re.fullmatch(r"[Qq]?(\d+)", a.qid.strip())
    if not m:
        raise CtlError(f"问题编号应写成 Q<n>，收到 {a.qid!r}")
    qid = f"Q{m.group(1)}"
    run = C.run_dir(td)
    qp, ap = os.path.join(run, "questions", qid + ".json"), os.path.join(run, "answers", qid + ".json")
    if not os.path.exists(qp):
        pend = pending_questions(td)
        raise CtlError(f"任务 {tid(td)} 没有问题 {qid}（待答：{', '.join(pend) if pend else '无'}）")
    q = C.read_json(qp, "问题文件")
    if isinstance(q, dict) and q.get("obsolete"):
        raise CtlError(f"{qid} 属于已丢弃的旧会话（{q.get('obsoleted_by')}），已作废，不再回答", code=3)
    old_ans = None
    if os.path.exists(ap):
        if not a.force:
            raise CtlError(f"{qid} 已经回答过（{ap}）；要改答案加 --force（decisions.md 会追加一条新决定，"
                           f"驱动会以“[指挥者更正 {qid}]”把新答案送达 Codex）", code=3)
        try:
            old_ans = C.read_json(ap, "回答文件")
        except CtlError:
            old_ans = {}
    user = is_user_by(a.by)
    ans = unpad_user(load_msg(a.answer, "答案"), user)
    try:
        st = C.read_state(td, missing_ok=True) or {}
    except CtlError:
        st = {}
    rnd = q.get("round") or st.get("round") or "?"
    dp = os.path.join(td, "decisions.md")
    with open(dp, "a+", encoding="utf-8") as f:
        fcntl.flock(f, fcntl.LOCK_EX)
        f.seek(0)
        text = f.read()
        # --by 用户 的回答与插话 / 排队 / 打断 / 审批一样记 U 条目（单独编号），其余记 D 条目
        did = f"U{next_user_no(text)}" if user else f"D{next_decision_no(text)}"
        a1 = " ".join(ans.split())
        a_short = C.clip(a1, 300)
        if a_short != a1:
            a_short += f"（全文见 run/answers/{qid}.json）"
        if isinstance(q, dict) and q.get("is_secret"):
            a_short = "（保密问题，答案不写进本文件）"
        tag = (USER_TAGS["reanswer"] if old_ans is not None else USER_TAGS["answer"]) if user else \
            ("改答" if old_ans is not None else "提问")
        if old_ans is not None:
            line = (f"{did} [第{rnd}轮 {tag}] 问：{qid} {C.clip(q.get('question', ''), 200)} 新答：{a_short}"
                    f"（更正 {old_ans.get('decision_id') or '原答复'}；驱动以“[指挥者更正 {qid}]”送达 Codex）决定人：{a.by}")
        else:
            line = f"{did} [第{rnd}轮 {tag}] 问：{qid} {C.clip(q.get('question', ''), 200)} 答：{a_short} 决定人：{a.by}"
        if text and not text.endswith("\n"):
            f.write("\n")
        f.write(line + "\n")
        f.flush()
    rec = {"id": qid, "answer": ans, "by": a.by, "answered_at": C.now_iso(), "decision_id": did}
    if old_ans is not None:
        rec["corrects"] = old_ans.get("decision_id") or True
    C.atomic_write_json(ap, rec)
    verb = "改答" if old_ans is not None else "已回答"
    C.append_events_log(td, "answered", f"{qid} {verb}（{did}，决定人 {a.by}）")
    C.append_event(td, "answered", f"{qid} {verb}（{did}）")
    feed_cmd(td, "answer", "（保密答案，不显示）" if q.get("is_secret") else ans, by=a.by, qid=qid,
             decision_id=did, question=C.clip(q.get("question", ""), 300), overwrite=old_ans is not None)
    running = st.get("status") in C.ACTIVE_STATUSES and is_running(liveness(td, st))
    if old_ans is not None:
        print(f"已改答 {tid(td)} {qid}，记为 decisions.md {did}：驱动会以“[指挥者更正 {qid}]”送达 Codex"
              "（有进行中的轮次就插话，否则作为下一轮输入）；送达后 run/events.log 会记“改答更正 … 已送达”")
    else:
        print(f"已回答 {tid(td)} {qid}，记为 decisions.md {did}")
    if not running:
        print(f"注意：驱动当前不在运行（status={st.get('status')}），需要 codexctl resume {tid(td)} 才会读到"
              f"{'更正' if old_ans is not None else '答案'}")
    return 0


def stamp():
    t = time.time()
    return time.strftime("%Y%m%dT%H%M%S", time.localtime(t)) + f"_{int((t % 1) * 1e6):06d}"


def drop_ctl(td, name, content):
    d = os.path.join(C.run_dir(td), "ctl")
    os.makedirs(os.path.join(d, "done"), exist_ok=True)
    p = os.path.join(d, name)
    C.atomic_write_text(p, content)
    return p


def warn_if_not_running(td, what):
    try:
        st = C.read_state(td, missing_ok=True) or {}
    except CtlError as e:
        print(f"警告：{e}", file=sys.stderr)
        return
    if st.get("status") not in C.ACTIVE_STATUSES or not is_running(liveness(td, st)):
        print(f"注意：驱动当前不在运行（status={st.get('status')}），{what}要等 codexctl resume 后才会被处理")


USER_TAGS = {"steer": "用户插话", "queue": "用户排队", "interrupt": "用户打断", "approve": "用户审批",
             "answer": "用户回答", "reanswer": "用户改答"}
USER_CTL_SUFFIX = "-user.md"   # 用户本人的插话/排队文件名：steer-<时间>-user.md；驱动据此加「[用户插话] 」等前缀


def next_user_no(text):
    nums = [int(m) for m in re.findall(r"(?m)^U(\d+)\b", text or "")]
    return (max(nums) if nums else 0) + 1


def append_user_decision(td, kind, msg):
    """--by 用户 的插话/排队/打断记进 decisions.md：`U<k> [第<r>轮 用户插话] 消息前 300 字`（换行压成空格）。
    U 单独编号，不影响 D/S/W 的编号。返回 "U<k>"。"""
    try:
        st = C.read_state(td, missing_ok=True) or {}
    except CtlError:
        st = {}
    rnd = st.get("round") or "?"
    one = " ".join((msg or "").split()) or "（未说明原因）"
    short = one[:300] + ("…" if len(one) > 300 else "")
    dp = os.path.join(td, "decisions.md")
    with open(dp, "a+", encoding="utf-8") as f:
        fcntl.flock(f, fcntl.LOCK_EX)
        f.seek(0)
        text = f.read()
        k = next_user_no(text)
        if text and not text.endswith("\n"):
            f.write("\n")
        f.write(f"U{k} [第{rnd}轮 {USER_TAGS[kind]}] {short}\n")
        f.flush()
    return f"U{k}"


def cmd_steer_queue(a, kind):
    td = resolve_task(a.task)
    user = is_user_by(a.by)
    msg = unpad_user(load_msg(a.message), user)
    uid = append_user_decision(td, kind, msg) if user else None
    p = drop_ctl(td, f"{kind}-{stamp()}{USER_CTL_SUFFIX if user else '.md'}", msg)
    what = ("用户" if user else "") + ("插话" if kind == "steer" else "排队消息")
    C.append_events_log(td, kind, f"投放{what} {os.path.basename(p)}{('（' + uid + '）') if uid else ''}：{C.clip(msg, 80)}")
    extra = {"decision_id": uid} if uid else {}
    feed_cmd(td, kind, msg, by=a.by, file=os.path.basename(p), **extra)
    print(f"已投放 {p}" + (f"，记为 decisions.md {uid}" if uid else ""))
    warn_if_not_running(td, "这条消息")
    return 0


def cmd_interrupt(a):
    td = resolve_task(a.task)
    try:
        st = C.read_state(td, missing_ok=True) or {}
    except CtlError:
        st = {}
    lv = liveness(td, st)
    if lv["state"] == "dead" or (st.get("status") in C.TERMINAL_STATUSES and not is_running(lv)
                                 and lv["state"] != "unverified"):
        raise CtlError(f"任务 {tid(td)} 的驱动不在运行（status={st.get('status')}），没有可打断的轮次，未投放打断请求"
                       "（留着会把续接后的首轮打断）。续接时要换方向就 codexctl resume <任务> \"新提示\"", code=3)
    a.reason = unpad_user(a.reason, is_user_by(a.by))
    uid = append_user_decision(td, "interrupt", a.reason or "") if is_user_by(a.by) else None
    p = drop_ctl(td, "interrupt", ("[用户] " if uid else "") + (a.reason or "") + "\n")   # 驱动据此发 user_interrupted
    C.append_events_log(td, "interrupt", f"{'用户' if uid else ''}请求打断本轮{('（' + uid + '）') if uid else ''}"
                                         f"{('：' + a.reason) if a.reason else ''}")
    feed_cmd(td, "interrupt", a.reason or "", by=a.by, **({"decision_id": uid} if uid else {}))
    print(f"已投放 {p}" + (f"，记为 decisions.md {uid}" if uid else ""))
    warn_if_not_running(td, "打断请求")
    return 0


# ================================================================ approve（只能由用户决定）
APPROVE_REFUSE = "codexctl approve：审批只能由用户在 CC Remote Chat 里操作"


def approve_refuse_text(env=None):
    """拒绝时的说明（不含「codexctl approve：」前缀；main 里打印时会加上）。"""
    keys = C.claude_runtime_keys(env)
    return (APPROVE_REFUSE.split("：", 1)[1] + "\n" + f"（当前环境有 {', '.join(keys)}，像是 Claude Code 在调用，Claude 不能代批。"
            "请在 CC Remote Chat 的 Codex 面板里点，或在你自己的终端里运行同一条命令）")


def approval_paths(td, aid):
    """权威文件在 $CODEXD_HOME/approvals/<任务键>/（Codex 的沙箱写不到）；run/approvals/ 下只是给人看的镜像，不信。"""
    d = C.approvals_home(td)
    return os.path.join(d, f"{aid}.request.json"), os.path.join(d, f"{aid}.json")


def read_approval_request(td, aid):
    try:
        rec = C.read_json(approval_paths(td, aid)[0], "审批请求")
    except CtlError:
        return None
    return rec if isinstance(rec, dict) else None


def pending_approvals(td):
    """驱动写的审批请求里还在等用户决定的（status=pending 且还没有决定文件），按编号排序。"""
    out = []
    for f in glob.glob(os.path.join(C.approvals_home(td), "A*.request.json")):
        m = re.match(r"A(\d+)\.request\.json$", os.path.basename(f))
        if not m:
            continue
        aid = f"A{m.group(1)}"
        rec = read_approval_request(td, aid)
        if rec and rec.get("status") == "pending" and not os.path.exists(approval_paths(td, aid)[1]):
            out.append(aid)
    return sorted(out, key=lambda x: int(x[1:]))


def cmd_approve(a):
    """codexctl approve --by 用户 <task> A<n> <决定>：原子地写 $CODEXD_HOME/approvals/<任务键>/A<n>.json，驱动读到后回复 Codex。
    在 Claude Code 的工具环境里（有 CLAUDECODE / CLAUDE_CODE_SESSION_ID / CLAUDE_CODE_ENTRYPOINT）一律拒绝：Claude 不能代用户批准。
    与驱动的「已失效」争同一个原子占位（决定文件），输了退出码 3。"""
    if C.in_claude_env():
        raise CtlError(approve_refuse_text(), code=2)
    if not is_user_by(a.by):
        raise CtlError(f"审批只能由用户决定，必须写 --by {USER_BY}", code=2)
    td = resolve_task(a.task)
    m = re.fullmatch(r"[Aa]?(\d+)", (a.aid or "").strip())
    if not m:
        raise CtlError(f"审批编号应写成 A<n>，收到 {a.aid!r}")
    aid = f"A{m.group(1)}"
    rp, dp = approval_paths(td, aid)
    rec = read_approval_request(td, aid)
    if rec is None:
        pend = pending_approvals(td)
        raise CtlError(f"任务 {tid(td)} 没有审批请求 {aid}（待审批：{', '.join(pend) if pend else '无'}）")
    if os.path.exists(dp) or rec.get("status") != "pending":
        try:
            d = C.read_json(dp, "审批决定")
        except CtlError:
            d = {"decision": rec.get("decision") or rec.get("status")}
        raise CtlError(f"{aid} 已经{'失效' if d.get('decision') == 'expired' else '决定过'}"
                       f"（{d.get('decision')}，{d.get('by') or rec.get('decided_by') or '-'}），不能再改", code=3)
    decs = rec.get("decisions") or []
    if a.decision not in decs:
        raise CtlError(f"{aid} 的可选决定是 {' / '.join(decs)}，收到 {a.decision!r}", code=2)
    try:
        st = C.read_state(td, missing_ok=True) or {}
    except CtlError:
        st = {}
    lv = liveness(td, st)
    if not is_running(lv) and lv["state"] not in ("unknown", "unverified"):
        raise CtlError(f"驱动不在运行（status={st.get('status')}），{aid} 已随之失效", code=3)
    ok = C.claim_json(dp, {"aid": aid, "decision": a.decision, "by": USER_BY, "decided_at": C.now_iso(),
                           "method": rec.get("method")})
    if not ok:
        raise CtlError(f"{aid} 刚被决定或已失效，不能再改", code=3)
    uid = append_user_decision(td, "approve", f"{aid} {a.decision}：{rec.get('text') or ''}")
    C.append_events_log(td, "approve", f"用户审批 {aid} → {a.decision}（{uid}）")
    C.append_event(td, "approval_decided", f"用户审批 {aid} → {a.decision}", wake=False, aid=aid, decision=a.decision)
    feed_cmd(td, "approval_decision", f"{aid} {a.decision}", by=USER_BY, aid=aid, decision=a.decision, decision_id=uid)
    print(f"已投放 {dp}，记为 decisions.md {uid}")
    return 0


# ================================================================ stop
def detached_jobs(td):
    """codexd-detach 登记的后台作业（run/detached/<pid>.json）中仍在运行、启动时间一致的 [(pid, pgid)]。"""
    out = []
    for f in glob.glob(os.path.join(C.run_dir(td), "detached", "*.json")):
        try:
            j = C.read_json(f, "后台作业登记")
            pid = int(j.get("pid"))
        except (CtlError, TypeError, ValueError, AttributeError):
            continue
        if C.pid_matches(pid, j.get("start")):
            out.append((pid, int(j.get("pgid") or pid)))
    return out


def task_processes(td, lv, table=None):
    """本任务的进程：驱动（启动时间一致才算）及其子孙、app-server（state 里记录、启动时间一致）及其子孙、
    codexd-detach 登记的后台作业及其进程组。返回 (pid 集合, 要整组结束的 pgid 集合)。不读 /proc。"""
    table = C.ps_table() if table is None else table
    by_pid = {p["pid"]: p for p in table}
    pids, groups = set(), set()
    pid = lv.get("pid")
    if pid and (C.pid_matches(pid, lv.get("start"))
                or (C.lock_held(driver_lock(td)) and by_pid.get(int(pid), {}).get("pgid") == int(pid))):
        # 启动时间对不上（校时、取不到）但锁还被持有、且该 pid 仍是自己进程组的组长：仍当作驱动
        pids.add(int(pid))
        if by_pid.get(int(pid), {}).get("pgid") == int(pid):
            groups.add(int(pid))
    try:
        st = C.read_state(td, missing_ok=True) or {}
    except CtlError:
        st = {}
    ap = st.get("appserver_pid")
    if ap and st.get("appserver_start") and C.pid_matches(ap, st.get("appserver_start")):
        pids.add(int(ap))
        if by_pid.get(int(ap), {}).get("pgid") == int(ap):
            groups.add(int(ap))
    for jp, jg in detached_jobs(td):
        pids.add(jp)
        if by_pid.get(jp, {}).get("pgid") == jg:
            groups.add(jg)
    pids |= C.descendants(pids, table)
    for g in groups:
        pids |= set(C.group_members(g, table))
    return pids, groups


def force_kill(td, lv):
    """按进程组 TERM→KILL 结束本任务的进程（见 task_processes）；绝不碰本进程和它的祖先。"""
    skip = C.ancestors()
    mypg = os.getpgrp()
    killed = []
    pids, groups = task_processes(td, lv)
    groups.discard(mypg)

    def alive_targets():
        table = C.ps_table()
        live = {p["pid"] for p in table if not p["stat"].startswith("Z")}
        return [x for x in pids if x in live and x not in skip]

    for sig, wait_s in ((signal.SIGTERM, envf("CODEXD_KILL_WAIT", 10)), (signal.SIGKILL, 2)):
        for g in groups:
            try:
                os.killpg(g, sig)
            except OSError:
                pass
        for x in alive_targets():
            try:
                os.kill(x, sig)
            except OSError:
                pass
        t_end = time.time() + wait_s
        while time.time() < t_end and alive_targets():
            time.sleep(0.2)
        killed.append(signal.Signals(sig).name)
        if not alive_targets():
            break
    return killed, alive_targets()


def mark_stopped(td, reason, note):
    try:
        st = C.read_state(td, missing_ok=True) or {}
    except CtlError:
        st = {"task_id": tid(td)}
    if st.get("status") in C.TERMINAL_STATUSES and st.get("status") != "lost":
        return st.get("status")
    prev = st.get("status")
    st["status"] = "stopped"
    st["current"] = f"已停止：{reason}"
    st["stop"] = {"reason": reason, "by": "codexctl", "note": note, "time": C.now_iso()}
    C.write_state(td, st)
    feed_cmd(td, "state_change", f"{prev or '—'} → stopped（{note}）", actor="driver", source="codexctl",
             **{"from": prev, "to": "stopped"})
    return "stopped"


def cmd_stop(a):
    td = resolve_task(a.task)
    policy = C.load_policy()
    reason = a.reason or "未说明原因"
    corrupt = None
    try:
        st = C.read_state(td, missing_ok=True) or {}
    except CtlError as e:
        corrupt, st = str(e), {}
        print(f"警告：{e}；改用 run/driver.json 判断驱动进程", file=sys.stderr)
    lv = liveness(td, st, policy)
    s0 = st.get("status")
    if (not is_running(lv) and lv["state"] != "unverified" and s0 in C.TERMINAL_STATUSES and s0 != "lost"):
        print(f"任务 {tid(td)} 已结束（status={s0}），没有活着的驱动，不做改动")
        return 0
    # 驱动确定已不在（失联/崩溃，或驱动自己记了 lost 并退出）时不投放 stop：没人会处理它，
    # 留着会让之后 resume/handoff 起来的新驱动一启动就被停掉。只把状态标为 stopped（也就不会再被自动续接）。
    gone = lv["state"] == "dead" or (s0 == "lost" and st.get("exit_code") is not None and not is_running(lv))
    if not gone:
        drop_ctl(td, "stop", reason + "\n")
    dp = os.path.join(td, "decisions.md")
    with open(dp, "a+", encoding="utf-8") as f:
        fcntl.flock(f, fcntl.LOCK_EX)
        f.seek(0)
        text = f.read()
        k = len(re.findall(r"(?m)^S\d+\b", text)) + 1
        if text and not text.endswith("\n"):
            f.write("\n")
        f.write(f"S{k} [中断 {time.strftime('%F %T')}] 原因：{' '.join(reason.split())}。"
                f"进度见 run/progress.log、run/events.log；续接用 codexctl resume。\n")
    C.append_events_log(td, "stop", f"请求停止：{reason}")
    C.append_event(td, "stop_requested", f"请求停止：{reason}")
    feed_cmd(td, "stop", reason, by=a.by)
    if lv["state"] == "alive_remote":
        print(f"驱动在 {lv.get('host')} 上，已投放停止请求；本机无法强制结束，必要时到该节点再运行 codexctl stop")
        return 0
    if lv["state"] != "alive_local":
        why = lv.get("cause") or (st.get("lost") or {}).get("cause") or "驱动已退出"
        res = mark_stopped(td, reason, f"驱动不在运行（{why}），直接标记")
        print(f"驱动不在运行（{why}），状态已标为 {res}" + ("" if gone else "；已投放停止请求，以防驱动其实还在"))
        return 0
    grace = envf("CODEXD_STOP_GRACE", policy["stop"].get("grace_sec", 60))
    t_end = time.time() + grace
    while time.time() < t_end and driver_alive(td, lv):
        time.sleep(0.5)
    if not driver_alive(td, lv):
        left, _ = task_processes(td, {"pid": None})
        left = [x for x in left if x not in C.ancestors()]
        if left:
            force_kill(td, {"pid": None})
        archive_stale_ctl(td, "停止完成")   # 驱动若因别的原因先退出了，stop 没被消费，不能留给下一个驱动
        res = mark_stopped(td, reason, "驱动自行退出")
        print(f"驱动已自行退出，状态 {res}")
        return 0
    sigs, left = force_kill(td, lv)
    archive_stale_ctl(td, "强制停止后")
    res = mark_stopped(td, reason, f"驱动 {int(grace)} 秒内没响应，按进程组 {'→'.join(sigs)}")
    C.append_events_log(td, "stop", f"驱动 {int(grace)} 秒内没响应，已按进程组 {'→'.join(sigs)}"
                        + (f"；仍有残留进程 {left}" if left else ""))
    print(f"驱动 {int(grace)} 秒内没响应，已强制结束（{'→'.join(sigs)}），状态 {res}"
          + (f"；警告：仍有残留进程 {left}" if left else ""))
    return 0 if not left else 1


# ================================================================ wait 与监督
def load_cursor():
    p = C.home_path("wait.cursor")
    try:
        with open(p) as f:
            raw = f.read().strip()
    except FileNotFoundError:
        return {"seq": 0, "acked": []}
    try:
        c = json.loads(raw)
        if isinstance(c, int):
            return {"seq": c, "acked": []}
        return {"seq": int(c.get("seq", 0)), "acked": [int(x) for x in c.get("acked", [])]}
    except (json.JSONDecodeError, ValueError, TypeError, AttributeError):
        return {"seq": 0, "acked": []}


def is_wake(ev, policy):
    if ev.get("wake") is not None:
        return bool(ev["wake"])
    return ev.get("type") in C.WAKE_TYPES


def compact_cursor(cur, events, policy):
    acked = set(cur["acked"])
    by_seq = {int(e["seq"]): e for e in events}
    s = cur["seq"]
    while True:
        e = by_seq.get(s + 1)
        if e is None:
            break
        if (s + 1) in acked or not is_wake(e, policy):
            acked.discard(s + 1)
            s += 1
        else:
            break
    return {"seq": s, "acked": sorted(x for x in acked if x > s)}


def event_suggestion(ev, policy):
    t, name = ev.get("type"), ev.get("task_id") or "?"
    if t in ("question", "blocked"):
        q = ev.get("question_ids") or ev.get("questions") or ["Q<n>"]
        q = q[0] if isinstance(q, list) and q else q
        q = q.get("id") if isinstance(q, dict) else q
        return f"codexctl show {name}；回答：codexctl answer {name} {q} \"答案\""
    if t == "approval":
        a_ = (ev.get("approval_ids") or ["A<n>"])[0]
        return (f"Codex 在等用户审批 {a_}：告诉用户去 CC Remote Chat 的 Codex 面板里批准/拒绝，"
                f"或让用户在自己的终端运行 codexctl approve --by 用户 {name} {a_} <决定>；Claude 不能代批")
    if t == "done":
        return f"codexctl show {name}；按 task.md 验收产物"
    if t in ("circuit_open", "failed"):
        return f"codexctl show {name} 查原因；修好后 codexctl resume {name}（人工放行会清零失败计数）"
    if t == "usage_limit":
        oul = policy["usage_limit"]["on_usage_limit"]
        if oul == "wait_reset":
            return "恢复时间到后 codexctl wait 会自动续接，无需操作；告诉用户 Codex 额度用完、预计恢复时间"
        return f"告诉用户 Codex 额度用完；恢复后 codexctl resume {name}"
    if t == "user_interrupted":
        return (f"用户打断了 {name} 的本轮（会话保留）：问用户下一步，再 codexctl queue {name} \"…\" 开新一轮，"
                f"或 codexctl stop {name} \"原因\"")
    if t in ("lost", "crashed"):
        return (f"codexctl show {name} 核对后 codexctl resume {name}（日志 run/driver.log）；"
                f"不想再续接就 codexctl stop {name} \"原因\"")
    return f"codexctl show {name}"


def print_event(ev, policy, remaining):
    t = ev.get("type")
    L = [f"[codexd 事件 #{ev.get('seq')}] {C.ts_short(ev.get('time'))}  任务 {ev.get('task_id')}",
         f"类型：{C.WAKE_TYPES.get(t, t)}（{t}）"]
    summ = str(ev.get("summary") or "").splitlines()
    L += [C.clip(("摘要：" if i == 0 else "  ") + s, 220) for i, s in enumerate(summ[:6])]
    if ev.get("task_dir"):
        L.append(f"目录：{ev['task_dir']}")
        try:
            st = C.read_state(ev["task_dir"], missing_ok=True)
            if st:
                L.append(f"当前状态：{status_label(st, policy)}，第 {st.get('round') or 0} 轮")
        except CtlError as e:
            L.append(f"当前状态：{e}")
    L.append("建议：" + event_suggestion(ev, policy))
    if remaining:
        L.append(f"另有 {remaining} 条待处理事件，处理完这条后再运行 codexctl wait")
    print("\n".join(L[:15]))


def supervise(policy, log=None):
    """失联检测 + 额度恢复后自动续接 + handoff 策略。不调用任何大模型。"""
    _AUTO["on"] = True
    try:
        _supervise(policy, log)
    finally:
        _AUTO["on"] = False


def _supervise(policy, log):
    lostp = policy["lost"]
    oul = policy["usage_limit"]["on_usage_limit"]
    for e in registry_entries():
        td = e["task_dir"]
        if not os.path.isdir(C.run_dir(td)):
            continue
        try:
            with task_lock(td, blocking=False) as got:
                if not got:
                    continue
                try:
                    st = C.read_state(td, missing_ok=True)
                except CtlError:
                    continue
                if not st:
                    continue
                s = st.get("status")
                if s in C.ACTIVE_STATUSES:
                    _check_lost(td, st, policy, lostp)
                elif s == "lost" and isinstance(st.get("lost"), dict) and st["lost"].get("pending"):
                    _check_signaled(td, st, policy, lostp)
                elif s == "failed" and isinstance(st.get("error"), dict) and st["error"].get("class") == "usage_limit":
                    _check_usage(td, st, policy, oul)
        except CtlError as ex:
            if log:
                log(f"监督 {tid(td)} 出错：{ex}")
        except Exception as ex:   # 监督循环不能因为单个任务出错而退出
            if log:
                log(f"监督 {tid(td)} 异常：{ex!r}")


def _check_lost(td, st, policy, lostp):
    lv = liveness(td, st, policy)
    if lv["state"] not in ("dead", "unverified"):
        return
    st2 = C.read_state(td, missing_ok=True)   # 驱动退出前可能刚写了终止状态
    if not st2 or st2.get("status") not in C.ACTIVE_STATUSES or st2.get("updated_at") != st.get("updated_at"):
        return
    cause = lv.get("cause", "")
    st2["status"] = "lost"
    st2["lost"] = {"cause": cause, "detected_at": C.now_iso(), "detected_on": C.short_host(),
                   "verified": lv["state"] == "dead", "prev_status": st.get("status")}
    st2["current"] = f"失联：{cause}"
    C.write_state(td, st2)
    C.append_events_log(td, "lost", cause)
    feed_cmd(td, "state_change", f"{st.get('status')} → lost（{cause}）", actor="driver", source="codexctl",
             cause=cause, verified=lv["state"] == "dead", **{"from": st.get("status"), "to": "lost"})
    if lv["state"] == "dead" and lv.get("migration"):
        ok, cause = _try_auto_resume(td, st2, policy, lostp, cause, st.get("status"))
        if ok:
            return
    crashed = lv["state"] == "dead" and not lv.get("migration")
    tail = " / ".join(x.strip() for x in C.tail_lines(os.path.join(C.run_dir(td), "driver.log"), 2))
    C.append_event(td, "crashed" if crashed else "lost",
                   cause + (f"\ndriver.log 末尾：{C.clip(tail, 200)}" if tail else ""),
                   verified=lv["state"] == "dead", migration=bool(lv.get("migration")))


def _try_auto_resume(td, st, policy, lostp, cause, prev_status):
    """作业迁移后按策略自动续接。返回 (是否已续接, 更新后的原因)。调用方持有 task_lock。"""
    n_auto = int(st.get("auto_resume_count") or 0)
    if lostp.get("auto_resume") != "migration" or not st.get("thread_id"):
        return False, cause
    if n_auto >= int(lostp.get("max_auto_resumes", 3)):
        return False, cause + f"；已自动续接 {n_auto} 次，达到上限，不再自动续接"
    # 失联前在等阻塞提问的回答：续接后不开新轮（否则 Codex 会不等答案自己拍板或重复提问），直接回到等回答
    prompt = None if prev_status == "waiting_answer" else (
        "驱动失联后由控制层自动续接（" + cause + "）。先核对磁盘实际状态和 progress.log，"
        "从断点继续，不重做已完成的步骤。")
    try:
        do_resume(td, prompt, policy, auto=True, why=cause)
        return True, cause
    except CtlError as ex:
        return False, cause + f"；自动续接失败：{ex}"


def _check_signaled(td, st, policy, lostp):
    """驱动自己记下的 lost（收到外部 SIGTERM 后写 status=lost、lost.pending=true 再退出，退出码 143）：
    所在 Slurm 作业已结束 = 作业到期/被取消后换了新作业 → 按策略自动续接；作业还在（例如有人手动 kill）或
    不在 Slurm 里 → 等一个短暂的结束窗口后唤醒主会话。调用方持有 task_lock。"""
    lost = dict(st["lost"])
    me = C.host_info()
    host = C.short_host(st.get("driver_host")) if st.get("driver_host") else me["host"]
    if host == me["host"] and C.pid_matches(st.get("driver_pid"), st.get("driver_start")):
        return   # 驱动还在收尾
    job = st.get("driver_slurm_job") or lost.get("slurm_job")
    js = C.slurm_job_state(job) if job else None
    det = C.parse_iso(lost.get("detected_at"))
    age = time.time() - det.timestamp() if det else 1e9
    settle = envf("CODEXD_SIGNAL_SETTLE", 120)   # Slurm 发 SIGTERM 后作业要等进程退完（KillWait 30 秒）才离开队列
    cause = lost.get("cause") or "驱动收到外部信号后退出"
    if js == "ended":
        cause += f"；所在作业 {job} 已结束（像是作业到期后换了新作业）"
        ok, cause = _try_auto_resume(td, st, policy, lostp, cause, lost.get("prev_status"))
        if ok:
            return
    elif job and age < settle:
        return   # 作业可能正在结束，稍后再判断
    elif job:
        cause += f"；所在作业 {job} {'仍在运行（不是作业到期，可能被人手动 kill）' if js == 'alive' else '状态无法判断'}"
    else:
        cause += "；驱动不在 Slurm 作业里"
    st2 = C.read_state(td, missing_ok=True)
    if not st2 or st2.get("status") != "lost" or not (st2.get("lost") or {}).get("pending"):
        return
    st2["lost"] = dict(st2["lost"], pending=False, cause=cause, handled_at=C.now_iso())
    st2["current"] = f"失联：{C.clip(cause, 120)}"
    C.write_state(td, st2)
    C.append_events_log(td, "lost", cause)
    C.append_event(td, "lost", cause + "\n驱动是自己收到信号后退出的（记录完整），可直接 codexctl resume 续接原会话",
                   verified=True, migration=js == "ended", signal=lost.get("signal"))


def _check_usage(td, st, policy, oul):
    err = st["error"]
    if oul == "wait_reset":
        r = C.parse_iso(err.get("reset_at"))
        # 晚 1 分钟再续接（恢复时间可能只精确到分钟）；同一个恢复时间最多自动续接 2 次，
        # 之后只唤醒一次（恢复时间取错时不会每分钟续接→失败→唤醒地循环）
        if r and r.timestamp() + envf("CODEXD_USAGE_RESUME_DELAY", 60) <= time.time():
            key = str(err.get("reset_at"))
            ur = st.get("usage_auto_resumes") if isinstance(st.get("usage_auto_resumes"), dict) else {}
            n = int(ur.get("n") or 0) if ur.get("reset_at") == key else 0
            if n >= 2:
                if not ur.get("notified"):
                    st["usage_auto_resumes"] = {"reset_at": key, "n": n, "notified": True}
                    C.write_state(td, st)
                    C.append_event(td, "failed", f"额度恢复时间 {key} 已过，但自动续接 {n} 次后仍报额度用完，不再自动续接；"
                                                 f"核对后人工 codexctl resume {tid(td)}",
                                   error_class="usage_limit")
                return
            st["usage_auto_resumes"] = {"reset_at": key, "n": n + 1}
            C.write_state(td, st)
            try:
                do_resume(td, "额度已恢复，继续完成剩余步骤（先核对磁盘实际状态，不重做已完成的步骤）。",
                          policy, auto=True, force=True, why="额度已恢复", reset_failures=True)
            except CtlError:   # 并发上限等：下次再试，这次不计数
                st3 = C.read_state(td, missing_ok=True)
                if st3 and st3.get("status") == "failed":
                    st3["usage_auto_resumes"] = ur if ur else None
                    C.write_state(td, st3)


def cmd_wait(a):
    policy = C.load_policy()
    filt = None
    if a.tasks and not a.any:
        filt = {resolve_task(t) for t in a.tasks}
    poll = envf("CODEXD_POLL_INTERVAL", policy["wait"].get("poll_interval_sec", 5))
    sup_iv = envf("CODEXD_SUPERVISE_INTERVAL", policy["wait"].get("supervise_interval_sec", 60))
    deadline = time.time() + a.timeout if a.timeout else None
    next_sup = 0.0
    curp = C.home_path("wait.cursor")

    def log(msg):
        print(f"[codexctl wait] {msg}", file=sys.stderr)

    while True:
        if time.time() >= next_sup:
            supervise(policy, log)
            next_sup = time.time() + sup_iv
        with open(curp + ".lock", "a") as lf:
            fcntl.flock(lf, fcntl.LOCK_EX)
            cur = load_cursor()
            evs = C.read_events(cur["seq"])
            acked = set(cur["acked"])
            cand = [e for e in evs if int(e["seq"]) not in acked and is_wake(e, policy)
                    and (filt is None or os.path.realpath(e.get("task_dir") or "") in filt)]
            if cand:
                ev = cand[0]
                cur["acked"] = sorted(acked | {int(ev["seq"])})
            newc = compact_cursor(cur, evs, policy)
            if newc != load_cursor():
                C.atomic_write_text(curp, json.dumps(newc) + "\n")
        if cand:
            print_event(ev, policy, len(cand) - 1)
            return 0
        if deadline and time.time() >= deadline:
            print(f"等待超时（{int(a.timeout)} 秒内没有需要判断的事件）")
            return 124
        time.sleep(poll if not deadline else max(0.05, min(poll, deadline - time.time())))


# ================================================================ rework（返工，最多 policy rework.max_reworks 次）
REWORK_RESET_RE = re.compile(r"(?m)^D\d+\s*\[重新计数\]")
W_RE = re.compile(r"(?m)^W(\d+)\b")


def rework_count(text):
    """返回 (最近一次"D<n> [重新计数]"之后的 W 行数, 全文最大 W 编号)。"""
    last = None
    for m in REWORK_RESET_RE.finditer(text or ""):
        last = m
    after = (text or "")[last.end():] if last else (text or "")
    return len(W_RE.findall(after)), max([int(x) for x in W_RE.findall(text or "")] or [0])


def snapshot_files(td, workdir, files, snap):
    """把本任务新建/修改过的文件按相对工作目录的路径拷到 snap/（同 cp --parents）。返回 (已拷, 缺失)。"""
    import shutil
    done, missing = [], []
    os.makedirs(snap)
    for f in files:
        if not f:
            continue
        src = f if os.path.isabs(f) else os.path.join(workdir, f)
        rel = os.path.relpath(src, workdir)
        if rel.startswith(".."):
            rel = os.path.join("_outside_workdir", src.lstrip("/"))
        dst = os.path.join(snap, rel)
        if os.path.isfile(src):
            os.makedirs(os.path.dirname(dst), exist_ok=True)
            shutil.copy2(src, dst)
            done.append(rel)
        elif os.path.isdir(src):
            shutil.copytree(src, dst, dirs_exist_ok=True)
            done.append(rel + "/")
        else:
            missing.append(f)
    return done, missing


def rework_message(n, k, limit, defects):
    return (f"[指挥者返工 W{n}（第 {k}/{limit} 次返工）]\n"
            "验收/审查发现下列缺陷。每条是一类问题（模式 + 一个实例）：在本任务改动范围内（新建和修改过的文件）找出全部同类实例"
            "一次修完；只修清单里的问题，不顺手改别的。\n"
            "汇报里逐条列出每处修改的 file:line 和改法；同类但故意不改的也列出并写理由。改完按工作协议写汇报并调用 report_done。\n\n"
            f"缺陷清单：\n{defects.strip()}\n")


def _drop_decision_line(dp, line):
    with open(dp, "r+", encoding="utf-8") as f:
        fcntl.flock(f, fcntl.LOCK_EX)
        text = f.read()
        new = text.replace(line + "\n", "", 1)
        if new != text:
            f.seek(0)
            f.write(new)
            f.truncate()


def cmd_rework(a):
    import shutil
    td = resolve_task(a.task)
    policy = C.load_policy()
    limit = int((policy.get("rework") or {}).get("max_reworks", 2))
    defects = load_msg(a.defects, "缺陷说明")
    with task_lock(td):
        st = C.read_state(td)
        lv = liveness(td, st, policy)
        running = is_running(lv)
        if not running and not st.get("thread_id"):
            raise CtlError(f"任务 {tid(td)} 没有可续接的会话（thread_id 为空），返工无法送达；先 codexctl handoff", code=3)
        dp = os.path.join(td, "decisions.md")
        with open(dp, "a+", encoding="utf-8") as f:
            fcntl.flock(f, fcntl.LOCK_EX)
            f.seek(0)
            text = f.read()
            used, maxw = rework_count(text)
            if used >= limit:
                raise CtlError(f"任务 {tid(td)} 返工已到上限（自最近一次重新计数起已有 {used} 次，上限 {limit}）。不再续接："
                               "把剩余缺陷、没修好的原因和可选做法交给用户决定；"
                               "改写 task.md 后在 decisions.md 记 `D<n> [重新计数] 改了什么` 才能继续返工。", code=3)
            n, k = maxw + 1, used + 1
            snap = os.path.join(td, f"snap_w{n}")
            if os.path.exists(snap):
                raise CtlError(f"快照目录已存在：{snap}（decisions.md 的 W 行和快照不一致，先人工核对）")
            workdir = st.get("workdir") or (read_driver_json(td) or {}).get("workdir") or os.getcwd()
            files = list(st.get("files_modified") or []) + list(a.files or [])
            for wj in sorted(glob.glob(os.path.join(C.run_dir(td), "rework", "W*.json"))):   # 之前返工快照过的文件
                try:
                    files += [x.rstrip("/") for x in (C.read_json(wj).get("copied") or [])
                              if not x.startswith("_outside_workdir")]
                except (CtlError, AttributeError):
                    pass
            copied, missing = snapshot_files(td, workdir, list(dict.fromkeys(files)), snap)
            ids = a.defect_ids or C.clip(" ".join(defects.split()), 200)
            line = f"W{n} [返工 {k}/{limit}] 缺陷：{ids} 快照：snap_w{n}"
            if text and not text.endswith("\n"):
                f.write("\n")
            f.write(line + "\n")
            f.flush()
        msg = rework_message(n, k, limit, defects)
        rdir = os.path.join(C.run_dir(td), "rework")
        mp = os.path.join(rdir, f"W{n}.md")
        C.atomic_write_text(mp, msg)
        C.atomic_write_json(os.path.join(rdir, f"W{n}.json"),
                            {"w": n, "n": k, "limit": limit, "by": a.by, "time": C.now_iso(), "snapshot": snap,
                             "workdir": workdir, "copied": copied, "missing": missing, "decision_line": line})
        try:
            qfile = None
            if running:
                p = drop_ctl(td, f"queue-{stamp()}.md", msg)
                via, qfile = "queue", os.path.basename(p)
            else:
                do_resume(td, "@" + mp, policy, by=a.by, kind="rework")
                via = "resume"
        except CtlError:
            _drop_decision_line(dp, line)
            shutil.rmtree(snap, ignore_errors=True)
            raise
    C.append_events_log(td, "rework", f"W{n} 返工 {k}/{limit}（{via}），快照 snap_w{n}：{len(copied)} 个文件")
    C.append_event(td, "rework", f"W{n} 返工 {k}/{limit} 已送达（{via}）", wake=False)
    feed_cmd(td, "rework", defects, by=a.by, w=f"W{n}", n=k, limit=limit, snapshot=snap, files=copied,
             missing=missing, via=via, decision_line=line, **({"file": qfile} if qfile else {}))
    print(f"已记 decisions.md {line}")
    print(f"快照 {snap}：{len(copied)} 个文件" + (f"；找不到 {len(missing)} 个：{', '.join(missing[:5])}" if missing else ""))
    print(f"返工指令已{'排队（本轮结束后送达）' if via == 'queue' else '通过续接送达'}：{mp}")
    if k >= limit:
        print(f"注意：这是最后一次返工（{k}/{limit}），之后验收仍不通过就交给用户决定")
    return 0


# ================================================================ feeds / watch（可视化时间线）
def feed_tasks(all_tasks=False, max_age_h=24):
    out = []
    now = time.time()
    for e in registry_entries():
        td = e["task_dir"]
        fp = C.feed_path(td)
        try:
            st = C.read_state(td, missing_ok=True) or {}
        except CtlError:
            st = {}
        try:
            mt = os.path.getmtime(fp)
        except OSError:
            mt = None
        if not all_tasks and not (st.get("status") in C.ACTIVE_STATUSES or (mt and now - mt < max_age_h * 3600)):
            continue
        out.append({"task": tid(td), "task_dir": td, "feed": fp, "feed_exists": mt is not None,
                    "status": st.get("status"), "round": st.get("round"), "host": st.get("driver_host"),
                    "model": st.get("model"),
                    "feed_mtime": C._dt.datetime.fromtimestamp(mt).astimezone().isoformat(timespec="seconds") if mt else None})
    return out


def cmd_feeds(a):
    rows = feed_tasks(all_tasks=a.all)
    if a.json:
        for r in rows:
            print(json.dumps(r, ensure_ascii=False))
        return 0
    if not rows:
        print("没有可显示的任务（--all 列出全部登记任务）")
        return 0
    for r in rows:
        print(f"{C.pad(C.clip(r['task'], 28), 28)} {C.pad(str(r['status']), 14)} r{r['round'] or 0:<3} "
              f"{C.pad(str(r['host'] or '-'), 9)} {r['feed'] if r['feed_exists'] else '（还没有 feed）'}")
    return 0


class FeedTail:
    """跟随一个 feed.jsonl：只读新增字节，半行留到下次；文件被替换/截短时从头读。"""
    def __init__(self, path, task):
        self.path, self.task = path, task
        self.pos, self.buf, self.ino = 0, b"", None

    def seek_tail(self, max_bytes=4 * 1024 * 1024):
        try:
            st = os.stat(self.path)
        except OSError:
            return
        if st.st_size > max_bytes:
            self.pos, self.ino, self.buf = st.st_size - max_bytes, st.st_ino, b""
            with open(self.path, "rb") as f:
                f.seek(self.pos)
                f.readline()
                self.pos = f.tell()

    def read_new(self):
        try:
            st = os.stat(self.path)
        except OSError:
            return []
        if self.ino is not None and (st.st_ino != self.ino or st.st_size < self.pos):
            self.pos, self.buf = 0, b""
        self.ino = st.st_ino
        if st.st_size <= self.pos:
            return []
        with open(self.path, "rb") as f:
            f.seek(self.pos)
            data = f.read()
        self.pos += len(data)
        lines = (self.buf + data).split(b"\n")
        self.buf = lines.pop()
        out = []
        for ln in lines:
            if not ln.strip():
                continue
            try:
                out.append(json.loads(ln.decode("utf-8", "replace")))
            except ValueError:
                continue
        return out


ACTOR_STYLE = {   # actor -> (显示名, ANSI 颜色, 缩进)
    "commander": ("指挥者", "1;33", 0),
    "driver": ("驱动", "90", 2),
    "codex": ("Codex", "36", 4),
    "codex_subagent": ("子代理", "34", 6),
}
KIND_LABEL = {
    "start": "启动", "resume": "续接", "handoff": "交接", "answer": "回答", "steer": "插话", "queue": "排队",
    "interrupt": "打断", "stop": "停止", "rework": "返工", "state_change": "状态", "turn_start": "开始一轮",
    "turn_end": "本轮结束", "agent_message": "说", "reasoning": "思考", "command_start": "$", "command_end": "命令结束",
    "file_change": "改文件", "tool_call": "工具", "question": "提问", "tool_result": "工具返回", "deliver": "送达",
    "token_usage": "token", "error": "错误", "usage_limit": "额度用完", "circuit_open": "熔断", "retry": "重试",
    "done": "完成", "exit": "退出", "warn": "警告", "info": "信息", "subagent": "子代理", "compaction": "压缩",
    "item": "条目", "approval": "请求审批", "approval_decision": "审批结果", "auto_review": "自动审查",
}
LINE_LIMIT = {"command_end": 8, "command_start": 6, "turn_start": 6, "deliver": 6, "reasoning": 30, "agent_message": 60, "file_change": 12}
QUIET_KINDS = {"token_usage"}


def _paint(on, code, s):
    return f"\033[{code}m{s}\033[0m" if on and code else s


def render_record(r, color=False, full=False, multi=False):
    """把一条 feed 记录渲染成若干行文本（参考实现：按 actor 着色、缩进）。"""
    actor, kind = r.get("actor"), r.get("kind")
    ex = r.get("extra") or {}
    name, col, ind = ACTOR_STYLE.get(actor, (str(actor), "0", 2))
    text = str(r.get("text") or "")
    ts = str(r.get("ts") or "")[11:19]
    head = f"{ts} #{r.get('seq')} r{r.get('round') if r.get('round') is not None else '-'}"
    if multi:
        head = f"[{C.clip(str(r.get('task')), 20)}] " + head
    label = KIND_LABEL.get(kind, kind)
    kcol = col
    if kind in ("error", "usage_limit", "circuit_open") or (kind == "command_end" and ex.get("exit_code") not in (0, None)):
        kcol = "1;31"
    elif kind == "done":
        kcol = "1;32"
    elif kind in ("question", "approval"):
        kcol = "1;35"
    elif kind == "auto_review" and ex.get("status") not in ("approved", "inProgress"):
        kcol = "33"
    elif kind == "reasoning":
        kcol = "2;3;35"
    elif kind == "agent_message" and ex.get("phase") == "final_answer":
        kcol = "1;37"
    elif kind in ("state_change", "token_usage", "info"):
        kcol = "90"
    body_col = "2" if kind in ("command_end", "turn_start", "deliver", "tool_result") else (
        "2;3;35" if kind == "reasoning" else "")
    by = f"（{ex['by']}）" if ex.get("by") else ""
    first, rest = "", []
    lines = text.splitlines() or [""]
    if kind == "turn_start" and actor != "codex_subagent":
        first = f"第 {r.get('round')} 轮（{ex.get('why') or ''}）"
        rest = lines
    elif kind == "turn_end":
        dur = ex.get("duration_ms")
        first = f"{ex.get('status')}" + (f" {dur / 1000:.0f}s" if isinstance(dur, (int, float)) else "") + \
                (f" 错误：{ex.get('error')}" if ex.get("error") else "")
    elif kind == "command_start":
        first, rest = lines[0], lines[1:]
    elif kind == "command_end":
        dur = ex.get("duration_ms")
        first = f"exit={ex.get('exit_code')}" + (f" {dur}ms" if dur is not None else "") + \
                (f"（输出 {ex.get('output_chars')} 字符，已截断）" if ex.get("truncated") else "")
        rest = [x for x in lines if x.strip()] if text.strip() else []
    elif kind == "token_usage":
        first = f"本次 {ex.get('last')} 累计 {ex.get('total')}" + ("  [扣住提问期间]" if ex.get("during_hold") else "")
    elif kind == "question":
        first = f"{ex.get('qid')}{'（阻塞）' if ex.get('blocking') else '（非阻塞）'} {lines[0]}"
        rest = lines[1:]
        for k2, lab in (("options", "选项"), ("recommend", "推荐"), ("why", "理由"), ("impact", "影响")):
            v = ex.get(k2)
            if v:
                rest.append(f"{lab}：{' / '.join(map(str, v)) if isinstance(v, list) else v}")
    elif kind == "answer":
        first = f"{ex.get('qid')} {ex.get('decision_id') or ''}{by} {lines[0]}"
        rest = lines[1:]
    elif kind == "tool_call":
        first = f"{ex.get('tool')}：{lines[0]}"
        rest = lines[1:]
    elif kind == "tool_result":
        extra_s = f"{ex.get('result')}"
        if ex.get("hold_sec") is not None:
            extra_s += f"，扣住 {ex.get('hold_sec')}s，期间采样 {ex.get('samples_during_hold')} 次"
        first = f"{ex.get('tool')}（{extra_s}）"
        rest = lines
    elif kind == "done":
        first = f"{ex.get('outcome')} {lines[0]}"
        rest = lines[1:] + ([f"文件：{', '.join(ex.get('files_modified') or [])}"] if ex.get("files_modified") else [])
    elif kind == "usage_limit":
        first = f"恢复时间 {ex.get('reset_at')}：{lines[0]}"
        rest = lines[1:]
    elif kind == "agent_message":
        label = "回答（本轮最终）" if ex.get("phase") == "final_answer" else "说"
        first, rest = lines[0], lines[1:]
    elif kind == "approval":
        first = f"{ex.get('aid')} {lines[0]}"
        rest = lines[1:] + [f"可选：{' / '.join(ex.get('decisions') or [])}"]
        if ex.get("command") and ex.get("command") not in lines[0]:
            rest.append(f"命令：{ex['command']}")
        for c in (ex.get("changes") or [])[:10]:
            rest.append(f"{c.get('kind')} {c.get('path')}")
    elif kind == "auto_review":
        first, rest = lines[0], lines[1:]
        if ex.get("rationale"):
            rest.append(f"理由：{C.clip(str(ex['rationale']), 300)}" + (f"（风险 {ex['risk']}）" if ex.get("risk") else ""))
    elif kind == "approval_decision":
        first = f"{ex.get('aid')} → {ex.get('decision')}（{ex.get('by')}）" + (f" {lines[0]}" if lines[0] and actor == "driver" else "")
    elif kind == "rework":
        first = f"{ex.get('w')}（{ex.get('n')}/{ex.get('limit')}，{ex.get('via')}）{by} {lines[0]}"
        rest = lines[1:]
    else:
        first, rest = f"{by}{' ' if by else ''}{lines[0]}".strip(), lines[1:]
    lim = None if full else LINE_LIMIT.get(kind, 20)
    more = 0
    if lim is not None and len(rest) > lim:
        if kind == "command_end":
            more, rest = len(rest) - lim, rest[-lim:]   # 命令输出看结尾
        else:
            more, rest = len(rest) - lim, rest[:lim]
    pad = " " * ind
    out = []
    if kind == "turn_start" and actor != "codex_subagent":
        out.append(_paint(color, "90", f"{head} " + "─" * 8 + f" {name} 开始{first} " + "─" * 8))
        first = None
    else:
        out.append(f"{_paint(color, '90', head)} {pad}{_paint(color, col, name)} {_paint(color, kcol, label)} "
                   f"{_paint(color, body_col if kind not in ('question', 'done', 'error') else kcol, first)}")
    bpad = " " * (len(head) + 1 + ind + 4)
    if more and kind == "command_end":
        out.append(_paint(color, "90", f"{bpad}…（前面还有 {more} 行，--full 看全部）"))
    for x in rest:
        out.append(bpad + _paint(color, body_col, x))
    if more and kind != "command_end":
        out.append(_paint(color, "90", f"{bpad}…（还有 {more} 行，--full 看全部）"))
    return out


def cmd_watch(a):
    color = (a.color or (sys.stdout.isatty() and not os.environ.get("NO_COLOR"))) and not a.no_color
    multi = not a.tasks
    t_start = time.time()
    tails = {}

    def wanted(r):
        if a.since is not None and int(r.get("seq") or 0) <= a.since:
            return False
        if not a.verbose and r.get("kind") in QUIET_KINDS:
            return False
        return True

    def emit(r):
        if a.json:
            print(json.dumps(r, ensure_ascii=False))
        else:
            for ln in render_record(r, color=color, full=a.full, multi=multi):
                print(ln)

    def discover():
        if not multi:
            return [(C.feed_path(td), tid(td)) for td in (resolve_task(t) for t in a.tasks)]
        return [(e["feed"], e["task"]) for e in feed_tasks(all_tasks=a.all_tasks)]

    first = []
    for fp, name in discover():
        t = FeedTail(fp, name)
        if not a.all and a.since is None:
            t.seek_tail()
        tails[fp] = t
        first += [r for r in t.read_new() if wanted(r)]
    first.sort(key=lambda r: (str(r.get("ts")), int(r.get("seq") or 0)))
    if not a.all and a.since is None and a.last >= 0:
        first = first[-a.last:] if a.last else []
    try:
        for r in first:
            emit(r)
        sys.stdout.flush()
        if a.no_follow:
            return 0
        last_disc = time.time()
        while True:
            got = False
            for t in list(tails.values()):
                for r in t.read_new():
                    if wanted(r):
                        emit(r)
                        got = True
            if got:
                sys.stdout.flush()
            if multi and time.time() - last_disc > 5:
                last_disc = time.time()
                for fp, name in discover():
                    if fp not in tails:
                        t = FeedTail(fp, name)
                        tails[fp] = t
                        for r in t.read_new():   # 新出现的任务：只显示 watch 启动之后的记录
                            pt = C.parse_iso(r.get("ts"))
                            if wanted(r) and (pt is None or pt.timestamp() >= t_start - 1):
                                emit(r)
            time.sleep(a.interval)
    except (KeyboardInterrupt, BrokenPipeError):
        try:
            sys.stdout.close()
        except Exception:
            pass
        return 0


# ================================================================ main
HELP = """codexctl —— Codex 任务控制层（不调用大模型）
  start <task_dir> [--model M] [--effort E] [--sandbox read-only|workspace-write|danger-full-access]
        [--approval untrusted|on-request|never] [--approvals-reviewer user|auto_review]
        [--plan-only] [--prompt 文本|@文件] [--workdir DIR] [--force]
                                   不给 --model/--effort/--sandbox/--approval/--approvals-reviewer 就沿用你自己的 Codex 配置；
                                   --approvals-reviewer user = 越权请求都交给用户批，auto_review = Codex 自带的自动审查
  ps [--all]                       一屏列出登记的任务（默认只列运行中/24 小时内有变化/有待答问题的）
  show <task>                      单任务摘要（≤60 行）
  answer <task> Q<n> <答案|@文件> [--by 决定人] [--force]   --force=改答，驱动以“[指挥者更正 Q<n>]”再送达
  approve --by 用户 <task> A<n> <决定>   用户本人批准/拒绝 Codex 的审批请求（决定见 show；在 Claude Code 里运行一律拒绝）
  steer <task> <消息|@文件>        本轮中途插话
  queue <task> <消息|@文件>        排队，本轮结束后发出
  interrupt <task> [原因]          打断本轮（驱动不在运行时拒绝）
                                   steer/queue/interrupt 加 --by 用户 = 用户本人的话：decisions.md 记 U<k>，
                                   Codex 收到的消息以“[用户插话] ”/“[用户排队消息] ”开头
  stop <task> [原因]               停止驱动（60 秒没反应按进程组 TERM→KILL，连同 codexd-detach 登记的后台作业）；
                                   对失联任务=标为 stopped、不再自动续接
  resume <task> [提示|@文件] [--force]       续接原会话（失联、熔断后人工放行、被停止后）
  handoff <task> [--model M] [--effort E] [--reason 文本] [--no-start]   生成交接包并开新会话
  wait [--any | <task>...] [--timeout 秒]   阻塞到出现需要判断的事件；顺带做失联检测
  rework <task> <缺陷说明|@文件> [--defect-ids F1,F2] [--files 文件...] [--by 决定人]
                                   返工（上限见 policy.toml）：快照 snap_w<n>/、decisions.md 记 W<n>，再排队/续接把返工指令发给 Codex
  watch [<task>...] [--all] [--since N] [--last N] [--verbose] [--full] [--no-follow] [--json] [--color|--no-color]
                                   实时跟随 run/feed.jsonl（不给任务 = 所有运行中/24 小时内有变化的任务合并显示）
  feeds [--json] [--all]           列出各任务 feed.jsonl 路径（供外部可视化程序发现任务）
start/answer/steer/queue/interrupt/stop/resume/handoff/rework 都可加 --by 决定人（默认 $CODEXD_BY 或 Claude），写进 feed。
<task> 可以是任务目录路径或任务名（目录名）。全局目录 $CODEXD_HOME（默认 ~/.codexd）。
在 Claude Code 里运行时（环境变量 CLAUDE_CODE_SESSION_ID），带任务的子命令把该会话记进登记表的 claude_session_ids。"""


def build_parser():
    p = argparse.ArgumentParser(prog="codexctl", add_help=False)
    sub = p.add_subparsers(dest="cmd")
    s = sub.add_parser("start")
    s.add_argument("task_dir")
    for o in ("--model", "--effort", "--prompt", "--workdir"):
        s.add_argument(o)
    s.add_argument("--sandbox", choices=SANDBOX_MODES)
    s.add_argument("--approval", choices=APPROVAL_POLICIES)
    s.add_argument("--approvals-reviewer", dest="approvals_reviewer", choices=APPROVALS_REVIEWERS)
    s.add_argument("--plan-only", action="store_true")
    s.add_argument("--force", action="store_true")
    s.add_argument("--by", default=DEFAULT_BY)
    s = sub.add_parser("ps")
    s.add_argument("--all", action="store_true")
    s = sub.add_parser("show")
    s.add_argument("task")
    s = sub.add_parser("answer")
    s.add_argument("task")
    s.add_argument("qid")
    s.add_argument("answer")
    s.add_argument("--by", default=DEFAULT_BY)
    s.add_argument("--force", action="store_true")
    s = sub.add_parser("approve")
    s.add_argument("task")
    s.add_argument("aid")
    s.add_argument("decision")
    s.add_argument("--by", default=None)
    for k in ("steer", "queue"):
        s = sub.add_parser(k)
        s.add_argument("task")
        s.add_argument("message")
        s.add_argument("--by", default=DEFAULT_BY)
    for k in ("interrupt", "stop"):
        s = sub.add_parser(k)
        s.add_argument("task")
        s.add_argument("reason", nargs="?")
        s.add_argument("--by", default=DEFAULT_BY)
    s = sub.add_parser("resume")
    s.add_argument("task")
    s.add_argument("prompt", nargs="?")
    s.add_argument("--force", action="store_true")
    s.add_argument("--by", default=DEFAULT_BY)
    s = sub.add_parser("handoff")
    s.add_argument("task")
    for o in ("--model", "--effort", "--reason"):
        s.add_argument(o)
    s.add_argument("--no-start", action="store_true")
    s.add_argument("--by", default=DEFAULT_BY)
    s = sub.add_parser("rework")
    s.add_argument("task")
    s.add_argument("defects")
    s.add_argument("--defect-ids")
    s.add_argument("--files", nargs="*")
    s.add_argument("--by", default=DEFAULT_BY)
    s = sub.add_parser("watch")
    s.add_argument("tasks", nargs="*")
    s.add_argument("--all", action="store_true", help="从头显示全部历史")
    s.add_argument("--all-tasks", action="store_true", help="不给任务时包括所有登记任务")
    s.add_argument("--since", type=int)
    s.add_argument("--last", type=int, default=30)
    s.add_argument("--verbose", action="store_true")
    s.add_argument("--full", action="store_true")
    s.add_argument("--no-follow", action="store_true")
    s.add_argument("--json", action="store_true")
    s.add_argument("--color", action="store_true")
    s.add_argument("--no-color", action="store_true")
    s.add_argument("--interval", type=float, default=0.3)
    s = sub.add_parser("feeds")
    s.add_argument("--json", action="store_true")
    s.add_argument("--all", action="store_true")
    s = sub.add_parser("wait")
    s.add_argument("tasks", nargs="*")
    s.add_argument("--any", action="store_true")
    s.add_argument("--timeout", type=float)
    sub.add_parser("help")
    return p


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    if not argv or argv[0] in ("help", "-h", "--help"):
        print(HELP)
        return 0
    p = build_parser()
    try:
        a = p.parse_args(argv)
    except SystemExit as e:
        print(HELP, file=sys.stderr)
        return 2 if e.code else 0
    if argv and argv[0] == "approve" and C.in_claude_env():   # 先于参数解析：在 Claude 里怎么调用都拒绝
        print("codexctl approve：" + approve_refuse_text(), file=sys.stderr)
        return 2
    fn = {"start": cmd_start, "ps": cmd_ps, "show": cmd_show, "answer": cmd_answer, "approve": cmd_approve,
          "steer": lambda a: cmd_steer_queue(a, "steer"), "queue": lambda a: cmd_steer_queue(a, "queue"),
          "interrupt": cmd_interrupt, "stop": cmd_stop, "resume": cmd_resume, "handoff": cmd_handoff,
          "wait": cmd_wait, "rework": cmd_rework, "watch": cmd_watch, "feeds": cmd_feeds}[a.cmd]
    try:
        return fn(a)
    except CtlError as e:
        print(f"codexctl {a.cmd}：{e}", file=sys.stderr)
        return e.code
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    sys.exit(main())
