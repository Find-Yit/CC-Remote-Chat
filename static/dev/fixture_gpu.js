// 回放自测页「14q. GPU 监控」（static/gpumon.js + gpudata.js，SPEC §16）：桩后端（契约 = GET /api/gpu、/api/gpu/summary 的字段），
// 不连真实后端、不发真实请求。也给工具栏的「GPU 示例」按钮用（手工看样子：makeStub + 一个常驻的 GpuMonitor）。
import { h } from '/static/dom.js';
import { GpuMonitor, gpuSettingsSection } from '/static/gpumon.js';
import * as G from '/static/gpudata.js';
import { SysNotify } from '/static/sysnotify.js';

/** 桩后端：两个作业（与后端 fake 模式同形状）——900001 fake-train（node01，4 卡，2 号卡一直空闲、已空闲 21 分钟）、900002 fake-eval（1 卡） */
export function makeStub({ t0 = 1796225000 } = {}) {
  const st = {
    now: t0, interval: 2, gpm: true, enabled: true, state: 'running', error: null, alertMin: 20, alerts: [], muted: new Set(),
    jobs: [
      { jobid: '900001', name: 'fake-train', nodes: 'node01', ngpus: 4, elapsed: '44:48', left: '3-23:15:12', state: 'running', error: null },
      { jobid: '900002', name: 'fake-eval', nodes: 'node02', ngpus: 1, elapsed: '13:08:48', left: '2-10:51:12', state: 'running', error: null },
    ],
    gets: [],
  };
  const wave = (k, t, base, amp) => Math.max(0, Math.min(100, Math.round(base + amp * Math.sin(t / 37 + k))));
  const sample = (jobid, i, t) => {
    if (jobid === '900001' && i === 2) return { util: 0, tensor: 0, sm_active: 0, power_w: 72, temp_c: 29, fb_used_mb: 4 };
    const u = wave(i, t, 88, 12);
    return { util: u, tensor: wave(i + 2, t, 45, 20), sm_active: wave(i + 1, t, 70, 15), power_w: 300 + 4 * u, temp_c: 50 + Math.round(u / 8), fb_used_mb: 70461 };
  };
  const gpusOf = (j) => {
    const n = j.ngpus;
    const out = [];
    for (let i = 0; i < n; i++) {
      const node = j.nodes;
      const last = sample(j.jobid, i, st.now);
      const idle = j.jobid === '900001' && i === 2;
      out.push({
        key: j.jobid + '/' + node + '/' + i, node, index: i, uuid: 'GPU-00000000-0000-0000-0000-00000000000' + i, name: 'NVIDIA H100 80GB HBM3',
        t: st.now - 0.3, util: last.util, mem_util: idle ? 0 : 44, power_w: i === 3 ? 695 : last.power_w, power_limit_w: 700,
        temp_c: i === 3 ? 79 : last.temp_c, mem_temp_c: 45, temp_margin_c: i === 1 ? 15 : i === 3 ? 8 : 47,
        fb_used_mb: last.fb_used_mb, fb_total_mb: 81559, sm_clock_mhz: idle ? 345 : 1590, mem_clock_mhz: 2619,
        sm_active: st.gpm ? last.sm_active : null, sm_occupancy: st.gpm ? (idle ? 0 : 18) : null,
        tensor: st.gpm ? last.tensor : null, tensor_hmma: st.gpm ? last.tensor : null, tensor_imma: st.gpm ? 0 : null, tensor_dfma: st.gpm ? 0 : null,
        dram: st.gpm ? (idle ? 0 : 24) : null, fp16: st.gpm ? 0 : null, fp32: st.gpm ? 2 : null, fp64: st.gpm ? 0 : null,
        throttle: idle ? ['idle'] : i === 3 ? ['sw_power_cap', 'sw_thermal', 'idle'] : i === 0 ? ['sw_power_cap'] : [],
        procs: idle ? [] : [{ pid: 3598068 + i, name: j.jobid === '900002' ? 'python' : 'python train.py --config configs/very/long/path/experiment.yaml', mem_mb: 70452 },
          ...(i === 0 ? [{ pid: 3598100, name: '/opt/conda/envs/train/bin/python3', mem_mb: 512 }] : [])],
        idle_since: idle ? st.now - 21 * 60 - 5 : null,
      });
    }
    return out;
  };
  const histOf = (j, i, from) => {
    const hh = G.emptyHistory();
    for (let t = Math.ceil(from / st.interval) * st.interval; t <= st.now; t += st.interval) {
      if (t > st.now - 200 && t < st.now - 180 && i === 1) continue;   // 1 号卡中间断了 20 秒：曲线要断开
      const v = sample(j.jobid, i, t);
      hh.t.push(t);
      for (const k of G.SERIES) hh[k].push(k === 'tensor' && !st.gpm ? null : v[k]);
    }
    return hh;
  };
  const idleCount = () => (st.alertMin > 0 && !st.muted.has('900001') ? 1 : 0);
  const summary = () => ({ enabled: st.enabled, state: st.state, error: st.error, alert_min: st.alertMin, idle: idleCount(), alerts: st.alerts.slice() });
  const api = {
    get: async (path) => {
      st.gets.push(path);
      if (path === '/api/gpu/summary') return summary();
      if (path.startsWith('/api/gpu?')) {
        const q = new URLSearchParams(path.split('?')[1]);
        const win = Number(q.get('window')) || 600;
        const since = q.has('since') ? Number(q.get('since')) : null;
        const from = since != null ? since + 0.001 : st.now - win;
        return { ...summary(), interval: st.interval, gpm: st.gpm, now: st.now,
          jobs: st.enabled ? st.jobs.map((j) => ({ ...j, muted: st.muted.has(j.jobid), started_at: st.now - 900,
            gpus: gpusOf(j).map((g, i) => ({ ...g, history: histOf(j, i, from) })) })) : [] };
      }
      return {};
    },
    post: async (path, body) => {
      if (st.onPost) st.onPost(path, body);
      if (path === '/api/gpu/mute') { if (body.muted) st.muted.add(body.jobid); else st.muted.delete(body.jobid); return { ok: true }; }
      return { ok: true };
    },
  };
  const tick = (sec = 2) => { st.now += sec; };
  return { st, api, tick, summary };
}

/** 「GPU 示例」按钮：常驻一个面板（桩数据每 2 秒前进 2 秒），手工看样子 */
let demo = null;
export function gpuDemo(host) {
  if (demo) { demo.mon.toggle(); return; }
  const stub = makeStub({ t0: Date.now() / 1000 });
  const timer = setInterval(() => stub.tick(2), 2000);
  const mon = new GpuMonitor({ api: stub.api, host, notifier: null, storage: null, keyPrefix: 'ccr.fxgpudemo' });
  demo = { mon, timer, stub };
  mon.openPanel(null);
}

/** 第 14q 节。ctx = 回放页的工具函数 */
export async function gpuChecks(ctx) {
  const { check, log, click, raf, sleep, record, rgbaOf, over, contrast, settingsDialog, topDialog, gestureOn, gestureOff } = ctx;
  const th = window.ccrTheme;
  const prevPref = th ? th.pref() : null;
  const KP = 'ccr.fxgpu';
  const lsKeys = () => Object.keys(localStorage).filter((k) => k.startsWith(KP));
  for (const k of lsKeys()) localStorage.removeItem(k);

  // ---- 纯函数（细的在 tests/test_gpumon_ui.py）
  check(G.fmtMem(70461, 81559) === '68.8 / 79.6 GB' && G.fmtMem(4, 81559) === '4 MB / 79.6 GB' && G.fmtPct(null) === '—' && G.fmtPower(257, 700) === '257 / 700 W',
    '格式化：显存 68.8 / 79.6 GB、4 MB / 79.6 GB、null → —、功率 257 / 700 W');
  check(G.tempLevel(9) === 'crit' && G.tempLevel(15) === 'warn' && G.tempLevel(20) === 'ok' && G.tempLevel(null) === null && G.powerLevel(695, 700) === 'warn',
    '颜色阈值：温度余量 < 10 红、< 20 琥珀；功率 ≥ 95% 上限琥珀');
  check(G.alertText({ jobid: '123456', name: 'train', gpus: [2], ngpus: 4, idle_min: 20 }) === '作业 123456（train）：GPU 2 已空闲 20 分钟'
    && G.alertText({ jobid: '123456', name: 'train', gpus: [0, 1, 2, 3], ngpus: 4, idle_min: 20 }) === '作业 123456（train）：4/4 张卡已空闲 20 分钟，训练可能已结束或卡住',
    '提醒正文：单卡 / 全部卡');

  // ---- 侧栏按钮（与 index.html 同结构：作业号面板的一行里）
  const stub = makeStub();
  const posts = [];
  stub.st.onPost = (path, body) => { record('gpu ' + path, body); posts.push({ path, body }); };
  const sideBox = h('aside', { class: 'sidebar fx-gpu-side' },
    h('div', { class: 'side-top' }, h('div', { class: 'job-field' }, h('div', { class: 'row' },
      h('input', { class: 'input mono job-input', type: 'text', name: 'fx-gpu-job', 'aria-label': '作业', value: '123456' }),
      h('button', { class: 'btn ghost', type: 'button' }, '我的作业'),
      h('button', { class: 'btn ghost gpu-btn', type: 'button', hidden: true }, 'GPU', h('b', { class: 'gpu-badge', hidden: true }))))));
  sideBox.style.cssText = '';
  Object.assign(sideBox.style, { position: 'fixed', left: '0', bottom: '0', height: '120px', zIndex: '60' });
  document.body.appendChild(sideBox);
  const btn = sideBox.querySelector('.gpu-btn');
  // 系统通知：独立的 SysNotify + 桩原生 handler（不碰页面上的单例）
  const nmsgs = [];
  const fakeWin = { webkit: { messageHandlers: { ccrNotify: { postMessage: (m) => { nmsgs.push(JSON.parse(JSON.stringify(m))); return Promise.resolve({ ok: true }); } } } },
    addEventListener() {}, removeEventListener() {} };
  const notifier = new SysNotify(fakeWin);
  notifier.setStatus({ available: true, enabled: true, auth: 'authorized', badge: 'enabled' });
  let fg = false;
  let opened = 0;
  const mk = (extra = {}) => new GpuMonitor({ api: stub.api, button: btn, host: document.querySelector('.fx-main'), notifier, keyPrefix: KP,
    summaryMs: 500, panelMs: 300, now: () => stub.st.now, foreground: () => fg, onOpen: () => { opened++; }, toast: (t) => log('（toast）' + t), ...extra });
  stub.st.alerts = [{ id: (stub.st.now - 120) * 1000, t: stub.st.now - 120, jobid: '900001', name: 'fake-train', node: 'node01', gpus: [2], ngpus: 4, idle_min: 20 }];
  const mon = mk();
  check(btn.hidden, 'GPU 按钮：拿到 summary 之前隐藏');
  mon.start();
  await sleep(60);
  const badge = btn.querySelector('.gpu-badge');
  check(!btn.hidden && badge && !badge.hidden && badge.textContent === '1' && btn.title.includes('1 张卡空闲超过 20 分钟'),
    'summary 到达：按钮显示、角标 1、title「服务器作业的 GPU 状态；1 张卡空闲超过 20 分钟」');
  check(!document.querySelector('.gpu-note') && nmsgs.length === 0 && localStorage.getItem(KP + 'AlertSeen') === String(stub.st.alerts[0].id),
    '第一次加载只建基线：已有的 Alert 不补发（不弹页面提示、不发系统通知），记下最大 id');
  const jr = sideBox.querySelector('.row').getBoundingClientRect();
  const br = btn.getBoundingClientRect();
  check(br.right <= jr.right + 0.5 && br.width > 0 && sideBox.querySelector('.job-input').getBoundingClientRect().width >= 80,
    '侧栏一行放得下：作业号输入框 + 我的作业 + GPU（输入框宽 ' + Math.round(sideBox.querySelector('.job-input').getBoundingClientRect().width) + 'px）');
  const bc = [];
  for (const t of ['light', 'dark']) {
    if (th) { th.set(t, { persist: false }); await raf(); }
    bc.push(contrast(rgbaOf(getComputedStyle(badge).color), over(rgbaOf(getComputedStyle(badge).backgroundColor), rgbaOf('rgb(255,255,255)'))));
  }
  if (th && prevPref) { th.set(prevPref, { persist: false }); await raf(); }
  check(bc.every((r) => r >= 4.5), '浅色 / 深色：角标（琥珀底深色字）对比度 ≥ 4.5（' + bc.map((r) => r.toFixed(1)).join(' / ') + '）');

  // ---- 打开面板
  const g0 = stub.st.gets.length;
  await click(btn, 'GPU');
  await sleep(80);
  const root = mon.root;
  check(!root.hidden && document.body.classList.contains('gpu-open') && opened === 1 && btn.classList.contains('on') && btn.getAttribute('aria-pressed') === 'true',
    '点 GPU：右侧打开 GPU 面板（body.gpu-open、按钮按下状态、onOpen 钩子收起预览 / 侧栏抽屉）');
  const firstGet = stub.st.gets.slice(g0).find((p) => p.startsWith('/api/gpu?'));
  check(firstGet === '/api/gpu?window=600', '首次请求不带 since，拿最近 10 分钟历史（' + firstGet + '）');
  const secs = [...root.querySelectorAll('.gpu-job')];
  check(secs.length === 2 && root.querySelectorAll('.gpu-card').length === 5, '两个作业一节一节、共 5 张卡');
  check(secs[0].querySelector('.gpu-job-t').textContent === '900001 · fake-train · node01 · 4 卡 · 已运行 44:48 · 剩余 3-23:15:12',
    '作业标题行：jobid · 名字 · 节点 · 卡数 · 已运行 · 剩余');
  check(/^平均利用率 \d+% · 平均张量核 \d+% · 总功率 \d+ W$/.test(secs[0].querySelector('.gpu-job-agg').textContent), '作业汇总：平均利用率 / 平均张量核 / 总功率');
  check(root.querySelector('.gpu-st').dataset.level === 'ok' && root.querySelector('.gpu-meta').textContent.includes('每 2 秒采样') && root.querySelector('.gpu-meta').textContent.includes('空闲超过 20 分钟提醒')
    && root.querySelector('.gpu-hint').textContent.includes('100% 不代表算力用满'), '顶部：状态「正常」、每 2 秒采样、提醒阈值、利用率口径说明');
  const card = (k) => root.querySelector('.gpu-card[data-key="' + k + '"]');
  const c2 = card('900001/node01/2');
  check(c2 && c2.classList.contains('over') && c2.querySelector('.gpu-idle').textContent === '空闲 21 分钟' && c2.querySelector('.gpu-idle').classList.contains('over')
    && !card('900001/node01/0').classList.contains('over') && card('900001/node01/0').querySelector('.gpu-idle').hidden,
    '空闲卡：chip「空闲 21 分钟」、超过阈值琥珀描边；忙的卡没有');
  check(rgbaOf(getComputedStyle(c2).borderTopColor).r > rgbaOf(getComputedStyle(c2).borderTopColor).b + 60, '超过阈值的卡：描边是琥珀色');
  const tl = (k) => card(k).querySelector('.gpu-tile').dataset.level;
  check(tl('900001/node01/0') === 'ok' && tl('900001/node01/1') === 'warn' && tl('900001/node01/3') === 'crit', '温度块按余量变色：47 °C 正常、15 °C 琥珀、8 °C 红');
  const pw3 = card('900001/node01/3').querySelectorAll('.gpu-tile')[1];
  check(pw3.dataset.level === 'warn' && pw3.querySelector('.gpu-tile-v').textContent === '695 W' && pw3.querySelector('.gpu-tbar > i').style.width.startsWith('99'),
    '功率贴着上限（695 / 700 W）：琥珀、条 99%');
  const mem0 = card('900001/node01/0').querySelectorAll('.gpu-tile')[2];
  check(mem0.querySelector('.gpu-tile-v').textContent === '68.8 GB' && mem0.querySelector('.gpu-tile-s').textContent === '共 79.6 GB'
    && card('900001/node01/2').querySelectorAll('.gpu-tile')[2].querySelector('.gpu-tile-v').textContent === '4 MB', '显存：68.8 GB / 共 79.6 GB；空闲卡 4 MB');
  const thr = (k) => [...card(k).querySelectorAll('.gpu-thr .gpu-chip')].map((e) => e.textContent).join(',');
  check(thr('900001/node01/0') === '功率封顶' && thr('900001/node01/3') === '功率封顶,过热降频' && card('900001/node01/2').querySelector('.gpu-thr').hidden,
    '限速原因中文 chip：功率封顶 / 过热降频；idle 不显示');
  const mrow = card('900001/node01/0').querySelector('.gpu-m[data-m="tensor"]');
  check(mrow && mrow.title.includes('HMMA') && mrow.title.includes('IMMA') && mrow.title.includes('DFMA') && /^\d+%$/.test(mrow.querySelector('.gpu-m-v').textContent),
    '张量核条：数值 + tooltip 里 HMMA / IMMA / DFMA 细分');
  check(card('900001/node01/0').querySelector('.gpu-m[data-m="util"]').title.includes('100% 不代表算力用满'), '利用率条的 tooltip：口径说明');
  const procs0 = [...card('900001/node01/0').querySelectorAll('.gpu-proc')];
  check(procs0.length === 2 && procs0[0].querySelector('.gpu-proc-p').textContent === 'pid 3598068' && procs0[0].querySelector('.gpu-proc-m').textContent === '68.8 GB'
    && card('900001/node01/2').querySelector('.gpu-proc.none').textContent === '没有进程', '进程列表：名称 · pid · 显存；没有进程时写明');
  const pn = procs0[1] && procs0[1].querySelector('.gpu-proc-n');
  check(pn && pn.textContent === 'python3' && pn.title === '/opt/conda/envs/train/bin/python3'
    && procs0[0].querySelector('.gpu-proc-n').textContent === 'python train.py --config configs/very/long/path/experiment.yaml',
    '进程名是路径：只显示 basename（python3），完整路径在 title；不是路径开头的原样');
  const pathOf = (k) => card(k).querySelector('.gpu-spark.wide .gpu-ln.s-util').getAttribute('d');
  const d1 = pathOf('900001/node01/0');
  check(/^M[\d.]+ [\d.]+( L[\d.]+ [\d.]+)+$/.test(d1) && card('900001/node01/0').querySelector('.gpu-ln.s-tensor').getAttribute('d').length > 10,
    '迷你曲线：利用率 + 张量核叠在一张（两条 path）');
  check((pathOf('900001/node01/1').match(/M/g) || []).length === 2, '数据中断 20 秒：曲线断开（两段）');
  const lgv = [...card('900001/node01/0').querySelectorAll('.gpu-lg')].map((e) => e.textContent);
  check(card('900001/node01/0').querySelectorAll('.gpu-spark').length === 3 && lgv.length === 2 && /^利用率\d+%$/.test(lgv[0]) && /^张量核\d+%$/.test(lgv[1]),
    '三张小图（利用率 / 张量核、功率、温度）；两条线的那张图例里直接带最新数值（' + lgv.join(' ') + '）');
  const nPts = mon.store.get('900001/node01/0').t.length;
  // ---- 增量：后端前进 6 秒 → 带 since 的请求、曲线变长、历史裁到 10 分钟
  stub.tick(6);
  await sleep(450);
  const incr = stub.st.gets.filter((p) => p.startsWith('/api/gpu?')).slice(1);
  check(incr.length >= 1 && incr.every((p) => /&since=\d+\.\d{3}$/.test(p)), '之后每次都带 since 增量（' + incr[0] + '）');
  const h0 = mon.store.get('900001/node01/0');
  check(h0.t[h0.t.length - 1] === stub.st.now && h0.t.length <= nPts + 1 && h0.t[0] >= stub.st.now - 600 && h0.t.every((t, i) => i === 0 || t > h0.t[i - 1]),
    '增量合并：追加到最新时刻、时间严格递增、只留最近 10 分钟（' + nPts + ' → ' + h0.t.length + ' 个点）');
  // ---- 悬停读数
  const sp = card('900001/node01/0').querySelector('.gpu-spark.wide svg');
  const rr = sp.getBoundingClientRect();
  sp.dispatchEvent(new PointerEvent('pointermove', { clientX: rr.left + rr.width / 2, clientY: rr.top + 5, bubbles: true }));
  const ro = card('900001/node01/0').querySelector('.gpu-spark.wide .gpu-spark-v').textContent;
  const hv = card('900001/node01/0').querySelector('.gpu-spark.wide .gpu-hv');
  check(/^\d+ 分(钟| \d+ 秒)前$/.test(ro) && hv.style.display !== 'none' && card('900001/node01/0').querySelector('.gpu-spark.wide').classList.contains('hovering'),
    '悬停曲线：竖线 + 「x 分钟前」，图例里的数值换成那个时刻（' + ro + '）');
  const pRo = card('900001/node01/0').querySelectorAll('.gpu-spark')[1];
  const pr2 = pRo.querySelector('svg').getBoundingClientRect();
  pRo.querySelector('svg').dispatchEvent(new PointerEvent('pointermove', { clientX: pr2.right - 1, clientY: pr2.top + 5, bubbles: true }));
  check(/^(现在|\d+ 秒前)：\d+ W$/.test(pRo.querySelector('.gpu-spark-v').textContent), '单条曲线悬停：「时刻：数值」（' + pRo.querySelector('.gpu-spark-v').textContent + '）');
  pRo.querySelector('svg').dispatchEvent(new PointerEvent('pointerleave', { bubbles: true }));
  sp.dispatchEvent(new PointerEvent('pointerleave', { bubbles: true }));
  check(!card('900001/node01/0').querySelector('.gpu-spark.wide .gpu-spark-v').textContent.includes('前'), '移开：读数回到最新值');
  // ---- 布局：560 宽两列、窄面板一列；卡片不横向溢出
  const cols = () => getComputedStyle(secs[0].querySelector('.gpu-grid')).gridTemplateColumns.split(' ').length;
  const wide = window.innerWidth > 1100;
  if (wide) {
    const was = mon.width;
    mon.width = 560; mon.applyWidth(); await raf();
    const c560 = cols();
    mon.width = 380; mon.applyWidth(); await raf();
    const c380 = cols();
    mon.width = was; mon.applyWidth(); await raf();
    check(c560 === 2 && c380 === 1, '面板 560px 两列、380px 一列（' + c560 + ' / ' + c380 + '）');
  }
  const overflow = [...root.querySelectorAll('.gpu-card')].filter((c) => c.scrollWidth > c.clientWidth + 1);
  check(overflow.length === 0, '卡片内容不横向溢出（长进程名省略号）');
  // ---- 对比度（浅色 / 深色）
  const bgOf = (el) => { let e = el; const layers = []; while (e) { const c = rgbaOf(getComputedStyle(e).backgroundColor); if (c.a > 0) { layers.push(c); if (c.a >= 1) break; } e = e.parentElement; }
    let base = layers.length && layers[layers.length - 1].a >= 1 ? layers.pop() : rgbaOf('rgb(255,255,255)'); for (let i = layers.length - 1; i >= 0; i--) base = over(layers[i], base); return base; };
  const ratio = (el) => contrast(rgbaOf(getComputedStyle(el).color), bgOf(el));
  const rs = [];
  for (const t of ['light', 'dark']) {
    if (th) { th.set(t, { persist: false }); await raf(); }
    const c0 = card('900001/node01/0');
    for (const [nm, el] of [['状态', root.querySelector('.gpu-st')], ['采样说明', root.querySelector('.gpu-meta')], ['口径说明', root.querySelector('.gpu-hint')],
      ['作业汇总', secs[0].querySelector('.gpu-job-agg')], ['温度标签', c0.querySelector('.gpu-tile-l')], ['温度值', c0.querySelector('.gpu-tile-v')],
      ['块小字', c0.querySelector('.gpu-tile-s')], ['琥珀块小字', card('900001/node01/1').querySelector('.gpu-tile-s')], ['红块小字', card('900001/node01/3').querySelector('.gpu-tile-s')],
      ['活动条标签', c0.querySelector('.gpu-m-l')], ['曲线读数', c0.querySelector('.gpu-spark-v')], ['空闲 chip', c2.querySelector('.gpu-idle')],
      ['限速 chip', card('900001/node01/3').querySelector('.gpu-chip.lv-crit')], ['进程 pid', c0.querySelector('.gpu-proc-p')], ['时钟小字', c0.querySelector('.gpu-foot')]]) {
      rs.push([t, nm, ratio(el)]);
    }
  }
  if (th && prevPref) { th.set(prevPref, { persist: false }); await raf(); }
  const worst = rs.reduce((a, b) => (b[2] < a[2] ? b : a), rs[0]);
  check(rs.every((r) => r[2] >= 4.5), '浅色 / 深色：面板里各处文字对比度 ≥ 4.5（最低 ' + worst[2].toFixed(1) + ' ' + worst[0] + ' ' + worst[1] + '）');
  const lineC = [];
  for (const t of ['light', 'dark']) {
    if (th) { th.set(t, { persist: false }); await raf(); }
    const c0 = card('900001/node01/0');
    const bg = bgOf(c0);
    lineC.push(contrast(rgbaOf(getComputedStyle(c0.querySelector('.gpu-ln.s-util')).stroke), bg), contrast(rgbaOf(getComputedStyle(c0.querySelector('.gpu-ln.s-tensor')).stroke), bg));
  }
  if (th && prevPref) { th.set(prevPref, { persist: false }); await raf(); }
  check(lineC.every((r) => r >= 3), '浅色 / 深色：两条曲线对卡片底色 ≥ 3:1（' + lineC.map((r) => r.toFixed(1)).join(' / ') + '）');

  // ---- 折叠（记 localStorage）
  const fold2 = secs[1].querySelector('.gpu-job-fold');
  await click(fold2, '折叠 900002');
  check(secs[1].classList.contains('folded') && secs[1].querySelector('.gpu-grid').offsetHeight === 0 && JSON.parse(localStorage.getItem(KP + 'Fold')).includes('900002')
    && fold2.getAttribute('aria-expanded') === 'false', '点作业标题：折叠（卡片收起、记在 localStorage）');
  stub.tick(2);
  await sleep(350);
  check(secs[1].classList.contains('folded'), '刷新后仍是折叠的');
  await click(fold2, '展开 900002');
  check(!secs[1].classList.contains('folded'), '再点：展开');

  // ---- 静音（POST /api/gpu/mute，点击触发）
  const bell = secs[0].querySelector('.gpu-mute');
  check(bell.getAttribute('aria-pressed') === 'false' && bell.title.includes('静音'), '铃铛：静音这个作业的空闲提醒');
  const p0 = posts.length;
  await click(bell, '静音 900001');
  await sleep(60);
  const mp = posts.slice(p0).find((x) => x.path === '/api/gpu/mute');
  check(mp && mp.body.jobid === '900001' && mp.body.muted === true && Object.keys(mp.body).length === 2, 'POST /api/gpu/mute {jobid, muted:true}');
  check(bell.getAttribute('aria-pressed') === 'true' && !card('900001/node01/2').classList.contains('over') && card('900001/node01/2').querySelector('.gpu-idle').textContent === '空闲 21 分钟',
    '静音后：铃铛按下、空闲卡不再琥珀描边（chip 仍显示空闲时长）');
  await sleep(120);
  check(badge.hidden, '静音后角标消失（summary.idle = 0）');
  await click(bell, '恢复 900001');
  await sleep(60);
  check(posts.filter((x) => x.path === '/api/gpu/mute').pop().body.muted === false && bell.getAttribute('aria-pressed') === 'false', '再点：恢复提醒（muted:false）');

  // ---- 刷新（POST /api/gpu/rescan）
  await click(root.querySelector('.gpu-refresh'), '刷新');
  check(posts.some((x) => x.path === '/api/gpu/rescan'), '右上角「刷新」：POST /api/gpu/rescan');

  // ---- 新的空闲提醒：页面内提示 + 系统通知（窗口不在前台时）
  const a2 = { id: stub.st.now * 1000, t: stub.st.now, jobid: '900002', name: 'fake-eval', node: 'node02', gpus: [0], ngpus: 1, idle_min: 20 };
  const a3 = { id: stub.st.now * 1000 + 1, t: stub.st.now - 1200, jobid: '900001', name: 'fake-train', node: 'node01', gpus: [0, 1, 2, 3], ngpus: 4, idle_min: 20 };
  stub.st.alerts = [...stub.st.alerts, a2, a3];
  fg = false;
  await sleep(450);
  const notes = [...document.querySelectorAll('.gpu-note')];
  check(notes.length === 1 && notes[0].dataset.jobid === '900002' && notes[0].querySelector('.gpu-note-text').textContent === '作业 900002（fake-eval）：GPU 0 已空闲 20 分钟',
    '新 Alert：右上角提示「作业 900002（fake-eval）：GPU 0 已空闲 20 分钟」；超过 10 分钟的旧 Alert 不提醒');
  const post = nmsgs.filter((m) => m.op === 'post');
  check(post.length === 1 && post[0].sid === 'gpu-900002' && post[0].kind === 'attention' && post[0].title === 'GPU 空闲提醒' && post[0].current === false
    && post[0].body === '作业 900002（fake-eval）：GPU 0 已空闲 20 分钟', '窗口不在前台：经原生通道发系统通知（sid gpu-900002、标题「GPU 空闲提醒」）');
  check(localStorage.getItem(KP + 'AlertSeen') === String(a3.id), '已提醒 id 记到最大（含太旧的那条）');
  // 另一个窗口（共用 localStorage）：不重复提醒
  const mon2 = mk({ button: null, notifier: null });
  mon2.handleAlerts(stub.st.alerts);
  check(document.querySelectorAll('.gpu-note').length === 1, '多窗口：另一个窗口看到同样的 Alert 不重复提示（localStorage 去重）');
  mon2.dispose();
  // 前台时：只有页面内提示，不发系统通知
  fg = true;
  const a4 = { ...a2, id: a3.id + 1, t: stub.st.now };
  mon.handleAlerts([...stub.st.alerts, a4]);
  check(document.querySelectorAll('.gpu-note').length === 2 && nmsgs.filter((m) => m.op === 'post').length === 1, '窗口在前台：只有页面内提示，不发系统通知');
  // 系统通知开关关着：不发
  fg = false;
  notifier.setStatus({ available: true, enabled: false, auth: 'authorized', badge: 'enabled' });
  mon.handleAlerts([...stub.st.alerts, a4, { ...a2, id: a4.id + 1 }]);
  check(nmsgs.filter((m) => m.op === 'post').length === 1, '用户没开系统通知：不发系统通知（只有页面内提示）');
  notifier.setStatus({ available: true, enabled: true, auth: 'authorized', badge: 'enabled' });
  const nc = [];
  for (const t of ['light', 'dark']) {
    if (th) { th.set(t, { persist: false }); await raf(); }
    const n = document.querySelector('.gpu-note');
    nc.push(ratio(n.querySelector('.gpu-note-text')), ratio(n.querySelector('b')));
  }
  if (th && prevPref) { th.set(prevPref, { persist: false }); await raf(); }
  check(nc.every((r) => r >= 4.5), '浅色 / 深色：提示文字对比度 ≥ 4.5（' + nc.map((r) => r.toFixed(1)).join(' / ') + '）');
  // 「查看」→ 打开面板并滚到那个作业
  await click(root.querySelector('.pv-hd-btn[aria-label="关闭 GPU 面板"]'), '关闭 GPU 面板');
  check(root.hidden && !document.body.classList.contains('gpu-open') && !btn.classList.contains('on'), '关闭面板：隐藏、按钮复原');
  const gClosed = stub.st.gets.filter((p) => p.startsWith('/api/gpu?')).length;
  await sleep(700);
  check(stub.st.gets.filter((p) => p.startsWith('/api/gpu?')).length === gClosed, '关闭后不再轮询 /api/gpu');
  const firstNote = document.querySelector('.gpu-note[data-jobid="900002"]');
  await click(firstNote.querySelector('.btn'), '提示 · 查看');
  await sleep(120);
  const sec2 = root.querySelector('.gpu-job[data-jobid="900002"]');
  check(!root.hidden && sec2 && sec2.classList.contains('flash') && !document.querySelector('.gpu-note[data-id="' + a2.id + '"]:not(.out)'),
    '提示的「查看」：打开 GPU 面板、滚到该作业并闪一下，提示收起');
  // 点系统通知（原生壳派发 ccr-native-open-session，sid = gpu-900001）
  await click(btn, 'GPU（关闭）');
  check(root.hidden, '再点 GPU 按钮：关闭面板');
  notifier.requestOpen('gpu-900001');
  await sleep(120);
  const sec1 = root.querySelector('.gpu-job[data-jobid="900001"]');
  check(!root.hidden && sec1 && sec1.classList.contains('flash'), '点系统通知（gpu-900001）：打开 GPU 面板并滚到该作业');

  // ---- GPM 关闭 / 出错 / 启动中 / 空状态
  stub.st.gpm = false;
  stub.tick(2);
  await sleep(400);
  const tr = card('900001/node01/0').querySelector('.gpu-m[data-m="tensor"]');
  check(tr.querySelector('.gpu-m-v').textContent === '—' && tr.classList.contains('na') && tr.title.includes('关闭了 GPM') && root.querySelector('.gpu-meta').textContent.includes('GPM 指标已关闭'),
    'GPM 关闭：张量核等显示「—」，tooltip 与顶部说明「关闭了 GPM 指标」');
  stub.st.gpm = true;
  stub.st.jobs[1] = { ...stub.st.jobs[1], state: 'starting' };
  stub.st.state = 'error';
  stub.st.error = 'ssh 连接失败：Connection timed out';
  stub.tick(2);
  await sleep(400);
  check(root.querySelector('.gpu-st').dataset.level === 'err' && root.querySelector('.gpu-st').textContent.includes('Connection timed out') && btn.classList.contains('err')
    && btn.title.includes('出错：ssh 连接失败'), '出错：顶部红点 + 原因；侧栏按钮带红点、title 写原因');
  const js2 = root.querySelector('.gpu-job[data-jobid="900002"] .gpu-job-st');
  check(!js2.hidden && js2.textContent.includes('srun 正在进入作业') && js2.querySelector('.spin'), '作业启动中：「srun 正在进入作业，通常几秒…」+ 转圈');
  stub.st.state = 'running'; stub.st.error = null;
  const jobsSaved = stub.st.jobs;
  stub.st.jobs = [];
  stub.tick(2);
  await sleep(400);
  check(!root.querySelector('.gpu-empty').hidden && root.querySelector('.gpu-empty').textContent.includes('没有带 GPU 的运行中作业') && root.querySelectorAll('.gpu-job').length === 0,
    '空状态：没有带 GPU 的运行中作业（提示可点刷新）');
  stub.st.jobs = jobsSaved.map((j) => ({ ...j, state: 'running' }));
  // ---- 没配置服务器：按钮隐藏
  stub.st.enabled = false;
  await mon.pollSummary();
  check(btn.hidden && !mon.sumTimer, 'summary.enabled=false（没配置服务器）：按钮隐藏、停止常驻轮询');
  stub.st.enabled = true;
  mon.onConfig({ host: 'gpu-cluster', gpu_idle_alert_min: 20, gpu_gpm: true });
  mon.onConfig({ host: 'gpu-cluster', gpu_idle_alert_min: 30, gpu_gpm: true });
  await sleep(60);
  check(!btn.hidden && !!mon.sumTimer, '配置变化（填上主机 / 改阈值）后重新查询：按钮恢复、恢复常驻轮询');
  await click(btn, 'GPU（关闭）');
  mon.dispose();
  check(!root.isConnected && !document.querySelector('.gpu-notes'), '拆掉：面板与提示都移除');
  sideBox.remove();

  // ---- 设置弹窗「GPU 监控」一节
  let cfg = { host: 'gpu-cluster', gpu_idle_alert_min: 20, gpu_gpm: true, keep_awake: true };
  const sApi = {
    get: async (path) => (path === '/api/notify' ? { sounds: [], available: false } : path === '/api/keepawake' ? { available: true, active: false, working: 0 } : {}),
    post: async (path, body) => { record('gpuset ' + path, body); if (path === '/api/config') { cfg = { ...cfg, ...body }; return { ...cfg }; } return {}; },
  };
  const openS = async () => { const p = settingsDialog(sApi, { config: { ...cfg } }); await raf(); await sleep(40); return { p, sd: topDialog() }; };
  const closeS = async (sd, p) => { await click([...sd.querySelectorAll('.modal-actions button')].find((b) => b.textContent === '完成'), '设置 · 完成'); await p; };
  let { p, sd } = await openS();
  const sec = sd.querySelector('.gpu-set');
  const order = [...sd.querySelectorAll('.form-grid > .field > .field-label')].map((e) => e.textContent);
  check(sec && order.indexOf('GPU 监控') > order.indexOf('防休眠') && order.indexOf('GPU 监控') < order.indexOf('自动归档'), '设置：「GPU 监控」一节在防休眠之后、自动归档之前');
  const box = sec.querySelector('input[name=gpu_idle_alert]');
  const mins = sec.querySelector('input[name=gpu_idle_alert_min]');
  const gpm = sec.querySelector('input[name=gpu_gpm]');
  check(box.checked && mins.value === '20' && !mins.disabled && gpm.checked && sec.textContent.includes('提示音跟随') && sec.textContent.includes('profiling'),
    '默认：空闲提醒打开、20 分钟、采集 GPM；说明提示音跟随总开关、profiling 时可关 GPM');
  await click(box, 'GPU 空闲提醒 · 关');
  await sleep(40);
  check(cfg.gpu_idle_alert_min === 0 && mins.disabled, '关掉空闲提醒：保存 gpu_idle_alert_min = 0，分钟数置灰');
  await click(box, 'GPU 空闲提醒 · 开');
  await sleep(40);
  check(cfg.gpu_idle_alert_min === 20 && !mins.disabled, '再打开：回到之前的 20 分钟');
  mins.value = '3';
  gestureOn(); mins.dispatchEvent(new Event('change')); gestureOff();
  await sleep(40);
  check(sec.querySelector('.gpu-set-err').textContent.includes('5–240') && cfg.gpu_idle_alert_min === 20, '分钟数不合法（3）：提示 5–240，不保存');
  mins.value = '45';
  gestureOn(); mins.dispatchEvent(new Event('change')); gestureOff();
  await sleep(40);
  check(cfg.gpu_idle_alert_min === 45 && sec.querySelector('.gpu-set-err').textContent === '', '改成 45：保存');
  await click(gpm, 'GPM · 关');
  await sleep(40);
  check(cfg.gpu_gpm === false && !gpm.checked, '关掉 GPM 采集：保存 gpu_gpm = false');
  const sc = [];
  for (const t of ['light', 'dark']) { if (th) { th.set(t, { persist: false }); await raf(); } sc.push(ratio(sec.querySelector('.muted.small-text'))); }
  if (th && prevPref) { th.set(prevPref, { persist: false }); await raf(); }
  check(sc.every((r) => r >= 4.5), '浅色 / 深色：说明文字对比度 ≥ 4.5（' + sc.map((r) => r.toFixed(1)).join(' / ') + '）');
  await closeS(sd, p);
  cfg = { ...cfg, host: '' };
  ({ p, sd } = await openS());
  check(!sd.querySelector('.gpu-set'), '没配置服务器（host 为空）：设置里没有「GPU 监控」一节');
  await closeS(sd, p);
  check(gpuSettingsSection(sApi, { config: { host: '' } }) === null, 'gpuSettingsSection：没配置服务器 → null');
  for (const k of lsKeys()) localStorage.removeItem(k);
}
