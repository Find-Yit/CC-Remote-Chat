"""通用版新增行为的测试：审批（只由用户决定）、Codex 官方提问 requestUserInput、环境变量清理、
状态库（默认 / 网络盘回退）、macOS / Linux 进程存活判定、没有 Slurm 时的协议与 wait_for_job、
0.163 / 0.171 字段差异的兜底、--sandbox / --approval 透传、stop 清理 codexd-detach 的后台作业、安装脚本。
全部用假 app-server（fake_appserver.py），不启动真 Codex。"""
import errno
import fcntl
import glob
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import time
import unittest

TESTS = os.path.dirname(os.path.realpath(__file__))
sys.path.insert(0, TESTS)
from test_driver import DriverBase, DONE, C, ROOT, CTL  # noqa: E402

sys.path.insert(0, ROOT)
import codex_drive as D  # noqa: E402
import codexctl as X  # noqa: E402

CMD_APPROVAL = {"op": "request", "method": "item/commandExecution/requestApproval", "timeout": 60,
                "params": {"itemId": "call_1", "startedAtMs": 1, "command": "rm -rf build", "cwd": "/w",
                           "reason": "清理旧产物", "environmentId": "local"}}
HANG = {"op": "hang"}
REFUSE = "codexctl approve：审批只能由用户在 CC Remote Chat 里操作"


def req(method, params, **kw):
    return dict({"op": "request", "method": method, "timeout": 60, "params": params}, **kw)


class GBase(DriverBase):
    hold = "0.5"

    def adir(self, td):
        """审批的权威目录 $CODEXD_HOME/approvals/<任务键>/（本测试的 CODEXD_HOME 是 self.home）。"""
        return os.path.join(self.home, "approvals", C.task_key(td))

    def feed(self, td):
        p = os.path.join(td, "run", "feed.jsonl")
        return [json.loads(x) for x in open(p, encoding="utf-8")] if os.path.exists(p) else []

    def kind(self, td, k):
        return [r for r in self.feed(td) if r["kind"] == k]

    def ctl_env(self, td, fd, extra, *args):
        env = dict(self.env, CODEXD_FAKE_DIR=fd, **extra)
        return subprocess.run([CTL] + list(args), capture_output=True, text=True, env=env, timeout=60, cwd=self.tmp)

    def approve(self, td, fd, aid, decision, check=True):
        r = self.ctl(td, fd, "approve", "--by", "用户", td, aid, decision, check=check)
        return r

    def results(self, fd, method=None):
        return [r for r in self.received(fd) if "request_result" in r and (method is None or r["request_result"] == method)]

    def pending(self, td, aids):
        return self.wait_state(td, lambda s: s.get("status") == "waiting_approval" and s.get("pending_approvals") == aids,
                               20, f"待审批 {aids}")


class GA01CommandApproval(GBase):
    def test_command_accept_with_guards(self):
        td, fd, wd = self.task("apc", [[CMD_APPROVAL, {"op": "msg", "text": "继续"}, DONE]])
        self.start(td, fd, wd, "--sandbox", "workspace-write", "--approval", "on-request")
        st = self.pending(td, ["A1"])
        ts = self.methods(fd, "thread/start")[0]
        self.assertEqual((ts["sandbox"], ts["approvalPolicy"]), ("workspace-write", "on-request"))
        ap = self.kind(td, "approval")
        self.assertEqual(len(ap), 1)
        r = ap[0]
        self.assertEqual((r["actor"], r["v"]), ("codex", 1))
        ex = r["extra"]
        self.assertEqual(ex["aid"], "A1")
        self.assertEqual(ex["method"], "item/commandExecution/requestApproval")
        self.assertEqual((ex["command"], ex["cwd"], ex["reason"]), ("rm -rf build", "/w", "清理旧产物"))
        self.assertEqual(ex["decisions"], ["accept", "acceptForSession", "decline", "cancel"])
        self.assertEqual(ex["item_id"], "call_1")
        self.assertEqual(ex["thread_id"], st["thread_id"])
        self.assertIn("rm -rf build", r["text"])
        self.assertTrue(os.path.exists(os.path.join(td, "run", "approvals", "A1.request.json")))   # 镜像
        self.assertTrue(os.path.exists(os.path.join(self.adir(td), "A1.request.json")))           # 权威
        # 唤醒事件：Claude 应该转告用户，不能自己批
        w = self.ctl(td, fd, "wait", "apc", "--timeout", "10")
        self.assertIn("A1", w.stdout)
        self.assertIn("不能代批", w.stdout)
        s = self.ctl(td, fd, "show", "apc").stdout
        self.assertIn("待用户审批：A1", s)
        self.assertIn("waiting_approval", s)
        # Claude 的工具环境里一律拒绝
        for extra in ({"CLAUDECODE": "1"}, {"CLAUDE_CODE_ENTRYPOINT": "cli"}, {"CLAUDE_CODE_SESSION_ID": "x"}):
            rr = self.ctl_env(td, fd, extra, "approve", "--by", "用户", td, "A1", "accept")
            self.assertEqual(rr.returncode, 2, extra)
            self.assertEqual(rr.stderr.strip().splitlines()[0], REFUSE)
        # 不是用户 / 决定不在可选范围 / 没有这个编号
        self.assertEqual(self.ctl(td, fd, "approve", td, "A1", "accept", check=False).returncode, 2)
        self.assertEqual(self.ctl(td, fd, "approve", "--by", "Claude", td, "A1", "accept", check=False).returncode, 2)
        rr = self.approve(td, fd, "A1", "maybe", check=False)
        self.assertEqual(rr.returncode, 2)
        self.assertIn("accept / acceptForSession / decline / cancel", rr.stderr)
        self.assertEqual(self.approve(td, fd, "A9", "accept", check=False).returncode, 2)
        self.assertFalse(os.path.exists(os.path.join(self.adir(td), "A1.json")))
        # 用户批准
        rr = self.approve(td, fd, "A1", "accept")
        dp = os.path.join(self.adir(td), "A1.json")
        self.assertEqual(rr.stdout.strip().split("，")[0], f"已投放 {dp}")
        st = self.done(td)
        self.assertEqual(st["pending_approvals"], [])
        self.assertEqual(self.results(fd)[0]["raw"]["result"], {"decision": "accept"})
        # 已决定 → 3
        rr = self.approve(td, fd, "A1", "decline", check=False)
        self.assertEqual(rr.returncode, 3)
        dec = self.kind(td, "approval_decision")
        self.assertEqual(len(dec), 1)
        self.assertEqual(dec[0]["actor"], "commander")
        self.assertEqual({k: dec[0]["extra"][k] for k in ("aid", "decision", "by")},
                         {"aid": "A1", "decision": "accept", "by": "用户"})
        self.assertTrue(dec[0]["extra"]["decision_id"].startswith("U"))
        dm = open(os.path.join(td, "decisions.md"), encoding="utf-8").read()
        self.assertRegex(dm, r"(?m)^U1 \[第1轮 用户审批\] A1 accept：")
        sc = [(r["extra"].get("from"), r["extra"].get("to")) for r in self.kind(td, "state_change")]
        self.assertIn(("running", "waiting_approval"), sc)
        self.assertIn(("waiting_approval", "running"), sc)

    def test_cancel_interrupts_turn_without_retry(self):
        td, fd, wd = self.task("apcancel", [[CMD_APPROVAL, HANG], [DONE]])
        self.start(td, fd, wd)
        self.pending(td, ["A1"])
        self.approve(td, fd, "A1", "cancel")
        st = self.wait_state(td, lambda s: not s.get("turn_id") and s.get("status") == "running"
                             and self.results(fd), 20, "cancel 后空闲")
        self.assertEqual(self.results(fd)[0]["raw"]["result"], {"decision": "cancel"})
        self.assertEqual(st["consecutive_failures"], 0)
        self.assertFalse([e for e in self.events(td) if e["type"] == "retry"])
        self.ctl(td, fd, "queue", "apcancel", "换个做法继续")
        self.done(td)


class GA02OtherApprovals(GBase):
    def test_file_change_permissions_elicitation(self):
        fc_item = {"type": "fileChange", "id": "fc1", "status": "inProgress",
                   "changes": [{"path": "/w/a.py", "kind": {"type": "update", "move_path": None},
                                "diff": "@@ -1 +1 @@\n-a\n+b\n"}]}
        perm = {"fileSystem": {"read": None, "write": ["/w/out"]}, "network": {"enabled": True}}
        turn = [
            {"op": "started", "item": fc_item},
            req("item/fileChange/requestApproval", {"itemId": "fc1", "startedAtMs": 1, "reason": "改代码"}),
            req("item/permissions/requestApproval", {"itemId": "p1", "startedAtMs": 1, "cwd": "/w",
                                                     "permissions": perm, "reason": "要写输出", "environmentId": "e"}),
            req("item/permissions/requestApproval", {"itemId": "p2", "startedAtMs": 1, "cwd": "/w",
                                                     "permissions": perm, "environmentId": "e"}),
            req("mcpServer/elicitation/request", {"serverName": "docs", "mode": "form", "message": "填写 API 名称",
                                                  "requestedSchema": {"type": "object", "properties": {
                                                      "name": {"type": "string"}}, "required": ["name"]}}),
            req("mcpServer/elicitation/request", {"serverName": "docs", "mode": "form", "message": "确认继续？",
                                                  "requestedSchema": {"type": "object", "properties": {}}}),
            req("mcpServer/elicitation/request", {"serverName": "web", "mode": "url", "message": "去网页登录",
                                                  "url": "https://example.invalid/login", "elicitationId": "e1"}),
            DONE]
        td, fd, wd = self.task("apo", [turn])
        self.start(td, fd, wd)
        self.pending(td, ["A1"])
        ex = self.kind(td, "approval")[0]["extra"]
        self.assertEqual(ex["changes"], [{"path": "/w/a.py", "kind": "update"}])
        self.assertIn("+b", ex["diff"])
        self.approve(td, fd, "A1", "decline")
        self.pending(td, ["A2"])
        ex = self.kind(td, "approval")[1]["extra"]
        self.assertEqual(ex["decisions"], ["accept", "acceptForSession", "decline"])
        self.assertEqual(ex["permissions"], perm)
        self.assertEqual(self.approve(td, fd, "A2", "cancel", check=False).returncode, 2)
        self.approve(td, fd, "A2", "acceptForSession")
        self.pending(td, ["A3"])
        self.approve(td, fd, "A3", "decline")
        self.pending(td, ["A4"])
        ex = self.kind(td, "approval")[3]["extra"]
        self.assertEqual(ex["decisions"], ["decline", "cancel"])   # 要填表的只能拒绝 / 取消
        self.assertEqual(ex["message"], "填写 API 名称")
        self.assertEqual(self.approve(td, fd, "A4", "accept", check=False).returncode, 2)
        self.approve(td, fd, "A4", "cancel")
        self.pending(td, ["A5"])
        self.assertEqual(self.kind(td, "approval")[4]["extra"]["decisions"], ["accept", "decline", "cancel"])
        self.approve(td, fd, "A5", "accept")
        self.pending(td, ["A6"])
        ex = self.kind(td, "approval")[5]["extra"]
        self.assertEqual(ex["decisions"], ["decline", "cancel"])
        self.assertEqual(ex["url"], "https://example.invalid/login")
        self.approve(td, fd, "A6", "decline")
        self.done(td)
        res = [r["raw"]["result"] for r in self.results(fd)]
        self.assertEqual(res, [
            {"decision": "decline"},
            {"permissions": perm, "scope": "session"},
            {"permissions": {}, "scope": "turn"},
            {"action": "cancel", "content": None},
            {"action": "accept", "content": {}},
            {"action": "decline", "content": None}])

    def test_available_decisions_and_human_command(self):
        """0.171 字段的兜底：availableDecisions 只取驱动支持的字符串决定；humanCommand 没有 acceptForSession。
        0.163 没有这两个字段时用默认四种（见 GA01）。"""
        turn = [req("item/commandExecution/requestApproval", {
                    "itemId": "c1", "startedAtMs": 1, "command": "curl example.invalid", "environmentId": "e",
                    "availableDecisions": ["accept", {"acceptWithExecpolicyAmendment": {"execpolicy_amendment": ["curl"]}},
                                           "decline"]}),
                req("item/commandExecution/requestApproval", {
                    "itemId": "c2", "startedAtMs": 1, "kind": "humanCommand", "command": "deploy",
                    "environmentId": "e"}),
                req("item/commandExecution/requestApproval", {
                    "itemId": "c3", "startedAtMs": 1, "environmentId": "e",
                    "networkApprovalContext": {"host": "pypi.org", "protocol": "https"}}),
                DONE]
        td, fd, wd = self.task("apd", [turn])
        self.start(td, fd, wd)
        self.pending(td, ["A1"])
        self.assertEqual(self.kind(td, "approval")[0]["extra"]["decisions"], ["accept", "decline"])
        self.approve(td, fd, "A1", "decline")
        self.pending(td, ["A2"])
        self.assertEqual(self.kind(td, "approval")[1]["extra"]["decisions"], ["accept", "decline", "cancel"])
        self.approve(td, fd, "A2", "decline")
        self.pending(td, ["A3"])
        a3 = self.kind(td, "approval")[2]
        self.assertIn("pypi.org", a3["text"])
        self.approve(td, fd, "A3", "decline")
        self.done(td)


class GA03Expiry(GBase):
    def expired(self, td, aid):
        return [r for r in self.kind(td, "approval_decision") if r["extra"]["aid"] == aid
                and r["extra"]["decision"] == "expired"]

    def test_withdrawn_by_codex(self):
        td, fd, wd = self.task("apw", [[dict(CMD_APPROVAL, withdraw_after=1.5), DONE]])
        self.start(td, fd, wd)
        self.pending(td, ["A1"])
        st = self.done(td)
        self.assertEqual(st["pending_approvals"], [])
        e = self.expired(td, "A1")
        self.assertEqual(len(e), 1)
        self.assertEqual((e[0]["actor"], e[0]["extra"]["by"]), ("driver", "驱动"))
        self.assertTrue(self.results(fd)[0]["withdrawn"])
        r = self.approve(td, fd, "A1", "accept", check=False)
        self.assertEqual(r.returncode, 3)
        self.assertIn("失效", r.stderr)

    def test_interrupt_expires(self):
        td, fd, wd = self.task("api", [[CMD_APPROVAL, HANG], [DONE]])
        self.start(td, fd, wd)
        self.pending(td, ["A1"])
        self.ctl(td, fd, "interrupt", "api", "先停一下", "--by", "用户")
        self.wait_state(td, lambda s: not s.get("turn_id") and s.get("status") == "running", 20, "打断后空闲")
        self.assertEqual(len(self.expired(td, "A1")), 1)
        self.assertEqual(self.approve(td, fd, "A1", "accept", check=False).returncode, 3)
        self.ctl(td, fd, "queue", "api", "继续")
        self.done(td)

    def test_driver_killed_then_resume_expires(self):
        td, fd, wd = self.task("apk", [[CMD_APPROVAL, HANG], [DONE]])
        self.start(td, fd, wd)
        st = self.pending(td, ["A1"])
        os.kill(st["driver_pid"], signal.SIGKILL)
        end = time.time() + 10
        while time.time() < end and C.pid_matches(st["driver_pid"], st["driver_start"]):
            time.sleep(0.1)
        r = self.approve(td, fd, "A1", "accept", check=False)
        self.assertEqual(r.returncode, 3, r.stdout + r.stderr)   # 驱动不在 → 请求已随之失效
        self.ctl(td, fd, "resume", "apk", "继续")
        self.done(td)
        e = self.expired(td, "A1")
        self.assertEqual(len(e), 1)
        self.assertIn("驱动重启", e[0]["extra"]["reason"])
        self.assertEqual(json.load(open(os.path.join(self.adir(td), "A1.json")))["decision"], "expired")

    def test_stop_expires(self):
        td, fd, wd = self.task("aps", [[CMD_APPROVAL, HANG]])
        self.start(td, fd, wd)
        self.pending(td, ["A1"])
        self.ctl(td, fd, "stop", "aps", "不做了")
        self.assertEqual(self.state(td)["status"], "stopped")
        self.assertEqual(len(self.expired(td, "A1")), 1)


class GQ01RequestUserInput(GBase):
    RUI = req("item/tool/requestUserInput", {"itemId": "rui1", "questions": [
        {"id": "color", "header": "颜色", "question": "用哪种颜色？", "isOther": True, "isSecret": False,
         "options": [{"label": "红", "description": "暖色"}, {"label": "蓝", "description": "冷色"}]}]})

    def test_question_answered(self):
        td, fd, wd = self.task("rui", [[self.RUI, DONE]])
        self.start(td, fd, wd)
        st = self.wait_state(td, lambda s: s.get("status") == "waiting_answer" and s.get("pending_questions") == ["Q1"],
                             20, "等回答")
        q = json.load(open(os.path.join(td, "run", "questions", "Q1.json")))
        self.assertEqual((q["source"], q["request_question_id"], q["blocking"]), ("requestUserInput", "color", True))
        rec = self.kind(td, "question")[0]
        self.assertEqual(rec["actor"], "codex")
        ex = rec["extra"]
        for k, v in (("qid", "Q1"), ("options", ["红", "蓝"]), ("recommend", None), ("why", None), ("impact", None),
                     ("blocking", True), ("source", "requestUserInput")):
            self.assertEqual(ex[k], v, k)
        self.assertIn("用哪种颜色", ex["question"])
        w = self.ctl(td, fd, "wait", "rui", "--timeout", "10")
        self.assertIn("Q1", w.stdout)
        self.ctl(td, fd, "answer", "rui", "Q1", "蓝", "--by", "用户")
        self.done(td)
        self.assertEqual(self.results(fd)[0]["raw"]["result"], {"answers": {"color": {"answers": ["蓝"]}}})
        self.assertEqual(self.state(td)["pending_questions"], [])

    def test_hold_timeout_then_next_round(self):
        with open(os.path.join(self.home, "policy.toml"), "w") as f:
            f.write("[driver]\nask_hold_minutes = 0.02\nheartbeat_sec = 1\n")
        td, fd, wd = self.task("ruito", [[self.RUI, {"op": "msg", "text": "先结束本轮"}], [DONE]])
        self.start(td, fd, wd)
        self.wait_state(td, lambda s: s.get("status") == "waiting_answer" and not s.get("turn_id") and self.results(fd),
                        20, "超时后空闲")
        ans = self.results(fd)[0]["raw"]["result"]["answers"]["color"]["answers"][0]
        self.assertIn("暂未答复", ans)
        self.ctl(td, fd, "answer", "ruito", "Q1", "红")
        self.done(td)
        self.assertIn("[指挥者答复 Q1] 红", self.turn_texts(fd)[1])

    def test_secret_answer_not_in_decisions(self):
        rui = req("item/tool/requestUserInput", {"itemId": "rui2", "questions": [
            {"id": "tok", "header": "令牌", "question": "输入令牌", "isOther": True, "isSecret": True, "options": None}]})
        td, fd, wd = self.task("ruisec", [[rui, DONE]])
        self.start(td, fd, wd)
        self.wait_state(td, lambda s: s.get("pending_questions") == ["Q1"], 20)
        self.ctl(td, fd, "answer", "ruisec", "Q1", "SECRET-VALUE-123", "--by", "用户")
        self.done(td)
        self.assertNotIn("SECRET-VALUE-123", open(os.path.join(td, "decisions.md"), encoding="utf-8").read())
        self.assertNotIn("SECRET-VALUE-123", open(os.path.join(td, "run", "feed.jsonl"), encoding="utf-8").read())
        self.assertEqual(self.results(fd)[0]["raw"]["result"], {"answers": {"tok": {"answers": ["SECRET-VALUE-123"]}}})


class GE01Env(GBase):
    STRIP = {"CLAUDECODE": "1", "CLAUDE_CODE_SESSION_ID": "0f0e0d0c-0b0a-4909-8807-060504030201",
             "CLAUDE_CODE_ENTRYPOINT": "cli", "CLAUDE_CODE_SSE_PORT": "1234", "CLAUDE_EFFORT": "high",
             "CODEX_THREAD_ID": "t-1", "CODEX_CI": "1", "CLAUDE_AGENT_SDK_VERSION": "9"}

    def test_env_stripped_for_driver_and_appserver(self):
        td, fd, wd = self.task("env", [[DONE]])
        r = self.ctl_env(td, fd, dict(self.STRIP, KEEP_ME="1", CODEXD_TEST_EXTRA="x"), "start", td, "--workdir", wd)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.done(td)
        la = self.server_launches(fd)[0]
        for k in self.STRIP:
            self.assertNotIn(k, la["env_keys"], k)
        self.assertNotIn("CLAUDE", " ".join(k for k in la["env_keys"] if k.startswith("CLAUDE")) or "")
        self.assertIn("KEEP_ME", la["env_keys"])
        self.assertEqual(la["task_tag"], os.path.realpath(td))   # CODEXD_TASK_DIR 给 codexd-detach 用
        self.assertIsNone(la["omp"])                             # 默认不加线程数变量
        reg = C.registry_entries()                               # codexctl 自己仍按 Claude 会话登记
        self.assertEqual(reg[0]["claude_session_ids"], [self.STRIP["CLAUDE_CODE_SESSION_ID"]])

    def test_policy_env_section(self):
        with open(os.path.join(self.home, "policy.toml"), "a") as f:
            f.write('\n[env]\nOMP_NUM_THREADS = "2"\n')
        td, fd, wd = self.task("envpol", [[DONE]])
        self.start(td, fd, wd)
        self.done(td)
        self.assertEqual(self.server_launches(fd)[0]["omp"], "2")

    def test_driver_process_env_clean(self):
        """驱动进程本身的环境（用假驱动记录）也没有父代理会话变量。"""
        td, fd, wd = self.task("envdrv", [[DONE]])
        with open(os.path.join(td, "fake_script.json"), "w") as f:
            json.dump({"start": [{"op": "done"}]}, f)
        r = self.ctl_env(td, fd, dict(self.STRIP, CODEXD_DRIVER=os.path.join(TESTS, "fake_drive.py")),
                         "start", td, "--workdir", wd)
        self.assertEqual(r.returncode, 0, r.stderr)
        args = json.loads(open(os.path.join(td, "run", "fake_args.jsonl")).readline())
        for k in self.STRIP:
            self.assertNotIn(k, args["env_keys"], k)

    def test_clean_env_unit(self):
        e = C.clean_env({"CLAUDECODE": "1", "CLAUDE_CODE_X": "1", "CLAUDE_PID": "1", "CODEX_HOME": "/h",
                         "CODEX_SQLITE_HOME": "/s", "PATH": "/bin", "CLAUDE_CONFIG_DIR": "/c"}, extra={"A": 1})
        self.assertEqual(e, {"CODEX_HOME": "/h", "CODEX_SQLITE_HOME": "/s", "PATH": "/bin", "CLAUDE_CONFIG_DIR": "/c",
                             "A": "1"})
        self.assertFalse(C.in_claude_env({"CLAUDE_CODE_USE_BEDROCK": "1", "CLAUDE_CODE_MAX_OUTPUT_TOKENS": "9"}))
        self.assertTrue(C.in_claude_env({"CLAUDECODE": "1"}))
        self.assertTrue(C.in_claude_env({"CLAUDE_CODE_SESSION_ID": "x"}))
        self.assertTrue(C.in_claude_env({"CLAUDE_CODE_ENTRYPOINT": "cli"}))
        self.assertFalse(C.in_claude_env({"CLAUDE_CONFIG_DIR": "/c", "PATH": "/bin"}))


class GS01StateDb(GBase):
    def test_network_fs_fallback_and_resume_keeps_choice(self):
        td, fd, wd = self.task("nfs", [[DONE], [DONE]])
        self.env["CODEXD_FS_TYPE"] = "nfs"
        self.start(td, fd, wd)
        st = self.done(td)
        sq = st["sqlite_home"]
        self.assertTrue(sq and sq.startswith(os.path.join(self.home, "homes") + os.sep), sq)
        self.assertEqual(self.server_launches(fd)[0]["sqlite"], sq)
        self.assertEqual(os.listdir(sq), ["state_5.sqlite"])     # 只有 app-server 自己建的库，没有复制任何模板
        self.env.pop("CODEXD_FS_TYPE")                         # 续接沿用第一次的选择
        self.ctl(td, fd, "resume", "nfs", "再做一点")
        self.done(td)
        self.assertEqual(self.server_launches(fd)[1]["sqlite"], sq)
        self.assertEqual(os.listdir(self.codex_home), [])

    def test_user_sqlite_home_respected(self):
        td, fd, wd = self.task("usq", [[DONE]])
        mine = os.path.join(self.tmp, "my_sqlite")
        self.env["CODEX_SQLITE_HOME"] = mine
        self.env["CODEXD_FS_TYPE"] = "nfs"
        self.start(td, fd, wd)
        st = self.done(td)
        self.assertIsNone(st["sqlite_home"])
        self.assertEqual(self.server_launches(fd)[0]["sqlite"], mine)

    def test_is_network_fs_unit(self):
        for t, net in (("nfs", True), ("nfs4", True), ("smbfs", True), ("cifs", True), ("afpfs", True),
                       ("webdav", True), ("lustre", True), ("apfs", False), ("ext4", False), ("xfs", False),
                       ("tmpfs", False), ("apfs(nonlocal)", True)):
            for plat in ("darwin", "linux"):
                if (t, plat) in (("apfs", "linux"),):
                    continue
                self.assertEqual(C.is_network_fs("/x", probe=lambda _p, t=t: t, platform=plat), net, (t, plat))
        # Linux：fuse / fuseblk / 认不出 / 取不到的一律按网络盘（宁可多给独立状态库）
        for t in ("fuseblk", "fuse", "fuse.sshfs", "fuse.juicefs", "unknown (0x0bd00bd0)", "weka", None):
            self.assertTrue(C.is_network_fs("/x", probe=lambda _p, t=t: t, platform="linux"), t)
        for t in ("ext2/ext3", "overlay", "btrfs", "zfs"):
            self.assertFalse(C.is_network_fs("/x", probe=lambda _p, t=t: t, platform="linux"), t)
        self.assertFalse(C.is_network_fs("/x", probe=lambda _p: None, platform="darwin"))
        self.assertFalse(C.is_network_fs(self.tmp))                 # 真实探测：临时目录在本地盘
        self.assertTrue(C.fs_type(os.path.join(self.tmp, "no", "such", "dir")))   # 不存在的路径按最近的存在的上级

    def test_no_sqlite_template_code(self):
        for p in glob.glob(os.path.join(ROOT, "*.py")):
            src = open(p, encoding="utf-8").read()
            if os.path.basename(p) != "install.py":   # install.py 只拿它认原版 codexd 占用的目录
                self.assertNotIn("sqlite_template", src, p)
            self.assertNotIn("model_reasoning_summary", src, p)
            optional = ('"/proc/sys/kernel/random/boot_id"', '"/proc/self/mountinfo"', '"/proc/self/ns/pid"',
                        'f"/proc/{int(pid)}/stat"', '"/proc/stat"')   # 只作可选来源，读不到照常工作
            for o in optional:
                src = src.replace(o, "")
            self.assertNotIn("/proc/", src, p)


class GP01Process(GBase):
    def test_identity_and_zombie(self):
        me = C.proc_starttime(os.getpid())
        self.assertTrue(me)
        self.assertTrue(C.pid_matches(os.getpid(), me))
        self.assertFalse(C.pid_matches(os.getpid(), "Thu Jan  1 00:00:00 1970"))
        self.assertLess(abs(C.start_epoch(me) - time.time()), 3 * 3600)
        p = subprocess.Popen(["sleep", "30"])
        try:
            st = C.proc_starttime(p.pid)
            self.assertTrue(C.pid_matches(p.pid, st))
            self.assertIn(p.pid, C.descendants([os.getpid()]))
            self.assertIn(p.pid, [x["pid"] for x in C.ps_table()])
            os.kill(p.pid, signal.SIGKILL)
            end = time.time() + 5
            while time.time() < end and C.proc_state(p.pid) != "Z":
                time.sleep(0.05)
            self.assertEqual(C.proc_state(p.pid), "Z")           # 还没 wait：僵尸
            self.assertFalse(C.pid_matches(p.pid, st))
        finally:
            p.wait()
        self.assertIsNone(C.proc_starttime(p.pid) if C.proc_state(p.pid) is None else None)
        if sys.platform == "darwin":
            self.assertTrue(C._darwin_ok())                       # macOS 读内核进程表（沙箱里也能用）
            self.assertTrue(C.boot_id().startswith("darwin-"))
        os.environ["CODEXD_BOOT_ID"] = "fixed"
        try:
            self.assertEqual(C.boot_id(), "fixed")
        finally:
            del os.environ["CODEXD_BOOT_ID"]

    def test_lock_probe_liveness(self):
        td, fd, wd = self.task("lock", [[DONE]])
        run = os.path.join(td, "run")
        os.makedirs(run)
        lock = os.path.join(run, ".driver.lock")
        self.assertFalse(C.lock_held(lock))
        holder = subprocess.Popen([sys.executable, "-c",
                                   "import fcntl,sys,time;f=open(sys.argv[1],'a');fcntl.flock(f,fcntl.LOCK_EX);"
                                   "print('ok',flush=True);time.sleep(60)", lock], stdout=subprocess.PIPE, text=True)
        try:
            self.assertEqual(holder.stdout.readline().strip(), "ok")
            self.assertTrue(C.lock_held(lock))
            st = {"driver_pid": 1, "driver_start": "bogus", "driver_host": C.short_host(), "status": "running"}
            self.assertEqual(X.liveness(td, st)["state"], "alive_local")   # pid 对不上，但锁被持有 = 驱动在
        finally:
            holder.kill()
            holder.wait()
        self.assertFalse(C.lock_held(lock))
        st = {"driver_pid": 1, "driver_start": "bogus", "driver_host": C.short_host(), "status": "running"}
        self.assertEqual(X.liveness(td, st)["state"], "dead")

    def test_stop_kills_detached_job(self):
        td, fd, wd = self.task("detach", [[
            {"op": "cmd", "shell": True, "save_as": "JOB",
             "command": f"{sys.executable} {ROOT}/codexd-detach --log job.log -- sleep 300"}, HANG]])
        self.env["CODEXD_SLURM"] = "0"
        self.start(td, fd, wd)
        self.wait_state(td, lambda s: glob.glob(os.path.join(td, "run", "detached", "*.json")), 20, "后台作业登记")
        j = json.load(open(glob.glob(os.path.join(td, "run", "detached", "*.json"))[0]))
        self.assertTrue(C.pid_matches(j["pid"], j["start"]))
        self.assertEqual(j["cmd"], ["sleep", "300"])
        self.ctl(td, fd, "stop", "detach", "收工")
        end = time.time() + 10
        while time.time() < end and C.pid_matches(j["pid"], j["start"]):
            time.sleep(0.1)
        self.assertFalse(C.pid_matches(j["pid"], j["start"]), "stop 应一并结束 codexd-detach 登记的作业")


class GN01NoSlurm(GBase):
    def test_protocol_and_tools_without_slurm(self):
        with open(os.path.join(self.home, "protocol.local.md"), "w", encoding="utf-8") as f:
            f.write("所有回复用中文。LOCAL_MARK_42\n")
        td, fd, wd = self.task("noslurm", [[
            {"op": "tool", "tool": "wait_for_job", "args": {"kind": "slurm", "id": "123", "log_path": "x.log"}}, DONE]])
        self.env.pop("CODEXD_SQUEUE")
        self.env["CODEXD_SLURM"] = "0"
        self.start(td, fd, wd)
        self.done(td)
        ts = self.methods(fd, "thread/start")[0]
        wj = [t for t in ts["dynamicTools"] if t["name"] == "wait_for_job"][0]
        self.assertEqual(wj["inputSchema"]["properties"]["kind"]["enum"], ["pid"])
        di = ts["developerInstructions"]
        for bad in ("sbatch", "squeue", "Slurm", "<!--"):
            self.assertNotIn(bad, di)
        self.assertIn("codexd-detach", di)
        self.assertIn("LOCAL_MARK_42", di)
        self.assertIn("没有 Slurm", self.tool_results(fd, "wait_for_job")[0]["text"])
        self.assertIsNone(self.state(td).get("driver_slurm_job"))

    def test_render_protocol_variants(self):
        mac = D.render_protocol("T", "/t", "/w", slurm=False, platform="darwin")
        lin = D.render_protocol("T", "/t", "/w", slurm=False, platform="linux")
        slu = D.render_protocol("T", "/t", "/w", slurm=True, platform="linux")
        self.assertEqual(mac, lin)            # 平台差异只在 codexd-detach 里处理，协议不再分 macOS / Linux
        self.assertIn("sbatch", slu)
        self.assertIn("kind=slurm", slu)
        self.assertNotIn("sbatch", lin)
        for t in (mac, lin, slu):
            self.assertIn("不要用 nohup、setsid、&", t)
            self.assertIn("require_escalated", t)
            self.assertIn("[用户插话]", t)
            self.assertIn("审批只能由用户决定", t)
            self.assertIn("不要绕过审批", t)
            self.assertIn("小任务不用报", t)
            self.assertNotIn("每个步骤开始和完成", t)
            self.assertFalse(re.search(r"\{(task_id|task_dir|workdir|write_scope|detach)\}", t))
            self.assertNotIn("<!--", t)
            self.assertIn("codexd-detach", t)
        self.assertEqual(D.make_tools(False)[3]["inputSchema"]["properties"]["kind"]["enum"], ["pid"])
        self.assertEqual(D.make_tools(True)[3]["inputSchema"]["properties"]["kind"]["enum"], ["pid", "slurm"])


class GC01Compat(GBase):
    def test_method_names_shared_by_0163_and_0171(self):
        # 两个版本的 v2 协议里同名（schema 对比见报告）；改名会让审批无声失效，所以锁死
        self.assertEqual(D.APPROVAL_METHODS, ("item/commandExecution/requestApproval", "item/fileChange/requestApproval",
                                              "item/permissions/requestApproval", "mcpServer/elicitation/request"))
        self.assertEqual(D.USER_INPUT_METHOD, "item/tool/requestUserInput")

    def test_unknown_server_request_not_answered_for_user(self):
        td, fd, wd = self.task("unk", [[req("account/chatgptAuthTokens/refresh", {"reason": "x"}), DONE]])
        self.start(td, fd, wd)
        self.done(td)
        raw = self.results(fd)[0]["raw"]
        self.assertEqual(raw["error"]["code"], -32601)


class GX01SandboxApproval(GBase):
    def test_passthrough_on_resume_and_handoff(self):
        td, fd, wd = self.task("sbx", [[DONE], [DONE], [DONE]])
        self.start(td, fd, wd, "--sandbox", "read-only", "--approval", "untrusted")
        st = self.done(td)
        self.assertEqual((st["sandbox"], st["approval_policy"]), ("read-only", "untrusted"))
        self.ctl(td, fd, "resume", "sbx", "再看看")
        self.done(td)
        rs = self.methods(fd, "thread/resume")[0]
        self.assertEqual((rs["sandbox"], rs["approvalPolicy"]), ("read-only", "untrusted"))
        self.ctl(td, fd, "handoff", "sbx")
        self.done(td)
        ts = self.methods(fd, "thread/start")
        self.assertEqual(len(ts), 2)
        self.assertEqual((ts[1]["sandbox"], ts[1]["approvalPolicy"]), ("read-only", "untrusted"))
        for p in self.methods(fd, "turn/start"):
            self.assertNotIn("approvalPolicy", p)
            self.assertNotIn("sandboxPolicy", p)

    def test_default_resume_sends_nothing_and_invalid_rejected(self):
        td, fd, wd = self.task("sbx2", [[DONE], [DONE]])
        r = self.ctl(td, fd, "start", td, "--workdir", wd, "--sandbox", "yolo", check=False)
        self.assertEqual(r.returncode, 2)
        r = self.ctl(td, fd, "start", td, "--workdir", wd, "--approval", "on-failure", check=False)
        self.assertEqual(r.returncode, 2)
        self.start(td, fd, wd)
        self.done(td)
        self.ctl(td, fd, "resume", "sbx2", "继续")
        self.done(td)
        rs = self.methods(fd, "thread/resume")[0]
        self.assertNotIn("sandbox", rs)
        self.assertNotIn("approvalPolicy", rs)



# ---------------------------------------------------------------- 审查修复的回归测试（S1–S3、N1–N5、B1–B3）
APPROVE_LS = req("item/commandExecution/requestApproval", {"itemId": "c1", "command": "ls", "cwd": "/tmp"})
RUI_RID = req("item/tool/requestUserInput", {"itemId": "rui1", "questions": [
    {"id": "color", "header": "颜色", "question": "用哪种颜色？", "options": []}]}, timeout=20)


class GR01ReviewFixes(GBase):
    def test_s1_forged_decision_ignored(self):
        """S1：run/approvals/A1.json 是 Codex 能写的地方，驱动不认；权威目录里 by 不是「用户」的也不认。"""
        td, fd, wd = self.task("forge", [[CMD_APPROVAL, DONE]])
        self.start(td, fd, wd)
        self.pending(td, ["A1"])
        with open(os.path.join(td, "run", "approvals", "A1.json"), "w") as f:
            json.dump({"decision": "accept", "by": "用户"}, f)
        os.makedirs(self.adir(td), exist_ok=True)
        with open(os.path.join(self.adir(td), "A1.json"), "w") as f:
            json.dump({"decision": "accept", "by": "Codex"}, f)
        time.sleep(2)
        self.assertEqual(self.results(fd), [], "伪造的决定被送给了 Codex")
        self.assertEqual(self.state(td)["status"], "waiting_approval")
        os.unlink(os.path.join(self.adir(td), "A1.json"))
        self.approve(td, fd, "A1", "decline")
        self.done(td)
        self.assertEqual(self.results(fd)[0]["raw"]["result"], {"decision": "decline"})
        # 镜像里的请求被改了也不影响 codexctl 的校验（以权威副本为准）
        self.assertEqual(json.load(open(os.path.join(self.adir(td), "A1.request.json")))["status"], "decided")

    def test_s1_protocol_forbids_control_dirs(self):
        di = D.render_protocol("t", "/w/tasks/t", "/w", False, platform="linux")
        self.assertIn("approvals/", di)
        self.assertIn("绝不能创建、修改或删除", di)
        self.assertNotIn("和 /w/tasks/t/run/、", di)

    def test_s1_workdir_containing_home_refused(self):
        td, fd, wd = self.task("homewd", [[DONE]])
        r = self.ctl(td, fd, "start", td, "--workdir", self.tmp, check=False)   # self.tmp 包含 CODEXD_HOME
        self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
        self.assertIn("包含 codexd 的全局目录", r.stderr)
        self.assertFalse(os.path.exists(os.path.join(td, "run", "driver.json")))

    def test_s2_request_ids_reset_per_app_server(self):
        """S2：重启后的新 app-server 请求 id 又从 0 开始，旧实例的「已解决」id 不能让新的 requestUserInput 被 DEFER。"""
        td, fd, wd = self.task("rid", [[APPROVE_LS, {"op": "exit", "code": 1}], [RUI_RID, DONE]])
        self.start(td, fd, wd)
        self.pending(td, ["A1"])
        self.approve(td, fd, "A1", "accept")
        self.wait_state(td, lambda s: s.get("pending_questions") == ["Q1"], 40, "Q1 出现")
        self.ctl(td, fd, "answer", "rid", "Q1", "蓝", "--by", "用户")
        self.done(td)
        res = [r for r in self.results(fd) if r["request_result"] == "item/tool/requestUserInput"]
        self.assertTrue(res and res[0]["raw"] is not None, "requestUserInput 没有得到回复")
        self.assertEqual(res[0]["raw"]["result"], {"answers": {"color": {"answers": ["蓝"]}}})

    def test_n1_stop_survives_boot_id_change(self):
        """N1：开机标识变了（macOS 校时前的 kern.boottime 秒数）但锁仍被持有：stop 照常停掉驱动。"""
        td, fd, wd = self.task("boot", [[HANG]])
        self.env["CODEXD_BOOT_ID"] = "darwin-1000"
        self.start(td, fd, wd)
        st = self.wait_state(td, lambda s: s.get("status") == "running" and s.get("turn_id"), 20, "running")
        pid = st["driver_pid"]
        self.env["CODEXD_BOOT_ID"] = "darwin-1001"
        r = self.ctl(td, fd, "stop", "boot", "测试", check=False)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        end = time.time() + 10
        while time.time() < end and C.proc_state(pid) not in (None, "Z"):
            time.sleep(0.2)
        self.assertIn(C.proc_state(pid), (None, "Z"), "stop 之后驱动仍在运行")
        self.assertEqual(self.state(td)["status"], "stopped")

    def test_n1_start_time_tolerance_and_boot_id(self):
        self.assertTrue(C.same_start("Thu Dec 4 11:04:05 2026", "Thu Dec  4 11:04:06 2026"))
        self.assertTrue(C.same_start("Thu Dec 4 11:04:05 2026", "Thu Dec 4 11:04:07 2026"))
        self.assertFalse(C.same_start("Thu Dec 4 11:04:05 2026", "Thu Dec 4 11:04:09 2026"))
        self.assertTrue(C.same_start("1796360011.108479", "1796360012.5"))
        self.assertFalse(C.same_start(None, "1"))
        self.assertTrue(C.pid_matches(os.getpid(), C.proc_starttime(os.getpid())))
        if sys.platform == "darwin":
            saved = os.environ.pop("CODEXD_BOOT_ID", None)
            C._BOOT_ID = None
            try:
                self.assertRegex(C.boot_id(), r"^darwin-[0-9a-f-]{16,}$")   # kern.bootsessionuuid
            finally:
                C._BOOT_ID = None
                if saved is not None:
                    os.environ["CODEXD_BOOT_ID"] = saved

    def test_n2_user_config_vars_do_not_block_approve(self):
        td, fd, wd = self.task("bedrock", [[CMD_APPROVAL, DONE]])
        self.start(td, fd, wd)
        self.pending(td, ["A1"])
        r = self.ctl_env(td, fd, {"CLAUDE_CODE_USE_BEDROCK": "1", "CLAUDE_CODE_MAX_OUTPUT_TOKENS": "8000"},
                         "approve", "--by", "用户", td, "A1", "accept")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.done(td)

    def test_n3_claim_without_hardlinks(self):
        p = os.path.join(self.tmp, "claim", "A1.json")
        real = os.link

        def nolink(*_a, **_k):
            raise OSError(errno.EPERM, "Operation not permitted")
        os.link = nolink
        try:
            self.assertTrue(C.claim_json(p, {"decision": "accept"}))
            self.assertFalse(C.claim_json(p, {"decision": "expired"}))
        finally:
            os.link = real
        self.assertEqual(json.load(open(p))["decision"], "accept")
        self.assertEqual([x for x in os.listdir(os.path.dirname(p)) if x.endswith(".tmp")], [])

    def fake_driver(self, td):
        """不起进程，只拿驱动的审批方法做单元测试。"""
        drv = object.__new__(D.Driver)
        drv.td, drv.run = os.path.realpath(td), os.path.join(os.path.realpath(td), "run")
        drv.lock = __import__("threading").RLock()
        drv.approvals, drv.st, drv.exit_code, drv.turn_id = {}, {"status": "running"}, None, "turn-1"
        drv.fed, drv.logs = [], []
        drv.feed = lambda *a, **k: drv.fed.append((a, k))
        drv.log = lambda *a, **k: drv.logs.append(a)
        drv.save = lambda **kw: drv.st.update(kw)
        drv.enter_idle = lambda note=None: drv.st.update(status="idle")
        drv.unanswered_blocking = lambda: []
        return drv

    def test_n4_user_decision_beats_expiry(self):
        td, fd, wd = self.task("race", [[DONE]])
        drv = self.fake_driver(td)
        drv.approvals["A1"] = {"rid": 0, "state": "pending", "srv": 0}
        drv.write_request("A1", {"aid": "A1", "status": "pending", "decisions": ["accept", "decline"]})
        # 用户先占到决定文件（codexctl approve 的 claim）
        self.assertTrue(C.claim_json(drv.approval_paths("A1")[1], {"decision": "accept", "by": "用户"}))
        self.assertFalse(drv.expire_approval("A1", "本轮结束"))
        self.assertEqual(drv.approvals["A1"]["state"], "pending")   # 留给 on_approval 把用户的决定送达
        self.assertFalse([a for a, k in drv.fed if a[1] == "approval_decision"], "驱动不应写作废记录")
        # 反过来：驱动先占到 → 作废；之后用户 approve 退出码 3（claim 失败）
        drv.approvals["A2"] = {"rid": 1, "state": "pending", "srv": 0}
        drv.write_request("A2", {"aid": "A2", "status": "pending", "decisions": ["accept", "decline"]})
        self.assertTrue(drv.expire_approval("A2", "本轮结束"))
        self.assertEqual(drv.approvals["A2"]["state"], "expired")
        self.assertFalse(C.claim_json(drv.approval_paths("A2")[1], {"decision": "accept", "by": "用户"}))
        # 上一个驱动留下的（内存里没有）且用户已决定：只把请求文件标成已决定、未送达，不写作废
        drv.write_request("A3", {"aid": "A3", "status": "pending", "decisions": ["accept"]})
        C.claim_json(drv.approval_paths("A3")[1], {"decision": "accept", "by": "用户"})
        self.assertFalse(drv.expire_approval("A3", "驱动重启"))
        rq = json.load(open(drv.approval_paths("A3")[0]))
        self.assertEqual((rq["status"], rq["delivered"]), ("decided", False))

    def test_b1_approval_done_keeps_waiting_answer(self):
        td, fd, wd = self.task("b1", [[DONE]])
        drv = self.fake_driver(td)
        drv.st.update(status="waiting_approval", pending_approvals=["A1"])
        drv.unanswered_blocking = lambda: ["Q1"]
        drv.after_approval_change()
        self.assertEqual(drv.st["status"], "waiting_answer")

    def test_b2_user_interrupt_and_cancel_wake(self):
        td, fd, wd = self.task("b2", [[CMD_APPROVAL, HANG], [HANG], [HANG], [DONE]])
        self.start(td, fd, wd)
        self.pending(td, ["A1"])
        self.approve(td, fd, "A1", "cancel")
        self.wait_state(td, lambda s: not s.get("turn_id") and s.get("status") == "running" and self.results(fd),
                        20, "cancel 后空闲")
        ev = [e for e in self.wakes(td) if e["type"] == "user_interrupted"]
        self.assertEqual(len(ev), 1)
        self.assertIn("A1", ev[0]["summary"])
        self.ctl(td, fd, "queue", "b2", "继续")
        self.wait_state(td, lambda s: s.get("turn_id"), 20, "新一轮")
        self.ctl(td, fd, "interrupt", "b2", "先停", "--by", "用户")
        self.wait_state(td, lambda s: not s.get("turn_id"), 20, "用户打断后空闲")
        self.assertEqual(len([e for e in self.wakes(td) if e["type"] == "user_interrupted"]), 2)
        self.ctl(td, fd, "queue", "b2", "继续")
        self.wait_state(td, lambda s: s.get("turn_id"), 20, "新一轮")
        self.ctl(td, fd, "interrupt", "b2", "指挥者打断")              # 指挥者自己打断：不唤醒
        self.wait_state(td, lambda s: not s.get("turn_id"), 20, "指挥者打断后空闲")
        self.assertEqual(len([e for e in self.wakes(td) if e["type"] == "user_interrupted"]), 2)
        self.ctl(td, fd, "queue", "b2", "继续")
        self.done(td)

    def detach(self, env_extra):
        env = dict(self.env, **env_extra)
        marker = os.path.join(self.tmp, "detached_ran")
        r = subprocess.run([sys.executable, os.path.join(ROOT, "codexd-detach"), "--", "touch", marker],
                           capture_output=True, text=True, env=env, timeout=30)
        time.sleep(0.3)
        return r, os.path.exists(marker)

    def test_s3_detach_refuses_in_codex_sandbox(self):
        for extra in ({"CODEX_SANDBOX": "seatbelt"}, {"CODEX_SANDBOX_NETWORK_DISABLED": "1"}):
            r, ran = self.detach(extra)
            self.assertEqual(r.returncode, 3, (extra, r.stderr))
            self.assertIn("require_escalated", r.stderr)
            self.assertFalse(ran)
        if C.pid_namespace():
            r, ran = self.detach({"CODEXD_PIDNS": "pid:[1]"})
            self.assertEqual(r.returncode, 3, r.stderr)
            self.assertFalse(ran)
            r, ran = self.detach({"CODEXD_PIDNS": C.pid_namespace()})
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assertTrue(ran)
        r, ran = self.detach({})
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertTrue(ran)
        self.assertIn("CODEX_SANDBOX", C.PARENT_AGENT_ENV_KEYS)   # 嵌套在 Codex 里启动时不让外层的标记传下去

    def test_s3_driver_passes_pid_namespace(self):
        td, fd, wd = self.task("pidns", [[DONE]])
        self.start(td, fd, wd)
        self.done(td)
        self.assertEqual("CODEXD_PIDNS" in self.server_launches(fd)[0]["env_keys"], bool(C.pid_namespace()))


class GR02ProgramSideFixes(GBase):
    """程序侧契约场景发现的 4 处：用户回答记 U 条目、start 记录在最前、失效原因区分、去掉补的空格。"""

    def test_user_answer_is_u_entry(self):
        td, fd, wd = self.task("uans", [[GQ01RequestUserInput.RUI, DONE]])
        self.start(td, fd, wd)
        self.wait_state(td, lambda s: s.get("pending_questions") == ["Q1"], 20, "Q1")
        r = self.ctl(td, fd, "answer", "uans", "Q1", " -蓝", "--by", "用户")
        self.assertIn("U1", r.stdout)
        self.done(td)
        dm = open(os.path.join(td, "decisions.md"), encoding="utf-8").read()
        self.assertRegex(dm, r"(?m)^U1 \[第1轮 用户回答\] 问：Q1 .* 答：-蓝 决定人：用户$")
        self.assertNotRegex(dm, r"(?m)^D\d+ ")
        rec = [x for x in self.kind(td, "answer")][0]
        self.assertEqual((rec["extra"]["decision_id"], rec["text"]), ("U1", "-蓝"))
        self.assertEqual(json.load(open(os.path.join(td, "run", "answers", "Q1.json")))["decision_id"], "U1")
        self.assertEqual(self.results(fd)[0]["raw"]["result"], {"answers": {"color": {"answers": ["-蓝"]}}})

    def test_commander_answer_stays_d_entry(self):
        td, fd, wd = self.task("dans", [[GQ01RequestUserInput.RUI, DONE]])
        self.start(td, fd, wd)
        self.wait_state(td, lambda s: s.get("pending_questions") == ["Q1"], 20, "Q1")
        self.ctl(td, fd, "answer", "dans", "Q1", " -蓝")                 # 指挥者的原样保留
        self.done(td)
        dm = open(os.path.join(td, "decisions.md"), encoding="utf-8").read()
        self.assertRegex(dm, r"(?m)^D1 \[第1轮 提问\] ")
        self.assertEqual(self.kind(td, "answer")[0]["extra"]["decision_id"], "D1")

    def test_start_record_before_driver_records(self):
        td, fd, wd = self.task("order", [[CMD_APPROVAL, DONE]])
        self.start(td, fd, wd)
        self.pending(td, ["A1"])
        self.approve(td, fd, "A1", "accept")
        self.done(td)
        feed = self.feed(td)
        self.assertEqual((feed[0]["actor"], feed[0]["kind"]), ("commander", "start"), [f["kind"] for f in feed[:4]])

    def test_resume_record_before_driver_records(self):
        td, fd, wd = self.task("order2", [[DONE], [DONE]])
        self.start(td, fd, wd)
        self.done(td)
        n = len(self.feed(td))
        self.ctl(td, fd, "resume", "order2", "再来")
        self.done(td)
        after = self.feed(td)[n:]
        self.assertEqual((after[0]["actor"], after[0]["kind"]), ("commander", "resume"), [f["kind"] for f in after[:4]])

    def test_expiry_reasons(self):
        td, fd, wd = self.task("why", [[CMD_APPROVAL, HANG], [DONE]])
        self.start(td, fd, wd)
        self.pending(td, ["A1"])
        self.ctl(td, fd, "interrupt", "why", "先停")
        self.wait_state(td, lambda s: not s.get("turn_id"), 20, "打断后空闲")
        e = [r for r in self.kind(td, "approval_decision") if r["extra"]["decision"] == "expired"]
        self.assertEqual(len(e), 1)
        self.assertEqual(e[0]["extra"]["reason"], "本轮被打断，请求已失效")
        self.assertNotIn("撤回", e[0]["text"])
        self.ctl(td, fd, "queue", "why", "继续")
        self.done(td)

    def test_strip_ccr_pad(self):
        td, fd, wd = self.task("pad", [[{"op": "wait_steer", "timeout": 15}, DONE], [DONE]])
        self.start(td, fd, wd)
        self.wait_state(td, lambda s: s.get("turn_id"), 20, "running")
        self.ctl(td, fd, "steer", "pad", " @src/a.py 看这个", "--by", "用户")
        self.wait_state(td, lambda s: self.methods(fd, "turn/steer"), 15, "插话送达")
        st = self.done(td)
        steer = "".join(x.get("text", "") for x in self.methods(fd, "turn/steer")[0]["input"])
        self.assertEqual(steer, "[用户插话] @src/a.py 看这个")
        self.ctl(td, fd, "queue", "pad", "  -x 两个空格不算", "--by", "用户")   # 第二个字符不是 @ / -：不动
        self.ctl(td, fd, "resume", "pad", "继续")
        self.done(td)
        dm = open(os.path.join(td, "decisions.md"), encoding="utf-8").read()
        self.assertRegex(dm, r"(?m)^U1 \[第1轮 用户插话\] @src/a\.py 看这个$")
        self.assertRegex(dm, r"(?m)^U2 \[第\d+轮 用户排队\] -x 两个空格不算$")   # U 条目本来就压空白
        cmd = [r for r in self.feed(td) if r["actor"] == "commander" and r["kind"] in ("steer", "queue")]
        self.assertEqual(cmd[0]["text"], "@src/a.py 看这个")
        self.assertEqual(cmd[1]["text"], "  -x 两个空格不算")
        self.assertEqual(X.unpad_user(" a"), " a")
        self.assertEqual(X.unpad_user(" -"), "-")
        self.assertEqual(X.unpad_user(" @x", user=False), " @x")


class GI01Install(GBase):
    def run_install(self, *args, **env):
        e = dict(self.env, CODEXD_HOME=os.path.join(self.tmp, "inst"), HOME=os.path.join(self.tmp, "ihome"), SHELL="")
        e.update(env)
        e = {k: v for k, v in e.items() if v is not None}
        os.makedirs(e["HOME"], exist_ok=True)
        return subprocess.run(["sh", os.path.join(ROOT, "install.sh")] + list(args), capture_output=True, text=True,
                              env=e, timeout=60)

    def test_install_upgrade_status(self):
        home = os.path.join(self.tmp, "inst")
        r = self.run_install()
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        ver = open(os.path.join(ROOT, "VERSION")).read().strip()
        app = os.path.join(home, "app", ver)
        link = os.path.join(home, "bin", "codexctl")
        self.assertEqual(os.readlink(link), os.path.join(app, "codexctl"))
        self.assertEqual(os.path.basename(os.path.dirname(os.readlink(link))), ver)   # CC Remote Chat 只读这个目录名
        for f in ("common.py", "codex_drive.py", "codexctl.py", "codexctl", "codexd-detach", "protocol.md", "VERSION",
                  "python.path"):
            self.assertTrue(os.path.exists(os.path.join(app, f)), f)
        self.assertFalse(os.path.exists(os.path.join(app, "tests")))
        self.assertTrue(os.access(os.path.join(app, "codexd-detach"), os.X_OK))
        h = subprocess.run([link, "help"], capture_output=True, text=True, env=dict(self.env, CODEXD_HOME=home))
        self.assertIn("approve --by 用户", h.stdout)
        r2 = self.run_install()
        self.assertIn("不重复复制", r2.stdout)
        # 旧版本目录保留；软链接原子替换
        old = os.path.join(home, "app", "0.0.1")
        os.makedirs(old)
        before = sorted(os.listdir(home))
        r3 = self.run_install("--status")
        self.assertEqual(r3.returncode, 0, r3.stdout + r3.stderr)
        self.assertIn(f"已安装版本 {ver}", r3.stdout)
        self.assertEqual(sorted(os.listdir(home)), before)
        self.assertTrue(os.path.isdir(old))
        # 从不写 ~/.claude* / ~/.codex*
        self.assertEqual([x for x in os.listdir(os.path.join(self.tmp, "ihome")) if x.startswith((".claude", ".codex"))], [])

    def test_codex_too_old(self):
        r = self.run_install("--status", FAKE_CODEX_VERSION="0.150.0")
        self.assertEqual(r.returncode, 1)
        self.assertIn("太旧", r.stdout)
        self.assertFalse(os.path.exists(os.path.join(self.tmp, "inst")))   # --status 不写任何文件


    # ---- 固定解释器：装好的 codexctl 不靠 PATH 里的 python3；macOS 绝不运行 /usr/bin/python3 占位程序 ----
    def script(self, path, body):
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w") as f:
            f.write("#!/bin/sh\n" + body + "\n")
        os.chmod(path, 0o755)
        return path

    def fake_mac(self, xcode_dev=None, login=None):
        """模拟 macOS：stub/python3 = 占位程序（被运行就留下标记，并且「能用」，好证明它从没被选中运行）。"""
        stub = os.path.join(self.tmp, "stub")
        self.marker = os.path.join(self.tmp, "STUB_RAN")
        real = sys.executable
        self.script(os.path.join(stub, "python3"), f'touch "{self.marker}"; exec "{real}" "$@"')
        if xcode_dev:
            xs = self.script(os.path.join(self.tmp, "xcsel"), f'echo "{xcode_dev}"')
        else:
            xs = self.script(os.path.join(self.tmp, "xcsel"), 'echo "xcode-select: error: no developer tools" >&2; exit 2')
        sh = self.script(os.path.join(self.tmp, "loginsh"), f'echo "{login or stub + "/python3"}"')
        cx = self.script(os.path.join(self.tmp, "cxbin", "codex"), 'echo "codex-cli 0.171.0"')   # 假 app-server 是 python 脚本，这里换成 sh
        return dict(CODEXD_CODEX_BIN=cx, CODEXD_SETUP_DARWIN="1", CODEXD_SETUP_STUB_DIR=stub, CODEXD_SETUP_XCODE_SELECT=xs,
                    CODEXD_SETUP_FIXED="", CODEXD_PYTHON=None, SHELL=sh, PATH=stub + ":/usr/bin:/bin")

    def installed_python(self):
        ver = open(os.path.join(ROOT, "VERSION")).read().strip()
        with open(os.path.join(self.tmp, "inst", "app", ver, "python.path")) as f:
            return f.read().strip()

    def test_mac_stub_without_clt_refused(self):
        r = self.run_install(**self.fake_mac())
        self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
        self.assertIn("占位程序", r.stderr)
        self.assertIn("xcode-select --install", r.stderr)
        self.assertFalse(os.path.exists(self.marker), "占位 python3 被运行了（真机上会弹安装窗口）")
        self.assertFalse(os.path.exists(os.path.join(self.tmp, "inst")))

    def test_mac_stub_with_clt_uses_developer_dir(self):
        dev = os.path.join(self.tmp, "CommandLineTools")
        os.makedirs(os.path.join(dev, "usr", "bin"))
        os.symlink(sys.executable, os.path.join(dev, "usr", "bin", "python3"))
        r = self.run_install(**self.fake_mac(xcode_dev=dev))
        self.assertEqual(r.returncode in (0, 1), True, r.stdout + r.stderr)   # 1 = 没有 codex 之类的 ✗，安装本身成功
        self.assertEqual(self.installed_python(), os.path.join(dev, "usr", "bin", "python3"))
        self.assertFalse(os.path.exists(self.marker))

    def test_login_shell_python_preferred_and_pinned(self):
        lb = os.path.join(self.tmp, "loginbin")
        os.makedirs(lb)
        os.symlink(sys.executable, os.path.join(lb, "python3"))
        r = self.run_install(**self.fake_mac(login=os.path.join(lb, "python3")))
        self.assertIn(r.returncode, (0, 1), r.stdout + r.stderr)
        self.assertEqual(self.installed_python(), os.path.join(lb, "python3"))   # 记调用路径，不解析软链接
        link = os.path.join(self.tmp, "inst", "bin", "codexctl")
        # 调用方 PATH 里的 python3 是占位程序（排在最前）也不会被运行；不设 CODEXD_HOME 时按安装位置推出
        env = {k: v for k, v in self.env.items() if k not in ("CODEXD_PYTHON", "CODEXD_HOME")}
        env["PATH"] = os.path.join(self.tmp, "stub") + ":/usr/bin:/bin"
        h = subprocess.run([link, "ps"], capture_output=True, text=True, env=env, timeout=60)
        self.assertEqual(h.returncode, 0, h.stdout + h.stderr)
        self.assertFalse(os.path.exists(self.marker))
        # 记下的解释器没了：报错让用户重新 setup，绝不退回 PATH 里的 python3
        ver = open(os.path.join(ROOT, "VERSION")).read().strip()
        with open(os.path.join(self.tmp, "inst", "app", ver, "python.path"), "w") as f:
            f.write(os.path.join(self.tmp, "gone", "python3") + "\n")
        h = subprocess.run([link, "ps"], capture_output=True, text=True, env=env, timeout=60)
        self.assertEqual(h.returncode, 2)
        self.assertIn("重新运行 /codex-commander:setup", h.stderr)
        self.assertFalse(os.path.exists(self.marker))

    def test_version_manager_shim_resolved(self):
        """B3：pyenv 之类的 shim 不运行也不记，用 `pyenv which python3` 查真解释器。"""
        root = os.path.join(self.tmp, "fakepyenv")
        shim = self.script(os.path.join(root, "shims", "python3"), f'touch "{self.tmp}/SHIM_RAN"; exit 1')
        real = os.path.join(self.tmp, "pyreal", "python3")
        os.makedirs(os.path.dirname(real))
        os.symlink(sys.executable, real)
        self.script(os.path.join(root, "bin", "pyenv"), f'[ "$1" = which ] && echo "{real}"')
        r = self.run_install(**self.fake_mac(login=shim))
        self.assertIn(r.returncode, (0, 1), r.stdout + r.stderr)
        self.assertEqual(self.installed_python(), real)
        self.assertFalse(os.path.exists(os.path.join(self.tmp, "SHIM_RAN")))
        self.assertFalse(os.path.exists(self.marker))
        # pyenv 说是 system（= 占位程序）且没装命令行工具：跳过这个候选，绝不运行占位程序
        self.script(os.path.join(root, "bin", "pyenv"), f'[ "$1" = which ] && echo "{self.tmp}/stub/python3"')
        shutil.rmtree(os.path.join(self.tmp, "inst"))
        r = self.run_install(**self.fake_mac(login=shim))
        self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
        self.assertFalse(os.path.exists(self.marker))

    # ---- 原版 codexd 已占用 CODEXD_HOME：拒绝安装 ----
    def legacy_home(self, *entries):
        home = os.path.join(self.tmp, "inst")
        os.makedirs(home)
        for n in entries:
            p = os.path.join(home, n)
            if n.endswith("/"):
                os.makedirs(p)
            else:
                open(p, "w").close()
        return home

    def test_legacy_codexd_home_refused(self):
        home = self.legacy_home("sqlite_template/", "homes/", "registry.jsonl", "events.jsonl", "wait.cursor",
                                "policy.toml")
        before = sorted(os.listdir(home))
        r = self.run_install()
        self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
        self.assertIn("原版 codexd", r.stdout)
        self.assertIn("sqlite_template/", r.stdout)
        self.assertEqual(sorted(os.listdir(home)), before)   # 没建 app/、bin/
        r = self.run_install("--status")
        self.assertEqual(r.returncode, 1)
        self.assertIn("setup 会拒绝安装", r.stdout)

    def test_legacy_state_without_app_refused(self):
        self.legacy_home("registry.jsonl")
        r = self.run_install()
        self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
        self.assertIn("registry.jsonl", r.stdout)

    def test_sqlite_template_refused_even_with_app(self):
        self.legacy_home("app/", "sqlite_template/")
        r = self.run_install()
        self.assertEqual(r.returncode, 2, r.stdout + r.stderr)

    def test_policy_only_home_and_reinstall_ok(self):
        self.legacy_home("policy.toml", "protocol.local.md")
        r = self.run_install()
        self.assertIn(r.returncode, (0, 1), r.stdout + r.stderr)
        self.assertTrue(os.path.islink(os.path.join(self.tmp, "inst", "bin", "codexctl")))
        # 通用版自己写的 registry / events / wait.cursor / homes 不妨碍升级
        for n in ("registry.jsonl", "events.jsonl", "wait.cursor"):
            open(os.path.join(self.tmp, "inst", n), "w").close()
        os.makedirs(os.path.join(self.tmp, "inst", "homes"))
        r = self.run_install()
        self.assertIn(r.returncode, (0, 1), r.stdout + r.stderr)
        self.assertNotIn("原版 codexd", r.stdout)


# ---------------------------------------------------------------- 真 Codex 冒烟发现的两处（自动审查不可见、只读沙箱下写汇报多一次审批）
REVIEW_CMD = {"type": "command", "source": "unifiedExec",
              "command": "/bin/zsh -lc \"printf 'hi\\\\n' > /private/tmp/smoke/work/hello.txt\"", "cwd": "/private/tmp/smoke/work"}
PATCH_ITEM = {"type": "fileChange", "id": "fc-1", "status": "inProgress",
              "changes": [{"path": "/private/tmp/smoke/work/a.txt", "kind": {"type": "add"}, "diff": "+x"},
                          {"path": "/private/tmp/smoke/work/sub/b.txt", "kind": {"type": "update", "move_path": None},
                           "diff": "-y\n+z"}]}
REPORT_MD = "# 第 1 轮汇报\n\n## 文件清单\n- hello.txt：新建\n\n## 验证\n`cat hello.txt` → hi"
DONE_REPORT = {"op": "tool", "tool": "report_done", "args": {
    "outcome": "succeeded", "summary": "写了文件。内容正确。没剩下。", "files_modified": ["hello.txt"], "report": REPORT_MD}}


class GSM01SmokeFixes(GBase):
    def test_auto_review_recorded_not_answered(self):
        td, fd, wd = self.task("arv", [[
            {"op": "auto_review", "action": REVIEW_CMD, "target": "exec-1", "status": "approved", "risk": "low",
             "user_authorization": "high", "rationale": "用户明确要求写这个文件，范围很小。", "review_id": "rv-1"},
            {"op": "started", "item": PATCH_ITEM},
            {"op": "auto_review", "action": {"type": "applyPatch", "cwd": "/private/tmp/smoke/work",
                                             "files": [c["path"] for c in PATCH_ITEM["changes"]]},
             "target": "fc-1", "status": "denied", "risk": "high", "rationale": "超出任务范围。"},
            {"op": "auto_review", "action": {"type": "networkAccess", "host": "example.org", "port": 443,
                                             "protocol": "https", "target": "example.org:443"}, "status": "timedOut"},
            {"op": "auto_review", "action": {"type": "weirdNew", "foo": 1}, "status": "aborted", "sub": True},
            DONE]], effective={"approvalsReviewer": "auto_review"})
        self.start(td, fd, wd)
        st = self.done(td)
        self.assertEqual(st["effective_approvals_reviewer"], "auto_review")
        self.assertNotIn("approvalsReviewer", self.methods(fd, "thread/start")[0])   # 没给就沿用用户自己的配置
        recs = self.kind(td, "auto_review")
        self.assertEqual([r["extra"]["status"] for r in recs],
                         ["inProgress", "approved", "inProgress", "denied", "inProgress", "timedOut", "inProgress", "aborted"])
        self.assertEqual([r["actor"] for r in recs][-1], "codex_subagent")
        a = recs[1]
        self.assertEqual(a["text"], "自动审查已批准：运行 printf 'hi\\\\n' > /private/tmp/smoke/work/hello.txt")
        self.assertEqual(a["extra"]["command"], REVIEW_CMD["command"])
        self.assertEqual((a["extra"]["cwd"], a["extra"]["risk"], a["extra"]["user_authorization"], a["extra"]["review_id"],
                          a["extra"]["item_id"], a["extra"]["action_type"]),
                         ("/private/tmp/smoke/work", "low", "high", "rv-1", "exec-1", "command"))
        self.assertEqual(a["extra"]["thread_id"], st["thread_id"])
        self.assertEqual(a["extra"]["rationale"], "用户明确要求写这个文件，范围很小。")
        self.assertEqual(a["turn_id"], recs[0]["turn_id"])
        self.assertNotIn("rationale", recs[0]["extra"])            # 空的不写
        self.assertNotIn("risk", recs[0]["extra"])
        d = recs[3]
        self.assertEqual(d["text"], "自动审查已拒绝：写入 a.txt、sub/b.txt")
        self.assertEqual(d["extra"]["changes"], [{"path": "/private/tmp/smoke/work/a.txt", "kind": "add"},
                                                 {"path": "/private/tmp/smoke/work/sub/b.txt", "kind": "update"}])
        self.assertEqual(recs[5]["text"], "自动审查超时：访问网络 example.org:443")
        self.assertEqual(recs[5]["extra"]["target"], "example.org:443")
        self.assertNotIn("item_id", recs[5]["extra"])
        self.assertEqual(recs[7]["text"], "自动审查已中止：weirdNew")
        # 只记录：没有审批请求、没有回复、状态从没进 waiting_approval
        self.assertEqual(self.kind(td, "approval"), [])
        self.assertEqual(self.results(fd), [])
        self.assertFalse(os.path.exists(self.adir(td)))
        out = self.ctl(td, fd, "watch", "arv", "--all", "--no-follow", "--no-color").stdout
        self.assertIn("自动审查 自动审查已拒绝：写入 a.txt、sub/b.txt", out)
        self.assertIn("理由：超出任务范围。（风险 high）", out)

    def test_auto_review_record_unit(self):
        t, ex = D.auto_review_record({"threadId": "t", "reviewId": "r", "review": {"status": "approved"},
                                      "action": {"type": "execve", "argv": ["/bin/rm", "-f", "a b"], "cwd": "/w",
                                                 "program": "/bin/rm", "source": "shell"}})
        self.assertEqual(t, "自动审查已批准：运行 /bin/rm -f 'a b'")
        self.assertEqual(ex["command"], "/bin/rm -f 'a b'")
        t, ex = D.auto_review_record({"review": {"status": "approved"}, "action": {
            "type": "mcpToolCall", "server": "gh", "toolName": "create_issue", "toolTitle": None}})
        self.assertEqual((t, ex["tool"]), ("自动审查已批准：调用 MCP 工具 gh/create_issue", "gh/create_issue"))
        t, ex = D.auto_review_record({"review": {"status": "denied"}, "action": {
            "type": "requestPermissions", "permissions": {"network": {"enabled": True}}, "reason": "要下载依赖"}})
        self.assertEqual(t, "自动审查已拒绝：申请权限（要下载依赖）")
        t, ex = D.auto_review_record({"review": {"status": "approved"}, "action": {
            "type": "applyPatch", "cwd": "/w", "files": [f"/w/f{i}.py" for i in range(5)]}})
        self.assertEqual(t, "自动审查已批准：写入 f0.py、f1.py、f2.py 等 5 个文件")
        self.assertEqual(ex["changes"][0], {"path": "/w/f0.py"})
        t, ex = D.auto_review_record({})
        self.assertEqual((t, ex), ("自动审查中", {"status": "inProgress"}))
        self.assertEqual(D._unwrap_shell("bash -c 'ls -la'"), "ls -la")
        self.assertEqual(D._unwrap_shell("ls -la"), "ls -la")
        drv = self.fake_driver()
        drv.on_auto_review("item/autoApprovalReview/completed", {"review": "坏形状", "action": ["x"]}, False)
        drv.on_auto_review("item/autoApprovalReview/completed", {"review": {"status": 3}, "action": {"type": None}}, False)

    def fake_driver(self):
        td = os.path.join(self.tmp, "tasks", "unit")
        os.makedirs(os.path.join(td, "run"), exist_ok=True)
        drv = object.__new__(D.Driver)
        drv.td, drv.run, drv.task_id, drv.lock = td, os.path.join(td, "run"), "unit", __import__("threading").RLock()
        drv.st, drv.file_items, drv.secrets, drv.thread_id, drv.turn_id = {"round": 1}, {}, [], "thr", None
        drv._feed_warned = False
        return drv

    def test_effective_settings(self):
        td, fd, wd = self.task("eff", [[DONE], [DONE]],
                               effective={"sandbox": "workspaceWrite", "approvalPolicy": "untrusted"})
        self.start(td, fd, wd)
        st = self.done(td)
        self.assertEqual((st["effective_sandbox"], st["effective_network_access"], st["effective_approval_policy"],
                          st["effective_approvals_reviewer"]), ("workspaceWrite", False, "untrusted", "user"))
        self.assertIsNone(st.get("approvals_reviewer"))
        ts = self.methods(fd, "thread/start")[0]
        for k in ("sandbox", "approvalPolicy", "approvalsReviewer"):
            self.assertNotIn(k, ts)
        show = self.ctl(td, fd, "show", "eff").stdout
        self.assertIn("沙箱：沿用 Codex 配置（实际 workspaceWrite）", show)
        self.assertIn("审查：沿用 Codex 配置（实际 user）", show)
        self.ctl(td, fd, "resume", "eff", "再看看")
        st = self.done(td)
        self.assertEqual(st["effective_approvals_reviewer"], "user")
        self.assertEqual(D.effective_settings({"sandbox": {"type": "dangerFullAccess"},
                                               "approvalPolicy": {"granular": {"sandbox_approval": True}}}),
                         {"effective_sandbox": "dangerFullAccess",
                          "effective_approval_policy": '{"granular":{"sandbox_approval":true}}'})
        self.assertEqual(D.effective_settings(None), {})

    def test_approvals_reviewer_passthrough(self):
        td, fd, wd = self.task("rvw", [[DONE], [DONE], [DONE]], effective={"approvalsReviewer": "auto_review"})
        r = self.ctl(td, fd, "start", td, "--workdir", wd, "--approvals-reviewer", "guardian_subagent", check=False)
        self.assertEqual(r.returncode, 2)
        self.start(td, fd, wd, "--approvals-reviewer", "user", "--sandbox", "read-only")
        st = self.done(td)
        self.assertEqual((st["approvals_reviewer"], st["effective_approvals_reviewer"]), ("user", "user"))
        self.assertEqual((st["effective_sandbox"], st["effective_network_access"]), ("readOnly", False))
        self.assertEqual(self.methods(fd, "thread/start")[0]["approvalsReviewer"], "user")
        start_rec = [r for r in self.feed(td) if r["actor"] == "commander" and r["kind"] == "start"][0]
        self.assertEqual(start_rec["extra"]["approvals_reviewer"], "user")
        self.assertIn("审查：user（实际 user）", self.ctl(td, fd, "show", "rvw").stdout)
        self.ctl(td, fd, "resume", "rvw", "再看看")
        self.done(td)
        self.assertEqual(self.methods(fd, "thread/resume")[0]["approvalsReviewer"], "user")
        self.ctl(td, fd, "handoff", "rvw")
        st = self.done(td)
        self.assertEqual(self.methods(fd, "thread/start")[1]["approvalsReviewer"], "user")
        self.assertEqual(st["approvals_reviewer"], "user")
        for p in self.methods(fd, "turn/start"):
            self.assertNotIn("approvalsReviewer", p)

    def test_report_written_by_driver(self):
        td, fd, wd = self.task("rep", [[DONE_REPORT], [DONE]])
        self.start(td, fd, wd, "--sandbox", "read-only")
        st = self.done(td)
        dst = os.path.join(td, "run", "codex_report.r1.md")
        self.assertEqual(open(dst, encoding="utf-8").read(), REPORT_MD + "\n")
        self.assertEqual(st["report_path"], dst)
        self.assertEqual(st["report_protocol"], 2)
        tools = {t["name"]: t for t in self.methods(fd, "thread/start")[0]["dynamicTools"]}
        sch = tools["report_done"]["inputSchema"]
        self.assertIn("report", sch["required"])
        self.assertNotIn("report_path", sch["properties"])
        ctx = self.methods(fd, "turn/start")[0]["additionalContext"]["codexd_round"]["value"]
        self.assertIn("report 参数", ctx)
        self.assertIn("不要自己写", ctx)
        self.assertNotIn("report_path", ctx)
        proto = self.methods(fd, "thread/start")[0]["developerInstructions"]
        self.assertIn("run/ 下的一切", proto)
        self.assertNotIn("report_path", proto)
        # 下一轮没给 report：驱动按最终消息写，不沿用上一轮的正文
        self.ctl(td, fd, "resume", "rep", "再来")
        self.done(td)
        r2 = open(os.path.join(td, "run", "codex_report.r2.md"), encoding="utf-8").read()
        self.assertIn("驱动根据最终消息写出", r2)
        self.assertNotIn("hello.txt：新建", r2)

    def test_hello_flow_call_count(self):
        """冒烟 hello 任务按旧协议 / 新协议各回放一遍（假 app-server），数模型往返（命令 + 工具调用 + 最后一条回复）。
        旧：每步开始 / 完成各报一次进度（5 次）+ 写汇报文件（只读沙箱下要提权）；新：只报一次关键节点、汇报进 report_done。"""
        def cmd(c):
            return {"op": "cmd", "command": c}
        ask = {"op": "tool", "tool": "ask_commander", "args": {"blocking": False, "questions": [{"question": "要加 bye 吗"}]}}
        prog = lambda n: {"op": "tool", "tool": "report_progress", "args": {"step": str(n), "note": "x"}}
        final = {"op": "msg", "text": "完成", "phase": "final_answer"}
        common = [cmd("cat task.md"), cmd("ls"), cmd("printf hi > hello.txt"), cmd("printf hi > hello.txt（提权）"),
                  cmd("cat hello.txt"), ask]
        old = [prog(1), *common[:2], prog(1), prog(2), *common[2:4], prog(2), *common[4:], prog(3),
               cmd("cat > run/codex_report.r1.md（沙箱外，需批准）"),
               dict(DONE, args=dict(DONE["args"], report_path="run/codex_report.r1.md")), final]
        new = [*common[:2], prog("写文件"), *common[2:], DONE_REPORT, final]
        counts = {}
        for name, turn in (("old", old), ("new", new)):
            td, fd, wd = self.task("flow_" + name, [turn])
            self.start(td, fd, wd)
            self.done(td)
            f = self.feed(td)
            counts[name] = (len([r for r in f if r["kind"] in ("command_start", "tool_call") and r["actor"] == "codex"])
                            + len([r for r in f if r["kind"] == "agent_message" and r["extra"].get("phase") == "final_answer"]))
        self.assertEqual(counts, {"old": 14, "new": 9})   # 旧 = 冒烟 rollout 里 hello_smoke 的 14 次
        print(f"\n[hello 回放] 模型往返 旧 {counts['old']} → 新 {counts['new']}", file=sys.stderr)

    def test_report_path_compat_and_legacy_thread(self):
        old_done = {"op": "tool", "tool": "report_done", "args": {
            "outcome": "succeeded", "summary": "旧做法。一。二。", "files_modified": [], "report_path": "my_report.md"}}
        td, fd, wd = self.task("rep2", [[{"op": "cmd", "command": "printf '# 旧汇报\\n' > my_report.md", "shell": True},
                                         old_done], [DONE]])
        self.start(td, fd, wd)
        self.done(td)
        self.assertEqual(open(os.path.join(td, "run", "codex_report.r1.md")).read(), "# 旧汇报\n")
        # 旧版驱动开的会话（state 里没有 report_protocol）：续接时仍按旧做法提示
        st = self.state(td)
        st.pop("report_protocol")
        C.write_state(td, st)
        self.ctl(td, fd, "resume", "rep2", "再来")
        self.done(td)
        ctx = self.methods(fd, "turn/start")[-1]["additionalContext"]["codexd_round"]["value"]
        self.assertIn("report_path 指向它", ctx)
        self.assertNotIn("report_protocol", self.state(td))


if __name__ == "__main__":
    unittest.main(verbosity=2)
