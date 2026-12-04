"""Codex 任务可视化前端的纯函数（static/codexdata.js，用 node 跑；SPEC §17.5 / §17.6）：
状态文案与优先级、托盘胶囊、effort 文字、上下文圆环、命令外壳剥离、实时动态、任务缓存（SSE 增量 / 缺口 / gen / GET 合并）、
锚点索引、时间线（按轮分段、命令配对、连续工作合组、整轮折叠、进行中的实时动态行、插话「等 Codex 读到」、提问与回答配对）、
输入框按钮（插话 / 排队 / 打断 / 回答与各种禁用说明）、diff 解析、计时格式。DOM 与交互见 static/codex.js（端到端在 fake 模式里走）。"""
import json
import pathlib
import shutil
import subprocess
import unittest

ROOT = pathlib.Path(__file__).resolve().parent.parent

# 一个真实形状的 feed（取自 codexd 试点任务，已脱敏）：首轮读任务卡 → 两条命令（一条 exit 128）→ 思考 → 新建文件 → 进度 → 阻塞提问
FEED = [
    {"seq": 1, "actor": "driver", "kind": "start", "round": 0, "text": "驱动启动（新会话）", "t": 1000.0, "extra": {"model": "gpt-6.2-sol", "effort": "high"}},
    {"seq": 2, "actor": "commander", "kind": "start", "round": 0, "text": "按任务卡 task.md 执行", "t": 1000.5, "extra": {"by": "Opus 执行者"}},
    {"seq": 3, "actor": "driver", "kind": "state_change", "round": 1, "text": "starting → running", "t": 1003.0, "extra": {"from": "starting", "to": "running", "current": "第 1 轮（首轮）"}},
    {"seq": 4, "actor": "driver", "kind": "turn_start", "round": 1, "text": "[驱动] 按任务卡执行", "t": 1003.0, "extra": {"why": "首轮", "model": "gpt-6.2-sol", "effort": "high"}},
    {"seq": 5, "actor": "codex", "kind": "agent_message", "round": 1, "text": "我先读任务卡。", "t": 1004.0, "extra": {"phase": "commentary"}},
    {"seq": 6, "actor": "codex", "kind": "command_start", "round": 1, "text": "/usr/bin/bash -lc \"git status --short && rg --files -g '\"'!node_modules'\"'\"", "t": 1005.0, "extra": {"cwd": "/w", "item_id": "c1"}},
    {"seq": 7, "actor": "codex", "kind": "command_end", "round": 1, "text": "fatal: not a git repository\n", "t": 1005.2, "extra": {"exit_code": 128, "status": "failed", "duration_ms": 12, "item_id": "c1"}},
    {"seq": 8, "actor": "codex", "kind": "command_start", "round": 1, "text": "/usr/bin/bash -lc 'cat task.md'", "t": 1006.0, "extra": {"item_id": "c2"}},
    {"seq": 9, "actor": "codex", "kind": "token_usage", "round": 1, "text": "", "t": 1006.1, "extra": {"total": 21214, "last": 21214, "context_window": 475000}},
    {"seq": 10, "actor": "codex", "kind": "command_end", "round": 1, "text": "# 任务卡\n", "t": 1006.5, "extra": {"exit_code": 0, "status": "completed", "duration_ms": 0, "item_id": "c2", "truncated": True, "output_chars": 9000}},
    {"seq": 11, "actor": "codex", "kind": "reasoning", "round": 1, "text": "**Choosing whitespace handling**\n\n**Defining token validation**", "t": 1007.0, "extra": {"source": "summary"}},
    {"seq": 12, "actor": "codex", "kind": "file_change", "round": 1, "text": "add /w/durfmt.py", "t": 1008.0,
     "extra": {"changes": [{"path": "/w/durfmt.py", "kind": "add"}], "diff": "import re\n\nX = 1\n"}},
    {"seq": 13, "actor": "codex", "kind": "tool_call", "round": 1, "text": "[1] 已实现 parse", "t": 1009.0, "extra": {"tool": "progress", "name": "report_progress"}},
    {"seq": 14, "actor": "codex", "kind": "tool_call", "round": 1, "text": "（阻塞）抛 ValueError 还是返回 None？", "t": 1010.0, "extra": {"tool": "ask", "name": "ask_commander"}},
    {"seq": 15, "actor": "codex", "kind": "question", "round": 1, "text": "抛 ValueError 还是返回 None？", "t": 1010.1,
     "extra": {"qid": "Q1", "options": ["A：抛出 ValueError。", "B：返回 None。"], "recommend": "A", "why": "失败可见", "impact": "接口契约", "blocking": True}},
    {"seq": 16, "actor": "driver", "kind": "state_change", "round": 1, "text": "running → waiting_answer", "t": 1010.2, "extra": {"from": "running", "to": "waiting_answer"}},
]

# 接着：用户回答 Q1 → 工具结果 → 用户插话 → 驱动送达 → 一条命令 → 最终回答 → 本轮结束 → 完成
FEED2 = [
    {"seq": 17, "actor": "commander", "kind": "answer", "round": 1, "text": "A：抛出 ValueError。", "t": 1020.0, "extra": {"qid": "Q1", "by": "用户"}},
    {"seq": 18, "actor": "codex", "kind": "tool_result", "round": 1, "text": "Q1 的答案：A", "t": 1020.5, "extra": {}},
    {"seq": 19, "actor": "commander", "kind": "steer", "round": 1, "text": "顺便把 README 也写了", "t": 1021.0, "extra": {"by": "用户"}},
    {"seq": 20, "actor": "codex", "kind": "command_start", "round": 1, "text": "/usr/bin/bash -lc 'PYTHONDONTWRITEBYTECODE=1 python3 -m pytest -q'", "t": 1022.0, "extra": {"item_id": "c3"}},
]
FEED3 = [
    {"seq": 21, "actor": "codex", "kind": "command_end", "round": 1, "text": "3 passed\n", "t": 1030.0, "extra": {"exit_code": 0, "duration_ms": 8000, "item_id": "c3"}},
    {"seq": 22, "actor": "driver", "kind": "deliver", "round": 1, "text": "插话已送达", "t": 1030.5, "extra": {"via": "turn/steer", "what": "steer"}},
    {"seq": 23, "actor": "codex", "kind": "agent_message", "round": 1, "text": "已完成 **durfmt**。", "t": 1040.0, "extra": {"phase": "final_answer"}},
    {"seq": 24, "actor": "codex", "kind": "turn_end", "round": 1, "text": "第 1 轮结束：completed", "t": 1041.0, "extra": {"status": "completed", "duration_ms": 38000}},
    {"seq": 25, "actor": "driver", "kind": "done", "round": 1, "text": "写好了 durfmt。测试通过。无剩余事项。", "t": 1041.5, "extra": {"outcome": "succeeded", "files_modified": ["durfmt.py"]}},
]


def run_js(body):
    url = (ROOT / "static" / "codexdata.js").as_uri()
    js = "const m = await import(%s);\nconst FEED = %s, FEED2 = %s, FEED3 = %s;\n%s" % (
        json.dumps(url), json.dumps(FEED), json.dumps(FEED2), json.dumps(FEED3), body)
    r = subprocess.run(["node", "--input-type=module", "-e", js], capture_output=True, text=True, timeout=30)
    if r.returncode != 0:
        raise AssertionError(r.stderr)
    return json.loads(r.stdout.strip().splitlines()[-1])


def summary(**kw):
    s = {"key": "abcdef123456", "task_id": "sol_durfmt", "status": "running", "stale": False, "model": "gpt-6.2-sol", "effort": "high",
         "pending_questions": [], "started_at": 1000.0, "updated_at": 1010.0, "last_event_at": 1010.0, "can_ctl": True, "total": 0,
         "anchors": []}
    s.update(kw)
    return s


@unittest.skipUnless(shutil.which("node"), "需要 node")
class TestStatus(unittest.TestCase):
    def test_status_text_and_level(self):
        out = run_js(r"""
const S = (o) => m.statusOf(o);
console.log(JSON.stringify([
  S({status: 'running'}), S({status: 'waiting_answer'}), S({status: 'running', pending_questions: [{qid: 'Q2'}]}),
  S({status: 'done', outcome: 'succeeded'}), S({status: 'done', outcome: 'partial'}), S({status: 'failed'}),
  S({status: 'stopped'}), S({status: 'running', stale: true}), S({status: 'done', stale: true}), S(null), S({status: 'waiting_job'}),
].map((x) => [x.text, x.level, x.active, x.ended, x.stale, x.running])));
""")
        self.assertEqual(out, [
            ["在干活", "run", True, False, False, True],
            ["等回答", "ask", True, False, False, False],
            ["在干活", "ask", True, False, False, False],
            ["已完成", "ok", False, True, False, False],
            ["已完成（partial）", "err", False, True, False, False],
            ["失败", "err", False, True, False, False],
            ["已停止", "idle", False, True, False, False],
            ["可能失联", "err", True, False, True, False],
            ["已完成", "ok", False, True, False, False],      # 已结束的任务不算失联
            ["未知", "idle", False, False, False, False],
            ["等作业", "run", True, False, False, True],
        ])

    def test_tray_and_counts(self):
        out = run_js(r"""
const a = {status: 'waiting_answer', pending_questions: [{qid: 'Q1'}]}, b = {status: 'running'}, c = {status: 'running'},
  d = {status: 'done', outcome: 'succeeded'}, e = {status: 'failed'}, f = {status: 'running', stale: true};
console.log(JSON.stringify({
  t1: m.trayModel([a, b, c]), t2: m.trayModel([d, d]), t3: m.trayModel([d, e]), t4: m.trayModel([]), t5: m.trayModel([b, f]),
  w: [m.worstLevel([b, d]), m.worstLevel([b, e]), m.worstLevel([e, a]), m.worstLevel([d]), m.worstLevel([])],
  counts: m.codexCounts([a, b, c, d, e, f]),
}));
""")
        self.assertEqual(out["t1"]["text"], "Codex · 1 个等你回答 · 2 个在跑")
        self.assertEqual(out["t1"]["level"], "ask")
        self.assertEqual(out["t2"]["text"], "Codex · 2 个已完成")
        self.assertEqual(out["t2"]["level"], "ok")
        self.assertEqual(out["t3"]["text"], "Codex · 1 个出错")
        self.assertIsNone(out["t4"])
        self.assertEqual(out["t5"]["text"], "Codex · 1 个在跑 · 1 个可能失联")
        self.assertEqual(out["w"], ["run", "err", "ask", "ok", None])
        self.assertEqual(out["counts"], {"running": 2, "waiting": 1, "approving": 0, "approvals": 0, "failed": 1, "lost": 1, "frozen": 0, "done": 1, "total": 6})

    def test_is_hidden(self):
        """从托盘列表移除（§17.4 / §17.5）：已结束 / 不再跟踪且之后没变化才隐藏；新记录、feed 被替换、又跑起来、在问、失联 → 重新出现。"""
        out = run_js(r"""
const H = {seq: 25, total: 25};
const done = {status: 'done', outcome: 'succeeded', last_seq: 25, total: 25, gen: 1, hidden: H};
const cases = {
  plain: done,
  no_hidden: {...done, hidden: null},
  gen_changed: {...done, gen: 7},                                  // 重连 / 重启后后端重新编号：仍隐藏（不靠 gen）
  tail_reread: {...done, total: 12},                               // 重连后只读了末尾：条数变少但 seq 一样 → 仍隐藏
  new_record: {...done, last_seq: 26, total: 26},                  // 有了新记录 → 回来
  feed_replaced: {...done, last_seq: 3, total: 3},                 // feed 被替换（seq 变小）→ 回来
  failed: {...done, status: 'failed'},
  stopped: {...done, status: 'stopped'},
  active_again: {...done, status: 'running'},
  asking: {...done, status: 'waiting_answer', pending_questions: [{qid: 'Q2'}]},
  stale: {...done, status: 'running', stale: true},                // 可能失联：显示出来
  frozen: {...done, status: 'running', tracking: false},           // 不再跟踪：可以隐藏
  frozen_new: {...done, status: 'running', tracking: false, last_seq: 30},
  noseq_same: {status: 'done', last_seq: null, total: 10, hidden: {seq: null, total: 10}},
  noseq_fewer: {status: 'done', last_seq: null, total: 8, hidden: {seq: null, total: 10}},
  noseq_more: {status: 'done', last_seq: null, total: 11, hidden: {seq: null, total: 10}},
  seq_appeared: {status: 'done', last_seq: 4, total: 11, hidden: {seq: null, total: 10}},
  bad_hidden: {...done, hidden: 'yes'},
  nul: null,
};
const r = {};
for (const [k, v] of Object.entries(cases)) r[k] = m.isHidden(v);
const run = {status: 'running', total: 3, last_seq: 3};
r.tray_all_hidden = m.trayModel([done, {...done, status: 'stopped'}]);
r.tray_mixed = m.trayModel([done, run, {...done, outcome: 'partial', hidden: null}]);
r.tray_back = m.trayModel([cases.new_record]);
r.counts = m.codexCounts([done, run]);   // 侧栏计数不管移除（被移除的都已结束，不影响在跑 / 等回答）
console.log(JSON.stringify(r));
""")
        expect = {"plain": True, "no_hidden": False, "gen_changed": True, "tail_reread": True, "new_record": False,
                  "feed_replaced": False, "failed": True, "stopped": True, "active_again": False, "asking": False,
                  "stale": False, "frozen": True, "frozen_new": False, "noseq_same": True, "noseq_fewer": True,
                  "noseq_more": False, "seq_appeared": False, "bad_hidden": False, "nul": False}
        self.assertEqual({k: out[k] for k in expect}, expect)
        self.assertIsNone(out["tray_all_hidden"])                       # 全部移除 → 托盘整体不显示
        self.assertEqual(out["tray_mixed"]["text"], "Codex · 1 个在跑 · 1 个出错")   # 只算没移除的两个
        self.assertEqual(out["tray_mixed"]["counts"]["total"], 2)
        self.assertEqual(out["tray_back"]["text"], "Codex · 1 个已完成")
        self.assertEqual((out["counts"]["running"], out["counts"]["total"]), (1, 2))

    def test_effort_and_context(self):
        out = run_js(r"""
console.log(JSON.stringify({
  e: ['low', 'medium', 'high', 'xhigh', 'max', 'minimal', '', null, 'HIGH'].map((x) => m.effortInfo(x).label),
  title: m.effortInfo('xhigh').title,
  c1: m.contextUsage({last: 24031, context_window: 475000, total: 91928}),
  c2: m.contextUsage({last: 390000, context_window: 475000}), c3: m.contextUsage({last: 440000, context_window: 475000}),
  c4: m.contextUsage({last: 1200}), c5: m.contextUsage(null), c6: m.contextUsage({total: 5}),
  tok: [m.fmtTok(950), m.fmtTok(24031), m.fmtTok(475000), m.fmtTok(1200000), m.fmtTok(null)],
}));
""")
        self.assertEqual(out["e"], ["low", "medium", "high", "xhigh", "max", "minimal", "", "", "high"])
        self.assertIn("xhigh", out["title"])
        self.assertEqual(out["c1"]["pctText"], "5.1%")
        self.assertEqual(out["c1"]["level"], "")
        self.assertIn("累计消耗 91.9k", out["c1"]["tip"])
        self.assertEqual(out["c2"]["level"], "warn")
        self.assertEqual(out["c3"]["level"], "crit")
        self.assertEqual([out["c4"]["pct"], out["c4"]["text"]], [None, "1.2k"])
        self.assertIsNone(out["c5"])
        self.assertIsNone(out["c6"])
        self.assertEqual(out["tok"], ["950", "24k", "475k", "1.2M", "—"])

    def test_time_formats(self):
        out = run_js(r"""
console.log(JSON.stringify({
  el: [0, 9.9, 59, 60, 133, 3599, 3600, 3725, -5, null].map(m.fmtElapsed),
  age: [5, 61, 3600 * 2 + 5, 86400 * 3].map(m.fmtAge),
  sec: [m.toSec('2026-12-03T15:56:35+08:00'), m.toSec(12.5), m.toSec('x'), m.toSec(null)],
  run: m.taskElapsed({status: 'running', started_at: 100}, 233),
  end: m.taskElapsed({status: 'done', started_at: 100, last_event_at: 160}, 999),
  stale: m.taskElapsed({status: 'running', stale: true, started_at: 100, updated_at: 130}, 999),
}));
""")
        self.assertEqual(out["el"], ["0s", "9s", "59s", "1m00s", "2m13s", "59m59s", "1h00m", "1h02m", "0s", ""])
        self.assertEqual(out["age"], ["刚刚", "1 分钟", "2 小时", "3 天"])
        self.assertEqual(out["sec"], [1796284595, 12.5, None, None])
        self.assertEqual(out["run"], {"since": 100, "sec": 133})
        self.assertEqual(out["end"], {"since": None, "sec": 60})
        self.assertEqual(out["stale"], {"since": None, "sec": 30})


@unittest.skipUnless(shutil.which("node"), "需要 node")
class TestText(unittest.TestCase):
    def test_strip_shell(self):
        out = run_js(r"""
console.log(JSON.stringify([
  m.stripShell(`/usr/bin/bash -lc "git status --short && rg --files -g '"'!node_modules'"'"`),
  m.stripShell(`/usr/bin/bash -lc 'cat a'"'"'b'`),
  m.stripShell(String.raw`bash -c "echo \"hi\" \$HOME"`),
  m.stripShell(`zsh -lc 'ls -la'`),
  m.stripShell(`/bin/sh -c 'x' extra`),
  m.stripShell(`bash -lc 'unterminated`),
  m.stripShell(`python3 -m pytest -q`),
  m.stripShell(`/usr/bin/bash -lc 'line1\nline2'`),
]));
""")
        self.assertEqual(out, [
            "git status --short && rg --files -g '!node_modules'",
            "cat a'b",
            'echo "hi" $HOME',
            "ls -la",
            "/bin/sh -c 'x' extra",              # 不止一个参数：原样
            "bash -lc 'unterminated",            # 引号不闭合：原样
            "python3 -m pytest -q",
            "line1\nline2",
        ])

    def test_labels(self):
        out = run_js(r"""
console.log(JSON.stringify({
  cmd: [m.cmdLabel(`/usr/bin/bash -lc 'PYTHONDONTWRITEBYTECODE=1 OMP_NUM_THREADS=4 python3 - <<'"'"'PY'"'"'\nimport x\nPY'`),
        m.cmdLabel(`/usr/bin/bash -lc 'pytest -q'`), m.cmdLabel('x'.repeat(100), 20), m.cmdLabel(`bash -lc '\n\n  ls  \n'`)],
  rt: [m.reasoningTitle('**Choosing whitespace handling**\n\n**Defining**'), m.reasoningTitle('## 先看看\n细节'), m.reasoningTitle('')],
  fs: [m.firstSentence('已创建 hello.txt 并写好本轮汇报。逐字节比对通过。'), m.firstSentence('Done. More text'), m.firstSentence('v1.2 ok'),
       m.firstSentence('第一行\n第二行'), m.firstSentence('')],
  by: [m.byLabel('用户'), m.byLabel('Opus'), m.byLabel(''), m.byLabel(null)],
}));
""")
        self.assertEqual(out["cmd"], ["python3 - <<'PY' …", "pytest -q", "x" * 20 + "…", "ls"])
        self.assertEqual(out["rt"], ["Choosing whitespace handling", "先看看", ""])
        self.assertEqual(out["fs"], ["已创建 hello.txt 并写好本轮汇报。", "Done.", "v1.2 ok", "第一行", ""])
        self.assertEqual(out["by"], [{"mine": True, "who": "你"}, {"mine": False, "who": "Claude（Opus）"},
                                     {"mine": False, "who": "Claude"}, {"mine": False, "who": "Claude"}])

    def test_live_activity(self):
        out = run_js(r"""
const run = {status: 'running', current: '第 1 轮', last_progress: '[1] x'};
console.log(JSON.stringify([
  m.liveActivity(run, FEED.slice(0, 6)),          // 命令还在跑
  m.liveActivity(run, FEED.slice(0, 7)),          // 命令结束 → 往前找到说明
  m.liveActivity(run, FEED.slice(0, 11)),         // 思考摘要标题
  m.liveActivity(run, FEED.slice(0, 12)),         // 文件改动
  m.liveActivity(run, FEED.slice(0, 13)),         // 进度
  m.liveActivity(run, []),                        // 只有摘要
  m.liveActivity({status: 'waiting_answer', pending_questions: [{qid: 'Q1', question: '选哪个？'}]}, FEED),
  m.liveActivity({status: 'done', summary: '写好了。测试通过。'}, FEED),
  m.liveActivity({status: 'failed', error: {message: '额度用完。请稍后'}}, FEED),
  m.liveActivity({status: 'waiting_job', waiting_job: {id: '123', expected_minutes: 5}}, []),
  m.liveActivity({status: 'running', stale: true, current: 'x'}, []),
  m.liveActivity(run, [...FEED.slice(0, 6), {kind: 'turn_end', actor: 'codex'}, {kind: 'reasoning', text: '**新一轮**'}].slice(0, 7)),
]));
""")
        self.assertEqual(out, [
            "正在运行 git status --short && rg --files -g '!node_modules'",
            "我先读任务卡。",
            "思考：Choosing whitespace handling",
            "改了 durfmt.py",
            "[1] 已实现 parse",
            "第 1 轮",
            "在问：选哪个？",
            "写好了。",
            "出错：额度用完。",
            "等作业 123（预计 5 分钟）",
            "驱动心跳超过 2 分钟没更新：x",
            "第 1 轮",                                 # 本轮结束后不再往前找上一轮的命令
        ])

    def test_recommend_and_questions(self):
        out = run_js(r"""
const o = ['A：两项接口均抛出 ValueError。', 'B：返回 None。'];
console.log(JSON.stringify({
  r: [m.isRecommended(o[0], 'A', 0), m.isRecommended(o[1], 'A', 1), m.isRecommended(o[1], 'b', 1), m.isRecommended('x', '2', 1),
      m.isRecommended('甲方案', 'A', 0), m.isRecommended('乙方案', 'A', 1), m.isRecommended(o[1], 'B：返回 None。', 1), m.isRecommended(o[0], null, 0)],
  pq: m.pendingQuestions({pending_questions: [{qid: 'Q1', question: 'q', options: ['a'], recommend: 'A', blocking: null}, null, {question: 'no id'}]}),
  asks: m.pendingAsks([
    {key: 'k2', summary: {status: 'waiting_answer', pending_questions: [{qid: 'Q3', question: 'later', asked_at: 20}]}},
    {key: 'k1', summary: {status: 'running', pending_questions: [{qid: 'Q1', question: 'first', asked_at: 10}]}},
    {key: 'k3', summary: {status: 'done', pending_questions: [{qid: 'Q9', question: 'ended', asked_at: 1}]}},
  ]).map((a) => [a.key, a.q.qid]),
  pend: [m.isPendingQ({pending_questions: [{qid: 'Q1'}]}, 'Q1'), m.isPendingQ({pending_questions: [{qid: 'Q1'}]}, 'Q2')],
  aq: [m.answerQid({extra: {qid: 'Q3'}}), m.answerQid({text: 'Q2 选 A'}), m.answerQid({text: '选 A'}), m.answerText({text: 'Q2：选 A'})],
}));
""")
        self.assertEqual(out["r"], [True, False, True, True, True, False, True, False])
        self.assertEqual(out["pq"], [{"qid": "Q1", "question": "q", "options": ["a"], "recommend": "A", "why": "", "impact": "",
                                      "blocking": True, "from_subagent": False, "asked_at": None, "source": None}])
        self.assertEqual(out["asks"], [["k1", "Q1"], ["k2", "Q3"]])
        self.assertEqual(out["pend"], [True, False])
        self.assertEqual(out["aq"], ["Q3", "Q2", None, "选 A"])


@unittest.skipUnless(shutil.which("node"), "需要 node")
class TestCache(unittest.TestCase):
    def test_apply_events(self):
        out = run_js(r"""
const store = new Map();
const K = 'abcdef123456';
const r1 = m.applyCodexEvent(store, {type: 'codex', key: K, gen: 1, summary: {status: 'running', total: 3, anchors: [{tool_use_id: 't1', agent_id: null, action: 'start'}]},
  entries: [{seq: 1}, {seq: 2}, {seq: 3}], start: 0});
const r2 = m.applyCodexEvent(store, {type: 'codex', key: K, gen: 1, summary: {status: 'running', total: 5, anchors: [{tool_use_id: 't1', agent_id: null, action: 'start'}]},
  entries: [{seq: 3}, {seq: 4}, {seq: 5}], start: 2});     // 与已有重叠：只追加新的
const c1 = m.taskComplete(store.get(K));
const r3 = m.applyCodexEvent(store, {type: 'codex', key: K, gen: 1, summary: {status: 'running', total: 9}, entries: [{seq: 9}], start: 8});   // 缺口
const t = store.get(K);
const gap = [t.gap, t.base, t.entries.length, m.taskComplete(t)];
m.setCodexDetail(t, {start: 0, entries: [{seq: 1}, {seq: 2}, {seq: 3}, {seq: 4}, {seq: 5}, {seq: 6}, {seq: 7}, {seq: 8}]}, 1);
const merged = [t.gap, t.base, t.entries.map((e) => e.seq), m.taskComplete(t)];
const r4 = m.applyCodexEvent(store, {type: 'codex', key: K, gen: 2, summary: {status: 'running', total: 1}, entries: [{seq: 1}], start: 0});  // gen 变了
const r4n = [store.get(K).entries.length, store.get(K).base, store.get(K).gen];
const r5 = m.applyCodexEvent(store, {type: 'codex', key: K, summary: {status: 'done', total: 1}, entries: []});   // 回放：只有摘要
const replayOnly = new Map();
m.applyCodexEvent(replayOnly, {type: 'codex', key: 'fedcba654321', gen: 4, summary: {status: 'running', total: 40}, entries: []});
const r6 = m.applyCodexEvent(store, {key: K, removed: true});
console.log(JSON.stringify({
  r1: [r1.reset, r1.added.length, r1.anchorsChanged], r2: [r2.reset, r2.added.map((e) => e.seq), r2.anchorsChanged], c1,
  r3: [r3.gap, r3.anchorsChanged], gap, merged, r4: [r4.reset, r4n], r5: [r5.reset, r5.added.length],
  replay: m.taskComplete(replayOnly.get('fedcba654321')), r6: [r6.removed, r6.anchorsChanged, store.size],
  bad: [m.applyCodexEvent(store, {key: '../x'}), m.applyCodexEvent(store, null), m.applyCodexEvent(null, {key: K})],
}));
""")
        self.assertEqual(out["r1"], [True, 3, True])
        self.assertEqual(out["r2"], [False, [4, 5], False])
        self.assertTrue(out["c1"])
        self.assertEqual(out["r3"], [True, True])                 # 摘要里没有锚点了 → 锚点变化
        self.assertEqual(out["gap"], [True, 8, 1, False])
        self.assertEqual(out["merged"], [False, 0, [1, 2, 3, 4, 5, 6, 7, 8, 9], True])   # GET 的 0–7 + SSE 收到的第 8 条
        self.assertEqual(out["r4"], [True, [1, 0, 2]])
        self.assertEqual(out["r5"], [False, 0])
        self.assertFalse(out["replay"])
        self.assertEqual(out["r6"], [True, False, 0])
        self.assertEqual(out["bad"], [None, None, None])

    def test_cap_and_truncated(self):
        out = run_js(r"""
const store = new Map();
const many = Array.from({length: m.MAX_LOCAL + 10}, (_, i) => ({seq: i + 1}));
m.applyCodexEvent(store, {key: 'aaaaaa', gen: 1, summary: {status: 'running', total: many.length}, entries: many, start: 0});
const t = store.get('aaaaaa');
const t2 = {summary: {total: 120, truncated_head: true}, entries: new Array(20).fill({}), base: 100, gap: false, loaded: false};
console.log(JSON.stringify([t.entries.length, t.base, t.entries[0].seq, m.taskComplete(t2), m.taskComplete({...t2, summary: {total: 120}})]));
""")
        self.assertEqual(out, [5000, 10, 11, True, False])

    def test_anchor_index(self):
        out = run_js(r"""
const store = new Map([
  ['k1', {key: 'k1', summary: {anchors: [{tool_use_id: 't1', agent_id: null, action: 'start'}, {tool_use_id: 't2', agent_id: 'a1', action: 'steer'}]}}],
  ['k2', {key: 'k2', summary: {anchors: [{tool_use_id: 't1', agent_id: null, action: 'show'}, {tool_use_id: ''}, null]}}],
  ['k3', {key: 'k3', summary: null}],
]);
const idx = m.anchorIndex(store);
console.log(JSON.stringify({
  idx: [...idx.entries()],
  p: [m.primaryAnchor({anchors: [{tool_use_id: 'x', action: 'steer'}, {tool_use_id: 'y', action: 'start', agent_id: 'a'}, {tool_use_id: 'z', action: 'start'}]}),
      m.primaryAnchor({anchors: []}), m.primaryAnchor(null)],
}));
""")
        self.assertEqual(out["idx"], [
            ["t1", [{"key": "k1", "action": "start", "agentId": None}, {"key": "k2", "action": "show", "agentId": None}]],
            ["t2", [{"key": "k1", "action": "steer", "agentId": "a1"}]],
        ])
        self.assertEqual(out["p"], [{"tool_use_id": "z", "action": "start"}, None, None])


@unittest.skipUnless(shutil.which("node"), "需要 node")
class TestTimeline(unittest.TestCase):
    def test_rounds_and_rows(self):
        out = run_js(r"""
const tl = new m.CodexTimeline();
tl.push(FEED);
const desc = (round, live) => m.visibleRows(round, live).map((v) => v.fold ? 'FOLD:' + v.text : v.live ? 'LIVE:' + m.workLine(v.live.items.at(-1))
  : v.row.type + (v.row.type === 'group' ? ':' + m.groupText(v.row.items).text + '|' + m.groupText(v.row.items).tail : v.row.type === 'sys' ? ':' + v.row.text : ''));
const r1 = tl.rounds[1];
console.log(JSON.stringify({
  n: tl.rounds.map((r) => [r.n, r.why, r.ended, r.rows.length]),
  r0: desc(tl.rounds[0], false),
  r1: desc(r1, false),
  r1live: desc(r1, true).slice(-1),
  tokens: tl.tokens.last,
  q: [tl.questions.get('Q1').qid, tl.questions.get('Q1').answer],
  cmd: m.cmdInfo(r1.rows[1].items[0]),
  cmd2: (({truncated, chars, exit, failed, running}) => ({truncated, chars, exit, failed, running}))(m.cmdInfo(r1.rows[1].items[1])),
  bubble: (({type, action, by, pending}) => ({type, action, by, pending}))(tl.rounds[0].rows[1]),
}));
""")
        self.assertEqual(out["n"], [[0, "", False, 3], [1, "首轮", False, 6]])
        self.assertEqual(out["r0"], ["sys:驱动启动（新会话）", "bubble", "sys:状态：启动中 → 在干活（第 1 轮（首轮））"])
        # 说明 → 两条命令一组（token_usage 不打断）→ 思考 → 文件 + 进度一组（ask_commander 工具调用不单独成行）→ 提问 → 状态
        self.assertEqual(out["r1"], ["commentary", "group:运行了 2 条命令|1 条失败", "reasoning", "group:改了 1 个文件、报告了 1 次进度|",
                                     "question", "sys:状态：在干活 → 等回答"])
        self.assertEqual(out["r1live"], ["sys:状态：在干活 → 等回答"])            # 最后一行不是工作组：不换成实时动态
        self.assertEqual(out["tokens"], 21214)
        self.assertEqual(out["q"], ["Q1", None])
        self.assertEqual(out["cmd"]["cmd"], "git status --short && rg --files -g '!node_modules'")
        self.assertEqual([out["cmd"]["exit"], out["cmd"]["failed"], out["cmd"]["ms"], out["cmd"]["cwd"]], [128, True, 12, "/w"])
        self.assertEqual(out["cmd2"], {"truncated": True, "chars": 9000, "exit": 0, "failed": False, "running": False})
        self.assertEqual(out["bubble"], {"type": "bubble", "action": "start", "by": "Opus 执行者", "pending": False})

    def test_steer_answer_fold(self):
        out = run_js(r"""
const tl = new m.CodexTimeline();
tl.push(FEED);
const a = tl.push(FEED2);
const r1 = tl.rounds[1];
const q = tl.questions.get('Q1');
const steer = r1.rows.find((r) => r.type === 'bubble' && r.action === 'steer');
const live = m.visibleRows(r1, true).slice(-1)[0];
const mid = {changed: [...a.changed].map((r) => r.n), added: a.added.length, qAnswered: !!q.answer, steerPending: steer.pending, liveText: live.live ? m.workLine(live.live.items.at(-1)) : null};
const b = tl.push(FEED3);
const vis = m.visibleRows(r1, false);
r1.open = true;
const opened = m.visibleRows(r1, false);
console.log(JSON.stringify({
  mid, steerPending: steer.pending, delivered: steer.deliveredAt,
  ended: [r1.ended, r1.status, r1.duration_ms, tl.lastTurnEndSeq],
  folded: vis.map((v) => v.fold ? 'FOLD:' + v.text : v.row.type),
  opened: [opened[0].fold, opened[0].open, opened.length, r1.rows.length],
  noBubbleForAnswer: r1.rows.filter((r) => r.type === 'bubble').map((r) => r.action),
  dup: tl.push(FEED3).changed.size,
}));
""")
        self.assertEqual(out["mid"], {"changed": [1], "added": 0, "qAnswered": True, "steerPending": True, "liveText": "正在运行 python3 -m pytest -q"})
        self.assertFalse(out["steerPending"])
        self.assertEqual(out["delivered"], 1030.5)
        self.assertEqual(out["ended"], [True, "completed", 38000, 24])
        # 结束后：本轮过程折成一行；提问（带回答）、你的插话、最终回答、完成卡露在外面；本轮结束后的行（done）不折叠
        self.assertEqual(out["folded"], ["FOLD:工作了 38s · 运行了 3 条命令、改了 1 个文件、报告了 1 次进度、思考 1 次", "question", "bubble", "answer", "done"])
        self.assertEqual(out["opened"], [True, True, len(out["opened"]) and out["opened"][3] + 1, out["opened"][3]])
        self.assertEqual(out["noBubbleForAnswer"], ["steer"])     # 回答并进提问卡，不再单独成气泡
        self.assertEqual(out["dup"], 0)                            # 按 seq 去重

    def test_interrupt_subagent_and_misc(self):
        out = run_js(r"""
const tl = new m.CodexTimeline();
tl.push([
  {seq: 1, actor: 'driver', kind: 'turn_start', round: 2, text: '继续', t: 10, extra: {why: '排队消息'}},
  {seq: 2, actor: 'commander', kind: 'queue', round: 2, text: '之后再跑一遍', t: 11, extra: {by: 'Opus'}},
  {seq: 3, actor: 'commander', kind: 'steer', round: 2, text: '先停一下', t: 12, extra: {by: '用户'}},
  {seq: 4, actor: 'driver', kind: 'deliver', round: 2, text: '', t: 13, extra: {via: 'turn/start', what: 'queue'}},
  {seq: 5, actor: 'codex_subagent', kind: 'command_start', round: 2, text: "bash -lc 'ls'", t: 14, extra: {item_id: 's1'}},
  {seq: 6, actor: 'codex_subagent', kind: 'turn_start', round: 2, text: '子任务', t: 14.5, extra: {}},
  {seq: 7, actor: 'codex', kind: 'subagent', round: 2, text: '', t: 15, extra: {activity: 'spawned', model: 'gpt-x', effort: 'low'}},
  {seq: 8, actor: 'driver', kind: 'usage_limit', round: 2, text: '额度用完', t: 16, extra: {reset_at: '2026-12-04T00:00:00+08:00'}},
  {seq: 9, actor: 'driver', kind: 'compaction', round: 2, text: '180k → 40k', t: 16.5, extra: {}},
  {seq: 10, actor: 'driver', kind: 'mystery_kind', round: 2, text: '新东西', t: 17, extra: {}},
  {seq: 11, actor: 'commander', kind: 'interrupt', round: 2, text: '', t: 18, extra: {by: '用户'}},
  {seq: 12, actor: 'codex', kind: 'turn_end', round: 2, text: '', t: 20, extra: {status: 'interrupted', duration_ms: 10000}},
]);
const r = tl.rounds[0];
const rows = r.rows.map((x) => [x.type, x.sub ? 'sub' : '', x.level || x.action || '', x.pending === undefined ? '' : x.pending]);
console.log(JSON.stringify({
  n: [tl.rounds.length, r.n, r.why], rows,
  sysTexts: r.rows.filter((x) => x.type === 'sys' || x.type === 'divider').map((x) => x.text),
  fold: m.visibleRows(r, false).map((v) => v.fold ? v.text : v.row.type),
}));
""")
        self.assertEqual(out["n"], [1, 2, "排队消息"])
        self.assertEqual(out["rows"], [
            ["bubble", "", "queue", False],        # 送达（what=queue）
            ["bubble", "", "steer", True],         # 还没送达
            ["group", "sub", "", ""],              # 子代理的命令：缩进、标「子代理」
            ["sys", "sub", "info", ""],            # 子代理开始一轮（不另起一轮）
            ["sys", "", "info", ""],               # subagent 记录
            ["sys", "", "err", ""],                # usage_limit 红色
            ["divider", "", "", ""],
            ["sys", "", "info", ""],               # 未知 kind = 灰色系统行
            ["bubble", "", "interrupt", False],
            ["sys", "", "warn", ""],               # 本轮被打断
        ])
        self.assertEqual(out["sysTexts"], ["子代理开始一轮：子任务", "子代理：spawned · gpt-x · low", "额度用完：额度用完（2026-12-04T00:00:00+08:00 恢复）",
                                           "上下文已压缩：180k → 40k", "新东西", "本轮被打断"])
        self.assertEqual(out["fold"], ["bubble", "bubble", "工作了 10s 后被打断 · 运行了 1 条命令", "bubble", "sys"])

    def test_group_text_and_worklines(self):
        out = run_js(r"""
const it = (o) => o;
const items = [
  {kind: 'cmd', start: {text: "bash -lc 'pytest'"}, end: null},
  {kind: 'cmd', start: {text: 'make'}, end: {extra: {exit_code: 2}}},
  {kind: 'cmd', start: {text: 'ls'}, end: {extra: {exit_code: 0}}},
  {kind: 'file', rec: {text: 'update /a/x.py\nadd /a/y.py', extra: {}}},
  {kind: 'file', rec: {extra: {changes: [{path: '/a/x.py', kind: 'update'}]}}},
  {kind: 'tool', name: 'report_progress', rec: {text: '[2] 跑测试'}},
  {kind: 'tool', name: 'wait_for_job', rec: {text: 'job 123'}},
  {kind: 'tool', name: 'other_tool', rec: {text: 'x'}},
];
console.log(JSON.stringify({
  g: m.groupText(items), empty: m.groupText([]),
  lines: items.map(m.workLine),
  files: m.fileChanges({text: 'update /a/x.py\nweird', extra: {}}),
  roundMs: [m.roundMs({duration_ms: 5}), m.roundMs({start_t: 10, end_t: 12.5}), m.roundMs({start_t: 10}, 13), m.roundMs({}), m.roundMs(null)],
}));
""")
        self.assertEqual(out["g"], {"text": "运行了 3 条命令、改了 2 个文件、报告了 1 次进度、等了 1 次作业、调用了 1 次工具", "tail": "1 条在跑，1 条失败", "running": 1, "failed": 1})
        self.assertEqual(out["empty"]["text"], "没有工作项")
        self.assertEqual(out["lines"], ["正在运行 pytest", "运行失败 make", "运行了 ls", "改了 x.py、y.py", "改了 x.py", "进度 [2] 跑测试", "等作业 job 123", "调用 other_tool：x"])
        self.assertEqual(out["files"], [{"kind": "update", "path": "/a/x.py"}, {"kind": "update", "path": "weird"}])
        self.assertEqual(out["roundMs"], [5, 2500, 3000, None, None])

    def test_parse_diff(self):
        out = run_js(r"""
const uni = 'diff --git a/x.py b/x.py\nindex 1..2 100644\n--- a/x.py\n+++ b/x.py\n@@ -1,3 +1,3 @@\n a\n-b\n+B\n c\n' +
  'diff --git a/y.py b/y.py\n--- a/y.py\n+++ b/y.py\n@@ -10 +10,2 @@\n-old\n+new\n+more\n';
const d1 = m.parseDiff(uni, ['update']);
const d2 = m.parseDiff('line1\nline2\n', ['add']);
const d3 = m.parseDiff('some text', ['update']);
const d4 = m.parseDiff('', []);
const d5 = m.parseDiff('@@ -1,2 +1,2 @@\n--- x\n+++ y\n', ['update']);   // 内容里以 --- / +++ 开头的行
console.log(JSON.stringify({
  d1: [d1.add, d1.del, d1.hunks.length, d1.hunks[0].lines, d1.hunks[1].oldLines, d1.hunks[1].lines],
  d2: [d2.add, d2.del, d2.hunks[0].lines], d3: [d3.hunks, d3.raw], d4: [d4.hunks, d4.raw],
  d5: [d5.add, d5.del, d5.hunks[0].lines],
}));
""")
        self.assertEqual(out["d1"], [3, 2, 2, [" a", "-b", "+B", " c"], 1, ["-old", "+new", "+more"]])
        self.assertEqual(out["d2"], [2, 0, ["+line1", "+line2"]])
        self.assertEqual(out["d3"], [None, "some text"])
        self.assertEqual(out["d4"], [None, ""])
        self.assertEqual(out["d5"], [1, 1, ["--- x", "+++ y"]])


@unittest.skipUnless(shutil.which("node"), "需要 node")
class TestComposer(unittest.TestCase):
    def test_states(self):
        out = run_js(r"""
const S = (o) => { const r = m.composerState(o); return [r.action, r.label, r.disabled, r.inputDisabled, r.note]; };
const run = {status: 'running', can_ctl: true}, wait = {status: 'waiting_answer', can_ctl: true, pending_questions: [{qid: 'Q1'}]};
console.log(JSON.stringify([
  S({sum: run, text: ''}),                                   // 空输入 + 在跑 = 打断本轮
  S({sum: run, text: '', interrupting: true}),               // 正在打断…
  S({sum: run, text: '改一下'}),                             // 插话
  S({sum: run, text: '改一下', meta: true}),                 // 按住 ⌘ = 排队
  S({sum: run, text: '改一下', busy: true}),                 // 上一条没返回
  S({sum: wait, text: ''}),                                  // 不在跑：空输入不能打断
  S({sum: wait, text: '', answerQid: 'Q1'}),                 // 回答模式，空的不能发
  S({sum: wait, text: 'A', answerQid: 'Q1'}),
  S({sum: {status: 'done', can_ctl: true}, text: 'x'}),
  S({sum: {status: 'running', stale: true, can_ctl: true}, text: 'x'}),
  S({sum: {status: 'running', can_ctl: false}, text: 'x'}),
  S({sum: null, text: 'x'}),
]));
""")
        self.assertEqual(out, [
            ["interrupt", "打断本轮", False, False, ""],
            ["interrupt", "正在打断…", True, False, ""],
            ["steer", "插话", False, False, ""],
            ["queue", "排队", False, False, ""],
            ["steer", "插话", True, False, ""],
            ["steer", "插话", True, False, ""],
            ["answer", "回答 Q1", True, False, ""],
            ["answer", "回答 Q1", False, False, ""],
            [None, "插话", True, True, "任务已结束（已完成），要继续请让 Claude 续接"],
            [None, "插话", True, True, "任务可能已失联（驱动心跳超过 2 分钟没更新），要继续请让 Claude 续接"],
            [None, "插话", True, True, "没找到 codexctl，只能查看"],
            [None, "插话", True, True, "没有这个任务"],
        ])

    def test_toast(self):
        out = run_js(r"""
console.log(JSON.stringify([
  m.ctlToast('steer', null, {ok: true, message: '已投放', warning: null}),
  m.ctlToast('queue', null, {ok: true, warning: '注意：驱动不在运行，要等 codexctl resume 后才会被处理'}),
  m.ctlToast('answer', 'Q2', {ok: true}), m.ctlToast('interrupt', null, null),
]));
""")
        self.assertEqual(out[0], {"text": "已插话：Codex 会在下一步之间读到", "warning": None})
        self.assertEqual(out[1]["text"], "已排队：本轮结束后发给 Codex")
        self.assertTrue(out[1]["warning"].startswith("注意："))
        self.assertEqual(out[2]["text"], "已回答 Q2：Codex 会收到这个答案")
        self.assertIn("打断", out[3]["text"])


@unittest.skipUnless(shutil.which("node"), "需要 node")
class TestSessrowMark(unittest.TestCase):
    def test_codex_mark(self):
        url = (ROOT / "static" / "sessrow.js").as_uri()
        js = "const m = await import(%s);\nconsole.log(JSON.stringify([m.codexMark({running: 2, waiting: 1}), m.codexMark({running: 2, waiting: 0}), m.codexMark({running: 0, waiting: 0}), m.codexMark(null), m.codexMark({running: 'x'})]));" % json.dumps(url)
        r = subprocess.run(["node", "--input-type=module", "-e", js], capture_output=True, text=True, timeout=30)
        self.assertEqual(r.returncode, 0, r.stderr)
        out = json.loads(r.stdout.strip())
        self.assertEqual([out[0]["kind"], out[0]["text"]], ["ask", "Codex 在问"])
        self.assertIn("另有 2 个在跑", out[0]["title"])
        self.assertEqual([out[1]["kind"], out[1]["text"]], ["run", "2"])
        self.assertEqual(out[2:], [None, None, None])


@unittest.skipUnless(shutil.which("node"), "需要 node")
class TestReviewFixes(unittest.TestCase):
    """审查修复（2026-12-03）：tracking=false、等回答口径、meta.codex=null、回放缺口、只推尾部 50 条、deliver.files、发送后清空输入框。"""

    def test_tracking_and_counting_rule(self):
        out = run_js(r"""
const S = (o) => { const x = m.statusOf(o); return [x.text, x.level, x.frozen, x.stale, x.asking, x.running]; };
const Q = [{qid: 'Q1', question: '选哪个？'}];
const frozen = {status: 'running', tracking: false, current: '第 2 轮'};
console.log(JSON.stringify({
  st: [
    S(frozen),
    S({status: 'running', tracking: false, stale: true}),          // 不再跟踪优先于失联
    S({status: 'done', outcome: 'succeeded', tracking: false}),    // 已结束的照常显示结束状态
    S({status: 'waiting_answer', stale: true, pending_questions: Q}),   // 失联：不算等回答
    S({status: 'running', pending_questions: Q}),                   // 有待答提问 = 等回答，不算在跑
    S({status: 'waiting_answer'}),
    S({status: 'waiting_job'}), S({status: 'starting'}), S({status: 'running', tracking: true}),
    S({status: 'done', outcome: 'succeeded', pending_questions: Q}),   // 已结束：残留的提问不算等回答
  ],
  counts: m.codexCounts([frozen, {status: 'running'}, {status: 'running', pending_questions: Q}, {status: 'running', stale: true}]),
  tray: m.trayModel([frozen, {status: 'running'}]).text,
  comp: m.composerState({sum: {...frozen, can_ctl: true}, text: 'x'}),
  live: m.liveActivity(frozen, []),
  asks: m.pendingAsks([
    {key: 'k1', summary: {status: 'waiting_answer', pending_questions: Q}},
    {key: 'k2', summary: {status: 'waiting_answer', stale: true, pending_questions: Q}},
    {key: 'k3', summary: {status: 'waiting_answer', tracking: false, pending_questions: Q}},
  ]).map((a) => a.key),
}));
""")
        self.assertEqual(out["st"], [
            ["不再跟踪（数据已冻结）", "idle", True, False, False, False],
            ["不再跟踪（数据已冻结）", "idle", True, False, False, False],
            ["已完成", "ok", False, False, False, False],
            ["可能失联", "err", False, True, False, False],
            ["在干活", "ask", False, False, True, False],
            ["等回答", "ask", False, False, True, False],
            ["等作业", "run", False, False, False, True],
            ["启动中", "run", False, False, False, True],
            ["在干活", "run", False, False, False, True],
            ["已完成", "ok", False, False, False, False],
        ])
        self.assertEqual(out["counts"], {"running": 1, "waiting": 1, "approving": 0, "approvals": 0, "failed": 0, "lost": 1, "frozen": 1, "done": 0, "total": 4})
        self.assertEqual(out["tray"], "Codex · 1 个在跑 · 1 个不再跟踪")
        self.assertEqual([out["comp"]["action"], out["comp"]["inputDisabled"]], [None, True])
        self.assertIn("不再跟踪", out["comp"]["note"])
        self.assertNotIn("失联", out["comp"]["note"])
        self.assertTrue(out["live"].startswith("数据已冻结"))
        self.assertEqual(out["asks"], ["k1"])

    def test_meta_null_clears_sidebar_mark(self):
        out = run_js(r"""
// render.js 合并 meta 用展开写法：后端没有任务时发 codex: null，要能盖掉旧计数
let meta = {cwd: '/w', codex: {running: 1, waiting: 1}};
const before = m.sessionCodexCounts(new Map(), meta);
meta = {...meta, ...{status: 'idle', codex: null}};
const after = m.sessionCodexCounts(new Map(), meta);
const kept = m.sessionCodexCounts(new Map(), {...{codex: {running: 2, waiting: 0}}, ...{status: 'x'}});   // 不带 codex 键：保留
const local = new Map([['abcdef123456', {key: 'abcdef123456', summary: {status: 'running'}}]]);
const noSum = new Map([['abcdef123456', {key: 'abcdef123456', summary: null}]]);
console.log(JSON.stringify({before, after, kept, local: m.sessionCodexCounts(local, {codex: null}),
  noSum: m.sessionCodexCounts(noSum, {codex: null}), none: m.sessionCodexCounts(null, null)}));
""")
        self.assertEqual(out["before"], {"running": 1, "waiting": 1})
        self.assertIsNone(out["after"])
        self.assertEqual(out["kept"], {"running": 2, "waiting": 0})
        self.assertEqual([out["local"]["running"], out["local"]["waiting"]], [1, 0])
        self.assertIsNone(out["noSum"])
        self.assertIsNone(out["none"])
        url = (ROOT / "static" / "sessrow.js").as_uri()
        r = subprocess.run(["node", "--input-type=module", "-e", "const m = await import(%s); console.log(JSON.stringify(m.codexMark(null)));" % json.dumps(url)],
                           capture_output=True, text=True, timeout=30)
        self.assertEqual(r.stdout.strip(), "null")

    def test_replay_gap_and_tail_only_first_batch(self):
        out = run_js(r"""
const K = 'abcdef123456';
const E = (a, b) => Array.from({length: b - a + 1}, (_, i) => ({seq: a + i}));   // seq = 下标 + 1
const store = new Map();
// reset / 首次加载：后端只推最后 50 条（start = total − 50），前面的要 GET
const r0 = m.applyCodexEvent(store, {type: 'codex', key: K, gen: 1, reset: true, summary: {status: 'running', total: 120, base: 0}, entries: E(71, 120), start: 70});
const t = store.get(K);
const s0 = [r0.reset, r0.gap, t.base, t.entries.length, m.taskComplete(t), m.detailStart(t)];
// 实时：接着推第 120 条（seq 121）
const r1 = m.applyCodexEvent(store, {type: 'codex', key: K, gen: 1, summary: {status: 'running', total: 121, base: 0}, entries: E(121, 121), start: 120});
const s1 = [r1.gap, t.base, t.entries.length];
// SSE 断线重连：回放只带摘要（entries=[]、start=total），后端已有 125 条 → 缺口；本地记录保留（托盘 / 任务卡的实时动态还能用）
const r2 = m.applyCodexEvent(store, {type: 'codex', key: K, gen: 1, summary: {status: 'waiting_answer', total: 125, base: 0}, entries: [], start: 125});
const s2 = [r2.gap, r2.reset, t.gap, t.entries.length, m.taskComplete(t)];
// 只带摘要、没 start 字段：按 summary.total 判断
const r2b = m.applyCodexEvent(store, {type: 'codex', key: K, gen: 1, summary: {status: 'waiting_answer', total: 125, base: 0}, entries: []});
// GET 进行中又推来一条（跳号：本地只到 121）→ 本地从 125 起重来
m.applyCodexEvent(store, {type: 'codex', key: K, gen: 1, summary: {status: 'running', total: 126, base: 0}, entries: E(126, 126), start: 125});
// GET 分页（load 把多页拼好后一次合并）：0–124；本地 125 接在后面，不丢不重
m.setCodexDetail(t, {start: 0, entries: E(1, 125)}, 1);
const seqs = t.entries.map((e) => e.seq);
const s3 = [t.gap, t.loaded, t.base, seqs.length, new Set(seqs).size, seqs[0], seqs.at(-1), m.taskComplete(t)];
// 同一总数的摘要回放：不是缺口
const r4 = m.applyCodexEvent(store, {type: 'codex', key: K, gen: 1, summary: {status: 'running', total: 126, base: 0}, entries: [], start: 126});
// 没加载过、本地也没记录的任务：只记摘要，不算缺口（打开面板时本来就要 GET）
const fresh = new Map();
m.applyCodexEvent(fresh, {type: 'codex', key: 'fedcba654321', gen: 1, summary: {status: 'running', total: 40}, entries: []});
const r5 = m.applyCodexEvent(fresh, {type: 'codex', key: 'fedcba654321', gen: 1, summary: {status: 'running', total: 41}, entries: [], start: 41});
// seq 兜底：本地尾部与 GET 结果下标对不齐时按 seq 去重
const u = {summary: {total: 7}, entries: [{seq: 5}, {seq: 6}, {seq: 7}], base: 5, gap: false, loaded: false, gen: 1};
m.setCodexDetail(u, {start: 0, entries: E(1, 6)}, 1);
// 后端缓存丢了头（base = 30）：本地从 30 起就算完整
const h = {summary: {total: 40, base: 30}, entries: E(31, 40), base: 30, gap: false, loaded: false};
const h2 = {summary: {total: 40, base: 20}, entries: E(31, 40), base: 30, gap: false, loaded: false};
console.log(JSON.stringify({s0, s1, s2, r2b: r2b.gap, s3, r4: r4.gap, r5: r5.gap, u: u.entries.map((e) => e.seq),
  head: [m.taskComplete(h), m.taskComplete(h2), m.detailStart(h2), m.detailStart(null)]}));
""")
        self.assertEqual(out["s0"], [True, False, 70, 50, False, 0])
        self.assertEqual(out["s1"], [False, 70, 51])
        self.assertEqual(out["s2"], [True, False, True, 51, False])
        self.assertTrue(out["r2b"])
        self.assertEqual(out["s3"], [False, True, 0, 126, 126, 1, 126, True])
        self.assertFalse(out["r4"])
        self.assertFalse(out["r5"])
        self.assertEqual(out["u"], [1, 2, 3, 4, 5, 6, 7])
        self.assertEqual(out["head"], [True, False, 20, 0])

    def test_deliver_matches_control_files(self):
        out = run_js(r"""
const R = (seq, actor, kind, text, extra) => ({seq, actor, kind, round: 1, text, t: 2000 + seq, extra});
const base = [
  R(1, 'driver', 'turn_start', '[驱动] 第 1 轮', {why: '首轮'}),
  R(2, 'commander', 'steer', '先跑测试', {by: '用户', file: 'steer-001.md'}),
  R(3, 'commander', 'steer', '再看 README', {by: '用户', file: 'steer-002.md'}),
  R(4, 'commander', 'queue', '最后整理', {by: '用户', file: 'queue-003.md'}),
];
const tl = new m.CodexTimeline();
tl.push(base);
const bubbles = () => tl.rounds.at(-1).rows.filter((r) => r.type === 'bubble').map((b) => [b.rec.seq, b.pending]);
tl.push([R(5, 'driver', 'deliver', '已送达', {via: 'turn/steer', what: 'steer', files: ['/w/run/control/steer-002.md']})]);
const a = bubbles();
tl.push([R(6, 'driver', 'deliver', '已送达', {what: 'queue', files: ['queue-003.md', 'steer-001.md']})]);
const b = bubbles();
// 没有 files 字段：按先后顺序（优先同一种）
const tl2 = new m.CodexTimeline();
tl2.push(base);
tl2.push([R(5, 'driver', 'deliver', '已送达', {what: 'steer'})]);
const c = tl2.rounds.at(-1).rows.filter((r) => r.type === 'bubble').map((x) => [x.rec.seq, x.pending]);
// files 里的文件对不上任何气泡：一条都不标
const tl3 = new m.CodexTimeline();
tl3.push(base);
tl3.push([R(5, 'driver', 'deliver', '已送达', {files: ['steer-999.md']})]);
const d = tl3.rounds.at(-1).rows.filter((r) => r.type === 'bubble').map((x) => x.pending);
console.log(JSON.stringify({a, b, c, d, clear: [m.clearAfterSend('  先跑测试\n', '先跑测试'), m.clearAfterSend('先跑测试，还有', '先跑测试'), m.clearAfterSend('', '')]}));
""")
        self.assertEqual(out["a"], [[2, True], [3, False], [4, True]])
        self.assertEqual(out["b"], [[2, False], [3, False], [4, False]])
        self.assertEqual(out["c"], [[2, False], [3, True], [4, True]])
        self.assertEqual(out["d"], [True, True, True])
        self.assertEqual(out["clear"], [True, False, True])

    def test_real_codexd_feed_delivery(self):
        """fixtures/codex/ccr_link：真 codexd（§17.7 改动后）写的 feed——指挥者 / 用户的插话、用户排队都按 extra.files 标「已送达」。"""
        recs = [json.loads(x) for x in (ROOT / "fixtures" / "codex" / "ccr_link" / "feed.jsonl").read_text(encoding="utf-8").splitlines() if x.strip()]
        out = run_js("const RECS = %s;\n" % json.dumps(recs, ensure_ascii=False) + r"""
const tl = new m.CodexTimeline();
tl.push(RECS);
const b = tl.rounds.flatMap((r) => r.rows.filter((x) => x.type === 'bubble'))
  .map((x) => [x.action, x.by, x.pending, x.deliveredAt != null, m.byLabel(x.by).mine]);
console.log(JSON.stringify({b, pend: tl.pendingMsgs.length, rounds: tl.rounds.filter((r) => r.n > 0).map((r) => [r.n, r.status, r.model])}));
""")
        self.assertEqual(out["b"], [["start", "Opus", False, False, False], ["steer", "Opus", False, True, False],
                                    ["steer", "用户", False, True, True], ["queue", "用户", False, True, True]])
        self.assertEqual(out["pend"], 0)
        self.assertEqual(out["rounds"], [[1, "completed", "fake-model"], [2, "completed", "fake-model"]])


if __name__ == "__main__":
    unittest.main()


# ============================================================================ 通用版 codexd：审批（SPEC §17.8）
APPROVAL = {"aid": "A1", "method": "item/commandExecution/requestApproval", "text": "请求执行命令：pip install hypothesis",
            "command": "/usr/bin/bash -lc 'python3 -m pip install --user hypothesis'", "cwd": "/w", "reason": "要联网",
            "changes": [], "diff": None, "permissions": None, "message": None,
            "decisions": ["accept", "acceptForSession", "decline", "cancel"], "thread_id": "th", "from_subagent": None,
            "asked_at": 1020.0}


@unittest.skipUnless(shutil.which("node"), "需要 node")
class TestApprovals(unittest.TestCase):
    def test_status_counts_tray_live(self):
        out = run_js(r"""
const A = %s;
const S = (o) => { const x = m.statusOf(o); return [x.text, x.level, x.asking, x.approving, x.approvals, x.running, x.active]; };
const wa = {status: 'waiting_approval', pending_approvals: [A]};
console.log(JSON.stringify({
  st: [S(wa), S({status: 'running', pending_approvals: [A]}), S({status: 'waiting_approval'}),
       S({status: 'waiting_approval', stale: true, pending_approvals: [A]}), S({status: 'done', pending_approvals: [A]}),
       S({status: 'waiting_approval', tracking: false, pending_approvals: [A]})],
  counts: m.codexCounts([wa, {status: 'running', pending_questions: [{qid: 'Q1'}]}, {status: 'running'}]),
  tray: m.trayModel([wa, {status: 'running', pending_questions: [{qid: 'Q1'}]}, {status: 'running'}]).text,
  live: m.liveActivity(wa, []),
  sorted: m.sortTasks([{key: 'b', summary: {status: 'running', pending_questions: [{qid: 'Q1'}], updated_at: 9}},
                       {key: 'c', summary: {status: 'running', updated_at: 10}}, {key: 'a', summary: {...wa, updated_at: 1}}]).map((t) => t.key),
  comp: m.composerState({sum: {...wa, can_ctl: true}, text: 'x'}).action,
}));
""" % json.dumps(APPROVAL))
        self.assertEqual(out["st"], [
            ["等你审批", "ask", True, True, 1, False, True],
            ["等你审批", "ask", True, True, 1, False, True],
            ["等你审批", "ask", True, True, 0, False, True],
            ["可能失联", "err", False, False, 0, False, True],
            ["已完成", "ok", False, False, 0, False, False],
            ["不再跟踪（数据已冻结）", "idle", False, False, 0, False, True],
        ])
        self.assertEqual({k: out["counts"][k] for k in ("running", "waiting", "approving", "approvals")},
                         {"running": 1, "waiting": 2, "approving": 1, "approvals": 1})
        self.assertEqual(out["tray"], "Codex · 1 个等你审批 · 1 个等你回答 · 1 个在跑")
        self.assertEqual(out["live"], "等你批准：执行 python3 -m pip install --user hypothesis")
        self.assertEqual(out["sorted"], ["a", "b", "c"])
        self.assertEqual(out["comp"], "steer")   # 等审批时照样能插话（Codex 的事，按钮是用户点的）

    def test_cards_buttons_and_lines(self):
        out = run_js(r"""
const A = %s;
const sum = {status: 'waiting_approval', pending_approvals: [A, {aid: 'A2', method: 'item/fileChange/requestApproval',
  changes: [{path: '/w/a.py', kind: 'update'}, {path: '/w/b.py', kind: 'add'}, {path: '/w/c.py'}, {path: '/w/d.py'}], diff: '@@ -1 +1 @@\n-a\n+b\n',
  decisions: ['accept', 'decline', 'accept', 'approveWeird'], asked_at: 1000},
  {aid: 'A3', method: 'item/permissions/requestApproval', permissions: {network: true}, decisions: ['accept']},
  {aid: 'A4', method: 'mcpServer/elicitation/request', message: '允许读取\n日历？', decisions: []}, {nope: 1}, null]};
const ps = m.pendingApprovals(sum);
console.log(JSON.stringify({
  aids: ps.map((a) => a.aid), kinds: ps.map((a) => m.approvalKind(a)), lines: ps.map((a) => m.approvalLine(a)),
  titles: ps.map((a) => m.APPROVAL_TITLE[m.approvalKind(a)]),
  btns: ps.map((a) => m.approvalButtons(a).map((b) => [b.decision, b.label, b.tone])),
  perm: m.permText(ps[2].permissions), permStr: m.permText('网络'), permNone: m.permText(null),
  asks: m.pendingApprovalAsks([{key: 'k1', summary: sum}, {key: 'k2', summary: {status: 'done', pending_approvals: [A]}},
    {key: 'k3', summary: {status: 'running', stale: true, pending_approvals: [A]}}]).map((x) => [x.key, x.a.aid]),
  pend: [m.isPendingA(sum, 'A1'), m.isPendingA(sum, 'A9')],
  dec: [['accept', '用户'], ['acceptForSession', '用户'], ['decline', '用户'], ['cancel', '用户'], ['expired', '驱动'],
        ['accept', 'Opus'], ['weird', '用户']].map(([d, by]) => m.decisionText({extra: {aid: 'A1', decision: d, by}})),
  src: [m.questionSource({extra: {source: 'requestUserInput'}}), m.questionSource({extra: {}})],
}));
""" % json.dumps(APPROVAL))
        self.assertEqual(out["aids"], ["A1", "A2", "A3", "A4"])
        self.assertEqual(out["kinds"], ["cmd", "file", "perm", "mcp"])
        self.assertEqual(out["lines"], ["执行 python3 -m pip install --user hypothesis", "改动 a.py、b.py、c.py 等 4 个文件",
                                        "权限 {\"network\":true}", "允许读取 日历？"])
        self.assertEqual(out["titles"], ["要执行命令", "要改文件", "要更多权限", "MCP 工具在问"])
        self.assertEqual(out["btns"], [
            [["accept", "批准", "primary"], ["acceptForSession", "本会话都批准", "ghost"], ["decline", "拒绝", "danger"],
             ["cancel", "拒绝并打断本轮", "danger"]],
            [["accept", "批准", "primary"], ["decline", "拒绝", "danger"], ["approveWeird", "approveWeird", "ghost"]],
            [["accept", "批准", "primary"]],   # 只有一个选项也只是一个按钮：要用户点，不会自动批准
            []])
        self.assertIn('"network": true', out["perm"])
        self.assertEqual((out["permStr"], out["permNone"]), ("网络", ""))
        self.assertEqual(out["asks"], [["k1", "A3"], ["k1", "A4"], ["k1", "A2"], ["k1", "A1"]])   # 按请求时间；已结束 / 失联的不钉
        self.assertEqual(out["pend"], [True, False])
        self.assertEqual([d["text"] for d in out["dec"]], ["你批准了", "你批准了（本会话都批准）", "你拒绝了", "你拒绝并打断了本轮", "已失效",
                                                           "Claude（Opus）批准了", "你选择了「weird」"])
        self.assertEqual(out["src"], ["Codex 提问", None])

    def test_timeline(self):
        out = run_js(r"""
const tl = new m.CodexTimeline();
const R = (seq, kind, extra, actor) => ({seq, kind, actor: actor || 'codex', round: 1, text: kind === 'approval' ? '请求执行命令' : '', t: 1000 + seq, extra});
tl.push([{seq: 1, kind: 'turn_start', actor: 'driver', round: 1, text: 'go', t: 1000, extra: {}},
         R(2, 'approval', {aid: 'A1', command: 'ls'}),
         R(3, 'approval_decision', {aid: 'A2', decision: 'decline', by: '用户'}, 'commander'),   // 决定先于请求到达
         R(4, 'approval', {aid: 'A2', command: 'rm x'})]);
const r = tl.rounds[0];
const a = () => r.rows.filter((x) => x.type === 'approval').map((x) => [x.aid, x.rec.extra.command, x.decision ? x.decision.extra.decision : null]);
const before = a();
tl.push([R(5, 'approval', {aid: 'A1', command: 'ls -la'}), R(6, 'approval_decision', {aid: 'A1', decision: 'accept', by: '用户'}, 'commander'),
         {seq: 7, kind: 'turn_end', actor: 'codex', round: 1, t: 1010, extra: {status: 'completed'}}]);
const vis = m.visibleRows(r, false).map((v) => v.fold ? 'fold' : v.row.type);
console.log(JSON.stringify({before, after: a(), vis}));
""")
        self.assertEqual(out["before"], [["A1", "ls", None], ["A2", "rm x", "decline"]])
        self.assertEqual(out["after"], [["A1", "ls -la", "accept"], ["A2", "rm x", "decline"]])
        self.assertEqual(out["vis"], ["approval", "approval"])   # 整轮折叠后审批仍露在外面

    def test_real_generic_codexd_feed(self):
        """fixtures/codex/generic_link：真的通用版 codexd 写的 feed（tools/gen_codex_generic_fixture.py）——审批卡 / 时间线文案、
        两种 actor 的决定（用户批准 = commander、失效 = driver）、requestUserInput 提问的标签、默认 --by Claude、插话 / 排队「已送达」。"""
        recs = [json.loads(x) for x in (ROOT / "fixtures" / "codex" / "generic_link" / "feed.jsonl").read_text(encoding="utf-8").splitlines() if x.strip()]
        snaps = {x["name"]: x for x in json.loads((ROOT / "fixtures" / "codex" / "generic_link" / "snapshots.json").read_text(encoding="utf-8"))}
        out = run_js("const RECS = %s;\n" % json.dumps(recs, ensure_ascii=False) + r"""
const tl = new m.CodexTimeline();
tl.push(RECS);
const rows = tl.rounds.flatMap((r) => r.rows);
// 审批行：与 codex.js 的 aRowEl 一样把记录整理成待批项，再取标题 / 一行内容 / 按钮 / 决定文案
const appr = rows.filter((x) => x.type === 'approval').map((x) => {
  const [a] = m.pendingApprovals({pending_approvals: [Object.assign({aid: x.aid}, x.rec.extra || {}, {text: x.rec.text, asked_at: x.rec.t})]});
  return [x.aid, m.APPROVAL_TITLE[m.approvalKind(a)], m.approvalLine(a), m.approvalButtons(a).map((b) => b.label),
          x.decision ? m.decisionText(x.decision).text : null, x.decision ? x.decision.actor : null];
});
const qs = rows.filter((x) => x.type === 'question').map((x) => [x.qid, m.questionSource(x.rec), x.answer ? m.byLabel(x.answer.extra.by).who : null]);
const b = rows.filter((x) => x.type === 'bubble').map((x) => [x.action, m.byLabel(x.by).who, x.pending, x.deliveredAt != null]);
console.log(JSON.stringify({appr, qs, b, pend: tl.pendingMsgs.length,
  rounds: tl.rounds.filter((r) => r.n > 0).map((r) => [r.n, r.status])}));
""")
        self.assertEqual(out["appr"], [
            ["A1", "要执行命令", "执行 python3 -m pytest -q", ["批准", "本会话都批准", "拒绝", "拒绝并打断本轮"], "你批准了", "commander"],
            ["A2", "要改文件", "改动 durfmt.py", ["批准", "本会话都批准", "拒绝", "拒绝并打断本轮"], "已失效", "driver"],
        ])
        self.assertEqual(out["qs"], [["Q1", "Codex 提问", "你"], ["Q2", None, "Claude"]])
        self.assertEqual(out["b"], [["start", "Claude", False, False], ["interrupt", "你", False, False],
                                    ["queue", "你", False, True], ["steer", "你", False, True]])
        self.assertEqual(out["pend"], 0)
        self.assertEqual(out["rounds"], [[1, "interrupted"], [2, "completed"]])
        # 快照时刻的摘要形状（后端给的 pending_approvals / pending_questions）喂给前端：状态 / 计数 / 托盘 / 钉卡
        a1 = snaps["A1_pending"]
        sumA = {"status": a1["state"]["status"], "can_ctl": True, "pending_approvals": [{
            "aid": "A1", "method": "item/commandExecution/requestApproval", "command": "/bin/bash -lc 'python3 -m pytest -q'",
            "cwd": "/home/user/codexd_demo/wd", "decisions": ["accept", "acceptForSession", "decline", "cancel"], "asked_at": 1}]}
        q1 = snaps["Q1_pending"]
        sumQ = {"status": q1["state"]["status"], "pending_questions": [{"qid": "Q1", "question": "时长默认用什么单位输出？", "source": "requestUserInput"}]}
        out = run_js("const A = %s, Q = %s;\n" % (json.dumps(sumA, ensure_ascii=False), json.dumps(sumQ, ensure_ascii=False)) + r"""
const st = (x) => { const s = m.statusOf(x); return [s.text, s.running, s.approving]; };
console.log(JSON.stringify({a: st(A), q: st(Q), counts: m.codexCounts([A, Q]), tray: m.trayModel([A, Q]).text,
  live: m.liveActivity(A, []), src: m.questionSource(m.pendingQuestions(Q)[0])}));
""")
        self.assertEqual(out["a"], ["等你审批", False, True])
        self.assertEqual(out["q"], ["等回答", False, False])
        self.assertEqual({k: out["counts"][k] for k in ("running", "waiting", "approvals")}, {"running": 0, "waiting": 2, "approvals": 1})
        self.assertEqual(out["tray"], "Codex · 1 个等你审批 · 1 个等你回答")
        self.assertEqual(out["live"], "等你批准：执行 python3 -m pytest -q")
        self.assertEqual(out["src"], "Codex 提问")

    def test_auto_review_rows(self):
        """Codex 自动审查（§17.8）：started → completed 合成同一行；批准 = ok、拒绝 = err（一轮结束后仍露出来）、
        文案「Codex 自动审查已批准：…」、可展开的细节；不算待处理（状态 / 计数 / 托盘都不变）。"""
        recs = [
            {"seq": 1, "actor": "driver", "kind": "turn_start", "round": 1, "text": "第 1 轮", "t": 100.0, "extra": {}},
            {"seq": 2, "actor": "codex", "kind": "auto_review", "round": 1, "text": "自动审查中：运行 python3 -m pip install hypothesis", "t": 101.0,
             "extra": {"status": "inProgress", "command": "/bin/zsh -lc 'python3 -m pip install hypothesis'", "cwd": "/w", "review_id": "r1", "item_id": "i1", "thread_id": "th"}},
            {"seq": 3, "actor": "codex", "kind": "auto_review", "round": 1, "text": "自动审查已批准：运行 python3 -m pip install hypothesis", "t": 102.0,
             "extra": {"status": "approved", "command": "/bin/zsh -lc 'python3 -m pip install hypothesis'", "cwd": "/w", "rationale": "只装测试依赖",
                       "risk": "low", "review_id": "r1", "item_id": "i1", "thread_id": "th"}},
            {"seq": 4, "actor": "codex", "kind": "auto_review", "round": 1, "text": "自动审查已拒绝：写入 a.py、b.py", "t": 103.0,
             "extra": {"status": "denied", "changes": [{"path": "/w/a.py", "kind": "update"}, {"path": "/w/b.py"}], "rationale": "超出任务范围",
                       "risk": "high", "review_id": "r2", "thread_id": "th"}},
            {"seq": 5, "actor": "codex", "kind": "auto_review", "round": 1, "text": "", "t": 104.0,
             "extra": {"status": "timedOut", "command": "rm -rf build", "thread_id": "th"}},
            {"seq": 6, "actor": "codex", "kind": "turn_end", "round": 1, "text": "", "t": 110.0, "extra": {"status": "completed", "duration_ms": 10000}},
        ]
        out = run_js("const RECS = %s;\n" % json.dumps(recs, ensure_ascii=False) + r"""
const tl = new m.CodexTimeline();
tl.push(RECS);
const r1 = tl.rounds.find((r) => r.n === 1);
const rows = r1.rows.filter((x) => x.type === 'review');
const info = rows.map((x) => { const v = m.reviewInfo(x.rec); return [v.text, v.tone, v.details.map((d) => d.label + '=' + d.value)]; });
const vis = m.visibleRows(r1, false).map((x) => x.fold ? 'fold:' + x.text : x.row.type + ':' + m.reviewInfo(x.row.rec).tone);
const sum = {status: 'running', pending_approvals: [], pending_questions: []};
console.log(JSON.stringify({n: rows.length, info, vis, st: m.statusOf(sum).text, counts: m.codexCounts([sum]), live: m.liveActivity(sum, RECS.slice(0, 4))}));
""")
        self.assertEqual(out["n"], 3)
        self.assertEqual(out["info"][0], ["Codex 自动审查已批准：运行 python3 -m pip install hypothesis", "ok",
                                          ["理由=只装测试依赖", "风险=低（low）", "命令=/bin/zsh -lc 'python3 -m pip install hypothesis'", "目录=/w"]])
        self.assertEqual(out["info"][1], ["Codex 自动审查已拒绝：写入 a.py、b.py", "err",
                                          ["理由=超出任务范围", "风险=高（high）", "文件=/w/a.py（update）\n/w/b.py"]])
        self.assertEqual(out["info"][2], ["Codex 自动审查超时：运行 rm -rf build", "warn", ["命令=rm -rf build"]])
        # 一轮结束：批准 / 超时的跟工作过程一起折叠（折叠行写次数），被拒绝的仍露出来
        self.assertEqual(out["vis"], ["fold:工作了 10s · 自动审查 2 次", "review:err"])
        self.assertEqual(out["st"], "在干活")
        self.assertEqual(out["counts"]["approvals"], 0)
        self.assertEqual(out["live"], "在干活")

    def test_policy_chip(self):
        """面板头部 chip 只看实际生效值 effective_*（§17.8）；显式指定值只进 tooltip；原版 codexd（都没有）→ 不显示。"""
        out = run_js(r"""
const P = (o) => m.policyChip(o);
console.log(JSON.stringify([
  P({effective_sandbox: 'workspaceWrite', effective_approval_policy: 'on-request', effective_approvals_reviewer: 'auto_review', effective_network_access: false}),
  P({effective_sandbox: 'readOnly', effective_approval_policy: 'untrusted', effective_approvals_reviewer: 'user', sandbox: 'read-only'}),
  P({effective_sandbox: 'dangerFullAccess', effective_approval_policy: 'never'}),
  P({effective_approval_policy: 'granular'}),
  P({effective_sandbox: 'somethingNew'}),
  P({sandbox: 'read-only', approval_policy: 'on-request', approvals_reviewer: 'user'}),
  P({effective_sandbox: null, effective_approval_policy: null, effective_approvals_reviewer: null}),
  P({}), P(null),
]));
""")
        self.assertEqual(out[0], {"text": "工作区可写 · 需要时请求 · 自动审查",
                                  "title": "实际生效（Codex 返回）\n沙箱：workspaceWrite\n审批策略：on-request\n审批者：auto_review\n联网：不允许\n"
                                           "启动时没有指定，沿用你的 Codex 配置"})
        self.assertEqual(out[1]["text"], "只读 · 不信任时请求 · 你审批")
        self.assertTrue(out[1]["title"].endswith("启动时指定：沙箱 read-only（其余沿用你的 Codex 配置）"))
        self.assertEqual(out[2]["text"], "完全访问 · 从不请求")
        self.assertEqual(out[3]["text"], "细粒度")
        self.assertEqual(out[4]["text"], "somethingNew")
        self.assertEqual(out[5:], [None, None, None, None])   # 只有指定值（还没开会话）/ 原版 → 不显示

    def test_setup_view_and_steps(self):
        out = run_js(r"""
const V = (r) => m.setupView(r);
console.log(JSON.stringify({
  v: [V({codexd: {kind: 'generic', version: '0.3.1'}, cli: {found: true, version: 'codex-cli 0.171.0'}}),
      V({codexd: {kind: 'generic', version: null, broken: true}, cli: {found: false}}),
      V({codexd: {kind: 'original'}, cli: {found: null, error: '查询超时（10 秒）'}}),
      V({codexd: {kind: 'none'}}), V(null)],
  steps: m.INSTALL_STEPS.map((s) => s.cmd),
}));
""")
        v = out["v"]
        self.assertEqual(v[0], {"codexd": {"text": "通用版 0.3.1", "tone": "ok"}, "cli": {"text": "codex-cli 0.171.0", "tone": "ok"}})
        self.assertTrue(v[1]["codexd"]["text"].startswith("通用版 （版本未知）：") and v[1]["codexd"]["tone"] == "warn")
        self.assertIn("没找到 codex", v[1]["cli"]["text"])
        self.assertEqual(v[2]["codexd"], {"text": "原版（~/slurm_jobs/codexd）", "tone": "ok"})
        self.assertEqual(v[2]["cli"], {"text": "查询失败：查询超时（10 秒）", "tone": "warn"})
        self.assertEqual(v[3]["codexd"], {"text": "未安装", "tone": "warn"})
        self.assertEqual(v[4]["codexd"]["text"], "查询失败")
        self.assertEqual(out["steps"], ["/plugin marketplace add Find-Yit/CC-Remote-Chat",
                                        "/plugin install codex-commander@cc-remote-chat", "/codex-commander:setup"])

    def test_sidebar_badge_and_notification(self):
        sr = (ROOT / "static" / "sessrow.js").as_uri()
        sn = (ROOT / "static" / "sysnotify.js").as_uri()
        js = r"""
const r = await import(%s);
const n = await import(%s);
const meta = (o) => ({sid: 's1', state: 'busy', display_title: 'T', ...o});
const track = new Map();
n.seedTrack(track, meta({attn_at: 10}));
const cx = {running: 0, waiting: 1, approvals: 1, attn: {kind: 'approval', task_id: 'durfmt', text: '执行 pip install hypothesis'}};
const ev1 = n.detectEvents(track, meta({attn_at: 20, attn_kind: 'codex', codex: cx}), 25);
const ev2 = n.detectEvents(track, meta({attn_at: 30, attn_kind: 'codex', codex: {running: 1, waiting: 0, approvals: 0, attn: null}}), 35);
const ev3 = n.detectEvents(track, meta({attn_at: 40, attn_kind: 'claude', codex: cx}), 45);   // claude 引起的仍看 state
console.log(JSON.stringify({
  marks: [r.codexMark({running: 1, waiting: 1, approvals: 1}), r.codexMark({running: 0, waiting: 2, approvals: 0})].map((x) => [x.kind, x.text]),
  needs: [r.needsYou({meta: {state: 'idle'}, codex: {waiting: 1, approvals: 1}}), r.needsYou({meta: {state: 'idle', codex: {waiting: 1}}}),
          r.needsYou({meta: {state: 'idle'}, codex: {running: 3, waiting: 0}}), r.needsYou({meta: {state: 'exited'}, codex: {waiting: 1}}),
          r.needsYou({meta: {state: 'idle', codex: {waiting: 1}}, codex: null})],
  badge: r.badgeCount([{meta: {state: 'idle'}, codex: {waiting: 1}}, {meta: {state: 'idle'}}, {meta: {state: 'waiting'}, codex: {waiting: 1}}]),
  ev: [ev1.length, ev2.length, ev3.length],
  body: [n.notifyBody('attention', null, meta({attn_kind: 'codex', codex: cx})),
         n.notifyBody('attention', null, meta({attn_kind: 'codex', codex: {waiting: 1, attn: {kind: 'question', task_id: 't', text: '选哪个？'}}})),
         n.notifyBody('attention', {kind: 'permission', tool: 'Bash command'}, meta({attn_kind: 'claude'}))],
}));
""" % (json.dumps(sr), json.dumps(sn))
        res = subprocess.run(["node", "--input-type=module", "-e", js], capture_output=True, text=True, timeout=30)
        self.assertEqual(res.returncode, 0, res.stderr)
        out = json.loads(res.stdout.strip().splitlines()[-1])
        self.assertEqual(out["marks"], [["ask", "Codex 等你审批"], ["ask", "Codex 在问"]])
        self.assertEqual(out["needs"], [True, True, False, True, False])
        self.assertEqual(out["badge"], 2)
        self.assertEqual(out["ev"], [1, 0, 0])   # Codex 引起的：此刻 Codex 仍在等你才通知；claude 引起的看 state（busy 不通知）
        self.assertEqual(out["body"], ["Codex 等你审批（durfmt）：执行 pip install hypothesis", "Codex 在问（t）：选哪个？",
                                       "需要审批：Bash"])
