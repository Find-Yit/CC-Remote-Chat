// 没配置服务器时隐藏只对服务器有意义的界面（docs/SPEC_V2_TUI.md §15.5；用户需求「对于没有配置服务器的用户，
// 不要在左上角显示"当前作业 jobid"这些内容」）。
//
// 「没配置服务器」= 运行时 config.host 为空（开源版默认 host=""、设置里可以填 SSH 主机；私有版默认有 host，界面与以前完全相同）。
// - 侧栏顶部的作业号面板（当前作业 jobid 输入框、「我的作业」、提示文字）：隐藏；
// - 「历史会话」的「服务器 / 本机」切换：隐藏，只看本机（app.js 据 hasServer 选历史的运行位置，不改记住的偏好）；
// - 新建会话对话框的「服务器」运行位置：禁用并提示「在设置里填写 SSH 主机后可用」，默认本机（dialogs.js 用 serverTarget）；
// - 空白页的说明文字换成不提作业号的版本。
// 已有的服务器会话（以前配置过 host、后来清空）照常显示和操作：侧栏行、会话头、项目标题行都不受影响。
// 设置里填上 / 清空 host 后：POST /api/config → SSE event: config → app.js 的 applyConfigUI → 这里立即更新。
// 纯函数（hasServer / serverTarget / emptyText）+ 一个 DOM 函数（applyServerUI），回放自测页第 14n 节直接用。

export const NO_SERVER_HINT = '在设置里填写 SSH 主机后可用';
export const EMPTY_TEXT_LOCAL = '点「新建聊天」在这台 Mac 上开始，或从「历史会话」续接以前的对话。要在服务器（Slurm 作业）上运行，先在设置里填写 SSH 主机。';

/** 是否配置了服务器（config.host 非空） */
export function hasServer(cfg) {
  return !!cfg && typeof cfg.host === 'string' && cfg.host.trim() !== '';
}

/**
 * 新建会话对话框里「服务器」这一项：{ disabled, hint, forced }。
 * 没配置服务器时禁用；但入口明确指定了服务器（服务器项目的「+」、从服务器历史续接）时仍可选（forced），只给提示。
 */
export function serverTarget(cfg, preset = {}) {
  if (hasServer(cfg)) return { disabled: false, hint: '', forced: false };
  const forced = preset.target === 'server' || (typeof preset.jobid === 'string' && preset.jobid !== '' && preset.jobid !== 'local');
  return { disabled: !forced, hint: forced ? '还没有配置服务器（设置里的 SSH 主机），无法在服务器上启动' : NO_SERVER_HINT, forced };
}

/** 历史会话该看哪里：没配置服务器 → 只看本机；否则 = 用户记住的选择 */
export function historyTargetFor(cfg, saved) {
  if (!hasServer(cfg)) return 'local';
  return saved === 'local' ? 'local' : 'server';
}

/** 空白页的说明：没配置服务器时不提作业号；有服务器时 null（保留 index.html 里原来的文字） */
export function emptyText(cfg) {
  return hasServer(cfg) ? null : EMPTY_TEXT_LOCAL;
}

/** 按 config 显示 / 隐藏侧栏里只对服务器有意义的部分。返回 hasServer(cfg)。doc 可注入（回放页） */
export function applyServerUI(cfg, doc = document) {
  const on = hasServer(cfg);
  const root = doc.documentElement;
  if (root) root.classList.toggle('no-server', !on);
  for (const el of doc.querySelectorAll('.job-field, #history-target')) el.hidden = !on;
  const sub = doc.querySelector('#empty-state .empty-sub');
  if (sub) {
    if (sub.dataset.serverText == null) sub.dataset.serverText = sub.textContent;
    sub.textContent = emptyText(cfg) || sub.dataset.serverText;
  }
  return on;
}
