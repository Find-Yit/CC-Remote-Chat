#!/usr/bin/env python3
"""假驱动：按 plan.md 的驱动命令行接口和 run/ 文件约定行事，用 <task_dir>/fake_script.json 的剧本决定行为。
剧本：{"start": [步骤...], "resume": [步骤...], "ignore_stop": false, "spawn_child": false}
步骤：progress / ask / sleep / wait_ctl / done / circuit / usage_limit / hang / crash / set / write_raw
"""
import argparse
import json
import os
import subprocess
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.realpath(__file__))))
import common as C  # noqa: E402

ap = argparse.ArgumentParser()
ap.add_argument("task_dir")
ap.add_argument("--resume", action="store_true")
for o in ("--model", "--effort", "--prompt", "--workdir", "--sandbox", "--approval", "--approvals-reviewer"):
    ap.add_argument(o)
ap.add_argument("--plan-only", action="store_true")
A = ap.parse_args()
TD = os.path.realpath(A.task_dir)
RUN = C.run_dir(TD)
CTL = os.path.join(RUN, "ctl")
os.makedirs(os.path.join(CTL, "done"), exist_ok=True)
C.append_line(os.path.join(RUN, "fake_args.jsonl"), json.dumps({"argv": sys.argv[1:], "cwd": os.getcwd(),
              "env_task": os.environ.get("CODEXD_TASK_DIR"), "omp": os.environ.get("OMP_NUM_THREADS"),
              "env_keys": sorted(os.environ),
              "pgid": os.getpgrp(), "pid": os.getpid()}))
with open(os.path.join(TD, "fake_script.json")) as f:
    SCRIPT = json.load(f)
steps = SCRIPT.get("resume" if A.resume else "start", [])
if A.resume and "resume" not in SCRIPT:
    steps = [{"op": "done", "summary": "续接后完成"}]

try:
    st = C.read_state(TD, missing_ok=True) or {}
except C.CtlError:
    st = {}
hi = C.host_info()
st.update({"task_id": os.path.basename(TD), "status": "running", "driver_pid": os.getpid(),
           "driver_start": C.proc_starttime(os.getpid()), "driver_host": hi["host"], "driver_boot_id": hi["boot_id"],
           "driver_slurm_job": hi["slurm_job"], "round": int(st.get("round") or 0) + 1,
           "model": A.model or st.get("model"), "effort": A.effort or st.get("effort"),
           "sandbox": A.sandbox or st.get("sandbox"), "approval_policy": A.approval or st.get("approval_policy"),
           "workdir": A.workdir, "current": "开始", "last_event_at": C.now_iso()})
if not A.resume:
    st["thread_id"] = f"thr-{os.getpid()}"
st.setdefault("started_at", C.now_iso())
st.setdefault("consecutive_failures", 0)
C.write_state(TD, st)
C.append_events_log(TD, "start", f"fake driver round {st['round']} resume={A.resume}")


def save(**kw):
    st.update(kw)
    st["heartbeat_at"] = C.now_iso()
    C.write_state(TD, st)


def rec(line):
    C.append_line(os.path.join(RUN, "fake_received.log"), line)


def handle_ctl():
    n = 0
    for name in sorted(os.listdir(CTL)):
        p = os.path.join(CTL, name)
        if name.startswith(".") or os.path.isdir(p):
            continue
        if name == "stop" and SCRIPT.get("ignore_stop"):
            continue
        with open(p, encoding="utf-8") as f:
            body = f.read()
        kind = name.split("-", 1)[0]
        rec(f"{kind} {body.strip()}")
        os.replace(p, os.path.join(CTL, "done", name))
        n += 1
        if kind == "steer":
            C.append_event(TD, "steer_ack", "已收到插话")
        if name == "stop":
            save(status="stopped", current="收到 stop")
            C.append_events_log(TD, "stopped", body.strip())
            sys.exit(130)
    return n


def idle(sec):
    t_end = time.time() + sec
    while time.time() < t_end:
        handle_ctl()
        time.sleep(0.1)


if SCRIPT.get("spawn_child"):
    child = subprocess.Popen(["sleep", "1000"])
    C.atomic_write_text(os.path.join(RUN, "fake_child.pid"), str(child.pid))

for s in steps:
    op = s["op"]
    handle_ctl()
    if op == "progress":
        C.append_line(os.path.join(RUN, "progress.log"), f"{time.strftime('%T')} {s.get('step', '')} {s.get('note', '')}")
        C.append_event(TD, "progress", s.get("note", ""))
        save(current=s.get("note", ""))
    elif op == "ask":
        q = {k: v for k, v in s.items() if k != "op"}
        q.setdefault("blocking", True)
        q["round"] = st["round"]
        qid = q["id"]
        C.atomic_write_json(os.path.join(RUN, "questions", qid + ".json"), q)
        save(status="waiting_answer" if q["blocking"] else "running", pending_questions=st.get("pending_questions", []) + [qid])
        if q["blocking"]:
            C.append_event(TD, "question", f"{qid}：{q.get('question')}", question_ids=[qid])
            ap_ = os.path.join(RUN, "answers", qid + ".json")
            while not os.path.exists(ap_):
                idle(0.2)
            ans = C.read_json(ap_)
            rec(f"answer {qid} {ans['answer']}")
            save(status="running", pending_questions=[x for x in st["pending_questions"] if x != qid])
    elif op == "sleep":
        idle(s.get("sec", 1))
    elif op == "wait_ctl":
        got, t_end = 0, time.time() + s.get("timeout", 20)
        while got < s.get("count", 1) and time.time() < t_end:
            got += handle_ctl()
            time.sleep(0.1)
    elif op == "done":
        C.atomic_write_text(os.path.join(RUN, f"codex_report.r{st['round']}.md"), s.get("report", "# 汇报\n完成。\n"))
        save(status="done", outcome=s.get("outcome", "succeeded"), summary=s.get("summary", "完成"))
        C.append_event(TD, "done", s.get("summary", "完成"), outcome=s.get("outcome", "succeeded"))
        sys.exit(0)
    elif op == "circuit":
        save(status="failed", consecutive_failures=s.get("n", 3),
             error={"class": "circuit_open", "message": "连续 3 轮网络错误"})
        C.append_event(TD, "circuit_open", "连续 3 轮失败，已熔断")
        sys.exit(3)
    elif op == "usage_limit":
        reset = time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(time.time() + s.get("reset_in_sec", 3600)))
        reset = C.parse_iso(reset).isoformat()
        save(status="failed", error={"class": "usage_limit", "message": "You've hit your usage limit", "reset_at": reset})
        C.append_event(TD, "usage_limit", f"额度用完，恢复时间 {reset}", reset_at=reset)
        sys.exit(3)
    elif op == "hang":
        while True:
            idle(0.5)
            save()
    elif op == "crash":
        os._exit(1)
    elif op == "set":
        save(**s["fields"])
    elif op == "write_raw":
        os.makedirs(os.path.join(RUN, "raw"), exist_ok=True)
        with open(os.path.join(RUN, "raw", f"r{st['round']}.jsonl"), "w") as f:
            for i in range(s.get("n_msgs", 10)):
                f.write(json.dumps({"method": "item/completed", "params": {"item": {
                    "type": "agentMessage", "id": f"m{i}", "text": f"第 {i} 条消息 " + "很长的说明" * s.get("msg_len", 50)}}},
                    ensure_ascii=False) + "\n")
            for i in range(s.get("n_fail", 5)):
                f.write(json.dumps({"method": "item/completed", "params": {"item": {
                    "type": "commandExecution", "id": f"c{i}", "command": f"python train.py --bad {i}", "exitCode": 1,
                    "aggregatedOutput": "Traceback ... ValueError: bad"}}}) + "\n")
            f.write(json.dumps({"method": "item/completed", "params": {"item": {
                "type": "commandExecution", "id": "ok", "command": "ls", "exitCode": 0}}}) + "\n")
handle_ctl()
save(status="done", outcome="succeeded", summary="剧本结束")
sys.exit(0)
