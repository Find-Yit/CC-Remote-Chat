#!/usr/bin/env python3
"""重新生成 fixtures/codex/generic_link/（SPEC §17.6 / §17.8）：通用版 codexd（plugins/codex-commander/codexd）与本程序的契约样例。

用法：python3 tools/gen_codex_generic_fixture.py            # 约 20 秒；只写 fixtures/codex/generic_link/
      python3 tools/gen_codex_generic_fixture.py --keep     # 保留临时目录（排查用）

做法（全部在临时目录里，绝不启动真 Codex、绝不碰真实的 ~/.codex、~/.codexd、~/.claude*）：
- 临时 HOME / CODEXD_HOME（= 临时 HOME/.codexd）/ CODEX_HOME / TMPDIR；CODEXD_CODEX_BIN 指向 codexd 自带的
  tests/fake_appserver.py（按剧本回放 app-server 协议）。macOS 上整个脚本在 sandbox-exec 里重新运行：
  禁止读写真实的 ~/.codex、~/.codexd，禁止写 ~/.claude、~/.claude.json（同 codexd 的 tests/run_tests.sh）。
- 用 codexd 自己的 install.sh 装进临时 HOME/.codexd（app/<版本>/ + bin/codexctl 软链接），核对 node_agent.codex_find_ctl 找到它。
- 场景：Claude 会话 X（CLAUDECODE=1、CLAUDE_CODE_SESSION_ID=X）`codexctl start`；第 1 轮 Codex 请求命令审批 A1 →
  先用带 CLAUDE 变量的环境调 approve（必须 rc 2）→ 按本程序的 argv（node_agent.codex_ctl_argv）+ 去掉 CLAUDE 变量的环境
  （codex_ctl_env）批准（rc 0）→ 再批一次（rc 3）；Codex 跑命令、请求改文件 A2 → 用户打断本轮（A2 失效，actor=driver）；
  用户排队「继续」→ 第 2 轮：requestUserInput 提问 Q1 → 用户回答；ask_commander 提问 Q2 → Claude（指挥者）回答；
  用户插话（以 - 开头）→ 驱动送达；Codex 最终回答 → report_done → done。
- 中途在 A1 待批、A2 待批、Q1 待答、Q2 待答时各记一份 state.json 快照与当时 feed 的最后 seq（snapshots.json）。
- 产物脱敏：临时目录 → /home/user，主机名 / 用户名 → 占位；最后扫描不得出现真实 HOME、用户名、主机名、/private/、/var/folders。
"""
from __future__ import annotations

import json
import os
import platform
import re
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import time

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CODEXD = os.path.join(REPO, "plugins", "codex-commander", "codexd")
FAKE_SERVER = os.path.join(CODEXD, "tests", "fake_appserver.py")
OUT = os.path.join(REPO, "fixtures", "codex", "generic_link")
SBX_FLAG = "CCR_GENFIX_SANDBOXED"

X = "aaaaaaaa-1111-4222-8333-444444444444"      # Claude 会话 X 的 session id（假 UUID）
PH_HOME = "/home/user"
TASK = "genlink"

FAST_POLICY = """
[retry]
max_retries = 3
backoff_minutes = [0.01, 0.01, 0.01]
[circuit]
max_consecutive_failures = 3
[driver]
ask_hold_minutes = 2
ask_hold_max_samples = 3
heartbeat_sec = 1
job_poll_sec = 0.2
slurm_poll_sec = 0.5
"""

FC_ITEM = {"type": "fileChange", "id": "fc1", "status": "inProgress",
           "changes": [{"path": "$WD/durfmt.py", "kind": {"type": "update", "move_path": None},
                        "diff": "@@ -1,2 +1,2 @@\n-def parse(s):\n+def parse(s: str) -> int:\n     return int(s)\n"}]}


def req(method, params, **kw):
    return dict({"op": "request", "method": method, "timeout": 120, "params": params}, **kw)


def script(wd):
    fc = json.loads(json.dumps(FC_ITEM).replace("$WD", wd))
    turn1 = [
        {"op": "reasoning", "summary": ["**Reading the task card**\n\n先看任务卡和现有代码。"]},
        {"op": "msg", "text": "先跑一下现有测试，看看基线。", "phase": "commentary"},
        req("item/commandExecution/requestApproval",
            {"itemId": "call_1", "startedAtMs": 1, "command": "/bin/bash -lc 'python3 -m pytest -q'", "cwd": wd,
             "reason": "运行测试需要网络（下载依赖）", "environmentId": "local"}),
        {"op": "cmd", "command": "/bin/bash -lc 'python3 -m pytest -q'", "exit": 0},
        {"op": "msg", "text": "基线通过。接下来给 parse 加类型注解。", "phase": "commentary"},
        {"op": "started", "item": fc},
        req("item/fileChange/requestApproval", {"itemId": "fc1", "startedAtMs": 1, "reason": "修改 durfmt.py"}),
        {"op": "hang"},
    ]
    turn2 = [
        {"op": "msg", "text": "好的，不改 durfmt.py。先确认两个问题。", "phase": "commentary"},
        req("item/tool/requestUserInput", {"itemId": "rui1", "questions": [
            {"id": "unit", "header": "单位", "question": "时长默认用什么单位输出？", "isOther": True, "isSecret": False,
             "options": [{"label": "秒", "description": "整数秒"}, {"label": "毫秒", "description": "整数毫秒"}]}]}),
        {"op": "tool", "tool": "ask_commander", "timeout": 120, "args": {"blocking": True, "questions": [
            {"question": "非法输入抛 ValueError 还是返回 None？", "options": ["ValueError", "None"], "recommend": "ValueError",
             "why": "调用方能直接看到失败", "impact": "决定单元测试的断言"}]}},
        {"op": "wait_steer", "count": 1, "timeout": 60},
        {"op": "msg", "text": "已按要求完成：单位用秒，非法输入抛 ValueError，README 也更新了。", "phase": "final_answer"},
        {"op": "tool", "tool": "report_done", "args": {"outcome": "succeeded",
                                                       "summary": "实现了 parse / format。非法输入抛 ValueError。README 已更新。",
                                                       "files_modified": ["durfmt.py", "README.md"]}},
    ]
    return {"turns": [turn1, turn2]}


# ---------------------------------------------------------------- sandbox
def reexec_in_sandbox():
    if os.environ.get(SBX_FLAG) == "1" or platform.system() != "Darwin" or not os.access("/usr/bin/sandbox-exec", os.X_OK):
        return
    real = os.path.realpath(os.path.expanduser("~"))
    prof = tempfile.NamedTemporaryFile("w", prefix="ccr-genfix-", suffix=".sb", delete=False)
    prof.write('(version 1)\n(allow default)\n'
               '(deny file-read* file-write* (subpath "%s/.codex") (subpath "%s/.codexd"))\n'
               '(deny file-write* (subpath "%s/.claude") (literal "%s/.claude.json"))\n' % (real, real, real, real))
    prof.close()
    env = dict(os.environ, **{SBX_FLAG: "1", "CCR_GENFIX_REAL_HOME": real})
    try:
        r = subprocess.run(["/usr/bin/sandbox-exec", "-f", prof.name, sys.executable, "-I", os.path.abspath(__file__)]
                           + sys.argv[1:], env=env)
    finally:
        os.unlink(prof.name)
    sys.exit(r.returncode)


# ---------------------------------------------------------------- 场景
class Run:
    def __init__(self, keep=False):
        sys.path.insert(0, REPO)
        from ccr import node_agent as NA   # noqa: E402  本程序真正用的 argv / env
        self.NA = NA
        self.keep = keep
        self.T = os.path.realpath(tempfile.mkdtemp(prefix="ccr-genfix-", dir="/tmp"))
        self.home = os.path.join(self.T, "home")
        self.chome = os.path.join(self.home, ".codexd")
        self.td = os.path.join(self.home, "codexd_demo", "tasks", TASK)
        self.wd = os.path.join(self.home, "codexd_demo", "wd")
        self.fake = os.path.join(self.T, "fake")
        for d in (self.chome, self.td, self.wd, self.fake, os.path.join(self.T, "codex"), os.path.join(self.T, "tmp")):
            os.makedirs(d)
        with open(os.path.join(self.chome, "policy.toml"), "w") as f:
            f.write(FAST_POLICY)
        with open(os.path.join(self.td, "task.md"), "w") as f:
            f.write("# 任务 genlink\n实现 durfmt.parse / durfmt.format，并补单元测试。\n")
        with open(os.path.join(self.fake, "script.json"), "w") as f:
            json.dump(script(self.wd), f, ensure_ascii=False)
        base = {k: v for k, v in os.environ.items()
                if not (k == "CLAUDECODE" or k.startswith("CLAUDE_CODE_") or k.startswith("CODEXD_")
                        or k.startswith("CODEX_") or k.startswith("CCR_GENFIX") or k == SBX_FLAG)}
        base.update(HOME=self.home, CODEX_HOME=os.path.join(self.T, "codex"), TMPDIR=os.path.join(self.T, "tmp"),
                    CODEXD_CODEX_BIN=FAKE_SERVER, CODEXD_FAKE_DIR=self.fake, CODEXD_PYTHON=sys.executable,
                    CODEXD_START_CHECK="0.5", CODEXD_POLL_INTERVAL="0.2", CODEXD_SUPERVISE_INTERVAL="0.5",
                    CODEXD_STOP_GRACE="20", CODEXD_KILL_WAIT="2")
        self.base = base
        # Claude Code 的 Bash 工具环境（会话 X）
        self.claude_env = dict(base, CLAUDECODE="1", CLAUDE_CODE_SESSION_ID=X, CLAUDE_CODE_ENTRYPOINT="cli")
        self.ctl_log = []
        self.snaps = []

    # -- helpers
    def install(self):
        r = subprocess.run(["sh", os.path.join(CODEXD, "install.sh")], env=self.base, capture_output=True, text=True,
                           timeout=120, cwd=self.T)
        if r.returncode != 0:
            raise SystemExit("install.sh 失败：\n%s\n%s" % (r.stdout, r.stderr))
        link = os.path.join(self.chome, "bin", "codexctl")
        found = self.NA.codex_find_ctl(self.home)
        assert found == link, (found, link)
        tgt = os.readlink(link)
        m = re.search(r"(?:^|/)app/([^/]+)/codexctl$", tgt)
        assert m, tgt
        self.version = m.group(1)
        self.ctl = link

    def claude(self, *args, check=True):
        """Claude 在 Bash 里调 codexctl（带 CLAUDE 变量、默认 --by）。"""
        r = subprocess.run([self.ctl] + list(args), env=self.claude_env, capture_output=True, text=True, timeout=90,
                           cwd=self.wd)
        if check and r.returncode != 0:
            raise SystemExit("codexctl %s rc=%s\n%s\n%s\n%s" % (args, r.returncode, r.stdout, r.stderr, self.dump()))
        return r

    def user(self, action, expect_rc=0, env=None, note=None, **kw):
        """本程序的 agent 调 codexctl：codex_ctl_argv + codex_ctl_env（去掉 CLAUDE 变量），cwd = CODEXD_HOME（同 op_codex_ctl）。"""
        argv = self.NA.codex_ctl_argv(self.ctl, action, self.td, **kw)
        e = self.NA.codex_ctl_env(self.claude_env) if env is None else env
        r = subprocess.run(argv, env=e, capture_output=True, text=True, timeout=90, cwd=self.chome)
        self.ctl_log.append({"note": note or action, "argv": argv[1:], "rc": r.returncode,
                             "stdout": r.stdout, "stderr": r.stderr})
        if r.returncode != expect_rc:
            raise SystemExit("%s：期望 rc %s，实际 %s\n%s\n%s\n%s" % (argv, expect_rc, r.returncode, r.stdout, r.stderr,
                                                                    self.dump()))
        return r

    def state(self):
        try:
            with open(os.path.join(self.td, "run", "state.json"), encoding="utf-8") as f:
                return json.load(f)
        except (OSError, ValueError):
            return {}

    def feed(self):
        p = os.path.join(self.td, "run", "feed.jsonl")
        if not os.path.exists(p):
            return []
        with open(p, encoding="utf-8") as f:
            return [json.loads(x) for x in f if x.strip()]

    def wait(self, pred, what, timeout=40):
        end = time.time() + timeout
        while time.time() < end:
            st = self.state()
            if st and pred(st):
                return st
            time.sleep(0.1)
        raise SystemExit("等待超时：%s\nstate=%s\n%s" % (what, json.dumps(self.state(), ensure_ascii=False)[:1500], self.dump()))

    def snap(self, name, st):
        time.sleep(0.3)   # 让同一时刻的 feed 写完
        st = self.state()
        seqs = [r.get("seq") for r in self.feed() if isinstance(r.get("seq"), int)]
        self.snaps.append({"name": name, "feed_last_seq": max(seqs) if seqs else None, "state": st})

    def dump(self):
        out = []
        for n in ("events.log", "driver.log"):
            p = os.path.join(self.td, "run", n)
            if os.path.exists(p):
                with open(p, encoding="utf-8", errors="replace") as f:
                    out.append("--- %s\n%s" % (n, "".join(f.readlines()[-25:])))
        return "\n".join(out)

    # -- 场景
    def scenario(self):
        self.install()
        self.claude("start", self.td, "--workdir", self.wd)
        st = self.wait(lambda s: s.get("status") == "waiting_approval" and s.get("pending_approvals") == ["A1"], "A1 待批")
        self.snap("A1_pending", st)
        # Claude 的环境里 approve 一律拒绝（不去掉 CLAUDE 变量）
        self.user("approve", expect_rc=2, env=dict(self.claude_env), note="approve_in_claude_env", aid="A1", decision="accept")
        self.user("approve", expect_rc=0, note="approve", aid="A1", decision="accept")
        self.user("approve", expect_rc=3, note="approve_again", aid="A1", decision="decline")
        st = self.wait(lambda s: s.get("status") == "waiting_approval" and s.get("pending_approvals") == ["A2"], "A2 待批")
        self.snap("A2_pending", st)
        self.user("interrupt", note="interrupt", text="先停一下，durfmt.py 先别改")
        self.wait(lambda s: not s.get("turn_id") and not s.get("pending_approvals"), "打断后空闲")
        self.user("approve", expect_rc=3, note="approve_expired", aid="A2", decision="accept")
        self.user("queue", note="queue", text="继续：不改 durfmt.py，先把问题问清楚")
        st = self.wait(lambda s: s.get("status") == "waiting_answer" and s.get("pending_questions") == ["Q1"], "Q1 待答")
        self.snap("Q1_pending", st)
        self.user("answer", note="answer_user", qid="Q1", text="秒")
        st = self.wait(lambda s: s.get("status") == "waiting_answer" and s.get("pending_questions") == ["Q2"], "Q2 待答")
        self.snap("Q2_pending", st)
        self.claude("answer", TASK, "Q2", "抛 ValueError")
        self.wait(lambda s: s.get("status") == "running" and not s.get("pending_questions"), "Q2 答完")
        time.sleep(0.5)
        self.user("steer", note="steer", text="-顺便把 README 也更新一下")
        self.wait(lambda s: s.get("status") == "done", "done", timeout=60)
        time.sleep(0.5)

    def cleanup(self):
        pids = []
        for p in (os.path.join(self.td, "run", "launches.jsonl"), os.path.join(self.fake, "launches.jsonl")):
            if os.path.exists(p):
                with open(p) as f:
                    pids += [json.loads(x).get("pid") for x in f if x.strip()]
        st = self.state()
        if st.get("driver_pid"):
            pids.append(st["driver_pid"])
        for pid in pids:
            try:
                if isinstance(pid, int) and os.getpgid(pid) == pid:
                    os.killpg(pid, signal.SIGKILL)
            except OSError:
                pass
        if not self.keep:
            shutil.rmtree(self.T, ignore_errors=True)
        else:
            print("保留临时目录：", self.T)

    # -- 脱敏与写出
    def sanitize(self, text):
        text = text.replace(self.home, PH_HOME).replace(self.T, "/tmp/ccr-genfix")
        real = os.environ.get("CCR_GENFIX_REAL_HOME") or os.path.realpath(os.path.expanduser("~"))
        text = text.replace(real, PH_HOME)
        for h in {socket.gethostname(), socket.gethostname().split(".")[0], platform.node()}:
            if h:
                text = text.replace(h, "host")
        user = os.environ.get("USER") or ""
        if len(user) >= 3:
            text = text.replace(user, "user")
        text = text.replace(sys.executable, "/usr/bin/python3")
        # 本机的启动会话 id（kern.bootsessionuuid / /proc/sys/kernel/random/boot_id）也换成固定值
        text = re.sub(r'("driver_boot_id":\s*")([a-z]+-)?[0-9A-Fa-f-]{16,}"', r'\1\g<2>00000000-0000-0000-0000-000000000000"', text)
        return text

    def write(self):
        files = {
            "registry.jsonl": open(os.path.join(self.chome, "registry.jsonl"), encoding="utf-8").read(),
            "feed.jsonl": open(os.path.join(self.td, "run", "feed.jsonl"), encoding="utf-8").read(),
            "state.json": json.dumps(self.state(), ensure_ascii=False, indent=1) + "\n",
            "snapshots.json": json.dumps(self.snaps, ensure_ascii=False, indent=1) + "\n",
            "ctl_log.json": json.dumps({"codexd_version": self.version, "calls": self.ctl_log},
                                       ensure_ascii=False, indent=1) + "\n",
        }
        files = {k: self.sanitize(v) for k, v in files.items()}
        bad = [re.escape(x) for x in (os.environ.get("CCR_GENFIX_REAL_HOME") or "", os.environ.get("USER") or "",
                                      socket.gethostname().split(".")[0]) if len(x) >= 3]
        bad += [r"/private/", r"/var/folders", r"/Users/"]
        for name, txt in files.items():
            for b in bad:
                if re.search(b, txt):
                    raise SystemExit("脱敏后 %s 里仍有 %r" % (name, b))
        os.makedirs(OUT, exist_ok=True)
        for name, txt in files.items():
            with open(os.path.join(OUT, name), "w", encoding="utf-8") as f:
                f.write(txt)
        print("已写入", OUT, "：", ", ".join(sorted(files)), "（codexd %s，feed %d 条）"
              % (self.version, files["feed.jsonl"].count("\n")))


def main():
    reexec_in_sandbox()
    if not os.path.isfile(os.path.join(CODEXD, "codexctl.py")):
        raise SystemExit("没有找到 %s" % CODEXD)
    r = Run(keep="--keep" in sys.argv)
    try:
        r.scenario()
        r.write()
    finally:
        r.cleanup()


if __name__ == "__main__":
    main()
