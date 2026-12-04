"""可视化时间线 run/feed.jsonl、codexctl watch / feeds / rework 的测试（真驱动 + 假 app-server）。
运行：~/slurm_jobs/codexd/tests/run_tests.sh（自动发现）。"""
import json
import os
import re
import subprocess
import sys
import time
import unittest

TESTS = os.path.dirname(os.path.realpath(__file__))
ROOT = os.path.dirname(TESTS)
sys.path.insert(0, ROOT)
sys.path.insert(0, TESTS)
import common as C  # noqa: E402
from test_driver import DriverBase, DONE  # noqa: E402

REQUIRED = ("v", "ts", "seq", "task", "round", "turn_id", "thread_id", "actor", "kind", "text", "extra")


class FeedBase(DriverBase):
    def feed(self, td):
        recs = [json.loads(x) for x in open(os.path.join(td, "run", "feed.jsonl"), encoding="utf-8")]
        return recs

    def kinds(self, recs, actor=None):
        return [r["kind"] for r in recs if actor is None or r["actor"] == actor]

    def check_wellformed(self, recs):
        self.assertEqual([r["seq"] for r in recs], list(range(1, len(recs) + 1)))
        for r in recs:
            for k in REQUIRED:
                self.assertIn(k, r)
            self.assertIn(r["actor"], C.FEED_ACTORS)
            self.assertRegex(r["ts"], r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\.\d{3}[+-]\d\d:\d\d$")
            self.assertIsInstance(r["extra"], dict)


class F01FullFlow(FeedBase):
    hold = "1"

    def test_feed_full_flow(self):
        q = {"questions": [{"question": "用红色还是蓝色？", "options": ["红", "蓝"], "recommend": "蓝",
                            "why": "对比度高", "impact": "颜色"}], "blocking": True}
        long_cmd = "python3 -c \"print('L'*5000)\"; exit 3"
        td, fd, wd = self.task("feedflow", [[
            {"op": "msg", "text": "先看看目录"},
            {"op": "reasoning", "summary": ["**规划步骤**\n\n先读任务卡，再写代码。"]},
            {"op": "reasoning", "summary": [], "content": []},
            {"op": "cmd", "command": long_cmd, "shell": True},
            {"op": "item", "item": {"type": "fileChange", "changes": [
                {"path": "a.txt", "kind": {"type": "add"}, "diff": "+hello"}], "status": "completed"}},
            {"op": "item", "item": {"type": "webSearch", "query": "x"}},
            {"op": "tool", "tool": "report_progress", "args": {"step": "1", "note": "开始"}},
            {"op": "tool", "tool": "report_progress", "sub": True, "args": {"step": "1b", "note": "子代理进度"}},
            {"op": "reasoning", "sub": True, "summary": ["子代理在想"]},
            {"op": "tool", "tool": "ask_commander", "args": q, "tokens_while_waiting": 2, "token_interval": 0.6},
            {"op": "msg", "text": "完成了：FINAL_X", "phase": "final_answer"}, DONE]])
        self.start(td, fd, wd, "--model", "fake-sol", "--effort", "high", "--by", "主会话")
        self.wait_state(td, lambda s: s.get("status") == "waiting_answer", 30, "等提问")
        self.wait_state(td, lambda s: len([r for r in self.feed(td) if r["kind"] == "token_usage"
                                           and r["extra"].get("during_hold")]) >= 2, 30, "扣住期间 2 次采样")
        self.ctl(td, fd, "answer", "feedflow", "Q1", "蓝", "--by", "用户")
        self.done(td)
        time.sleep(0.5)
        recs = self.feed(td)
        self.check_wellformed(recs)
        ks = self.kinds(recs)
        for k in ("start", "state_change", "turn_start", "agent_message", "reasoning", "command_start", "command_end",
                  "file_change", "item", "tool_call", "question", "answer", "tool_result", "token_usage", "turn_end",
                  "done", "exit"):
            self.assertIn(k, ks, k)
        # 指挥者侧记录带决定人
        cm = [r for r in recs if r["actor"] == "commander"]
        self.assertEqual([r["kind"] for r in cm], ["start", "answer"])
        self.assertEqual(cm[0]["extra"]["by"], "主会话")
        self.assertEqual(cm[1]["extra"]["by"], "用户")
        self.assertEqual(cm[1]["extra"]["qid"], "Q1")
        self.assertEqual(cm[1]["text"], "蓝")
        # 推理：空的不记；有摘要的记 source=summary；子代理的 actor 区分
        rs = [r for r in recs if r["kind"] == "reasoning"]
        self.assertEqual(len(rs), 2)
        self.assertIn("规划步骤", rs[0]["text"])
        self.assertEqual(rs[0]["extra"]["source"], "summary")
        self.assertEqual(rs[0]["actor"], "codex")
        self.assertEqual(rs[1]["actor"], "codex_subagent")
        self.assertTrue(rs[1]["thread_id"].startswith("sub-"))
        # 命令输出截断并注明
        ce = [r for r in recs if r["kind"] == "command_end" and "5000" not in r["extra"]["command"]]
        ce = [r for r in recs if r["kind"] == "command_end"][0]
        self.assertEqual(ce["extra"]["exit_code"], 3)
        self.assertTrue(ce["extra"]["truncated"])
        self.assertEqual(ce["extra"]["output_chars"], 5001)
        self.assertIn("已截断", ce["text"])
        self.assertLess(len(ce["text"]), 3200)
        # 工具：四种中的 progress / ask / done；子代理的进度
        tc = [(r["actor"], r["extra"]["tool"]) for r in recs if r["kind"] == "tool_call"]
        self.assertEqual(tc, [("codex", "progress"), ("codex_subagent", "progress"), ("codex", "ask"), ("codex", "done")])
        qs = [r for r in recs if r["kind"] == "question"][0]
        self.assertEqual(qs["extra"]["qid"], "Q1")
        self.assertEqual(qs["extra"]["options"], ["红", "蓝"])
        self.assertTrue(qs["extra"]["blocking"])
        tr = [r for r in recs if r["kind"] == "tool_result"][0]
        self.assertEqual(tr["extra"]["result"], "answered")
        self.assertIn("[指挥者答复 Q1] 蓝", tr["text"])
        self.assertEqual(tr["extra"]["samples_during_hold"], 2)
        hold_tok = [r for r in recs if r["kind"] == "token_usage" and r["extra"]["during_hold"]]
        self.assertEqual(len(hold_tok), 2)
        # 顺序：提问 → 回答 → 工具返回 → 完成
        idx = {k: ks.index(k) for k in ("question", "answer", "tool_result", "done")}
        self.assertLess(idx["question"], idx["answer"])
        self.assertLess(idx["answer"], idx["tool_result"])
        self.assertLess(idx["tool_result"], idx["done"])
        dn = [r for r in recs if r["kind"] == "done"][0]
        self.assertEqual(dn["extra"]["outcome"], "succeeded")
        self.assertEqual(dn["text"], "做了事。发现正常。没剩下。")
        fin = [r for r in recs if r["kind"] == "agent_message" and r["extra"]["phase"] == "final_answer"]
        self.assertIn("FINAL_X", fin[0]["text"])
        sc = [(r["extra"]["from"], r["extra"]["to"]) for r in recs if r["kind"] == "state_change"]
        self.assertIn(("running", "waiting_answer"), sc)
        self.assertEqual(sc[-1][1], "done")
        # 每轮的 round / turn_id 一致
        ts_ = [r for r in recs if r["kind"] == "turn_start"][0]
        self.assertEqual(ts_["round"], 1)
        self.assertTrue(ts_["turn_id"])
        self.assertTrue(all(r["thread_id"] for r in recs if r["actor"] in ("codex", "codex_subagent")))
        # 推理摘要：默认不覆盖用户的设置（不加 -c model_reasoning_summary，turn/start 不带 summary）
        self.assertNotIn("summary", self.methods(fd, "turn/start")[0])
        argv = self.server_launches(fd)[0]["argv"]
        self.assertFalse(any("model_reasoning_summary" in x for x in argv))
        self.assertIn("item/reasoning/summaryTextDelta",
                      self.methods(fd, "initialize")[0]["capabilities"]["optOutNotificationMethods"])
        # 发现：registry 带 feed 路径；feeds --json
        reg = C.registry_entries()
        self.assertEqual(reg[0]["feed"], os.path.join(os.path.realpath(td), "run", "feed.jsonl"))
        r = self.ctl(td, fd, "feeds", "--json")
        rows = [json.loads(x) for x in r.stdout.splitlines()]
        self.assertEqual(rows[0]["task"], "feedflow")
        self.assertEqual(rows[0]["status"], "done")
        self.assertTrue(rows[0]["feed_exists"])
        # watch：不跟随、全部、带颜色 / 不带颜色 / --since / --json
        r = self.ctl(td, fd, "watch", "feedflow", "--no-follow", "--all", "--color")
        self.assertIn("\033[", r.stdout)
        for w in ("指挥者", "Codex", "子代理", "驱动", "思考", "提问", "Q1", "推荐：蓝", "完成", "已截断"):
            self.assertIn(w, r.stdout, w)
        self.assertNotIn("本次 99", r.stdout)   # token 默认隐藏
        r = self.ctl(td, fd, "watch", "feedflow", "--no-follow", "--all", "--no-color", "--verbose")
        self.assertNotIn("\033[", r.stdout)
        self.assertIn("扣住提问期间", r.stdout)
        n = len(recs)
        r = self.ctl(td, fd, "watch", td, "--no-follow", "--since", str(n - 2), "--json")
        self.assertEqual([json.loads(x)["seq"] for x in r.stdout.splitlines()], [n - 1, n])
        r = self.ctl(td, fd, "watch", "--no-follow", "--last", "3", "--json")   # 不给任务：合并所有任务
        self.assertEqual(len(r.stdout.splitlines()), 3)


class F02Concurrent(FeedBase):
    def test_concurrent_append(self):
        td = os.path.join(self.tmp, "tasks", "conc")
        os.makedirs(os.path.join(td, "run"))
        code = ("import sys; sys.path.insert(0, %r); import common as C\n"
                "for i in range(150): C.feed_append(%r, 'driver', 'info', 'p%%s-%%d' %% (sys.argv[1], i) + 'x'*int(sys.argv[2]))"
                % (ROOT, td))
        ps = [subprocess.Popen([sys.executable, "-c", code, str(k), str(k * 3000)], env=self.env) for k in range(4)]
        for p in ps:
            self.assertEqual(p.wait(timeout=120), 0)
        recs = self.feed(td)
        self.assertEqual(len(recs), 600)
        self.check_wellformed(recs)
        for k in range(4):   # 每个进程内部顺序保持
            mine = [int(r["text"].split("-")[1].rstrip("x")) for r in recs if r["text"].startswith(f"p{k}-")]
            self.assertEqual(mine, list(range(150)))
        # seq 文件丢失后从文件尾部恢复，不重号
        os.unlink(os.path.join(td, "run", ".feed.seq"))
        r = C.feed_append(td, "commander", "steer", "x")
        self.assertEqual(r["seq"], 601)


class F03CommanderOps(FeedBase):
    def test_steer_queue_interrupt_stop_resume(self):
        td, fd, wd = self.task("ops", [
            [{"op": "msg", "text": "开始"}, {"op": "wait_steer", "count": 1, "timeout": 20}, {"op": "hang"}],
            [{"op": "msg", "text": "第二轮"}, {"op": "hang"}],
            [DONE]])
        self.start(td, fd, wd)
        self.wait_state(td, lambda s: s.get("status") == "running" and s.get("turn_id"), 20, "运行")
        self.ctl(td, fd, "steer", "ops", "插一句", "--by", "Opus 指挥者")
        self.wait_state(td, lambda s: False if not os.path.exists(os.path.join(td, "run", "feed.jsonl")) else
                        any(r["kind"] == "deliver" for r in self.feed(td)), 20, "插话送达")
        self.ctl(td, fd, "queue", "ops", "排队的话")
        self.ctl(td, fd, "interrupt", "ops", "换个方向")
        self.wait_state(td, lambda s: s.get("round") == 2, 20, "第二轮")
        self.ctl(td, fd, "stop", "ops", "测试停止")
        self.wait_state(td, lambda s: s.get("status") == "stopped", 30, "停止")
        self.ctl(td, fd, "resume", "ops", "继续", "--by", "用户")
        self.done(td)
        time.sleep(0.3)
        recs = self.feed(td)
        self.check_wellformed(recs)
        cm = [(r["kind"], r["extra"].get("by")) for r in recs if r["actor"] == "commander"]
        self.assertEqual(cm, [("start", "Claude"), ("steer", "Opus 指挥者"), ("queue", "Claude"), ("interrupt", "Claude"),
                              ("stop", "Claude"), ("resume", "用户")])
        dv = [r for r in recs if r["kind"] == "deliver"]
        self.assertEqual(dv[0]["extra"]["via"], "steer")
        self.assertIn("插一句", dv[0]["text"])
        t2 = [r for r in recs if r["kind"] == "turn_start" and r["round"] == 2][0]
        self.assertIn("[指挥者排队消息] 排队的话", t2["text"])
        self.assertIn("interrupt", self.kinds(recs, "driver"))
        self.assertIn("stop", self.kinds(recs, "driver"))
        st = [r for r in recs if r["kind"] == "start" and r["actor"] == "driver"]
        self.assertEqual([r["extra"]["resume"] for r in st], [False, True])


class F04Rework(FeedBase):
    def test_rework_limit_and_recount(self):
        td, fd, wd = self.task("rw", [[DONE]])
        with open(os.path.join(wd, "a.txt"), "w") as f:
            f.write("v1\n")
        self.start(td, fd, wd)
        self.done(td)
        dp = os.path.join(td, "decisions.md")
        for i, wn in ((1, 1), (2, 2)):
            with open(os.path.join(wd, "a.txt"), "w") as f:
                f.write(f"v{i + 1}\n")
            r = self.ctl(td, fd, "rework", "rw", f"缺陷类{i}：分母用错，例 a.txt:1", "--defect-ids", f"F{i}")
            self.assertIn(f"W{wn} [返工 {i}/2]", r.stdout)
            self.assertEqual(open(os.path.join(td, f"snap_w{wn}", "a.txt")).read(), f"v{i + 1}\n")
            self.done(td)
        texts = self.turn_texts(fd)
        self.assertTrue(texts[1].startswith("[指挥者返工 W1（第 1/2 次返工）]"), texts[1][:80])
        self.assertNotIn("REVIEW.md", texts[1])
        self.assertIn("file:line", texts[1])
        r = self.ctl(td, fd, "rework", "rw", "第三次", check=False)
        self.assertEqual(r.returncode, 3, r.stdout + r.stderr)
        self.assertIn("返工已到上限", r.stderr)
        self.assertFalse(os.path.exists(os.path.join(td, "snap_w3")))
        dec = open(dp).read()
        self.assertEqual(re.findall(r"(?m)^W\d+ \[返工 \d/2\]", dec), ["W1 [返工 1/2]", "W2 [返工 2/2]"])
        self.assertIn("W1 [返工 1/2] 缺陷：F1 快照：snap_w1", dec)
        with open(dp, "a") as f:
            f.write("D7 [重新计数] 主会话改写了 task.md 第 8 节\n")
        r = self.ctl(td, fd, "rework", "rw", "重新计数后的缺陷")
        self.assertIn("W3 [返工 1/2]", r.stdout)
        self.assertTrue(os.path.isdir(os.path.join(td, "snap_w3")))
        self.done(td)
        rw = [r for r in self.feed(td) if r["kind"] == "rework"]
        self.assertEqual([(r["extra"]["w"], r["extra"]["n"], r["extra"]["via"]) for r in rw],
                         [("W1", 1, "resume"), ("W2", 2, "resume"), ("W3", 1, "resume")])
        self.assertEqual(rw[0]["extra"]["files"], ["a.txt"])

    def test_rework_while_running_uses_queue(self):
        td, fd, wd = self.task("rwq", [[{"op": "wait_file", "path": "$WD_FLAG", "timeout": 1},
                                        {"op": "sleep", "sec": 3}, DONE], [DONE]])
        self.start(td, fd, wd)
        self.wait_state(td, lambda s: s.get("status") == "running" and s.get("turn_id"), 20, "运行")
        r = self.ctl(td, fd, "rework", "rwq", "缺陷：x")
        self.assertIn("排队", r.stdout)
        self.done(td)
        self.assertIn("[指挥者排队消息] [指挥者返工 W1", self.turn_texts(fd)[1])


class F05Deltas(FeedBase):
    def test_stream_deltas_optional(self):
        with open(os.path.join(self.home, "policy.toml"), "a") as f:
            f.write("[feed]\nstream_deltas = true\nreasoning_summary = \"none\"\n")
        td, fd, wd = self.task("dl", [[{"op": "delta", "delta": "思"}, {"op": "delta", "delta": "考",
                                                                          "method": "item/agentMessage/delta"}, DONE]])
        self.start(td, fd, wd)
        self.done(td)
        d = [json.loads(x) for x in open(os.path.join(td, "run", "feed.delta.jsonl"))]
        self.assertEqual([(x["kind"], x["text"]) for x in d], [("reasoning_delta", "思"), ("agent_message_delta", "考")])
        opt = self.methods(fd, "initialize")[-1]["capabilities"]["optOutNotificationMethods"]   # [0] 可能是建模板那次
        self.assertNotIn("item/reasoning/summaryTextDelta", opt)
        raw = "".join(open(p).read() for p in __import__("glob").glob(os.path.join(td, "run", "raw", "*.jsonl")))
        self.assertNotIn("summaryTextDelta", raw.replace('"optOutNotificationMethods"', ""))
        self.assertEqual(self.methods(fd, "turn/start")[0]["summary"], "none")   # policy 显式设置时才传
        self.assertFalse(any("model_reasoning_summary" in x for x in self.server_launches(fd)[0]["argv"]))
        self.assertNotIn("delta", "".join(r["kind"] for r in self.feed(td)))


class F06Render(unittest.TestCase):
    def test_render_all_kinds(self):
        import codexctl as X
        base = {"ts": "2026-12-03T16:00:00.000+08:00", "seq": 1, "task": "t", "round": 1, "turn_id": "u",
                "thread_id": "th"}
        kinds = list(X.KIND_LABEL) + ["unknown_kind"]
        for actor in C.FEED_ACTORS + ("weird",):
            for k in kinds:
                r = dict(base, actor=actor, kind=k, text="第一行\n第二行", extra={"by": "Opus", "exit_code": 1})
                out = X.render_record(r, color=True)
                self.assertTrue(out and all(isinstance(x, str) for x in out))
                out = X.render_record(dict(r, text="", extra={}), color=False, multi=True)
                self.assertTrue(out[0].startswith("[t]"))
        long = dict(base, actor="codex", kind="command_end", text="\n".join(f"line{i}" for i in range(50)),
                    extra={"exit_code": 0})
        out = X.render_record(long)
        self.assertIn("line49", out[-1])
        self.assertTrue(any("前面还有 42 行" in x for x in out))
        self.assertEqual(len(X.render_record(long, full=True)), 51)


class F07UsageLimitNotify(FeedBase):
    def test_usage_limit_official_notify(self):
        """官方通道额度用完（按 0.171 实测的报错原文与 rateLimits 形状回放）：failed + usage_limit + reset_at + 唤醒事件 + feed。"""
        with open(os.path.join(self.home, "policy.toml"), "a") as f:
            f.write("[usage_limit]\non_usage_limit = \"notify\"\n")
        msg = ("You’ve hit your usage limit. Visit https://chatgpt.com/settings/usage to purchase more credits or "
               "try again at Dec 9th, 2026 2:06 PM.")
        td, fd, wd = self.task("quota", [[{"op": "fail", "info": "usageLimitExceeded", "message": msg}]],
                               ratelimits={"limitId": "premium", "primary": {"usedPercent": 100, "windowDurationMins": 10080,
                                                                            "resetsAt": 1796796374}, "secondary": None,
                                           "rateLimitReachedType": "rate_limit_reached"})
        self.start(td, fd, wd)
        st = self.wait_state(td, lambda s: s.get("exit_code") is not None, 30, "退出")
        self.assertEqual(st["status"], "failed")
        self.assertEqual(st["error"]["class"], "usage_limit")
        self.assertEqual(C.parse_iso(st["error"]["reset_at"]).timestamp(), 1796796374)
        r = self.ctl(td, fd, "wait", "quota", "--timeout", "10")
        self.assertIn("usage_limit", r.stdout)
        recs = self.feed(td)
        ul = [r for r in recs if r["kind"] == "usage_limit"]
        self.assertEqual(len(ul), 1)
        self.assertEqual(ul[0]["extra"]["reset_at"], st["error"]["reset_at"])
        self.assertIn("usage limit", ul[0]["text"])
        er = [r for r in recs if r["kind"] == "error" and r["actor"] == "codex"]
        self.assertEqual(er[0]["extra"]["class"], "usage_limit")
        # 驱动秒退时，codexctl start 在 launch() 之后才写的 commander/start 可能排在 exit 之后（本地盘上必现），只看驱动侧
        self.assertEqual([r for r in recs if r["actor"] == "driver"][-1]["kind"], "exit")
        self.assertIn(("running", "failed"), [(r["extra"]["from"], r["extra"]["to"]) for r in recs if r["kind"] == "state_change"])


if __name__ == "__main__":
    unittest.main()
