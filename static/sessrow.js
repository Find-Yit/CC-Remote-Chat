// 侧栏会话行的状态判定（纯函数，app.js 与回放自测 static/dev/fixture.js 共用；SPEC §15）。
//
// 「新回复」（完成但未看，参考 T3 Code 的 unseen completion）：后端在提示音的同一个「完成」判定点记 meta.done_at，
// 用户点过 / 发消息 / 回答对话框后推进 meta.seen_at；meta.unread = done_at > seen_at。前端**不**自己根据状态跃迁
// 判断完成（meta 会随 /events 回放，重新加载时会重复或漏判），只读 meta.unread。
// localSeen = 本页已乐观标为已读的 done_at（POST /seen 还没回推 meta 时，迟到的旧 meta 不会让行重新变红）。

export const APP_TITLE = 'CC Remote Chat';

export function isDeadState(state) { return state === 'exited' || state === 'error'; }

/** 是否有未看的新回复（meta.unread，且本页没有已乐观标为已读同一个 done_at） */
export function isUnread(meta, localSeen = null) {
  if (!meta || meta.unread !== true) return false;
  const d = Number(meta.done_at);
  if (!Number.isFinite(d)) return false;
  return !(typeof localSeen === 'number' && localSeen >= d);
}

/**
 * 侧栏 / 会话头的状态 [类名后缀, 中文]。优先级：
 * 作业已结束 / 错误 / 已退出 / 连接断开 / 启动中 > 待信任目录 / 待处理（对话框，整行浅黄）
 * > 运行中 / 子代理运行中 > 新回复（整行浅红，只在本该显示「空闲」时）> 空闲。
 * x = { meta, dialog（当前对话框或 null）, busy（屏幕帧优先的忙碌判断）, subRunning, jobEnded, localSeen }
 */
export function sessionStatus(x) {
  const m = (x && x.meta) || {};
  if (x.jobEnded && isDeadState(m.state)) return ['exited', '作业已结束'];
  if (m.state === 'error') return ['error', '错误'];
  if (m.state === 'exited') return ['exited', '已退出'];
  if (m.link === 'down') return ['starting', '连接断开'];
  if (m.state === 'starting') return ['starting', '启动中'];
  const d = x.dialog;
  if (m.state === 'trust' || (d && d.kind === 'trust')) return ['pending', '待信任目录'];
  if (m.state === 'waiting' || d) return ['pending', '待处理'];
  if (x.busy) return ['busy', '运行中'];
  if (x.subRunning > 0) return ['busy', '子代理运行中'];   // 主会话回复完了，但子代理还在干活
  if (isUnread(m, x.localSeen)) return ['unread', '新回复'];
  return ['ready', '空闲'];
}

/** 侧栏行的 class：unread = 浅红底（新回复），attn = 浅黄底（等待审批 / 信任目录，实时状态） */
export function rowClass(st, active) {
  return 'sess' + (active ? ' active' : '') + (st === 'unread' ? ' unread' : st === 'pending' ? ' attn' : '');
}

/** 窗口标题：有要你看 / 要你处理的会话时 "(n) CC Remote Chat"（原生壳据此设置程序坞角标，n 见 badgeCount），
 * 否则 "CC Remote Chat" */
export function docTitle(n, base = APP_TITLE) {
  return n > 0 ? '(' + n + ') ' + base : base;
}

/** 从窗口标题解析未读数（与 tools/macapp/main.swift 的 updateTitle 同一规则）："(n) ..." → n，否则 0 */
export function titleCount(title) {
  const m = /^\((\d{1,6})\) /.exec(String(title || ''));
  return m ? Number(m[1]) : 0;
}

/** 本程序（或用户自己输入命令）打开的 /model、/effort 面板：不是 claude 在等你，不算「需要你处理」
 * （与提示音 ccr/notify.py 的 PANEL_KINDS 同一口径）。没有屏幕帧时看 meta.dialog_kind。 */
export const PANEL_KINDS = ['model', 'effort'];

export function isPanel(meta, dialog) {
  const k = (dialog && dialog.kind) || (meta && meta.dialog_kind) || '';
  return PANEL_KINDS.includes(k);
}

/** Codex 在等你（等你审批 / 等你回答，SPEC §17.8）：c = 本页的任务计数或会话 meta.codex（{waiting, approvals…}） */
export function codexWaiting(c) {
  return !!(c && typeof c === 'object' && (Number(c.waiting) > 0 || Number(c.approvals) > 0));
}

/**
 * 这一行算不算进窗口标题 / 程序坞角标的数字：侧栏显示「新回复」，或显示「待处理 / 待信任目录」（/model、/effort
 * 面板除外；面板压住的新回复照样算），或 Codex 在等你审批 / 回答（x.codex = 计数，§17.8）。
 * x 与 sessionStatus 相同；st = sessionStatus(x)（不给就现算）。
 */
export function needsYou(x, st = null) {
  const s = st || sessionStatus(x);
  if (s[0] === 'unread') return true;
  // claude 退出了 Codex 任务照样可能在等你（连接还在就继续跟）；连接断开 / 不再跟踪的后端不再计数
  if (x && codexWaiting(x.codex !== undefined ? x.codex : (x.meta || {}).codex)) return true;
  if (s[0] !== 'pending') return false;
  const m = (x && x.meta) || {};
  return !isPanel(m, x.dialog) || isUnread(m, x.localSeen);
}

/** 窗口标题 / 程序坞角标的数字 = needsYou 的行数（一个会话最多算 1）。xs = 各行 sessionStatus 的输入 */
export function badgeCount(xs) {
  let n = 0;
  for (const x of xs) if (x && needsYou(x)) n++;
  return n;
}

/**
 * 侧栏行的 Codex 标记（SPEC §17.5 / §17.8；不影响排序与「在干活」判断；在等你的算进角标数字，见 needsYou）。
 * c = {running, waiting, approvals}（本页已收到的任务计数优先，没有时用会话 meta.codex）→ {kind:'ask'|'run', text, title} | null：
 * 有待批审批 = 琥珀「Codex 等你审批」；有待答提问 = 琥珀「Codex 在问」；有任务在跑 = 小的 Codex 在跑标记（数字 = 在跑的任务数）。
 */
export function codexMark(c) {
  if (!c || typeof c !== 'object') return null;
  const w = Math.max(0, Math.floor(Number(c.waiting) || 0));
  const r = Math.max(0, Math.floor(Number(c.running) || 0));
  const a = Math.max(0, Math.floor(Number(c.approvals) || 0));
  if (a > 0) return { kind: 'ask', text: 'Codex 等你审批', title: a + ' 个 Codex 审批请求等你批准' + (w > 1 ? '（共 ' + w + ' 个任务在等你）' : '') + (r ? '，另有 ' + r + ' 个在跑' : '') + '（打开会话后点输入框上方的「去处理」）' };
  if (w > 0) return { kind: 'ask', text: 'Codex 在问', title: w + ' 个 Codex 任务在等回答' + (r ? '，另有 ' + r + ' 个在跑' : '') + '（打开会话后点输入框上方的提问卡回答）' };
  if (r > 0) return { kind: 'run', text: String(r), title: r + ' 个 Codex 任务在跑' };
  return null;
}
