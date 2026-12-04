// 后台命令（Bash run_in_background）结束的 <task-notification>（纯函数；SPEC §7「后台命令的结束通知」）。
// CLI 2.1.336 真机格式（fixtures/transcript_pasted_bg_2_1_336.jsonl）：
//   <task-notification><task-id>bkt13gx2f</task-id><tool-use-id>toolu_…</tool-use-id><output-file>…/tasks/bkt13gx2f.output</output-file>
//   <status>completed</status><summary>Background command "Wait for any task event" completed (exit code 0)</summary></task-notification>
// 与子代理的通知（summary = Agent "…" completed、带 <result> / <usage>）不同：没有结果、不是子代理，不能显示成「子代理「…」已完成」。

const BG_RE = /^Background (?:command|bash|shell)\s+"([\s\S]*)"\s+(.*)$/i;

/** summary → {desc, exitCode, tail}；不是后台命令返回 null */
export function parseBgSummary(summary) {
  const m = BG_RE.exec(String(summary ?? '').trim());
  if (!m) return null;
  const tail = m[2].trim();
  const ec = /exit code\s+(-?\d+)/i.exec(tail);
  return { desc: m[1], exitCode: ec ? Number(ec[1]) : null, tail };
}

/** 通知是不是后台命令的：summary 是 Background command "…"，或者 tool-use-id 对应的是带 run_in_background 的 Bash 调用（且没有结果）；
 *  tool-use-id 对应的是 Agent / Task 调用时一律不是 */
export function isBgNote(note, tool) {
  if (!note) return false;
  if (tool && (tool.name === 'Agent' || tool.name === 'Task')) return false;   // tool-use-id 是 Agent 调用的 → 子代理（与后端 is_bg_command_note 的判断一致）
  if (parseBgSummary(note.summary)) return true;
  return !!(tool && tool.name === 'Bash' && tool.input && tool.input.run_in_background === true && !note.result);
}

/** 一行文字与语气：{text, tone: 'ok' | 'err' | 'warn'} */
export function bgNoteLine(note, desc) {
  const p = parseBgSummary(note && note.summary) || {};
  const d = String(desc || p.desc || '后台命令').trim();
  const st = (note && note.status) || 'completed';
  const ec = p.exitCode;
  const code = ec != null ? '（退出码 ' + ec + '）' : '';
  if (st === 'killed') return { text: '后台命令已停止：' + d + code, tone: 'warn' };
  if (st === 'failed' || (ec != null && ec !== 0)) return { text: '后台命令失败：' + d + code, tone: 'err' };
  return { text: '后台命令已结束：' + d + code, tone: 'ok' };
}

/** Bash 卡（run_in_background）上的状态文字：「后台已结束（退出码 0）」/「后台失败（退出码 1）」/「后台已停止」 */
export function bgToolStatus(note) {
  const p = parseBgSummary(note && note.summary) || {};
  const ln = bgNoteLine(note, 'x');
  const code = p.exitCode != null ? '（退出码 ' + p.exitCode + '）' : '';
  const head = ln.tone === 'warn' ? '后台已停止' : ln.tone === 'err' ? '后台失败' : '后台已结束';
  return { text: head + code, tone: ln.tone };
}
