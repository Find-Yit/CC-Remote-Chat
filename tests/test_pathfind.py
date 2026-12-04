"""相对路径文件 chip 的候选位置（static/pathfind.js，SPEC §10.3 / §10.10）的纯函数：路径解析与规范化、后缀匹配
（段边界、中文与空格路径、~/、URL、行号）、候选顺序 / 去重 / 上限、transcript 文字的扫描顺序与上限、出现过的 cwd。
DOM 与请求（本机 chip 的额外 stat、服务器面板的一次候选查询、下载）在回放自测页第 14o 节。"""
import json
import pathlib
import shutil
import subprocess
import unittest

ROOT = pathlib.Path(__file__).resolve().parent.parent


def run_js(body):
    url = (ROOT / "static" / "pathfind.js").as_uri()
    js = "const m = await import(%s);\n%s" % (json.dumps(url), body)
    r = subprocess.run(["node", "--input-type=module", "-e", js], capture_output=True, text=True, timeout=30)
    if r.returncode != 0:
        raise AssertionError(r.stderr)
    return json.loads(r.stdout.strip().splitlines()[-1])


def matches(pairs):
    """[(text, rel)] → 每一对的 suffixMatches 结果"""
    return run_js("const P = %s;\nconsole.log(JSON.stringify(P.map(([t, r]) => m.suffixMatches(t, m.suffixKey(r), []))));"
                  % json.dumps(pairs, ensure_ascii=False))


@unittest.skipUnless(shutil.which("node"), "需要 node")
class TestPathFind(unittest.TestCase):
    def test_resolve_and_keys(self):
        out = run_js(r"""
const r = {};
r.resolve = [['a/b.sh', '/e'], ['./a/../b.sh', '/e/'], ['a.sh', '~/p'], ['a.sh', '~'], ['/x/../y', '/e'], ['~/x/./y', '/e'], ['a', ''], ['../a', '/e/f']]
  .map(([p, c]) => m.resolvePath(p, c));
r.rel = ['a/b', './a', '../a', 'a.sh', '/a', '~', '~/a', '', '  ', null].map((x) => m.isRelative(x));
r.key = ['a/b.sh:12', './a//b.sh', 'a/../b.sh', '../a/b.sh', '..', '/abs/a', '~/a', 'a/b.sh:3:4', 'a/b.sh:5-9'].map((x) => m.suffixKey(x));
console.log(JSON.stringify(r));
""")
        self.assertEqual(out["resolve"], ["/e/a/b.sh", "/e/b.sh", "~/p/a.sh", "~/a.sh", "/y", "~/x/y", "a", "/e/a"])
        self.assertEqual(out["rel"], [True, True, True, True, False, False, False, False, False, False])
        self.assertEqual(out["key"], ["a/b.sh", "a/b.sh", "b.sh", "", "", "", "", "a/b.sh", "a/b.sh"])

    def test_suffix_basic_and_boundaries(self):
        out = matches([
            # 用户的真实场景：子代理通知里写过完整路径
            ("done: /mnt/ssd/home/u/exp/pilot/phase2/run/train/tools/summ.sh ok", "phase2/run/train/tools/summ.sh"),
            ("/x/xa/b.sh", "a/b.sh"),             # 不在段边界上（xa/b.sh）
            ("/x/a/b.sh.bak", "a/b.sh"),          # 后面还是文件名
            ("/x/a/b.shx", "a/b.sh"),
            ("/x/a/b.sh/c", "a/b.sh"),            # 是目录的一部分
            ("/x/a/b.sh.", "a/b.sh"),             # 句号
            ("`/x/a/b.sh:12`", "a/b.sh:3"),       # 行号后缀两边都去掉
            ("(/x/a/b.sh)", "a/b.sh"),
            ("\"/x/a/b.sh\", '/y/a/b.sh'", "a/b.sh"),   # 从后往前：最近的在前
            ("https://host/a/b.sh", "a/b.sh"),    # URL 不算
            ("//host/a/b.sh", "a/b.sh"),
            ("ls /a/b.sh", "a/b.sh"),             # rel 本身就是从根开始
            ("x=/opt/p/a/b.sh", "a/b.sh"),
            ("/mnt/x/./a/b.sh", "./a/b.sh"),
            ("/x/a/b.sh", "../a/b.sh"),           # 含 .. 的不做后缀匹配
            ("", "a/b.sh"),
        ])
        self.assertEqual(out, [
            ["/mnt/ssd/home/u/exp/pilot/phase2/run/train/tools/summ.sh"],
            [], [], [], [],
            ["/x/a/b.sh"], ["/x/a/b.sh"], ["/x/a/b.sh"], ["/y/a/b.sh", "/x/a/b.sh"],
            [], [], ["/a/b.sh"], ["/opt/p/a/b.sh"], ["/mnt/x/a/b.sh"], [], [],
        ])

    def test_suffix_cjk_space_tilde(self):
        out = matches([
            ("文件在/mnt/数据/实验/a/b.sh里", "a/b.sh"),          # 中文紧挨着路径两边
            ("结果：/home/u/报告/a/总结.md。", "a/总结.md"),
            ("/home/u/报告/a/总结.mdx", "a/总结.md"),
            ("/home/u/a/报告书", "a/报告"),                       # rel 以中文结尾：后面的中文仍算同一段
            ("\"/Users/me/My Project/a/b.sh\"", "a/b.sh"),       # 带空格的目录
            ("see /tmp/a.log and /mnt/x/a/b.sh", "a/b.sh"),      # 有不含空格的起点时不认带空格的
            ("cp /tmp/a.txt /Users/me/My Project/a/b.sh", "a/b.sh"),
            ("/m/中文 目录/a/b.sh", "a/b.sh"),
            ("/x one two three four five c/a/b.sh", "a/b.sh"),   # 空格太多就不再往左找
            ("文件在 ~/proj/a/b.sh。", "a/b.sh"),
            ("~/a/b.sh", "a/b.sh"),
            ("x~/a/b.sh", "a/b.sh"),
            ("目录 /mnt/x/a b/c.sh", "a b/c.sh"),                # rel 自己带空格
        ])
        self.assertEqual(out, [
            ["/mnt/数据/实验/a/b.sh"],
            ["/home/u/报告/a/总结.md"],
            [],
            [],
            ["/Users/me/My Project/a/b.sh"],
            ["/mnt/x/a/b.sh"],
            ["/Users/me/My Project/a/b.sh", "/tmp/a.txt /Users/me/My Project/a/b.sh"],
            ["/m/中文 目录/a/b.sh"],
            [],
            ["~/proj/a/b.sh"],
            ["~/a/b.sh"],
            [],
            ["/mnt/x/a b/c.sh"],
        ])

    def test_suffix_limit(self):
        out = run_js(r"""
const t = Array.from({ length: 30 }, (_, k) => '/d' + k + '/a/b.sh').join(' ');
const a = m.suffixMatches(t, 'a/b.sh', [], 5);
const b = m.suffixMatches(t + ' /d29/a/b.sh', 'a/b.sh', []);
console.log(JSON.stringify({ a, nb: b.length, b0: b[0], uniq: new Set(b).size === b.length, max: m.MAX_SUFFIX_HITS }));
""")
        self.assertEqual(out["a"], ["/d29/a/b.sh", "/d28/a/b.sh", "/d27/a/b.sh", "/d26/a/b.sh", "/d25/a/b.sh"])
        self.assertEqual(out["nb"], out["max"])
        self.assertEqual(out["b0"], "/d29/a/b.sh")
        self.assertTrue(out["uniq"])

    def test_candidates_order(self):
        out = run_js(r"""
const r = {};
let calls = 0;
const texts = () => { calls++; return ['先跑了 /e/p/phase2/x.sh', '还有 /e/q/phase2/x.sh 和 /e/xphase2/x.sh'][Symbol.iterator](); };
r.full = m.pathCandidates({ rel: 'phase2/x.sh:12', primary: '/e/phase2/x.sh', entryCwds: ['/e', '/e/t'], sessionCwds: ['/e', '/e/now', '~/e', ''],
  texts, cwds: ['/e/p/phase2', '/e/p', '/e', 'rel/cwd'] });
r.calls = calls;
// 已是绝对路径 / ~ → 不找
r.abs = [m.pathCandidates({ rel: '/e/x.sh', entryCwds: ['/e'], cwds: ['/f'] }), m.pathCandidates({ rel: '~/x.sh', cwds: ['/f'] })];
// .. 开头：只按 cwd，不扫文字
calls = 0;
r.dots = m.pathCandidates({ rel: '../x.sh', primary: '/e/x.sh', entryCwds: ['/e/a'], texts, cwds: ['/f/g'] });
r.dotsCalls = calls;
// 上限
const many = Array.from({ length: 40 }, (_, k) => '/c' + k);
r.cap = m.pathCandidates({ rel: 'a.txt', cwds: many }).length;
r.cap5 = m.pathCandidates({ rel: 'a.txt', cwds: many, max: 5 });
// 前两类已经满了就不扫文字
calls = 0;
m.pathCandidates({ rel: 'a.txt', entryCwds: many, texts, max: 3 });
r.fullCalls = calls;
// 扫描字符上限：第二段超出上限的部分不扫
r.budget = m.pathCandidates({ rel: 'a/b.sh', texts: () => ['x'.repeat(50), 'y'.repeat(60) + ' /z/a/b.sh'], scanChars: 100 });
r.budget2 = m.pathCandidates({ rel: 'a/b.sh', texts: () => ['x'.repeat(50), 'y'.repeat(30) + ' /z/a/b.sh'], scanChars: 100 });
console.log(JSON.stringify(r));
""")
        self.assertEqual(out["full"], [
            "/e/t/phase2/x.sh",            # 1. 条目 cwd（第一个就是主路径，排除）
            "/e/now/phase2/x.sh",          # 2. 会话目录（当前 cwd、meta.cwd）
            "~/e/phase2/x.sh",
            "/e/p/phase2/x.sh",            # 3. transcript 里提到的（texts 给的顺序 = 最近的在前；xphase2 不在段边界上）
            "/e/q/phase2/x.sh",
            "/e/p/phase2/phase2/x.sh",     # 4. 其它 cwd（最近的在前，去重，非绝对的丢掉）
        ])
        self.assertEqual(out["calls"], 1)
        self.assertEqual(out["abs"], [[], []])
        self.assertEqual(out["dots"], ["/f/x.sh"])
        self.assertEqual(out["dotsCalls"], 0)
        self.assertEqual(out["cap"], 24)
        self.assertEqual(out["cap5"], ["/c0/a.txt", "/c1/a.txt", "/c2/a.txt", "/c3/a.txt", "/c4/a.txt"])
        self.assertEqual(out["fullCalls"], 0)
        self.assertEqual(out["budget"], [])
        self.assertEqual(out["budget2"], ["/z/a/b.sh"])

    def test_session_strings_and_cwds(self):
        out = run_js(r"""
const r = {};
const items = [
  { kind: 'user', text: 'u1' },
  { kind: 'tool', name: 'Bash', input: { command: 'ls /a', description: 'd' }, result: [{ type: 'text', text: 'r1' }, { type: 'image', source: { data: 'BASE64' } }],
    structured: { stdout: 's1', nested: { deep: { deeper: 'too deep' } } } },
  { kind: 'subnote', note: { result: 'n1', summary: 'sum1' }, desc: 'desc1' },
  { kind: 'hint', text: 'h1', detail: 'det1' },
  { kind: 'cmd', command: '/x', output: 'o1' },
  { kind: 'text', text: 't1', el: { text: 'dom' } },
];
const sub = { entries: [{ message: { content: [{ type: 'text', text: 'sa1' }, { type: 'tool_result', content: [{ type: 'text', text: 'sa2' }] }, { type: 'image', source: { data: 'X' } }] } },
  { message: { content: 'sa3' } }] };
const root = { items, subagents: new Map([['a1', sub]]) };
r.all = [...m.sessionStrings(root)];
r.extra = [...m.sessionStrings(root, { items: [{ kind: 'text', text: 'drawer' }] })].slice(0, 2);
r.none = [...m.sessionStrings(null)];
const seen = new Map();
for (const c of ['/a', '/b', '/a', 'rel', '~/x', '/c']) m.noteCwd(seen, c);
r.cwds = m.recentCwds(seen);
const big = new Map();
for (let k = 0; k < 100; k++) m.noteCwd(big, '/d' + k);
r.bigN = big.size; r.bigFirst = m.recentCwds(big)[0]; r.bigHasOld = big.has('/d0');
console.log(JSON.stringify(r));
""")
        self.assertEqual(out["all"], ["t1", "/x", "o1", "h1", "det1", "desc1", "n1", "sum1", "ls /a", "d", "r1", "s1",
                                      "u1", "sa3", "sa1", "sa2"])
        self.assertEqual(out["extra"], ["drawer", "t1"])
        self.assertEqual(out["none"], [])
        self.assertEqual(out["cwds"], ["/c", "/a", "/b"])
        self.assertEqual(out["bigN"], 64)
        self.assertEqual(out["bigFirst"], "/d99")
        self.assertFalse(out["bigHasOld"])


if __name__ == "__main__":
    unittest.main()
