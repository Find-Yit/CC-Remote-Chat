"""侧栏宽度可拖动（static/sidebarwidth.js，SPEC §15.3）的纯函数：最大宽度（窗口 40%、上限、给主区域留宽、扣掉停靠面板）、
夹紧、保存值解析、键盘步长；以及 theme.js 首帧前写 --sb-w 的那段与 clampWidth 同一套规则、默认宽度与 style.css 的 --side-w 一致。
DOM（手柄、拖动、双击、键盘、抽屉 / 远程不启用、内容不横向溢出、浅色 / 深色）在回放自测页第 14o 节，真实鼠标在 headless Chrome 端到端。"""
import json
import pathlib
import re
import shutil
import subprocess
import unittest

ROOT = pathlib.Path(__file__).resolve().parent.parent


def run_js(body):
    url = (ROOT / "static" / "sidebarwidth.js").as_uri()
    js = "const m = await import(%s);\n%s" % (json.dumps(url), body)
    r = subprocess.run(["node", "--input-type=module", "-e", js], capture_output=True, text=True, timeout=30)
    if r.returncode != 0:
        raise AssertionError(r.stderr)
    return json.loads(r.stdout.strip().splitlines()[-1])


@unittest.skipUnless(shutil.which("node"), "需要 node")
class TestSidebarWidth(unittest.TestCase):
    def test_constants(self):
        out = run_js("console.log(JSON.stringify([m.SBW_KEY, m.SB_DEFAULT, m.SB_MIN, m.SB_MAX, m.SB_RATIO, m.MAIN_MIN, m.SB_STEP, m.SB_STEP_BIG]))")
        self.assertEqual(out, ["ccr.sbw", 288, 220, 560, 0.4, 400, 10, 50])
        # 默认宽度 = style.css 的 --side-w（窄窗口抽屉、手机远程、没保存过时都用它）
        css = (ROOT / "static" / "style.css").read_text(encoding="utf-8")
        self.assertIn("--side-w: 288px;", css)

    def test_max_width(self):
        out = run_js(r"""
console.log(JSON.stringify([
  m.maxWidth(1280), m.maxWidth(900), m.maxWidth(821), m.maxWidth(1400), m.maxWidth(1600), m.maxWidth(2560),
  m.maxWidth(600), m.maxWidth(0), m.maxWidth(NaN), m.maxWidth(undefined), m.maxWidth('1280'),
  m.maxWidth(1280, 560), m.maxWidth(1280, 900), m.maxWidth(1920, 560), m.maxWidth(1440, 600), m.maxWidth(1280, -50), m.maxWidth(1280, NaN),
]));
""")
        self.assertEqual(out, [512, 360, 328, 560, 560, 560,
                               220, 220, 220, 220, 512,
                               320, 220, 560, 440, 512, 512])

    def test_clamp(self):
        out = run_js(r"""
console.log(JSON.stringify([
  m.clampWidth(288, 1280), m.clampWidth(100, 1280), m.clampWidth(9999, 1280), m.clampWidth(300.6, 1280), m.clampWidth('350', 1280),
  m.clampWidth(null, 1280), m.clampWidth(undefined, 1280), m.clampWidth('', 1280), m.clampWidth('abc', 1280), m.clampWidth(Infinity, 1280),
  m.clampWidth(400, 900), m.clampWidth(288, 700), m.clampWidth(512, 1280, 560), m.clampWidth(250, 1280, 560), m.clampWidth(null, 600),
]));
""")
        self.assertEqual(out, [288, 220, 512, 301, 350,
                               288, 288, 288, 288, 288,
                               360, 280, 320, 250, 220])

    def test_parse_stored(self):
        out = run_js(r"""
console.log(JSON.stringify(['300', '300.4', '220', '560', '9999', '10', '0', '-5', '', null, undefined, 'abc', 'NaN', 'Infinity', 320].map((v) => m.parseStored(v))));
""")
        self.assertEqual(out, [300, 300, 220, 560, 560, 220, None, None, None, None, None, None, None, None, 320])

    def test_key_width(self):
        out = run_js(r"""
const K = (key, x = {}) => ({ key, ...x });
console.log(JSON.stringify([
  m.keyWidth(K('ArrowRight'), 300, 512), m.keyWidth(K('ArrowLeft'), 300, 512),
  m.keyWidth(K('ArrowRight', { shiftKey: true }), 300, 512), m.keyWidth(K('ArrowLeft', { shiftKey: true }), 300, 512),
  m.keyWidth(K('Home'), 300, 512), m.keyWidth(K('End'), 300, 512), m.keyWidth(K('End', { shiftKey: true }), 300, 360),
  m.keyWidth(K('ArrowRight'), 508, 512), m.keyWidth(K('ArrowLeft'), 225, 512), m.keyWidth(K('ArrowLeft', { shiftKey: true }), 240, 512),
  m.keyWidth(K('ArrowRight'), 600, 512),
  m.keyWidth(K('ArrowUp'), 300, 512), m.keyWidth(K('Enter'), 300, 512), m.keyWidth(K('a'), 300, 512), m.keyWidth(K('Tab'), 300, 512),
  m.keyWidth(K('ArrowRight', { metaKey: true }), 300, 512), m.keyWidth(K('ArrowRight', { ctrlKey: true }), 300, 512), m.keyWidth(K('Home', { altKey: true }), 300, 512),
  m.keyWidth(null, 300, 512), m.keyWidth(K('End'), 300, 0), m.keyWidth(K('End'), 300, 100),
]));
""")
        self.assertEqual(out, [310, 290, 350, 250, 220, 512, 360,
                               512, 220, 220,
                               512,
                               None, None, None, None,
                               None, None, None,
                               None, 560, 220])

    def test_theme_js_first_frame_matches_clamp(self):
        """theme.js 在首帧前按保存值写 --sb-w：规则与 clampWidth（reserved = 0）一致；只在 127.0.0.1 / localhost（手机远程不写）。"""
        src = (ROOT / "static" / "theme.js").read_text(encoding="utf-8")
        i = src.index("// 侧栏宽度（static/sidebarwidth.js")
        block = src[i:]
        self.assertIn("'ccr.sbw'", block)
        url = (ROOT / "static" / "sidebarwidth.js").as_uri()
        js = r"""
const m = await import(%s);
const block = %s;
const run = (host, stored, vw) => {
  const props = {};
  const ls = { getItem: (k) => (k === 'ccr.sbw' ? stored : null) };
  const doc = { documentElement: { style: { setProperty: (k, v) => { props[k] = v; } } } };
  new Function('window', 'location', 'localStorage', 'document', block)({ innerWidth: vw }, { hostname: host }, ls, doc);
  return props['--sb-w'] || null;
};
const out = [];
for (const vw of [700, 821, 900, 1280, 1600]) for (const v of ['100', '300', '300.6', '480', '9999']) {
  out.push([run('127.0.0.1', v, vw), m.clampWidth(m.parseStored(v), vw) + 'px']);
}
out.push([run('localhost', '400', 1280), '400px']);
out.push([run('ccr.example.test', '400', 1280), null]);
out.push([run('127.0.0.1', null, 1280), null]);
out.push([run('127.0.0.1', '', 1280), null]);
out.push([run('127.0.0.1', 'abc', 1280), null]);
console.log(JSON.stringify(out));
""" % (json.dumps(url), json.dumps(block))
        r = subprocess.run(["node", "--input-type=module", "-e", js], capture_output=True, text=True, timeout=30)
        if r.returncode != 0:
            raise AssertionError(r.stderr)
        for got, want in json.loads(r.stdout.strip().splitlines()[-1]):
            self.assertEqual(got, want)

    def test_css_wiring(self):
        """style.css：--sb-w 只在宽窗口（≥ 821px）用；抽屉断点（≤ 820px）、远程（.remote）下手柄隐藏。"""
        css = (ROOT / "static" / "style.css").read_text(encoding="utf-8")
        m = re.search(r"@media \(min-width: 821px\) \{\n  \.sidebar \{ position: relative; width: var\(--sb-w, var\(--side-w\)\); \}", css)
        self.assertIsNotNone(m)
        self.assertIn(".sb-resize { display: none; }", css)
        self.assertIn(":root.remote .sb-resize { display: none; }", css)
        # 其它地方不直接用 --sb-w（窄窗口的抽屉宽度不能受它影响）
        self.assertEqual(css.count("var(--sb-w"), 1)
        mobile_css = ROOT / "static" / "mobile.css"   # 手机远程访问专用（私有版才有，开源版没有这个文件）
        if mobile_css.exists():
            self.assertNotIn("--sb-w", mobile_css.read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()
