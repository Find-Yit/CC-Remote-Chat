// Codex 任务（codexd）可视化的纯函数（docs/SPEC_V2_TUI.md §17.5；node 单测 tests/test_codex_ui.py）。
// 不碰 DOM、不发请求、不 import 任何模块：数据进来（SSE kind=codex 的 summary / entries、GET 的结果），算出要显示什么。
//   - 任务缓存：applyCodexEvent / setCodexDetail / taskComplete / anchorIndex（每个会话 s.codex = Map(key → task)）
//   - 状态：statusOf（中文、配色级别、是否在跑 / 已结束 / 失联）、trayModel（托盘胶囊，不算已移除的）、isHidden（从托盘列表移除）、
//           codexCounts、pendingAsks
//   - 文案：stripShell（去掉 bash -lc '…' 外壳）、cmdLabel、reasoningTitle、firstSentence、liveActivity（一行实时动态）、
//           effortInfo（effort 文字：high / low …）、contextUsage（上下文圆环）、byLabel（谁发的）、ctlToast、composerState（输入框按钮）
//   - 时间线：CodexTimeline（按轮分段、命令配对、连续工作合组、插话「等 Codex 读到」、提问与回答配对）、visibleRows（整轮折叠 /
//             进行中尾部只显示一行实时动态）、groupText（"运行了 3 条命令、改了 1 个文件"）、parseDiff（unified diff → hunks）
// 参考 T3 Code（MIT）的工作日志：进行中一行实时活动、结束后整轮折叠成「工作了 3m12s」、插话「等 Codex 读到」；
// Orca 的 Worker Dock：一个胶囊 +「最差状态」的点、提问钉在协调者输入框上方。调研笔记见提交说明。

// ------------------------------------------------------------------ 基础

// waiting_approval：通用版 codexd 的 Codex 在等用户审批（SPEC §17.8）
export const ACTIVE_STATUSES = ['starting', 'running', 'waiting_answer', 'waiting_job', 'waiting_approval'];
export const ENDED_STATUSES = ['done', 'blocked', 'failed', 'stopped', 'lost'];
export const STATUS_TEXT = {
  starting: '启动中', running: '在干活', waiting_answer: '等回答', waiting_job: '等作业', waiting_approval: '等你审批',
  done: '已完成', blocked: '受阻', failed: '失败', stopped: '已停止', lost: '失联',
};
/** 配色级别：ask = 等回答 / 等你审批（琥珀）、err = 出错 / 失联（红）、run = 在跑（动画）、ok = 完成（绿）、idle = 停止 / 未知（灰） */
export const LEVEL_RANK = { ask: 0, err: 1, run: 2, ok: 3, idle: 4 };

const isNum = (v) => typeof v === 'number' && Number.isFinite(v);
const str = (v) => (v == null ? '' : String(v));

/** ISO 时间（带时区）/ Unix 秒 → Unix 秒；取不到 → null */
export function toSec(v) {
  if (isNum(v)) return v;
  if (typeof v === 'string' && v) {
    const t = Date.parse(v);
    return Number.isFinite(t) ? t / 1000 : null;
  }
  return null;
}

/** 计时："12s" / "3m05s" / "1h02m"（与子代理托盘一致） */
export function fmtElapsed(sec) {
  if (!isNum(sec)) return '';
  sec = Math.max(0, Math.floor(sec));
  if (sec < 60) return sec + 's';
  const m = Math.floor(sec / 60), r = sec % 60;
  if (m < 60) return m + 'm' + String(r).padStart(2, '0') + 's';
  return Math.floor(m / 60) + 'h' + String(m % 60).padStart(2, '0') + 'm';
}

/** 年龄（托盘行右侧）："刚刚" / "3 分钟" / "2 小时" / "3 天" */
export function fmtAge(sec) {
  if (!isNum(sec)) return '';
  if (sec < 60) return '刚刚';
  if (sec < 3600) return Math.floor(sec / 60) + ' 分钟';
  if (sec < 86400) return Math.floor(sec / 3600) + ' 小时';
  return Math.floor(sec / 86400) + ' 天';
}

/** 25000 → 25k、475000 → 475k、1200000 → 1.2M */
export function fmtTok(n) {
  if (!isNum(n)) return '—';
  const a = Math.abs(n);
  const trim = (v) => String(v).replace(/\.0$/, '');
  if (a >= 1e6) return trim((n / 1e6).toFixed(a >= 1e7 ? 0 : 1)) + 'M';
  if (a >= 1e3) return trim((n / 1e3).toFixed(a >= 1e5 ? 0 : 1)) + 'k';
  return String(Math.round(n));
}

export function clip(s, n) {
  s = str(s);
  return s.length > n ? s.slice(0, n) + '…' : s;
}

// ------------------------------------------------------------------ 状态

/** 算「在跑」的状态（等回答单独算） */
export const RUN_STATUSES = ['starting', 'running', 'waiting_job'];

/**
 * 摘要 → {status, text, level, active, ended, stale, frozen, running, asking, approving, approvals}
 * 口径与后端 meta.codex 一致（SPEC §17.4 / §17.8）：stale 只看 summary.stale；
 *   approving = 没失联、没结束 且（status == waiting_approval 或有待批的审批请求）；approvals = 待批请求条数；
 *   asking = 没失联、没结束 且（status == waiting_answer、有待答提问，或 approving）——「在等你」；
 *   running = 没失联、不在等你、status ∈ starting/running/waiting_job。
 * frozen = summary.tracking === false（后端已不再跟踪：会话退出 / 连接关闭，数据停在最后一次读到的样子）且任务没结束：
 *   显示「不再跟踪（数据已冻结）」，不算在跑 / 等回答 / 失联（状态不可信，也发不了操作）。
 */
export function statusOf(sum) {
  const status = sum && typeof sum.status === 'string' ? sum.status : '';
  const active = ACTIVE_STATUSES.includes(status);
  const ended = ENDED_STATUSES.includes(status);
  const frozen = !!(sum && sum.tracking === false) && !ended;
  const stale = !frozen && !ended && !!(sum && sum.stale);   // 后端只对未结束的任务标 stale；已结束的以结束状态为准
  const asks = sum && Array.isArray(sum.pending_questions) ? sum.pending_questions.length : 0;
  const nap = sum && Array.isArray(sum.pending_approvals) ? sum.pending_approvals.length : 0;
  const live = !stale && !frozen && !ended;
  const approving = live && (status === 'waiting_approval' || nap > 0);
  const asking = live && (status === 'waiting_answer' || asks > 0 || approving);
  const running = !stale && !frozen && !asking && RUN_STATUSES.includes(status);
  let text = STATUS_TEXT[status] || status || '未知';
  if (frozen) text = '不再跟踪（数据已冻结）';
  else if (stale) text = '可能失联';
  else if (approving) text = '等你审批';
  let level;
  if (frozen) level = 'idle';
  else if (stale) level = 'err';
  else if (asking) level = 'ask';
  else if (status === 'failed' || status === 'blocked' || status === 'lost') level = 'err';
  else if (active) level = 'run';
  else if (status === 'done') level = sum && sum.outcome && !/^succe/i.test(String(sum.outcome)) ? 'err' : 'ok';
  else level = 'idle';
  if (status === 'done' && level === 'err') text = '已完成（' + String(sum.outcome) + '）';
  return { status, text, level, active, ended, stale, frozen, asking, running, approving, approvals: approving ? nap : 0 };
}

/** 一组任务的「最差状态」：等回答 > 出错 > 在跑 > 完成 > 其它 */
export function worstLevel(sums) {
  let best = null;
  for (const s of sums || []) {
    const l = statusOf(s).level;
    if (best == null || LEVEL_RANK[l] < LEVEL_RANK[best]) best = l;
  }
  return best;
}

/** 会话里的任务计数（侧栏 / 托盘；与后端 meta.codex 同一口径）：running = 在跑（含启动中、等作业），waiting = 在等你（等回答或
 *  等审批的任务数），approving = 其中等审批的任务数，approvals = 待批的审批请求条数（后端 meta.codex.approvals），
 *  lost = 可能失联（心跳超时，不算在跑），frozen = 不再跟踪，failed = 失败 / 受阻 / 失联 / 没成功的完成 */
export function codexCounts(sums) {
  let running = 0, waiting = 0, approving = 0, approvals = 0, failed = 0, lost = 0, frozen = 0, done = 0, total = 0;
  for (const s of sums || []) {
    if (!s) continue;
    total++;
    const st = statusOf(s);
    if (st.frozen) frozen++;
    else if (st.stale) lost++;
    else if (st.asking) {
      waiting++;
      if (st.approving) { approving++; approvals += st.approvals; }
    } else if (st.running) running++;
    else if (st.level === 'err') failed++;
    else if (st.status === 'done') done++;
  }
  return { running, waiting, approving, approvals, failed, lost, frozen, done, total };
}

/**
 * 侧栏用的计数：本地缓存里有任务就按本地摘要算，否则用会话 meta.codex（后端没有任务时发 null；
 * 前端 meta 是展开合并的，null 会盖掉旧计数 → 标记消失）。store = s.codex（Map），meta = s.meta
 */
export function sessionCodexCounts(store, meta) {
  if (store && store.size) {
    const sums = [];
    for (const t of store.values()) if (t && t.summary) sums.push(t.summary);
    if (sums.length) return codexCounts(sums);
  }
  const c = meta && meta.codex;
  return c && typeof c === 'object' ? c : null;
}

/**
 * 用户在托盘里「从列表移除」了这个任务、且之后没有变化（SPEC §17.4 / §17.5）→ true（托盘不列它）。
 * summary.hidden = {seq, total}（移除时最后一条记录的 seq 与记录总数；后端 codex_hidden）：
 *   - 任务必须仍是已结束（ended）或不再跟踪（frozen）：又跑起来 / 在问 / 可能失联 → 重新出现；
 *   - 有 seq 时比 seq（codexd 的 seq 在任务内严格递增，跨重连 / app 重启 / 后端重读都稳定）：相等才算没变化，
 *     变大 = 有了新记录，变小 = feed 被替换过 → 重新出现；
 *   - feed 没有 seq 时退回比记录总数：total 变大 → 重新出现。
 * 用记录的序号 / 条数而不是时间戳比较，不受服务器与本机时钟偏差影响。不用 gen：gen 是本机后端给任务对象的编号，
 * agent 重连、app 重启都会重新编号，用它会让已移除的任务每次重连后又冒出来。
 */
export function isHidden(sum) {
  const h = sum && sum.hidden;
  if (!h || typeof h !== 'object') return false;
  const st = statusOf(sum);
  if (!st.ended && !st.frozen) return false;
  if (isNum(h.seq) && isNum(sum.last_seq)) return sum.last_seq === h.seq;
  if (isNum(h.seq) !== isNum(sum.last_seq)) return false;    // 一边有 seq、一边没有：内容对不上，显示出来
  return isNum(h.total) && isNum(sum.total) && sum.total <= h.total;
}

/** 托盘胶囊：{text, level, counts}；没有（没被移除的）任务 → null */
export function trayModel(sums) {
  const list = (sums || []).filter((s) => s && !isHidden(s));
  if (!list.length) return null;
  const c = codexCounts(list);
  const parts = [];
  if (c.approving) parts.push(c.approving + ' 个等你审批');
  if (c.waiting - c.approving) parts.push((c.waiting - c.approving) + ' 个等你回答');
  if (c.running) parts.push(c.running + ' 个在跑');
  if (c.failed) parts.push(c.failed + ' 个出错');
  if (c.lost) parts.push(c.lost + ' 个可能失联');
  if (c.frozen) parts.push(c.frozen + ' 个不再跟踪');
  if (!parts.length) parts.push(c.done === c.total ? c.total + ' 个已完成' : c.total + ' 个任务');
  return { text: 'Codex · ' + parts.join(' · '), level: worstLevel(list), counts: c };
}

/** 任务排序：等审批 > 等回答 > 在跑 > 其它；同级按 updated_at 倒序 */
export function sortTasks(tasks) {
  const rank = (t) => { const st = statusOf(t.summary); return st.approving ? 0 : st.asking ? 1 : st.active ? 2 : 3; };
  return [...tasks].filter((t) => t && t.summary).sort((a, b) => rank(a) - rank(b)
    || (toSec(b.summary.updated_at) || 0) - (toSec(a.summary.updated_at) || 0)
    || String(a.key).localeCompare(String(b.key)));
}

/** 摘要里的待答提问（规整过的） */
export function pendingQuestions(sum) {
  const list = sum && Array.isArray(sum.pending_questions) ? sum.pending_questions : [];
  return list.filter((q) => q && typeof q === 'object' && q.qid).map((q) => ({
    qid: String(q.qid), question: str(q.question), options: Array.isArray(q.options) ? q.options.map(str) : [],
    recommend: q.recommend == null ? null : str(q.recommend), why: str(q.why), impact: str(q.impact),
    blocking: q.blocking !== false, from_subagent: !!q.from_subagent, asked_at: toSec(q.asked_at),
    source: q.source == null ? null : str(q.source),   // 'requestUserInput' = Codex 官方提问（§17.8）
  }));
}

// ------------------------------------------------------------------ 审批（通用版 codexd，SPEC §17.8）

/** 决定的按钮文字：accept = 批准、acceptForSession = 本会话都批准、decline = 拒绝、cancel = 拒绝并打断本轮；未知值原样显示 */
export const DECISION_TEXT = { accept: '批准', acceptForSession: '本会话都批准', decline: '拒绝', cancel: '拒绝并打断本轮' };
const DECISION_TITLE = {
  accept: '只批准这一次',
  acceptForSession: '批准，并且这个 Codex 会话里同类请求以后都自动批准（由 Codex 自己记住，不是本程序）',
  decline: '不批准：Codex 会收到拒绝，接着换别的做法',
  cancel: '不批准，并打断 Codex 正在进行的这一轮',
};

/** 摘要里的待批审批请求（规整过的） */
export function pendingApprovals(sum) {
  const list = sum && Array.isArray(sum.pending_approvals) ? sum.pending_approvals : [];
  return list.filter((a) => a && typeof a === 'object' && a.aid).map((a) => ({
    aid: String(a.aid), method: str(a.method), text: str(a.text), command: a.command == null ? '' : str(a.command), cwd: str(a.cwd),
    reason: str(a.reason), changes: Array.isArray(a.changes) ? a.changes.filter((c) => c && c.path).map((c) => ({ path: str(c.path), kind: str(c.kind || 'update') })) : [],
    diff: str(a.diff), permissions: a.permissions == null ? null : a.permissions, message: str(a.message),
    decisions: Array.isArray(a.decisions) ? a.decisions.map(str).filter(Boolean) : [],
    thread_id: str(a.thread_id), from_subagent: !!a.from_subagent, asked_at: toSec(a.asked_at),
  }));
}

/** 审批请求是哪一类：cmd（执行命令）/ file（改文件）/ perm（要更多权限）/ mcp（MCP 工具在问）/ other */
export function approvalKind(a) {
  const m = str(a && a.method);
  if (/commandExecution|execCommand|exec/i.test(m) || (a && a.command)) return 'cmd';
  if (/fileChange|applyPatch|patch/i.test(m) || (a && a.changes && a.changes.length)) return 'file';
  if (/permission/i.test(m)) return 'perm';
  if (/mcp|elicitation/i.test(m)) return 'mcp';
  return 'other';
}

export const APPROVAL_TITLE = { cmd: '要执行命令', file: '要改文件', perm: '要更多权限', mcp: 'MCP 工具在问', other: '请求批准' };

/** 一行说明（钉卡 / 托盘 / 实时动态）：命令 / 改动的文件 / MCP 消息 / 原始摘要 */
export function approvalLine(a, n = 100) {
  if (!a) return '';
  if (a.command) return '执行 ' + cmdLabel(a.command, n);
  if (a.changes && a.changes.length) {
    const fs = a.changes;
    return '改动 ' + fs.slice(0, 3).map((f) => baseName(f.path)).join('、') + (fs.length > 3 ? ' 等 ' + fs.length + ' 个文件' : '');
  }
  if (a.message) return clip(a.message.replace(/\s+/g, ' ').trim(), n);
  if (a.permissions != null && a.permissions !== '') {
    const pt = typeof a.permissions === 'string' ? a.permissions : (() => { try { return JSON.stringify(a.permissions); } catch (_) { return ''; } })();
    if (pt) return '权限 ' + clip(pt.replace(/\s+/g, ' '), n);
  }
  return clip(str(a.text || a.method || a.aid).replace(/\s+/g, ' ').trim(), n);
}

/** 权限请求的可读文字（permissions 可能是对象 / 列表 / 字符串） */
export function permText(p) {
  if (p == null || p === '') return '';
  if (typeof p === 'string') return p;
  try { return JSON.stringify(p, null, 2).slice(0, 4000); } catch (_) { return String(p); }
}

/**
 * 审批卡的按钮（只由用户点击触发，绝不自动批准——哪怕只有一个选项）：按请求给的 decisions 顺序，
 * [{decision, label, title, tone: primary|ghost|danger}]；没有 decisions → []（卡片只显示「等驱动给出可选项」）
 */
export function approvalButtons(a) {
  const out = [];
  const seen = new Set();
  for (const d of (a && a.decisions) || []) {
    if (!d || seen.has(d)) continue;
    seen.add(d);
    const tone = d === 'accept' ? 'primary' : d === 'cancel' || d === 'decline' ? 'danger' : 'ghost';
    out.push({ decision: d, label: DECISION_TEXT[d] || d, title: DECISION_TITLE[d] || ('决定：' + d), tone });
  }
  return out;
}

/** 会话里所有待批审批（主输入框上方的钉卡用；失联 / 不再跟踪 / 已结束的不钉），按请求时间先后 */
export function pendingApprovalAsks(tasks) {
  const out = [];
  for (const t of tasks || []) {
    if (!t || !t.summary) continue;
    const st = statusOf(t.summary);
    if (!st.approving) continue;
    for (const a of pendingApprovals(t.summary)) out.push({ key: t.key, task: t, a });
  }
  out.sort((x, y) => (x.a.asked_at || 0) - (y.a.asked_at || 0) || String(x.key).localeCompare(String(y.key)));
  return out;
}

/** 时间线里已决定的审批：「你批准了」/「你批准了（本会话都批准）」/「你拒绝了」/「你拒绝并打断了本轮」/「已失效」；by 不是用户 → 「Claude（by）批准了」 */
export function decisionText(rec) {
  const ex = rec && rec.extra && typeof rec.extra === 'object' ? rec.extra : {};
  const d = str(ex.decision);
  if (d === 'expired') return { text: '已失效', tone: 'muted' };
  const who = byLabel(ex.by).who;
  if (d === 'accept') return { text: who + '批准了', tone: 'ok' };
  if (d === 'acceptForSession') return { text: who + '批准了（本会话都批准）', tone: 'ok' };
  if (d === 'decline') return { text: who + '拒绝了', tone: 'err' };
  if (d === 'cancel') return { text: who + '拒绝并打断了本轮', tone: 'err' };
  return { text: who + '选择了「' + (d || '?') + '」', tone: 'muted' };
}

/** 某个 aid 的审批在不在 pending 里 */
export function isPendingA(sum, aid) {
  return pendingApprovals(sum).some((a) => a.aid === aid);
}

/** 提问的来源标签：Codex 官方的 requestUserInput → 「Codex 提问」；ask_commander → 「Codex 问指挥者」 */
export function questionSource(rec) {
  const ex = rec && rec.extra && typeof rec.extra === 'object' ? rec.extra : {};
  // 也接受摘要里的 pending_questions 项（{source}）
  return ex.source === 'requestUserInput' || (rec && rec.source === 'requestUserInput') ? 'Codex 提问' : null;
}

/** 会话里所有待答提问（主输入框上方的钉卡用；只看在等回答的任务：失联 / 不再跟踪 / 已结束的不钉），按提问时间先后 */
export function pendingAsks(tasks) {
  const out = [];
  for (const t of tasks || []) {
    if (!t || !t.summary) continue;
    const st = statusOf(t.summary);
    if (!st.asking || st.ended) continue;
    for (const q of pendingQuestions(t.summary)) out.push({ key: t.key, task: t, q });
  }
  out.sort((a, b) => (a.q.asked_at || 0) - (b.q.asked_at || 0) || String(a.key).localeCompare(String(b.key)));
  return out;
}

/** 提问的选项是否是推荐项：recommend 可能是 "A"、"1"、或选项全文 */
export function isRecommended(opt, rec, idx) {
  if (rec == null || rec === '') return false;
  const o = str(opt).trim(), r = str(rec).trim();
  if (!r) return false;
  if (o === r) return true;
  if (/^\d+$/.test(r)) return Number(r) === idx + 1;
  if (/^[A-Za-z]$/.test(r)) {
    const m = o.match(/^\(?([A-Za-z])[\s.、:：)）]/);
    if (m) return m[1].toUpperCase() === r.toUpperCase();
    return idx === r.toUpperCase().charCodeAt(0) - 65;   // 选项本身没写 A/B：按位置
  }
  return o.startsWith(r) && r.length >= 2;
}

// ------------------------------------------------------------------ 模型 · effort · 上下文

const EFFORT_NAME = { low: '低', medium: '中', high: '高', xhigh: '超高', minimal: '最低', none: '无', max: '最高' };

/** effort → {label（胶囊里直接写的字：已知档位统一小写，如 high / xhigh；其它原样）, title} */
export function effortInfo(effort) {
  const e = str(effort).trim();
  if (!e) return { label: '', title: '' };
  const k = e.toLowerCase();
  const name = EFFORT_NAME[k];
  const label = name ? k : e;
  return { label, title: '思考强度（reasoning effort）：' + label + (name ? '（' + name + '）' : '') };
}

/** 胶囊 tooltip：模型 · effort · profile */
export function modelTitle(sum) {
  if (!sum) return '';
  const bits = [];
  bits.push('模型：' + (sum.model || '默认'));
  const ei = effortInfo(sum.effort);
  if (ei.title) bits.push(ei.title);
  if (sum.profile) bits.push('通道：' + sum.profile);
  return bits.join('\n');
}

/** 上下文用量（tokens.last / context_window，与 T3 / Orca 同一算法）：≥80% warn、≥90% crit */
export function contextUsage(tokens) {
  const t = tokens && typeof tokens === 'object' ? tokens : null;
  const used = t && isNum(t.last) ? t.last : null;
  const win = t && isNum(t.context_window) && t.context_window > 0 ? t.context_window : null;
  if (used == null) return null;
  const pct = win ? Math.min(100, (used * 100) / win) : null;
  const level = pct == null ? '' : pct >= 90 ? 'crit' : pct >= 80 ? 'warn' : '';
  const pctText = pct == null ? '' : (pct >= 10 ? Math.round(pct) : Math.round(pct * 10) / 10) + '%';
  const total = t && isNum(t.total) ? t.total : null;
  const tip = '上下文：' + fmtTok(used) + (win ? ' / ' + fmtTok(win) + '（' + pctText + '）' : '') +
    '\n= 最近一次请求的 token 数 / 模型上下文窗口' + (total != null ? '\n本任务累计消耗 ' + fmtTok(total) + ' tokens' : '');
  return { used, win, pct, pctText, level, tip, text: fmtTok(used) + (win ? ' / ' + fmtTok(win) : '') };
}

// ------------------------------------------------------------------ 文案

const SHELL_RE = /^\s*(?:\/(?:usr\/)?(?:local\/)?bin\/)?(?:bash|sh|zsh|dash)\s+(?:-[a-zA-Z]*c)\s+/;

/** 解析一个 shell 单词（'…'、"…"、\x 与裸字符拼接，直到空白）→ {word, rest}；引号不闭合 → null */
function shellWord(s) {
  let i = 0, out = '';
  while (i < s.length && !/\s/.test(s[i])) {
    const c = s[i];
    if (c === "'") {
      const j = s.indexOf("'", i + 1);
      if (j < 0) return null;
      out += s.slice(i + 1, j);
      i = j + 1;
    } else if (c === '"') {
      i++;
      while (i < s.length && s[i] !== '"') {
        if (s[i] === '\\' && i + 1 < s.length && '"\\$`\n'.includes(s[i + 1])) {
          if (s[i + 1] !== '\n') out += s[i + 1];
          i += 2;
        } else { out += s[i]; i++; }
      }
      if (i >= s.length) return null;
      i++;
    } else if (c === '\\' && i + 1 < s.length) {
      out += s[i + 1];
      i += 2;
    } else { out += c; i++; }
  }
  return { word: out, rest: s.slice(i) };
}

/** 去掉 Codex 命令的 `/usr/bin/bash -lc '…'` 外壳（只有一个参数时）；解析不了就原样返回 */
export function stripShell(cmd) {
  const s = str(cmd);
  const m = s.match(SHELL_RE);
  if (!m) return s;
  const w = shellWord(s.slice(m[0].length));
  if (!w || w.rest.trim()) return s;
  return w.word;
}

/** 命令的一行标签：去外壳、取第一个非空行、去掉开头的 VAR=值，过长截断 */
export function cmdLabel(cmd, n = 80) {
  const s = stripShell(cmd);
  const lines = s.split('\n').map((l) => l.trim()).filter(Boolean);
  let first = lines[0] || '';
  first = first.replace(/^(?:[A-Za-z_][A-Za-z0-9_]*=(?:'[^']*'|"[^"]*"|\S*)\s+)+/, '');
  return clip(first || s.trim(), n) + (lines.length > 1 && first.length <= n ? ' …' : '');
}

/** 思考摘要的标题：第一个 **粗体**，没有就取第一行 */
export function reasoningTitle(text) {
  const t = str(text);
  const m = t.match(/\*\*([^*\n]{1,200})\*\*/);
  if (m) return m[1].trim();
  const l = t.split('\n').map((x) => x.trim()).find(Boolean) || '';
  return clip(l.replace(/^#+\s*/, ''), 120);
}

/** 第一句（完成摘要 / 回答的首句）：到第一个句号 / 问号 / 叹号 / 换行为止 */
export function firstSentence(text, n = 140) {
  const t = str(text).trim();
  if (!t) return '';
  const m = t.match(/^[\s\S]*?(?:[。！？!?](?=\s|$|[^\d])|\.(?=\s|$)|\n)/);
  return clip((m ? m[0] : t).trim(), n);
}

/** 谁发的：by = 用户 → 你；其它 → Claude（by） */
export function byLabel(by) {
  const b = str(by).trim();
  if (b === '用户') return { mine: true, who: '你' };
  // 通用版 codexd 的默认 --by 是 Claude（原版是 Opus）：不写成「Claude（Claude）」
  return { mine: false, who: b && b.toLowerCase() !== 'claude' ? 'Claude（' + b + '）' : 'Claude' };
}

export const ACTION_TEXT = {
  start: '启动任务', resume: '续接', handoff: '交接', answer: '回答', steer: '插话', queue: '排队消息',
  interrupt: '打断本轮', stop: '停止任务', rework: '返工',
};

/** 一行实时动态（任务卡 / 托盘行）：
 *  进行中 = 最近一条还没结束的命令「正在运行 …」/ 最近的说明、思考摘要标题、进度 / summary.current；
 *  结束后 = 完成摘要首句 / 错误。entries = 本地缓存的最近记录（可能为空：只有摘要时用 summary 的字段） */
export function liveActivity(sum, entries) {
  const st = statusOf(sum);
  if (!sum) return '';
  if (st.ended) {
    if (sum.error && sum.error.message) return '出错：' + firstSentence(sum.error.message, 100);
    if (sum.summary) return firstSentence(sum.summary);
    if (sum.outcome) return '结果：' + sum.outcome;
    return str(sum.current) || st.text;
  }
  if (st.frozen) return '数据已冻结' + (sum.current ? '（最后：' + clip(sum.current, 70) + '）' : '');
  if (st.stale) return '驱动心跳超过 2 分钟没更新' + (sum.current ? '：' + clip(sum.current, 80) : '');
  if (st.approving) {
    const a = pendingApprovals(sum)[0];
    if (a) return '等你批准：' + approvalLine(a, 90);
  }
  if (st.asking) {
    const q = pendingQuestions(sum)[0];
    if (q && q.question) return '在问：' + clip(q.question, 100);
  }
  if (sum.status === 'waiting_job' && sum.waiting_job) {
    const wj = sum.waiting_job;
    return '等作业 ' + str(wj.id || wj.kind || '') + (wj.expected_minutes ? '（预计 ' + wj.expected_minutes + ' 分钟）' : '');
  }
  const list = Array.isArray(entries) ? entries : [];
  const ended = new Set();
  const lim = Math.max(0, list.length - 300);
  for (let k = list.length - 1; k >= lim; k--) {
    const r = list[k];
    if (!r || typeof r !== 'object') continue;
    const ex = r.extra && typeof r.extra === 'object' ? r.extra : {};
    if (r.kind === 'turn_end' && r.actor !== 'codex_subagent') break;
    if (r.kind === 'command_end') { if (ex.item_id) ended.add(ex.item_id); continue; }
    if (r.kind === 'command_start') {
      if (!ex.item_id || !ended.has(ex.item_id)) return '正在运行 ' + cmdLabel(r.text, 70);
      continue;
    }
    if (r.kind === 'agent_message' && r.text) return firstSentence(r.text, 100);
    if (r.kind === 'reasoning' && r.text) return '思考：' + reasoningTitle(r.text);
    if (r.kind === 'tool_call' && (ex.name === 'report_progress' || ex.tool === 'progress' || ex.tool === 'report_progress') && r.text) return clip(r.text, 100);
    if (r.kind === 'file_change' && r.text) return '改了 ' + clip(baseName(r.text.split('\n')[0].replace(/^\S+\s+/, '')), 80);
  }
  return str(sum.current) || str(sum.last_progress) || st.text;
}

function baseName(p) {
  const s = str(p).replace(/\/+$/, '');
  const i = s.lastIndexOf('/');
  return i >= 0 ? s.slice(i + 1) || s : s;
}

/** 任务开始到现在 / 结束的秒数：{since（在跑时给，计时器按它走）, sec} */
export function taskElapsed(sum, now) {
  const st = statusOf(sum);
  const start = sum ? toSec(sum.started_at) : null;
  if (start == null) return { since: null, sec: null };
  if (st.active && !st.stale) return { since: start, sec: Math.max(0, now - start) };
  const end = toSec(sum.last_event_at) || toSec(sum.updated_at);
  return { since: null, sec: end != null ? Math.max(0, end - start) : null };
}

// ------------------------------------------------------------------ 输入框（插话 / 排队 / 打断 / 回答）

/**
 * 面板输入框的按钮与禁用说明。x = {sum, text, meta（按住 ⌘/Ctrl）, busy（同一任务的请求未返回）, interrupting, answerQid}
 * → {action: steer|queue|interrupt|answer|null, label, disabled, title, note（输入框整体禁用时的说明，否则 ''）, placeholder, inputDisabled}
 */
export function composerState(x) {
  const sum = x && x.sum;
  const text = str(x && x.text).trim();
  const st = statusOf(sum);
  const base = { action: null, label: '插话', disabled: true, title: '', note: '', placeholder: '', inputDisabled: true };
  if (!sum) return { ...base, note: '没有这个任务' };
  if (sum.can_ctl === false) return { ...base, note: '没找到 codexctl，只能查看', placeholder: '只能查看' };
  if (st.ended) return { ...base, note: '任务已结束（' + st.text + '），要继续请让 Claude 续接', placeholder: '任务已结束' };
  if (st.frozen) return { ...base, note: '已不再跟踪这个任务（Claude 会话已退出或连接已关闭，显示的是最后读到的数据），不能发送', placeholder: '不再跟踪' };
  if (st.stale) return { ...base, note: '任务可能已失联（驱动心跳超过 2 分钟没更新），要继续请让 Claude 续接', placeholder: '任务可能已失联' };
  if (!st.active) return { ...base, note: '任务状态未知（' + st.text + '），暂时不能发送' };
  const running = sum.status === 'running';
  const out = { ...base, inputDisabled: false };
  if (x.answerQid) {
    out.placeholder = '输入对 ' + x.answerQid + ' 的回答（Enter 发送 · Shift+Enter 换行 · Esc 退出回答）';
    Object.assign(out, { action: 'answer', label: '回答 ' + x.answerQid, disabled: !text || !!x.busy,
      title: '把这段文字作为 ' + x.answerQid + ' 的回答交给 Codex（codexctl answer --by 用户）' });
  } else if (!text) {
    out.placeholder = running ? '给 Codex 插话（Enter 插话 · ⌘Enter 排队到本轮结束后）' : '给 Codex 发消息（Enter 插话 · ⌘Enter 排队）';
    if (running) {
      Object.assign(out, { action: 'interrupt', label: x.interrupting ? '正在打断…' : '打断本轮', disabled: !!x.interrupting || !!x.busy,
        title: x.interrupting ? '已请求打断，等 Codex 结束本轮' : '打断 Codex 正在进行的这一轮（codexctl interrupt --by 用户）' });
    } else Object.assign(out, { action: 'steer', label: '插话', disabled: true, title: '先输入要对 Codex 说的话' });
  } else {
    out.placeholder = running ? '给 Codex 插话（Enter 插话 · ⌘Enter 排队到本轮结束后）' : '给 Codex 发消息（Enter 插话 · ⌘Enter 排队）';
    if (x.meta) Object.assign(out, { action: 'queue', label: '排队', disabled: !!x.busy, title: '本轮结束后发给 Codex（⌘Enter；codexctl queue --by 用户）' });
    else Object.assign(out, { action: 'steer', label: '插话', disabled: !!x.busy, title: 'Codex 会在两步之间读到（正在跑的命令结束后）；按住 ⌘ 点 = 排队（codexctl steer --by 用户）' });
  }
  if (x.busy) out.title = '上一条操作还没返回，请稍候';
  return out;
}

export const MAX_MSG = 20000;

/** 发送成功后输入框要不要清空：只有内容仍是发出去的那段（去掉首尾空白比较）才清，请求期间又改过的不动 */
export function clearAfterSend(current, sent) {
  return str(current).trim() === str(sent).trim();
}

/** 成功后的 toast 文案：{text, warning} */
export function ctlToast(action, qid, r) {
  const t = {
    steer: '已插话：Codex 会在下一步之间读到',
    queue: '已排队：本轮结束后发给 Codex',
    interrupt: '已请求打断本轮：Codex 会在当前步骤结束后停下',
    answer: '已回答 ' + (qid || '') + '：Codex 会收到这个答案',
    approve: '已提交审批决定：Codex 会收到',
  }[action] || '已发送';
  const w = r && typeof r.warning === 'string' && r.warning.trim() ? r.warning.trim() : null;
  return { text: t, warning: w };
}

// ------------------------------------------------------------------ 任务缓存（s.codex = Map(key → task)）

export const MAX_LOCAL = 5000;   // 前端每个任务最多缓存的记录数（与后端一致）
const KEY_RE = /^[0-9a-f]{6,40}$/i;

function newTask(key) {
  return { key, gen: null, summary: null, entries: [], base: 0, gap: false, loaded: false };
}

/**
 * 应用一条 SSE（data = {type:'codex', key, gen, summary, entries, start, reset} 或 {key, removed:true}）。
 * 返回 {key, removed, reset, added:[新记录], gap, anchorsChanged} 或 null（数据不对）。
 */
export function applyCodexEvent(store, d) {
  if (!store || !d || typeof d.key !== 'string' || !KEY_RE.test(d.key)) return null;
  const key = d.key;
  if (d.removed) {
    const had = store.get(key);
    store.delete(key);
    return { key, removed: true, reset: true, added: [], gap: false, anchorsChanged: !!(had && had.summary && (had.summary.anchors || []).length) };
  }
  let t = store.get(key);
  let reset = false;
  if (!t) { t = newTask(key); store.set(key, t); reset = true; }
  if (d.gen != null && t.gen != null && d.gen !== t.gen) {
    t.entries = []; t.base = 0; t.gap = false; t.loaded = false; reset = true;
  }
  if (d.gen != null) t.gen = d.gen;
  const prevAnchors = anchorSig(t.summary);
  if (d.summary && typeof d.summary === 'object') t.summary = d.summary;
  if (d.reset) { t.entries = []; t.base = isNum(d.start) ? d.start : 0; t.gap = false; t.loaded = false; reset = true; }
  const list = Array.isArray(d.entries) ? d.entries.filter((e) => e && typeof e === 'object') : [];
  let added = [];
  let gap = false;
  if (list.length) {
    const start = isNum(d.start) ? d.start : t.base + t.entries.length;
    const end = t.base + t.entries.length;
    if (!t.entries.length && (reset || start >= t.base)) {
      if (start > t.base && t.loaded) { t.gap = true; gap = true; }
      t.base = start;
      added = list;
    } else if (start <= end) added = list.slice(end - start);
    else { t.gap = true; gap = true; t.entries = []; t.base = start; added = list; }
    t.entries.push(...added);
    if (t.entries.length > MAX_LOCAL) {
      const drop = t.entries.length - MAX_LOCAL;
      t.entries.splice(0, drop);
      t.base += drop;
    }
  } else if (!reset) {
    // 只带摘要的事件（SSE 重连后的回放 entries=[]、start=total；或复查失联时重发的摘要）：
    // 后端已有的条数比本地知道的多 → 断线期间漏了记录，标 gap（面板开着就 GET 补齐，没开等打开时补）
    const sumTotal = t.summary && isNum(t.summary.total) ? t.summary.total : null;
    const known = isNum(d.start) ? d.start : sumTotal;
    if (known != null && (t.entries.length || t.loaded) && known > t.base + t.entries.length) { t.gap = true; gap = true; }
  }
  return { key, removed: false, reset, added, gap, anchorsChanged: prevAnchors !== anchorSig(t.summary) };
}

function anchorSig(sum) {
  const a = sum && Array.isArray(sum.anchors) ? sum.anchors : [];
  return a.map((x) => (x && x.tool_use_id) || '').join('|');
}

/**
 * 本地缓存的记录是否完整（否则打开面板时 GET 补齐）。
 * 后端在 reset / 首次加载时只推最后 50 条（start = total − n），所以本地可能只有尾部：
 * 头部要么 GET 过（loaded），要么本地起点不晚于后端缓存的起点 summary.base（没有 base 字段时按 0 / truncated_head 判断）。
 */
export function taskComplete(t) {
  if (!t || !t.summary) return false;
  if (t.gap) return false;
  const total = isNum(t.summary.total) ? t.summary.total : null;
  if (total == null) return t.loaded;
  const sb = isNum(t.summary.base) ? t.summary.base : null;
  const headOk = t.loaded || (sb != null ? t.base <= sb : t.base === 0 || !!t.summary.truncated_head);
  return headOk && t.base + t.entries.length >= total;
}

/** 面板 GET 从哪一条开始：后端缓存最早那条（summary.base），没有就 0 */
export function detailStart(t) {
  const sb = t && t.summary && isNum(t.summary.base) ? t.summary.base : 0;
  return Math.max(0, sb);
}

/** GET /codex/<key> 的结果（可能分页）合并进缓存：loaded = {start, entries}；GET 期间 SSE 追加的更新的记录接在后面 */
export function setCodexDetail(t, loaded, gen) {
  if (!t) return;
  const start = isNum(loaded.start) ? loaded.start : 0;
  const ents = Array.isArray(loaded.entries) ? loaded.entries.filter((e) => e && typeof e === 'object') : [];
  const end = start + ents.length;
  const tail = [];
  const curEnd = t.base + t.entries.length;
  if (curEnd > end && t.base <= end) tail.push(...t.entries.slice(end - t.base));   // 本地从 base 起是连续的：接上 GET 之后的部分
  // 下标是绝对的，按下标接上就不会重复；再按 seq 兜一次底（同一条记录 seq 相同，只留 GET 里那条）
  let lastSeq = -Infinity;
  for (const e of ents) if (isNum(e.seq) && e.seq > lastSeq) lastSeq = e.seq;
  t.entries = ents.concat(tail.filter((e) => !isNum(e.seq) || e.seq > lastSeq));
  t.base = start;
  t.gap = false;
  t.loaded = true;
  if (gen != null) t.gen = gen;
  if (t.entries.length > MAX_LOCAL) {
    const drop = t.entries.length - MAX_LOCAL;
    t.entries.splice(0, drop);
    t.base += drop;
  }
}

/** tool_use_id → [{key, action}]（Claude 时间线里哪张 Bash 卡挂哪些 Codex 任务卡） */
export function anchorIndex(store) {
  const idx = new Map();
  for (const t of store.values()) {
    const a = t.summary && Array.isArray(t.summary.anchors) ? t.summary.anchors : [];
    for (const x of a) {
      if (!x || typeof x.tool_use_id !== 'string' || !x.tool_use_id) continue;
      let l = idx.get(x.tool_use_id);
      if (!l) idx.set(x.tool_use_id, (l = []));
      if (!l.some((y) => y.key === t.key)) l.push({ key: t.key, action: str(x.action), agentId: x.agent_id || null });
    }
  }
  return idx;
}

/** 首选的锚点（「在 Claude 里定位」）：start > resume/handoff > 其它；主会话优先 */
export function primaryAnchor(sum) {
  const a = sum && Array.isArray(sum.anchors) ? sum.anchors.filter((x) => x && x.tool_use_id) : [];
  if (!a.length) return null;
  const rank = (x) => (x.action === 'start' ? 0 : x.action === 'resume' || x.action === 'handoff' ? 1 : 2) * 2 + (x.agent_id ? 1 : 0);
  return [...a].sort((x, y) => rank(x) - rank(y))[0];
}

// ------------------------------------------------------------------ diff

/** file_change 的 diff → {hunks|null, add, del, raw}：unified diff 拆成 hunks（给 tools.js renderPatch）；
 *  新建文件时 codexd 给的是文件全文（没有 @@）→ 全部当成新增行 */
export function parseDiff(text, kinds) {
  const t = str(text).replace(/\r\n?/g, '\n');
  if (!t) return { hunks: null, add: 0, del: 0, raw: '' };
  const lines = t.replace(/\n$/, '').split('\n');
  const hunks = [];
  let cur = null;
  const HUNK = /^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@/;
  let oldLeft = 0, newLeft = 0;
  for (const l of lines) {
    const m = l.match(HUNK);
    if (m) {
      cur = { oldStart: +m[1], oldLines: m[2] == null ? 1 : +m[2], newStart: +m[3], newLines: m[4] == null ? 1 : +m[4], lines: [] };
      oldLeft = cur.oldLines;
      newLeft = cur.newLines;
      hunks.push(cur);
      continue;
    }
    if (!cur) continue;   // diff --git / --- / +++ / index 等文件头
    const c = l[0];
    if (c === '\\') { cur.lines.push(l); continue; }
    if (oldLeft <= 0 && newLeft <= 0) { cur = null; continue; }   // 本 hunk 的行数已满：后面是下一个文件的文件头
    if (c === '+') { cur.lines.push(l); newLeft--; }
    else if (c === '-') { cur.lines.push(l); oldLeft--; }
    else { cur.lines.push(' ' + (c === ' ' ? l.slice(1) : l)); oldLeft--; newLeft--; }
  }
  if (hunks.length) {
    let add = 0, del = 0;
    for (const hk of hunks) for (const l of hk.lines) { if (l[0] === '+') add++; else if (l[0] === '-') del++; }
    return { hunks, add, del, raw: t };
  }
  const allAdd = Array.isArray(kinds) && kinds.length > 0 && kinds.every((k) => k === 'add' || k === 'create');
  if (allAdd) {
    return { hunks: [{ oldStart: 0, oldLines: 0, newStart: 1, newLines: lines.length, lines: lines.map((l) => '+' + l) }], add: lines.length, del: 0, raw: t };
  }
  return { hunks: null, add: 0, del: 0, raw: t };
}

/** file_change 的文件列表 [{path, kind}] */
export function fileChanges(rec) {
  const ex = rec && rec.extra && typeof rec.extra === 'object' ? rec.extra : {};
  if (Array.isArray(ex.changes) && ex.changes.length) {
    return ex.changes.filter((c) => c && c.path).map((c) => ({ path: str(c.path), kind: str(c.kind || 'update') }));
  }
  return str(rec && rec.text).split('\n').map((l) => l.trim()).filter(Boolean).map((l) => {
    const m = l.match(/^(\S+)\s+(.+)$/);
    return m ? { kind: m[1], path: m[2] } : { kind: 'update', path: l };
  });
}

// ------------------------------------------------------------------ 时间线模型

const BUBBLE_KINDS = new Set(['start', 'resume', 'handoff', 'answer', 'steer', 'queue', 'interrupt', 'stop', 'rework']);
const RED_KINDS = new Set(['error', 'usage_limit', 'circuit_open']);
const SKIP_TOOLS = new Set(['ask_commander', 'ask', 'report_done', 'done']);
/** 整轮折叠后仍然露在外面的行 */
const KEEP_TYPES = new Set(['answer', 'question', 'done', 'bubble', 'approval']);
/** 一轮结束后仍露出来的行：KEEP_TYPES + 被自动审查拒绝的（批准的跟工作过程一起折叠） */
function keepRow(row) {
  return KEEP_TYPES.has(row.type) || (row.type === 'review' && reviewInfo(row.rec).tone === 'err');
}

function extraOf(r) { return r && r.extra && typeof r.extra === 'object' ? r.extra : {}; }
function toolName(r) { const ex = extraOf(r); return str(ex.name || ex.tool); }

/** commander answer 记录对应的提问编号 */
export function answerQid(r) {
  const ex = extraOf(r);
  const q = ex.qid || ex.id || ex.question_id;
  if (q && /^Q\d+$/.test(String(q))) return String(q);
  const m = str(r && r.text).match(/^\s*(Q\d+)\b/);
  return m ? m[1] : null;
}

/** 去掉 answer 记录正文开头的 "Q1 " / "Q1：" */
export function answerText(r) {
  const ex = extraOf(r);
  if (typeof ex.answer === 'string' && ex.answer) return ex.answer;
  return str(r && r.text).replace(/^\s*Q\d+\s*[:：]?\s*/, '');
}

/**
 * 按轮分段的时间线（纯数据；codex.js 只渲染它）。push(records) 增量追加（按 seq 去重），返回 {changed:Set<round>, added:[round]}。
 * round = {id, n, why, input, start_t, end_t, ended, status, duration_ms, error, rows:[], ver, open}
 * row   = {type, ver, rec, sub, inTurn, round, …}：
 *   bubble（commander 的 start/steer/queue/interrupt/…；steer/queue 有 pending = 等 Codex 读到）、commentary、answer（final_answer）、
 *   reasoning、group（连续的命令 / 文件改动 / 工具调用：items = [{kind:'cmd'|'file'|'tool', …}]）、question（answer = 回答记录）、
 *   done、divider（上下文压缩）、sys（level = info|warn|err）、review（Codex 自动审查；同一 review_id 的 started / completed 是同一行，open = 展开理由）
 */
export class CodexTimeline {
  constructor() {
    this.rounds = [];
    this.cur = null;
    this.cmds = new Map();        // item_id → cmd 项
    this.questions = new Map();   // qid → question 行
    this.answers = new Map();     // qid → commander answer 记录
    this.approvals = new Map();   // aid → approval 行（§17.8）
    this.reviews = new Map();     // review_id → 自动审查行（started → completed 更新同一行）
    this.decisions = new Map();   // aid → approval_decision 记录（决定先于请求到达时暂存）
    this.pendingMsgs = [];        // 等 Codex 读到的插话 / 排队气泡（FIFO）
    this.tokens = null;
    this.lastSeq = null;
    this.lastTurnEndSeq = null;
    this.count = 0;
    this.nextId = 0;
  }

  push(records) {
    const changed = new Set();
    const before = this.rounds.length;
    for (const r of records || []) {
      if (!r || typeof r !== 'object') continue;
      if (isNum(r.seq)) {
        if (this.lastSeq != null && r.seq <= this.lastSeq) continue;
        this.lastSeq = r.seq;
      }
      this.count++;
      this.add(r, changed);
    }
    const added = this.rounds.slice(before);
    for (const r of added) changed.delete(r);
    return { changed, added };
  }

  newRound(n, r) {
    const ex = extraOf(r);
    const round = { id: this.nextId++, n, why: r ? str(ex.why) : '', input: r ? str(r.text) : '', inputTruncated: !!(r && ex.truncated),
      start_t: r ? toSec(r.t != null ? r.t : r.ts) : null, end_t: null, ended: false, status: null, duration_ms: null, error: null,
      rows: [], ver: 0, open: false, model: r ? str(ex.model) : '', effort: r ? str(ex.effort) : '' };
    this.rounds.push(round);
    this.cur = round;
    return round;
  }

  touch(round, changed) { round.ver++; changed.add(round); }

  addRow(round, row, changed) {
    row.ver = 0;
    row.round = round;
    row.inTurn = round.n > 0 && !round.ended;
    row.id = this.nextId++;
    round.rows.push(row);
    this.touch(round, changed);
    return row;
  }

  bump(row, changed) { row.ver++; this.touch(row.round, changed); }

  addWork(round, item, changed) {
    const last = round.rows[round.rows.length - 1];
    let g;
    if (last && last.type === 'group' && last.sub === item.sub && last.inTurn === (round.n > 0 && !round.ended)) {
      g = last;
      g.items.push(item);
      this.bump(g, changed);
    } else {
      g = this.addRow(round, { type: 'group', items: [item], sub: item.sub, rec: item.rec || item.start || item.end }, changed);
    }
    item.group = g;
    return g;
  }

  add(r, changed) {
    const kind = str(r.kind);
    const actor = str(r.actor);
    const sub = actor === 'codex_subagent';
    const ex = extraOf(r);
    if (kind === 'turn_start' && !sub) {
      const n = isNum(r.round) ? r.round : (this.cur ? this.cur.n + 1 : 1);
      this.newRound(n, r);
      return;
    }
    const round = this.cur || this.newRound(0, null);
    if (round.start_t == null) round.start_t = toSec(r.t != null ? r.t : r.ts);
    switch (kind) {
      case 'token_usage':
        if (!sub) this.tokens = ex;
        return;
      case 'turn_end': {
        if (sub) { this.addRow(round, { type: 'sys', level: 'info', rec: r, sub, text: '子代理本轮结束' + (ex.status ? '：' + ex.status : '') }, changed); return; }
        round.ended = true;
        round.status = str(ex.status) || 'completed';
        round.duration_ms = isNum(ex.duration_ms) ? ex.duration_ms : null;
        round.end_t = toSec(r.t != null ? r.t : r.ts);
        round.error = ex.error || null;
        this.lastTurnEndSeq = isNum(r.seq) ? r.seq : this.lastTurnEndSeq;
        this.touch(round, changed);
        if (round.status !== 'completed') {
          const t = /interrupt/i.test(round.status) ? '本轮被打断' : '本轮结束：' + round.status;
          const err = ex.error ? (typeof ex.error === 'string' ? ex.error : str(ex.error.message || JSON.stringify(ex.error))) : '';
          this.addRow(round, { type: 'sys', level: /interrupt/i.test(round.status) ? 'warn' : 'err', rec: r, sub, text: t + (err ? '：' + clip(err, 300) : '') }, changed);
        }
        return;
      }
      case 'deliver': {
        const deliveredAt = toSec(r.t != null ? r.t : r.ts);
        // 驱动带了送达的控制文件名（SPEC §17.7 第 3 条）→ 按 commander steer / queue 记录的 extra.file 精确匹配
        const files = Array.isArray(ex.files) ? ex.files.map(str).filter(Boolean) : [];
        if (files.length) {
          const names = new Set(files.map(baseName));
          for (let k = this.pendingMsgs.length - 1; k >= 0; k--) {
            const b = this.pendingMsgs[k];
            const f = str(extraOf(b.rec).file);
            if (!f || !names.has(baseName(f))) continue;
            this.pendingMsgs.splice(k, 1);
            b.pending = false;
            b.deliveredAt = deliveredAt;
            this.bump(b, changed);
          }
          return;
        }
        // 没有 files（§17.7 之前的旧 codexd 写的 feed）：按先后顺序匹配（优先同一种：插话 / 排队）
        const what = (str(ex.what) + ' ' + str(ex.via)).toLowerCase();
        const want = /queue|排队/.test(what) ? 'queue' : /steer|插话/.test(what) ? 'steer' : null;
        if (/answer|回答|Q\d+/i.test(what) && !want) return;
        let k = want ? this.pendingMsgs.findIndex((b) => b.action === want) : -1;
        if (k < 0) k = this.pendingMsgs.length ? 0 : -1;
        if (k >= 0) {
          const b = this.pendingMsgs.splice(k, 1)[0];
          b.pending = false;
          b.deliveredAt = deliveredAt;
          this.bump(b, changed);
        }
        return;
      }
      case 'command_start': {
        const item = { kind: 'cmd', start: r, end: null, sub, id: str(ex.item_id) };
        if (item.id) this.cmds.set(item.id, item);
        this.addWork(round, item, changed);
        return;
      }
      case 'command_end': {
        const id = str(ex.item_id);
        const item = id ? this.cmds.get(id) : null;
        if (item && !item.end) { item.end = r; this.bump(item.group, changed); return; }
        this.addWork(round, { kind: 'cmd', start: null, end: r, sub, id }, changed);
        return;
      }
      case 'file_change':
        this.addWork(round, { kind: 'file', rec: r, sub }, changed);
        return;
      case 'tool_call': {
        const name = toolName(r);
        if (SKIP_TOOLS.has(name)) return;
        this.addWork(round, { kind: 'tool', rec: r, sub, name }, changed);
        return;
      }
      case 'approval': {
        const aid = str(ex.aid) || null;
        const prev = aid ? this.approvals.get(aid) : null;
        if (prev) { prev.rec = r; this.bump(prev, changed); return; }   // 同一个 aid 重发：更新内容
        const row = this.addRow(round, { type: 'approval', aid, rec: r, sub, decision: aid ? this.decisions.get(aid) || null : null }, changed);
        if (aid) this.approvals.set(aid, row);
        return;
      }
      case 'approval_decision': {
        const aid = str(ex.aid) || null;
        if (!aid) return;
        this.decisions.set(aid, r);
        const row = this.approvals.get(aid);
        if (row) { row.decision = r; this.bump(row, changed); }
        return;
      }
      case 'question': {
        const qid = str(ex.qid) || null;
        const row = this.addRow(round, { type: 'question', qid, rec: r, sub, answer: qid ? this.answers.get(qid) || null : null }, changed);
        if (qid) this.questions.set(qid, row);
        return;
      }
      case 'agent_message':
        this.addRow(round, { type: ex.phase === 'commentary' ? 'commentary' : 'answer', rec: r, sub }, changed);
        return;
      case 'reasoning':
        this.addRow(round, { type: 'reasoning', rec: r, sub, title: reasoningTitle(r.text) }, changed);
        return;
      case 'done':
        this.addRow(round, { type: 'done', rec: r, sub }, changed);
        return;
      case 'auto_review': {
        // Codex 自带的自动审查（approvals_reviewer = auto_review，§17.8）：只显示，不算待处理、不提醒
        const rid = str(ex.review_id) || (ex.item_id ? 'item:' + str(ex.item_id) : '');
        const prev = rid ? this.reviews.get(rid) : null;
        if (prev) { prev.rec = r; this.bump(prev, changed); return; }
        const row = this.addRow(round, { type: 'review', rec: r, sub, open: false }, changed);
        if (rid) this.reviews.set(rid, row);
        return;
      }
      case 'compaction':
        this.addRow(round, { type: 'divider', rec: r, sub, text: '上下文已压缩' + (r.text ? '：' + clip(r.text, 120) : '') }, changed);
        return;
      default:
        break;
    }
    if (actor === 'commander' && BUBBLE_KINDS.has(kind)) {
      if (kind === 'answer') {
        const qid = answerQid(r);
        if (qid) {
          this.answers.set(qid, r);
          const q = this.questions.get(qid);
          if (q) { q.answer = r; this.bump(q, changed); return; }
        }
      }
      const by = ex.by != null ? str(ex.by) : '';
      const row = this.addRow(round, { type: 'bubble', action: kind, rec: r, sub: false, by, pending: kind === 'steer' || kind === 'queue' }, changed);
      if (row.pending) this.pendingMsgs.push(row);
      return;
    }
    const level = RED_KINDS.has(kind) ? 'err' : kind === 'warn' || kind === 'retry' ? 'warn' : 'info';
    this.addRow(round, { type: 'sys', level, rec: r, sub, text: sysText(r) }, changed);
  }
}

/** 系统行的文字 */
export function sysText(r) {
  const kind = str(r && r.kind);
  const ex = extraOf(r);
  const t = str(r && r.text).trim();
  switch (kind) {
    case 'state_change': return '状态：' + (ex.from ? (STATUS_TEXT[ex.from] || ex.from) + ' → ' : '') + (STATUS_TEXT[ex.to] || ex.to || t) + (ex.current ? '（' + clip(ex.current, 80) + '）' : '');
    case 'usage_limit': return '额度用完' + (t ? '：' + clip(t, 200) : '') + (ex.reset_at ? '（' + str(ex.reset_at) + ' 恢复）' : '');
    case 'circuit_open': return '连续失败，已熔断' + (t ? '：' + clip(t, 200) : '');
    case 'error': return '出错' + (t ? '：' + clip(t, 300) : '');
    case 'subagent': {
      const bits = [];
      if (ex.activity) bits.push(str(ex.activity));
      if (ex.tool) bits.push(str(ex.tool));
      if (ex.agent_path) bits.push(str(ex.agent_path));
      if (ex.model) bits.push(str(ex.model) + (ex.effort ? ' · ' + str(ex.effort) : ''));
      return '子代理' + (bits.length ? '：' + bits.join(' · ') : '') + (t && !bits.length ? '：' + clip(t, 160) : '');
    }
    case 'turn_start': return '子代理开始一轮' + (t ? '：' + clip(t, 120) : '');
    case 'tool_result': return '工具结果' + (t ? '：' + clip(t.split('\n')[0], 160) : '');
    case 'exit': return t || '驱动退出';
    case 'start': return t || '驱动启动';
    default: return t ? clip(t.split('\n')[0], 240) : kind;
  }
}

// ------------------------------------------------------------------ Codex 自动审查与策略（通用版 codexd，SPEC §17.8）

const normKey = (v) => str(v).toLowerCase().replace(/[^a-z0-9]/g, '');
const REVIEW_STATUS = {
  approved: ['已批准', 'ok'], accepted: ['已批准', 'ok'], allowed: ['已批准', 'ok'],
  denied: ['已拒绝', 'err'], declined: ['已拒绝', 'err'], rejected: ['已拒绝', 'err'],
  inprogress: ['审查中', 'info'], started: ['审查中', 'info'], pending: ['审查中', 'info'],
  timedout: ['超时', 'warn'], aborted: ['已中止', 'warn'], cancelled: ['已中止', 'warn'], canceled: ['已中止', 'warn'],
};
const RISK_TEXT = { low: '低', medium: '中', high: '高', critical: '严重' };

/**
 * feed 的 auto_review 记录 → {status, statusText, tone: ok|err|warn|info, what, text, details:[{label, value, mono}]}。
 * 驱动写的 text 是「自动审查已批准：运行 …」，这里取冒号后面的「做什么」，前面按 extra.status 重写成「Codex 自动审查已批准」。
 */
export function reviewInfo(r) {
  const ex = extraOf(r);
  const status = str(ex.status) || 'unknown';
  const hit = REVIEW_STATUS[normKey(status)];
  const statusText = hit ? hit[0] : null;
  const tone = hit ? hit[1] : 'info';
  const raw = str(r && r.text).trim().split('\n')[0];
  let what = raw;
  const m = /^\s*(?:Codex\s*)?自动审查[^：:]*[：:]\s*([\s\S]*)$/.exec(raw);
  if (m) what = m[1];
  else if (/^\s*(?:Codex\s*)?自动审查/.test(raw)) what = '';
  const files = changePaths(ex.changes);
  if (!what) {
    if (ex.command) what = '运行 ' + cmdLabel(str(ex.command), 120);
    else if (files.length) what = '写入 ' + files.slice(0, 3).map(baseName).join('、') + (files.length > 3 ? ' 等 ' + files.length + ' 个文件' : '');
  }
  const head = 'Codex 自动审查' + (tone === 'info' && hit ? '中' : statusText || '（' + status + '）');
  const text = head + (what ? '：' + clip(what, 200) : '');
  const details = [];
  const add = (label, value, mono) => { const v = typeof value === 'string' ? value.trim() : ''; if (v) details.push({ label, value: v, mono: !!mono }); };
  add('理由', str(ex.rationale));
  if (typeof ex.risk === 'string' && ex.risk) add('风险', RISK_TEXT[normKey(ex.risk)] ? RISK_TEXT[normKey(ex.risk)] + '（' + str(ex.risk) + '）' : str(ex.risk));
  add('命令', ex.command != null ? str(ex.command) : '', true);
  if (files.length) add('文件', files.join('\n'), true);
  add('网络', ex.target != null ? str(ex.target) + (ex.protocol ? '（' + str(ex.protocol) + '）' : '') : '', true);
  add('工具', ex.tool != null ? str(ex.tool) : '', true);
  add('申请理由', ex.reason != null ? str(ex.reason) : '');
  if (ex.permissions != null) add('权限', typeof ex.permissions === 'object' ? clip(JSON.stringify(ex.permissions), 600) : str(ex.permissions), true);
  add('目录', ex.cwd != null ? str(ex.cwd) : '', true);
  add('用户授权', ex.user_authorization != null && typeof ex.user_authorization !== 'object' ? str(ex.user_authorization) : '');
  return { status, statusText, tone, what, text, details };
}

function changePaths(ch) {
  if (!Array.isArray(ch)) return [];
  const out = [];
  for (const c of ch.slice(0, 50)) {
    const p = typeof c === 'string' ? c : c && typeof c === 'object' ? str(c.path) : '';
    if (p) out.push(c && typeof c === 'object' && c.kind ? p + '（' + str(typeof c.kind === 'object' ? c.kind.type : c.kind) + '）' : p);
  }
  return out;
}

export const SANDBOX_TEXT = { readonly: '只读', workspacewrite: '工作区可写', dangerfullaccess: '完全访问', externalsandbox: '外部沙箱' };
export const APPROVAL_POLICY_TEXT = { untrusted: '不信任时请求', unlesstrusted: '不信任时请求', onfailure: '失败时请求', onrequest: '需要时请求',
  never: '从不请求', granular: '细粒度' };
export const REVIEWER_TEXT = { user: '你审批', autoreview: '自动审查', guardian: '自动审查', guardiansubagent: '自动审查' };

/**
 * 面板头部「沙箱 · 审批 · 审查者」chip（§17.8）：只看摘要的**实际生效值** effective_sandbox / effective_approval_policy /
 * effective_approvals_reviewer（通用版 codexd 从 thread/start 响应里记的；原版没有 → null，不显示）。
 * {text: '工作区可写 · 需要时请求 · 自动审查', title: 原值（+ 联网、启动时显式指定的值）}；不认识的值原样显示。
 */
export function policyChip(sum) {
  if (!sum || typeof sum !== 'object') return null;
  const has = (v) => typeof v === 'string' && v.trim();
  const items = [
    ['沙箱', sum.effective_sandbox, SANDBOX_TEXT],
    ['审批策略', sum.effective_approval_policy, APPROVAL_POLICY_TEXT],
    ['审批者', sum.effective_approvals_reviewer, REVIEWER_TEXT],
  ].filter((x) => has(x[1]));
  if (!items.length) return null;
  const text = items.map(([, v, map]) => map[normKey(v)] || v.trim()).join(' · ');
  const lines = ['实际生效（Codex 返回）', ...items.map(([label, v]) => label + '：' + v.trim())];
  if (typeof sum.effective_network_access === 'boolean') lines.push('联网：' + (sum.effective_network_access ? '允许' : '不允许'));
  const req = [['沙箱', sum.sandbox], ['审批策略', sum.approval_policy], ['审批者', sum.approvals_reviewer]].filter((x) => has(x[1]));
  lines.push(req.length ? '启动时指定：' + req.map(([l, v]) => l + ' ' + v.trim()).join('，') + '（其余沿用你的 Codex 配置）' : '启动时没有指定，沿用你的 Codex 配置');
  return { text, title: lines.join('\n') };
}

/** 连续工作项的一行摘要："运行了 3 条命令、改了 2 个文件、报告了 1 次进度" + 进行中 / 失败数 */
export function groupText(items) {
  let cmds = 0, files = new Set(), progress = 0, waits = 0, tools = 0, running = 0, failed = 0;
  for (const it of items || []) {
    if (it.kind === 'cmd') {
      cmds++;
      if (!it.end) running++;
      else if (cmdFailed(it)) failed++;
    } else if (it.kind === 'file') for (const c of fileChanges(it.rec)) files.add(c.path);
    else if (it.kind === 'tool') {
      if (/progress/.test(it.name)) progress++;
      else if (/wait_for_job/.test(it.name)) waits++;
      else tools++;
    }
  }
  const parts = [];
  if (cmds) parts.push('运行了 ' + cmds + ' 条命令');
  if (files.size) parts.push('改了 ' + files.size + ' 个文件');
  if (progress) parts.push('报告了 ' + progress + ' 次进度');
  if (waits) parts.push('等了 ' + waits + ' 次作业');
  if (tools) parts.push('调用了 ' + tools + ' 次工具');
  const tail = [];
  if (running) tail.push(running + ' 条在跑');
  if (failed) tail.push(failed + ' 条失败');
  return { text: parts.join('、') || '没有工作项', tail: tail.join('，'), running, failed };
}

/** 命令是否失败（退出码非 0 或状态 failed） */
export function cmdFailed(it) {
  if (!it || !it.end) return false;
  const ex = extraOf(it.end);
  if (isNum(ex.exit_code)) return ex.exit_code !== 0;
  return /fail|error/i.test(str(ex.status));
}

/** 命令项 → {cmd（去外壳的完整命令）, label, running, exit, failed, ms, output, truncated, chars} */
export function cmdInfo(it) {
  const sx = extraOf(it.start), ex = extraOf(it.end);
  const raw = it.start ? str(it.start.text) : str(ex.command);
  const cmd = stripShell(raw);
  return {
    cmd, label: cmdLabel(raw), running: !it.end, exit: isNum(ex.exit_code) ? ex.exit_code : null, failed: cmdFailed(it),
    ms: isNum(ex.duration_ms) ? ex.duration_ms : null, output: it.end ? str(it.end.text) : '', truncated: !!ex.truncated,
    chars: isNum(ex.output_chars) ? ex.output_chars : null, cwd: str(sx.cwd),
  };
}

/** 工作项的一行文字（实时动态行用）：正在运行 X / 运行了 X / 改了 X / 进度 */
export function workLine(it) {
  if (!it) return '';
  if (it.kind === 'cmd') {
    const c = cmdInfo(it);
    return (c.running ? '正在运行 ' : c.failed ? '运行失败 ' : '运行了 ') + c.label;
  }
  if (it.kind === 'file') {
    const fs = fileChanges(it.rec);
    return '改了 ' + (fs.length ? fs.map((f) => baseName(f.path)).slice(0, 3).join('、') + (fs.length > 3 ? ' 等 ' + fs.length + ' 个文件' : '') : '文件');
  }
  if (it.kind === 'tool') {
    if (/wait_for_job/.test(it.name)) return '等作业 ' + clip(str(it.rec.text), 80);
    if (/progress/.test(it.name)) return '进度 ' + clip(str(it.rec.text), 100);
    return '调用 ' + (it.name || '工具') + (it.rec.text ? '：' + clip(str(it.rec.text), 80) : '');
  }
  return '';
}

/** 一轮的用时（毫秒）：turn_end 的 duration_ms，否则按时间差 */
export function roundMs(round, now) {
  if (!round) return null;
  if (isNum(round.duration_ms)) return round.duration_ms;
  if (round.start_t != null) {
    const end = round.end_t != null ? round.end_t : now;
    if (isNum(end)) return Math.max(0, (end - round.start_t) * 1000);
  }
  return null;
}

/** 折叠行的文字：「工作了 3m12s · 运行了 5 条命令、改了 1 个文件」；被打断 / 出错写在后面 */
export function foldText(round, rows) {
  const ms = roundMs(round, null);
  let head = '工作了' + (ms != null ? ' ' + fmtElapsed(ms / 1000) : '');
  if (round.status && /interrupt/i.test(round.status)) head += ' 后被打断';
  else if (round.status && round.status !== 'completed') head += '（' + round.status + '）';
  const items = [];
  let thoughts = 0, notes = 0, reviews = 0;
  for (const r of rows || []) {
    if (r.type === 'group') items.push(...r.items);
    else if (r.type === 'reasoning') thoughts++;
    else if (r.type === 'commentary') notes++;
    else if (r.type === 'review') reviews++;
  }
  const g = groupText(items);
  const bits = [];
  if (items.length) bits.push(g.text);
  if (thoughts) bits.push('思考 ' + thoughts + ' 次');
  if (notes && !items.length) bits.push(notes + ' 条说明');
  if (reviews) bits.push('自动审查 ' + reviews + ' 次');
  return head + (bits.length ? ' · ' + bits.join('、') : '');
}

/**
 * 一轮要显示的行（纯逻辑）：
 *   - 第 0 段（首轮之前）/ 进行中 / 用户展开过：全部行；进行中（live）且最后一行是工作组 → 换成 {live: group}；
 *   - 结束后：本轮进行中产生的行折叠成一行 {fold: true, text, count}，只露出最终回答、提问、完成卡和指挥者的消息；
 *     展开后最前面多一行 {fold: true, open: true}（点了收起）。
 */
export function visibleRows(round, live) {
  const rows = round.rows;
  if (round.n === 0 || !round.ended) {
    const out = rows.map((row) => ({ row }));
    if (live && out.length && rows[rows.length - 1].type === 'group') out[out.length - 1] = { live: rows[rows.length - 1] };
    return out;
  }
  const folded = rows.filter((r) => r.inTurn && !keepRow(r));
  if (!folded.length) return rows.map((row) => ({ row }));
  const fold = { fold: true, open: !!round.open, text: foldText(round, folded), count: folded.length };
  if (round.open) return [fold, ...rows.map((row) => ({ row }))];
  const out = [];
  let put = false;
  for (const row of rows) {
    if (row.inTurn && !keepRow(row)) {
      if (!put) { out.push(fold); put = true; }
      continue;
    }
    out.push({ row });
  }
  return out;
}

/** 某个 qid 的提问在不在 pending 里 */
export function isPendingQ(sum, qid) {
  return pendingQuestions(sum).some((q) => q.qid === qid);
}

// ------------------------------------------------------------------ 设置「Codex 协作」（通用版 codexd，SPEC §17.8）

/** 安装步骤：在 claude 里依次输入（本程序只给出文字与「复制」按钮，**不**替用户执行、不读 ~/.claude 的插件信息） */
export const INSTALL_STEPS = [
  { cmd: '/plugin marketplace add Find-Yit/CC-Remote-Chat', note: '添加插件市场' },
  { cmd: '/plugin install codex-commander@cc-remote-chat', note: '安装 codex-commander 插件' },
  { cmd: '/codex-commander:setup', note: '安装 / 更新 codexd（~/.codexd），检查 Codex CLI' },
];

/** GET /api/codex/setup 的结果 → 两行显示 {codexd:{text, tone}, cli:{text, tone}}；tone = ok | warn | muted */
export function setupView(res) {
  const r = res && typeof res === 'object' ? res : {};
  const d = r.codexd && typeof r.codexd === 'object' ? r.codexd : null;
  let codexd;
  if (!d) codexd = { text: '查询失败', tone: 'warn' };
  else if (d.kind === 'generic') {
    codexd = { text: '通用版 ' + (d.version ? str(d.version) : '（版本未知）'), tone: 'ok' };
    if (d.broken) codexd = { text: codexd.text + '：~/.codexd/bin/codexctl 指向的文件不存在或不可执行，请在 claude 里重新运行 /codex-commander:setup', tone: 'warn' };
  } else if (d.kind === 'original') codexd = { text: '原版（~/slurm_jobs/codexd）', tone: 'ok' };
  else codexd = { text: '未安装', tone: 'warn' };
  const c = r.cli && typeof r.cli === 'object' ? r.cli : null;
  let cli;
  if (!c) cli = { text: '查询失败', tone: 'warn' };
  else if (c.found === true) cli = { text: str(c.version), tone: 'ok' };
  else if (c.found === false) cli = { text: '没找到 codex 命令（登录 shell 里 command -v codex 为空）', tone: 'warn' };
  else cli = { text: '查询失败' + (c.error ? '：' + str(c.error) : ''), tone: 'warn' };
  return { codexd, cli };
}
