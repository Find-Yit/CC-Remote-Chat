// 会话事件回放（GET /api/sessions/<sid>/events）的加载计划（纯逻辑，不碰 DOM / 网络；app.js 调用，node 单测 tests/test_loadplan.py）。
//
//   - 当前要显示的会话单独先加载（urgent），它在加载时后台不开始新的请求、不和它抢带宽；
//     用户点开一个还没加载的会话 = 立即加载（插队，不等队列）；已经在加载的不重复请求。
//   - 其余会话在后台按顺序加载：没退出的按侧栏顺序在前，已退出的按最近活动在后。并发：本机 6，手机远程 2。
//   - 手机远程（REMOTE）：已退出 / 出错的会话不预加载（一个长会话的回放能有几 MB，隧道慢时拖慢所有会话），点开时才加载；
//     它之后经 SSE 收到状态变成没退出（例如在 Mac 上被重新启动）→ 排进后台队列的最前面。
//   - 失败重试：网络错误 / 超时（status 0）/ 408 / 5xx（隧道重建时 Caddy 回 502）按 1 s、3 s、8 s 重试 3 次；401 / 404 等 4xx 不重试。

export const LIMIT_LOCAL = 6;
export const LIMIT_REMOTE = 2;
export const RETRY_DELAYS = [1000, 3000, 8000];

/** 后台加载的并发数 */
export function loadLimit(remote) { return remote ? LIMIT_REMOTE : LIMIT_LOCAL; }

/** 会话已不在运行（已退出 / 出错，与侧栏 isDeadState 相同）：手机远程时不预加载。
 *  error = 启动失败或连接断了且没附着上；之后恢复了状态会变，经 SSE 的 meta 重新排进队列，所以和 exited 一样按需加载 */
export function isDormant(meta) {
  const st = meta && meta.state;
  return st === 'exited' || st === 'error';
}

/** 打开页面时是否预加载这个会话的事件 */
export function prefetches(meta, remote) { return !remote || !isDormant(meta); }

/** 最近活动时间（秒）：last_activity / done_at / created_at 里最大的 */
export function activityOf(meta) {
  let t = 0;
  for (const k of ['last_activity', 'done_at', 'created_at']) {
    const v = Number(meta && meta[k]);
    if (Number.isFinite(v) && v > t) t = v;
  }
  return t;
}

/**
 * 后台加载顺序。rows = 侧栏顺序的 [{sid, meta}]（只含还没加载的；当前会话可以在里面，队列会跳过正在加载的）。
 * → { queue: 要预加载的 sid（没退出的按侧栏顺序，然后已退出的按最近活动、新的在前），deferred: 不预加载、点开才加载的 sid }
 */
export function backgroundPlan(rows, { remote = false } = {}) {
  const live = [];
  const dormant = [];
  (Array.isArray(rows) ? rows : []).forEach((r, i) => {
    if (!r || !r.sid) return;
    (isDormant(r.meta) ? dormant : live).push({ sid: r.sid, t: activityOf(r.meta), i });
  });
  dormant.sort((a, b) => b.t - a.t || a.i - b.i);
  const ids = (list) => list.map((x) => x.sid);
  return remote ? { queue: ids(live), deferred: ids(dormant) } : { queue: ids(live).concat(ids(dormant)), deferred: [] };
}

/** 暂存期间（会话还没加载）收到的信封是否说明它又活了：app/meta 且状态不是退出 / 出错 */
export function revives(env) {
  const d = env && env.data;
  if (!env || env.kind !== 'app' || !d || d.type !== 'meta' || !d.meta || typeof d.meta.state !== 'string') return false;
  return !isDormant(d.meta);
}

/** 这次失败值得重试吗：网络错误 / 超时 / 响应不完整（status 0）、408、5xx */
export function retryable(err) {
  const st = err && typeof err.status === 'number' ? err.status : 0;
  return st === 0 || st === 408 || (st >= 500 && st <= 599);
}

/** 第 attempt 次（从 0 起）请求失败后等多久再试（毫秒）；-1 = 不再重试 */
export function retryDelay(err, attempt) {
  if (!retryable(err) || !(attempt >= 0) || attempt >= RETRY_DELAYS.length) return -1;
  return RETRY_DELAYS[attempt];
}

/**
 * 加载队列：load(sid) → Promise（由调用方负责请求、重试、回放；这里只管顺序与并发）。
 *   urgent(sid)：立即开始（不占后台名额）；正在加载的返回同一个 Promise；在后台队列里的先移出来。
 *   start(sids)：设好后台顺序并开始；任何 urgent 在加载时后台不开始新的请求（已经在跑的照常跑完）。
 *   enqueue(sid, front)：排进后台（已在队列 / 正在加载 → false）。stop()：作废（重新加载 / 重置时），之后什么都不再开始。
 */
export class LoadQueue {
  constructor({ limit = LIMIT_LOCAL, load } = {}) {
    this.limit = Math.max(1, limit | 0);
    this.load = load;
    this.queue = [];
    this.running = new Map();   // sid -> Promise
    this.urgentRun = new Set();
    this.bgRun = new Set();
    this.started = false;
    this.stopped = false;
    this.waiters = [];
  }

  /** 'loading' | 'queued' | null */
  status(sid) {
    if (this.running.has(sid)) return 'loading';
    return this.queue.includes(sid) ? 'queued' : null;
  }

  urgent(sid) {
    if (this.stopped || !sid) return null;
    if (this.running.has(sid)) return this.running.get(sid);
    this.queue = this.queue.filter((x) => x !== sid);
    return this.run(sid, true);
  }

  start(sids) {
    if (this.stopped) return;
    const head = (Array.isArray(sids) ? sids : []).filter((x, i, a) => x && a.indexOf(x) === i && !this.running.has(x));
    this.queue = head.concat(this.queue.filter((x) => !head.includes(x)));
    this.started = true;
    this.pump();
  }

  enqueue(sid, front = false) {
    if (this.stopped || !sid || this.running.has(sid) || this.queue.includes(sid)) return false;
    if (front) this.queue.unshift(sid); else this.queue.push(sid);
    this.pump();
    return true;
  }

  stop() {
    this.stopped = true;
    this.queue = [];
    this.settle();
  }

  /** 后台队列排空、没有请求在跑时 resolve（stop 之后立即 resolve） */
  idle() {
    if (this.isIdle()) return Promise.resolve();
    return new Promise((r) => this.waiters.push(r));
  }

  isIdle() { return this.stopped || (this.started && !this.queue.length && !this.running.size); }

  pump() {
    if (!this.started || this.stopped || this.urgentRun.size) return;
    while (this.bgRun.size < this.limit && this.queue.length) this.run(this.queue.shift(), false);
    this.settle();
  }

  run(sid, urgent) {
    (urgent ? this.urgentRun : this.bgRun).add(sid);
    let p;
    try { p = Promise.resolve(this.load(sid)); } catch (e) { p = Promise.reject(e); }
    p = p.catch(() => {}).then(() => {
      this.running.delete(sid);
      this.urgentRun.delete(sid);
      this.bgRun.delete(sid);
      this.pump();
    });
    // load 同步完成时 then 也是异步的：先登记，回调里再删
    this.running.set(sid, p);
    return p;
  }

  settle() {
    if (!this.isIdle() || !this.waiters.length) return;
    const w = this.waiters;
    this.waiters = [];
    for (const r of w) r();
  }
}
