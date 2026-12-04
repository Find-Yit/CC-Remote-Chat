// 用户消息里的「粘贴的内容」（纯函数；SPEC §7「粘贴的内容」）：Claude Code CLI 2.1.336 起，长粘贴在 transcript 的用户消息里写成
//   "<前面的文字>\n\n<pasted_content id=\"3aab\">\n<粘贴的原文>\n</pasted_content id=\"3aab\">\n<后面的文字>"
// （结束标签也带 id；真机样例见 fixtures/transcript_pasted_bg_2_1_336.jsonl）。界面上显示成可折叠的「粘贴的内容」块；
// 条目的 text 存去掉标签后的纯文字（粘贴原文接在前后文字之间）——↑/↓ 历史、左侧小格子、复制、查找、待出现消息的对账都按它。

const RE = /<pasted_content(?:\s+id="([^"<>]{0,64})")?\s*>\n?([\s\S]*?)\n?<\/pasted_content(?:\s+id="[^"<>]{0,64}")?\s*>/g;

export function hasPasted(text) {
  return typeof text === 'string' && text.includes('<pasted_content');
}

/** → [{type:'text', text} | {type:'paste', id, text}]（按原顺序；没有粘贴块时只有一个 text 段） */
export function splitPasted(text) {
  const t = String(text ?? '');
  const out = [];
  let last = 0;
  RE.lastIndex = 0;
  let m;
  while ((m = RE.exec(t))) {
    if (m.index > last) out.push({ type: 'text', text: t.slice(last, m.index) });
    out.push({ type: 'paste', id: m[1] || null, text: m[2] });
    last = RE.lastIndex;
  }
  if (last < t.length || !out.length) out.push({ type: 'text', text: t.slice(last) });
  return out;
}

/** 去掉标签后的纯文字（粘贴原文接在前后文字之间，首尾空白去掉） */
export function plainPasted(text) {
  return splitPasted(text).map((x) => x.text).join('').trim();
}

/** 「粘贴的内容」块头部的统计：{lines, chars}（字数按 Unicode 字符数） */
export function pasteStats(text) {
  const t = String(text ?? '').replace(/\n+$/, '');
  return { lines: t ? t.split('\n').length : 0, chars: [...t].length };
}

export function pasteLabel(text) {
  const st = pasteStats(text);
  return st.lines + ' 行 · ' + st.chars + ' 字';
}

/** 用户条目：有粘贴块时 → {text: 纯文字, segs: 去掉空文字段后的分段}；没有 → null */
export function normalizeUserText(text) {
  if (!hasPasted(text)) return null;
  const segs = splitPasted(text);
  if (!segs.some((x) => x.type === 'paste')) return null;
  const keep = segs.map((x) => (x.type === 'text' ? { type: 'text', text: x.text.trim() } : x)).filter((x) => x.type === 'paste' || x.text);
  return { text: plainPasted(text), segs: keep };
}
