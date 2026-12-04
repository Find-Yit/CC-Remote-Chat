// 相对路径文件 chip 的候选位置（docs/SPEC_V2_TUI.md §10.3 / §10.10）——纯函数，不碰 DOM、不发请求（node 单测 tests/test_pathfind.py）。
// 背景：claude 在会话里常常 cd 到子目录干活，回复里写的相对路径（`phase2/x/report.md`）未必是相对会话目录的；
// 按默认基准解析不存在时，在这里给出的候选里找第一个存在的（本机 chip 渲染时 / 服务器 chip 点了以后由调用方去 stat）。
// 候选顺序（去重、不含主路径、最多 MAX_CANDIDATES 个）：
//   1. 这条 chip 所在条目自己的 cwd（及工具结果条目的 cwd）+ 相对路径；
//   2. 会话目录：当前的会话 cwd（最近条目的 cwd）、会话启动目录 meta.cwd（可能是 ~/…）+ 相对路径；
//   3. transcript 里出现过的、以 "/" + 相对路径 结尾的绝对路径（最近的条目先扫，有字符上限）；
//   4. transcript 里出现过的其它 cwd（最近出现的优先）+ 相对路径。

export const MAX_CANDIDATES = 24;        // 一次最多查这么多个候选（本机 /local/stat、服务器 /srvfile/stat 都 ≤200）
export const MAX_SUFFIX_HITS = 12;       // 第 3 类最多取这么多个
export const SCAN_CHARS = 3000000;       // 第 3 类最多扫描这么多字符（长会话不卡 UI）
export const MAX_CWDS = 64;              // 记住最近的这么多个不同 cwd

const POSITION_SUFFIX = /:\d+(?::\d+|-\d+)?$/;
// 路径往左找起点时的硬边界（换行 / 引号 / 括号 / 等号 / 逗号分号冒号 / 中文标点）；空格是软边界（路径里可能有空格）
const HARD = /[\n\r\t\v\f"'`<>()[\]{}=,;:|&*?　-〿！-／：-＠［-｀｛-･]/;
// 「接着还是路径」的字符（判断相对路径末尾是不是段边界）
const CONT = /[\p{L}\p{M}\p{N}_\-/@+$~#%]/u;
// 路径起点 "/" 前面不能紧挨着这些（否则是某一段的中间，比如 xa/b.sh 里的 a/b.sh 不算）
const WORDISH = /[A-Za-z0-9._\-~$]/;
const MAX_BACK = 1024;                   // 往左最多找这么多字符
const MAX_SPACES = 4;                    // 带空格的路径最多含这么多个空格

/** 规范化：去掉 . 段与多余的 /，处理 ..（绝对路径不越过根） */
export function normalize(p) {
  const abs = p.startsWith('/');
  const parts = [];
  for (const seg of p.split('/')) {
    if (!seg || seg === '.') continue;
    if (seg === '..') { if (parts.length && parts[parts.length - 1] !== '..') parts.pop(); else if (!abs) parts.push('..'); continue; }
    parts.push(seg);
  }
  return (abs ? '/' : '') + parts.join('/');
}

/** 相对路径按 cwd 解析（cwd 也可以是 ~ 开头，交给后端展开） */
export function resolvePath(raw, cwd) {
  const p = String(raw ?? '').trim();
  if (!p) return '';
  if (p.startsWith('/')) return normalize(p);
  if (p === '~' || p.startsWith('~/')) return '~' + (normalize(p.slice(1)) || '');
  const base = String(cwd || '').replace(/\/+$/, '');
  if (!base) return p;
  if (base === '~' || base.startsWith('~/')) return '~' + normalize(base.slice(1) + '/' + p);
  return normalize(base + '/' + p);
}

/** 相对路径（不以 / 或 ~ 开头）才需要找候选 */
export function isRelative(p) {
  const s = String(p ?? '').trim();
  return !!s && !s.startsWith('/') && s !== '~' && !s.startsWith('~/');
}

/** 用于在文本里匹配的相对路径：去掉 :行号、./ 与多余的 /；含 .. 的（规范化后仍以 .. 开头）不做后缀匹配 → '' */
export function suffixKey(rel) {
  let s = String(rel ?? '').trim().replace(POSITION_SUFFIX, '');
  if (!isRelative(s)) return '';
  s = normalize(s);
  if (!s || s === '..' || s.startsWith('../')) return '';
  return s;
}

/**
 * 文本里以 "/" + rel 结尾的绝对路径（或 ~/…），按出现位置从后往前，追加到 out（去重），最多 max 个；返回 out。
 * rel 必须已经是 suffixKey 的结果。要求：
 *   - rel 前面是 "/"（所以 `a/b.sh` 不会匹配 `/x/xa/b.sh`），后面是段边界（文本结尾 / 不是路径字符；`.` 后面再跟路径字符不算，
 *     比如 b.sh.bak；rel 以 ASCII 结尾时紧跟的中日韩文字算边界，比如「…/b.sh里」）；
 *   - 起点：往左到硬边界（换行、引号、括号、= , ; : 、中文标点…）为止，其中前一个字符是开头 / 空格 / 非 ASCII 单词字符的
 *     "/" 或 "~/"；有不含空格的起点就只取最左边那个，没有时才认带空格的（最多 MAX_SPACES 个空格，近的两个）；
 *     "//" 开头的（URL）不算。
 */
export function suffixMatches(text, rel, out = [], max = MAX_SUFFIX_HITS) {
  const src = String(text ?? '');
  if (!rel || !src || out.length >= max) return out;
  const needle = '/' + rel;
  const asciiEnd = /[A-Za-z0-9]$/.test(rel);   // 以 ASCII 结尾（如 .sh）时，紧跟的中文字不算路径的一部分（「…/b.sh里」）
  let from = src.length;
  while (from > 0 && out.length < max) {
    const idx = src.lastIndexOf(needle, from - 1);
    if (idx < 0) break;
    from = idx;
    const end = idx + needle.length;
    const c = src[end];
    if (c !== undefined && !(asciiEnd && c > '\u2e7f') && (CONT.test(c) || (c === '.' && src[end + 1] !== undefined && CONT.test(src[end + 1])))) continue;
    for (const head of pathHeads(src, idx)) {
      const full = normalize(head.startsWith('~') ? head.slice(1) + needle : head + needle);
      const p = head.startsWith('~') ? '~' + full : full;
      if (!out.includes(p)) out.push(p);
      if (out.length >= max) break;
    }
  }
  return out;
}

/** src[idx] 是 "/"：它左边能作为绝对路径开头的取法。有不含空格的就只用它；没有时才认带空格的（近的在前） */
function pathHeads(src, idx) {
  let start = idx;
  while (start > 0 && idx - start < MAX_BACK && !HARD.test(src[start - 1])) start--;
  const seg = src.slice(start, idx);
  const plain = [];
  const spaced = [];
  let spaces = 0;
  const last = seg[seg.length - 1];
  if (!last || last === ' ') plain.push('');   // "/" + rel 本身就是开头（前面是硬边界 / 空格）
  for (let p = seg.length - 1; p >= 0; p--) {
    const ch = seg[p];
    if (ch === ' ') { if (++spaces > MAX_SPACES) break; continue; }
    const tilde = ch === '~' && (p + 1 === seg.length || seg[p + 1] === '/');
    if (ch !== '/' && !tilde) continue;
    const prev = p > 0 ? seg[p - 1] : '';
    if (prev && prev !== ' ' && WORDISH.test(prev)) continue;          // 在某一段中间（xa/b.sh 里的 /b.sh 之类）
    if (prev === '/' || (ch === '/' && seg[p + 1] === '/')) continue;   // "//"（URL 之类）
    (spaces ? spaced : plain).push(seg.slice(p));
  }
  // 不含空格的只取最左边的那个（「/mnt/数据/实验」里 "/实验" 也像开头，但最长的才是）；带空格的取最近的两个
  return plain.length ? [plain[plain.length - 1]] : spaced.slice(0, 2);
}

/**
 * 候选列表（不含主路径 primary，去重，最多 max 个）：
 *   rel        chip 里的相对路径（可带 :行号）
 *   primary    已经按默认基准解析出的主路径（会先单独查，这里排除）
 *   entryCwds  条目自己的 cwd（条目 / 工具结果条目），按优先级
 *   sessionCwds 会话目录（当前会话 cwd、meta.cwd）
 *   texts      () => 可迭代的字符串（最近的在前），只在需要第 3 类时才调用
 *   cwds       transcript 里出现过的 cwd（最近的在前）
 */
export function pathCandidates({ rel, primary = '', entryCwds = [], sessionCwds = [], texts = null, cwds = [], max = MAX_CANDIDATES,
  scanChars = SCAN_CHARS, maxHits = MAX_SUFFIX_HITS } = {}) {
  const raw = String(rel ?? '').trim().replace(POSITION_SUFFIX, '');
  if (!isRelative(raw)) return [];
  const out = [];
  const seen = new Set([primary]);
  const add = (p) => {
    if (!p || out.length >= max || seen.has(p)) return;
    if (!(p.startsWith('/') || p === '~' || p.startsWith('~/'))) return;   // 只要绝对路径 / ~/…
    seen.add(p);
    out.push(p);
  };
  const base = (cwd) => (typeof cwd === 'string' && cwd && (cwd.startsWith('/') || cwd === '~' || cwd.startsWith('~/')) ? resolvePath(raw, cwd) : '');
  for (const c of entryCwds) add(base(c));
  for (const c of sessionCwds) add(base(c));
  const key = suffixKey(raw);
  if (key && typeof texts === 'function' && out.length < max) {
    const hits = [];
    let budget = scanChars;
    for (const t of texts()) {
      if (budget <= 0 || hits.length >= maxHits) break;
      if (typeof t !== 'string' || !t) continue;
      const chunk = t.length > budget ? t.slice(0, budget) : t;
      budget -= chunk.length;
      if (chunk.includes('/' + key)) suffixMatches(chunk, key, hits, maxHits);
    }
    for (const p of hits) add(p);
  }
  for (const c of cwds) add(base(c));
  return out;
}

// ---------------------------------------------------------------- transcript 里的文字（第 3 类的扫描来源）

const SKIP_KEYS = new Set(['el', 'data', 'signature', 'source', 'base64', 'imageBlocks', 'block', 'type', 'id', 'tool_use_id']);

/** 把任意 JSON 值里的字符串（深度 ≤ depth）交给 push；图片块与 base64 字段跳过 */
export function valueStrings(v, push, depth = 4) {
  if (typeof v === 'string') { if (v) push(v); return; }
  if (!v || typeof v !== 'object' || depth <= 0) return;
  if (Array.isArray(v)) { for (const x of v) valueStrings(x, push, depth - 1); return; }
  if (v.type === 'image') return;
  for (const k of Object.keys(v)) if (!SKIP_KEYS.has(k)) valueStrings(v[k], push, depth - 1);
}

/** 时间线条目（render.js 的 item）里可能写着路径的文字：消息 / 思考 / 系统行原文 / 命令与输出 / 工具参数与结果 / 子代理结束通知 */
export function itemStrings(item, push) {
  if (!item || typeof item !== 'object') return;
  for (const k of ['text', 'detail', 'command', 'output', 'desc']) if (typeof item[k] === 'string' && item[k]) push(item[k]);
  if (item.kind === 'tool') {
    valueStrings(item.input, push, 3);
    valueStrings(item.result, push, 3);
    valueStrings(item.structured, push, 2);
  }
  if (item.note && typeof item.note === 'object') {
    if (typeof item.note.result === 'string') push(item.note.result);
    if (typeof item.note.summary === 'string') push(item.note.summary);
  }
}

/**
 * 会话里的文字，最近的在前：主时间线条目（从后往前）→ 子代理缓存的条目（每个子代理从后往前）。
 * root = 会话（render.js 的 s）；extra = 另一个视图（子代理抽屉）的 items，先扫它。
 */
export function* sessionStrings(root, extra = null) {
  const buf = [];
  const push = (t) => buf.push(t);
  const lists = [];
  if (extra && Array.isArray(extra.items) && extra !== root) lists.push(extra.items);
  if (root && Array.isArray(root.items)) lists.push(root.items);
  for (const items of lists) {
    for (let i = items.length - 1; i >= 0; i--) {
      itemStrings(items[i], push);
      while (buf.length) yield buf.shift();
    }
  }
  const subs = root && root.subagents instanceof Map ? [...root.subagents.values()] : [];
  for (const a of subs) {
    const es = a && Array.isArray(a.entries) ? a.entries : [];
    for (let i = es.length - 1; i >= 0; i--) {
      const e = es[i];
      valueStrings(e && e.message && e.message.content, push, 4);
      while (buf.length) yield buf.shift();
    }
  }
}

/** 记一个出现过的 cwd（绝对路径），seen = Map(cwd -> 出现次数)，按最近出现排序；超过 MAX_CWDS 丢掉最久没出现的 */
export function noteCwd(seen, cwd) {
  if (!(seen instanceof Map) || typeof cwd !== 'string' || !cwd.startsWith('/')) return;
  const n = seen.get(cwd) || 0;
  seen.delete(cwd);
  seen.set(cwd, n + 1);
  if (seen.size > MAX_CWDS) seen.delete(seen.keys().next().value);
}

/** 出现过的 cwd，最近的在前 */
export function recentCwds(seen) {
  return seen instanceof Map ? [...seen.keys()].reverse() : [];
}
