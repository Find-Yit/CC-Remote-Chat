// 自动归档（docs/SPEC_V2_TUI.md §15.4，后端 ccr/autoarchive.py）：「项目」里久未活动、此刻空闲的会话移到「历史会话」。
// 前端只有三样：
// - 设置弹窗里的一节（开关 + 天数，config.json 的 auto_archive_days：0 = 关闭，7–365；手机远程口上只能看，后端对它返回 403）；
// - 归档后的提示：在线时由 app/removed 的 data.archived 汇总（同一批的多条合成一条 toast），之后才打开的窗口由
//   bootstrap 的 auto_archive.last 提示一次（localStorage 记住提示过的批次）；
// - 「历史会话」里已归档的条目带一个「已归档」小标签（后端在 /api/history 的条目上标 archived）。
import { h } from './dom.js';
import { REMOTE } from './api.js';

export const MIN_DAYS = 7;
export const MAX_DAYS = 365;
export const DEFAULT_DAYS = 30;
export const SEEN_KEY = 'ccr.archiveSeen';
const BATCH_MS = 1500;          // 同一批归档的 removed 事件在这么久内合成一条提示
const LAST_TTL = 3 * 86400;     // 与后端 LAST_TTL 相同：太久以前的一批不再提示

/** 天数输入是否合法（7–365 的整数） */
export function validDays(v) {
  const n = Number(v);
  return Number.isInteger(n) && n >= MIN_DAYS && n <= MAX_DAYS;
}

/** 提示文字 */
export function noticeText(n, days) {
  return '已自动归档 ' + n + ' 个 ' + (days || DEFAULT_DAYS) + ' 天没有活动的会话，可在「历史会话」里续接';
}

/** bootstrap 的 last 是否需要提示：没提示过、不太旧 */
export function shouldNotify(last, seenId, nowSec) {
  return !!last && typeof last.id === 'number' && last.id !== seenId && typeof last.at === 'number'
    && nowSec - last.at < LAST_TTL && (last.count || 0) > 0;
}

/** 历史列表里的「已归档」标签（不是归档的 → null） */
export function archivedTag(it) {
  if (!it || !it.archived) return null;
  const at = typeof it.archived_at === 'number' ? new Date(it.archived_at * 1000) : null;
  return h('span', { class: 'arch-tag', title: '在「项目」里很久没有活动，已自动归档' + (at ? '（' + at.toLocaleString() + '）' : '') + '；点开可预览、续接' }, '已归档');
}

/** 归档提示：onRemoved(data) 在每条 app/removed 时调用；onBootstrap(auto_archive) 在每次 bootstrap 后调用 */
export class ArchiveNotice {
  constructor({ toast, storage, now } = {}) {
    this.toast = toast || (() => {});
    this.storage = storage === undefined ? (() => { try { return window.localStorage; } catch (_) { return null; } })() : storage;
    this.now = now || (() => Date.now() / 1000);
    this.pending = null;   // {batch, days, n, timer}
  }
  seen() { try { return Number(this.storage && this.storage.getItem(SEEN_KEY)) || 0; } catch (_) { return 0; } }
  markSeen(id) { try { if (this.storage) this.storage.setItem(SEEN_KEY, String(id)); } catch (_) { /* 忽略 */ } }
  onRemoved(data) {
    const a = data && data.archived;
    if (!a || typeof a.batch !== 'number') return;
    if (this.pending && this.pending.batch !== a.batch) this.flush();
    if (!this.pending) this.pending = { batch: a.batch, days: a.days, n: 0, timer: 0 };
    this.pending.n++;
    clearTimeout(this.pending.timer);
    this.pending.timer = setTimeout(() => this.flush(), BATCH_MS);
  }
  flush() {
    const p = this.pending;
    if (!p) return;
    this.pending = null;
    clearTimeout(p.timer);
    if (p.batch === this.seen()) return;
    this.markSeen(p.batch);
    this.toast(noticeText(p.n, p.days), 'info', 9000);
  }
  onBootstrap(info) {
    const last = info && info.last;
    if (!shouldNotify(last, this.seen(), this.now())) return;
    if (this.pending && this.pending.batch === last.id) return;   // SSE 那边马上就会提示
    this.markSeen(last.id);
    this.toast(noticeText(last.count, last.days), 'info', 9000);
  }
}

/** 设置弹窗的一节：{ el, dispose }。save(partial) = settings.js 的保存函数（返回 Promise，保存后 cfg 更新） */
export function autoArchiveSection(api, { config, save, getConfig } = {}) {
  const cfg0 = config || {};
  const cur = Number.isInteger(cfg0.auto_archive_days) ? cfg0.auto_archive_days : DEFAULT_DAYS;
  let lastDays = cur > 0 ? cur : DEFAULT_DAYS;
  const box = h('input', { type: 'checkbox', name: 'auto_archive', checked: cur > 0, disabled: REMOTE });
  const days = h('input', { class: 'input aa-days', type: 'number', name: 'auto_archive_days', min: String(MIN_DAYS), max: String(MAX_DAYS), step: '1',
    value: String(lastDays), 'aria-label': '多少天没有活动后归档', disabled: REMOTE || cur <= 0 });
  const err = h('div', { class: 'aa-err', role: 'alert' });   // 不用 .field-err：设置弹窗里别处按第一个 .field-err 找 base_url 的错误
  const row = h('label', { class: 'check settings-check' + (REMOTE ? ' disabled' : '') }, box,
    h('span', null, h('b', null, '自动归档'), h('span', { class: 'muted' }, ' — 「项目」里久未活动的会话移到「历史会话」')));
  const daysRow = h('div', { class: 'row aa-row' }, h('span', { class: 'muted small-text' }, '超过'), days, h('span', { class: 'muted small-text' }, '天没有活动（7–365）'));
  const el = h('div', { class: 'field aa-field' }, h('label', { class: 'field-label' }, '自动归档'), row, daysRow, err,
    h('div', { class: 'muted small-text' }, '只看「项目」里的会话（「聊天」里的不动）。最后一次对话或操作超过这么多天、而且此刻空闲才归档：'
      + '正在回复、有对话框或待审批、子代理在跑、claude 输入框里有没发出去的文字、正在重启 / 续接时都不动。'
      + 'claude 还在运行的会话会结束它的 tmux 会话（等同关掉终端窗口，不发送任何按键）；对话记录留在 ~/.claude/projects，'
      + '可在「历史会话」里预览、续接（标「已归档」）。app 启动 5 分钟后检查一次，之后每小时一次。'),
    h('div', { class: 'muted small-text aa-cli' }, '注意：Claude Code 自己默认只保留 30 天内有活动的对话记录（~/.claude/settings.json 的 cleanupPeriodDays，默认 30），'
      + '更早的会在下次启动 claude 时被它删除，之后就无法续接；想保证归档的会话还能续接，把这里的天数设小一些，或自己调大 cleanupPeriodDays（本程序不改 Claude Code 的设置）。'),
    REMOTE ? h('div', { class: 'field-hint warn' }, '自动归档会结束本机 / 服务器上长期不用的 claude，只能在 Mac 上修改。') : null);
  const sync = () => {
    const c = getConfig ? getConfig() : null;
    const v = c && Number.isInteger(c.auto_archive_days) ? c.auto_archive_days : null;
    if (v == null) return;
    box.checked = v > 0;
    if (v > 0) { lastDays = v; days.value = String(v); }
    days.disabled = REMOTE || v <= 0;
  };
  const saveDays = async () => {
    err.textContent = '';
    const v = days.value.trim();
    if (!validDays(v)) { err.textContent = '天数必须是 ' + MIN_DAYS + '–' + MAX_DAYS + ' 的整数'; return; }
    if (Number(v) === lastDays && box.checked) return;
    if (save) await save({ auto_archive_days: Number(v) });
    sync();
  };
  box.addEventListener('change', async () => {
    err.textContent = '';
    days.disabled = !box.checked;
    if (box.checked && !validDays(days.value)) days.value = String(lastDays);
    if (save) await save({ auto_archive_days: box.checked ? Number(days.value) : 0 });
    sync();
  });
  days.addEventListener('change', saveDays);
  days.addEventListener('keydown', (e) => { if (e.key === 'Enter' && !e.isComposing && e.keyCode !== 229) { e.preventDefault(); saveDays(); } });
  return { el, dispose() {} };
}
