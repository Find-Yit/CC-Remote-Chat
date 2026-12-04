"""用户消息里的「粘贴的内容」（static/pasted.js，SPEC §7「粘贴的内容」）与后台命令的结束通知（static/bgtask.js，SPEC §7「后台命令的结束通知」）。
真机样例：fixtures/transcript_pasted_bg_2_1_336.jsonl（CLI 2.1.336 冒烟会话，只含 /tmp 路径，无私人信息）。"""
import json
import pathlib
import shutil
import subprocess
import unittest

ROOT = pathlib.Path(__file__).resolve().parent.parent
FIX = ROOT / "fixtures" / "transcript_pasted_bg_2_1_336.jsonl"


def entries():
    return [json.loads(x) for x in FIX.read_text(encoding="utf-8").splitlines() if x.strip()]


def run_js(body, **data):
    # render.js（parseTaskNotification）顶层引用了 location（viz.js），给个最小的桩
    imports = "globalThis.location = {port: '', origin: 'http://127.0.0.1', search: '', hash: '', href: 'http://127.0.0.1/'};\n" \
              "const P = await import(%s);\nconst B = await import(%s);\nconst R = await import(%s);\n" % (
        json.dumps((ROOT / "static" / "pasted.js").as_uri()), json.dumps((ROOT / "static" / "bgtask.js").as_uri()),
        json.dumps((ROOT / "static" / "render.js").as_uri()))
    decl = "".join("const %s = %s;\n" % (k, json.dumps(v, ensure_ascii=False)) for k, v in data.items())
    r = subprocess.run(["node", "--input-type=module", "-e", imports + decl + body], capture_output=True, text=True, timeout=30)
    if r.returncode != 0:
        raise AssertionError(r.stderr)
    return json.loads(r.stdout.strip().splitlines()[-1])


@unittest.skipUnless(shutil.which("node"), "需要 node")
class PastedTests(unittest.TestCase):
    def test_fixture_messages(self):
        ents = entries()
        texts = [e["message"]["content"] for e in ents
                 if e["type"] == "user" and isinstance(e["message"]["content"], str) and "<pasted_content" in e["message"]["content"]]
        self.assertEqual(len(texts), 2)
        out = run_js(r"""
console.log(JSON.stringify(T.map((t) => { const n = P.normalizeUserText(t); return {
  segs: n.segs.map((x) => [x.type, x.id || null, x.text.length]), text: n.text, label: P.pasteLabel(n.segs[0].text),
  starts: n.text.slice(0, 12), hasTag: n.text.includes('pasted_content') }; })));
""", T=texts)
        for o, raw in zip(out, texts):
            self.assertEqual([s[:2] for s in o["segs"]], [["paste", "3aab"]])
            self.assertFalse(o["hasTag"])
            inner = raw.split('<pasted_content id="3aab">\n', 1)[1].split('\n</pasted_content id="3aab">', 1)[0]
            self.assertEqual(o["text"], inner.strip())
            self.assertEqual(o["segs"][0][2], len(inner))
            lines = inner.count("\n") + 1
            self.assertEqual(o["label"], "%d 行 · %d 字" % (lines, len(inner)))
        self.assertTrue(out[0]["starts"].startswith("这是一次 codexd"))
        self.assertTrue(out[1]["starts"].startswith("第二个冒烟任务"))

    def test_split_variants(self):
        out = run_js(r"""
const S = (t) => P.splitPasted(t).map((x) => x.type + ':' + (x.id || '') + ':' + x.text);
const N = (t) => { const n = P.normalizeUserText(t); return n && [n.text, n.segs.map((x) => x.type + ':' + x.text)]; };
console.log(JSON.stringify({
  both: N('看这个：\n\n<pasted_content id="a1">\nline1\nline2\n</pasted_content id="a1">\n然后告诉我结果'),
  two: S('<pasted_content id="a">\nA\n</pasted_content id="a">\n中间\n<pasted_content id="b">\nB\n</pasted_content id="b">'),
  noid: S('<pasted_content>\nX\n</pasted_content>'),
  none: N('普通消息'), open: N('<pasted_content id="z">\n没有结束标签'), empty: N(''),
  stats: [P.pasteStats('a\nb\n'), P.pasteStats(''), P.pasteStats('😀中\nx')],
  has: [P.hasPasted('x <pasted_content id="1">'), P.hasPasted(null)],
}));
""")
        self.assertEqual(out["both"], ["看这个：\n\nline1\nline2\n然后告诉我结果",
                                       ["text:看这个：", "paste:line1\nline2", "text:然后告诉我结果"]])
        self.assertEqual(out["two"], ["paste:a:A", "text::\n中间\n", "paste:b:B"])
        self.assertEqual(out["noid"], ["paste::X"])
        self.assertEqual((out["none"], out["open"], out["empty"]), (None, None, None))
        self.assertEqual(out["stats"], [{"lines": 2, "chars": 3}, {"lines": 0, "chars": 0}, {"lines": 2, "chars": 4}])
        self.assertEqual(out["has"], [True, False])


@unittest.skipUnless(shutil.which("node"), "需要 node")
class BgNoteTests(unittest.TestCase):
    def test_fixture_notification(self):
        ents = entries()
        [note_text] = [e["message"]["content"] for e in ents
                       if e["type"] == "user" and isinstance(e["message"]["content"], str) and e["message"]["content"].startswith("<task-notification>")]
        [tool] = [b for e in ents if e["type"] == "assistant" for b in e["message"]["content"] if b.get("type") == "tool_use"]
        out = run_js(r"""
const n = R.parseTaskNotification(NOTE);
console.log(JSON.stringify({n: [n.agentId, n.toolUseId === TOOL.id, n.status, n.result], p: B.parseBgSummary(n.summary),
  bg: B.isBgNote(n, TOOL), bgNoTool: B.isBgNote(n, null), line: B.bgNoteLine(n, TOOL.input.description), card: B.bgToolStatus(n),
  agentTool: B.isBgNote(n, {name: 'Agent', input: {}})}));
""", NOTE=note_text, TOOL=tool)
        # 2.1.336 的后台命令 task-id（bkt13gx2f）也符合子代理 id 的形状——所以必须靠 isBgNote 区分（冒烟时显示成了「子代理「Background command …」已完成」）；没有 <result>
        self.assertEqual(out["n"], ["bkt13gx2f", True, "completed", None])
        self.assertEqual(out["p"], {"desc": "Wait for any task event", "exitCode": 0, "tail": "completed (exit code 0)"})
        self.assertTrue(out["bg"] and out["bgNoTool"])
        self.assertFalse(out["agentTool"])
        self.assertEqual(out["line"], {"text": "后台命令已结束：Wait for any task event（退出码 0）", "tone": "ok"})
        self.assertEqual(out["card"], {"text": "后台已结束（退出码 0）", "tone": "ok"})

    def test_variants_and_agent_notes(self):
        out = run_js(r"""
const L = (summary, status, desc) => B.bgNoteLine({summary, status}, desc);
const bash = {name: 'Bash', input: {command: 'sleep 9', run_in_background: true}};
console.log(JSON.stringify({
  fail: L('Background command "Run tests (x)" failed with exit code 2', 'failed'),
  nz: L('Background command "build" completed (exit code 1)', 'completed'),
  killed: L('Background command "server" was killed', 'killed'),
  nodesc: L('', 'completed', ''),
  cards: [B.bgToolStatus({summary: 'Background command "b" completed (exit code 1)', status: 'completed'}),
          B.bgToolStatus({summary: 'Background command "s" was stopped', status: 'killed'})],
  agent: B.isBgNote({summary: 'Agent "数一数" completed', status: 'completed', result: '3'}, null),
  agentStopped: B.isBgNote({summary: 'Agent "再数一次" was stopped by Claude', status: 'killed'}, null),
  bashNoSummary: B.isBgNote({summary: '', status: 'completed', result: null}, bash),
  bashWithResult: B.isBgNote({summary: '', status: 'completed', result: 'x'}, bash),
  fgBash: B.isBgNote({summary: '', status: 'completed'}, {name: 'Bash', input: {command: 'ls'}}),
  notBg: B.parseBgSummary('Agent "x" completed'),
}));
""")
        self.assertEqual(out["fail"], {"text": "后台命令失败：Run tests (x)（退出码 2）", "tone": "err"})
        self.assertEqual(out["nz"], {"text": "后台命令失败：build（退出码 1）", "tone": "err"})
        self.assertEqual(out["killed"], {"text": "后台命令已停止：server", "tone": "warn"})
        self.assertEqual(out["nodesc"], {"text": "后台命令已结束：后台命令", "tone": "ok"})
        self.assertEqual(out["cards"], [{"text": "后台失败（退出码 1）", "tone": "err"}, {"text": "后台已停止", "tone": "warn"}])
        self.assertFalse(out["agent"] or out["agentStopped"] or out["bashWithResult"] or out["fgBash"])
        self.assertTrue(out["bashNoSummary"])
        self.assertIsNone(out["notBg"])


if __name__ == "__main__":
    unittest.main()
