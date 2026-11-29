// 新建会话对话框：从项目标题行的「+」打开时，工作目录直接就是项目的目录（docs/SPEC_V2_TUI.md §15.2「+」；
// 用户需求「点击增加新会话的时候，那个地址默认直接就是对应项目的地址，不要让我再去选择」）。
//
// 以前其实已经预填了运行位置、目录与作业号，但对话框和「新建项目」长得一样：可编辑的路径框 + 醒目的「选择文件夹… / 浏览…」、
// 焦点落在路径框里，看上去还要再选一次目录。现在目录显示成只读的「项目：<名字>（完整路径）」，旁边一个「更改…」小链接
// （点了才回到普通的目录输入 / 选择）；焦点在「创建会话」按钮上，回车即可创建。
// 切到另一个运行位置时（那台机器上没有这个项目）回到普通的目录输入；切回来且目录没改过 → 又显示成项目目录。
// 纯函数 fixedDirShown + DOM projectDirView（dialogs.js 的 newSessionDialog 与回放自测页第 14n 节共用）。
import { h, icon } from './dom.js';

/** 只读的项目目录是否显示：入口要求固定（且用户没点「更改…」）、运行位置还是项目的那一个、目录没被改过 */
export function fixedDirShown({ fixed, target, projTarget, cwd, projPath }) {
  return !!fixed && !!projPath && target === projTarget && String(cwd || '').trim() === String(projPath);
}

/** 只读的项目目录：{ el, change }；onChange = 用户点了「更改…」 */
export function projectDirView({ name, path, target, onChange } = {}) {
  const place = target === 'local' ? '本机' : '服务器';
  const change = h('button', { class: 'linklike small-text pd-change', type: 'button', title: '改用别的工作目录（回到普通的目录输入与选择）' }, '更改…');
  if (onChange) change.addEventListener('click', () => onChange());
  const el = h('div', { class: 'proj-dir', role: 'group', 'aria-label': '工作目录（项目「' + name + '」的目录，' + place + '）', title: place + '：' + path },
    icon('folder', 'pd-ic'),
    h('div', { class: 'pd-main' },
      h('span', { class: 'pd-name' }, '项目：' + name),
      h('span', { class: 'pd-path mono' }, '（' + path + '）')),
    change);
  return { el, change };
}
