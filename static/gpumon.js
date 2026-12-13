// GPU 监控（docs/SPEC_V2_TUI.md §16）：服务器 Slurm 作业里每张 GPU 的实时状态 + 后台空闲提醒。后端 ccr/gpumon.py。
//
// - 侧栏「我的作业」右边的「GPU」按钮（#gpu-btn）：角标 = summary.idle（空闲满阈值、作业没静音的卡数，琥珀色）；
//   summary.enabled=false（没配置服务器）时隐藏，与 serverui.js 一致。再点一次 = 关闭面板。
// - 右侧 GPU 面板：**独立面板**（.pv.gpu-pv，外观、拖宽度、窄窗口覆盖层都复用预览面板的样式）。没有做成预览面板里的固定标签，
//   因为预览面板的标签挂在「当前会话」上（没选会话 / 空白页时打不开），而 GPU 与会话无关。与预览面板互斥：打开 GPU 时预览收成右缘胶囊，
//   预览重新展开时 GPU 面板关掉（app.js 接线）。打开时每 2 秒 GET /api/gpu（首次拿 10 分钟历史，之后带 since 增量），
//   关闭 / 页面隐藏时停止轮询。
// - 后台提醒：常驻每 30 秒 GET /api/gpu/summary（不算"有人在看"）。新 Alert（id > localStorage 里记的已提醒 id；从没记过 → 只建基线；
//   超过 10 分钟的旧 Alert 不提醒；多窗口共用 localStorage 去重）→ 页面右上角提示（可点「查看」）+ 原生窗口不在前台时发 macOS 系统通知
//   （sysnotify.js 的同一通道，sid = gpu-<jobid>，跟随用户的系统通知开关；点通知 → 打开 GPU 面板并滚到该作业）。程序坞角标不计入。
// - 设置弹窗「GPU 监控」一节（gpuSettingsSection）：空闲提醒开关 + 分钟数（config.gpu_idle_alert_min，0 = 关闭，5–240）、
//   「采集张量核等 GPM 指标」（config.gpu_gpm）。没配置服务器时不显示。
// 只发 GET /api/gpu*、用户点击时的 POST /api/gpu/queue、/api/gpu/mute、/api/gpu/rescan、/api/config；不碰剪贴板、不碰 claude。
// 纯函数在 gpudata.js（node 单测 tests/test_gpumon_ui.py）；DOM 在回放自测页「14q」节。
import { h, icon, spinner } from './dom.js';
import { hasServer } from './serverui.js';
import { sysNotify } from './sysnotify.js';
import * as G from './gpudata.js';

export const SUMMARY_MS = 30000;
export const PANEL_MS = 2000;
export const W_DEFAULT = 560;
const NOTE_VISIBLE_MS = 30000;     // 页面内提示：页面可见后 30 秒自动收起
const MAX_NOTES = 3;
const STALE_S = 30;                // 一张卡这么久没有新数据 → 标「数据未更新」
const SVG_NS = 'http://www.w3.org/2000/svg';
const VW = 300;                    // 迷你曲线的 viewBox 宽度（preserveAspectRatio=none 横向拉伸，线宽不随之变）

const isNum = (v) => typeof v === 'number' && Number.isFinite(v);

function svgEl(tag, attrs) {
  const el = document.createElementNS(SVG_NS, tag);
  for (const [k, v] of Object.entries(attrs || {})) el.setAttribute(k, String(v));
  return el;
}

function safeStorage(s) {
  if (s !== undefined) return s;
  try { return window.localStorage; } catch (_) { return null; }
}

// ================================================================ 迷你曲线
/**
 * 一张小折线图（最近 10 分钟，y 轴固定范围由 range() 给）。单条：标题 + 读数；多条：图例里直接带数值（直接标注，不靠颜色认线），
 * 不再写标题。读数平时 = 最新值，悬停 = 那个时刻的值（多条时右侧写「x 分钟前」）。
 */
class Spark {
  constructor({ title, series, height = 40, range, fmt, cls = '' }) {
    this.series = series;
    this.height = height;
    this.range = range;
    this.fmt = fmt;
    this.hist = null;
    this.t0 = 0;
    this.t1 = 1;
    this.now = 0;
    this.title = title;
    this.readout = h('span', { class: 'gpu-spark-v mono' });
    this.lgVals = series.map(() => h('b', { class: 'gpu-lg-v mono' }));
    const legend = series.length > 1
      ? h('span', { class: 'gpu-legend' }, series.map((s, k) => h('span', { class: 'gpu-lg' }, h('i', { class: 'gpu-sw ' + s.cls }), s.label, this.lgVals[k])))
      : null;
    this.svg = svgEl('svg', { viewBox: '0 0 ' + VW + ' ' + height, preserveAspectRatio: 'none', class: 'gpu-spark-svg', role: 'img', 'aria-label': title });
    this.svg.style.height = height + 'px';
    this.svg.appendChild(svgEl('line', { x1: 0, x2: VW, y1: 0.5, y2: 0.5, class: 'gpu-grid' }));
    this.svg.appendChild(svgEl('line', { x1: 0, x2: VW, y1: height - 0.5, y2: height - 0.5, class: 'gpu-grid base' }));
    this.paths = series.map((s) => { const p = svgEl('path', { d: '', class: 'gpu-ln ' + s.cls }); this.svg.appendChild(p); return p; });
    this.hv = svgEl('line', { x1: 0, x2: 0, y1: 0, y2: height, class: 'gpu-hv' });
    this.hv.style.display = 'none';
    this.svg.appendChild(this.hv);
    this.el = h('div', { class: 'gpu-spark' + (cls ? ' ' + cls : '') },
      h('div', { class: 'gpu-spark-head' }, legend ? null : h('span', { class: 'gpu-spark-t' }, title), legend, h('span', { class: 'spacer' }), this.readout),
      this.svg);
    this.hoverI = -1;
    this.svg.addEventListener('pointermove', (e) => this.hover(e));
    this.svg.addEventListener('pointerleave', () => { this.hoverI = -1; this.hv.style.display = 'none'; this.showReadout(-1); });
  }

  update(hist, t0, t1, now, ctx) {
    this.hist = hist;
    this.t0 = t0;
    this.t1 = t1;
    this.now = now;
    this.ctx = ctx;
    const [ymin, ymax] = this.range(hist, ctx);
    const gap = Math.max(10, 3 * ((ctx && ctx.interval) || 2));
    this.series.forEach((s, k) => {
      const d = hist ? G.sparkPath(hist.t, hist[s.key], { t0, t1, w: VW, h: this.height, ymin, ymax, gap, pad: 1.5 }) : '';
      if (this.paths[k].getAttribute('d') !== d) this.paths[k].setAttribute('d', d);
    });
    this.showReadout(this.hoverI);
  }

  hover(e) {
    const hs = this.hist;
    if (!hs || !hs.t.length) return;
    const r = this.svg.getBoundingClientRect();
    if (!(r.width > 0)) return;
    const x = ((e.clientX - r.left) / r.width) * VW;
    const i = G.nearestIndex(hs.t, x, this.t0, this.t1, VW);
    if (i < 0) return;
    this.hoverI = i;
    const hx = ((hs.t[i] - this.t0) / (this.t1 - this.t0 || 1)) * VW;
    this.hv.setAttribute('x1', hx.toFixed(1));
    this.hv.setAttribute('x2', hx.toFixed(1));
    this.hv.style.display = '';
    this.showReadout(i);
  }

  showReadout(i) {
    const hs = this.hist;
    const n = hs ? hs.t.length : 0;
    const k = i >= 0 && i < n ? i : n - 1;
    const hovering = i >= 0 && i < n;
    const vals = this.series.map((s) => (k < 0 ? G.DASH : this.fmt(hs[s.key][k], s.key)));
    let text;
    if (this.series.length > 1) {
      vals.forEach((v, j) => { if (this.lgVals[j].textContent !== v) this.lgVals[j].textContent = v; });
      text = hovering ? G.agoText(hs.t[k], this.now) : '';
    } else {
      text = hovering ? G.agoText(hs.t[k], this.now) + '：' + vals[0] : vals[0];
    }
    if (this.readout.textContent !== text) this.readout.textContent = text;
    this.el.classList.toggle('hovering', hovering);
    this.svg.setAttribute('aria-label', this.title + '（最近 10 分钟）：' + this.series.map((s, j) => s.label + ' ' + vals[j]).join('，'));
  }
}

// ================================================================ 一张卡
const METRICS = [
  { key: 'util', label: 'GPU 利用率', cls: 's-util', gpm: false,
    tip: 'GPU 利用率（nvidia-smi 的 utilization.gpu）= 采样周期里有 kernel 在跑的时间比例。100% 不代表算力用满，看 SM 活跃和张量核。' },
  { key: 'sm_active', label: 'SM 活跃', cls: 's-plain', gpm: true, tip: 'SM 活跃度（GPM SM Activity）：SM 上至少有一个 warp 在跑的周期比例，比利用率更接近“算力用了多少”。' },
  { key: 'tensor', label: '张量核', cls: 's-tensor', gpm: true, tip: '张量核（Tensor Core）活跃度（GPM Tensor Activity）。' },
  { key: 'dram', label: '显存带宽', cls: 's-plain', gpm: true, tip: 'DRAM 带宽利用率（GPM DRAM Activity）。' },
  { key: 'sm_occupancy', label: 'SM 占用率', cls: 's-plain', gpm: true, tip: 'SM 占用率（GPM SM Occupancy）：驻留 warp 数占上限的比例。' },
];

function fmtSeries(v, key) {
  if (key === 'power_w') return isNum(v) ? Math.round(v) + ' W' : G.DASH;
  if (key === 'temp_c') return G.fmtTemp(v);
  return G.fmtPct(v);
}

class GpuCard {
  constructor(key) {
    this.key = key;
    this.idx = h('b', { class: 'gpu-idx' });
    this.model = h('span', { class: 'gpu-model' });
    this.node = h('span', { class: 'gpu-node mono', hidden: true });
    this.idle = h('span', { class: 'gpu-idle', hidden: true });
    this.stale = h('span', { class: 'gpu-stale', hidden: true });
    const tile = (label) => {
      const val = h('span', { class: 'gpu-tile-v mono' });
      const sub = h('span', { class: 'gpu-tile-s' });
      const bar = h('i');
      const el = h('div', { class: 'gpu-tile' }, h('span', { class: 'gpu-tile-l' }, label), val, sub);
      return { el, val, sub, bar };
    };
    this.temp = tile('温度');
    this.power = tile('功率');
    this.mem = tile('显存');
    for (const t of [this.power, this.mem]) t.el.appendChild(h('span', { class: 'gpu-tbar' }, t.bar));
    this.metrics = METRICS.map((m) => {
      const bar = h('i', { class: m.cls });
      const val = h('span', { class: 'gpu-m-v mono' });
      const row = h('div', { class: 'gpu-m', title: m.tip, 'data-m': m.key }, h('span', { class: 'gpu-m-l' }, m.label), h('span', { class: 'gpu-m-bar' }, bar), val);
      return { ...m, row, bar, val };
    });
    this.spUtil = new Spark({ title: '利用率 / 张量核', height: 44, cls: 'wide',
      series: [{ key: 'util', label: '利用率', cls: 's-util' }, { key: 'tensor', label: '张量核', cls: 's-tensor' }],
      range: () => [0, 100], fmt: fmtSeries });
    this.spPower = new Spark({ title: '功率', height: 30, series: [{ key: 'power_w', label: '功率', cls: 's-plain' }],
      range: (hs, ctx) => [0, isNum(ctx && ctx.powerLimit) ? ctx.powerLimit : Math.max(100, G.seriesMax(hs && hs.power_w) || 0)], fmt: fmtSeries });
    this.spTemp = new Spark({ title: '温度', height: 30, series: [{ key: 'temp_c', label: '温度', cls: 's-plain' }],
      range: (hs) => [20, Math.max(90, (G.seriesMax(hs && hs.temp_c) || 0) + 5)], fmt: fmtSeries });
    this.thr = h('div', { class: 'gpu-thr' });
    this.procs = h('div', { class: 'gpu-procs' });
    this.foot = h('div', { class: 'gpu-foot' });
    this.queueSlot = h('div', { class: 'gpuq-card', hidden: true });
    this.el = h('div', { class: 'gpu-card', 'data-key': key },
      h('div', { class: 'gpu-card-head' }, this.idx, this.model, this.node, h('span', { class: 'spacer' }), this.stale, this.idle),
      this.queueSlot,
      h('div', { class: 'gpu-tiles' }, this.temp.el, this.power.el, this.mem.el),
      h('div', { class: 'gpu-metrics' }, this.metrics.map((m) => m.row)),
      h('div', { class: 'gpu-charts' }, this.spUtil.el, h('div', { class: 'gpu-charts-2' }, this.spPower.el, this.spTemp.el)),
      this.thr, this.procs, this.foot);
  }

  update(g, ctx) {
    const set = (el, text) => { if (el.textContent !== text) el.textContent = text; };
    set(this.idx, 'GPU ' + (isNum(g.index) ? g.index : '?'));
    set(this.model, G.shortGpuName(g.name));
    this.model.title = g.uuid ? g.name + '\n' + g.uuid : (g.name || '');
    this.node.hidden = !ctx.multiNode;
    set(this.node, g.node || '');
    // 空闲 chip；满阈值（且作业没静音）→ 卡片琥珀描边
    const it = G.idleText(g.idle_since, ctx.now);
    this.idle.hidden = !it;
    set(this.idle, it);
    const over = !ctx.muted && G.isOverIdle(g, ctx.now, ctx.alertMin);
    this.el.classList.toggle('over', over);
    this.idle.classList.toggle('over', over);
    this.idle.title = it ? '60 秒平均利用率 < 5% 的连续时间（从监控看到这张卡开始算）' + (over ? '；已超过提醒阈值 ' + ctx.alertMin + ' 分钟' : '') : '';
    const age = isNum(g.t) && isNum(ctx.now) ? ctx.now - g.t : null;
    const stale = age != null && age > STALE_S;
    this.stale.hidden = !stale;
    set(this.stale, stale ? '数据 ' + Math.round(age) + ' 秒未更新' : '');
    this.el.classList.toggle('stale', stale);
    // 温度：按离降频温度的余量变色（< 10 °C 红、< 20 °C 琥珀）
    const lv = G.tempLevel(g.temp_margin_c);
    this.temp.el.dataset.level = lv || '';
    set(this.temp.val, G.fmtTemp(g.temp_c));
    set(this.temp.sub, isNum(g.temp_margin_c) ? '余量 ' + Math.round(g.temp_margin_c) + ' °C' : isNum(g.mem_temp_c) ? '显存 ' + G.fmtTemp(g.mem_temp_c) : '');
    this.temp.el.title = '核心温度 ' + G.fmtTemp(g.temp_c) + (isNum(g.mem_temp_c) ? '；显存温度 ' + G.fmtTemp(g.mem_temp_c) : '')
      + (isNum(g.temp_margin_c) ? '；离降频温度还有 ' + Math.round(g.temp_margin_c) + ' °C（余量）' + (lv === 'crit' ? '，很近，可能过热降频' : lv === 'warn' ? '，偏近' : '') : '');
    // 功率
    const pl = G.powerLevel(g.power_w, g.power_limit_w);
    this.power.el.dataset.level = pl || '';
    set(this.power.val, isNum(g.power_w) ? Math.round(g.power_w) + ' W' : G.DASH);
    set(this.power.sub, isNum(g.power_limit_w) ? '上限 ' + Math.round(g.power_limit_w) + ' W' : '');
    const pr = G.ratioPct(g.power_w, g.power_limit_w);
    this.power.bar.style.width = (pr || 0) + '%';
    this.power.el.title = '功率 ' + G.fmtPower(g.power_w, g.power_limit_w) + (pl === 'warn' ? '（贴着功率上限）' : '');
    // 显存
    set(this.mem.val, isNum(g.fb_used_mb) ? (g.fb_used_mb < 1024 ? Math.round(g.fb_used_mb) + ' MB' : (g.fb_used_mb / 1024).toFixed(1) + ' GB') : G.DASH);
    set(this.mem.sub, isNum(g.fb_total_mb) ? '共 ' + (g.fb_total_mb / 1024).toFixed(1) + ' GB' : '');
    const mr = G.ratioPct(g.fb_used_mb, g.fb_total_mb);
    this.mem.bar.style.width = (mr || 0) + '%';
    this.mem.el.title = '显存 ' + G.fmtMem(g.fb_used_mb, g.fb_total_mb) + (mr != null ? '（' + Math.round(mr) + '%）' : '');
    // 活动条
    for (const m of this.metrics) {
      const v = g[m.key];
      const p = G.clampPct(v);
      m.bar.style.width = (p || 0) + '%';
      set(m.val, G.fmtPct(v));
      let tip = m.tip;
      if (m.key === 'tensor') tip += '细分：HMMA（FP16/BF16）' + G.fmtPct(g.tensor_hmma) + ' · IMMA（INT8）' + G.fmtPct(g.tensor_imma) + ' · DFMA（FP64）' + G.fmtPct(g.tensor_dfma) + '。';
      if (m.gpm && v == null) tip += ctx.gpm ? '\n这张卡 / 驱动不支持 GPM 指标，或采样刚开始（要两次采样后才有值）。' : '\n设置里关闭了 GPM 指标采集。';
      if (m.row.title !== tip) m.row.title = tip;
      m.row.classList.toggle('na', v == null);
    }
    // 迷你曲线（最近 10 分钟）
    const sctx = { interval: ctx.interval, powerLimit: g.power_limit_w };
    this.spUtil.update(g.history, ctx.t0, ctx.t1, ctx.now, sctx);
    this.spPower.update(g.history, ctx.t0, ctx.t1, ctx.now, sctx);
    this.spTemp.update(g.history, ctx.t0, ctx.t1, ctx.now, sctx);
    // 限速原因
    const chips = G.throttleChips(g.throttle);
    const tk = chips.map((c) => c.key).join(',');
    if (this.thr.dataset.k !== tk) {
      this.thr.dataset.k = tk;
      this.thr.replaceChildren(...chips.map((c) => h('span', { class: 'gpu-chip lv-' + c.level, title: c.tip }, c.label)));
    }
    this.thr.hidden = !chips.length;
    // 进程
    const procs = Array.isArray(g.procs) ? g.procs : [];
    const pk = procs.map((p) => p.pid + ':' + p.name + ':' + p.mem_mb).join('|');
    if (this.procs.dataset.k !== pk || !this.procs.childNodes.length) {
      this.procs.dataset.k = pk;
      const shown = procs.slice(0, 4);
      this.procs.replaceChildren(...[
        ...(procs.length ? shown.map((p) => h('div', { class: 'gpu-proc' },
          h('span', { class: 'gpu-proc-n', title: String(p.name || '') }, G.procLabel(p.name)),   // 路径只显示 basename，原文在 title
          h('span', { class: 'gpu-proc-p mono' }, 'pid ' + (isNum(p.pid) ? p.pid : '?')),
          h('span', { class: 'gpu-proc-m mono' }, isNum(p.mem_mb) ? G.fmtMem(p.mem_mb, null) : G.DASH)))
          : [h('div', { class: 'gpu-proc none' }, '没有进程')]),
        procs.length > shown.length ? h('div', { class: 'gpu-proc more' }, '还有 ' + (procs.length - shown.length) + ' 个进程') : null].filter(Boolean));
    }
    set(this.foot, 'SM 时钟 ' + (isNum(g.sm_clock_mhz) ? Math.round(g.sm_clock_mhz) + ' MHz' : G.DASH) + ' · 显存时钟 ' + (isNum(g.mem_clock_mhz) ? Math.round(g.mem_clock_mhz) + ' MHz' : G.DASH)
      + ' · 显存利用率 ' + G.fmtPct(g.mem_util));
  }
}

// ================================================================ 一个作业
class JobSection {
  constructor(jobid, mon) {
    this.jobid = jobid;
    this.mon = mon;
    this.cards = new Map();
    this.title = h('span', { class: 'gpu-job-t' });
    this.agg = h('span', { class: 'gpu-job-agg' });
    this.fold = h('button', { class: 'gpu-job-fold', type: 'button', 'aria-expanded': 'true' }, icon('chevdown', 'gpu-fold-ic'), this.title);
    this.fold.addEventListener('click', () => mon.toggleFold(jobid));
    this.mute = h('button', { class: 'icon-btn gpu-mute', type: 'button' });
    this.mute.addEventListener('click', () => mon.mute(jobid, !this.muted));
    this.st = h('div', { class: 'gpu-job-st', hidden: true });
    this.queue = new QueueView(jobid, mon);
    this.grid = h('div', { class: 'gpu-grid' });
    this.el = h('section', { class: 'gpu-job', 'data-jobid': jobid },
      h('div', { class: 'gpu-job-head' }, this.fold, h('span', { class: 'spacer' }), this.mute),
      this.agg, this.st, this.queue.el, this.grid);
    this.muted = false;
  }

  update(job, ctx) {
    const set = (el, text) => { if (el.textContent !== text) el.textContent = text; };
    set(this.title, G.jobHeadText(job));
    this.fold.title = (ctx.folded ? '展开' : '收起') + '这个作业';
    this.fold.setAttribute('aria-expanded', String(!ctx.folded));
    this.el.classList.toggle('folded', !!ctx.folded);
    set(this.agg, G.jobAggText(job));
    this.agg.hidden = !this.agg.textContent;
    this.muted = !!job.muted;
    this.el.classList.toggle('muted', this.muted);
    if (this.mute.dataset.m !== String(this.muted)) { this.mute.dataset.m = String(this.muted); this.mute.replaceChildren(icon(this.muted ? 'belloff' : 'bell')); }
    this.mute.title = this.muted ? '已静音这个作业的空闲提醒（点一下恢复）' : '静音这个作业的空闲提醒';
    this.mute.setAttribute('aria-label', this.mute.title);
    this.mute.setAttribute('aria-pressed', String(this.muted));
    const stt = G.jobStateText(job);
    this.st.hidden = !stt;
    set(this.st, stt);
    this.st.className = 'gpu-job-st' + (job.state === 'error' ? ' err' : job.state === 'starting' ? ' busy' : '');
    if (job.state === 'starting' && !this.st.querySelector('.spin')) this.st.prepend(spinner());
    this.queue.update(job.queue);
    const gpus = Array.isArray(job.gpus) ? job.gpus : [];
    const multiNode = new Set(gpus.map((g) => g.node)).size > 1;
    const alive = new Set();
    const order = [];
    for (const g of gpus) {
      alive.add(g.key);
      let c = this.cards.get(g.key);
      if (!c) { c = new GpuCard(g.key); this.cards.set(g.key, c); }
      c.update(g, { ...ctx, multiNode, muted: this.muted });
      this.queue.card(c, G.queueChip(job.queue, g, multiNode));
      order.push(c.el);
    }
    for (const [k, c] of this.cards) if (!alive.has(k)) { c.el.remove(); this.cards.delete(k); }
    order.forEach((el, i) => { if (this.grid.children[i] !== el) this.grid.insertBefore(el, this.grid.children[i] || null); });
  }
}

// ================================================================ 监控（按钮 + 面板 + 提醒）
export class GpuMonitor {
  /**
   * opts：api（get/post）；button（侧栏的 #gpu-btn）；host（面板挂在哪，app.js = #app）；toast(text, level)；
   * notifier（sysnotify.js 的 sysNotify，回放页可注入）；storage（localStorage，回放页可注入 / null）；keyPrefix（localStorage 键前缀）；
   * summaryMs / panelMs（轮询间隔）；onOpen()（面板打开前：app.js 收起预览面板、关掉窄窗口的侧栏抽屉）；onState(open)；
   * noteHost（页面内提示挂在哪，默认 body）；now()（秒）、foreground()（窗口是否在前台）——回放页可注入
   */
  constructor(opts = {}) {
    this.api = opts.api;
    this.openSession = opts.openSession;
    this.btn = opts.button || null;
    this.host = opts.host || document.body;
    this.toast = opts.toast || (() => {});
    this.notifier = opts.notifier === undefined ? sysNotify : opts.notifier;
    this.storage = safeStorage(opts.storage);
    this.kp = opts.keyPrefix || 'ccr.gpu';
    this.summaryMs = opts.summaryMs || SUMMARY_MS;
    this.panelMs = opts.panelMs || PANEL_MS;
    this.onOpen = opts.onOpen || null;
    this.onState = opts.onState || null;
    this.noteHost = opts.noteHost || document.body;
    this.now = opts.now || (() => Date.now() / 1000);
    if (opts.foreground) this.foreground = opts.foreground;
    this.summary = null;
    this.enabled = null;        // null = 还不知道；false = 没配置服务器 / 后端没有这个功能
    this.cfgKey = null;
    this.open = false;
    this.since = null;
    this.store = new Map();     // key → history（增量合并）
    this.sections = new Map();  // jobid → JobSection
    this.resp = null;
    this.sumTimer = 0;
    this.panelTimer = 0;
    this.panelBusy = false;
    this.lastPanelAt = 0;
    this.focusJob = null;
    this.gone = false;
    this.notesEl = null;
    this.build();
    if (this.btn) {
      this.badge = this.btn.querySelector('.gpu-badge') || this.btn.appendChild(h('b', { class: 'gpu-badge', hidden: true }));
      this.btn.addEventListener('click', () => this.toggle());
      this.btn.hidden = true;   // 等 summary 说 enabled 再显示（没配置服务器时一直隐藏）
    }
    this._onVis = () => {
      if (document.visibilityState === 'visible') { if (this.open) this.pollPanel(); this.armNotes(); }
    };
    document.addEventListener('visibilitychange', this._onVis);
    if (this.notifier && typeof this.notifier.addRoute === 'function') {
      this.notifier.addRoute(G.NOTIFY_SID_PREFIX, (sid) => { const j = G.jobOfNotifySid(sid); this.openPanel(j); });
    }
  }

  // ------------------------------------------------------------ localStorage
  sget(k) { try { return this.storage ? this.storage.getItem(this.kp + k) : null; } catch (_) { return null; } }
  sset(k, v) { try { if (this.storage) this.storage.setItem(this.kp + k, v); } catch (_) { /* 隐私模式 */ } }
  folded() { try { const a = JSON.parse(this.sget('Fold') || '[]'); return new Set(Array.isArray(a) ? a.map(String) : []); } catch (_) { return new Set(); } }
  toggleFold(jobid) {
    const f = this.folded();
    if (f.has(jobid)) f.delete(jobid); else f.add(jobid);
    this.sset('Fold', JSON.stringify([...f].slice(-50)));
    this.render();
  }

  // ------------------------------------------------------------ DOM
  build() {
    this.stEl = h('span', { class: 'gpu-st', role: 'status' });
    this.metaEl = h('span', { class: 'gpu-meta' });
    this.refreshBtn = h('button', { class: 'icon-btn pv-hd-btn gpu-refresh', type: 'button', title: '刷新：立即重查 squeue（刚提交的作业）', 'aria-label': '刷新' }, icon('refresh'));
    this.refreshBtn.addEventListener('click', () => this.rescan());
    const close = h('button', { class: 'icon-btn pv-hd-btn', type: 'button', title: '关闭 GPU 面板', 'aria-label': '关闭 GPU 面板' }, icon('x'));
    close.addEventListener('click', () => this.closePanel());
    this.listEl = h('div', { class: 'gpu-list' });
    this.emptyEl = h('div', { class: 'gpu-empty', hidden: true });
    this.handle = h('div', { class: 'pv-resize', role: 'separator', 'aria-orientation': 'vertical', title: '拖拽调整宽度（双击恢复默认）' });
    this.root = h('aside', { class: 'pv gpu-pv', hidden: true, 'aria-label': 'GPU 面板' },
      this.handle,
      h('div', { class: 'pv-head gpu-head' }, icon('chip', 'gpu-head-ic'), h('span', { class: 'gpu-head-t' }, 'GPU'),
        h('span', { class: 'gpu-head-sub' }, '服务器作业'), h('span', { class: 'spacer' }), this.refreshBtn, close),
      h('div', { class: 'gpu-bar' }, h('div', { class: 'gpu-bar-row' }, this.stEl, this.metaEl),
        h('div', { class: 'gpu-hint' }, '利用率 = 有 kernel 在跑的时间比例，100% 不代表算力用满；看 SM 活跃和张量核。')),
      h('div', { class: 'pv-body' }, h('div', { class: 'gpu-scroll' }, this.emptyEl, this.listEl)));
    this.host.appendChild(this.root);
    this.width = this.clampW(Number(this.sget('W')) || W_DEFAULT);
    this.applyWidth();
    this.handle.addEventListener('pointerdown', (e) => this.startResize(e));
    this.handle.addEventListener('dblclick', () => { this.width = W_DEFAULT; this.applyWidth(); this.sset('W', String(W_DEFAULT)); });
    this.root.addEventListener('keydown', (e) => { if (e.key === 'Escape' && !e.isComposing) { e.preventDefault(); this.closePanel(); } });
  }

  clampW(w) { return Math.round(Math.max(360, Math.min(w, Math.max(360, Math.min(1000, window.innerWidth - 360))))); }
  applyWidth() { document.documentElement.style.setProperty('--gpu-w', this.width + 'px'); }
  startResize(e) {
    if (e.button !== 0) return;
    e.preventDefault();
    this.root.classList.add('resizing');
    const move = (ev) => { this.width = this.clampW(window.innerWidth - ev.clientX); this.applyWidth(); };
    const up = () => {
      window.removeEventListener('pointermove', move);
      window.removeEventListener('pointerup', up);
      this.root.classList.remove('resizing');
      this.sset('W', String(this.width));
    };
    window.addEventListener('pointermove', move);
    window.addEventListener('pointerup', up);
  }

  // ------------------------------------------------------------ 启停 / 配置
  /** 登录之后调用：开始常驻拉 summary */
  start() {
    if (this.started) return;
    this.started = true;
    this.pollSummary();
    this.armSummary();
  }

  armSummary() {
    clearInterval(this.sumTimer);
    this.sumTimer = 0;
    if (this.gone || this.enabled === false) return;
    this.sumTimer = setInterval(() => {
      if (this.open && Date.now() - this.lastPanelAt < this.summaryMs) return;   // 面板开着：它的响应里已经带了 summary
      this.pollSummary();
    }, this.summaryMs);
  }

  /** app.js 的 applyConfigUI：host / 提醒分钟数 / GPM 变化 → 立即重查（enabled=false 时只靠这里恢复） */
  onConfig(cfg) {
    const c = cfg || {};
    const key = [hasServer(c), c.gpu_idle_alert_min, c.gpu_gpm].join('|');
    if (key === this.cfgKey) return;
    const first = this.cfgKey == null;
    this.cfgKey = key;
    if (!hasServer(c)) { this.setEnabled(false); return; }
    if (first) return;   // 第一次（bootstrap）：start() 已经 / 马上会拉 summary
    if (this.enabled === false) this.enabled = null;
    if (this.started) { this.pollSummary(); this.armSummary(); }
    if (this.open) this.pollPanel(true);
  }

  setEnabled(v) {
    this.enabled = v;
    if (this.btn) this.btn.hidden = v !== true;
    if (v === false) {
      clearInterval(this.sumTimer);
      this.sumTimer = 0;
      if (this.open) this.render();
    }
  }

  async pollSummary() {
    if (this.gone || !this.api) return;
    let s;
    try { s = await this.api.get('/api/gpu/summary'); } catch (e) {
      if (e && (e.status === 404 || e.status === 403)) this.setEnabled(false);   // 后端没有这个功能（或远程口禁用）
      return;
    }
    if (!this.gone) this.applySummary(s);
  }

  /** summary（或 /api/gpu 的响应，字段相同）到达 */
  applySummary(s) {
    if (!s || typeof s !== 'object') return;
    this.summary = { enabled: s.enabled !== false, state: s.state, error: s.error || null, alert_min: isNum(s.alert_min) ? s.alert_min : 0,
      queue_running: s.queue_running, queue_waiting: s.queue_waiting,
      idle: isNum(s.idle) ? s.idle : 0, alerts: Array.isArray(s.alerts) ? s.alerts : [] };
    const was = this.enabled;
    this.setEnabled(this.summary.enabled);
    if (this.summary.enabled && was === false) this.armSummary();
    this.renderButton();
    this.handleAlerts(this.summary.alerts);
  }

  renderButton() {
    if (!this.btn) return;
    const s = this.summary || {};
    const txt = G.badgeText(s);
    this.badge.textContent = txt;
    this.badge.hidden = !txt;
    this.btn.title = G.buttonTitle(s);
    this.btn.setAttribute('aria-label', txt ? 'GPU（' + txt + ' 张卡空闲）' : 'GPU');
    this.btn.classList.toggle('err', s.state === 'error');
    this.btn.classList.toggle('on', this.open);
    this.btn.setAttribute('aria-pressed', String(this.open));
  }

  // ------------------------------------------------------------ 提醒
  handleAlerts(alerts) {
    const raw = this.sget('AlertSeen');
    const seen = raw != null && raw !== '' && Number.isFinite(Number(raw)) ? Number(raw) : null;
    const { fresh, seen: top } = G.pickAlerts(alerts, seen, this.now());
    if (seen == null || top !== seen) this.sset('AlertSeen', String(top));
    for (const a of fresh) this.notify(a);
  }

  foreground() { return document.visibilityState === 'visible' && document.hasFocus(); }

  notify(a) {
    const text = G.alertText(a);
    this.showNote(a, text);
    // 系统通知：只在原生窗口、用户打开了系统通知开关、窗口不在前台时（前台有页面内提示）
    const sid = G.notifySid(a.jobid);
    if (sid && this.notifier && typeof this.notifier.postOther === 'function' && !this.foreground()) {
      this.notifier.postOther({ sid, kind: 'attention', title: G.ALERT_TITLE, body: text });
    }
  }

  showNote(a, text) {
    if (!this.notesEl || !this.notesEl.isConnected) {
      this.notesEl = h('div', { class: 'gpu-notes', role: 'status', 'aria-live': 'polite' });
      this.noteHost.appendChild(this.notesEl);
    }
    const view = h('button', { class: 'btn small', type: 'button' }, '查看');
    const x = h('button', { class: 'icon-btn gpu-note-x', type: 'button', title: '关闭', 'aria-label': '关闭' }, icon('x'));
    const el = h('div', { class: 'gpu-note', 'data-id': String(a.id), 'data-jobid': String(a.jobid || '') },
      icon('chip', 'gpu-note-ic'),
      h('div', { class: 'gpu-note-body' }, h('b', null, G.ALERT_TITLE), h('div', { class: 'gpu-note-text' }, text)),
      h('div', { class: 'gpu-note-acts' }, view, x));
    const drop = () => { clearTimeout(el._t); el.classList.add('out'); setTimeout(() => el.remove(), 250); };
    view.addEventListener('click', () => { drop(); this.openPanel(String(a.jobid || '')); });
    x.addEventListener('click', drop);
    el._drop = drop;
    this.notesEl.appendChild(el);
    while (this.notesEl.children.length > MAX_NOTES) this.notesEl.firstChild.remove();
    this.armNotes();
  }

  /** 页面可见时才开始倒计时（窗口在后台时来的提示，切回来还能看到） */
  armNotes() {
    if (!this.notesEl || document.visibilityState !== 'visible') return;
    for (const el of this.notesEl.children) {
      if (el._t) continue;
      el._t = setTimeout(() => el._drop(), NOTE_VISIBLE_MS);
    }
  }

  // ------------------------------------------------------------ 面板
  get panelOpen() { return this.open; }

  toggle() { if (this.open) this.closePanel(); else this.openPanel(null); }

  /** 打开面板；jobid = 滚到这个作业（通知 / 提示的「查看」） */
  openPanel(jobid) {
    if (this.gone) return;
    this.focusJob = jobid || null;
    if (this.focusJob) {
      const f = this.folded();
      if (f.delete(this.focusJob)) this.sset('Fold', JSON.stringify([...f]));
    }
    if (!this.open) {
      if (this.onOpen) this.onOpen();
      this.open = true;
      this.root.hidden = false;
      document.body.classList.add('gpu-open');
      this.renderButton();
      if (this.onState) this.onState(true);
      this.since = null;   // 重新打开：拿完整 10 分钟历史（旧数据不显示）
      this.store.clear();
      this.resp = null;
      this.jobs = null;
      this.panelErr = null;
      this.render();
      this.pollPanel(true);
    } else {
      this.revealFocus();
    }
  }

  closePanel() {
    if (!this.open) return;
    this.open = false;
    this.root.hidden = true;
    document.body.classList.remove('gpu-open');
    clearTimeout(this.panelTimer);
    this.panelTimer = 0;
    this.renderButton();
    if (this.onState) this.onState(false);
  }

  schedulePanel() {
    clearTimeout(this.panelTimer);
    if (!this.open || this.gone) return;
    this.panelTimer = setTimeout(() => this.pollPanel(), this.panelMs);
  }

  async pollPanel(force) {
    if (!this.open || this.gone) return;
    if (document.visibilityState === 'hidden' && !force) { clearTimeout(this.panelTimer); this.panelTimer = 0; return; }   // 隐藏：停，可见时再拉
    if (this.panelBusy) { this.panelAgain = true; return; }
    this.panelBusy = true;
    clearTimeout(this.panelTimer);
    const q = '/api/gpu?window=' + G.WINDOW_S + (this.since != null ? '&since=' + this.since.toFixed(3) : '');
    try {
      const r = await this.api.get(q);
      if (!this.open || this.gone) return;
      this.lastPanelAt = Date.now();
      this.panelErr = null;
      this.jobs = G.applyGpuResponse(this.store, r);
      this.resp = r;
      this.since = G.nextSince(r);
      this.applySummary(r);
      this.render();
    } catch (e) {
      if (e && e.status === 404) this.setEnabled(false);
      this.panelErr = (e && e.message) || String(e);
      this.render();
    } finally {
      this.panelBusy = false;
      if (this.panelAgain) { this.panelAgain = false; this.pollPanel(true); } else this.schedulePanel();
    }
  }

  render() {
    if (!this.open) return;
    const r = this.resp;
    const s = this.summary || {};
    // 状态行
    let info = G.stateInfo(this.enabled === false ? { enabled: false } : (r || s));
    if (this.panelErr) info = { level: 'err', text: '读取失败：' + this.panelErr };
    else if (!r && this.enabled !== false) info = { level: 'busy', text: '正在读取…' };
    this.stEl.textContent = info.text;
    this.stEl.dataset.level = info.level;
    const am = isNum(s.alert_min) ? s.alert_min : 0;
    this.metaEl.textContent = (r && isNum(r.interval) ? '每 ' + r.interval + ' 秒采样' : '') + (r ? ' · ' : '')
      + (am > 0 ? '空闲超过 ' + am + ' 分钟提醒' : '空闲提醒已关闭') + (r && r.gpm === false ? ' · GPM 指标已关闭' : '');
    const jobs = this.enabled === false ? [] : (this.jobs || []);
    // 空状态
    let empty = '';
    if (this.enabled === false) empty = '没有配置服务器：在设置里填写 SSH 主机后可用。';
    else if (r && !jobs.length) {
      empty = r.state === 'error' ? '还没有拿到作业列表。' : r.state === 'running'
        ? '没有带 GPU 的运行中作业（每 60 秒重查一次 squeue；刚提交的作业可点右上角「刷新」）。'
        : 'srun 正在进入作业，通常几秒…';
    }
    this.emptyEl.hidden = !empty;
    this.emptyEl.textContent = empty;
    // 作业
    const now = r && isNum(r.now) ? r.now : this.now();
    const t1 = now;
    const t0 = now - G.WINDOW_S;
    const folded = this.folded();
    const alive = new Set();
    const order = [];
    for (const j of jobs) {
      const id = String(j.jobid);
      alive.add(id);
      let sec = this.sections.get(id);
      if (!sec) { sec = new JobSection(id, this); this.sections.set(id, sec); }
      sec.update(j, { now, t0, t1, alertMin: am, gpm: !r || r.gpm !== false, interval: (r && r.interval) || 2, folded: folded.has(id) });
      order.push(sec.el);
    }
    for (const [k, sec] of this.sections) if (!alive.has(k)) { sec.el.remove(); this.sections.delete(k); }
    order.forEach((el, i) => { if (this.listEl.children[i] !== el) this.listEl.insertBefore(el, this.listEl.children[i] || null); });
    this.revealFocus();
  }

  /** 滚到要看的作业（打开时带了 jobid；数据到了才滚） */
  revealFocus() {
    const j = this.focusJob;
    if (!j) return;
    const sec = this.sections.get(j);
    if (!sec) { if (this.resp) this.focusJob = null; return; }   // 有数据了却没有这个作业（已结束）：算了
    this.focusJob = null;
    sec.el.scrollIntoView({ block: 'start' });
    sec.el.classList.remove('flash');
    void sec.el.offsetWidth;
    sec.el.classList.add('flash');
  }

  // ------------------------------------------------------------ 操作（只由点击触发）
  async mute(jobid, muted) {
    const sec = this.sections.get(jobid);
    try {
      await this.api.post('/api/gpu/mute', { jobid, muted: !!muted });
      if (this.jobs) for (const j of this.jobs) if (String(j.jobid) === jobid) j.muted = !!muted;
      this.render();
      this.pollSummary();
      this.toast(muted ? '已静音作业 ' + jobid + ' 的 GPU 空闲提醒' : '已恢复作业 ' + jobid + ' 的 GPU 空闲提醒', 'info');
    } catch (e) {
      this.toast('操作失败：' + ((e && e.message) || e), 'error');
    }
    if (sec) sec.mute.focus({ preventScroll: true });
  }

  async rescan() {
    if (this.rescanning) return;
    this.rescanning = true;
    this.refreshBtn.disabled = true;
    this.refreshBtn.classList.add('busy');
    try {
      await this.api.post('/api/gpu/rescan', {});
      this.pollPanel(true);
    } catch (e) {
      this.toast('刷新失败：' + ((e && e.message) || e), 'error');
    } finally {
      setTimeout(() => { this.rescanning = false; this.refreshBtn.disabled = false; this.refreshBtn.classList.remove('busy'); }, 800);
    }
  }

  /** 回放页用：停掉定时器、拆掉 DOM */
  dispose() {
    this.gone = true;
    clearInterval(this.sumTimer);
    clearTimeout(this.panelTimer);
    document.removeEventListener('visibilitychange', this._onVis);
    if (this.open) document.body.classList.remove('gpu-open');
    this.root.remove();
    if (this.notesEl) this.notesEl.remove();
    if (this.notifier && Array.isArray(this.notifier.routes)) this.notifier.routes = this.notifier.routes.filter((r) => r.prefix !== G.NOTIFY_SID_PREFIX);
  }
}

// ================================================================ 设置弹窗一节
/** 设置弹窗「GPU 监控」一节：{ el, dispose }；没配置服务器（config.host 为空）→ null。save(partial) = settings.js 的保存函数 */
export function gpuSettingsSection(api, { config, save, getConfig } = {}) {
  const cfg0 = config || {};
  if (!hasServer(cfg0)) return null;
  const cur = Number.isInteger(cfg0.gpu_idle_alert_min) ? cfg0.gpu_idle_alert_min : G.DEFAULT_ALERT_MIN;
  let lastMin = cur > 0 ? cur : G.DEFAULT_ALERT_MIN;
  const box = h('input', { type: 'checkbox', name: 'gpu_idle_alert', checked: cur > 0 });
  const mins = h('input', { class: 'input gpu-min', type: 'number', name: 'gpu_idle_alert_min', min: String(G.MIN_ALERT_MIN), max: String(G.MAX_ALERT_MIN), step: '1',
    value: String(lastMin), 'aria-label': '空闲多少分钟后提醒', disabled: cur <= 0 });
  const gpm = h('input', { type: 'checkbox', name: 'gpu_gpm', checked: cfg0.gpu_gpm !== false });
  const err = h('div', { class: 'gpu-set-err', role: 'alert' });
  const row = h('label', { class: 'check settings-check' }, box,
    h('span', null, h('b', null, 'GPU 空闲提醒'), h('span', { class: 'muted' }, ' — 服务器作业里有卡空闲太久时提醒（面板没开也会提醒）')));
  const minRow = h('div', { class: 'row gpu-min-row' }, h('span', { class: 'muted small-text' }, '空闲超过'), mins, h('span', { class: 'muted small-text' }, '分钟（5–240）'));
  const gpmRow = h('label', { class: 'check settings-check' }, gpm,
    h('span', null, h('b', null, '采集张量核等 GPM 指标'), h('span', { class: 'muted' }, ' — 在作业里用 nsys / ncu 做 profiling 时可以关掉，避免抢性能计数器')));
  const el = h('div', { class: 'field gpu-set' }, h('label', { class: 'field-label' }, 'GPU 监控'), row, minRow, err, gpmRow,
    h('div', { class: 'muted small-text' }, '「空闲」= 一张卡 60 秒平均利用率低于 5%，连续空闲满上面的分钟数就提醒一次（同一个作业同时空闲的卡合成一条；卡忙起来后再空闲满才会再提醒）。'
      + '侧栏「GPU」按钮上的数字 = 此刻空闲满阈值的卡数；在 GPU 面板里点作业的铃铛可以静音这个作业。'
      + '提示音跟随上面的「提示音」总开关；原生窗口不在前台时，按「系统通知」开关发通知。程序坞角标不计入 GPU。'
      + '提醒打开时本机后端会常驻一个 ssh 连接，在你的每个 GPU 作业里开一个只读的 nvidia-smi 采样步骤（srun --overlap，不额外申请资源）；关掉后只在打开 GPU 面板时采样。'));
  const sync = () => {
    const c = getConfig ? getConfig() : null;
    if (!c) return;
    if (Number.isInteger(c.gpu_idle_alert_min)) {
      const v = c.gpu_idle_alert_min;
      box.checked = v > 0;
      if (v > 0) { lastMin = v; mins.value = String(v); }
      mins.disabled = v <= 0;
    }
    if (typeof c.gpu_gpm === 'boolean') gpm.checked = c.gpu_gpm;
  };
  const saveMin = async () => {
    err.textContent = '';
    const v = mins.value.trim();
    if (!G.validAlertMin(v)) { err.textContent = '分钟数必须是 ' + G.MIN_ALERT_MIN + '–' + G.MAX_ALERT_MIN + ' 的整数'; return; }
    if (Number(v) === lastMin && box.checked) return;
    if (save) await save({ gpu_idle_alert_min: Number(v) });
    sync();
  };
  box.addEventListener('change', async () => {
    err.textContent = '';
    mins.disabled = !box.checked;
    if (box.checked && !G.validAlertMin(mins.value)) mins.value = String(lastMin);
    if (save) await save({ gpu_idle_alert_min: box.checked ? Number(mins.value) : 0 });
    sync();
  });
  mins.addEventListener('change', saveMin);
  mins.addEventListener('keydown', (e) => { if (e.key === 'Enter' && !e.isComposing && e.keyCode !== 229) { e.preventDefault(); saveMin(); } });
  gpm.addEventListener('change', async () => { if (save) await save({ gpu_gpm: gpm.checked }); sync(); });
  return { el, dispose() {} };
}

// 队列行在轮询时复用，保留展开状态、编辑内容、日志和取消确认。
class QueueView {
  constructor(jobid, mon) {
    this.id = jobid;
    this.mon = mon;
    this.busy = false;
    this.rows = new Map();
    this.head = h('div', { class: 'gpuq-line' });
    this.error = h('div', { class: 'gpuq-error' });
    this.list = h('div');
    this.summary = h('summary');
    this.history = h('div');
    this.recent = h('details', null, this.summary, this.history);
    this.empty = h('div', { class: 'gpuq-sub' }, '队列为空');
    this.el = h('div', { class: 'gpuq', hidden: true }, this.head, this.error, this.empty, this.list, this.recent);
  }

  button(text, onclick, title = text) {
    return h('button', { type: 'button', class: 'gpuq-btn', title, onclick, disabled: this.busy }, text);
  }

  async act(op, task, value) {
    if (this.busy) return;
    this.busy = true;
    const section = this.el.closest('.gpu-job');
    const disable = flag => section.querySelectorAll('.gpuq-btn').forEach(b => { b.disabled = flag; });
    disable(true);
    try {
      const r = await this.mon.api.post('/api/gpu/queue', { jobid: this.id, op, task, value });
      if (!r.ok) throw new Error(r.msg);
      this.mon.toast(r.msg || '操作成功', 'info');
      this.mon.pollPanel(true);
    } catch (e) {
      this.mon.toast('操作失败：' + e.message, 'error');
    } finally {
      this.busy = false;
      disable(false);
    }
  }

  card(c, chip) {
    const slot = c.queueSlot;
    slot.hidden = !chip;
    if (!chip) return;
    const { label, reserved, index } = chip;
    const key = index + '/' + reserved;
    if (slot.dataset.key !== key) {
      slot.dataset.key = key;
      slot.replaceChildren(h('span', { class: 'gpuq-chip' }),
        this.button(reserved ? '还给队列' : '保留给我',
          () => this.act(reserved ? 'unreserve' : 'reserve', undefined, [index])));
    }
    slot.firstChild.textContent = label;
  }

  update(q) {
    this.el.hidden = !q;
    if (!q) { this.rows.clear(); return; }
    const off = G.queueNotOpened(q);
    const status = G.queueStatus(q);
    const key = JSON.stringify([off, status]);
    if (this.head.dataset.key !== key) {
      this.head.dataset.key = key;
      if (off) {
        this.head.replaceChildren(h('span', { class: 'gpuq-sub' }, '这个作业没开 GPU 队列'),
          this.button('开启队列', () => this.act('start'), '在这个作业里启动 gpuq 调度器（独立的 gpuq step）'));
      } else {
        this.head.replaceChildren(h('b', { title: status.tip }, 'GPU 队列 · ' + status.counts),
          h('span', { class: 'gpuq-chip' + (!q.alive ? ' offline' : ''), title: status.tip }, status.text));
        if (!q.alive) this.head.append(this.button('启动调度器', () => this.act('start')));
      }
    }
    this.el.classList.toggle('off', off);
    this.error.textContent = q.daemon.error || '';
    const { active, ended } = G.queueGroups(q.tasks);
    this.empty.hidden = !!q.tasks.length;
    this.recent.hidden = !ended.length;
    this.summary.textContent = '最近结束 ' + ended.length + ' 个';
    const seen = new Set();
    for (const [tasks, parent] of [[active, this.list], [ended, this.history]]) {
      tasks.forEach((t, i) => {
        seen.add(t.uid);
        let row = this.rows.get(t.uid);
        if (!row) {
          row = this.row(t);
          this.rows.set(t.uid, row);
        }
        row.update(t);
        if (parent.children[i] !== row.el) parent.insertBefore(row.el, parent.children[i] || null);
      });
    }
    for (const [uid, row] of this.rows) {
      if (!seen.has(uid)) { row.el.remove(); this.rows.delete(uid); }
    }
  }

  row(task) {
    const seq = task.seq;
    const run = (op, value) => this.act(op, seq, value);
    const state = h('span', { class: 'gpuq-state' });
    const name = h('span', { class: 'gpuq-name' });
    const expand = h('button', { type: 'button', class: 'gpuq-expand', 'aria-expanded': 'false' }, '展开');
    const note = h('div', { class: 'gpuq-sub' });
    const meta = h('span', { class: 'gpuq-sub' });
    const reason = h('div', { class: 'gpuq-sub' });
    const priority = h('b', { class: 'mono' });
    const actions = h('div', { class: 'gpuq-line' });
    const log = h('pre', { hidden: true, class: 'mono' });
    const load = this.button('最近输出', async () => {
      if (load.dataset.loading) return;
      load.dataset.loading = '1';
      load.disabled = true;
      try {
        const query = new URLSearchParams({ jobid: this.id, task: seq, n: 40 });
        const r = await this.mon.api.get('/api/gpu/queue/log?' + query);
        if (!r.ok) throw new Error(r.msg);
        log.textContent = r.log || '暂无输出';
        log.hidden = false;
        log.scrollTop = log.scrollHeight;
      } catch (e) {
        this.mon.toast('读取输出失败：' + e.message, 'error');
      } finally {
        delete load.dataset.loading;
        load.disabled = this.busy;
      }
    });
    const edit = h('div', { class: 'gpuq-line' });
    const details = h('div', { class: 'gpuq-detail', hidden: true },
      h('div', { class: 'mono' }, task.cmd), '目录 ' + task.cwd,
      h('div', null, '提交于 ' + new Date(task.submitted_at * 1000).toLocaleString('zh-CN')),
      h('div', { class: 'mono' }, '标识 ' + task.uid), edit, load, log);
    const el = h('div', { class: 'gpuq-row' },
      h('div', { class: 'gpuq-line' }, state, '#' + seq, name, expand), note,
      h('div', { class: 'gpuq-line' }, priority, meta, actions), reason, details);
    el.addEventListener('click', e => {
      if (details.contains(e.target) || (e.target.closest('button') && e.target !== expand)) return;
      details.hidden = !details.hidden;
      expand.textContent = details.hidden ? '展开' : '收起';
      expand.setAttribute('aria-expanded', String(!details.hidden));
    });
    let lastState, lastName;
    const update = t => {
      const nameKey = JSON.stringify([t.name, t.ccr_sid, t.ccr_title]);
      if (lastName !== nameKey) {
        lastName = nameKey;
        name.replaceChildren(t.ccr_sid && this.mon.openSession
          ? h('button', { type: 'button', title: t.ccr_title || '打开会话',
            onclick: () => this.mon.openSession(t.ccr_sid) }, t.name) : t.name);
      }
      note.textContent = t.note || '';
      priority.textContent = 'P' + t.priority;
      meta.textContent = t.gpus + ' 卡' + (t.assigned.length ? ' · GPU ' + t.assigned.join(',') : '') + ' · ' + G.queueTime(t);
      reason.textContent = t.reason || '';
      reason.classList.toggle('reserve', !!t.reserving);
      if (lastState === t.state) return;
      lastState = t.state;
      state.dataset.state = t.state;
      state.textContent = { running: '运行中', waiting: '等待', held: '暂缓', done: '完成',
        failed: '失败', lost: '丢失', cancelled: '已取消' }[t.state];
      actions.replaceChildren();
      edit.replaceChildren();
      if (!['waiting', 'held', 'running'].includes(t.state)) return;
      if (t.state !== 'running') {
        const held = t.state === 'held';
        actions.append(this.button('▲', () => run('prio', '+1'), '上调优先级'),
          this.button('▼', () => run('prio', '-1'), '下调优先级'),
          this.button('置顶', () => run('prio', 'top')),
          this.button(held ? '恢复' : '暂缓', () => run(held ? 'release' : 'hold')));
      }
      let timer;
      const cancel = this.button('取消', () => {
        if (timer) {
          clearTimeout(timer);
          reset();
          run('cancel');
        } else {
          cancel.textContent = '确认取消';
          cancel.classList.add('armed');
          timer = setTimeout(reset, 4000);
        }
      });
      function reset() {
        timer = null;
        cancel.textContent = '取消';
        cancel.classList.remove('armed');
      }
      actions.append(cancel);
      const input = h('input', { class: 'input', 'aria-label': '新名字', maxlength: '60', placeholder: '新名字' });
      edit.append(input, this.button('改名', () => run('rename', input.value)));
      if (t.state !== 'running') {
        const p = h('input', { class: 'input', type: 'number', 'aria-label': '优先级', min: -99, max: 99, placeholder: '优先级' });
        edit.append(p, this.button('设优先级', () => {
          if (!p.value || !p.checkValidity()) return this.mon.toast('请输入 −99 到 99 的整数', 'error');
          run('prio', Number(p.value));
        }));
      }
    };
    return { el, update };
  }
}
