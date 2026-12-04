// Codex 任务（codexd）可视化与插话（docs/SPEC_V2_TUI.md §17.5）：
//   - Claude 时间线里的 Codex 任务卡：挂在启动 / 操作过这个任务的 Bash 工具卡下方（render.js setBashDecorator；主时间线和子代理抽屉都生效）；
//   - 输入框上方的托盘胶囊「Codex · 1 个等你回答 · 2 个在跑」（点开是任务列表；已结束的任务行有 ×「从列表移除」，可撤销）
//     + 有待答提问时的钉卡「Codex 任务 X 在问：…  [去回答]」；
//   - 右侧 Codex 面板（布局同子代理抽屉，与它互斥；Esc 关闭）：头部（模型 │ effort 胶囊、状态与计时、上下文圆环、第几轮、工作目录、
//     在 Claude 里定位）、按轮分段的时间线（codexdata.js CodexTimeline：命令配对、连续工作合组、进行中只显示一行实时动态、
//     结束后整轮折叠）、提问卡、输入框（Enter 插话 / ⌘Enter 排队 / 空输入时打断本轮 / 回答 Qn）。
// 数据：render.js 维护的 s.codex（SSE kind=codex：summary + 增量记录）；面板打开时本地记录不完整就 GET /codex/<key>?start=n 补齐。
// 红线（§17.0）：所有 POST …/codex/<key>/ctl 只由用户点击 / 回车触发，绝不自动插话、绝不自动回答（推荐选项也只是标出来）；
// 同一任务的上一条请求没返回前不发下一条。
// 审批（通用版 codexd，§17.8）：面板输入框上方的审批卡（命令 + 工作目录 / 文件改动 + diff / 权限 / MCP 消息，按 decisions 给按钮）、
// Claude 主输入框上方的钉卡「Codex 任务 X 等你批准：…  [去处理]」、时间线里已决定的审批。**只由用户点击批准 / 拒绝**，
// 哪怕只有一个选项也绝不自动批准；Claude 和驱动都不能代批（codexctl approve 在 Claude 的环境里会拒绝）。
import { h, icon, spinner, copyText, fmtTime } from './dom.js';
import { renderMarkdown } from './markdown.js';
import { markdownCtx } from './filelinks.js';
import { renderPatch } from './tools.js';
import { RING_C, RING_R } from './stats.js';
import { AutoSize } from './autosize.js';
import * as CD from './codexdata.js';

const SVG_NS = 'http://www.w3.org/2000/svg';
// Codex 图标：六边形里一个提示符（自绘常量路径，不是外部资源）
const CX_PATH = 'M8 1.6l5.6 3.2v6.4L8 14.4 2.4 11.2V4.8z M5.6 6.3L7.6 8 5.6 9.7 M8.6 10h2.2';
const INTERRUPT_WAIT = 15;     // 「正在打断…」最多显示这么多秒（或本轮结束）
const DOCK_W = 1500;           // 宽于这个时面板停靠在右侧（主区让出），否则覆盖（与 style.css 一致）

export function cxIcon(cls) {
  const svg = document.createElementNS(SVG_NS, 'svg');
  svg.setAttribute('viewBox', '0 0 16 16');
  svg.setAttribute('class', 'ic cx-ic' + (cls ? ' ' + cls : ''));
  svg.setAttribute('aria-hidden', 'true');
  const p = document.createElementNS(SVG_NS, 'path');
  p.setAttribute('d', CX_PATH);
  svg.appendChild(p);
  return svg;
}

/** 状态图标：在跑 = 转圈；等回答 = 问号；完成 = 勾；出错 = 叉；其它 = 方块 */
function stIcon(level) {
  if (level === 'run') return spinner();
  if (level === 'ask') return icon('question', 'cx-st-ask');
  if (level === 'ok') return icon('check', 'st-ok');
  if (level === 'err') return icon('x', 'st-err');
  return icon('stop', 'st-muted');
}

/** 模型 · effort 胶囊：模型名 │ effort 文字（high / low …；同 Claude 输入框底栏的「模型 │ effort」胶囊） */
export function modelPill(sum, small) {
  const ei = CD.effortInfo(sum && sum.effort);
  const model = (sum && sum.model) || '默认模型';
  return h('span', { class: 'cx-pill' + (small ? ' small' : ''), title: CD.modelTitle(sum) || '' },
    h('span', { class: 'cx-model mono' }, model), ei.label ? h('span', { class: 'cx-eff-t' }, ei.label) : null);
}

/** 上下文圆环（同统计条 .st-ring 样式；≥80% 黄、≥90% 红） */
function ctxRing(tokens) {
  const u = CD.contextUsage(tokens);
  if (!u) return null;
  const svg = document.createElementNS(SVG_NS, 'svg');
  svg.setAttribute('viewBox', '0 0 24 24');
  svg.setAttribute('class', 'st-ring');
  svg.setAttribute('aria-hidden', 'true');
  const circle = (cls) => {
    const c = document.createElementNS(SVG_NS, 'circle');
    c.setAttribute('cx', '12'); c.setAttribute('cy', '12'); c.setAttribute('r', String(RING_R));
    c.setAttribute('fill', 'none'); c.setAttribute('stroke-width', '3'); c.setAttribute('class', cls);
    return c;
  };
  const fill = circle('st-ring-fill');
  fill.setAttribute('stroke-linecap', 'round');
  fill.setAttribute('stroke-dasharray', RING_C.toFixed(3));
  fill.style.strokeDashoffset = (RING_C * (1 - (u.pct || 0) / 100)).toFixed(3);
  svg.append(circle('st-ring-track'), fill);
  if (u.pct == null) svg.classList.add('empty');
  return h('span', { class: 'st-item st-ctx cx-ctx' + (u.level ? ' ' + u.level : ''), title: u.tip, 'aria-label': '上下文 ' + u.text },
    svg, h('span', { class: 'st-pct' }, u.pctText || u.text));
}

function timerEl(sum, cls) {
  const now = Date.now() / 1000;
  const e = CD.taskElapsed(sum, now);
  if (e.sec == null) return null;
  const el = h('span', { class: 'cx-time' + (cls ? ' ' + cls : '') }, CD.fmtElapsed(e.sec));
  if (e.since != null) el.dataset.cxSince = String(e.since);
  return el;
}

function taskName(t) { return (t.summary && (t.summary.task_id || CD.clip(t.summary.task_dir, 40))) || t.key; }

export class CodexUI {
  /**
   * opts = { api, toast, reveal(s, item), flush(s), openSubagent(s, aid), closeSubagent(), refreshDrawerTools() }
   */
  constructor(opts) {
    this.api = opts.api;
    this.toast = opts.toast || (() => {});
    this.opts = opts;
    this.session = null;
    this.panel = null;
    this.ui = new Map();          // sid + ':' + key → {busy, interrupting:{at}|null, answerQid, answered:Set, text}
    this.trayOpen = new Map();    // sid → bool
    this.dockKey = '';
    this.meta = false;            // ⌘ / Ctrl 是否按着（按钮文字实时变「排队」）
    this.listed = new Set();      // 已经 GET 过任务列表的 sid（SSE 回放没带摘要时的后备，只拉一次）
    this.dock = h('div', { class: 'cx-dock', hidden: true });
    this.tray = h('div', { class: 'cx-tray', role: 'region', 'aria-label': 'Codex 任务' });
    this.pin = h('div', { class: 'cx-pin', hidden: true, role: 'status' });
    this.dock.append(this.pin, this.tray);
    const inner = document.querySelector('#composer .composer-inner');
    if (inner) {
      const sa = inner.querySelector('.sa-tray');
      if (sa) sa.after(this.dock); else inner.insertBefore(this.dock, inner.firstChild);
    }
    this.ticker = setInterval(() => this.tick(), 1000);
    const setMeta = (v) => { if (this.meta !== v) { this.meta = v; if (this.panel) this.renderComposer(); } };
    window.addEventListener('keydown', (e) => {
      setMeta(!!(e.metaKey || e.ctrlKey));
      if (e.key !== 'Escape' || !this.panel || e.defaultPrevented) return;
      if (document.querySelector('dialog[open], .popover')) return;   // Esc 先给弹窗 / 弹层
      e.preventDefault();
      const p = this.panel;
      const ui = this.uiOf(p.s, p.key);
      if (ui.answerQid && p.els.input === document.activeElement) { this.setAnswer(null); return; }
      this.close();
    });
    window.addEventListener('keyup', (e) => setMeta(!!(e.metaKey || e.ctrlKey)));
    window.addEventListener('blur', () => setMeta(false));
  }

  // ================================================================ 外部接口

  setSession(s) {
    if (s !== this.session) {
      this.session = s;
      this.dockKey = '';
      if (this.panel && this.panel.s !== s) this.close();
      if (s && !s.readOnly && s.codex && !s.codex.size && s.meta && s.meta.codex && !this.listed.has(s.sid)) this.fetchList(s);
    }
    this.renderDock();
  }

  /** render.js onCodex：res = applyCodexEvent 的返回值 */
  onUpdate(s, res) {
    if (!res) return;
    const ui = this.ui.get(s.sid + ':' + res.key);
    if (ui && ui.interrupting && res.added.some((r) => r && r.kind === 'turn_end' && r.actor !== 'codex_subagent')) ui.interrupting = null;
    if (res.anchorsChanged && this.opts.refreshDrawerTools) this.opts.refreshDrawerTools();
    if (!res.removed) this.refreshCards(s, res.key);
    if (s === this.session) this.renderDock();
    const p = this.panel;
    if (!p || p.s !== s || p.key !== res.key) return;
    if (res.removed) { this.close(); this.toast('这个 Codex 任务已不再与本会话关联', 'warn'); return; }
    const t = s.codex.get(res.key);
    const hid = CD.isHidden(t && t.summary);
    if (hid && !p.hidden) { this.close(); return; }   // 刚被（别的窗口）从列表移除：关掉面板
    p.hidden = hid;
    if (res.reset || (t && t.gen !== p.gen)) { this.prepare(); return; }
    if (res.gap) {   // 漏了记录（断线重连后的回放 / 推送跳号）：GET 补齐；已经在补就不重来（补完会把期间推来的接上）
      if (!p.inflight) this.prepare();
      return;
    }
    if (p.ready && res.added.length) this.applyPush(p.tl.push(res.added));
    this.renderPanelHead();
    this.renderQuestions();
    this.renderComposer();
    if (p.ready) this.renderRound(p.tl.rounds[p.tl.rounds.length - 1]);   // 状态变了：最后一轮是否「进行中」
    if (p.stick) p.els.body.scrollTop = p.els.body.scrollHeight;
  }

  /** Bash 工具卡下方的 Codex 任务卡（render.js 的装饰钩子）：root = 所属主会话 */
  decorate(root, t) {
    const list = root && root.codexByTool ? root.codexByTool.get(t.toolId) : null;
    if (!list || !list.length) return null;
    const cards = [];
    for (const a of list) {
      const task = root.codex.get(a.key);
      if (!task || !task.summary) continue;
      const el = h('button', { class: 'cx-card', type: 'button', dataset: { cxKey: a.key, cxSid: root.sid } });
      el.addEventListener('click', (e) => { e.stopPropagation(); this.open(root, a.key); });
      this.fillCard(el, root, task);
      cards.push(el);
    }
    return cards.length ? h('div', { class: 'cx-cards' }, cards) : null;
  }

  // ================================================================ 任务卡 / 托盘 / 钉卡

  fillCard(el, s, task) {
    const sum = task.summary;
    const st = CD.statusOf(sum);
    const live = CD.liveActivity(sum, task.entries);
    const open = !!(this.panel && this.panel.s === s && this.panel.key === task.key);
    const sig = JSON.stringify([st, taskName(task), sum.model, sum.effort, live, open, sum.started_at, sum.updated_at, sum.last_event_at]);
    if (el.dataset.sig === sig) return;
    el.dataset.sig = sig;
    el.className = 'cx-card lv-' + st.level + (open ? ' open' : '');
    el.title = taskName(task) + ' · ' + st.text + '\n' + live + '\n\n点击查看 Codex 在干什么、给它插话';
    put(el,
      h('span', { class: 'cx-badge-ic' }, cxIcon(), h('span', { class: 'cx-dot lv-' + st.level })),
      h('span', { class: 'cx-name' }, taskName(task)),
      modelPill(sum, true),
      h('span', { class: 'cx-st-text lv-' + st.level }, st.text),
      h('span', { class: 'cx-live' + (st.running ? ' running' : '') }, live),
      timerEl(sum),
      icon('chevron', 'chev'));
  }

  refreshCards(s, key) {
    const task = s.codex && s.codex.get(key);
    if (!task || !task.summary) return;
    for (const el of document.querySelectorAll('.cx-card[data-cx-key="' + cssEsc(key) + '"]')) {
      if (el.dataset.cxSid === s.sid) this.fillCard(el, s, task);
    }
  }

  async fetchList(s) {
    this.listed.add(s.sid);
    try {
      const r = await this.api.get(this.api.sessionPath(s.sid, '/codex'));
      for (const sum of (r && Array.isArray(r.tasks) ? r.tasks : [])) {
        if (!sum || !sum.key || (s.codex.get(sum.key) || {}).summary) continue;
        if (this.opts.apply) this.opts.apply(s, { type: 'codex', key: sum.key, gen: sum.gen, summary: sum, entries: [] });
      }
    } catch (_) { /* 后端没有这个接口 / 断线：只是少了托盘，等 SSE */ }
  }

  renderDock() {
    const s = this.session;
    const all = s && !s.readOnly && s.codex ? CD.sortTasks([...s.codex.values()]) : [];
    // 托盘只列没被用户「从列表移除」的任务（CD.isHidden；有了新记录 / 又跑起来会自动回来）；钉卡看全部（被移除的都已结束，本来就不会在问）
    const tasks = all.filter((t) => !CD.isHidden(t.summary));
    const sums = tasks.map((t) => t.summary);
    const tm = CD.trayModel(sums);
    const asks = CD.pendingAsks(all);
    const apps = CD.pendingApprovalAsks(all);
    const open = !!(s && this.trayOpen.get(s.sid));
    const openKey = this.panel && this.panel.s === s ? this.panel.key : '';
    const now = Math.floor(Date.now() / 30000);
    const key = JSON.stringify([s && s.sid, tm, open, openKey, now, asks.map((a) => [a.key, a.q.qid, a.q.question]),
      apps.map((a) => [a.key, a.a.aid, CD.approvalLine(a.a)]),
      open ? tasks.map((t) => [t.key, CD.statusOf(t.summary), t.summary.model, t.summary.effort, CD.liveActivity(t.summary, t.entries), t.summary.updated_at]) : 0]);
    if (key === this.dockKey) return;
    this.dockKey = key;
    if (!tm) { this.dock.hidden = true; this.tray.replaceChildren(); this.pin.replaceChildren(); return; }
    this.dock.hidden = false;
    // 钉卡：最早的一个待批审批（只有用户能批，优先）；没有再看最早的一个待答提问
    if (apps.length) {
      const a = apps[0];
      const go = h('button', { class: 'btn small cx-pin-go', type: 'button', title: '打开 Codex 面板，看清楚再批准或拒绝（不会自动批准）' }, '去处理');
      go.addEventListener('click', () => this.open(s, a.key, { focusApproval: a.a.aid }));
      const more = apps.length - 1 + asks.length;
      put(this.pin, icon('shield', 'cx-pin-ic'),
        h('span', { class: 'cx-pin-text' }, 'Codex 任务 ', h('b', null, taskName(a.task)), ' 等你批准：', CD.approvalLine(a.a, 120)),
        more > 0 ? h('span', { class: 'cx-pin-more' }, '+' + more) : null, go);
      this.pin.title = CD.APPROVAL_TITLE[CD.approvalKind(a.a)] + '：' + CD.approvalLine(a.a, 2000) + (a.a.cwd ? '\n工作目录：' + a.a.cwd : '') +
        (a.a.reason ? '\n理由：' + a.a.reason : '');
      this.pin.classList.add('appr');
      this.pin.hidden = false;
    } else if (asks.length) {
      this.pin.classList.remove('appr');
      const a = asks[0];
      const go = h('button', { class: 'btn small cx-pin-go', type: 'button', title: '打开 Codex 面板回答这个问题（不会自动回答）' }, '去回答');
      go.addEventListener('click', () => this.open(s, a.key, { focusQuestion: a.q.qid }));
      put(this.pin, icon('question', 'cx-pin-ic'),
        h('span', { class: 'cx-pin-text' }, 'Codex 任务 ', h('b', null, taskName(a.task)), ' 在问：', a.q.question || a.q.qid),
        asks.length > 1 ? h('span', { class: 'cx-pin-more' }, '+' + (asks.length - 1)) : null, go);
      this.pin.title = a.q.question + (a.q.options.length ? '\n\n选项：\n' + a.q.options.join('\n') : '');
      this.pin.hidden = false;
    } else { this.pin.hidden = true; this.pin.replaceChildren(); }
    // 托盘
    const head = h('button', { class: 'cx-tray-head', type: 'button', 'aria-expanded': String(open), title: open ? '收起 Codex 任务列表' : '展开 Codex 任务列表' },
      cxIcon('cx-tray-ic'), h('span', { class: 'cx-dot lv-' + tm.level }), h('span', { class: 'cx-tray-text' }, tm.text), icon(open ? 'chevdown' : 'chevup', 'chev'));
    head.addEventListener('click', () => { this.trayOpen.set(s.sid, !open); this.dockKey = ''; this.renderDock(); });
    const nodes = [head];
    if (open) {
      nodes.push(h('div', { class: 'cx-tlist', role: 'list' }, tasks.map((t) => {
        const sum = t.summary;
        const st = CD.statusOf(sum);
        const age = CD.toSec(sum.last_event_at) || CD.toSec(sum.updated_at);
        // 一行 = 容器（role=listitem）里两个并列的按钮：主体（点了打开面板）+ 已结束任务的 ×（按钮里不能再嵌按钮）
        const b = h('button', { class: 'cx-tmain', type: 'button', title: (sum.task_dir || '') + '\n点击打开 Codex 面板' },
          h('span', { class: 'cx-tst', title: st.text }, stIcon(st.level)),
          h('span', { class: 'cx-tname' }, taskName(t)),
          h('span', { class: 'cx-tmeta' }, modelPill(sum, true), h('span', { class: 'cx-st-text lv-' + st.level }, st.text),
            age ? h('span', { class: 'cx-age', title: '最近活动：' + fmtTime(age) }, CD.fmtAge(Date.now() / 1000 - age)) : null),
          h('span', { class: 'cx-tact' }, CD.liveActivity(sum, t.entries)));
        b.addEventListener('click', () => this.open(s, t.key));
        // × 只给已结束 / 不再跟踪的任务：在跑、等回答、可能失联的不显示（免得以为 × 会停止 Codex）
        let x = null;
        if (st.ended || st.frozen) {
          x = h('button', { class: 'icon-btn cx-tx', type: 'button', title: '从列表移除（只是不在这里显示，不影响 Codex 任务本身）',
            'aria-label': '从列表移除 ' + taskName(t) }, icon('x'));
          x.addEventListener('click', (e) => { e.stopPropagation(); this.hide(s, t.key); });
        }
        return h('div', { class: 'cx-titem lv-' + st.level + (t.key === openKey ? ' open' : '') + (x ? ' has-x' : ''), role: 'listitem', dataset: { cxKey: t.key } }, b, x);
      })));
    }
    this.tray.replaceChildren(...nodes);
    this.tray.classList.toggle('open', open);
  }

  /**
   * 托盘行的 ×：「从列表移除」（只是本程序不在托盘里显示，后端记在 sessions.json；绝不碰 codexd、不调用 codexctl）。
   * 移除后几秒内 toast 里可以「撤销」；之后有了新记录 / 又跑起来会自动回到列表（CD.isHidden）。
   */
  async hide(s, key) {
    const t = s && s.codex && s.codex.get(key);
    if (!t || !t.summary) return;
    const ui = this.uiOf(s, key);
    if (ui.hiding) return;
    ui.hiding = true;
    const name = taskName(t);
    const kbd = !!(document.activeElement && document.activeElement.classList && document.activeElement.classList.contains('cx-tx'));
    try {
      const r = await this.api.post(this.api.sessionPath(s.sid, '/codex/' + encodeURIComponent(key) + '/hide'), { hidden: true });
      this.setHiddenLocal(s, key, r && r.hidden);
      // 键盘操作：这一行没了，焦点放到下一个 × / 托盘头部（托盘整个没了就不管）
      if (kbd && !this.dock.hidden) { const f = this.tray.querySelector('.cx-tx') || this.tray.querySelector('.cx-tray-head'); if (f) f.focus(); }
      // 这个任务正在右侧面板里打开着：一并关掉（从 Bash 卡下方的任务卡仍能再打开）
      if (this.panel && this.panel.s === s && this.panel.key === key) this.close();
      this.toast('已从 Codex 列表移除「' + CD.clip(name, 40) + '」（任务本身不受影响；有新动静会自动回来）', 'info', 7000,
        { action: { label: '撤销', onClick: () => this.unhide(s, key) } });
    } catch (e) {
      this.toast('移除失败：' + ((e && e.message) || e), e && e.status === 409 ? 'warn' : 'error');
    } finally { ui.hiding = false; }
  }

  async unhide(s, key) {
    try {
      await this.api.post(this.api.sessionPath(s.sid, '/codex/' + encodeURIComponent(key) + '/hide'), { hidden: false });
      this.setHiddenLocal(s, key, null);
    } catch (e) {
      this.toast('撤销失败：' + ((e && e.message) || e), 'error');
    }
  }

  /** 接口返回后先改本地摘要（SSE 稍后也会推同样的 summary.hidden，所有窗口同步） */
  setHiddenLocal(s, key, hidden) {
    const t = s.codex && s.codex.get(key);
    if (t && t.summary) t.summary = Object.assign({}, t.summary, { hidden: hidden || null });
    if (s === this.session) { this.dockKey = ''; this.renderDock(); }
  }

  tick() {
    const now = Date.now() / 1000;
    for (const el of document.querySelectorAll('[data-cx-since]')) {
      const t = Number(el.dataset.cxSince);
      if (!isFinite(t)) continue;
      const txt = (el.dataset.cxPrefix || '') + CD.fmtElapsed(now - t);
      if (el.textContent !== txt) el.textContent = txt;
    }
    for (const ui of this.ui.values()) {
      if (ui.interrupting && now - ui.interrupting.at > INTERRUPT_WAIT) { ui.interrupting = null; if (this.panel) this.renderComposer(); }
    }
    this.renderDock();
  }

  uiOf(s, key) {
    const k = s.sid + ':' + key;
    let u = this.ui.get(k);
    if (!u) { u = { busy: false, interrupting: null, answerQid: null, answered: new Set(), decided: new Set(), text: '' }; this.ui.set(k, u); }
    return u;
  }

  // ================================================================ 面板

  open(s, key, o = {}) {
    if (!s || !key || !s.codex || !s.codex.get(key)) return;
    if (this.panel && this.panel.s === s && this.panel.key === key) {
      if (o.focusQuestion) this.focusQuestion(o.focusQuestion);
      if (o.focusApproval) this.focusApproval(o.focusApproval);
      return;
    }
    this.close(true);
    if (this.opts.closeSubagent) this.opts.closeSubagent();   // 与子代理抽屉互斥
    const host = document.querySelector('main.main') || document.body;
    const els = {};
    els.ic = h('span', { class: 'cx-badge-ic big' });
    els.title = h('div', { class: 'cx-ptitle' });
    els.pill = h('span', { class: 'cx-ppill' });
    els.locate = h('button', { class: 'btn ghost small cx-locate', type: 'button', title: '滚动到 Claude 对话里启动 / 操作这个任务的那条命令' }, icon('chat'), h('span', null, '在 Claude 里定位'));
    els.locate.addEventListener('click', () => { if (this.panel) this.locate(this.panel.s, this.panel.key); });
    const closeBtn = h('button', { class: 'icon-btn sa-close', type: 'button', title: '关闭（Esc）', 'aria-label': '关闭' }, icon('x'));
    closeBtn.addEventListener('click', () => this.close());
    els.meta = h('div', { class: 'cx-pmeta' });
    els.note = h('div', { class: 'cx-pnote', hidden: true });
    els.col = h('div', { class: 'cx-col' });
    els.jump = h('button', { class: 'jump-btn cx-jump', type: 'button', hidden: true, title: '滚动到底部' }, icon('down'), '最新');
    els.body = h('div', { class: 'cx-pbody' }, els.col);
    els.bodyWrap = h('div', { class: 'cx-pbody-wrap' }, els.body, els.jump);
    els.qslot = h('div', { class: 'cx-qslot' });
    els.amode = h('div', { class: 'cx-amode', hidden: true });
    els.input = h('textarea', { class: 'cx-input', rows: '1', name: 'codex-message', 'aria-label': '给 Codex 的消息', spellcheck: 'false' });
    els.cnote = h('span', { class: 'cx-cnote' });
    els.send = h('button', { class: 'btn small primary cx-send', type: 'button' });
    els.comp = h('div', { class: 'cx-comp' }, els.amode, h('div', { class: 'cx-cbox' }, els.input, h('div', { class: 'cx-cbar' }, els.cnote, h('span', { class: 'spacer' }), els.send)));
    els.root = h('aside', { class: 'cx-panel', role: 'dialog', 'aria-label': 'Codex 任务' },
      h('div', { class: 'cx-phead' }, els.ic, els.title, els.pill, els.locate, closeBtn),
      els.meta, els.note, els.bodyWrap, els.qslot, els.comp);
    host.appendChild(els.root);
    host.classList.add('cx-panel-open');
    this.panel = { s, key, els, hidden: CD.isHidden(s.codex.get(key).summary), tl: null, gen: null, ready: false, loading: 0, roundEls: new Map(), rowEls: new Map(), stick: true, headKey: '', qKey: '', compKey: '', focusQ: o.focusQuestion || null, aOpen: new Set() };
    const p = this.panel;
    els.body.addEventListener('scroll', () => {
      p.stick = els.body.scrollHeight - els.body.scrollTop - els.body.clientHeight < 60;
      if (p.stick) els.jump.hidden = true;
    }, { passive: true });
    els.jump.addEventListener('click', () => this.scrollBottom());
    // 时间线可视高度变了（提问卡出现 / 消失、输入框变高）：原本贴底就继续贴底
    if (typeof ResizeObserver === 'function') {
      p.ro = new ResizeObserver(() => { if (this.panel === p && p.stick) els.body.scrollTop = els.body.scrollHeight; });
      p.ro.observe(els.body);
    }
    this.bindComposer();
    this.prepare();
    this.renderPanelHead();
    this.renderQuestions();
    this.renderComposer();
    this.refreshCards(s, key);
    this.dockKey = '';
    this.renderDock();
    if (o.focusQuestion) requestAnimationFrame(() => this.focusQuestion(o.focusQuestion));
    if (o.focusApproval) requestAnimationFrame(() => this.focusApproval(o.focusApproval));
  }

  close(silent) {
    const p = this.panel;
    if (!p) return;
    this.panel = null;
    if (p.sizer && p.sizer.ro) p.sizer.ro.disconnect();
    if (p.ro) p.ro.disconnect();
    p.els.root.remove();
    for (const el of document.querySelectorAll('.cx-panel-open')) el.classList.remove('cx-panel-open');
    this.refreshCards(p.s, p.key);
    if (!silent) { this.dockKey = ''; this.renderDock(); }
  }

  isOpen() { return !!this.panel; }

  /** 本地记录完整 → 直接建时间线；否则 GET 补齐（分页，每次最多 2000 条） */
  prepare() {
    const p = this.panel;
    const t = p.s.codex.get(p.key);
    if (!t) return;
    p.gen = t.gen;
    if (CD.taskComplete(t)) { this.rebuild(); return; }
    this.load();
  }

  async load() {
    const p = this.panel;
    if (!p) return;
    const myLoad = ++p.loading;
    p.ready = false;
    p.inflight = true;
    this.renderNote('正在读取 Codex 的过程记录…');
    const { s, key } = p;
    const t0 = s.codex.get(key);
    const startAt = CD.detailStart(t0);   // 从后端缓存最早那条起（本地可能只有推送来的最后 50 条）
    const got = { start: null, entries: [] };
    let gen = t0 ? t0.gen : null;
    try {
      let start = startAt;
      for (let page = 0; page < 10; page++) {
        const r = await this.api.get(this.api.sessionPath(s.sid, '/codex/' + encodeURIComponent(key)) + '?start=' + start);
        if (this.panel !== p || p.loading !== myLoad) return;
        if (r && r.summary && s.codex.get(key)) s.codex.get(key).summary = r.summary;
        const st = typeof r.start === 'number' ? r.start : start;
        if (got.start == null) got.start = st;
        const ents = Array.isArray(r.entries) ? r.entries : [];
        if (st !== got.start + got.entries.length) { got.start = st; got.entries = []; }   // 后端缓存前头被丢掉了：从它给的起点重来
        got.entries.push(...ents);
        if (r.gen != null) gen = r.gen;
        if (!r.more || !ents.length) break;
        start = st + ents.length;
      }
      const t = s.codex.get(key);
      p.inflight = false;
      if (!t) return;
      CD.setCodexDetail(t, got, gen);
      this.rebuild();
    } catch (e) {
      if (this.panel !== p || p.loading !== myLoad) return;
      p.inflight = false;
      if (e && e.status === 404) this.renderNote('后端没有这个任务的记录了（可能已不再关联）。');
      else {
        this.renderNote('读取 Codex 记录失败：' + ((e && e.message) || e) + '。下面先显示本地已收到的记录。');
        this.rebuild(true);
      }
    }
  }

  renderNote(text) {
    const p = this.panel;
    if (!p) return;
    p.els.note.hidden = !text;
    p.els.note.textContent = text || '';
  }

  rebuild(keepNote) {
    const p = this.panel;
    if (!p) return;
    const t = p.s.codex.get(p.key);
    if (!t) return;
    p.gen = t.gen;
    p.tl = new CD.CodexTimeline();
    p.tl.push(t.entries);
    p.ready = true;
    p.roundEls = new Map();
    p.rowEls = new Map();
    const trunc = t.base > 0 || (t.summary && t.summary.truncated_head);
    if (!keepNote) this.renderNote(trunc ? '更早的记录超出缓存上限，没有显示（完整记录在任务目录的 run/feed.jsonl）。' : '');
    p.els.col.replaceChildren(...p.tl.rounds.map((r) => this.roundEl(r)));
    if (!p.tl.rounds.length) p.els.col.replaceChildren(h('div', { class: 'cx-empty muted' }, t.entries.length ? '' : '还没有收到这个任务的过程记录，收到后会自动显示。'));
    this.renderPanelHead();
    this.renderQuestions();
    this.renderComposer();
    requestAnimationFrame(() => this.scrollBottom());
  }

  applyPush(res) {
    const p = this.panel;
    const body = p.els.body;
    const before = body.scrollHeight;
    for (const r of res.changed) this.renderRound(r);
    if (res.added.length) {
      const empty = p.els.col.querySelector('.cx-empty');
      if (empty) empty.remove();
      const prev = p.tl.rounds[p.tl.rounds.length - res.added.length - 1];
      if (prev) this.renderRound(prev);   // 上一轮不再是「进行中」
      for (const r of res.added) p.els.col.appendChild(this.roundEl(r));
    }
    if (p.stick) body.scrollTop = body.scrollHeight;
    else if (body.scrollHeight > before + 4) p.els.jump.hidden = false;
  }

  scrollBottom() {
    const p = this.panel;
    if (!p) return;
    p.els.body.scrollTop = p.els.body.scrollHeight;
    p.stick = true;
    p.els.jump.hidden = true;
  }

  // ---------------------------------------------------------------- 面板头部

  renderPanelHead() {
    const p = this.panel;
    if (!p) return;
    const t = p.s.codex.get(p.key);
    const sum = (t && t.summary) || {};
    const st = CD.statusOf(sum);
    const tokens = (p.tl && p.tl.tokens && typeof p.tl.tokens.context_window === 'number' && (!sum.tokens || sum.tokens.last == null)) ? p.tl.tokens : sum.tokens;
    const pol = CD.policyChip(sum);
    const key = JSON.stringify([st, sum.task_id, sum.model, sum.effort, sum.profile, tokens, sum.round, sum.workdir, sum.task_dir, sum.started_at, sum.updated_at, sum.last_event_at, sum.error, sum.subthreads, !!CD.primaryAnchor(sum), pol]);
    if (key === p.headKey) return;
    p.headKey = key;
    const els = p.els;
    els.root.classList.toggle('running', st.running);
    els.ic.replaceChildren(cxIcon(), h('span', { class: 'cx-dot lv-' + st.level }));
    els.title.textContent = (t && taskName(t)) || p.key;
    els.title.title = sum.task_dir || '';
    els.pill.replaceChildren(modelPill(sum));
    const bits = [];
    const tm = timerEl(sum, 'cx-ptime');
    bits.push(h('span', { class: 'cx-chip lv-' + st.level, title: sum.status ? '状态：' + sum.status + (st.frozen ? '（已不再跟踪，显示的是最后读到的数据）' : st.stale ? '（驱动心跳超过 2 分钟没更新）' : '') : '' },
      st.level === 'run' ? h('span', { class: 'cx-dot lv-run' }) : null, st.text, tm ? [h('span', { class: 'cx-sep' }, '·'), tm] : null));
    const ring = ctxRing(tokens);
    if (ring) bits.push(ring);
    if (typeof sum.round === 'number' && sum.round > 0) bits.push(h('span', { class: 'cx-mi' }, '第 ' + sum.round + ' 轮'));
    // 沙箱 · 审批 · 审查者（通用版 codexd 才有，§17.8）
    if (pol) bits.push(h('span', { class: 'cx-mi cx-policy', title: pol.title }, icon('shield'), pol.text));
    if (typeof sum.subthreads === 'number' && sum.subthreads > 0) bits.push(h('span', { class: 'cx-mi', title: 'Codex 派出的子代理线程数' }, icon('agent'), sum.subthreads + ' 个子代理'));
    const wd = sum.workdir || sum.task_dir;
    if (wd) {
      const b = h('button', { class: 'chip chip-btn mono cx-wd', type: 'button', title: '工作目录：' + wd + '\n点击复制路径' }, icon('folder'), tailPath(wd, 44));
      b.addEventListener('click', async () => { const ok = await copyText(wd); this.toast(ok ? '已复制工作目录' : '复制失败', ok ? 'info' : 'error'); });
      bits.push(b);
    }
    els.locate.hidden = !CD.primaryAnchor(sum);
    if (sum.error && sum.error.message) bits.push(h('span', { class: 'cx-mi err', title: String(sum.error.message) }, '出错：' + CD.clip(sum.error.class || sum.error.message, 60)));
    els.meta.replaceChildren(...bits);
  }

  /** 在 Claude 里定位：滚到锚点那张 Bash 卡（子代理里的 → 打开子代理抽屉再找） */
  locate(s, key) {
    const t = s.codex.get(key);
    const a = t && CD.primaryAnchor(t.summary);
    if (!a) { this.toast('当前对话里找不到操作过这个任务的命令', 'warn'); return; }
    const flash = (el) => {
      el.scrollIntoView({ block: 'center', behavior: 'smooth' });
      el.classList.remove('cx-flash');
      void el.offsetWidth;
      el.classList.add('cx-flash');
      setTimeout(() => el.classList.remove('cx-flash'), 1800);
    };
    const sel = '.cx-card[data-cx-key="' + cssEsc(key) + '"]';
    if (a.agent_id) {
      if (!this.opts.openSubagent) return;
      this.close();
      this.opts.openSubagent(s, a.agent_id);
      let n = 0;
      const find = () => {
        const d = document.querySelector('.sa-drawer');
        const el = d && d.querySelector(sel);
        if (el) { flash(el.closest('.item') || el); return; }
        if (++n < 40) setTimeout(find, 100);
        else this.toast('子代理的记录里没找到这条命令（可能超出了缓存）', 'warn');
      };
      setTimeout(find, 50);
      return;
    }
    const tool = s.tools && s.tools.get(a.tool_use_id);
    if (!tool) { this.toast('当前对话里找不到这条命令（可能在 /clear 之前）', 'warn'); return; }
    if (window.innerWidth < DOCK_W) this.close();
    if (this.opts.reveal) this.opts.reveal(s, tool);
    if (this.opts.flush) this.opts.flush(s);
    requestAnimationFrame(() => {
      const el = tool.el && (tool.el.querySelector(sel) ? tool.el : null) || tool.el;
      if (el) flash(el);
    });
  }

  // ---------------------------------------------------------------- 时间线渲染

  isLive(round) {
    const p = this.panel;
    const t = p.s.codex.get(p.key);
    const st = CD.statusOf(t && t.summary);
    return round.n > 0 && !round.ended && round === p.tl.rounds[p.tl.rounds.length - 1] && st.active && !st.stale && !st.frozen;
  }

  roundEl(round) {
    const p = this.panel;
    let rec = p.roundEls.get(round.id);
    if (!rec) {
      rec = { el: h('section', { class: 'cx-round', dataset: { n: String(round.n) } }), key: '' };
      p.roundEls.set(round.id, rec);
    }
    this.renderRound(round);
    return rec.el;
  }

  renderRound(round) {
    const p = this.panel;
    if (!p || !round) return;
    const rec = p.roundEls.get(round.id);
    if (!rec) return;
    const t = p.s.codex.get(p.key);
    const live = this.isLive(round);
    const status = t && t.summary ? t.summary.status : '';
    const key = round.ver + '|' + live + '|' + round.open + '|' + !!round.inputOpen + '|' + (live ? status : '');
    if (key === rec.key) return;
    rec.key = key;
    const nodes = [];
    if (round.n > 0) nodes.push(this.roundHead(round));
    for (const v of CD.visibleRows(round, live)) {
      if (v.fold) nodes.push(this.foldEl(round, v));
      else if (v.live && !v.live.open) nodes.push(this.liveEl(round, v.live));
      else nodes.push(this.rowEl(v.row || v.live));
    }
    if (live) {
      const label = status === 'waiting_answer' ? '等回答 · 本轮已进行 ' : status === 'waiting_job' ? '等作业 · 本轮已进行 ' : '已运行 ';
      const tm = h('span', { class: 'cx-wtime' });
      if (round.start_t != null) { tm.dataset.cxSince = String(round.start_t); tm.dataset.cxPrefix = label; tm.textContent = label + CD.fmtElapsed(Date.now() / 1000 - round.start_t); }
      else tm.textContent = label.replace(/ · .*$/, '').trim();
      nodes.push(h('div', { class: 'cx-working' + (status === 'running' ? ' running' : '') }, status === 'running' ? h('span', { class: 'cx-wdot' }) : icon('clock'), tm));
    }
    rec.el.className = 'cx-round' + (live ? ' live' : '') + (round.ended ? ' ended' : '');
    put(rec.el, ...nodes);
  }

  roundHead(round) {
    const head = h('div', { class: 'cx-rhead' });
    const label = '第 ' + round.n + ' 轮' + (round.why ? ' · ' + round.why : '');
    const bits = [h('span', { class: 'cx-rline' }), h('span', { class: 'cx-rlabel' }, label)];
    if (round.start_t) bits.push(h('span', { class: 'cx-rtime', title: fmtTime(round.start_t) }, fmtClock(round.start_t)));
    if (round.model && (round.effort || round.model)) bits.push(h('span', { class: 'cx-rmodel mono', title: '本轮的模型 · effort' }, round.model + (round.effort ? ' · ' + round.effort : '')));
    if (round.input) {
      const tog = h('button', { class: 'link-btn cx-rinput-btn', type: 'button', 'aria-expanded': String(!!round.inputOpen), title: '驱动发给 Codex 的本轮输入' },
        round.inputOpen ? '收起本轮输入' : '本轮输入');
      tog.addEventListener('click', () => { round.inputOpen = !round.inputOpen; this.renderRound(round); });
      bits.push(tog);
    }
    bits.push(h('span', { class: 'cx-rline' }));
    head.append(...bits);
    if (round.input && round.inputOpen) {
      return h('div', { class: 'cx-rwrap' }, head, h('div', { class: 'cx-rinput' }, round.input, round.inputTruncated ? h('div', { class: 'muted small-text' }, '（已截断）') : null));
    }
    return head;
  }

  foldEl(round, v) {
    const b = h('button', { class: 'cx-fold' + (v.open ? ' open' : ''), type: 'button', 'aria-expanded': String(!!v.open), title: v.open ? '收起本轮过程' : '展开本轮的全部过程（' + v.count + ' 条）' },
      icon(v.open ? 'chevdown' : 'chevron', 'chev'), h('span', null, v.open ? '收起 · ' + v.text : v.text));
    b.addEventListener('click', () => { round.open = !round.open; this.renderRound(round); });
    return b;
  }

  liveEl(round, g) {
    const last = g.items[g.items.length - 1];
    const gt = CD.groupText(g.items);
    const running = last && last.kind === 'cmd' && !last.end;
    const b = h('button', { class: 'cx-live-row' + (g.sub ? ' cx-sub' : ''), type: 'button', title: '展开这一段的全部步骤' },
      running ? spinner() : icon(last && last.kind === 'file' ? 'edit' : last && last.kind === 'tool' ? 'list' : 'terminal', 'cx-live-ic'),
      g.sub ? h('span', { class: 'cx-subtag' }, '子代理') : null,
      h('span', { class: 'cx-live-text' }, CD.workLine(last)),
      g.items.length > 1 ? h('span', { class: 'cx-live-n' }, '本段 ' + g.items.length + ' 步' + (gt.failed ? ' · ' + gt.failed + ' 条失败' : '')) : null,
      icon('chevron', 'chev'));
    b.addEventListener('click', () => { g.open = true; g.ver++; round.ver++; this.renderRound(round); });
    return b;
  }

  rowEl(row) {
    const p = this.panel;
    const c = p.rowEls.get(row.id);
    if (c && c.ver === row.ver) return c.el;
    const el = this.buildRow(row);
    if (row.sub) el.classList.add('cx-sub');
    p.rowEls.set(row.id, { el, ver: row.ver });
    return el;
  }

  rerow(row) { row.ver++; row.round.ver++; this.renderRound(row.round); }

  buildRow(row) {
    const r = row.rec || {};
    const sub = row.sub ? h('span', { class: 'cx-subtag' }, '子代理') : null;
    switch (row.type) {
      case 'bubble': return this.bubbleEl(row);
      case 'commentary':
        return h('div', { class: 'cx-row cx-note', title: fmtTime(r.t) }, sub, h('div', { class: 'cx-note-md md' }, renderMarkdown(String(r.text || ''), this.mdCtx())));
      case 'answer':
        return h('div', { class: 'cx-row cx-answer', title: fmtTime(r.t) }, sub, h('div', { class: 'md cx-answer-md' }, renderMarkdown(String(r.text || ''), this.mdCtx())),
          r.extra && r.extra.truncated ? h('div', { class: 'muted small-text' }, '（已截断）') : null);
      case 'reasoning': {
        const head = h('button', { class: 'cx-think-head', type: 'button', 'aria-expanded': String(!!row.open) },
          icon('spark'), h('span', { class: 'cx-think-label' }, '思考'), row.title ? h('span', { class: 'cx-think-title' }, row.title) : null,
          icon(row.open ? 'chevdown' : 'chevron', 'chev'));
        head.addEventListener('click', () => { row.open = !row.open; this.rerow(row); });
        return h('div', { class: 'cx-row cx-think' }, sub, head, row.open ? h('div', { class: 'cx-think-body md' }, renderMarkdown(String(r.text || ''))) : null);
      }
      case 'group': return this.groupEl(row, sub);
      case 'question': return this.qRowEl(row, sub);
      case 'approval': return this.aRowEl(row, sub);
      case 'review': return this.reviewEl(row, sub);
      case 'done': return this.doneEl(row);
      case 'divider': return h('div', { class: 'cx-row cx-divider' }, h('span', null, row.text));
      case 'sys':
      default:
        return h('div', { class: 'cx-row cx-sys lv-' + (row.level || 'info'), title: fmtTime(r.t) + (r.text && String(r.text).length > 200 ? '\n\n' + String(r.text).slice(0, 2000) : '') },
          sub, row.level === 'err' ? icon('x') : row.level === 'warn' ? icon('stop') : null, h('span', null, row.text || ''));
    }
  }

  mdCtx() {
    const p = this.panel;
    const t = p.s.codex.get(p.key);
    const wd = t && t.summary && (t.summary.workdir || null);
    return markdownCtx(p.s, { cwds: [wd] });
  }

  bubbleEl(row) {
    const r = row.rec || {};
    const by = CD.byLabel(row.by);
    const act = CD.ACTION_TEXT[row.action] || row.action;
    const tags = [h('span', { class: 'cx-bwho' }, by.who), h('span', { class: 'cx-bact' }, act)];
    if (row.pending) {
      tags.push(h('span', { class: 'cx-bpend', title: row.action === 'queue' ? '本轮结束后驱动才会把它发给 Codex' : 'Codex 在两步之间读插话：正在跑的命令结束后才会看到' },
        icon('clock'), row.action === 'queue' ? '排队中，本轮结束后送达' : '等 Codex 读到'));
    } else if (row.deliveredAt) tags.push(h('span', { class: 'cx-bok', title: '送达时间 ' + fmtTime(row.deliveredAt) }, icon('check'), '已送达'));
    if (r.t) tags.push(h('span', { class: 'cx-btime', title: fmtTime(r.t) }, fmtClock(r.t)));
    const text = String(r.text || '').trim();
    const long = text.length > 600;
    const body = h('div', { class: 'cx-btext' + (long && !row.open ? ' clamp' : '') }, long && !row.open ? text.slice(0, 600) + '…' : text || act);
    const nodes = [h('div', { class: 'cx-bmeta' }, tags), body];
    if (long) {
      const more = h('button', { class: 'link-btn', type: 'button' }, row.open ? '收起' : '显示全部（' + text.length + ' 字）');
      more.addEventListener('click', () => { row.open = !row.open; this.rerow(row); });
      nodes.push(more);
    }
    return h('div', { class: 'cx-row cx-bubble' + (by.mine ? ' mine' : '') + ' act-' + row.action }, h('div', { class: 'cx-bbox' }, nodes));
  }

  groupEl(row, sub) {
    if (row.items.length === 1) {
      const el = this.workEl(row.items[0], row);
      if (sub) el.prepend(sub);
      return el;
    }
    const gt = CD.groupText(row.items);
    const head = h('button', { class: 'cx-ghead' + (gt.failed ? ' has-fail' : ''), type: 'button', 'aria-expanded': String(!!row.open) },
      icon(row.open ? 'chevdown' : 'chevron', 'chev'), icon('list', 'cx-gic'), h('span', null, gt.text),
      gt.tail ? h('span', { class: 'cx-gtail' }, '（' + gt.tail + '）') : null);
    head.addEventListener('click', () => { row.open = !row.open; this.rerow(row); });
    return h('div', { class: 'cx-row cx-group' + (row.open ? ' open' : '') }, sub, head,
      row.open ? h('div', { class: 'cx-gitems' }, row.items.map((it) => this.workEl(it, row))) : null);
  }

  workEl(it, row) {
    if (it.kind === 'cmd') return this.cmdEl(it, row);
    if (it.kind === 'file') return this.fileEl(it, row);
    const r = it.rec || {};
    const ex = r.extra || {};
    if (/progress/.test(it.name)) {
      return h('div', { class: 'cx-row cx-prog', title: fmtTime(r.t) }, icon('check', 'cx-prog-ic'), h('span', { class: 'cx-prog-tag' }, '进度'), h('span', null, String(r.text || (ex.args && ex.args.note) || '')));
    }
    if (/wait_for_job/.test(it.name)) {
      return h('div', { class: 'cx-row cx-prog wait', title: fmtTime(r.t) }, icon('clock', 'cx-prog-ic'), h('span', { class: 'cx-prog-tag' }, '等作业'), h('span', null, String(r.text || '')));
    }
    const open = !!(it.open);
    const head = h('button', { class: 'cx-whead', type: 'button', 'aria-expanded': String(open) }, icon('tool', 'cx-wic'),
      h('span', { class: 'cx-wname mono' }, it.name || '工具'), h('span', { class: 'cx-wsum' }, CD.clip(String(r.text || ''), 140)), icon(open ? 'chevdown' : 'chevron', 'chev'));
    head.addEventListener('click', () => { it.open = !open; this.rerow(row); });
    return h('div', { class: 'cx-row cx-work' }, head, open ? h('pre', { class: 'tool-pre cx-out' }, JSON.stringify(ex.args != null ? ex.args : ex, null, 2).slice(0, 20000)) : null);
  }

  cmdEl(it, row) {
    const c = CD.cmdInfo(it);
    const open = !!it.open;
    const st = c.running ? h('span', { class: 'cx-wst run' }, spinner())
      : c.failed ? h('span', { class: 'cx-wst err', title: '退出码 ' + c.exit }, 'exit ' + (c.exit != null ? c.exit : '?'))
        : h('span', { class: 'cx-wst ok' }, icon('check'));
    const head = h('button', { class: 'cx-whead', type: 'button', 'aria-expanded': String(open), title: c.cmd.slice(0, 2000) },
      icon('terminal', 'cx-wic'), h('span', { class: 'cx-wcmd mono' }, c.label), st,
      c.ms != null && c.ms > 0 ? h('span', { class: 'cx-wdur' }, CD.fmtElapsed(c.ms / 1000)) : null,
      icon(open ? 'chevdown' : 'chevron', 'chev'));
    head.addEventListener('click', () => { it.open = !open; this.rerow(row); });
    const nodes = [head];
    if (open) {
      const body = h('div', { class: 'cx-wbody' });
      if (c.cmd.includes('\n') || c.cmd.length > c.label.length) body.appendChild(h('pre', { class: 'tool-pre cmd cx-cmdfull' }, c.cmd.slice(0, 20000)));
      if (c.running) body.appendChild(h('div', { class: 'muted small-text' }, '运行中…（输出在命令结束后显示）'));
      else if (c.output) body.appendChild(h('pre', { class: 'tool-pre cx-out' + (c.failed ? ' err' : '') }, c.output));
      else body.appendChild(h('div', { class: 'muted small-text' }, '（没有输出）'));
      if (c.truncated) body.appendChild(h('div', { class: 'muted small-text' }, '输出已截断' + (c.chars ? '（共 ' + c.chars + ' 字符，只记录了前面一部分）' : '')));
      if (c.cwd) body.appendChild(h('div', { class: 'muted small-text mono' }, 'cwd: ' + c.cwd));
      nodes.push(body);
    }
    return h('div', { class: 'cx-row cx-work cx-cmd' + (c.failed ? ' failed' : '') + (c.running ? ' running' : '') }, nodes);
  }

  fileEl(it, row) {
    const r = it.rec || {};
    const ex = r.extra || {};
    const files = CD.fileChanges(r);
    const d = CD.parseDiff(ex.diff, files.map((f) => f.kind));
    const open = !!it.open;
    const names = files.map((f) => {
      const p = f.path;
      const base = p.slice(p.lastIndexOf('/') + 1) || p;
      return h('span', { class: 'cx-fname mono', title: f.kind + ' ' + p }, h('span', { class: 'cx-fkind k-' + f.kind }, f.kind === 'add' ? '新建' : f.kind === 'delete' ? '删除' : '修改'), base);
    });
    const head = h('button', { class: 'cx-whead', type: 'button', 'aria-expanded': String(open), title: files.map((f) => f.kind + ' ' + f.path).join('\n') },
      icon('edit', 'cx-wic'), h('span', { class: 'cx-fnames' }, names.length ? names : '改了文件'),
      d.add || d.del ? h('span', { class: 'cx-fstat' }, d.add ? h('span', { class: 'add' }, '+' + d.add) : null, d.del ? h('span', { class: 'del' }, '−' + d.del) : null) : null,
      icon(open ? 'chevdown' : 'chevron', 'chev'));
    head.addEventListener('click', () => { it.open = !open; this.rerow(row); });
    const nodes = [head];
    if (open) {
      const body = h('div', { class: 'cx-wbody' });
      if (d.hunks) body.appendChild(renderPatch(d.hunks, { cls: 'cx-diff' }));
      else if (d.raw) body.appendChild(h('pre', { class: 'tool-pre cx-out' }, d.raw));
      else body.appendChild(h('div', { class: 'muted small-text' }, '（没有记录 diff）'));
      if (ex.truncated) body.appendChild(h('div', { class: 'muted small-text' }, 'diff 已截断（只记录了前面一部分）'));
      nodes.push(body);
    }
    return h('div', { class: 'cx-row cx-work cx-file' }, nodes);
  }

  qRowEl(row, sub) {
    const r = row.rec || {};
    const ex = r.extra || {};
    const p = this.panel;
    const t = p.s.codex.get(p.key);
    const pending = row.qid && CD.isPendingQ(t && t.summary, row.qid);
    const opts = Array.isArray(ex.options) ? ex.options : [];
    const src = CD.questionSource(r);
    const nodes = [h('div', { class: 'cx-qhead' }, icon('question'), h('span', { class: 'cx-qlabel' }, 'Codex 问' + (row.qid ? ' ' + row.qid : '')),
      src ? h('span', { class: 'cx-tag src', title: 'Codex 自己的提问（requestUserInput），不是问指挥者的 ask_commander' }, src) : null,
      ex.blocking === false ? h('span', { class: 'cx-tag' }, '不阻塞') : h('span', { class: 'cx-tag warn' }, '阻塞'), sub),
    h('div', { class: 'cx-qtext' }, String(r.text || ''))];
    if (opts.length && !pending) {
      nodes.push(h('ul', { class: 'cx-qopts-ro' }, opts.map((o, i) => h('li', { class: CD.isRecommended(o, ex.recommend, i) ? 'rec' : '' }, String(o),
        CD.isRecommended(o, ex.recommend, i) ? h('span', { class: 'cx-rec' }, '推荐') : null))));
    }
    if (row.answer) {
      const by = CD.byLabel((row.answer.extra || {}).by);
      nodes.push(h('div', { class: 'cx-qans' + (by.mine ? ' mine' : '') }, icon('check'), by.who + '回答了：', h('b', null, CD.answerText(row.answer))));
    } else if (pending) nodes.push(h('div', { class: 'cx-qwait' }, icon('clock'), '等回答（在下方回答，或等 Claude 回答）'));
    return h('div', { class: 'cx-row cx-qrow' + (pending ? ' pending' : '') }, nodes);
  }

  /** 时间线里的审批（§17.8）：请求内容 + 状态（等你批准 / 你批准了 / 你拒绝了 / 已失效） */
  /** Codex 自动审查（§17.8）：一行系统记录，批准 = 绿、拒绝 = 红；有理由 / 命令等细节时可展开 */
  reviewEl(row, sub) {
    const r = row.rec || {};
    const v = CD.reviewInfo(r);
    const can = v.details.length > 0;
    const head = h(can ? 'button' : 'div', { class: 'cx-rv-head', ...(can ? { type: 'button', 'aria-expanded': String(!!row.open) } : {}), title: fmtTime(r.t != null ? r.t : r.ts) + ' · status: ' + v.status },
      v.tone === 'info' ? spinner() : icon(v.tone === 'ok' ? 'shield' : v.tone === 'err' ? 'ban' : 'stop'),
      h('span', { class: 'cx-rv-text' }, v.text),
      can ? icon(row.open ? 'chevdown' : 'chevron', 'chev') : null);
    if (can) head.addEventListener('click', () => { row.open = !row.open; this.rerow(row); });
    const body = can && row.open ? h('dl', { class: 'cx-rv-body' }, v.details.map((d) => [
      h('dt', null, d.label), h('dd', { class: d.mono ? 'mono' : null }, d.value)])) : null;
    return h('div', { class: 'cx-row cx-review tone-' + v.tone }, sub, head, body);
  }

  aRowEl(row, sub) {
    const r = row.rec || {};
    const p = this.panel;
    const t = p.s.codex.get(p.key);
    const [a] = CD.pendingApprovals({ pending_approvals: [Object.assign({ aid: row.aid }, r.extra || {}, { text: r.text, asked_at: r.t })] });
    const pending = row.aid && CD.isPendingA(t && t.summary, row.aid);
    const kind = a ? CD.approvalKind(a) : 'other';
    const nodes = [h('div', { class: 'cx-qhead' }, icon('shield'), h('span', { class: 'cx-qlabel' }, 'Codex ' + CD.APPROVAL_TITLE[kind] + (row.aid ? ' ' + row.aid : '')), sub),
      h('div', { class: 'cx-atext mono' }, a ? CD.approvalLine(a, 300) : String(r.text || ''))];
    if (row.decision) {
      const d = CD.decisionText(row.decision);
      nodes.push(h('div', { class: 'cx-adec ' + d.tone, title: fmtTime(row.decision.t) }, icon(d.tone === 'ok' ? 'check' : d.tone === 'err' ? 'x' : 'clock'), d.text));
    } else if (pending) nodes.push(h('div', { class: 'cx-qwait' }, icon('clock'), '等你批准（在下方的审批卡里处理）'));
    return h('div', { class: 'cx-row cx-qrow cx-arow' + (pending ? ' pending' : ''), title: fmtTime(r.t) }, nodes);
  }

  // ---------------------------------------------------------------- 审批卡（面板输入框上方，§17.8）

  approvalCard(a, ui, comp) {
    const p = this.panel;
    const kind = CD.approvalKind(a);
    const sent = ui.decided.has(a.aid);
    const dis = comp.action == null || ui.busy || sent;
    const body = [];
    if (a.command) {
      body.push(h('pre', { class: 'tool-pre cmd cx-acmd' }, CD.stripShell(a.command).slice(0, 20000)));
      if (a.cwd) body.push(h('div', { class: 'cx-ameta mono', title: a.cwd }, icon('folder'), a.cwd));
    }
    if (a.changes.length) {
      body.push(h('div', { class: 'cx-afiles' }, a.changes.map((f) => h('span', { class: 'cx-fname mono', title: f.kind + ' ' + f.path },
        h('span', { class: 'cx-fkind k-' + f.kind }, f.kind === 'add' ? '新建' : f.kind === 'delete' ? '删除' : '修改'), f.path))));
    }
    if (a.diff) {
      const open = p.aOpen.has(a.aid);
      const d = CD.parseDiff(a.diff, a.changes.map((f) => f.kind));
      const tog = h('button', { class: 'link-btn cx-adiff-btn', type: 'button', 'aria-expanded': String(open) },
        icon(open ? 'chevdown' : 'chevron', 'chev'), open ? '收起改动' : '查看改动' + (d.add || d.del ? '（+' + d.add + ' −' + d.del + '）' : ''));
      tog.addEventListener('click', () => { if (open) p.aOpen.delete(a.aid); else p.aOpen.add(a.aid); p.qKey = ''; this.renderQuestions(); });
      body.push(tog);
      if (open) body.push(d.hunks ? renderPatch(d.hunks, { cls: 'cx-diff' }) : h('pre', { class: 'tool-pre cx-out' }, d.raw));
    }
    const perm = CD.permText(a.permissions);
    if (perm) body.push(h('pre', { class: 'tool-pre cx-aperm' }, perm));
    if (a.message) body.push(h('div', { class: 'cx-qtext md' }, renderMarkdown(a.message)));
    if (!body.length && a.text) body.push(h('div', { class: 'cx-qtext' }, a.text));
    if (a.reason) body.push(h('div', { class: 'cx-qwhy' }, h('b', null, '理由：'), a.reason));
    const btns = CD.approvalButtons(a).map((b) => {
      const el = h('button', { class: 'btn small cx-abtn ' + (b.tone === 'primary' ? 'primary' : b.tone === 'danger' ? 'danger-ghost' : 'ghost'),
        type: 'button', disabled: dis, title: b.title, dataset: { decision: b.decision } }, b.label);
      // 只响应真正的点击 / 单次回车（按住回车的自动重复不触发）
      el.addEventListener('keydown', (e) => { if (e.repeat && (e.key === 'Enter' || e.key === ' ')) e.preventDefault(); });
      el.addEventListener('click', () => this.ctl(p.s, p.key, 'approve', { aid: a.aid, decision: b.decision }));
      return el;
    });
    const note = sent ? '已提交，等 Codex 收到…' : comp.action == null ? comp.note
      : btns.length ? '只有你能批准：Claude 和驱动都不会替你点' : '请求里没有可选的决定，暂时不能处理';
    return h('div', { class: 'cx-qcard cx-acard', tabindex: '-1', dataset: { aid: a.aid } },
      h('div', { class: 'cx-qhead' }, icon('shield'), h('span', { class: 'cx-qlabel' }, 'Codex ' + CD.APPROVAL_TITLE[kind] + ' · ' + a.aid),
        h('span', { class: 'cx-tag warn', title: 'Codex 在等你决定才能继续' }, '等你批准'),
        a.from_subagent ? h('span', { class: 'cx-tag' }, '来自子代理') : null,
        a.method ? h('span', { class: 'cx-amethod mono', title: 'app-server 方法：' + a.method }, a.method.replace(/^item\//, '')) : null),
      body, h('div', { class: 'cx-qact cx-aact' }, btns, h('span', { class: 'muted small-text' }, note)));
  }

  focusApproval(aid) { this.focusCard('.cx-acard', 'aid', aid); }

  focusCard(sel, attr, id) {
    const p = this.panel;
    if (!p) return;
    const el = [...p.els.qslot.querySelectorAll(sel)].find((x) => x.dataset[attr] === String(id));
    if (!el) return;
    el.classList.remove('cx-flash');
    void el.offsetWidth;
    el.classList.add('cx-flash');
    setTimeout(() => el.classList.remove('cx-flash'), 1800);
    // 焦点放在卡片本身（tabindex=-1），不放在按钮上：误按回车 / 空格不会把请求批掉
    el.focus({ preventScroll: true });
    el.scrollIntoView({ block: 'nearest' });
  }

  doneEl(row) {
    const r = row.rec || {};
    const ex = r.extra || {};
    const ok = !ex.outcome || /^succe/i.test(String(ex.outcome));
    const files = Array.isArray(ex.files_modified) ? ex.files_modified : [];
    return h('div', { class: 'cx-row cx-done' + (ok ? '' : ' bad') },
      h('div', { class: 'cx-done-head' }, icon(ok ? 'check' : 'stop'), '任务完成' + (ex.outcome ? '（' + ex.outcome + '）' : '')),
      r.text ? h('div', { class: 'md cx-done-md' }, renderMarkdown(String(r.text), this.mdCtx())) : null,
      files.length ? h('div', { class: 'cx-done-files' }, h('span', { class: 'muted' }, '改动文件：'), files.map((f) => h('span', { class: 'chip mono', title: String(f) }, String(f).slice(String(f).lastIndexOf('/') + 1) || String(f)))) : null);
  }

  // ---------------------------------------------------------------- 提问卡（面板输入框上方）

  renderQuestions() {
    const p = this.panel;
    if (!p) return;
    const t = p.s.codex.get(p.key);
    const sum = t && t.summary;
    const live = CD.statusOf(sum).active;
    const qs = live ? CD.pendingQuestions(sum) : [];
    const aps = live ? CD.pendingApprovals(sum) : [];
    const ui = this.uiOf(p.s, p.key);
    const comp = CD.composerState({ sum, text: 'x' });
    const canAnswer = comp.action != null;
    const key = JSON.stringify([qs, aps, ui.busy, [...ui.answered], [...ui.decided], ui.answerQid, canAnswer, [...p.aOpen]]);
    if (key === p.qKey) return;
    p.qKey = key;
    p.els.qslot.replaceChildren(...aps.map((a) => this.approvalCard(a, ui, comp)), ...qs.map((q) => {
      const sent = ui.answered.has(q.qid);
      const dis = !canAnswer || ui.busy || sent;
      const opts = q.options.map((o, i) => {
        const rec = CD.isRecommended(o, q.recommend, i);
        const b = h('button', { class: 'cx-qopt' + (rec ? ' rec' : ''), type: 'button', disabled: dis, title: '把这个选项作为 ' + q.qid + ' 的回答交给 Codex' },
          h('span', { class: 'cx-qopt-t' }, o), rec ? h('span', { class: 'cx-rec' }, '推荐') : null);
        // 只响应真正的点击 / 单次回车：按住回车的自动重复不触发（按键 repeat 的默认动作会再点一次按钮）
        b.addEventListener('keydown', (e) => { if (e.repeat && (e.key === 'Enter' || e.key === ' ')) e.preventDefault(); });
        b.addEventListener('click', () => this.ctl(p.s, p.key, 'answer', { text: o, qid: q.qid }));
        return b;
      });
      const own = h('button', { class: 'btn ghost small', type: 'button', disabled: dis, title: '在下方输入框里写答案（Enter 发送）' }, icon('edit'), '自己写答案');
      own.addEventListener('click', () => this.setAnswer(q.qid));
      const qrec = p.tl && p.tl.questions.get(q.qid);
      const src = CD.questionSource(q) || (qrec ? CD.questionSource(qrec.rec) : null);
      return h('div', { class: 'cx-qcard', tabindex: '-1', dataset: { qid: q.qid } },
        h('div', { class: 'cx-qhead' }, icon('question'), h('span', { class: 'cx-qlabel' }, 'Codex 在问 ' + q.qid),
          src ? h('span', { class: 'cx-tag src', title: 'Codex 自己的提问（requestUserInput），不是问指挥者的 ask_commander' }, src) : null,
          q.blocking ? h('span', { class: 'cx-tag warn', title: 'Codex 在等这个答案才能继续' }, '阻塞') : h('span', { class: 'cx-tag' }, '不阻塞'),
          q.from_subagent ? h('span', { class: 'cx-tag' }, '来自子代理') : null),
        h('div', { class: 'cx-qtext md' }, renderMarkdown(q.question || q.qid)),
        opts.length ? h('div', { class: 'cx-qopts' }, opts) : null,
        q.why ? h('div', { class: 'cx-qwhy' }, h('b', null, '理由：'), q.why) : null,
        q.impact ? h('div', { class: 'cx-qwhy' }, h('b', null, '影响：'), q.impact) : null,
        h('div', { class: 'cx-qact' }, own, h('span', { class: 'muted small-text' },
          sent ? '已提交回答，等 Codex 收到…' : !canAnswer ? comp.note : '点选项 = 直接回答；Claude 也可能会回答它，先到的生效')));
    }));
    p.els.qslot.hidden = !qs.length && !aps.length;
    for (const aid of [...ui.decided]) if (!aps.some((a) => a.aid === aid)) ui.decided.delete(aid);   // 已处理掉的不再记
    if (ui.answerQid && !qs.some((q) => q.qid === ui.answerQid)) this.setAnswer(null);
  }

  focusQuestion(qid) { this.focusCard('.cx-qcard', 'qid', qid); }

  setAnswer(qid) {
    const p = this.panel;
    if (!p) return;
    const ui = this.uiOf(p.s, p.key);
    ui.answerQid = qid;
    p.qKey = '';
    this.renderQuestions();
    this.renderComposer();
    if (qid) p.els.input.focus();
  }

  // ---------------------------------------------------------------- 输入框

  bindComposer() {
    const p = this.panel;
    const els = p.els;
    const ui = this.uiOf(p.s, p.key);
    els.input.value = ui.text || '';
    p.sizer = new AutoSize(els.input);
    els.input.addEventListener('input', () => { ui.text = els.input.value; p.sizer.update(); this.renderComposer(); });
    els.input.addEventListener('keydown', (e) => {
      if (e.key !== 'Enter' || e.shiftKey || e.altKey) return;
      if (e.isComposing || e.keyCode === 229) return;   // 输入法组字中：回车是选字，不发送
      e.preventDefault();
      this.submit(!!(e.metaKey || e.ctrlKey), true);
    });
    els.send.addEventListener('click', (e) => this.submit(!!(e.metaKey || e.ctrlKey), false));
    requestAnimationFrame(() => p.sizer.update(true));
  }

  compState() {
    const p = this.panel;
    const t = p.s.codex.get(p.key);
    const ui = this.uiOf(p.s, p.key);
    return CD.composerState({ sum: t && t.summary, text: p.els.input.value, meta: this.meta, busy: ui.busy, interrupting: !!ui.interrupting, answerQid: ui.answerQid });
  }

  renderComposer() {
    const p = this.panel;
    if (!p) return;
    const ui = this.uiOf(p.s, p.key);
    const cs = this.compState();
    const key = JSON.stringify([cs, ui.answerQid]);
    if (key === p.compKey) return;
    p.compKey = key;
    const els = p.els;
    els.input.disabled = cs.inputDisabled;
    if (els.input.placeholder !== (cs.placeholder || '')) els.input.placeholder = cs.placeholder || '';
    els.send.disabled = cs.disabled;
    els.send.title = cs.title || '';
    els.send.className = 'btn small cx-send ' + (cs.action === 'interrupt' ? 'danger-ghost' : 'primary') + (cs.action ? ' act-' + cs.action : '');
    els.send.replaceChildren(ui.busy ? spinner() : cs.action === 'interrupt' ? icon('stop') : cs.action === 'queue' ? icon('clock') : icon('send'), h('span', null, cs.label));
    els.cnote.textContent = cs.note || (ui.answerQid ? '' : cs.action === 'interrupt' || !cs.inputDisabled ? 'Enter 插话 · ⌘Enter 排队' : '');
    els.cnote.classList.toggle('warn', !!cs.note);
    els.comp.classList.toggle('disabled', cs.inputDisabled);
    els.amode.hidden = !ui.answerQid;
    if (ui.answerQid) {
      const x = h('button', { class: 'icon-btn cx-amode-x', type: 'button', title: '退出回答（Esc）', 'aria-label': '退出回答' }, icon('x'));
      x.addEventListener('click', () => this.setAnswer(null));
      els.amode.replaceChildren(icon('question'), h('span', null, '正在回答 ' + ui.answerQid + '：Enter 发送，答案会交给 Codex'), x);
    }
  }

  submit(metaKey, fromKey) {
    const p = this.panel;
    if (!p) return;
    const ui = this.uiOf(p.s, p.key);
    const t = p.s.codex.get(p.key);
    const cs = CD.composerState({ sum: t && t.summary, text: p.els.input.value, meta: metaKey || this.meta, busy: ui.busy, interrupting: !!ui.interrupting, answerQid: ui.answerQid });
    if (!cs.action || cs.disabled) return;
    if (cs.action === 'interrupt' && fromKey) return;   // 打断只能点按钮（空输入框里误按回车不打断）
    const text = p.els.input.value.trim();
    if (cs.action !== 'interrupt' && text.length > CD.MAX_MSG) { this.toast('消息太长（' + text.length + ' 字），最多 ' + CD.MAX_MSG + ' 字', 'warn'); return; }
    this.ctl(p.s, p.key, cs.action, { text, qid: ui.answerQid, fromInput: true });
  }

  /** 发 codexctl 操作（只由用户点击 / 回车调用；审批只由点击审批卡的按钮调用）；同一任务串行 */
  async ctl(s, key, action, { text = '', qid = null, aid = null, decision = null, fromInput = false } = {}) {
    const ui = this.uiOf(s, key);
    if (ui.busy) return false;
    ui.busy = true;
    this.rerenderCtl(s, key);
    const body = { action };
    if (action === 'approve') { body.aid = aid; body.decision = decision; }
    else if (action !== 'interrupt') body.text = text;
    if (action === 'answer') body.qid = qid;
    let ok = false;
    try {
      const r = await this.api.post(this.api.sessionPath(s.sid, '/codex/' + encodeURIComponent(key) + '/ctl'), body);
      ok = true;
      const msg = CD.ctlToast(action, qid, r);
      this.toast(action === 'approve' ? '已' + (CD.DECISION_TEXT[decision] || ('选择「' + decision + '」')) + ' ' + aid + '：Codex 会收到这个决定' : msg.text);
      if (action === 'approve' && aid) ui.decided.add(aid);
      if (msg.warning) this.toast(msg.warning, 'warn', 9000);
      if (action === 'interrupt') ui.interrupting = { at: Date.now() / 1000 };
      if (action === 'answer' && qid) { ui.answered.add(qid); if (ui.answerQid === qid) ui.answerQid = null; }
      if (fromInput) {   // 只有输入框里仍是发出去的那段才清空：请求期间（最长近 2 分钟）又改过的内容不丢
        const p = this.panel;
        if (p && p.s === s && p.key === key) {
          if (CD.clearAfterSend(p.els.input.value, text)) { p.els.input.value = ''; ui.text = ''; p.sizer.update(); }
        } else if (CD.clearAfterSend(ui.text, text)) ui.text = '';
      }
    } catch (e) {
      const m = (e && e.message) || String(e);
      if (e && e.status === 409) this.toast(m, 'warn', 8000);
      else if (e && e.status === 503) this.toast('不能发送：' + m, 'error', 8000);
      else this.toast('发送失败：' + m, 'error', 8000);
    } finally {
      ui.busy = false;
      this.rerenderCtl(s, key);
    }
    return ok;
  }

  rerenderCtl(s, key) {
    const p = this.panel;
    if (!p || p.s !== s || p.key !== key) return;
    p.qKey = '';
    this.renderQuestions();
    this.renderComposer();
  }
}

/** 拼进 CSS 选择器的值（qid 来自 state.json，可能含引号） */
function cssEsc(v) {
  return typeof CSS !== 'undefined' && CSS.escape ? CSS.escape(String(v)) : String(v).replace(/["\\]/g, '\\$&');
}

/** replaceChildren 但跳过 null / false（DOM 的 replaceChildren(null) 会插入文字 "null"） */
function put(el, ...kids) { el.replaceChildren(...kids.filter((k) => k != null && k !== false)); }

/** 长路径只留结尾（最有信息量的部分）：/home/x/a/b/c → ~/…/b/c */
function tailPath(p, n) {
  const s = String(p).replace(/^\/(?:home|Users)\/[^/]+/, '~');
  return s.length > n ? '…' + s.slice(s.length - n + 1) : s;
}

/** 时:分（今天）或 月-日 时:分 */
function fmtClock(sec) {
  const d = new Date(sec * 1000);
  if (isNaN(d)) return '';
  const hm = d.toLocaleTimeString('zh-CN', { hour: '2-digit', minute: '2-digit', hour12: false });
  return d.toDateString() === new Date().toDateString() ? hm : (d.getMonth() + 1) + '月' + d.getDate() + '日 ' + hm;
}
