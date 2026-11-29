// 左侧侧栏宽度可拖动（docs/SPEC_V2_TUI.md §15.3；用户需求「左侧的会话可以让我使用鼠标进行拉伸的，就是可以拉伸宽度」）。
// 侧栏右缘一个拖拽手柄（role=separator，可 Tab 聚焦；做法同右侧预览面板的左缘手柄 §10.4）：
//   - 按住拖动实时改宽度（pointer capture：拖出窗口也能正常结束；每帧最多写一次；拖动中整页不选中文字、光标保持 col-resize）
//   - 双击恢复默认 288px（= style.css 的 --side-w；删掉保存的值）
//   - 键盘：←/→ 每次 10px（Shift 50px），Home / End = 最小 / 当前允许的最大
// 宽度写成 <html> 上的 CSS 变量 --sb-w（theme.js 在首帧前就按保存值写好，不会先按 288px 排一遍再变宽）；
// style.css 只在宽窗口（≥ 821px）用它：窄窗口的侧栏抽屉、手机远程访问（app.js 不创建手柄、theme.js 不写变量）都不受影响。
// 偏好存 localStorage「ccr.sbw」；实际宽度 = 偏好按当前窗口夹紧（clampWidth）：220–560px、不超过窗口宽度的 40%，
// 并给主区域（除去停靠在右侧的预览面板）至少留 400px。窗口变窄 / 预览面板打开或变宽时自动收窄，变回来时恢复到偏好。
// 纯前端：不发请求、不按键、不碰剪贴板。

export const SBW_KEY = 'ccr.sbw';
export const SB_DEFAULT = 288;   // 与 style.css 的 --side-w 一致
export const SB_MIN = 220;
export const SB_MAX = 560;
export const SB_RATIO = 0.4;     // 最多占窗口宽度的 40%
export const MAIN_MIN = 400;     // 主区域（时间线 + 输入框）至少留这么宽
export const SB_STEP = 10;       // ←/→
export const SB_STEP_BIG = 50;   // Shift+←/→

const num = (v) => { const n = Number(v); return Number.isFinite(n) ? n : 0; };

/** 当前允许的最大宽度：窗口宽 vw、右侧停靠面板占去 reserved（不会小于 SB_MIN：再窄的窗口也保留最小宽度） */
export function maxWidth(vw, reserved = 0) {
  const v = Math.max(0, num(vw));
  const r = Math.max(0, num(reserved));
  return Math.max(SB_MIN, Math.min(SB_MAX, Math.floor(v * SB_RATIO), Math.floor(v - r - MAIN_MIN)));
}

/** 任意宽度 → 当前窗口下的合法宽度（整数 px；非数字按默认宽度） */
export function clampWidth(w, vw, reserved = 0) {
  const n = Number(w);
  const x = w != null && w !== '' && Number.isFinite(n) ? Math.round(n) : SB_DEFAULT;
  return Math.min(maxWidth(vw, reserved), Math.max(SB_MIN, x));
}

/** localStorage 里的值 → 偏好宽度（整数，夹在 SB_MIN–SB_MAX）；没有 / 非法 = null（默认宽度） */
export function parseStored(v) {
  if (v == null || v === '') return null;
  const n = Number(v);
  if (!Number.isFinite(n) || n <= 0) return null;
  return Math.min(SB_MAX, Math.max(SB_MIN, Math.round(n)));
}

/** 手柄上的按键 → 新宽度（已夹紧）；不处理的键 = null。cur = 当前宽度，max = 当前允许的最大宽度 */
export function keyWidth(e, cur, max) {
  if (!e || e.altKey || e.ctrlKey || e.metaKey) return null;
  const hi = Math.max(SB_MIN, num(max) || SB_MAX);
  const step = e.shiftKey ? SB_STEP_BIG : SB_STEP;
  let w;
  if (e.key === 'ArrowLeft') w = num(cur) - step;
  else if (e.key === 'ArrowRight') w = num(cur) + step;
  else if (e.key === 'Home') w = SB_MIN;
  else if (e.key === 'End') w = hi;
  else return null;
  return Math.min(hi, Math.max(SB_MIN, Math.round(w)));
}

/** 停靠（参与布局、没有 position:fixed）且显示着的元素的宽度；隐藏 / 覆盖层 / 不存在 = 0。用于右侧预览面板 */
export function dockedWidth(el) {
  if (!el || !el.isConnected || el.hidden) return 0;
  const win = el.ownerDocument && el.ownerDocument.defaultView;
  if (!win || win.getComputedStyle(el).position === 'fixed') return 0;
  return el.getBoundingClientRect().width || 0;
}

/**
 * 侧栏右缘的拖拽手柄。sidebar = <aside id="sidebar">（手柄挂在它里面，最后一个子元素）。
 * opts：key（localStorage 键，回放页用自己的）；target（写 --sb-w 的元素，默认 sidebar 所在文档的 <html>）；
 *       reserve()（右侧停靠面板占去的宽度）；wrap(apply)（改宽度时包一层：app.js 用它保持时间线的阅读位置，同聊天宽度）；
 *       persist（false = 不读写 localStorage）。
 */
export class SidebarResizer {
  constructor(sidebar, { key = SBW_KEY, target = null, reserve = null, wrap = null, persist = true } = {}) {
    this.side = sidebar;
    this.doc = sidebar.ownerDocument;
    this.win = this.doc.defaultView;
    this.target = target || this.doc.documentElement;
    this.key = key;
    this.persist = persist;
    this.reserve = typeof reserve === 'function' ? reserve : () => 0;
    this.wrap = typeof wrap === 'function' ? wrap : null;
    this.pref = persist ? parseStored(this.read()) : null;   // null = 默认宽度
    this.width = -1;
    this.drag = null;
    this.ro = null;
    const hd = this.doc.createElement('div');
    hd.className = 'sb-resize';
    hd.tabIndex = 0;
    const attrs = { role: 'separator', 'aria-orientation': 'vertical', 'aria-label': '调整侧栏宽度', 'aria-valuemin': String(SB_MIN),
      title: '拖拽调整侧栏宽度（双击恢复默认）' };
    if (sidebar.id) attrs['aria-controls'] = sidebar.id;
    for (const [k, v] of Object.entries(attrs)) hd.setAttribute(k, v);
    this.handle = hd;
    sidebar.appendChild(hd);
    this.on = {
      down: (e) => this.onDown(e),
      move: (e) => this.onMove(e),
      up: (e) => this.onUp(e),
      lost: (e) => { if (this.drag && e.pointerId === this.drag.id) this.end(); },
      blur: () => this.end(),
      dbl: (e) => { e.preventDefault(); this.reset(); },
      key: (e) => this.onKey(e),
      resize: () => this.reclamp(),
      storage: (e) => { if (this.persist && (e.key === this.key || e.key === null)) { this.pref = parseStored(this.read()); this.reclamp(); } },
    };
    hd.addEventListener('pointerdown', this.on.down);
    hd.addEventListener('lostpointercapture', this.on.lost);
    hd.addEventListener('dblclick', this.on.dbl);
    hd.addEventListener('keydown', this.on.key);
    this.win.addEventListener('resize', this.on.resize);
    this.win.addEventListener('storage', this.on.storage);
    this.reclamp();
  }

  // ------------------------------------------------------------ 宽度
  max() { return maxWidth(this.win.innerWidth, this.reserve()); }

  /** 按当前窗口 / 右侧面板把偏好收回到合法值（窗口缩放、预览面板变化、别的标签页改了偏好时调用） */
  reclamp() {
    if (this.drag) return;   // 拖动中以指针为准（move 里已经夹紧）
    this.apply(clampWidth(this.pref == null ? SB_DEFAULT : this.pref, this.win.innerWidth, this.reserve()));
  }

  /** 写 --sb-w（宽度变了才写）并刷新 aria */
  apply(w) {
    const max = this.max();
    if (w !== this.width) {
      const set = () => { this.width = w; this.target.style.setProperty('--sb-w', w + 'px'); };
      if (this.wrap) this.wrap(set); else set();
    }
    const hd = this.handle;
    hd.setAttribute('aria-valuemax', String(max));
    hd.setAttribute('aria-valuenow', String(this.width));
    hd.setAttribute('aria-valuetext', '侧栏宽度 ' + this.width + ' 像素');
  }

  /** 用户选定的宽度：生效并保存为偏好 */
  choose(w) {
    w = clampWidth(w, this.win.innerWidth, this.reserve());
    this.pref = w;
    this.apply(w);
    this.save(String(w));
  }

  /** 恢复默认宽度（双击）：删掉保存的偏好 */
  reset() {
    this.end();
    this.pref = null;
    this.save(null);
    this.reclamp();
  }

  // ------------------------------------------------------------ 拖动
  onDown(e) {
    if (e.button !== 0 || e.isPrimary === false || this.drag) return;
    e.preventDefault();   // 不选中文字、不把焦点移到手柄上
    const d = { id: e.pointerId, x0: e.clientX, w0: this.width, w: this.width, moved: false, raf: 0, captured: false };
    try { this.handle.setPointerCapture(e.pointerId); d.captured = true; } catch (_) { /* 不支持 / 指针已不在：靠 window 上的监听 */ }
    this.drag = d;
    this.handle.classList.add('dragging');
    this.doc.documentElement.classList.add('sb-resizing');
    // 有 pointer capture 时事件都派给手柄（冒泡到 window）；没有时 window 上照样收得到
    this.win.addEventListener('pointermove', this.on.move);
    this.win.addEventListener('pointerup', this.on.up);
    this.win.addEventListener('pointercancel', this.on.up);
    this.win.addEventListener('blur', this.on.blur);
  }

  onMove(e) {
    const d = this.drag;
    if (!d || e.pointerId !== d.id) return;
    if (e.buttons === 0 && e.pointerType === 'mouse') { this.end(); return; }   // 松开时没收到 pointerup（拖出窗口又没有 capture）
    const w = clampWidth(d.w0 + (e.clientX - d.x0), this.win.innerWidth, this.reserve());
    if (w === d.w) return;
    d.w = w;
    d.moved = true;
    if (!d.raf) d.raf = this.win.requestAnimationFrame(() => { d.raf = 0; if (this.drag === d) this.apply(d.w); });   // 每帧最多重排一次
  }

  onUp(e) {
    if (this.drag && e.pointerId === this.drag.id) this.end();
  }

  /** 结束拖动：补上最后一帧、保存（真的拖过才保存：双击的两次按下不写） */
  end() {
    const d = this.drag;
    if (!d) return;
    this.drag = null;
    if (d.raf) this.win.cancelAnimationFrame(d.raf);
    this.win.removeEventListener('pointermove', this.on.move);
    this.win.removeEventListener('pointerup', this.on.up);
    this.win.removeEventListener('pointercancel', this.on.up);
    this.win.removeEventListener('blur', this.on.blur);
    if (d.captured) { try { if (this.handle.hasPointerCapture(d.id)) this.handle.releasePointerCapture(d.id); } catch (_) { /* 忽略 */ } }
    this.handle.classList.remove('dragging');
    this.doc.documentElement.classList.remove('sb-resizing');
    if (d.moved) this.choose(d.w);
  }

  // ------------------------------------------------------------ 键盘
  onKey(e) {
    const w = keyWidth(e, this.width, this.max());
    if (w == null) return;
    e.preventDefault();
    if (w !== this.width) this.choose(w);   // 已经到头（例如窗口太窄、偏好被收窄了）：不改偏好
  }

  // ------------------------------------------------------------ 其它
  /** 右侧停靠面板（预览面板）显示 / 隐藏 / 改宽度时收回侧栏 */
  watch(el) {
    if (!el || typeof this.win.ResizeObserver !== 'function') return;
    if (!this.ro) this.ro = new this.win.ResizeObserver(() => this.reclamp());
    this.ro.observe(el);
  }

  read() { try { return this.win.localStorage.getItem(this.key); } catch (_) { return null; } }
  save(v) {
    if (!this.persist) return;
    try { if (v == null) this.win.localStorage.removeItem(this.key); else this.win.localStorage.setItem(this.key, v); } catch (_) { /* 隐私模式：只在本页生效 */ }
  }

  /** 拆掉手柄与监听（回放页用；不删 --sb-w） */
  destroy() {
    this.end();
    const hd = this.handle;
    hd.removeEventListener('pointerdown', this.on.down);
    hd.removeEventListener('lostpointercapture', this.on.lost);
    hd.removeEventListener('dblclick', this.on.dbl);
    hd.removeEventListener('keydown', this.on.key);
    this.win.removeEventListener('resize', this.on.resize);
    this.win.removeEventListener('storage', this.on.storage);
    if (this.ro) this.ro.disconnect();
    hd.remove();
  }
}
