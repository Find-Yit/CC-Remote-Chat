// GPU 监控（docs/SPEC_V2_TUI.md §16）的纯函数：格式化、温度 / 功率颜色阈值、空闲文案、迷你曲线的 SVG 路径、
// 增量合并历史（裁到最近 10 分钟）、空闲提醒（Alert）的去重与基线、限速原因的中文名。
// 不碰 DOM / 网络 / localStorage，node 单测 tests/test_gpumon_ui.py 直接 import；DOM 部分在 static/gpumon.js。
// 数据形状 = 后端 GET /api/gpu、/api/gpu/summary 的契约（§16，字段名固定）；所有数值都可能是 null。

export const DASH = '—';
export const WINDOW_S = 600;              // 面板里保留 / 画的历史：最近 10 分钟
export const ALERT_MAX_AGE_S = 600;       // 超过 10 分钟的旧 Alert 不提醒（只记为已看过）
export const MIN_ALERT_MIN = 5;
export const MAX_ALERT_MIN = 240;
export const DEFAULT_ALERT_MIN = 20;
export const NOTIFY_SID_PREFIX = 'gpu-';  // 系统通知的 sid：gpu-<jobid>（与会话 sid「s…」不会撞；原生壳按 sid 合并同一作业的通知）
export const SERIES = ['util', 'tensor', 'sm_active', 'power_w', 'temp_c', 'fb_used_mb'];   // history 里的序列

const isNum = (v) => typeof v === 'number' && Number.isFinite(v);

/** 数值 → 文字；null / 非数值 → —。digits = 小数位 */
export function fmtNum(v, digits = 0) {
  if (!isNum(v)) return DASH;
  return digits > 0 ? v.toFixed(digits) : String(Math.round(v));
}

/** 百分比：45 → "45%"；null → — */
export function fmtPct(v) { return isNum(v) ? Math.round(v) + '%' : DASH; }

/** 温度：43 → "43 °C" */
export function fmtTemp(v) { return isNum(v) ? Math.round(v) + ' °C' : DASH; }

/** 功率：(257, 700) → "257 / 700 W"；没有上限 → "257 W" */
export function fmtPower(w, limit) {
  if (!isNum(w)) return DASH;
  return isNum(limit) && limit > 0 ? Math.round(w) + ' / ' + Math.round(limit) + ' W' : Math.round(w) + ' W';
}

/** 显存（nvidia-smi 的 MB 实为 MiB）：(70461, 81559) → "68.8 / 79.6 GB"；小于 1 GB 的已用量显示 MB（"4 MB / 79.6 GB"） */
export function fmtMem(usedMb, totalMb) {
  const gb = (mb) => (mb / 1024).toFixed(1) + ' GB';
  const one = (mb) => (!isNum(mb) ? DASH : mb < 1024 ? Math.round(mb) + ' MB' : gb(mb));
  if (!isNum(usedMb)) return DASH;
  if (!isNum(totalMb) || totalMb <= 0) return one(usedMb);
  return usedMb < 1024 ? Math.round(usedMb) + ' MB / ' + gb(totalMb) : (usedMb / 1024).toFixed(1) + ' / ' + gb(totalMb);
}

/** 0–100 的比例（条的长度）；null → null */
export function ratioPct(v, total) {
  if (!isNum(v) || !isNum(total) || total <= 0) return null;
  return Math.max(0, Math.min(100, (v / total) * 100));
}

/** 百分比字段夹到 0–100（条的长度）；null → null */
export function clampPct(v) { return isNum(v) ? Math.max(0, Math.min(100, v)) : null; }

/** 温度颜色档：按「离降频温度还有多少度」temp_margin_c：< 10 → 'crit'（红）、< 20 → 'warn'（琥珀）、否则 'ok'；null → null */
export function tempLevel(margin) {
  if (!isNum(margin)) return null;
  if (margin < 10) return 'crit';
  if (margin < 20) return 'warn';
  return 'ok';
}

/** 功率颜色档：≥ 上限的 95% → 'warn'（已经贴着功率上限，多半伴随「功率封顶」降频）；否则 'ok'；缺数 → null */
export function powerLevel(w, limit) {
  const r = ratioPct(w, limit);
  if (r == null) return null;
  return r >= 95 ? 'warn' : 'ok';
}

/** 空闲了多少分钟（向下取整）；不空闲 / 缺数 → null */
export function idleMinutes(idleSince, now) {
  if (!isNum(idleSince) || !isNum(now)) return null;
  return Math.max(0, Math.floor((now - idleSince) / 60));
}

/** 空闲 chip 文案：「空闲 N 分钟」/「空闲不到 1 分钟」/ 一小时以上「空闲 1 小时 5 分钟」；不空闲 → '' */
export function idleText(idleSince, now) {
  const m = idleMinutes(idleSince, now);
  if (m == null) return '';
  if (m < 1) return '空闲不到 1 分钟';
  if (m < 60) return '空闲 ' + m + ' 分钟';
  const hh = Math.floor(m / 60);
  const mm = m % 60;
  return '空闲 ' + hh + ' 小时' + (mm ? ' ' + mm + ' 分钟' : '');
}

/** 这张卡是否已空闲满提醒阈值（alertMin 分钟；0 = 提醒关闭 → false） */
export function isOverIdle(gpu, now, alertMin) {
  if (!gpu || !isNum(alertMin) || alertMin <= 0) return false;
  const m = isNum(gpu.idle_since) && isNum(now) ? (now - gpu.idle_since) / 60 : null;
  return m != null && m >= alertMin;
}

/** 提醒分钟数是否合法（5–240 的整数） */
export function validAlertMin(v) {
  if (v === '' || v == null) return false;
  const n = Number(v);
  return Number.isInteger(n) && n >= MIN_ALERT_MIN && n <= MAX_ALERT_MIN;
}

// ---------------------------------------------------------------- 限速原因
// 取值 = nvidia-smi clocks_event_reasons 的位（§16 / PLAN §1）。idle 是「没活干所以降频」，与空闲 chip 重复，不显示。
export const THROTTLE = {
  idle: { label: '空闲降频', level: 'info', hidden: true },
  app_clock: { label: '应用时钟限制', level: 'info' },
  sw_power_cap: { label: '功率封顶', level: 'warn' },
  hw_slowdown: { label: '硬件降速', level: 'crit' },
  sync_boost: { label: '同步加速限制', level: 'info' },
  sw_thermal: { label: '过热降频', level: 'crit' },
  hw_thermal: { label: '硬件过热降频', level: 'crit' },
  hw_power_brake: { label: '外部功率制动', level: 'crit' },
  display_clock: { label: '显示时钟限制', level: 'info' },
};
const THROTTLE_TIP = {
  app_clock: '用户或管理员用 nvidia-smi -ac 设了应用时钟',
  sw_power_cap: '功率达到上限，驱动降低时钟把功率压在上限以内（满负荷训练时常见）',
  hw_slowdown: '硬件降速（过热或电源异常时由硬件触发）',
  sync_boost: '与同组 GPU 同步加速，按最慢的卡对齐时钟',
  sw_thermal: '温度接近上限，驱动降低时钟散热',
  hw_thermal: '硬件过热保护降频',
  hw_power_brake: '外部电源制动信号（机柜 / 电源告警）',
  display_clock: '显示时钟设置限制了时钟',
};

/** 限速原因 → 要显示的 chip：[{key, label, level, tip}]（未知的名字原样显示，idle 不显示；去重、保持顺序） */
export function throttleChips(list) {
  const out = [];
  const seen = new Set();
  for (const k of Array.isArray(list) ? list : []) {
    if (typeof k !== 'string' || !k || seen.has(k)) continue;
    seen.add(k);
    const d = THROTTLE[k];
    if (d && d.hidden) continue;
    out.push({ key: k, label: d ? d.label : k, level: d ? d.level : 'info', tip: THROTTLE_TIP[k] || k });
  }
  return out;
}

// ---------------------------------------------------------------- 名称 / 作业 / 状态
/** 型号去掉「NVIDIA 」前缀：NVIDIA H100 80GB HBM3 → H100 80GB HBM3 */
export function shortGpuName(name) {
  return typeof name === 'string' ? name.replace(/^NVIDIA\s+/i, '').trim() : '';
}

/**
 * 进程名的显示文字（完整原文放 title）：nvidia-smi 的 process_name 常是可执行文件的完整路径 → 只留最后一段；
 * 带参数时（"/usr/bin/python3 train.py --cfg a/b.yaml"）只把第一段（程序）换成 basename，参数原样保留；
 * 不含 / 的（VLLM::EngineCore、setproctitle 改过的名字）原样。空 / 非字符串 → '?'
 */
export function procLabel(name) {
  const s = typeof name === 'string' ? name.trim() : '';
  if (!s) return '?';
  const m = /^(\S+)(\s[\s\S]*)?$/.exec(s);
  const prog = m[1];
  if (prog.indexOf('/') < 0) return s;
  const parts = prog.split('/').filter(Boolean);
  const base = parts.length ? parts[parts.length - 1] : prog;
  return base + (m[2] || '');
}

/** 作业标题行：123456 · train · node01 · 4 卡 · 已运行 44:48 · 剩余 3-23:15:12 */
export function jobHeadText(job) {
  const j = job || {};
  const parts = [String(j.jobid || '?')];
  if (j.name) parts.push(String(j.name));
  if (j.nodes) parts.push(String(j.nodes));
  if (isNum(j.ngpus)) parts.push(j.ngpus + ' 卡');
  if (j.elapsed) parts.push('已运行 ' + j.elapsed);
  if (j.left) parts.push('剩余 ' + j.left);
  return parts.join(' · ');
}

/** 作业汇总：平均利用率、平均张量核、总功率（只算有值的卡；全没有 → null） */
export function jobAgg(job) {
  const gpus = job && Array.isArray(job.gpus) ? job.gpus : [];
  const avg = (k) => { const v = gpus.map((g) => g && g[k]).filter(isNum); return v.length ? v.reduce((a, b) => a + b, 0) / v.length : null; };
  const pw = gpus.map((g) => g && g.power_w).filter(isNum);
  return { util: avg('util'), tensor: avg('tensor'), power: pw.length ? pw.reduce((a, b) => a + b, 0) : null, n: gpus.length };
}

/** 作业汇总的文字：平均利用率 45% · 平均张量核 17% · 总功率 1,204 W */
export function jobAggText(job) {
  const a = jobAgg(job);
  if (!a.n) return '';
  return '平均利用率 ' + fmtPct(a.util) + ' · 平均张量核 ' + fmtPct(a.tensor) + ' · 总功率 ' + (isNum(a.power) ? Math.round(a.power) + ' W' : DASH);
}

/** 面板顶部的状态：{level: 'ok'|'busy'|'err'|'off', text} */
export function stateInfo(st) {
  const s = st || {};
  if (s.enabled === false) return { level: 'off', text: '没有配置服务器（设置里的 SSH 主机）' };
  if (s.state === 'error') return { level: 'err', text: '出错：' + (s.error || '未知原因') + '（自动重试中）' };
  if (s.state === 'starting') return { level: 'busy', text: '启动中：正在连接服务器' };
  if (s.state === 'running') return { level: 'ok', text: '正常' };
  return { level: 'off', text: '未运行' };
}

/** 作业状态行：starting → srun 正在进入作业；error → 原因；running 且没出数 → 等第一次采样 */
export function jobStateText(job) {
  const j = job || {};
  if (j.state === 'starting') return 'srun 正在进入作业，通常几秒…';
  if (j.state === 'error') return '采样出错：' + (j.error || '未知原因') + '（稍后自动重试）';
  if (!Array.isArray(j.gpus) || !j.gpus.length) return '还没有采样数据';
  return '';
}

/** 侧栏 GPU 按钮的 title */
export function buttonTitle(sum) {
  const s = sum || {};
  let t = '服务器作业的 GPU 状态';
  const m = isNum(s.alert_min) ? s.alert_min : 0;
  const n = isNum(s.idle) ? s.idle : 0;
  if (m > 0 && n > 0) t += '；' + n + ' 张卡空闲超过 ' + m + ' 分钟';
  else if (m > 0) t += '；卡空闲超过 ' + m + ' 分钟会提醒';
  else t += '（空闲提醒已关闭）';
  if (isNum(s.queue_running)) t += '\n队列：运行 ' + s.queue_running + ' · 等待 ' + (s.queue_waiting || 0);
  if (s.state === 'error' && s.error) t += '\n出错：' + s.error;
  return t;
}

/** 角标文字：idle > 0 → 数字（> 99 → 99+）；否则 '' */
export function badgeText(sum) {
  const n = sum && isNum(sum.idle) ? Math.max(0, Math.floor(sum.idle)) : 0;
  return n > 99 ? '99+' : n > 0 ? String(n) : '';
}

// ---------------------------------------------------------------- 提醒
export const ALERT_TITLE = 'GPU 空闲提醒';

/** 提醒正文：单卡「作业 123456（train）：GPU 2 已空闲 20 分钟」；全部卡「4/4 张卡已空闲 20 分钟，训练可能已结束或卡住」 */
export function alertText(a) {
  const x = a || {};
  const who = '作业 ' + (x.jobid || '?') + (x.name ? '（' + x.name + '）' : '');   // 节点不写（面板里有）：通知正文要短
  const gpus = Array.isArray(x.gpus) ? x.gpus.filter((g) => isNum(g)) : [];
  const min = isNum(x.idle_min) ? Math.round(x.idle_min) : null;
  const dur = min != null ? '已空闲 ' + min + ' 分钟' : '已空闲';
  if (gpus.length > 1 && isNum(x.ngpus) && gpus.length >= x.ngpus) return who + '：' + gpus.length + '/' + x.ngpus + ' 张卡' + dur + '，训练可能已结束或卡住';
  if (gpus.length > 1) return who + '：GPU ' + gpus.join('、') + ' ' + dur + (isNum(x.ngpus) ? '（共 ' + x.ngpus + ' 张）' : '');
  return who + '：GPU ' + (gpus.length ? gpus[0] : '?') + ' ' + dur;
}

/**
 * 新 Alert 判定。seen = 已提醒到的最大 id（null = 从没记过 → 只建基线，不补发）。
 * 返回 {fresh: [Alert…]（id 升序、不超过 maxAge 秒）, seen: 新的最大 id（含太旧的，免得以后再看）}。
 */
export function pickAlerts(alerts, seen, nowSec, maxAge = ALERT_MAX_AGE_S) {
  const list = (Array.isArray(alerts) ? alerts : []).filter((a) => a && isNum(a.id)).sort((x, y) => x.id - y.id);
  const top = list.length ? list[list.length - 1].id : null;
  if (!isNum(seen)) return { fresh: [], seen: top != null ? top : 0 };
  const fresh = list.filter((a) => a.id > seen && !(isNum(a.t) && isNum(nowSec) && nowSec - a.t > maxAge));
  return { fresh, seen: top != null && top > seen ? top : seen };
}

/** 系统通知的 sid（原生壳校验 [A-Za-z0-9_.-]{1,80}）；jobid 不合法 → null */
export function notifySid(jobid) {
  const j = String(jobid == null ? '' : jobid);
  return /^\d{1,12}(_\d{1,8})?$/.test(j) ? NOTIFY_SID_PREFIX + j : null;
}

/** 反过来：gpu-123456 → '123456'；不是 GPU 的 sid → null */
export function jobOfNotifySid(sid) {
  if (typeof sid !== 'string' || !sid.startsWith(NOTIFY_SID_PREFIX)) return null;
  const j = sid.slice(NOTIFY_SID_PREFIX.length);
  return /^\d{1,12}(_\d{1,8})?$/.test(j) ? j : null;
}

// ---------------------------------------------------------------- 历史（增量合并）
/** 新的空历史 */
export function emptyHistory() {
  const h = { t: [] };
  for (const k of SERIES) h[k] = [];
  return h;
}

/**
 * 把 add（后端的 history，可能与已有的重叠）并进 cur：只追加 t 严格大于已有最后一个点的；然后裁掉 t < now - keep 的点。
 * 原地修改并返回 cur（cur 为空 → 新建）。各序列长度与 t 对齐（缺的序列补 null）。
 */
export function mergeHistory(cur, add, now, keep = WINDOW_S) {
  const h = cur && Array.isArray(cur.t) ? cur : emptyHistory();
  for (const k of SERIES) if (!Array.isArray(h[k])) h[k] = new Array(h.t.length).fill(null);
  const at = add && Array.isArray(add.t) ? add.t : [];
  let last = h.t.length ? h.t[h.t.length - 1] : -Infinity;
  for (let i = 0; i < at.length; i++) {
    const t = at[i];
    if (!isNum(t) || t <= last) continue;
    h.t.push(t);
    for (const k of SERIES) {
      const src = add[k];
      const v = Array.isArray(src) ? src[i] : null;
      h[k].push(isNum(v) ? v : null);
    }
    last = t;
  }
  if (isNum(now)) {
    const lim = now - keep;
    let cut = 0;
    while (cut < h.t.length && h.t[cut] < lim) cut++;
    if (cut) { h.t.splice(0, cut); for (const k of SERIES) h[k].splice(0, cut); }
  }
  return h;
}

/**
 * 面板状态的增量更新：store = Map(key → history)；resp = GET /api/gpu 的结果。
 * 每张卡的 history 并进 store，卡片数据里的 history 换成合并后的完整历史；已经不在 resp 里的卡从 store 删掉。
 * 返回新的 jobs（浅拷贝，不改 resp）。
 */
export function applyGpuResponse(store, resp, keep = WINDOW_S) {
  const now = resp && isNum(resp.now) ? resp.now : null;
  const alive = new Set();
  const jobs = (resp && Array.isArray(resp.jobs) ? resp.jobs : []).map((j) => {
    const gpus = (Array.isArray(j.gpus) ? j.gpus : []).map((g) => {
      const key = typeof g.key === 'string' && g.key ? g.key : (j.jobid + '/' + (g.node || '') + '/' + g.index);
      alive.add(key);
      const hist = mergeHistory(store.get(key), g.history, now, keep);
      store.set(key, hist);
      return { ...g, key, history: hist };
    });
    return { ...j, gpus };
  });
  for (const k of [...store.keys()]) if (!alive.has(k)) store.delete(k);
  return jobs;
}

/** 下一次增量请求的 since：上次响应的 now 往前留 overlap 秒（后到的点不丢；重叠的点由 mergeHistory 去重） */
export function nextSince(resp, overlap = 10) {
  return resp && isNum(resp.now) ? Math.max(0, resp.now - overlap) : null;
}

// ---------------------------------------------------------------- 迷你曲线
/**
 * 折线的 SVG path。ts/vs = 时间 / 数值数组；opts = {t0, t1（x 轴范围）, w, h（像素）, ymin=0, ymax（缺省 = 数据最大值）, gap（秒，
 * 相邻两点间隔超过它就断开，默认 10）, pad（上下留白像素，默认 1）}。null 也断开。返回 'M x y L x y …'（空 → ''）。
 */
export function sparkPath(ts, vs, opts = {}) {
  const t = Array.isArray(ts) ? ts : [];
  const v = Array.isArray(vs) ? vs : [];
  const w = opts.w || 100;
  const hh = opts.h || 30;
  const pad = opts.pad != null ? opts.pad : 1;
  const t1 = isNum(opts.t1) ? opts.t1 : (t.length ? t[t.length - 1] : 0);
  const t0 = isNum(opts.t0) ? opts.t0 : t1 - WINDOW_S;
  const gap = opts.gap || 10;
  const ymin = isNum(opts.ymin) ? opts.ymin : 0;
  let ymax = opts.ymax;
  if (!isNum(ymax)) {
    ymax = ymin;
    for (const x of v) if (isNum(x) && x > ymax) ymax = x;
    if (ymax <= ymin) ymax = ymin + 1;
  }
  const span = t1 - t0 > 0 ? t1 - t0 : 1;
  const r = (x) => Math.round(x * 10) / 10;
  const X = (x) => r(((x - t0) / span) * w);
  const Y = (y) => r(pad + (1 - (Math.max(ymin, Math.min(ymax, y)) - ymin) / (ymax - ymin)) * (hh - 2 * pad));
  let d = '';
  let prevT = null;
  let pen = false;
  for (let i = 0; i < t.length && i < v.length; i++) {
    const ti = t[i];
    const vi = v[i];
    if (!isNum(ti) || ti < t0 - gap || ti > t1 + gap) { pen = false; continue; }
    if (!isNum(vi)) { pen = false; prevT = ti; continue; }
    const cmd = pen && prevT != null && ti - prevT <= gap ? 'L' : 'M';
    d += (d ? ' ' : '') + cmd + X(ti) + ' ' + Y(vi);
    pen = true;
    prevT = ti;
  }
  return d;
}

/** 序列里的最大值（null 跳过）；没有 → null */
export function seriesMax(vs) {
  let m = null;
  for (const x of Array.isArray(vs) ? vs : []) if (isNum(x) && (m == null || x > m)) m = x;
  return m;
}

/** 悬停：x 像素 → 最近的点下标（t 在 [t0,t1] 上均匀映射到 0..w）；没有点 → -1 */
export function nearestIndex(ts, x, t0, t1, w) {
  const t = Array.isArray(ts) ? ts : [];
  if (!t.length || !(w > 0)) return -1;
  const at = t0 + (Math.max(0, Math.min(w, x)) / w) * (t1 - t0);
  let best = -1;
  let bd = Infinity;
  for (let i = 0; i < t.length; i++) {
    const dd = Math.abs(t[i] - at);
    if (dd < bd) { bd = dd; best = i; }
  }
  return best;
}

/** 「x 分钟前 / x 秒前 / 现在」 */
export function agoText(t, now) {
  if (!isNum(t) || !isNum(now)) return '';
  const s = Math.max(0, Math.round(now - t));
  if (s < 3) return '现在';
  if (s < 60) return s + ' 秒前';
  const m = Math.floor(s / 60);
  const r = s % 60;
  return m + ' 分' + (r ? ' ' + r + ' 秒' : '钟') + '前';
}

// §16.10 队列。优先使用调度器排位，已结束的按结束时间倒序。
export function queueGroups(tasks = []) {
  const active = [], ended = [];
  const rank = { running: 0, waiting: 1, held: 2 };
  for (const t of tasks) (Number.isInteger(rank[t.state]) ? active : ended).push(t);
  active.sort((a, b) => rank[a.state] - rank[b.state] ||
    (a.position || Infinity) - (b.position || Infinity) || b.priority - a.priority || a.seq - b.seq);
  ended.sort((a, b) => b.ended_at - a.ended_at);
  return { active, ended };
}

export function queueTime(t) {
  const ran = t.started_at != null;
  const seconds = Math.max(0, Math.floor((ran ? t.ran : t.waited) || 0));
  const pad = n => String(n).padStart(2, '0');
  return (ran ? '已运行 ' : '已等 ') + Math.floor(seconds / 3600) + ':' +
    pad(Math.floor(seconds / 60) % 60) + ':' + pad(seconds % 60) +
    (t.rc != null ? ' · 退出码 ' + t.rc : '');
}

export function queueChip(queue, gpu, multiNode = false) {
  if (!queue) return null;
  const card = queue.gpus.find(c => (gpu.uuid && c.uuid === gpu.uuid) ||
    (!multiNode && c.index === gpu.index));
  if (!card) return null;
  const reserved = (queue.config.reserved || []).includes(card.index) || card.state === 'reserved';
  let label = { busy: '外部占用', reserved: '保留', free: '空闲' }[card.state];
  if (card.state === 'task') {
    const owner = queue.tasks.find(t => t.seq === card.task);
    label = '#' + card.task + (owner ? ' ' + owner.name : '') + (reserved ? ' · 已保留' : '');
  } else if (card.state === 'free' && card.usable_in_s > 0) {
    label += ' · ' + card.usable_in_s + ' 秒后可用';
  }
  return { index: card.index, label, reserved };
}

// 作业从没开过队列（没有 state.json，或只有 gpuq start 写的占位）：只显示一行灰字 +「开启队列」，不当成出错。
export function queueNotOpened(q) {
  return !!q && !q.alive && !q.updated_at && !(q.tasks || []).length;
}

export function queueStatus(q) {
  const cfg = q.config || {};
  const cards = (cfg.reserved || []).join(',') || '无';
  return {
    text: !q.alive ? '未运行' : q.daemon.stopping ? '正在停止' : '正常',
    tip: '空闲 ' + (cfg.free_grace_s ?? 60) + ' 秒后可用，等待 ' + (cfg.reserve_after_min ?? 30)
      + ' 分钟后保留空卡，保留的卡：' + cards,
    counts: '运行 ' + (q.queue_running ?? q.tasks.filter(t => t.state === 'running').length)
      + ' · 等待 ' + (q.queue_waiting ?? q.tasks.filter(t => t.state === 'waiting').length),
  };
}
