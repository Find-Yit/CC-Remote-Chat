"""GPU 监控前端的纯函数（static/gpudata.js，用 node 跑；SPEC §16）：格式化、温度 / 功率颜色阈值、空闲文案、迷你曲线路径、
增量合并历史并裁到 10 分钟、Alert 去重与基线、限速原因中文名、系统通知 sid。DOM、颜色与交互在回放自测页第 14q 节。"""
import json
import pathlib
import shutil
import subprocess
import unittest

ROOT = pathlib.Path(__file__).resolve().parent.parent


def run_js(body, module="gpudata.js"):
    url = (ROOT / "static" / module).as_uri()
    js = "const m = await import(%s);\n%s" % (json.dumps(url), body)
    r = subprocess.run(["node", "--input-type=module", "-e", js], capture_output=True, text=True, timeout=30)
    if r.returncode != 0:
        raise AssertionError(r.stderr)
    return json.loads(r.stdout.strip().splitlines()[-1])


@unittest.skipUnless(shutil.which("node"), "需要 node")
class TestFormat(unittest.TestCase):
    def test_numbers(self):
        out = run_js(r"""
console.log(JSON.stringify({
  pct: [m.fmtPct(45), m.fmtPct(45.6), m.fmtPct(null), m.fmtPct(undefined), m.fmtPct(NaN), m.fmtPct('3')],
  temp: [m.fmtTemp(43), m.fmtTemp(null)],
  power: [m.fmtPower(257, 700), m.fmtPower(257.4, null), m.fmtPower(null, 700)],
  mem: [m.fmtMem(70461, 81559), m.fmtMem(4, 81559), m.fmtMem(null, 81559), m.fmtMem(2048, null), m.fmtMem(500, 0)],
  num: [m.fmtNum(1.234, 1), m.fmtNum(null), m.fmtNum(7.6)],
  ratio: [m.ratioPct(350, 700), m.ratioPct(800, 700), m.ratioPct(null, 700), m.ratioPct(1, 0)],
  clamp: [m.clampPct(-3), m.clampPct(140), m.clampPct(null)],
  model: [m.shortGpuName('NVIDIA H100 80GB HBM3'), m.shortGpuName(null)],
}));
""")
        self.assertEqual(out["pct"], ["45%", "46%", "—", "—", "—", "—"])
        self.assertEqual(out["temp"], ["43 °C", "—"])
        self.assertEqual(out["power"], ["257 / 700 W", "257 W", "—"])
        self.assertEqual(out["mem"], ["68.8 / 79.6 GB", "4 MB / 79.6 GB", "—", "2.0 GB", "500 MB"])
        self.assertEqual(out["num"], ["1.2", "—", "8"])
        self.assertEqual(out["ratio"], [50, 100, None, None])
        self.assertEqual(out["clamp"], [0, 100, None])
        self.assertEqual(out["model"], ["H100 80GB HBM3", ""])

    def test_proc_label(self):
        out = run_js(r"""
console.log(JSON.stringify([
  m.procLabel('/mnt/data/envs/x/bin/python3'), m.procLabel('VLLM::EngineCore'), m.procLabel('python'),
  m.procLabel('/usr/bin/python3 train.py --cfg conf/a/b.yaml'), m.procLabel('python train.py --cfg conf/a.yaml'),
  m.procLabel('./run.sh'), m.procLabel('/opt/app/'), m.procLabel('  /x/y  '), m.procLabel(''), m.procLabel(null), m.procLabel(42),
  m.procLabel('/'),
]));
""")
        self.assertEqual(out, ["python3", "VLLM::EngineCore", "python", "python3 train.py --cfg conf/a/b.yaml",
                               "python train.py --cfg conf/a.yaml", "run.sh", "app", "y", "?", "?", "?", "/"])

    def test_levels(self):
        out = run_js(r"""
console.log(JSON.stringify({
  temp: [47, 20, 19.9, 15, 10, 9.9, 0, -2, null].map((x) => m.tempLevel(x)),
  power: [[665, 700], [664, 700], [700, 700], [300, 700], [null, 700], [300, null]].map(([a, b]) => m.powerLevel(a, b)),
}));
""")
        self.assertEqual(out["temp"], ["ok", "ok", "warn", "warn", "warn", "crit", "crit", "crit", None])
        self.assertEqual(out["power"], ["warn", "ok", "warn", "ok", None, None])

    def test_idle(self):
        out = run_js(r"""
const now = 100000;
console.log(JSON.stringify({
  text: [null, now - 30, now - 60, now - 21 * 60 - 5, now - 60 * 60, now - 65 * 60, now - 125 * 60].map((t) => m.idleText(t, now)),
  min: [m.idleMinutes(now - 119, now), m.idleMinutes(null, now), m.idleMinutes(now + 5, now)],
  over: [
    m.isOverIdle({ idle_since: now - 20 * 60 }, now, 20), m.isOverIdle({ idle_since: now - 20 * 60 + 1 }, now, 20),
    m.isOverIdle({ idle_since: now - 99 * 60 }, now, 0), m.isOverIdle({ idle_since: null }, now, 20), m.isOverIdle(null, now, 20),
  ],
  valid: [5, 20, 240, '45', 4, 241, 0, 7.5, '', 'x', null].map((v) => m.validAlertMin(v)),
}));
""")
        self.assertEqual(out["text"], ["", "空闲不到 1 分钟", "空闲 1 分钟", "空闲 21 分钟", "空闲 1 小时", "空闲 1 小时 5 分钟", "空闲 2 小时 5 分钟"])
        self.assertEqual(out["min"], [1, None, 0])
        self.assertEqual(out["over"], [True, False, False, False, False])
        self.assertEqual(out["valid"], [True, True, True, True, False, False, False, False, False, False, False])

    def test_throttle(self):
        out = run_js(r"""
console.log(JSON.stringify([
  m.throttleChips(['sw_power_cap', 'idle', 'sw_thermal', 'sw_power_cap', 'weird_new', '', 5]),
  m.throttleChips(null),
  Object.keys(m.THROTTLE),
]));
""")
        chips, none, keys = out
        self.assertEqual([c["label"] for c in chips], ["功率封顶", "过热降频", "weird_new"])
        self.assertEqual([c["level"] for c in chips], ["warn", "crit", "info"])
        self.assertEqual(none, [])
        # 与 PLAN §1 的限速位一一对应
        self.assertEqual(keys, ["idle", "app_clock", "sw_power_cap", "hw_slowdown", "sync_boost", "sw_thermal", "hw_thermal", "hw_power_brake", "display_clock"])

    def test_job_and_state_text(self):
        out = run_js(r"""
const job = { jobid: '123456', name: 'train', nodes: 'node01', ngpus: 4, elapsed: '44:48', left: '3-23:15:12',
  gpus: [{ util: 100, tensor: 54, power_w: 695 }, { util: 0, tensor: 0, power_w: 72 }, { util: null, tensor: null, power_w: null }] };
console.log(JSON.stringify({
  head: [m.jobHeadText(job), m.jobHeadText({ jobid: '1' })],
  agg: m.jobAgg(job), aggText: m.jobAggText(job), aggEmpty: m.jobAggText({ gpus: [] }),
  st: [m.stateInfo({ state: 'running' }), m.stateInfo({ state: 'starting' }), m.stateInfo({ state: 'error', error: 'ssh 失败' }),
       m.stateInfo({ enabled: false, state: 'running' }), m.stateInfo({ state: 'off' })],
  jst: [m.jobStateText({ state: 'starting', gpus: [] }), m.jobStateText({ state: 'error', error: 'x' }), m.jobStateText({ state: 'running', gpus: [] }),
        m.jobStateText({ state: 'running', gpus: [{}] })],
  title: [m.buttonTitle({ alert_min: 20, idle: 2 }), m.buttonTitle({ alert_min: 20, idle: 0 }), m.buttonTitle({ alert_min: 0, idle: 0 }),
          m.buttonTitle({ alert_min: 20, idle: 0, state: 'error', error: '超时' })],
  badge: [m.badgeText({ idle: 0 }), m.badgeText({ idle: 3 }), m.badgeText({ idle: 120 }), m.badgeText(null)],
}));
""")
        self.assertEqual(out["head"], ["123456 · train · node01 · 4 卡 · 已运行 44:48 · 剩余 3-23:15:12", "1"])
        self.assertEqual(out["agg"], {"util": 50, "tensor": 27, "power": 767, "n": 3})
        self.assertEqual(out["aggText"], "平均利用率 50% · 平均张量核 27% · 总功率 767 W")
        self.assertEqual(out["aggEmpty"], "")
        self.assertEqual([s["level"] for s in out["st"]], ["ok", "busy", "err", "off", "off"])
        self.assertIn("ssh 失败", out["st"][2]["text"])
        self.assertIn("SSH 主机", out["st"][3]["text"])
        self.assertIn("srun 正在进入作业", out["jst"][0])
        self.assertIn("采样出错：x", out["jst"][1])
        self.assertEqual(out["jst"][2:], ["还没有采样数据", ""])
        self.assertEqual(out["title"][0], "服务器作业的 GPU 状态；2 张卡空闲超过 20 分钟")
        self.assertEqual(out["title"][1], "服务器作业的 GPU 状态；卡空闲超过 20 分钟会提醒")
        self.assertEqual(out["title"][2], "服务器作业的 GPU 状态（空闲提醒已关闭）")
        self.assertIn("出错：超时", out["title"][3])
        self.assertEqual(out["badge"], ["", "3", "99+", ""])


@unittest.skipUnless(shutil.which("node"), "需要 node")
class TestAlerts(unittest.TestCase):
    def test_text(self):
        out = run_js(r"""
console.log(JSON.stringify([
  m.alertText({ jobid: '123456', name: 'train', node: 'node01', gpus: [2], ngpus: 4, idle_min: 20 }),
  m.alertText({ jobid: '123456', name: 'train', gpus: [0, 1, 2, 3], ngpus: 4, idle_min: 20 }),
  m.alertText({ jobid: '123456', name: 'train', gpus: [1, 2], ngpus: 4, idle_min: 23.4 }),
  m.alertText({ jobid: '9', gpus: [0], ngpus: 1, idle_min: 20 }),
  m.alertText({ jobid: '9', gpus: [0], ngpus: 1 }),
  m.ALERT_TITLE,
]));
""")
        self.assertEqual(out[0], "作业 123456（train）：GPU 2 已空闲 20 分钟")
        self.assertEqual(out[1], "作业 123456（train）：4/4 张卡已空闲 20 分钟，训练可能已结束或卡住")
        self.assertEqual(out[2], "作业 123456（train）：GPU 1、2 已空闲 23 分钟（共 4 张）")
        self.assertEqual(out[3], "作业 9：GPU 0 已空闲 20 分钟")   # 单卡作业：写 GPU 编号，不写「1/1 张卡」
        self.assertEqual(out[4], "作业 9：GPU 0 已空闲")
        self.assertEqual(out[5], "GPU 空闲提醒")

    def test_pick_baseline_dedupe_age(self):
        out = run_js(r"""
const now = 2000;
const A = (id, t) => ({ id, t, jobid: '1', gpus: [0], ngpus: 1, idle_min: 20 });
const list = [A(3000, 1990), A(1000, 1000), A(2000, 1500)];
console.log(JSON.stringify({
  first: m.pickAlerts(list, null, now),        // 从没记过：只建基线
  firstEmpty: m.pickAlerts([], null, now),
  later: m.pickAlerts(list, 1000, now),        // 2000（500 秒前）与 3000（10 秒前）都在 10 分钟内
  old: m.pickAlerts([A(5000, 1000)], 3000, now),   // 1000 秒前：太旧，只更新 seen
  none: m.pickAlerts(list, 3000, now),
  bad: m.pickAlerts([null, { id: 'x' }, A(4000, 1999)], 3000, now),
  lower: m.pickAlerts([A(10, 1999)], 3000, now),   // id 比 seen 小（别的窗口记得更大）：不提醒、seen 不变小
}));
""")
        self.assertEqual(out["first"]["fresh"], [])
        self.assertEqual(out["first"]["seen"], 3000)
        self.assertEqual(out["firstEmpty"], {"fresh": [], "seen": 0})
        self.assertEqual([a["id"] for a in out["later"]["fresh"]], [2000, 3000])
        self.assertEqual(out["later"]["seen"], 3000)
        self.assertEqual(out["old"], {"fresh": [], "seen": 5000})
        self.assertEqual(out["none"], {"fresh": [], "seen": 3000})
        self.assertEqual([a["id"] for a in out["bad"]["fresh"]], [4000])
        self.assertEqual(out["lower"], {"fresh": [], "seen": 3000})

    def test_notify_sid(self):
        out = run_js(r"""
console.log(JSON.stringify([m.notifySid('123456'), m.notifySid('123_4'), m.notifySid('local'), m.notifySid('1;rm'), m.notifySid(null),
  m.jobOfNotifySid('gpu-123456'), m.jobOfNotifySid('gpu-12_3'), m.jobOfNotifySid('s0123abcd'), m.jobOfNotifySid('gpu-x'), m.jobOfNotifySid(5)]));
""")
        self.assertEqual(out, ["gpu-123456", "gpu-123_4", None, None, None, "123456", "12_3", None, None, None])
        # 与原生壳 / server.py 的 SID_RE 一致
        import re
        sid_re = re.compile(r"^[A-Za-z0-9_.-]{1,80}\Z")
        self.assertTrue(all(sid_re.match(s) for s in out[:2]))


@unittest.skipUnless(shutil.which("node"), "需要 node")
class TestHistory(unittest.TestCase):
    def test_merge_and_trim(self):
        out = run_js(r"""
const h0 = m.mergeHistory(null, { t: [100, 102, 104], util: [1, 2, 3], tensor: [0, null, 5], power_w: [10, 20, 30] }, 104, 600);
const a = JSON.parse(JSON.stringify(h0));
// 重叠 + 乱序 + 非数值：只追加 t 严格大于最后一个点的
m.mergeHistory(h0, { t: [102, 104, 106, 105, 108, 'x'], util: [9, 9, 6, 9, 8, 9], temp_c: [null, null, 50, 1, 51, 1] }, 108, 600);
const b = JSON.parse(JSON.stringify(h0));
// 裁到最近 keep 秒
m.mergeHistory(h0, { t: [705] , util: [7] }, 705, 600);
const c = JSON.parse(JSON.stringify(h0));
const e = m.mergeHistory(undefined, undefined, 10);
console.log(JSON.stringify({ a, b, c, e, series: m.SERIES }));
""")
        a, b, c = out["a"], out["b"], out["c"]
        self.assertEqual(a["t"], [100, 102, 104])
        self.assertEqual(a["util"], [1, 2, 3])
        self.assertEqual(a["tensor"], [0, None, 5])
        self.assertEqual(a["temp_c"], [None, None, None])  # 缺的序列补 null，与 t 对齐
        self.assertEqual(b["t"], [100, 102, 104, 106, 108])
        self.assertEqual(b["util"], [1, 2, 3, 6, 8])
        self.assertEqual(b["temp_c"], [None, None, None, 50, 51])
        self.assertEqual(c["t"], [106, 108, 705])
        self.assertEqual(c["util"], [6, 8, 7])
        for k in out["series"]:
            self.assertEqual(len(c[k]), len(c["t"]))
        self.assertEqual(out["e"]["t"], [])

    def test_apply_response(self):
        out = run_js(r"""
const store = new Map();
const g = (key, t, u) => ({ key, index: 0, node: 'n1', util: u, history: { t, util: t.map(() => u) } });
const r1 = { now: 104, jobs: [{ jobid: '1', gpus: [g('1/n1/0', [100, 102, 104], 50), g('1/n1/1', [104], 0)] }, { jobid: '2', gpus: [g('2/n2/0', [104], 9)] }] };
const j1 = m.applyGpuResponse(store, r1);
const keys1 = [...store.keys()].sort();
const since = m.nextSince(r1);
const r2 = { now: 108, jobs: [{ jobid: '1', gpus: [g('1/n1/0', [102, 104, 106, 108], 60)] }] };   // 作业 2 与 1/n1/1 消失
const j2 = m.applyGpuResponse(store, r2);
console.log(JSON.stringify({ n1: j1.length, keys1, since, nul: m.nextSince({}), keys2: [...store.keys()],
  hist: j2[0].gpus[0].history.t, utils: j2[0].gpus[0].history.util, same: j2[0].gpus[0].history === store.get('1/n1/0'),
  untouched: r2.jobs[0].gpus[0].history.t }));
""")
        self.assertEqual(out["n1"], 2)
        self.assertEqual(out["keys1"], ["1/n1/0", "1/n1/1", "2/n2/0"])
        self.assertEqual(out["since"], 94)
        self.assertIsNone(out["nul"])
        self.assertEqual(out["keys2"], ["1/n1/0"])
        self.assertEqual(out["hist"], [100, 102, 104, 106, 108])
        self.assertEqual(out["utils"], [50, 50, 50, 60, 60])
        self.assertTrue(out["same"])
        self.assertEqual(out["untouched"], [102, 104, 106, 108])  # 不改后端响应


@unittest.skipUnless(shutil.which("node"), "需要 node")
class TestSpark(unittest.TestCase):
    def test_path(self):
        out = run_js(r"""
console.log(JSON.stringify({
  basic: m.sparkPath([0, 50, 100], [0, 50, 100], { t0: 0, t1: 100, w: 100, h: 10, ymin: 0, ymax: 100, pad: 0, gap: 60 }),
  gapNull: m.sparkPath([0, 2, 4, 6, 8], [10, 20, null, 40, 50], { t0: 0, t1: 8, w: 80, h: 10, ymax: 100, pad: 0 }),
  gapTime: m.sparkPath([0, 2, 30, 32], [10, 20, 30, 40], { t0: 0, t1: 32, w: 32, h: 10, ymax: 100, pad: 0, gap: 10 }),
  clamp: m.sparkPath([0, 10], [-50, 500], { t0: 0, t1: 10, w: 10, h: 10, ymin: 0, ymax: 100, pad: 0 }),
  autoMax: m.sparkPath([0, 10], [0, 50], { t0: 0, t1: 10, w: 10, h: 10, pad: 0 }),
  outside: m.sparkPath([-1000, 0, 10], [1, 2, 3], { t0: 0, t1: 10, w: 10, h: 10, ymax: 10, pad: 0 }),
  empty: [m.sparkPath([], [], {}), m.sparkPath(null, null), m.sparkPath([1, 2], [null, null], { t0: 0, t1: 2 })],
  flat: m.sparkPath([0, 1], [0, 0], { t0: 0, t1: 1, w: 10, h: 10, pad: 0 }),
  max: [m.seriesMax([1, null, 7, 3]), m.seriesMax([]), m.seriesMax(null)],
  near: [m.nearestIndex([0, 10, 20], 0, 0, 20, 100), m.nearestIndex([0, 10, 20], 60, 0, 20, 100), m.nearestIndex([0, 10, 20], 999, 0, 20, 100),
         m.nearestIndex([], 5, 0, 1, 10)],
  ago: [m.agoText(100, 101), m.agoText(100, 130), m.agoText(100, 220), m.agoText(100, 245), m.agoText(null, 1)],
}));
""")
        self.assertEqual(out["basic"], "M0 10 L50 5 L100 0")
        self.assertEqual(out["gapNull"], "M0 9 L20 8 M60 6 L80 5")       # null 断开
        self.assertEqual(out["gapTime"], "M0 9 L2 8 M30 7 L32 6")        # 间隔超过 gap 断开
        self.assertEqual(out["clamp"], "M0 10 L10 0")                    # 夹到 y 范围
        self.assertEqual(out["autoMax"], "M0 10 L10 0")                  # 缺省 ymax = 数据最大值
        self.assertEqual(out["outside"], "M0 8 L10 7")                   # 窗口外的点不画
        self.assertEqual(out["empty"], ["", "", ""])
        self.assertEqual(out["flat"], "M0 10 L10 10")
        self.assertEqual(out["max"], [7, None, None])
        self.assertEqual(out["near"], [0, 1, 2, -1])
        self.assertEqual(out["ago"], ["现在", "30 秒前", "2 分钟前", "2 分 25 秒前", ""])


@unittest.skipUnless(shutil.which("node"), "需要 node")
class TestSysNotifyRoute(unittest.TestCase):
    """sysnotify.js 的挂钩：GPU 通知的点击按 sid 前缀交给 gpumon，不当成会话；postOther 只在开关打开时发"""

    def test_route_and_post(self):
        out = run_js(r"""
const msgs = [];
const win = { webkit: { messageHandlers: { ccrNotify: { postMessage: (x) => { msgs.push(x); return Promise.resolve({ ok: true }); } } } },
  addEventListener() {}, removeEventListener() {} };
const sn = new m.SysNotify(win);
const opened = [];
const sess = [];
sn.init({ activeSid: () => null, hasSession: () => true, foreground: () => false, onOpen: (sid) => sess.push(sid) });
sn.addRoute('gpu-', (sid) => opened.push(sid));
sn.requestOpen('gpu-123456');
sn.requestOpen('s0123456789ab');
sn.requestOpen('gpu-bad;id');
const off = sn.postOther({ sid: 'gpu-1', title: 'GPU 空闲提醒', body: 'x' });
sn.setStatus({ available: true, enabled: true, auth: 'authorized' });
const on = sn.postOther({ sid: 'gpu-1', title: 'GPU 空闲提醒', body: '作业 1：GPU 0 已空闲 20 分钟' });
const bad = sn.postOther({ sid: 'gpu/1', title: 't', body: 'b' });
await new Promise((r) => setTimeout(r, 10));
console.log(JSON.stringify({ opened, sess, off, on, bad, posts: msgs.filter((x) => x.op === 'post') }));
""", module="sysnotify.js")
        self.assertEqual(out["opened"], ["gpu-123456"])
        self.assertEqual(out["sess"], ["s0123456789ab"])
        self.assertFalse(out["off"])
        self.assertTrue(out["on"])
        self.assertFalse(out["bad"])
        self.assertEqual(out["posts"], [{"op": "post", "sid": "gpu-1", "kind": "attention", "title": "GPU 空闲提醒",
                                         "body": "作业 1：GPU 0 已空闲 20 分钟", "current": False}])



@unittest.skipUnless(shutil.which("node"), "需要 node")
class QueueUI(unittest.TestCase):
    def test_groups(self):
        out = run_js("""
const ts = ['done','held','waiting','running','failed','waiting'].map((state,i) =>
  ({seq:i,state,position:6-i,ended_at:i}));
const {active, ended} = m.queueGroups(ts);
console.log(JSON.stringify([active.map(t=>t.seq), ended.map(t=>t.seq), ts[0].seq,
 m.queueTime({started_at:123, ran:3661,rc:0}),m.queueTime({waited:61})]));
""")
        self.assertEqual(out, [[3, 5, 2, 1], [4, 0], 0, "已运行 1:01:01 · 退出码 0", "已等 0:01:01"])

    def test_cards(self):
        out = run_js("""
const q={tasks:[{seq:2,name:'训练',state:'running'}],alive:true,daemon:{stopping:true},
 config:{reserved:[1]},gpus:[{index:0,state:'free',usable_in_s:45},{index:1,state:'task',task:2},
 {index:2,state:'busy'},{index:3,state:'reserved'}]};
console.log(JSON.stringify([q.gpus.map(g=>m.queueChip(q,g)),m.queueChip(q,{index:0},true),
 m.queueStatus(q),m.buttonTitle({queue_running:1,queue_waiting:2,idle:3}),m.queueChip(null,{})]));
""")
        self.assertEqual([c["label"] for c in out[0]], ["空闲 · 45 秒后可用", "#2 训练 · 已保留", "外部占用", "保留"])
        self.assertTrue(out[0][1]["reserved"])
        self.assertIsNone(out[1])
        self.assertEqual(out[2]["text"], "正在停止")
        self.assertIn("队列：运行 1 · 等待 2", out[3])
        self.assertIsNone(out[4])

    def test_not_opened(self):
        out = run_js("""
const base = {alive:false, daemon:{}, config:{}, gpus:[], tasks:[]};
console.log(JSON.stringify([m.queueNotOpened(base), m.queueNotOpened({...base, updated_at: 5}),
 m.queueNotOpened({...base, tasks:[{seq:1,state:'waiting'}]}), m.queueNotOpened({...base, alive:true}),
 m.queueNotOpened(null)]));
""")
        self.assertEqual(out, [True, False, False, False, False])


if __name__ == "__main__":
    unittest.main()
