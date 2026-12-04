// 设置弹窗「Codex 协作」一节（通用版 codexd，docs/SPEC_V2_TUI.md §17.8）：
//   - 「本机」/「服务器」（config.host 为空时只显示本机）各一块：codexd 装了没有 / 哪个版本、Codex CLI 的版本；
//     数据来自 GET /api/codex/setup?where=…（后端只 readlink ~/.codexd/bin/codexctl、在登录 shell 里跑一次 codex --version），
//     **只在用户点开这一节时查一次**，不轮询（「重新检查」按钮再查）；
//   - 安装说明：在 claude 里依次输入三条命令，每条有「复制」按钮（copyText；测试里换成桩，绝不碰真剪贴板）。
//     本程序不读 ~/.claude 下的插件信息、不替用户执行这些命令。
import { h, icon, spinner, copyText } from './dom.js';
import { INSTALL_STEPS, setupView } from './codexdata.js';

/** 返回 { el, dispose }。opts = { config, copy（默认 copyText）, toast } */
export function codexSetupSection(api, { config, copy = copyText, toast = () => {} } = {}) {
  const cfg = config || {};
  const wheres = [{ id: 'local', label: '本机', ic: 'laptop' }];
  if (String(cfg.host || '').trim()) wheres.push({ id: 'server', label: '服务器', ic: 'server' });
  let gone = false;
  let loaded = false;
  const boxes = new Map();
  const blocks = wheres.map((w) => {
    const body = h('div', { class: 'cxs-body muted small-text' }, '展开后检查');
    boxes.set(w.id, body);
    return h('div', { class: 'cxs-where', dataset: { where: w.id } }, h('div', { class: 'cxs-where-h' }, icon(w.ic), w.label), body);
  });
  const row = (k, v) => h('div', { class: 'cxs-row' }, h('span', { class: 'cxs-k' }, k), h('span', { class: 'cxs-v ' + v.tone }, v.text));
  const check = async () => {
    loaded = true;
    for (const w of wheres) boxes.get(w.id).replaceChildren(spinner(), ' 正在检查…');
    await Promise.all(wheres.map(async (w) => {
      let res = null;
      let err = null;
      try { res = await api.get('/api/codex/setup?where=' + w.id); } catch (e) { err = e; }
      if (gone) return;
      const box = boxes.get(w.id);
      box.className = 'cxs-body';
      if (err) { box.replaceChildren(h('div', { class: 'cxs-v warn' }, '检查失败：' + ((err && err.message) || err))); return; }
      const v = setupView(res);
      box.replaceChildren(row('codexd', v.codexd), row('Codex CLI', v.cli));
    }));
  };
  const recheck = h('button', { class: 'btn ghost small', type: 'button', title: '再查一次（只读：readlink codexctl、codex --version）' }, icon('refresh'), '重新检查');
  recheck.addEventListener('click', () => { check(); });
  const steps = h('ol', { class: 'cxs-steps' }, INSTALL_STEPS.map((st) => {
    const b = h('button', { class: 'btn ghost small', type: 'button', title: '复制这条命令' }, icon('copy'), '复制');
    b.addEventListener('click', async () => {
      const ok = await copy(st.cmd);
      toast(ok ? '已复制：' + st.cmd : '复制失败', ok ? 'info' : 'error');
    });
    return h('li', null, h('div', { class: 'cxs-cmd' }, h('code', { class: 'mono' }, st.cmd), b), h('div', { class: 'muted small-text' }, st.note));
  }));
  const det = h('details', { class: 'cxs-det' },
    h('summary', null, '安装状态与安装说明'),
    blocks, h('div', { class: 'row' }, recheck),
    h('div', { class: 'field-label cxs-steps-h' }, '安装（在 claude 里依次输入）'), steps,
    h('div', { class: 'muted small-text' }, '每台要用的机器（本机 / 服务器）各装一次。本程序不读 ~/.claude 下的插件信息，也不会替你执行这些命令。'
      + '服务器上的原版 codexd（~/slurm_jobs/codexd）照常可用。'));
  // 只在用户第一次点开时查一次（不轮询）
  det.addEventListener('toggle', () => { if (det.open && !loaded) check(); });
  const el = h('div', { class: 'field cxs-field' }, h('label', { class: 'field-label' }, 'Codex 协作'),
    h('div', { class: 'muted small-text' }, '让 Claude 指挥 Codex（codexd）：在聊天里看 Codex 干活、给它插话；'
      + 'Codex 要执行命令 / 改文件等需要批准时，在 Codex 面板里由你点「批准 / 拒绝」——Claude 和驱动都不能代批。'
      + '沙箱与审批规则跟随你自己的 Codex 配置。'),
    det);
  return { el, check, dispose() { gone = true; } };
}
