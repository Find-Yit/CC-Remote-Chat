"""前端纯函数（用 node 跑）：没配置服务器（static/serverui.js，SPEC §15.5）、项目「+」的只读项目目录（static/projdir.js，§15.2）、
自动归档的提示与天数（static/autoarchive.js，§15.4）。DOM、颜色与对话框交互在回放自测页第 14n 节。"""
import json
import pathlib
import shutil
import subprocess
import unittest

ROOT = pathlib.Path(__file__).resolve().parent.parent


def run_js(module, body):
    url = (ROOT / "static" / module).as_uri()
    js = "const m = await import(%s);\n%s" % (json.dumps(url), body)
    r = subprocess.run(["node", "--input-type=module", "-e", js], capture_output=True, text=True, timeout=30)
    if r.returncode != 0:
        raise AssertionError(r.stderr)
    return json.loads(r.stdout.strip().splitlines()[-1])


@unittest.skipUnless(shutil.which("node"), "需要 node")
class TestServerUI(unittest.TestCase):
    def test_has_server_and_targets(self):
        out = run_js("serverui.js", r"""
const r = {};
r.has = [{ host: '' }, { host: '   ' }, {}, null, { host: 'gpu-cluster' }, { host: 5 }].map((c) => m.hasServer(c));
r.st = [m.serverTarget({ host: '' }, {}), m.serverTarget({ host: '' }, { target: 'server' }), m.serverTarget({ host: '' }, { jobid: '276403' }),
        m.serverTarget({ host: '' }, { jobid: 'local' }), m.serverTarget({ host: 'x' }, {})];
r.hist = [m.historyTargetFor({ host: '' }, 'server'), m.historyTargetFor({ host: '' }, null), m.historyTargetFor({ host: 'x' }, null),
          m.historyTargetFor({ host: 'x' }, 'local')];
r.empty = [m.emptyText({ host: '' }), m.emptyText({ host: 'x' })];
console.log(JSON.stringify(r));
""")
        self.assertEqual(out["has"], [False, False, False, False, True, False])
        st = out["st"]
        self.assertTrue(st[0]["disabled"] and not st[0]["forced"])
        self.assertEqual(st[0]["hint"], "在设置里填写 SSH 主机后可用")
        self.assertTrue(not st[1]["disabled"] and st[1]["forced"] and "无法在服务器上启动" in st[1]["hint"])
        self.assertTrue(not st[2]["disabled"] and st[2]["forced"])
        self.assertTrue(st[3]["disabled"])
        self.assertEqual(st[4], {"disabled": False, "hint": "", "forced": False})
        self.assertEqual(out["hist"], ["local", "local", "server", "local"])
        self.assertNotIn("jobid", out["empty"][0])
        self.assertIn("SSH 主机", out["empty"][0])
        self.assertIsNone(out["empty"][1])


@unittest.skipUnless(shutil.which("node"), "需要 node")
class TestProjDir(unittest.TestCase):
    def test_fixed_dir_shown(self):
        out = run_js("projdir.js", r"""
const base = { fixed: true, target: 'local', projTarget: 'local', cwd: '/Users/u/p', projPath: '/Users/u/p' };
console.log(JSON.stringify([
  m.fixedDirShown(base),
  m.fixedDirShown({ ...base, cwd: '  /Users/u/p ' }),
  m.fixedDirShown({ ...base, fixed: false }),
  m.fixedDirShown({ ...base, target: 'server' }),
  m.fixedDirShown({ ...base, cwd: '/Users/u/q' }),
  m.fixedDirShown({ ...base, projPath: '' }),
]));
""")
        self.assertEqual(out, [True, True, False, False, False, False])


@unittest.skipUnless(shutil.which("node"), "需要 node")
class TestAutoArchiveJS(unittest.TestCase):
    def test_pure(self):
        out = run_js("autoarchive.js", r"""
const r = {};
r.valid = [7, 30, 365, '45', 6, 366, 0, 7.5, '', 'x', null].map((v) => m.validDays(v));
r.text = m.noticeText(2, 45);
r.should = [
  m.shouldNotify({ id: 5, at: 1000, count: 2 }, 0, 1000 + 60),
  m.shouldNotify({ id: 5, at: 1000, count: 2 }, 5, 1000 + 60),
  m.shouldNotify({ id: 5, at: 1000, count: 2 }, 0, 1000 + 4 * 86400),
  m.shouldNotify({ id: 5, at: 1000, count: 0 }, 0, 1000),
  m.shouldNotify(null, 0, 1000),
];
// 提示：同一批合成一条、一批只提示一次、bootstrap 补提示
const store = new Map();
const mem = { getItem: (k) => (store.has(k) ? store.get(k) : null), setItem: (k, v) => store.set(k, String(v)) };
const toasts = [];
const n = new m.ArchiveNotice({ toast: (t, lv, ms) => toasts.push([t, lv, ms]), storage: mem, now: () => 2000 });
n.onRemoved({ type: 'removed', archived: { batch: 7, days: 30 } });
n.onRemoved({ type: 'removed', archived: { batch: 7, days: 30 } });
n.onRemoved({ type: 'removed' });
n.onRemoved(null);
n.flush();
n.flush();
n.onBootstrap({ last: { id: 7, at: 1990, count: 2, days: 30 } });
n.onBootstrap({ last: { id: 8, at: 1990, count: 1, days: 30 } });
n.onBootstrap({ last: null });
n.onBootstrap(undefined);
r.toasts = toasts;
r.seen = store.get(m.SEEN_KEY);
console.log(JSON.stringify(r));
""")
        self.assertEqual(out["valid"], [True, True, True, True, False, False, False, False, False, False, False])
        self.assertEqual(out["text"], "已自动归档 2 个 45 天没有活动的会话，可在「历史会话」里续接")
        self.assertEqual(out["should"], [True, False, False, False, False])
        self.assertEqual([t[0] for t in out["toasts"]],
                         ["已自动归档 2 个 30 天没有活动的会话，可在「历史会话」里续接",
                          "已自动归档 1 个 30 天没有活动的会话，可在「历史会话」里续接"])
        self.assertEqual(out["seen"], "8")


if __name__ == "__main__":
    unittest.main()
