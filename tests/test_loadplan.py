"""会话事件回放的加载计划（static/loadplan.js）：并发数、哪些预加载（手机远程时已退出 / 出错的按需加载）、后台顺序、
又活过来的判定、重试判定与退避、加载队列（当前会话插队、它加载时后台不开始新请求、并发上限、不重复请求、stop）。"""
import json
import pathlib
import shutil
import subprocess
import unittest

ROOT = pathlib.Path(__file__).resolve().parent.parent


def run_js(body):
    url = (ROOT / "static" / "loadplan.js").as_uri()
    js = "const m = await import(%s);\n%s" % (json.dumps(url), body)
    r = subprocess.run(["node", "--input-type=module", "-e", js], capture_output=True, text=True, timeout=30)
    if r.returncode != 0:
        raise AssertionError(r.stderr)
    return json.loads(r.stdout.strip().splitlines()[-1])


# 侧栏顺序的会话：a/c/e 在跑，b/d/f 已退出 / 出错（最近活动 d > f > b），g 没有 meta
ROWS = r"""
const R = (sid, state, extra = {}) => ({ sid, meta: { sid, state, created_at: 100, ...extra } });
const rows = [
  R('a', 'idle'), R('b', 'exited', { last_activity: 200 }), R('c', 'busy'),
  R('d', 'error', { last_activity: 150, done_at: 500 }), R('e', 'starting'), R('f', 'exited', { last_activity: 300 }),
  { sid: 'g' }, null, { meta: { state: 'idle' } },
];
"""

# 可控的假加载：load(sid) 记下顺序，返回一个外部可 resolve 的 Promise
QUEUE = r"""
const log = [];
const pend = new Map();
const load = (sid) => { log.push(sid); return new Promise((r) => pend.set(sid, r)); };
const done = async (sid) => { pend.get(sid)(); pend.delete(sid); for (let i = 0; i < 5; i++) await Promise.resolve(); };
const tick = async () => { for (let i = 0; i < 5; i++) await Promise.resolve(); };
"""


@unittest.skipUnless(shutil.which("node"), "需要 node")
class TestLoadPlan(unittest.TestCase):
    def test_basics(self):
        out = run_js(r"""
const r = {};
r.limit = [m.loadLimit(false), m.loadLimit(true)];
r.dormant = ['idle', 'busy', 'starting', 'trust', 'waiting', 'exited', 'error', undefined].map((st) => m.isDormant({ state: st }));
r.dormantNull = m.isDormant(null);
r.pre = [m.prefetches({ state: 'exited' }, false), m.prefetches({ state: 'exited' }, true), m.prefetches({ state: 'error' }, true),
  m.prefetches({ state: 'idle' }, true), m.prefetches({}, true)];
r.act = [m.activityOf({ created_at: 5, last_activity: 9, done_at: 7 }), m.activityOf({ created_at: 5 }), m.activityOf({ last_activity: 'x' }), m.activityOf(null)];
console.log(JSON.stringify(r));
""")
        self.assertEqual(out["limit"], [6, 2])
        self.assertEqual(out["dormant"], [False, False, False, False, False, True, True, False])
        self.assertFalse(out["dormantNull"])
        self.assertEqual(out["pre"], [True, False, False, True, True])
        self.assertEqual(out["act"], [9, 5, 0, 0])

    def test_plan(self):
        out = run_js(ROWS + r"""
console.log(JSON.stringify({ local: m.backgroundPlan(rows), remote: m.backgroundPlan(rows, { remote: true }),
  empty: m.backgroundPlan(null, { remote: true }) }));
""")
        # 没退出的按侧栏顺序（没有 meta 的 g 当成没退出）；已退出 / 出错的按最近活动：d（done_at 500）> f（300）> b（200）
        self.assertEqual(out["local"], {"queue": ["a", "c", "e", "g", "d", "f", "b"], "deferred": []})
        self.assertEqual(out["remote"], {"queue": ["a", "c", "e", "g"], "deferred": ["d", "f", "b"]})
        self.assertEqual(out["empty"], {"queue": [], "deferred": []})

    def test_revives(self):
        out = run_js(r"""
const meta = (m, extra = {}) => ({ sid: 's', gseq: 3, kind: 'app', data: { type: 'meta', meta: m, ...extra } });
console.log(JSON.stringify([
  m.revives(meta({ state: 'starting' })), m.revives(meta({ state: 'idle', busy: false })),
  m.revives(meta({ state: 'exited' })), m.revives(meta({ state: 'error' })),
  m.revives(meta({ title: '新标题' })), m.revives(meta(null)),
  m.revives({ kind: 'screen', data: { type: 'screen', state: { busy: true } } }),
  m.revives({ kind: 'app', data: { type: 'notice', meta: { state: 'idle' } } }),
  m.revives(null),
]));
""")
        self.assertEqual(out, [True, True, False, False, False, False, False, False, False])

    def test_retry(self):
        out = run_js(r"""
const E = (status) => ({ status });
const r = {};
r.retryable = [0, 408, 500, 502, 503, 504, 599, 400, 401, 403, 404, 409, 429].map((s) => m.retryable(E(s)));
r.noStatus = m.retryable(new Error('x'));
r.delays = [0, 1, 2, 3, 4].map((a) => m.retryDelay(E(502), a));
r.net = [0, 1, 2, 3].map((a) => m.retryDelay(E(0), a));
r.no = [m.retryDelay(E(404), 0), m.retryDelay(E(401), 0), m.retryDelay(E(502), -1)];
console.log(JSON.stringify(r));
""")
        self.assertEqual(out["retryable"], [True, True, True, True, True, True, True, False, False, False, False, False, False])
        self.assertTrue(out["noStatus"])   # 没有 status 的异常（例如 fetch 本身抛的）当成网络错误
        self.assertEqual(out["delays"], [1000, 3000, 8000, -1, -1])   # 重试 3 次：1 s、3 s、8 s
        self.assertEqual(out["net"], [1000, 3000, 8000, -1])
        self.assertEqual(out["no"], [-1, -1, -1])

    def test_queue_urgent_first(self):
        """当前会话单独先加载：它在跑时后台不开始；完成后后台按顺序、按并发上限加载"""
        out = run_js(QUEUE + r"""
const q = new m.LoadQueue({ limit: 2, load });
const r = {};
const pFirst = q.urgent('cur');
q.start(['cur', 'a', 'b', 'c', 'a']);   // 当前会话在队列里也不会再请求一次；重复的只留一个
await tick();
r.whileFirst = log.slice();
r.status = [q.status('cur'), q.status('a'), q.status('zz')];
r.again = q.urgent('cur') === pFirst;   // 正在加载的：返回同一个 Promise，不重复请求
await done('cur');
r.afterFirst = log.slice();
r.idle1 = q.isIdle();
await done('a');
r.afterA = log.slice();
await done('b'); await done('c');
r.end = log.slice();
r.idle2 = q.isIdle();
let resolved = false;
q.idle().then(() => { resolved = true; });
await tick();
r.resolved = resolved;
console.log(JSON.stringify(r));
""")
        self.assertEqual(out["whileFirst"], ["cur"])
        self.assertEqual(out["status"], ["loading", "queued", None])
        self.assertTrue(out["again"])
        self.assertEqual(out["afterFirst"], ["cur", "a", "b"])   # 并发 2
        self.assertFalse(out["idle1"])
        self.assertEqual(out["afterA"], ["cur", "a", "b", "c"])
        self.assertEqual(out["end"], ["cur", "a", "b", "c"])
        self.assertTrue(out["idle2"])
        self.assertTrue(out["resolved"])

    def test_queue_click_jumps_queue(self):
        """点开一个还在排队的会话：立即加载（不占后台名额、不等队列），之后后台暂停开始新请求直到它完成"""
        out = run_js(QUEUE + r"""
const q = new m.LoadQueue({ limit: 1, load });
q.start(['a', 'b', 'c', 'd']);
await tick();
const r = { start: log.slice() };
q.urgent('c');
await tick();
r.clicked = log.slice();
r.cStatus = q.status('c');
await done('a');   // 后台的 a 完成：c 还在加载 → 后台不开始 b
r.afterA = log.slice();
await done('c');
r.afterC = log.slice();
r.enq = [q.enqueue('b'), q.enqueue('d'), q.enqueue('x', true), q.enqueue('y')];
r.queue = q.queue.slice();
console.log(JSON.stringify(r));
""")
        self.assertEqual(out["start"], ["a"])
        self.assertEqual(out["clicked"], ["a", "c"])
        self.assertEqual(out["cStatus"], "loading")
        self.assertEqual(out["afterA"], ["a", "c"])
        self.assertEqual(out["afterC"], ["a", "c", "b"])
        # b 正在加载、d 已在队列 → false；x 排到最前面（又活过来的会话），y 排最后
        self.assertEqual(out["enq"], [False, False, True, True])
        self.assertEqual(out["queue"], ["x", "d", "y"])

    def test_queue_enqueue_before_start_and_failures(self):
        """start 之前就排进来的（SSE 先到）不丢；load 抛错 / reject 不卡住队列"""
        out = run_js(r"""
const log = [];
const load = (sid) => { log.push(sid); if (sid === 'boom') throw new Error('x'); return sid === 'rej' ? Promise.reject(new Error('y')) : Promise.resolve(); };
const q = new m.LoadQueue({ limit: 1, load });
q.enqueue('early');
const before = log.slice();
q.start(['boom', 'rej', 'ok']);
await q.idle();
console.log(JSON.stringify({ before, log, idle: q.isIdle() }));
""")
        self.assertEqual(out["before"], [])   # 没 start 之前后台不开始
        self.assertEqual(out["log"], ["boom", "rej", "ok", "early"])
        self.assertTrue(out["idle"])

    def test_queue_stop(self):
        """重新加载 / 重置：stop 之后什么都不再开始（在跑的由调用方按 epoch 作废），idle 立即 resolve"""
        out = run_js(QUEUE + r"""
const q = new m.LoadQueue({ limit: 1, load });
q.start(['a', 'b']);
await tick();
let resolved = false;
q.idle().then(() => { resolved = true; });
q.stop();
await tick();
const r = { resolved, urgent: q.urgent('c'), enq: q.enqueue('d') };
await done('a');
q.start(['e']);
await tick();
r.log = log.slice();
console.log(JSON.stringify(r));
""")
        self.assertTrue(out["resolved"])
        self.assertIsNone(out["urgent"])
        self.assertFalse(out["enq"])
        self.assertEqual(out["log"], ["a"])

    def test_queue_limit_local(self):
        out = run_js(QUEUE + r"""
const q = new m.LoadQueue({ limit: m.loadLimit(false), load });
q.start(['1', '2', '3', '4', '5', '6', '7', '8']);
await tick();
const r = { first: log.slice() };
await done('3');
r.after = log.slice();
console.log(JSON.stringify(r));
""")
        self.assertEqual(out["first"], ["1", "2", "3", "4", "5", "6"])
        self.assertEqual(out["after"], ["1", "2", "3", "4", "5", "6", "7"])


if __name__ == "__main__":
    unittest.main()
