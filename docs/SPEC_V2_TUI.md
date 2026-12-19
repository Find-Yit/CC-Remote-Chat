# cc-remote-chat v2 规格：驱动**交互式** Claude Code CLI（唯一权威约定）

用户要求：本程序只是"本地可视化 + 远程聊天"，**在官方看来就是用户在使用交互式 Claude Code CLI**，没有任何修改和区别。
（另有"本机"运行位置：驱动这台 Mac 上的交互式 claude，规则见 §9，红线同样适用。）
因此 v2 **彻底放弃** headless（`claude -p` / stream-json / control_request / SDK 协议），改为：在计算节点的 tmux（真实 PTY）里运行**交互式** `claude`，本地只做三件事：**发按键/粘贴文本、读屏幕、只读 Claude Code 自己写的文件**（`~/.claude/sessions/<pid>.json` 与会话 transcript jsonl）。

说明：本文档是开发过程中的设计规格（中文），记录各组件之间的约定与实测到的 CLI 行为，代码注释里的「§x」指本文档章节。v1（headless / stream-json）代码已全部删除。本地 Python **只用标准库**（3.9+）；远端 python3 需 3.8+。前端原生 JS，无构建、无外部资源。

---

## 0. 红线（最高优先级）

1. **绝不**运行 `claude -p`、`--print`、`--input-format`、`--output-format`，绝不发送任何 `control_request`/stream-json，绝不使用 SDK。
2. 启动 claude 的命令行 = `claude` + 用户在界面上**明确选择**的标准交互式参数，白名单仅限：
   `--resume <uuid>`（续接）、`--model <value>`、`--permission-mode <acceptEdits|auto|bypassPermissions|manual|dontAsk|plan>`、`--dangerously-skip-permissions`、`--effort <low|medium|high|xhigh|max>`，以及**仅当用户选择了某个已保存的 API key** 时的 `--settings <HOME>/.cc-remote-chat/keys/<16 位 hex>.json`（路径只能由 node_agent 自己生成并校验 `^<HOME>/\.cc-remote-chat/keys/[0-9a-f]{16}\.json$`；本地/前端传入的 `--settings` 一律拒绝；不用 `--settings '<json>'`）。不选则什么都不加（= 用户平时直接敲 `claude`；选"服务器默认"= 不加 `--settings`，与以前完全一致）。**禁止**任何其它参数（尤其 `--plugin-dir`、`--append-system-prompt`、`--system-prompt`、`--mcp-config`、`--session-id`、`-p`…）。
3. **不注入任何环境变量**：tmux server 由 srun step 启动，环境 = 该 step 的环境（等同用户 `srun --pty bash` 后再开 tmux）。不设置 `CLAUDE_*`、`ANTHROPIC_*`、`HOME` 等（fake 测试模式除外，见 §5）。实测（v2.1.330）启动时设 `ANTHROPIC_AUTH_TOKEN` 环境变量会被 settings.json 的 `env` 覆盖、无效；选 key 一律走上面的 `--settings` 文件（只覆盖 `env.ANTHROPIC_AUTH_TOKEN` / 可选 `env.ANTHROPIC_BASE_URL`，其它设置仍取 settings.json；主会话与子代理都走该 key）。**key 只在 claude 启动时读取**（实测运行中原子替换 `--settings` 文件不生效），所以"换 API" = 以 `--resume <当前 claude_session_id>` + 新的 `--settings` 续接重启（§4.2 restart）。明文 key 绝不进 argv（计算节点共享，`ps` 可见）、env、日志。
4. **不写**本地或远端的 `~/.claude*`、`~/.codex`、任何其它 dotfile。远端运行时痕迹 = tmux 套接字 `/tmp/tmux-<uid>/ccr`、Slurm step，以及（仅当用户选择了 API key 时）node_agent 写的 `~/.cc-remote-chat/keys/<sha256(key+"\n"+base_url)[:16]>.json`：目录 0700（不存在则创建；已存在须属主=本人且权限正好 0700，上级 `~/.cc-remote-chat` 须属主=本人且他人不可写，逐级 `O_NOFOLLOW` 拒绝软链接），文件 `O_CREAT|O_WRONLY|O_TRUNC|O_NOFOLLOW` 0600、拒绝软链接/硬链接，内容**严格**为 `{"env":{"ANTHROPIC_AUTH_TOKEN":<key>[,"ANTHROPIC_BASE_URL":<url>]}}`（写后复核；同一 key+地址复用同一文件，内容一致不重写）。这是 node_agent 唯一允许写的文件。本地数据只在 `~/.cc-remote-chat/`（`api_keys.json`、`session_keys.json` 均 0600）。
   例外（与 Claude Code 无关）：§17 用户在 Codex 面板里点「插话 / 排队 / 打断 / 回答」时，agent 调用用户自己的 `codexctl`（子命令白名单、`--by 用户`），由 codexctl 写 codexd 自己的文件（任务的 `run/ctl/`、`run/answers/`、`decisions.md`、`feed.jsonl` 等）；程序本身不直接写这些文件。
5. **按键只来自用户操作**：程序**绝不自动**回答权限审批、目录信任、AskUserQuestion 等对话框；只有用户在界面上点击后才发送对应按键。例外（都是用户点击某个按钮触发的固定序列）：关闭会话时发送 `/exit`；用户在"切换模型/effort"界面确认后，程序在 `/model`、`/effort` 面板里按方向键导航并按 `s`/Enter；"中断"=Esc；**本机会话里用户在输入框按 ⌘V 粘贴的内容里有图片时按一次 `C-v`**（= 用户在终端里按 Ctrl+V，由 claude 自己读剪贴板，§4.2「图片」）。用户点图片条上某张图片的 × 后，用 ← / → 把光标挪到那张 `[Image #N]` 后面按退格、再整理空格并把光标挪回末尾（= 用户在终端里删掉这一张；每一步都带 guard 就地核对光标位置与图片编号，§4.2 `remove_image`）。本程序与测试**绝不读写系统剪贴板**（浏览器 paste 事件里的 clipboardData 是用户自己按 ⌘V 交给网页的，只用来判断"有没有图片"和显示缩略图，不上传、不落盘）。
   **任何"确认类"按键（提交输入框的 Enter、对话框选项的 Enter、面板的 s/Enter、Shift+Tab）都先核对最新屏幕，并带 `guard` 让 agent 在 send-keys 前就地重抓屏复核**（§2 `keys`）；核对不通过就一个键都不按、返回 409，绝不把 Enter 打进刚弹出的对话框。
6. `/model`、`/effort` 的确认**按面板提示行决定**（绝不盲按）：提示行含 `s to use this session only` → 仅本会话按 `s`（默认）；只有 `Enter to use this session only`（实测 `/effort` 面板在 max 档，无 `Enter to save`）→ 仅本会话按 Enter（CLI 明示的"仅本会话"）；用户明确点"保存为默认"→ 提示行必须含 `Enter to save` 才按 Enter，否则 409 `save_unsupported`；其它提示行一律 409 `unexpected_panel`。**绝不发 Tab**（`/effort` 面板的 Tab = 切换 Ultracode）。

---

## 1. 已实测的远端事实（fixtures 见 §6）

- 远端拓扑：`ssh <host>`（`~/.ssh/config` 里的主机别名，在「设置」里填写）→ `srun --jobid=J --overlap` 进入作业所在的计算节点；登录节点需要 `srun`/`squeue`/python3，计算节点需要 `claude` 与 `tmux`。claude 只在计算节点运行。
- 计算节点 tmux：同一作业的所有 step 必须用**同一个 tmux 二进制**（不同版本连不上同一 server，报 `server exited unexpectedly`）。解析顺序：`$HOME/.local/x86_64/bin/tmux`（自己编译的 tmux 放这里）存在则用之，否则 `bash -lc 'command -v tmux'`。所有 tmux 调用一律 `-L ccr -f /dev/null`。
- `/tmp` 在同一作业的不同 step 之间共享（套接字可见）。
- **keeper 模式已实测可行**：从登录节点 `setsid nohup srun --jobid=J --overlap -n1 -N1 -J ccr-keeper bash -c '<T> new-session -d -s _ccr_keeper "sleep 2147483647"; while <T> has-session -t _ccr_keeper 2>/dev/null; do sleep 15; done' </dev/null >/dev/null 2>&1 &` 启动后，ssh 断开 step 仍在；另一个 step（agent）用同一 tmux 能 `ls`/`new-session`，**新会话的进程属于 keeper step 的 cgroup**，agent/ssh 断开不影响 claude；`kill-server` 或杀掉 `_ccr_keeper` 会话后 keeper step 自行结束（无需 scancel）。
- 这个集群的 `scancel <step>` 即使成功也可能打印 `Invalid job id specified`：一律以 `squeue -h -s -j J -o '%i|%j'` 的结果为准。
- 交互式 claude 进程：tmux `pane_pid` 是包装进程，真正的 claude 是其**子孙进程**；`~/.claude/sessions/<claude_pid>.json` 形如
  `{"pid":3452243,"sessionId":"59dd443a-…","cwd":"/home/demouser","kind":"interactive","entrypoint":"cli","status":"idle|busy|waiting",…}`（waiting = 正在等审批/对话框）。按 pane 进程树（`pgrep -P` 递归或 /proc）找。
- transcript：`~/.claude/projects/*/<sessionId>.jsonl`；条目类型很多（user/assistant/system/attachment/mode/permission-mode/file-history-snapshot/api-request*…），渲染只需 `user`、`assistant`、`system`（且非 `isSidechain`、非 `isMeta`）。**只在消息完成后写入**（无逐字）。
- **逐字回显**：交互界面会把正在生成的文字逐行刷到屏幕上（实测 0.3–0.5s 一行），状态行形如 `✢ Schlepping… (5s · ↓ 175 tokens · thinking with low effort)`，底部提示行含 `esc to interrupt` 表示忙。以 ~250ms 频率 `capture-pane` 即可实现近似逐字的"实时草稿"。
- 启动时在 home 目录会出现**信任目录**对话框（默认光标在 `No, exit`；home 目录选 Yes 仅本次有效）。程序必须原样展示给用户选择。
- 屏幕布局（宽 200 高 50）：上方是会话内容（`❯ <用户消息>` 回显、`● ` 开头的助手/工具行、两空格缩进续行、`⎿` 工具结果行、`✻ Baked for 9s · done …` 每轮结束），下方是输入框（两条 `────` 横线之间以 `❯` 开头），再下是状态栏（用户自定义 statusline，如 `[Haiku 5.5 · 1M · effort:low]`）和模式行（`⏵⏵ auto mode on (shift+tab to cycle)`，忙时追加 ` · esc to interrupt`）。对话框出现时，输入框位置被对话框（`────` 或 `▔▔▔▔` 开头的区域）取代。
- 对话框样例（全部在 fixtures 里，务必逐个对照）：
  - 权限（Bash）：`Bash command` / 描述 / `╌╌╌` 包围的预览 `touch /tmp/…` / `Do you want to proceed?` / `❯ 1. Yes` `2. Yes, and always allow access to /tmp from this project` `3. Yes, and switch to auto mode · …` `4. No` / `Esc to cancel · Tab to amend`。
  - 权限（Write）：`Create file` / 文件名 / 预览 / `Do you want to create X?` / `1. Yes` `2. Yes, and switch to accept edits …`（可能折行）`3. No`。按数字键立即选择（实测按 `3` = No 生效）。
  - **权限（CLI 2.1.353，2026-12-19 本机真机 haiku 200×50，`fixtures/tui_screens_cli_2_1_353.ndjson`）**：
    - 提示行改成**小写** `tab to amend · esc to cancel`（光标不在 Yes / No 上、或正在输入说明时只有 `esc to cancel`）；版式其余不变，屏幕最后一行就是提示行。
    - **内置安全检查**（transcript 的 `permissionDecision.reasonCode = "safetyCheck"`，如 `circuitBreaker = "dangerousRemoval"`：`rm -rf *` 落在工作目录或其祖先上、`cd` 之后看不出删的是什么）：**bypass 模式也弹**。预览下边框之后一个空行、`│ Dangerous rm operation on working directory or its ancestor: /…/pv/*`（原因）；**主代理**的框还有一行每秒倒数的 `⚠ Claude Code will automatically block this request in 1:49, to avoid holding up an unattended session`，约 2 分钟后 CLI 自动拒绝（`Did not run 1 call` / `Not run · permission denied` / `│ Reason: Permission for this command was denied by a built-in Claude Code safety check`，`safety_autoblocked`）。
    - **后台子代理**触发时标题是 `Bash command · from the general-purpose agent`，没有倒数，提示行 `tab to amend · ctrl+x ctrl+k twice to stop background agents · esc to cancel`。
    - **框比终端高**（例如 8835 字符的 python heredoc，heredoc 正文前面带 `│ ` 栏）：顶部（上横线、标题、描述、预览的上 `╌` 边）**被挤出屏幕**，tmux 历史里也没有（CLI 重绘时清掉了）；第一行就是预览中间的某一行，只看得到预览的下 `╌` 边、原因、倒数、问题、选项；选项与提示行之间多一行 ` ↑ 38 more lines`（上面藏掉的行数，替换了原来的空行）。Tab / ↑↓ 照常，画面里的预览不动。
  - AskUserQuestion：`☐ 颜色偏好` / 问题 / `❯ 1. 红色`（下一行缩进描述）`2. 蓝色` `3. Type something.` / `────` / `4. Chat about this` / `Enter to select · ↑/↓ to navigate · Esc to cancel`。
  - AskUserQuestion（**CLI 2.1.346 起**，2026-12-14 真机，`fixtures/tui_screens_ask_2_1_346.ndjson`）：版式整个换了——`Ask · 偏好`（一个问题）或标签行 `Ask  水果 ✔   宠物   Submit`（多个问题；答过的带 ✔，当前标签是反显、纯文本里看不出来）/ 问题（缩进两格）/ `❯ 1. 猫`（下一行缩进描述）`2. 狗` `3. Type something else` / `↑/↓ to navigate · enter to select · esc to cancel`（小写）。没有 `Chat about this`，也没有下边框。
    - 自由输入项：光标移上去就是行内输入框（`Type something else` 变成占位文字，提示行变成 `… · enter to submit · ctrl+g to edit in VS Code · …`），打字 / 粘贴（bracketed paste，多行也行）直接替换这一行的文字，Enter 提交。
    - 多选题：选项前有 `[ ]` / `[✔]`，**Enter 和 Space 都是勾选 / 取消**；最后一行是不带编号的 `Next`（多题）或 `Submit`（只有一题），光标可以停在上面（`❯    Next`）。在自由输入项里打字会自动勾上，Enter = 确认、光标移到 Next / Submit。
    - 多题：单选题 Enter 直接答这一题并换到下一个标签；←/→ 切换标签；最后的 Submit 标签页 = 各题答案（`水果:  苹果, 香蕉, 芒果`）+ `1. Submit answers` `2. Cancel`。
    - 解析（`tui_parse._parse_ask`）：`kind=question`、`style=ask`、`header`（一题）/ `tabs=[{label, done}]`（多题，`title` = 标签名用 ` / ` 连起来、不含 ✔，勾选不改变指纹）、`multi`、选项的 `checked`、`free_text`（label 以 `Type something` 开头）、末尾的 Next / Submit 是 `n=null`、`action=next|submit` 的选项；Submit 页 `review` = 答案行、`question=""`。
  - 信任目录：无编号选项 `❯ No, exit` / `Yes, I trust this folder` / `Enter to confirm · Esc to cancel`。
  - `/model`：`▔▔▔` 下 `Select model` / `Your pick is the default for new sessions…` / `↑ 2 more` / `3. Fable 5.1   Custom Fable model (claude-fable-5-1[1m])` / `4. Sonnet   Sonnet 5.5 · …`（描述可折行）/ `❯ 5. Haiku ✔   Haiku 5.5 · …` / `↓ 1 more` / `○ Low effort ←/→ to adjust`（按 → 变 `◐ Medium effort (default)`）/ `s to use this session only · Enter to save · Esc to cancel`。列表**只显示可视窗口**，需用 ↑/↓ 滚动收集全部行（完整列表实测为：Default (recommended)、Opus 5.5、Fable 5.1、Sonnet、Haiku、Fable 5.2 (1M)）。
  - `/effort`：`Effort` / `Faster … Smarter` / 滑杆 `─▲───…` / `low  medium  high  xhigh  max` / `Ultracode  off  Tab to toggle` / `←/→ to adjust · s to use this session only · Enter to save · Esc to cancel`。▲ 的列位置对齐到下方档位名。**移到 max 时（2026-11-22 Opus 5.5 实测）**：上方多一行 `May use excessive tokens resulting in long response times or overthinking. Use sparingly for the hardest tasks.`，提示行变成 `←/→ to adjust · Enter to use this session only · Esc to cancel`（没有 s，也不能保存）。
  - `/model` 面板的 effort 行（实测）：`○ Low effort` / `◐ Medium effort` / `● High effort` / `◉ xHigh effort` / `◈ Max effort`（后接 `←/→ to adjust`；图标会变，解析不依赖图标；`xHigh` 大小写混合，整体识别，不能只取最后一个词当成 high；识别不了 level=null）；Max 时同样多一行警告，但**提示行不变**（仍可 `s` / `Enter to save`）。
  - slash 补全（实测）：输入框里是 `/model` 时补全列表在上横线之上，第一项高亮 `  ❯ /model   Switch model (currently …)`，其余项四个空格缩进（`/auto-mode-setup`、`/code-review`、`/effort`…）；`/exit` → 高亮 `❯ /exit   Exit the CLI`；`/effort` → 高亮 `❯ /effort   Set the model's effort level`。此时按 Enter 执行的是**高亮项**。
  - 作业结束后：`srun: error: Slurm job 276403 has expired`、`srun: Check SLURM_JOB_ID environment variable. Expired or invalid job 276403`；`squeue -h -j J` 报 `Invalid job id specified` 或无输出。
  - 中断后：`⎿  Interrupted · What should Claude do instead?`；Esc 取消对话框后会出现 `⎿  Cancelled` 或 `Declined to answer…`。
  - 粘贴：`tmux load-buffer` + `paste-buffer -p`（bracketed paste）多行进入输入框且不提交；之后单独发 Enter 提交。
  - **图片（CLI 2.1.332 macOS 真机，2026-11-25，`fixtures/image_paste/`、`fixtures/tui_screens_images.ndjson`）**：用与 node_agent 完全相同的粘贴方式（`load-buffer` + `paste-buffer -p -d`）把**图片文件路径**单独粘贴一次，输入框立即显示 `[Image #N]`（png / jpg / gif / webp、大写 `.PNG`、cwd 之外的文件、隐藏目录里的文件、`$TMPDIR/TemporaryItems/NSIRD_screencaptureui_*/截屏… .png` 这类截屏缩略图路径都可以；不需要读文件的权限框）。`N` 在整个 claude 进程里递增、不随消息重置；连续两张之间 CLI 自己补一个空格（`[Image #2] [Image #3]`），跟在文字后面不补（`比较两张图：[Image #2]`）；退格整块删掉占位。**识别条件**：整段粘贴就是一个存在的图片文件（路径里有未转义的空格也行），或多个用空格分隔、按终端拖放写法反斜杠转义（`my\ shot.png`、`a\ \(1\)\&b.png`、`截屏2026-11-25\ 21.00.00.png`）或加引号的路径；**路径 + 文字放在同一次粘贴里、换行分隔的多个路径、不存在的文件、非图片扩展名（`.txt`）都只是普通文字**。所以发图片必须"每个路径单独粘贴一次，文字另外粘贴"。提交后 transcript 的用户条目 `content = [{type:text, text:"[Image #1] 文字"}, {type:image, source:{type:base64, media_type:"image/png", data}}…]` + `imagePasteIds:[1]`，紧接一条 `isMeta` 的 `[Image: source: <路径>]`；屏幕回显 `❯ [Image #1] 文字`，下面每张一行 `  ⎿  [Image #1]`。只有图片的消息文字块就是 `[Image #20]`。忙时同样可以粘贴，按 Enter 进入排队（`❯ [Image #18] 文字` + `⎿  Queued · ctrl+x ctrl+s to send now`），之后照常带图片发出。haiku 能正确说出测试图里的颜色与单词。**光标与删除单张（2026-11-25 真机，`fixtures/image_paste/caret_probe.json`）**：CLI 把（隐藏的，`cursor_flag=0`）终端硬件光标停在输入框插入点上，tmux `#{cursor_x} #{cursor_y}` 准确（中文两列宽、多行都对得上；代码里是 Ink 的 cursor declaration，经典渲染器同样停放，但只实测了本机会话实际用的 fullscreen 渲染器）；← / → 在 `[Image #N]` 上**整块跳**、空格和其它字符一步一个（`[Image #1] [Image #2] [Image #3]` 光标在末尾 34 列，连按 ← 依次到 24/23/13/12/2/2，→ 反之）；Home / End / Ctrl+A / Ctrl+E 到本行行首 / 行尾（多行时只到本行），本行行首按 ← 到上一行行尾；光标紧跟在 `[Image #N]` 后按退格 = 整块删掉这一张，**两边的空格都留着**（`[Image #1]  [Image #3]`，再退格一次删掉多出来的空格），**编号不重排**（之后新图片是 #4）；光标被挪到中间时粘贴图片路径会插在光标处且不补空格（`[Image #1][Image #4] [Image #3]`），所以删完要把光标挪回末尾；删掉中间那张后再发送，transcript 里只有剩下的 image 块、`imagePasteIds:[5,7]`，haiku 只说出剩下两张的颜色。状态栏提示 `Tip: Use ctrl+v to paste images from your clipboard`（Ctrl+V 读剪贴板图片；为了不碰剪贴板，真机未测 Ctrl+V，由 fake 仿真）。
  - **补全与任务清单（CLI 2.1.332 macOS 真机，2026-11-28，haiku）**：空输入框只输入 `/`：补全列表在上横线之上、每屏 4–5 项，高亮 `  ❯ /dataviz …`，按 ↓ 循环，共 85 项（内置命令按字母序，随 CLI 附带的 skill、用户 skill、插件命令 `/claude-hud:setup` 说明前缀 `(claude-hud)`；用户 skill 是软链接的也列出）；长说明折到下一行、缩进到说明列（`fixtures/cli_2_1_332/slash_popup_*.txt`）；Esc 关闭列表但留下 `/`。输入 `@`：列出文件（`    + 文件名`）和可 @ 的代理（`    * claude (agent)  说明`）；粘贴 `看看 @a.txt`（光标在末尾）后出现 `    + a.txt` 补全，末尾补空格后消失，`@a.txt 后面还有字` 不出现。任务清单工具只对部分模型开放：Haiku 5.5 的工具里没有 TodoWrite / Task*；Haiku 4.5 有 TaskCreate / TaskUpdate / TaskList / TaskGet（延迟加载，第一次用错参数被拒后 ToolSearch 取回 schema），transcript 见 `fixtures/transcript_tasks_2_1_332.jsonl`；屏幕上 CLI 在 spinner 下画 `⎿  ◻ / ✔ 任务`，模式行多 `ctrl+t to hide tasks`（`fixtures/cli_2_1_332/tasks_panel_busy.txt`）。
  - **权限框的「附带说明」与底部子代理列表（CLI 2.1.332 macOS 真机，haiku，2026-11-28，`fixtures/cli_2_1_332/amend_*.txt`、`agents2_*.txt`、`amend_cursor.json`、`amend_transcript.jsonl`）**：
    - 权限框（Bash / Write 都一样）：只有第一项 `Yes` 与最后一项 `No` 能附带说明。光标在这两项上时提示行是 `Esc to cancel · Tab to amend`，在 `Yes, and always allow …` / `Yes, and switch to auto mode …` / `Yes, and switch to accept edits …` 上只有 `Esc to cancel`（按 Tab 没反应）。按 Tab → 该项变成 `❯ 1. Yes, and tell Claude what to do next`（No：`No, and tell Claude what to do differently`）：`Yes, ` 之后是**灰色占位文字**（纯文本里与真文字无法区分；终端硬件光标停在 `Yes, ` 之后，x=11），提示行变成 `Esc to cancel`。粘贴（`paste-buffer -p`）的文字替换占位：`❯ 1. Yes, 请在回复开头先写「收到说明A」`，光标停在文字末尾；超过一行时续行缩进对齐到说明起始列。再按 Tab 收起（变回 `1. Yes`，**文字保留**，下次 Tab 原样恢复）；Ctrl+U 只删光标所在的一个**显示行**；上下移动离开该项时空说明丢弃、有文字的保留（`  1. Yes, BBB`，回到该项又处于输入状态）。**Esc 在输入说明时也是取消整个对话框**（= 拒绝 + `Interrupted · What should Claude do instead?`），不是"退出输入"。
    - Enter 的结果：**Yes + 说明** = 工具照常执行，屏幕在 `Ran 1 shell command` 之后回显 `❯ <说明>`，transcript 是同一条 user 条目 `content=[tool_result, {type:text, text:<说明>}]`（带 `permissionDecision:{decision:accept, source:user_temporary}`），Claude 接着回复；**No + 说明** = 不执行，屏幕 `Not run · rejected`，tool_result `is_error` 文字为 `The user doesn't want to proceed with this tool use. The tool use was rejected (…). To tell you how to proceed, the user said:\n<说明>`（`toolUseResult` 是同一段文字前加 `Error: `），**这一轮不中断**、Claude 读到说明后接着回复（与普通 No 的中断标记不同）。
    - 底部子代理列表：输入框为空时提示 `· ↓ to manage`，按 ↓ 进入列表（main 选中、提示 `↑/↓ to select`）；**有后台 shell 时第一次 ↓ 先聚焦模式行上的任务胶囊**（`⏵⏵ auto mode on · 2 shells · enter to view tasks`），再按 ↓ 才进列表。输入框有一行文字时 ↓ 同样进列表，文字原样保留。↑/↓ 移动（最后一行再 ↓ 不动）；选中某个子代理时提示 `enter to view · x to stop · ctrl+x ctrl+k to stop all agents`；**按 x 立即停止、没有确认**：行变成 `stopped · 1m 9s · …`、提示 `enter to view · x to clear`（再按 x 从列表清掉、选中回到 main）；焦点留在列表上；主会话随后收到 `<status>killed</status>` 通知开始新一轮。列表里的描述**过几秒会被 CLI 换成 AI 生成的进度摘要**（`Running first 20-second sleep step`，不写进任何文件），后台 shell 时是 `waiting on 1 shell · 丙数数 · since 9:20`；顺序 = 启动顺序。Esc = 回到输入框（不中断回复，输入框文字保留；CLI 快捷键表：Footer 上下文的 Escape 是 `footer:clearSelection`，x 是 `footer:close`）。`← for agents` 是空闲时的提示，按 ← 只是让它消失。
    - Ctrl+X Ctrl+K（Chat 上下文的 `chat:killAgents`）：第一次在输入框上方右对齐显示 `Press ctrl+x ctrl+k again to stop background agents`（约 3 秒），3 秒内再按一次停止全部后台子代理（行都变成 `stopped`，transcript 写 `system agents_killed` + `Background agent "X" was stopped by the user.`）；没有后台子代理时显示 `No background agents running`。与 node_agent 相同地分两次 send-keys（间隔 40ms）一般能识别，实测有一次第一下没反应（画面不变）。

---

## 2. 远端组件：node agent

`ccr/node_agent.py`：**独立脚本**（不 import ccr 包），源码经 zlib + base64 作为 `python3 -I -u -c <BOOT> <b64>` 的参数传给计算节点执行（`agent_link.AGENT_BOOT` 解开后在 `__main__` 里 exec，并把 `sys.argv` 复原成 `["-c"]`；2026-12-03 起，原样传会超过单个参数 128 KiB 的上限，同 §16.2）；本地 fake 模式直接 `python3 -I -u ccr/node_agent.py`。只用标准库、兼容 3.8+。除 `start` 带 `api_key` 时写的 `~/.cc-remote-chat/keys/<指纹>.json`（§0.4）外**不写任何文件**（源码测试：只有 `_open_private_dir`/`write_key_file` 可以出现 mkdir/O_CREAT/O_WRONLY/fchmod 等写操作）。stdin EOF 或 90s 未收到任何请求（含 `ping`）时退出。

协议：stdin/stdout 每行一个 JSON。
- 请求 `{"id":int,"op":str,...}` → 响应 `{"id":int,"ok":true,"result":...}` 或 `{"id":int,"ok":false,"error":"中文说明"[,"code":"guard|tmux_busy"]}`
- 事件（无 id）`{"ev":str,...}`

ops：
- `hello` → `{"node","slurm_node","tmux_path","tmux_version","server_alive":bool,"home","sessions":[名称…]}`（`slurm_node` = 只读的 `SLURMD_NODENAME`，多节点作业钉节点用）
- `ping` → `{}`
- `list` → `[{"sid","name","pane_pid","pane_dead":bool,"exit_status":int|null,"claude_pid":int|null,"session":{sessionId,status,cwd,kind,entrypoint}|null}]`（只列 `ccr-` 前缀会话）。只有 tmux **确定**报 `no server running` / `error connecting to …(No such file|Connection refused)` 才返回 `[]`；超时等暂时失败报错（code `tmux_busy`），不能让本地把仍在运行的会话误判为已退出。`stop_keeper` 同理。
- `start` `{"sid","cwd","args":[...],"api_key"?:str,"base_url"?:str}`：校验 sid `^s[0-9a-f]{12}$`、cwd（`~` 展开为 home，必须是已存在目录）、args 白名单（§0.2，逐项精确校验，值用正则；**args 里的 `--settings` 一律拒绝**）；会话名 `ccr-<sid>` 已存在则报错。
  可选 `api_key`（`^[A-Za-z0-9._-]{8,256}$`）/ `base_url`（`^https?://[A-Za-z0-9.-]+(:[0-9]{1,5})?(/[A-Za-z0-9._~/-]*)?$`，≤200，只能与 api_key 同时给）：明文只在这条 stdin JSON 请求里，绝不进 argv/env/日志/错误信息。agent 按 §0.4 写 key 文件（内容已一致则复用），再追加 `--settings <该绝对路径>` 并以 `allow_settings` 重新逐项校验（值必须匹配 `^<HOME>/\.cc-remote-chat/keys/[0-9a-f]{16}\.json$`）。不给 api_key = 与以前完全一致（不碰任何文件、不加 `--settings`）。执行
  `tmux -L ccr -f /dev/null new-session -d -s ccr-<sid> -x 200 -y 50 -c <cwd> bash -l -i -c 'exec claude "$@"' claude <args…>`（多参数形式，不经 shell 拼接；**登录 + 交互式** bash = 用户在终端里登录后敲 claude：~/.profile → ~/.bashrc 完整执行。审计实测：用户的 ~/.bashrc 对非交互 shell 提前 return，conda 初始化在其后，以前的 `bash -lc` 让 Bash 工具拿到 /usr/bin/python 而非平时的 conda python）；随后 `set-option -t ccr-<sid> remain-on-exit on`、`history-limit 10000`。返回 `{"pane_pid"}`。前提：server 已由 keeper 启动（`hello.server_alive`），否则报错"tmux 常驻进程未启动"。`-c` 的值会被 tmux 做 format 展开、以 `;` 结尾会被当成命令分隔符：传入前 `#`→`##`、结尾 `;`→`\;`（实测本机 tmux 3.6a 可得到字面路径）。start 前先丢掉该 sid 旧的监视状态（同 sid 重启时不会沿用旧屏幕缓存、也不会再发旧代际的 exited）。
- `paste` `{"sid","text","enter":bool}`：`load-buffer -b ccrp-<sid> -`（text 走 stdin）→ `paste-buffer -p -d -b ccrp-<sid> -t ccr-<sid>`；enter 为真时 sleep 0.08 再 `send-keys Enter`（本地已不再使用 enter=true，见 §4.2 send_message）。text ≤ 200000 字符，禁止 NUL。
- `keys` `{"sid","keys":[...],"guard"?:{...}}`：每个键必须在白名单：`Enter Escape Up Down Left Right Tab BTab BSpace Space C-c C-u C-b C-x C-s 1 2 3 4 5 6 7 8 9 s y n`（`C-b`/`C-x`/`C-s` 见 §11）；逐个 `send-keys`，间隔 40ms。最多 40 个。
  给了 `guard` 时，send-keys **之前**先 `capture-pane` 就地复核，不通过就一个键都不按、返回 `code:"guard"`：`lines:[行…]`（这些行仍在屏幕上）；`input_box:true`（输入框在屏幕底部：两条顶格 `────` 之间 `❯` 开头，下横线之后只有 ≤4 行状态栏/模式行（子代理列表行不计），且没有编号选项/`Esc to cancel`/`Do you want to` 等对话框内容）；`input_nonempty:true`；`popup:"/cmd"|null`（输入框上方 slash 补全列表没出现，或高亮项正好是它）；`tail:{n,sha1}`（屏幕最后 n 行 = 对话框区域的 sha1 没变，即对话框没被换成另一个；算 sha1 前先把 CLI 2.1.353 自动拒绝的每秒倒数 `⚠ … automatically block this request in 1:49, …` 里的时间换成固定占位（`G_COUNTDOWN_RE`，与 `tui_parse.GUARD_COUNTDOWN_RE` / `guard_tail_sha1` 逐字一致，单测逐帧比对），否则用户点「Yes」时倒数刚好跳一下就会 409；这一行别的字、原因、选项、光标变了仍然失败）；`hint:"background"|"send_now"`（输入框在底部、且其上方此刻仍有该 CLI 提示行；**白名单**：只接受这两个固定 id，整行匹配固定写法，不接受任意正则，见 §11）；删除单张图片用（都要求 `input_box`）：`input_images:[N…]`（输入框里的 `[Image #N]` 编号按顺序正好是它）、`cursor_image:N`（终端光标在输入框文字区里、紧跟在 `[Image #N]` 后面）、`cursor_space:true`（光标前一个字符是空格）——带 `cursor_*` 时 agent 用**同一条 tmux 命令**先 `display-message -p '#{cursor_x} #{cursor_y}'` 再 `capture-pane -p`（不带 `-J`：行号 = 终端行号）复核，规则与 `tui_parse.input_caret` 逐字一致。复核前 agent 先按 `screen_lines` 规范化（rstrip、NBSP→空格、去掉末尾空行、裁掉右侧 diff 面板，见 §4.1），与 `tui_parse.screen_lines` 逐字一致（session 的 tail sha1 与 `guard.lines` 都按它计算；单测逐帧比对两份实现）。
- `capture` `{"sid","history":int=0,"cursor":bool=false}` → `{"text"}`（`capture-pane -p -J`，history>0 时加 `-S -<n>`）；`cursor:true`（不能与 history 同用）→ `{"text","cursor":{"x","y"}}`：同一条 tmux 命令里读光标 + 不带 `-J` 抓屏（删除单张图片时定位输入框里的光标）
- `watch` `{"sid","on":bool}`：开/关该会话的监视循环（一个后台线程统一轮询所有被监视会话）；`on:true` 总是换成全新的监视状态（立即发首帧、transcript reset）：
  - 屏幕：忙（屏幕含 `esc to interrupt` 或 session.status==busy）或最近 3s 有变化时每 250ms 抓一次，否则每 1s；内容变化才发 `{"ev":"screen","sid","text","ts"}`。
  - session json：变化时发 `{"ev":"session","sid","data":{pid,sessionId,status,cwd,kind,entrypoint}}`。
  - transcript：根据 sessionId 定位文件（sessionId 变化时切换，如 `/clear`），只发**完整行**，过滤为 `type∈{user,assistant,system}` 且非 `isSidechain`；**先把大图片换成引用（§10.1）**，再把超过 20000 字符的字符串截断并加 `"truncated":true`；`{"ev":"transcript","sid","session_id","entries":[...],"reset":bool}`（首次/切换文件时 reset=true 并从头发送，每批 ≤ 300 条）。
  - 子代理（subagent）：主 transcript 找到后，监视同目录下由已知 sessionId 推出的 `<sessionId>/subagents/`（实测 CLI v2.1.330：`agent-<agentId>.jsonl` 条目带 `isSidechain:true`、`agentId`；旁边 `agent-<agentId>.meta.json` 形如 `{"agentType","description","toolUseId","model","requestShape","finished",…}`）。
    - 路径约束：`<sessionId>` 与 `subagents` 两级都必须是真实目录（lstat，软链接即放弃）；只列名字匹配 `^agent-[A-Za-z0-9_-]{1,64}\.(jsonl|meta\.json)$` 的普通文件（不跟随软链接，读取用 `O_NOFOLLOW` + fstat 普通文件校验）；不读其它任何路径，**不写任何文件**。
    - 跟踪最近活动（mtime）的最多 50 个；目录每 2s 扫描一次；未结束的子代理随会话 tick（0.25s/1s）检查 lstat 签名变化后增量读取，已结束（meta.finished=true 且已读完）的只在扫描时检查。
    - jsonl 只转发**完整行**、`type∈{user,assistant}`、非 `isMeta`（attachment / api-request-shape / api-request-blob / api-request 等一律不传）；字符串 > 20000 截断并 `"truncated":true`，整条序列化仍 > 256KB 时字符串再截到 2000/200；每次每个子代理最多读 4MB、每批 ≤ 300 条。meta.json ≤ 64KB，只转发标量字段（字符串截 2000），内容变化才随事件重发。
    - 事件 `{"ev":"subagent","sid","session_id","agent_id","meta":{…}|null,"entries":[...],"reset":bool}`：每个子代理首次（及 jsonl 被截断重写）时 reset=true 并从头发送；`meta` 只在首次/变化时给出，否则为 null。主 transcript reset（首次 / 换 sessionId / 重写）时子代理跟踪一并清空并从头重发（因此断线重连、重新 watch 后都会完整重发）。
  - pane 死亡或会话消失：`{"ev":"exited","sid","exit_status","pane_pid"}`（`pane_pid` = 代际信息）并停止监视该会话。`list-panes` 只有确定 server 不在才算"会话消失"；超时等暂时失败连续两次才算（本地还会再 list 核实）。期间已被 kill/start/watch 换掉的旧监视状态不再发 exited。
- `kill` `{"sid"}` → 先停监视（自己 kill 的不再发 exited），再 `kill-session -t ccr-<sid>`（不存在不报错）
- `stop_keeper` → 若已无 `ccr-` 会话则 `kill-session -t _ccr_keeper`（server 随之退出，keeper step 自行结束），返回 `{"stopped":bool,"remaining":n}`
- `blob` `{"sid","ref","session_id"?}` → `{"media_type","data"}`：按图片引用重读 transcript 的那一行、校验 hash 后返回原始 base64（只读，见 §10.1）。
- `file_stat` `{"paths":[≤200],"cwd"?}` → `{"home","results":[{path,abs,real,exists,type:"file|dir",size,mtime,sig:[size,mtime_ns,dev,ino],root,readable,reason}]}`；`file_read` `{"path","root","max_size","offset"=0,"length","sig"?}` → `{real,size,mtime,sig,offset,data(base64)}`，`sig` 与当前一致时只回 `same:true`（不传内容）。服务器文件预览 / 下载用（§10.10），**只读**：路径只接受绝对路径 / `~/…` / 相对 cwd，**拒绝任何 `.` / `..` 段**与控制字符；任何以 `.` 开头的段、`~/Library`、`/dev` `/proc` `/sys` `/private/var/db` `/var/root` `/Library/Keychains` 等一律拒绝（字符串预检 + `(st_dev, st_ino)` 逐级比对，请求路径与 realpath 都查）；只读普通文件（目录只 stat 不列，设备 / FIFO / 套接字拒绝）；`file_read` 要求 realpath 在 `root` 内（按身份），`root` 是宽泛目录时只能是文件本身；`O_RDONLY|O_NOFOLLOW|O_NONBLOCK` 打开后 fstat 必须仍是同一个普通文件（不是 → 409），再按打开后的真实路径（Linux `/proc/self/fd/N`、macOS `F_GETPATH`）复核一遍；文件大小 > `max_size` → 413；`EACCES/EPERM` → 403「没有读取权限」；每次最多读 4MB。策略拒绝 / 不存在 / 过大不当作 agent 错误，回 `{"status","reason"}`（本地据此给 HTTP 状态）。`root` 与 cap 根目录同一规则（`FileCtx.root`，与本机 `root_for` 一致；宽泛目录另加集群常见的 `/scratch` `/data` `/mnt` `/srv` `/work` `/media` `/root`）。两个 op 与 blob 一样在独立线程执行，但用**另一组**信号量（最多 2 个并发），预览 / 下载不挤占图片；排队上限与 blob 共用。不写任何文件。

**停止子代理用的按键与 guard（§4.2「子代理：停止」）**：`keys` 白名单另有 `x`、`C-k`，但**只**能以固定序列单独发送（`["x"]`、`["C-x","C-k"]`，`check_key_policy`），且 `x` 必须带 `guard.agents_sel`、`C-k` 必须带 `guard.input_empty`（x 打进输入框就是一个字、C-k 在输入框里是删到行尾）；session / server 的通用 `/keys` 白名单不放开。新 guard：`input_empty:true`（输入框在底部且是空的，排队占位文字也不算空）、`footer_focus:true`（焦点在输入框下方：子代理列表的焦点提示行 `↑/↓ to select` / `enter to view…` 顶替了模式行，或模式行末尾是 `· enter to view tasks`）、`agents_sel:{pos,count,name}`（提示行是 `enter to view · x to stop…`、焦点提示行之后的子代理行一共 count 行（含 main）、选中的是第 pos 行（main=0，pos≥1）、该行类型名 = name、不是 `stopped` 行）；`hint` 白名单多一个 `kill_agents`（整行 `Press ctrl+x ctrl+k again to stop background agents`）。解析规则（`footer_agents`）与 `tui_parse` 的 `agents_focus` / `tasks_focus` / `agents_panel` 逐帧一致（tests 对全部真机子代理画面比对）。

## 3. 本地：AgentLink

`ccr/agent_link.py`：
```python
class AgentLink:
    def __init__(self, cfg: dict, jobid: str, on_event: Callable[[dict], None],
                 on_state: Callable[[str, str | None], None]): ...
    state: str            # "connecting" | "ready" | "down" | "ended"（作业已结束：不再重连）
    def start(self) -> None                       # 后台线程连接；断开后指数退避重连（2,4,8,…,60s），重连成功 on_state("ready")
    def request(self, op: str, timeout: float = 30, **params): ...   # 返回 result；失败抛 AgentError(中文，.code 可为 "guard")；未连接抛 AgentDown
    def ensure_keeper(self, timeout: float = 120) -> None            # hello；server 未启动则经登录节点用 setsid nohup srun 启动 keeper，轮询 hello 直到 server_alive
    def check_job(self) -> bool | None                               # 同步 squeue：True=作业已结束（并进入 ended）/False=还在/None=查不到
    def close(self) -> None
```
- agent 进程：`ssh -T <复用参数同 v1 remote.ssh_base_argv> <host> "bash -lc 'exec srun --jobid=J --overlap -n1 -N1 [-w <节点>] -u -J ccr-agent python3 -I -u -c <BOOT> <b64>'"`（b64 = 源码的 zlib + base64，见 §2）；远端字符串逐层 `shlex.quote`；本地 `shell=False`；不传 env。每 30s 发 `ping`。
- **作业状态（以 squeue 为准）**：首次连接前、以及每次连不上/断开后，执行 `squeue -h -j J -o '%T|%N'`：无输出或报 `Invalid job id` → 作业已结束；状态为 COMPLETED/COMPLETING/CANCELLED/FAILED/TIMEOUT/NODE_FAIL/PREEMPTED/… 也算结束；squeue 本身查不了（ssh 失败）时退而看 srun 报错里是否有 `has expired` / `Expired or invalid job`。已结束 → `on_state("ended", "作业 J 已结束…")`，停止重连循环（不再每 60s 白白 ssh+srun）。fake 模式不查。
- **多节点作业**：`%N` 是节点列表表达式（`gpu[0001-0002]`）时，agent 用 `-w <列表第一个节点>` 钉住；连上后以 hello 的 `slurm_node` 为准记住节点，之后重连与 keeper 都 `-w` 到同一节点（tmux 套接字在节点本地 /tmp）。先有 keeper 后起 agent（app 重启）时同样按"列表第一个节点"规则，与当初 keeper 所在节点一致。单节点作业不加 `-w`（命令与以前完全相同）。
- keeper 启动命令见 §1（tmux 路径用 agent `hello` 报告的 `tmux_path`，`shlex.quote`）；step 名固定 `ccr-keeper`；同一作业已有 `ccr-keeper` step 且 `server_alive` 为真时不重复启动。keeper 脚本：`T new-session -d -s _ccr_keeper "sleep 2147483647" || exit 0`（已有 keeper → 立即退出，不留第二个空转 step）；循环里 `list-sessions` **成功**且连续 600s 没有任何 `ccr-` 会话 → 自己 `kill-session -t _ccr_keeper`（keeper step 随之结束）。兜底"ensure_keeper 超时后 keeper step 才姗姗启动""app 崩溃没 stop_keeper"留下的空闲 keeper。
- fake 模式（`cfg["fake"]`）：本地 `python3 -I -u ccr/node_agent.py`，环境变量 `CCR_FAKE=1`、`HOME=<fake_home>`、`TMUX_TMPDIR=<tmpdir>`、`CCR_CLAUDE_CMD=<python3 ccr/fake_tui.py 的绝对命令>`（agent 在 fake 下用它代替 `claude`，tmux 用本机 tmux），keeper = 本机 `tmux new-session -d -s _ccr_keeper sleep …`（同样 `-L ccr -f /dev/null`）。**真实模式绝不读取这些环境变量**（agent 源码里 fake 分支只在 `CCR_FAKE=1` 时启用；真实模式通过 ssh 启动时不会有这些变量）。
- `remote.py` 继续提供 `validate_*`、`ssh_base_argv`、`close_control_master`、`resolve_remote_path`、`run_remote`；删除 headless 相关（`build_claude_argv` 改为 `build_claude_args(model, permission_mode, skip_permissions, effort, resume) -> list[str]` 只产出 §0.2 白名单参数）。

## 4. 本地：屏幕解析 + 会话管理 + API

### 4.1 `ccr/tui_parse.py`（纯函数，fixtures 单测）
`parse_screen(text: str) -> dict`：
```json
{
 "busy": bool,                      // 模式行含 "esc to interrupt"
 "spinner": "Schlepping… (5s · ↓ 175 tokens · thinking with low effort)" | null,
 "mode": "auto|acceptEdits|plan|bypassPermissions|manual",   // 由模式行判断，无模式行 = manual
 "status_line": "原始状态栏文本" | null,
 "input": {"visible": bool, "text": "输入框里的文字"},
 "live": "当前这一轮在屏幕上的实时内容（最后一个 '❯ 用户消息' 回显之后到输入框/对话框之前；去掉 spinner、Tip 行）" | null,
 "dialog": null | {
    "kind": "permission|question|trust|model|effort|generic",
    "title": str, "lines": [对话框原文行…],
    "options": [{"index":0起,"n":编号或null,"label":str,"desc":str,"selected":bool}],
    "hints": "Esc to cancel · Tab to amend",
    // kind=permission: "tool":"Bash command|Create file|…","question":"Do you want to proceed?","preview":[行…]
    //                  CLI 2.1.353 起另有 "agent":"general-purpose"|null,"reason":"","auto_deny":{"text","seconds"}|null,
    //                  "warning":""；顶部被挤出屏幕时 "clipped":true；有 "↑ N more lines" 时 "more_above":N（见下）
    // kind=question: "header":"颜色偏好","question":"你更喜欢红色还是蓝色？"
    // kind=trust: "path":"/home/demouser"
    // kind=model: "rows":[{"n":3,"name":"Fable 5.1","desc":"…","current":bool,"selected":bool}],"more_above":2,"more_below":1,
    //             "effort":{"level":"low|medium|high|xhigh|max"|null,"label":"Low effort","is_default":bool}|null
    // kind=effort: "level":"low…max"|null（▲ 对齐的档位）,"ultracode":"off|on"|null
 },
 // 统计用的辅助字段（见下文"统计字段"）
 "spinner_info": {"verb","elapsed_s","tokens","token_dir":"down|up"|null,"note"} | null,
 "turn_done_s": 9.0 | null,                    // "✻ Baked for 9s · done …" 的用时（秒）
 "status_stats": {"context_used","context_limit","context_pct","cost_usd","cost_text"} | null
}
```
对话框的选项：编号行 `^\s*(❯\s*)?(\d+)\.\s+(.+)`，缩进续行并入上一项 desc（model 行的名字/描述按两段以上空格分隔）；信任框无编号，按 `❯` 判定选中。解析不出时 `kind="generic"`（保留 lines/options/hints）。**解析器必须对所有 fixtures 画面给出合理结果**（单测逐一断言）。
**输入框位置约束**：只有最后一组"横线 + `❯` 开头 + 横线"且下横线之后只有 ≤4 行状态栏/模式行（子代理列表行不计）、没有编号选项/`Esc to cancel`/`Enter to select`/`Enter to confirm`/`Do you want to`/横线时才算输入框；否则（例如权限框上方用户回显的正上方恰好有一条顶格横线）一律按对话框处理。
**对话框区域**（`dialog_region(lines) → (起点, clipped) | None`，`parse_screen`、`session._dialog_tail_guard`、`tuiact.tail_guard` 共用，guard 的区域与解析的区域必须一致）：有输入框 → None；否则 `_find_dialog_start`（▔ 顶边或自下而上第一条不是框内分隔线 / 下边框的横线）；都找不到时再看是不是**顶部被挤出屏幕的对话框**（`_clipped_dialog`，CLI 2.1.353）：最后一个非空行是提示行且含 `esc to cancel`（大小写不敏感）、它上面（跳过空行与 `↑ N more lines`）紧挨着一组编号选项（从 1 起连续、≥2 项、正好一项带 `❯`，选项的缩进续行、提问框的 Next / Submit 可夹在中间）、选项块上面还有内容 → `(0, True)`：整屏都是对话框，第一行不是上横线、不能丢。普通正文、忙碌时输入框被挤掉的画面（最后一行是模式行）、旧 fixtures 的全部画面都不满足（单测锁定）。
**统计字段**（纯函数 `parse_spinner` / `parse_status_stats` / `parse_duration` / `has_1m_hint`，解析不到返回 None、绝不抛异常）：
- `spinner_info`：实测写法 `Schlepping… (5s · ↓ 175 tokens · thinking with low effort)`、`Shimmying… (6s · ↓ 277 tokens · thought for 1s)`、`Cogitating… (3s · ↓ 156 tokens)`、`Wandering…`（无括号 = 只有 verb）；另兼容 `↑`、`1.2k tokens`、`3,456 tokens`、`1m 5s`、括号被截断。用时只认括号里第一段时长；tokens 只认 `N tokens`（子代理列表行的 `↑ 14.3k tokens` 不是 spinner，不解析）。
- `status_stats`：状态栏是**用户自己的 statusline**，格式因人而异，宽松解析：花费 = 第一个 `$金额`（保留原文 `cost_text`，如 `$0.0037`）；上下文 = 第一个 `已用/上限`（`25k/1M`、`0/1M`、`120.5k / 200k`；上限无 k/M 单位时须 ≥ 10000，前后不能紧挨字母/`/`，排除路径、日期、`cache r:2551/w:9564`）；百分比取紧挨 `已用/上限` 的那个（24 字符内），否则取前面带 ctx/context/上下文/进度条字符的，再否则（无 `已用/上限` 时）取第一个；只有 `已用/上限` 时按比值算。对话框遮住状态栏的画面 = None。
- `has_1m_hint`：`[1m]`（不分大小写）或大写 `1M` 独立词（`· 1M ·`、`(1M)`、`1M context`）；`1m 5s` 不算。
- `context_usage`：屏幕上的 /context 输出（CLI 2.1.331：fullscreen 与经典渲染器下都内联在消息区，不是需要 Esc 的面板；"Context usage" 标题后 14 行内，右列依次是 显示名 / 模型 id / `16k/1m tokens (2%)`，窄终端时右列折到网格下方）→ `{used, limit, pct, model, display}`，有多份时取最后一份，标题已滚出屏幕时为 None。同一函数 `parse_context_usage` 也解析 transcript 的 `<local-command-stdout>`（带 ANSI）和 isMeta 的 Markdown 版（`**Tokens:** 16k / 1m (2%)`）。

子代理运行时（`fixtures/subagent_sample/screen_frames.txt`）模式行下方会多出子代理列表 `● main` / `◯ general-purpose  前台计算 1+1      2s · ↑ 14.3k tokens`：解析为 `agents_panel:[{name,desc,info,current}]`，不进 `status_line`、不当成对话框/输入框；`✻ Waiting for N background agent(s) to finish` 不是本轮结束行（`turn_done` 只认 `✻ <动词> for <数字>s|m|h…`）；输入框正上方右对齐的提示行（`○ low · /effort`、`tmux focus-events off · …`）不进 `live`。
**输入框里的图片**（CLI 2.1.332，§1「图片」）：`input.text` 里有 `[Image #N]` 时 `input.images = [N…]`（按出现顺序；没有图片时没有这个键，旧画面的结果不变）；纯函数 `split_input_images(text) → ([N…], 其余文字)`。回显下紧跟的 `  ⎿  [Image #N]` 行属于回显，不进 `live`。
**输入框里的光标**（删除单张图片，§1「图片」实测）：纯函数 `input_caret(lines, cx, cy)`（屏幕行 + 终端光标 → `{box,row,rows,col,before,after}`：光标所在输入框行里光标前 / 后的输入文字，去掉每行开头 2 列的 `❯ ` / `  `；光标在 rstrip 掉的行尾空格里 = 真的空格，before 末尾补上；落在宽字符中间或不在输入框文字区 → None）、`input_image_cells(lines, n)`（每个 `[Image #n]` 后面那一格的 `(cx, cy)`）、`input_end_cell(lines)`、`caret_moves(lines, cur, tgt, limit=40)`（← / → 的一批按键：同一行按步数精确走，`[Image #N]` 与 `[Pasted text #N …]` 整块算 1 步、其余字符 1 步；跨行先走到本行行首 / 行尾再多 1 步；**宁少勿多**，→ 绝不越过目标）。`lines` 必须来自不带 `-J` 的抓屏（行号 = `cursor_y`）。与 node_agent `caret_before` 逐格一致（单测对全部真机画面的每一格比对）。

**CLI 2.1.332**（`fixtures/cli_2_1_332/`）：子代理行圆点还有 `⏺`（`_AGENT_ROW_RE`、`_FOOTER_AGENT_ROW_RE` 与 node_agent `G_AGENT_ROW_RE` 一致），选中行前缀 `❯ `（`selected`）；info 可带状态词（`stopped · 22s · ↑ …`，对应 `state:"stopped"`）。焦点在子代理列表上时，模式行被 `↑/↓ to select`、`enter to view · x to stop · ctrl+x ctrl+k to stop all agents`、`enter to view · x to clear` 顶替：解析为 `agents_focus:true`、`agents_hint`、`mode:null`（不误判成 manual，会话沿用之前看到的模式），此时 `cycle_mode` / `set_mode` 返回 409 `agents_focus`、不发 Shift+Tab。模式行新后缀 `· ← for agents`、`· ↓ to resume subagent`、`· /tasks to see subagents` 照常解析。

**右侧 diff 面板（CLI 2.1.331，内置插件 cc-plugin-diff）**：fullscreen 渲染器（如用户 `.zshrc` 里的 `CLAUDE_CODE_NO_FLICKER=1`）下，当前目录是 git 仓库、本会话第一次用工具改文件后，宽度 ≥144（用户用 `/diff` 打开过则 ≥110）时屏幕右侧自动出现 diff 面板：左栏聊天区 + `│` + 面板，面板从第 0 行一直到整行宽的输入框上横线之前；对话框画在左栏时一直到屏幕底部，对话框上横线变成 `───…│───…`（不处理时权限框整个识别不出、echo/live/spinner 混进面板文字）。`parse_screen` 在任何规则之前先 `strip_side_panel`：前 3 行内某行在显示列 c（≥40，按东亚宽度计）有 `│`，自该行起连续 ≥3 行在 c（±2 列）都有 `│`，且面板前 4 行有面板头（`│` 紧跟 `N file(s) changed`，或含 `/diff to close`、`source: … ▾`，或首行只有右对齐的 `✕`）、竖线右侧不再有 `│` 时，把这些行裁到 `│` 之前；其余规则都按裁后的行工作。没有面板时是恒等变换（单测对全部旧 fixtures 锁定）。结果附 `side_panel: {files, add, del} | null`（前端暂不用）。<110 列时面板隐藏，输入框上方的 "Resize your terminal to at least 110 columns…" 提示框不进 `live`。**红线**：只能在读屏端适配，不能用发 `/diff`、改 pane 宽度、改设置或环境变量等方式规避面板。另：没设 `tui`、也没有 NO_FLICKER 的机器上 CLI 可能弹出「Try the new fullscreen renderer?」，接受会写用户设置——它和其它对话框一样绝不自动回答。

**权限框的「附带说明」**（CLI 2.1.332，§1）：`kind=permission` 的结果多两个键：`amendable` = 能附带说明的选项 index（第一项 label 正好是 `Yes`、最后一项正好是 `No`；某项留着说明 `Yes, BBB` 时不再算）；`amend` = 正在输入说明的选项 `{index, base:"Yes"|"No", text, placeholder}` 或 null（选中项是 `Yes, …` / `No, …` 且提示行没有 `Tab to amend`，大小写不敏感：2.1.353 起是小写 `tab to amend`，`has_amend_hint`；只有占位文字时 `text=""`、`placeholder=true`，常量 `AMEND_PLACEHOLDERS`）。说明折行时续行并进 label（核对时忽略空白）。其它对话框没有这两个键。
**CLI 2.1.353 的权限框**（§1）：
- 提示行（`_hints_of`）：旧版首字母大写的规则不变；小写的要求「键名 to 动作」（`esc to cancel`、`tab to amend`、`enter to select`…）。**编号选项行**（旧版有 `3. No, and tell Claude what to do differently (esc)`）与 ` ↑ N more lines` 绝不是提示行。
- 选项与提示行之间的 ` ↑ N more lines` → `more_above = N`，不进选项 / 续行 / 提示（clipped 与否都这样处理）。
- `agent`：标题 `X · from the <name> agent` → `"<name>"`，`tool` 去掉这个后缀，**`title` 保持原文**（在对话框指纹里，前后端都在比）；没有时 null。
- `reason`：预览最后一条 `╌` 之后、问题之前以 `│` 开头的行（去掉 `│ `，多行 / 缩进折行用空格连起来）；没有预览时在标题与问题之间找，这些行不进 `description`。clipped 的预览本身也以 ` │ ` 开头，但在 `╌` 下边框之前，不算原因。
- `auto_deny`：`⚠ … automatically block this request in M:SS …` → `{"text": 去掉 ⚠ 的整句, "seconds": 剩余秒数}`（也认 `H:MM:SS`、`59s`、`1m 5s`）；其它 `⚠` 行放 `warning`。**倒数不进** `_dialog_sig` / `dialog_fingerprint` / `_notify_sig`（它们只看 kind / title / question / preview / 选项；否则每秒都是"新对话框"、提示音重复），guard 的 tail sha1 也先规范化（§2 `keys`）。
- `clipped:true`（顶部被挤出屏幕）：kind 仍是 permission；`title` / `tool` 为空串（看不到）、`description` 为空；`preview` = 第一行到看得见的那条 `╌` 下边框之间（照旧去掉一格缩进，`│ ` 栏原样保留；两条 `╌` 都看得见时照旧取两条之间）。clipped 的提问框等其它种类按原规则解析，认不出就退成 generic，不抛异常。
**任务胶囊**：模式行末尾是 `· enter to view tasks` 时 `tasks_focus=true`（有后台 shell 时 ↓ 先聚焦到这里，§1）；`mode` 照常解析。

### 4.2 `ccr/session.py`（重写）
- 每个 jobid 一个 `AgentLink`；会话 sid ↔ `ccr-<sid>` tmux 会话。会话 meta：
  `{"sid","title","jobid","cwd","launch":{model,permission_mode,skip_permissions,effort,api_key_id},"claude_session_id","claude_pid","state","status","mode","busy","dialog_kind","created_at","last_activity","error","link":"connecting|ready|down|ended","stats":{…}|null,"api_key_name","api_key_missing"}`（`ended` = 作业已结束，只能在新作业上续接；`stats` 见下；`launch.api_key_id` = 本地 `api_keys.json` 条目 id，null = 服务器默认；`api_key_name` 仅显示用，key 被删后保留最后已知名称并 `api_key_missing=true`；meta/sessions.json/SSE/日志里**从不出现明文 key**）；
  state ∈ `starting|trust|idle|busy|waiting|exited|error`（由 session.status、屏幕解析、pane 存活综合得出：有 dialog 且 kind=trust → trust；有 dialog → waiting；**session.status == waiting（即使屏幕没解析出对话框）→ waiting**；busy → busy；否则 idle）。
- **`meta.stats`（上下文 / 会话总花费 / token/s，`ccr/stats.py` 的 `StatsTracker`，只被动读取屏幕与 transcript，不发任何按键）**：
  `{"context_used","context_limit","context_pct","context_source":"status|transcript"|null,"context_approx":bool,"cost_usd","cost_text":"$0.0037"|null,"cost_source":"status"|null,"tok_s_live","tok_s_last","last_turn_tokens","last_turn_elapsed_s","updated_at"}`；什么都不知道时整个为 null。
  - 上下文：优先状态栏的 `已用/上限 (百分比)`（某帧解析不到——如对话框遮住状态栏——沿用最后一次的值）；后备 = 最近一条主链 assistant 的 `usage.input_tokens + cache_creation_input_tokens + cache_read_input_tokens`（跳过 isSidechain、`<synthetic>`；transcript reset 时清空），上限按模型推断：状态栏原文 / 当前模型名 / `/model` 面板里当前模型的描述 / 启动参数 `--model` / transcript 的 `message.model` 任一 `has_1m_hint` → 1,000,000，否则 200,000，`context_approx=true`（界面标"约"）。
  - 上下文窗口（transcript 后备时；用户报告 Opus 5.5 显示 107% = 214,632 / 200k，CLI 自己按 1M 算）按优先级取，来源写在 `context_limit_source`、模型显示名写在 `context_model`：① `context_cmd`：/context 的输出（transcript 或屏幕），按模型记下，同一 claude 进程里不随 /clear 重置，transcript 的模型名不在表里（网关）时按"运行 /context 时的模型"对上；② `model`：最新主链 assistant 的 `message.model` 查 `stats.MODEL_CONTEXT`（CLI 2.1.331 内置模型目录：Haiku 5.5、Sonnet 5/5.5、Opus 4.7 及以后、Fable、Mythos 原生 1M；Opus 4.6 及以前、Sonnet 4.x、Haiku 4.5、3.x 为 200k，带 `[1m]` 才是 1M）；`hint`：模型名 / 状态栏 / /model 面板 / 启动参数里有 `[1m]` 或大写 1M → 1M；`unknown_model`：模型名不在表里 → 1M，与 CLI 一致（`ik()`：已知但目录没给窗口的模型 200k，不认识的模型默认 1M）；③ `observed`：同一模型观测到的上下文超过推断的窗口 → 至少 1M，只升不降，换模型重新判断；④ `default`：200k，只在还没有任何带模型名的主链 assistant 条目时出现。推断的分母不让百分比超过 100%；状态栏里明确的"已用/上限"仍然最优先。**已知限制**：CLI 的 `CLAUDE_CODE_DISABLE_1M_CONTEXT`、`CLAUDE_CODE_MAX_CONTEXT_TOKENS`、账号 1M 额度被锁、context-1m beta 头我们都读不到（红线：不读、不改 claude 的环境），只能靠用户运行一次 /context 或状态栏里明确的上限纠正。
  - 总花费：只用状态栏 `$x`（Claude Code 自己算好交给 statusline 的会话花费，最权威）；没有就是 null，**绝不按价格自行估算**。
  - token/s：一轮 = 屏幕 busy 起到"不忙且输入框可见或出现 `✻ … for Ns`"为止；对话框画面（权限/提问/面板）只暂停、不结束本轮。spinner 每帧给 `(elapsed, tokens)`，elapsed 变小或箭头方向变化 = 新的一段（一次请求）。
    `tok_s_live`（生成中）= 当前单调段内 tokens 增量 ÷ 本地收到帧的单调时钟时间差，窗口约 4s（跨度 ≥ 0.5s 才出数）；计数回落（真机实测：新请求开始时 spinner 计数会先从上次的值往下动画到 0 再上升）或换段时记为 0；忙但 spinner 暂时不在屏幕上（实测长输出时会消失）最多保留 3s；不忙为 null。
    `tok_s_last`（上一轮平均）= 本轮各段最后看到的 tokens 之和 ÷ 对应 elapsed 之和（= spinner 显示的"该轮最终 tokens / 该轮用时"，含 thinking token 与首 token 等待；真机 stream_frames：211 tokens / 6s ≈ 35.2）；本轮 spinner 从没显示 tokens（很短的回复）时保留之前的值。spinner 的 tokens 按屏幕实际显示计（可能含 thinking）。
  - 推送：每帧更新 tracker，但只有值变化（忽略 updated_at）且距上次更新 ≥ `stats_interval`（1s）才写进 meta；不足 1s 时排一个定时器补发，保证最终值一定推出去。会话退出 / 重启时丢弃进行中的一轮（`tok_s_live`=null），上下文/花费保留最后已知值。
  - 恢复：`stats` 随 meta 写入 sessions.json；app 重启时校验后恢复最后已知值（`tok_s_live` 不恢复），存活会话随后由重新 watch 的首帧屏幕与 reset 的 transcript 重新计算；已退出会话显示最后已知值。
- 事件信封沿用 v1：`{"gseq","sid","ts","kind","data"}`：
  - `kind="transcript"`：`data={"type":"transcript","entries":[…],"reset":bool,"session_id"}`
  - `kind="screen"`：`data={"type":"screen","state":<parse_screen 结果>,"text":<原始屏幕>}`（每会话最多 4 次/秒；只保留最新一帧在缓冲里，回放时不重复旧帧）
  - `kind="subagent"`：`data={"type":"subagent","agent_id","gen","summary":{agent_id,tool_use_id,description,agent_type,model,resolved_model,background,prompt,status:"running|completed|failed|killed",started_at,last_activity,ended_at,duration_ms,tool_uses,last_action,result,summary,usage,entries,…},"entries":[本批新条目],"from":首条序号,"total":已缓存条目总数,"reset":bool}`（`gen` 变化 = 该子代理条目从头重建）。摘要由 `ccr/subagents.py` 汇总：meta.json + 主 transcript 里的 Agent/Task 调用、启动结果（`toolUseResult.agentId`）、`<task-notification>`（按 task-id / tool-use-id 关联；有通知以其 status 为准，之后又有新活动视为续跑；否则 meta.finished → completed；会话退出时仍 running 的记为 killed；**判为 running 时，若子代理 jsonl 最后一条是 `[Request interrupted by user…]`，或 meta `stoppedByUser:true` 且停止点之后没有新活动（assistant 条目或发给它的消息），则为 killed，被续跑恢复 running**——CLI 2.1.332 实测：子代理列表里按 x 停止写 `stoppedByUser` + `<status>killed</status>` 通知；Ctrl+X Ctrl+K / 空闲时 Ctrl+C 只写 `stoppedByUser`、`system agents_killed` 与一行纯文本「Background agent "X" was stopped by the user.」；Claude 调 TaskStop 时子代理末尾是中断标记，主会话正在回复时通知只以 `type:"attachment"`（`queued_command`、`commandMode:"task-notification"`）写入、没有 user 条目；Esc 中断主回复**不会**停止后台子代理）。主 transcript 另外转发 `attachment` 中 `queued_command` 且 `commandMode` 或 `origin.kind` 为 task-notification 的条目（node_agent `note_attachment`，精简为 type/uuid/parentUuid/timestamp/isSidechain 与 attachment 的 type/commandMode/origin.kind/prompt；排队的用户消息见下），前端渲染成「子代理「…」已终止」那一行。**回复中途被吸收的用户消息**：另外转发 `commandMode=prompt`、`origin.kind` 为 human / 缺省（isMeta 的不转发）/ peer 的 queued_command——回复进行中发出、在工具结果之后被这一轮中途吸收的消息（CLI 2.1.330–2.1.332 实测**只**写 attachment、不另写 user 条目，`source_uuid`/`delivery_id` 对应 `queue-operation remove absorbed_mid_turn` 的 commandUuid/deliveryId；命令运行中按 Ctrl+X Ctrl+S 时命令转后台、消息同样被吸收）。字段多带 `source_uuid`，peer 多带 `origin.name`；prompt 为字符串或 `[文字块, 图片块…]`（图片引用块路径为 `attachment.prompt[i]`，op_blob 可取回）。没被吸收的在本轮结束后写成普通 user 条目（`promptSource:"queued"`）；纯流式输出时按 Ctrl+X Ctrl+S 会截断回复（assistant 条目 stop_reason 为 null、不写中断标记）后同样写成这种 user 条目。前端：渲染成用户气泡、顶部标「回复中发送」，属于当前这一轮（不出「本轮改动」卡片、「改动」栏不另起一轮；之前那段助手文字不显示一轮结束的时间/复制），↑/↓ 历史、小格子、待出现对账照常算它；按 uuid、再按 source_uuid 去重（压缩后 CLI 会把 peer 消息再写一遍，uuid 不同、source_uuid 相同）；peer 消息（isMeta、正文是 `<agent-message from=…>`）显示为系统行「来自其它会话「名字」：…」、不进 ↑/↓ 历史。history.py 的历史预览同一口径（大图片换成「已省略」）。fake_tui：`/tool`、`/bg` 的工具结果之后吸收排队消息（屏幕 `❯ …`、transcript 只写 attachment，`/` 开头的不吸收）；Ctrl+X Ctrl+S 命令在跑 → 转后台并吸收，否则截断并作为新一轮发出；本轮结束后发出的写 `promptSource:"queued"`。测试 `tests/test_queued_prompt.py`、回放页第 14h 节。fixtures `subagent_stop/`；测试 `tests/test_subagents.py`；回放页第 14e 节。**回放**（events_since / `GET /events`）每个子代理只保留最新一条摘要事件且不带条目（`entries:[]`、`from=total`），客户端发现本地条目不全时 `GET /subagents/<id>` 补齐；主 transcript reset 时子代理状态一并清空重建。session meta 另有 `"subagents":{"running","total"}`。
  - `kind="app"`：`meta`、`notice`、`exit`、`model_list`（见下）
- 操作（全部线程安全，远端调用不持全局锁）：
  - `create(jobid, cwd, title=None, model=None, permission_mode=None, skip_permissions=False, effort=None, resume=None, api_key_id=None)`：确保 link ready → `ensure_keeper` → `start`（args 由 `build_claude_args`；选了 API key 时 start 另带 `api_key`/`base_url`，明文只在内存里直接交给 start 请求，不存到会话对象/meta）→ `watch on`。`api_key_id` 不存在 → 409 `api_key_missing`；指向"服务器默认"条目（`is_server_default`，只用于显示名称/查询用量）视同 null。
  - **API key 存储**（`ccr/api_keys.py`）：`~/.cc-remote-chat/api_keys.json`（目录 0700、文件 0600、原子写、`O_NOFOLLOW` 读）条目 `{id, name, key, base_url|null, created_at[, is_server_default:true]}`；id `^[a-z0-9][a-z0-9_-]{0,31}$`（`usage` 保留）；key `^[A-Za-z0-9._-]{8,256}$`；base_url 为空 = 用设置里的 `default_base_url`（config.json，空 = 没设置），也没有则沿用 settings.json 的 `ANTHROPIC_BASE_URL`（与以前一致）；名称唯一，(key, base_url) 唯一；`is_server_default` 最多一条（代表服务器 settings.json 里那个 key：只用于显示名称与查询用量，选"服务器默认"启动时依然不加 `--settings`）。对外只给 `{id,name,masked:"sk-ab12…cd34",base_url,is_server_default,created_at}`。
  - **claude 会话 → 上次用的 key**：`~/.cc-remote-chat/session_keys.json`（0600）`{claude_session_id: {api_key_id|null, api_key_name, updated_at}}`；每次 session/transcript 事件拿到（或换了，如 `/clear`）claude_session_id 时记录当前 `launch.api_key_id`（null = 服务器默认也要记；没有记录 ≠ 服务器默认）。"从历史续接"据此默认选中同一个 key（§4.3 history 的 `api_key` 字段）。
  - **用量**（`ccr/usage.py`）：本地后端直接 `GET <base_url>/v1/usage`（`Authorization: Bearer <key>`，`User-Agent: claude-cli/<ver> (external, cli)`；base_url 为空的条目依次用设置里的 `default_base_url`、服务器默认条目的地址，都没有则不查询；`default_base_url` 变了缓存失效），超时 10s；7 天用量 = `daily_usage` 中 date ≥ 今天−6 天的 `actual_cost`（缺失用 `cost`）之和，"今天" = daily_usage 最大日期与本地日期的较大者；另给今日用量与 `remaining`。有的网关的版本守卫：403 `claude_code_version_mismatch` → 用 `required_version` 重试一次并缓存版本。每个 id 缓存 5 分钟（key/地址变了失效）；失败只影响显示；错误信息里出现明文 key 会被换成掩码。
  - `send_message(sid, text)`：有对话框、state=trust 或 session.status==waiting 时拒绝（409 `dialog_open`；屏幕无对话框而 status 仍是 waiting 时先用 `list` 读一次最新 status，排除事件滞后）。否则：`paste(text, enter=False)` → 抓屏确认文字已进输入框（忽略空白/折行；大段粘贴被折叠成 `[Pasted text #…]` 也算）、没有对话框、status 不是 waiting；以 `/` 开头时补全列表**没出现或高亮项正好是第一个词**（否则 409 `slash_mismatch`）；连续两帧一致后，单独发 `Enter` 并带 guard `{input_box, input_nonempty, popup}`（agent 发之前再复核，不通过 409 `screen_changed`）。任何一步不满足都**不按 Enter**，文字留在输入框里（粘贴后对话框弹出 → 409 `dialog_open`；超时未确认 → 504 `paste_unconfirmed`）。`open_model_picker` 的 `/model`、`apply_effort` 的 `/effort`、`close` 的 `/exit` 走同一流程。
    **带图片**（`send_message(sid, text, clear_input=False, expect_images=None)`）：`expect_images` = 前端此刻图片条上显示的 `[Image #N]` 编号；给了就必须与最新屏幕的 `input.images` 完全一致，否则 409 `images_changed`（不发用户没看到的图片，也不漏发）。claude 输入框里**只有**图片占位（用户 ⌘V / 拖入的）时不清空：文字前补一个空格粘贴，确认时要求图片占位原样还在、其余部分是刚粘贴的文字，再带同样的 guard 按 Enter；`text` 为空 = 只发图片（连续两帧"输入框里正好是这些图片"后，Enter 带 guard `{input_box, input_images_only}`）；有图片时发 `/` 命令 → 409 `images_with_command`（会被当成普通文字）。输入框里图片 + 其它文字 → 照旧 409 `input_not_empty`，说明里写明"含 N 张图片，确认后会连同图片一起清空"，只有用户确认才按 Ctrl+U。纯文字消息（没有图片）的流程与以前逐字相同。
  - **图片**（只对本机会话，`jobid=local`；服务器会话 409 `not_local`：远端 claude 读不到这台 Mac 的剪贴板 / 文件）：与终端里的操作完全等价，**不另存文件、不读写剪贴板**。都持会话操作锁、先核对最新屏幕（没有对话框 / 信任框、输入框可见、焦点不在子代理列表上，否则 409 `dialog_open` / `no_input` / `agents_focus`）。
    - `paste_image(sid)`：用户在输入框按 ⌘V 且粘贴内容里有图片 → 发 `C-v`（guard `{input_box}`）= 用户在终端里按 Ctrl+V，claude 自己读剪贴板；等输入框里出现新的 `[Image #N]`（`image_timeout` 8 秒），返回 `{images, added}`；没出现 → 504 `image_not_found`（剪贴板里可能已经不是图片）。
    - `attach_paths(sid, paths)`：原生窗口拖入的本机文件路径（最多 10 个）。逐个 `ccr.attach.check_image_path`：绝对路径、无控制字符（换行会把一次粘贴拆开）、扩展名 png/jpg/jpeg/gif/webp、普通文件（跟随软链接）、非空且 ≤100MB、开头 16 字节魔数是 png/jpeg/gif/webp（不合格 400，什么都不发）；然后每个路径按终端拖放的写法转义（`escape_drop_path`：安全字符原样，其余 ASCII 前加 `\`，非 ASCII 不转义）**单独粘贴一次**（agent 的 `paste` 带 guard `{input_box}`：粘贴前就地重抓屏复核，对话框弹出就一个字都不粘），等 claude 把它变成新的 `[Image #N]` 再粘下一个；没变 → 409 `path_not_image`（路径文字留在输入框里，与终端一致）。返回 `{images, added, files:{"N": token}}`：每个识别成图片的路径登记进**会话级白名单** `drop_files`（token = 24 字符随机串 → `{n, path, (st_dev, st_ino)}`，身份取自校验时打开的那个文件描述符；只在内存里，每个会话最多 32 个、先进先出），供缩略图 / 灯箱只读（见 `read_drop_image`）。
    - `clear_images(sid)`：用户点图片条的「清除」：输入框里只有图片占位时发 `C-u`（guard `{input_box, input_images_only}`），直到没有图片；还有别的文字 → 409 `input_not_only_images`，不动。
    - `remove_image(sid, n, expect)`：用户点图片条上某张的 ×，**只删这一张**（其它图片和输入框里的文字不动）。`expect` = 前端此刻显示的编号列表，与最新屏幕不一致 / `n` 不在里面 → 409 `images_changed`，同一编号出现两次 → 409 `image_ambiguous`，都是一个键都不按；对话框 / 输入框不可见 / 焦点在子代理列表 → 同 `paste_image`。步骤（每步都先读光标 + 屏幕 `capture cursor:true`，任何一步对不上就停下返回错误，不连续乱按）：① 只用 ← / →（`caret_moves`，每批最多 40 个，guard `{input_box, input_images:expect}`）把光标挪到 `[Image #n]` 后面，每批之后等光标连续两次读到同一位置再算下一批，按了没动 / 12 轮还没到 → 409 `cursor_unknown`（终端没报告光标、光标不在输入框、占位被折行拆开都是这个）；② 退格一次，guard `{input_box, input_images:expect, cursor_image:n}`；③ 等屏幕上的图片变化，必须正好少了 n（否则 409 `remove_unconfirmed`，停下）；④ 整理（尽力而为，失败只在返回里带 `warning`）：光标前后都是空格 / 光标前是空格且在末尾 → 再退格一次（guard `cursor_space`）；在最开头且后面是空格 → → 一次再退格；然后只用 → 把光标挪回输入框末尾（之后的拖入 / 发送都接在末尾）。删完输入框就空了 → 不做④（空输入框里 CLI 可能画灰色建议文字，→ 会把它接受进来）。按键白名单不变（← → 退格本来就有，没有加 End/Home）。返回 `{images, removed, warning?}`，并作废 n 的 `drop_files`。
    - `read_drop_image(sid, token)`：缩略图 / 灯箱读拖入的图片。只认本会话 `drop_files` 里的 token（格式不对 / 不存在 / 已作废 → 404），`ccr.attach.read_image_file`：打开（跟随软链接，与拖入时一致）后 `fstat` 必须是普通文件且 `(st_dev, st_ino)` 与登记时相同（被删、被换成别的文件或指向别处的软链接 → 404）、≤50MB（413）、开头魔数是 png/jpeg/gif/webp（415），Content-Type 按魔数给。白名单作废：claude 退出（编号随进程重来）、`clear_images`、`remove_image`（那一张）、`send_message` 成功之后；会话删除时随会话对象消失。**不是**任意文件读取：只能读本程序刚经 `attach_paths` 校验并粘进 claude 输入框的那几个文件。
  - `send_keys(sid, keys)`：白名单透传（终端面板/对话框按钮用）。
  - `choose(sid, index, text=None, expect=None)`：针对当前对话框（重新解析最新屏幕）把光标从当前选中项移到 index（Up/Down）再 Enter；信任框同理。**只由用户点击触发**。`expect` = 前端渲染卡片时的对话框指纹 `{kind,title,question,preview,labels}`（空白差异忽略，"Type something." / "Type something else" 自由输入项的 label 不比）：导航前、导航每一步、按 Enter 前都与最新屏幕比对，不一致 → 409 `dialog_changed`（一个键都不按）；Enter 还带 guard `tail`（对话框区域 sha1），对话框在最后一刻被换掉也不会按下去。
  - `interrupt(sid)`：Escape。
  - `cycle_mode(sid)`：BTab（带 guard `input_box`：Shift+Tab 在权限框里另有含义）。
  - `open_model_picker(sid)`：空闲且无对话框时输入 `/model` 再 Enter（与实测一致：先出现 slash 补全，Enter 打开面板），等待 dialog.kind=model；然后用 ↑ 滚到顶、↓ 逐行收集完整列表，最后回到原光标行；发 `app/model_list` 事件 `{"rows":[{index,n,name,desc,current}],"cursor":index,"effort":{...}}`。面板保持打开。
  - `apply_model(sid, index, effort=None, scope="session"|"save")`：面板须打开；导航到 index；若给定 effort，用 ←/→ 调整并每步重新解析直到 level 匹配（最多 8 步）；最后按**面板提示行**决定确认键（§0.6，按键带 guard `lines:[提示行]`）。返回解析到的结果（屏幕出现 `Set model to …`/`Kept model …`）；按下后面板没在 5s 内关闭 → 504 `panel_timeout`（不再报成功）。
  - `apply_effort(sid, level, scope)`：输入 `/effort` Enter，等 kind=effort，←/→ 调到 level，按提示行决定 `s`/Enter（max 档：仅本会话 = Enter；scope=save → 409 `save_unsupported`，前端在 max 档提前置灰「保存为默认」）；超时 504。
  - **以 CLI 回报为准**（CLI 2.1.332 实测）：`last_result` 取 `/model`、`/effort` 回显后第一条提到 effort 或 model 的 `⎿` 行，`cmd_result = tui_parse.parse_cmd_result(last_result)` = `{text, model, effort, effort_locked{level, source, wanted}}`。屏幕上的结果文案没有反引号（transcript 里有）：`Set model to Haiku 5.5 for this session only[ with high effort]`；effort 被环境变量锁定时 `/effort` 按 s 得到 `CLAUDE_CODE_EFFORT_LEVEL=max overrides this session — clear it and xhigh takes over`，`/model` 得到 `Set model to … for this session only · effort stays max (set by CLAUDE_CODE_EFFORT_LEVEL); xhigh isn't saved`（锁定时 /effort 面板和正常 max 档外观相同）。模型名只取名字本身（`clean_model_name`，恢复 sessions.json 时也清洗旧版被整句污染的 `model` / `seen_base.model`，effort 不是五档之一则置空）。`apply_effort`：锁定 → 409 `effort_env_locked` + 中文说明（选的正是锁定档位 → ok + warning），`s.effort` = 实际档位；结果认不出 → ok + `code:"result_unknown"`、「结果未知，请查看终端面板」，**不改** `s.effort`。`apply_model`：换成功但 effort 被锁 → ok + `code/warning`。meta `effort_locked {level, source}` 只从 CLI 文案推断（红线：不读 claude 的环境），重启时清空、不持久化；用户自己在终端里输 `/effort` 不设锁定标记。面板关了而结果行晚一帧出现时 `_confirm_panel` 再等 `result_settle`（1.5s）。
  - `cancel_dialog(sid)`：Escape。
  - `close(sid, force=False)`：忙则先 Escape；对话框打开则 Escape；然后提交 `/exit`（同 send_message 流程，补全高亮不是 `/exit` 就不按 Enter、直接 kill）；等 `exited` 最多 15s，否则 `kill`；该作业无剩余会话时 `stop_keeper` 并**关闭该作业的 link**（ccr-agent step 随之结束；之后再操作会新建 link）。
    与计算节点连不上时：先同步 `check_job()`（squeue）——作业已结束 → 本地标为 exited 即可；作业还在/查不到 → 409 `link_down`（`force=True` 时只在本地标记，远端可能残留）。
  - `restart(sid, jobid=None, force=False, api_key_id=<沿用>)`：关闭旧会话（同 close：`/exit` 优雅退出，失败再 kill；不删除记录）→ 在（新）作业 `start` 并带 `--resume <claude_session_id>`（无 claude_session_id 时普通启动），沿用 launch 参数。旧作业已结束时不需要连上旧作业；不给新 jobid → 409 `job_ended`。同一作业上重启保留 link/keeper；换到新作业后旧作业若已无会话则停 keeper、关 link。
  - **阶段进度 `meta.op`**（`ccr/opprogress.py` / `static/opprogress.js`，用户需求：点重启 / 续接后不知道后台有没有在做、连点还报错）：只在内存、不落盘，随 meta 推送。`{id, kind: create|restart|reconnect|resume_new_job|switch_api|mode, state: running|done|failed|trust|stalled, phase, phases:[{id,label,slow_after,slow_hint,state,t0,t1}], started_at, phase_started_at, finished_at, detail, error, error_code, jobid, local, retries}`。阶段：stop（/exit，最多 15 秒）→ probe（服务器、新建连接时：ssh squeue）→ connect（srun --overlap 起 agent / 本机 agent；连不上时 detail 写第 n 次失败与原因）→ keeper → start（参数不变）→ ready（出现输入框或对话框 = done；信任框 = trust，结束进度并提示用户确认，**绝不代答**；90 秒内未就绪 = stalled，建议打开终端面板）。同一作业上重启、连接已就绪时跳过 probe / connect；本机会话没有 probe，文字里不出现 ssh / srun。失败时 `error` 是一句中文原因（例如「srun 无法连接作业 123456：作业已结束（请在新作业上续接）」「连接作业 J 超时（已等 90 秒）：ssh 连接 gpu-cluster 超时」，不含原始 stderr），作业已结束时 `error_code=job_ended`。done 显示 3 秒后清除；failed / stalled 保留到用户关闭或下一次操作。`job_ended` / `api_key_missing` / `link_down` / `target_mismatch` 这些由前端接着弹选择框的情况直接收起进度。
  - **幂等**：同一会话有 running 的 op 时，restart 不再执行，直接返回当前 meta 并带 `op_reused:true`（HTTP 200）。以前前端的 restarting 标记在 HTTP 返回时就清除，而后台启动线程仍持有会话操作锁（连接最多 90 秒 + keeper 最多 120 秒 + 启动 60 秒），第二次点击会在 `oplock.acquire(timeout=60)` 上等 60 秒后 409 `op_in_progress`（或把刚启动的 claude 再重启一遍）。前端 OpGuard 在请求未返回或 op 进行中时不发请求，并禁用重启、换 API、改 jobid、关闭按钮。
  - **换作业续接**：旧作业的 stop_keeper / 关闭 link 放到后台线程，不阻塞续接；`_wait_link` 发现作业在已结束集合里立即报 job_ended（以前要等 90 秒超时）。**用户报告「点在新作业上续接直接卡住」的根因在前端**：jobid 输入框预填的是会话自己已结束的旧作业，用户直接确认时 `if (!j || j === s.meta.jobid) return;` 静默返回、不发请求。现在作业已结束时预填设置里的当前作业，填回已结束的作业在框里说明原因；已退出的会话一步即可续接。
    - `api_key_id`：不传 = 沿用 `launch.api_key_id`；null/"" = 改用服务器默认；id = 改用该 key。**key 只在 claude 启动时读取，"换 API" 就是这个续接重启**（本地 sid、tmux 会话名、claude_session_id 都不变，`--resume` 续写同一个 transcript jsonl）。所用 key 已被删除 → 在关闭旧会话**之前**就 409 `api_key_missing`（"该会话使用的 API key「…」已被删除，请改选…"），旧会话不受影响。
    - **保留会话里改过的模型/effort/权限模式**（所有 restart 都适用，含换作业、换 API、已退出后重连）：记录本次启动后屏幕上第一次看到的模型/effort/模式作为基线（横幅/状态栏/模式行；随 sessions.json 持久化），重启时当前值与基线不同（或没有基线）就把当前值作为 `--model`（屏幕名 → `/model` 面板描述里的 `(claude-…)` 完整 id，或 opus/sonnet/haiku[1m] 别名；识别不了就沿用 launch.model）、`--effort`、`--permission-mode`（`--dangerously-skip-permissions` 启动的会话不动模式）传入，都在 §0.2 白名单内；没改过则完全沿用原 launch。新 launch 写回 `meta.launch`。
  - `remove(sid, force=False)`：close + 删除记录（连不上且作业仍在 → 409 `link_down`，前端提供"强制删除"）。
  - **作业结束**：link 报 `ended` → 该作业所有存活会话标 exited（notice"作业 J 已结束…可在新作业上用 --resume 续接"），meta.link=`ended`，link 关闭并移除（不再重连）；之后同一 Claude 会话可在新作业上续接（`_check_unique_resume` 不再拦）。
  - **exited 事件**：启动中忽略；`pane_pid` 与当前代际不符丢弃；其余先持操作锁用 `list` 核实 pane 确实已死/会话已不在，才标 exited、kill 空壳、必要时 stop_keeper；pane 还活着 = 误报，恢复 watch（绝不 kill 活着的 pane）；list 失败则保持会话、稍后恢复 watch。另：link 回调带 link 身份，已关闭/替换的旧 link 的迟到回调一律丢弃。
  - 持久化 `~/.cc-remote-chat/sessions.json`（原子写）；app 重启后：按作业建 link，`list` 匹配 `ccr-<sid>`：存活的直接重新 `watch`（claude 从未中断），不存在的标 exited（可"重连"= `--resume`）。
  - app 退出（`shutdown`）：**不关闭**远端 claude（keeper 保活），只关闭 link。
- **审批时附带说明 / 子代理：停止**（`ccr/tuiact.py`，session 里只有 `amend_choose` / `stop_subagent` / `stop_all_subagents` 三个转发；都持会话操作锁、只由用户点击触发）：
  - `amend_choose(sid, index, text, expect)`：说明 `text` 去掉首尾空白后 1–2000 字、不能有换行 / 控制字符、不能正好是占位文字（400）。步骤：最新屏幕的对话框必须是 permission 且与 `expect` 指纹一致（409 `dialog_changed`）、终端里没有正在输入的说明（409 `amend_busy`）、`index ∈ amendable`（409 `amend_unsupported`）→ 方向键选到该项（同 choose，每步核对指纹）→ 核对选中的就是它且提示行有 `Tab to amend`（大小写不敏感，2.1.353 起是 `tab to amend`；否则 409 `amend_unsupported`，一个键都不按）→ `Tab`（guard `tail`）→ 等出现该项的说明输入（`amend.index/base` 对上、其余指纹不变），没出现 → 409 `amend_no_input` 停下 → 若 CLI 恢复了上次留下的说明，`C-u`（guard `tail`）逐行清到只剩占位文字（最多 12 次）→ `paste`（guard `tail`：对话框区域与刚核对时一致才粘）→ 等说明完整出现（忽略空白折行）且连续两帧对话框区域 sha1 相同（倒数已规范化，见 §2 `keys`），否则 409 `amend_unconfirmed`、**不按 Enter** → `Enter`（guard `tail`）。中途任何一步不对都停下、不再按键，**绝不按 Esc**（Esc = 拒绝）；错误文字提示"终端里的说明输入框可能还开着：Tab 收起，Esc 会拒绝"。
  - `stop_subagent(sid, agent_id)`：没有对话框 / 信任框（409 `dialog_open`）、输入框可见（409 `no_input`）且**为空**（有文字、排队占位、图片、补全列表 → 409 `input_not_empty`，焦点已在列表上时也一样）；该子代理在 `ccr.subagents` 里是 running（409 `agent_not_running`）；屏幕上有列表（409 `no_agents_panel`）。**对位**（`match_agent_row`）：列表里没停止的行 ↔ 我们认为在运行的子代理（按主 transcript 里 Agent 调用的顺序）一一对应，数量必须相等、行的类型名必须等于 agent_type、能认出描述的行（整段就是描述，或 ` · ` 分隔的某一段，描述不重名时）必须正好对上同一个，否则 409 `agent_ambiguous`（宁可拒绝也不停错；CLI 会把描述换成进度摘要，所以不能只靠文字）。然后：焦点不在列表时 `Down`（第一次 guard `{input_box, input_empty}`，在任务胶囊上 guard `{footer_focus}`，最多 3 次，每次都要看到焦点进了底部，否则 409 `agents_nav`）→ 每步重新对位，`Up/Down`（guard `footer_focus`）移到目标行 → 提示行必须是 `x to stop` → `x`（guard `agents_sel {pos, count, name}`；列表在最后一刻变了 → 409 `screen_changed`，x 没按）→ 等该行变成 `stopped` 或行数变少（6 秒，没等到返回 `warning`）→ **最后总是** `Escape`（guard `footer_focus`：底部的 Esc 只是回到输入框，不中断回复、不碰对话框）回到输入框并核对；中途失败时也先这样回到输入框再报错。子代理随后由 meta `stoppedByUser` + `<status>killed</status>` 通知变成 killed（现有 `ccr/subagents.py`）。
  - `stop_all_subagents(sid)`：同样要求没有对话框、输入框为空（焦点在列表上时先 guard 过的 Esc 回到输入框）、列表或记录里有运行中的子代理（409 `no_running_agents`）；`["C-x","C-k"]`（guard `{input_box, input_empty}`）→ 1.5 秒内要看到 `Press ctrl+x ctrl+k again…`（画面毫无变化时再按一次第一下；还没有 → 409 `kill_unconfirmed`；出现 `No background agents running` → 409 `no_running_agents`）→ 第二次 `["C-x","C-k"]`（guard `{input_box, input_empty, hint:"kill_agents"}`：确认提示已消失 → 409 `screen_changed`，不会变成新的第一下）→ 等列表里没有未停止的行（没等到返回 `warning`）。返回 `{ok, stopped:n}`。
- 已删除：所有 headless/stream-json/control_request/permission_resolved 逻辑与 v1 的 cost 计算（v2 的花费只读 Claude Code 状态栏，见 `meta.stats`）。

### 4.3 API 变化（`ccr/server.py`，认证/安全不变）
保留：bootstrap（返回 meta 列表、gseq、instance_id、config）、stream(SSE)、`GET /events`、create（字段见上）、message、interrupt、restart、close、DELETE、PATCH 改名、config、jobs、dirs、history、login。
新增：
- `POST /api/sessions/<sid>/keys` `{"keys":[...]}`
- `POST /api/sessions/<sid>/choose` `{"index":int,"text"?:str,"expect"?:{kind,title,question,preview,labels}}`（前端总是带 `expect`；不一致 409 `dialog_changed`）
- `POST /api/sessions/<sid>/close`、`/restart` 可带 `"force":true`（409 `link_down` 后用户确认）；`DELETE ?force=1` 同理。作业已结束时 restart 不带新 jobid → 409 `job_ended`。
- `POST /api/sessions/<sid>/cancel_dialog`
- `POST /api/sessions/<sid>/mode/cycle`
- `POST /api/sessions/<sid>/model_picker` → 打开并返回 `{"rows","cursor","effort"}`
- `POST /api/sessions/<sid>/model` `{"index":int,"effort":str|null,"scope":"session|save"}`
- `POST /api/sessions/<sid>/effort` `{"level":str,"scope":"session|save"}`
- `GET /api/sessions/<sid>/screen` → `{"text","state"}`（最新一帧）
- 图片（§4.2「图片」，只对本机会话）：`POST /api/sessions/<sid>/image/paste`（⌘V → Ctrl+V）→ `{ok, images, added}`；`POST /api/sessions/<sid>/image/paths` `{"paths":[绝对路径…]}`（原生窗口拖入）→ `{ok, images, added}`；`POST /api/sessions/<sid>/image/clear` → `{ok, images:[]}`；`POST /api/sessions/<sid>/image/remove` `{"n":N,"expect":[N…]}`（图片条上的 ×，只删这一张）→ `{ok, images, removed[, warning]}`；`GET /api/sessions/<sid>/image/file/<token>`（拖入图片的缩略图 / 灯箱原图，token 来自 `image/paths` 返回的 `files`）→ 图片字节，`Content-Type` 按文件头、`Cache-Control: no-store`、`nosniff`、CSP `default-src 'none'; sandbox`，404/413/415 见 §4.2 `read_drop_image`。`POST /message` 可带 `"expect_images":[N…]`（有它时 `text` 可以为空）；v1 的 `images`（随消息上传图片）仍 400。手机远程口（私有版）禁止 `image/paste`、`image/paths`（手机上的图片到不了 Mac）与 `image/file/*`（读的是 Mac 上的本机文件）；`image/remove` 允许。
- 可视化（§10）：`GET /api/sessions/<sid>/blob/<ref>`（图片字节）、`GET /api/sessions/<sid>/local/info`、`POST /api/sessions/<sid>/local/stat`、`POST /api/sessions/<sid>/local/open`；不需要 token 的只读预览地址 `GET|HEAD /preview/<cap>/<绝对路径>`（查询参数：`ccr_utf8=1` = GB18030 文本转成 UTF-8 返回；服务器文件另有 `ccr_head=N` 只取开头、`download=1` 下载，§10.10）
- 服务器文件（§10.10）：`POST /api/sessions/<sid>/srvfile/stat` `{"paths":[≤200]}` → `{"results":[{path,abs,real,exists,type,size,mtime,ok,kind,url,download_url,too_large,downloadable,readable,remote:true,openable:false,reason}],"preview_max","download_max"}`（token；只对服务器会话，本机会话 403；链路问题照常 503 `link_not_ready` / 504 / 409 `job_ended`）。手机远程口允许（只读、内容交给发请求的设备，不在 Mac 上执行任何东西，与本机文件的 `local/stat` + `/preview` 一致）。
- `GET /api/sessions/<sid>/subagents` → `{"subagents":[摘要…]}`；`GET /api/sessions/<sid>/subagents/<agent_id>` → `{"agent_id","gen","summary","meta","entries":[该子代理全部已缓存条目],"from","total","truncated"}`（每个子代理最多缓存 2000 条 / 8MB，超出从前面丢弃，`from`>0）。会话或子代理不存在 → 404。
- **API key**（认证/错误格式同上；**任何响应都不含明文 key**，校验错误不回显 key）：
  - `GET /api/api_keys` → `{"keys":[{id,name,masked,base_url,is_server_default,created_at,in_use}]}`（`in_use` = 引用它的本地会话数，含已退出的）
  - `POST /api/api_keys` `{name,key,base_url?,is_server_default?}` → `{"api_key":{…}}`；重复 409 `duplicate`，第二条服务器默认 409 `server_default_exists`
  - `PATCH /api/api_keys/<id>` `{name?,base_url?}`（base_url null/"" = 改回默认地址；key 本身不可改）
  - `DELETE /api/api_keys/<id>`：有会话在用 → 409 `api_key_in_use`（列出会话；已在运行的 claude 不受影响，重启/续接时需改选）；`?force=1` 确认后删除
  - `GET /api/api_keys/usage[?refresh=1]` → `{"usage":{id:{week_usd,today_usd,remaining_usd,unit,fetched_at,error,base_url}}}`（缓存 5 分钟，过期的自动重查，refresh=1 强制）
  - `POST /api/sessions` 可带 `api_key_id`（缺省/null = 服务器默认，与以前完全一致）；`POST /api/sessions/<sid>/restart` 可带 `api_key_id`（不带 = 沿用；null/"" = 服务器默认；所用 key 已删 → 409 `api_key_missing`）。
  - `GET /api/history` 的每项若在 `session_keys.json` 有记录则附 `"api_key":{"id":id|null,"name","missing":bool}`（id=null = 上次用的是服务器默认；没有记录则无此字段）。
- 输入框补全（§7「/ 命令与 @ 文件补全」，只读）：`GET /api/sessions/<sid>/complete/commands` → `{"commands":[{name, desc, src:"project|user|plugin", kind:"command|skill", hint?, plugin?, display?, link?}], "truncated"?, "notes"?, "target":"local|server"}`（只有磁盘上的自定义命令 / skills / 已启用插件的命令与 skills；CLI 内置命令是前端的静态表）；`GET /api/sessions/<sid>/complete/files` → `{"root", "entries":[相对路径，文件夹以 / 结尾，广度优先], "truncated"?, "target"}`。会话目录未知 409、目录不存在 404、ssh 失败 502 / 超时 504。手机远程口允许（只列名字，不读内容、不在 Mac 上执行任何东西）。
- 侧栏归属（§15.2）：`POST /api/sessions` 可带 `"project": true`（放进项目；缺省 / false = 在「聊天」里，非布尔 400）；`POST /api/sessions/<sid>/project` `{"in": bool}` → `{"ok", "in_project"}`（移入 / 移出项目，只改显示；非布尔 400，手机远程口允许）。meta 带 `in_project`。
- 防休眠（§12.2）：`GET /api/keepawake` → `{enabled, active, working, since, release_in, grace, dry_run, available}`（只读；没有传入 KeepAwake 时 `{available:false, active:false}`）；开关是 `POST /api/config {"keep_awake": bool}`（关掉立即放开；手机远程口 403 `remote_forbidden`）。系统通知（§12.1）：meta 带 `attn_at`（最近一次确认"需要操作"的时间，只在内存里）。
- 审批时附带说明 / 停止子代理（§4.2）：`POST /api/sessions/<sid>/amend` `{"index":int,"text":str,"expect":{指纹}}` → `{ok, state}`；`POST /api/sessions/<sid>/agents/stop` `{"agent_id"}` → `{ok, agent_id[, warning]}`；`POST /api/sessions/<sid>/agents/stop_all` → `{ok, stopped[, warning]}`。错误码见 §4.2。手机远程口允许（与回答对话框一样，只操作 claude）。
- 静态文件（`/`、`/static/*`，--dev 的 `/fixtures/*` 同样）：`Cache-Control: no-cache` + 弱 ETag `W/"<sha256 前 32 位>"`（按最终字节算，按（路径、mtime_ns、大小）缓存哈希，文件一变就变）；请求带 `If-None-Match`（逗号列表、`W/` 弱比较、`*`）命中 → 304（无 body，带 ETag、`Cache-Control: no-cache` 与安全头）。浏览器 / WKWebView 每次都来问，但没变就不用重下（`tests/test_server.py::TestStatic::test_etag_and_304`）。手机远程口（私有版）另对文本类响应做 gzip（只在远程口，本机口逐字不变；gzip 与原文共用同一个弱 ETag，带 `Vary: Accept-Encoding`）。
删除：permission、mode(set)、model(set_model) 旧接口。

## 5. fake 测试模式
一个**假的交互式 claude**（Python，用 ANSI/直接 print 画屏即可，不必 curses），在本机 tmux 里运行，读键盘（tty raw 模式），**画面文字尽量逐字复刻 fixtures**：启动时信任框（home 目录或 `CCR_FAKE_TRUST=1` 时出现）→ 输入框 + 状态栏 + 模式行；收到消息后显示 spinner 与 `esc to interrupt`，逐行"流式"输出回复（关键词：`/tool` 触发 Bash 权限框、`/write` 触发 Write 权限框、`/ask` 触发 AskUserQuestion、`/long` 慢速长输出可被 Esc 中断、`/md` 输出 markdown、`/agent` 仿真实格式派一个后台子代理：Agent tool_use →"Async agent launched…agentId: …"结果 → `<sessionId>/subagents/agent-<id>.meta.json` 与逐步写入的 `agent-<id>.jsonl`（3 次工具调用，夹杂 api-request*/attachment 行）→ meta.finished=true + `<task-notification>` 用户条目（`origin.kind=task-notification`、`promptSource=system`），屏幕底部显示子代理列表行；Esc 中断时子代理以 killed 结束）；`/model` 打开模型面板（6 个模型、可视窗口 4 行、↑/↓ 滚动、←/→ 调 effort、s/Enter/Esc）；`/effort` 面板；`/exit` 退出；Shift+Tab 循环模式行。写 `$HOME/.claude/sessions/<pid>.json`（status idle/busy/waiting）与 `$HOME/.claude/projects/<slug>/<sessionId>.jsonl`（完成消息后追加 user/assistant 条目，格式仿 `fixtures/transcript_interactive_59dd443a.jsonl`）。`--resume <uuid>` 时沿用该 id 并接着写。`HOME`/`TMUX_TMPDIR` 由测试/fake 模式提供的临时目录。
状态栏与真机同格式 `  user@host:~/proj ▱▱▱▱▱▱▱▱▱▱ 0% 0/1M $0.0000 [Haiku 5.5 · 1M · effort:low]`（每轮完成后上下文/花费增加），spinner 3s 后显示 `(Ns · ↓ N tokens · thinking with low effort)`（≥1000 写成 `1.2k`）；assistant 条目的 usage 与其上下文计数一致；`CCR_FAKE_STATUSLINE=0` 不画状态栏（测试统计的 transcript 后备，经 `cfg["fake_env"]` 传入）。
`--settings <文件>`：读取 `env.ANTHROPIC_AUTH_TOKEN`（及可选 `ANTHROPIC_BASE_URL`），在启动横幅下多显示一行 `API key: sk-test…1111 [@ <base_url>] (--settings)`（fake 专用，供端到端确认 claude 拿到了 `--settings`）；文件不存在/没有 token → 像真 CLI 一样报错退出。

- 子代理停止的模拟（仅 fake）：Ctrl+X Ctrl+K 两次 = 用户停止后台子代理；消息里含 `/agentstop` = Claude 调 TaskStop。
- 图片（仿 §1「图片」实测）：一次 bracketed paste 的整段是图片路径（单个原样路径，或 `shlex` 能拆开的多个转义 / 加引号路径，每个都是存在的图片文件）→ 输入框末尾加 `[Image #N]`（进程内递增、紧跟另一张图时补空格）；路径 + 文字、换行分隔 → 普通文字。`C-v` = 读剪贴板图片：**fake 绝不读真实剪贴板**，生成一张示意 PNG；`CCR_FAKE_CLIPBOARD=none` 时什么都不发生（模拟剪贴板里没有图片）。退格整块删占位。输入框有插入点（仿真机）：← / → 在 `[Image #N]` 上整块跳，退格删光标前的一个字符或整块占位（两边空格留着），打字 / 粘贴 / 新图片插在光标处（插在中间不补空格），Ctrl+U 删到本行行首；每次重画后把隐藏的硬件光标停在插入点（`ESC[行;列H`，tmux `#{cursor_x}/#{cursor_y}` 读得到）。直接给 `input` 赋值 = 光标放到末尾（与以前一样）。提交时回显下每张一行 `⎿  [Image #N]`，transcript 写 `[文字块, 图片块…]` + `imagePasteIds` 与 isMeta 的 `[Image: source: 路径]`（Ctrl+V 的没有）；回复首行带「（含 N 张图片）」。
- CLI 2.1.353 的安全检查框（仿 §1 真机，版式与 `fixtures/tui_screens_cli_2_1_353.ndjson` 一致）：消息里含 `/safety` → 主代理的框（`│ Dangerous rm …` 原因 + 每秒倒数，`CCR_FAKE_AUTODENY` 秒后（默认 120）自动拒绝：`Not run · permission denied`、tool_result `is_error`）；`/safetylong` → 同上但命令是 70 行的 heredoc，框比终端高、顶部被挤出屏幕、提示行上面一行 ` ↑ N more lines`；`/safetysub` → 标题带 `· from the general-purpose agent`、没有倒数。不论权限模式都弹；提示行小写；附带说明同上；选 Yes 也绝不执行任何命令。
- 进度测试钩子（仅 fake，真实模式不读）：`app.py --fake --fake-delays probe=…,connect=…,keeper=…,boot=…,unreachable=J1+J2`（隐藏参数，各阶段人为延迟或让某作业连不上）；`<数据目录>/fake/ended_jobs` 里列出的作业视为已结束；`CCR_FAKE_BOOT` 让假 claude 延迟出第一帧。测试：`tests/test_opprogress.py`（阶段顺序、本机与服务器、失败文字、并发只执行一次、信任框、stalled、旧作业已结束时续接不挂起）。
- 权限框的「附带说明」与底部子代理列表（仿 §1 真机）：权限框第一项 Yes / 最后一项 No 上 Tab 进入 / 收起说明输入（`Yes, <说明>`，空的时候是占位文字；收起时文字保留，Ctrl+U 清空，离开该项时空说明丢弃；输入时数字 / s / y / n 都是文字；Esc 仍是取消整个对话框）；Enter：Yes + 说明 = 照常执行、transcript `[tool_result, text]`、屏幕回显 `❯ <说明>`；No + 说明 = `Not run · rejected`、拒绝文字带 `the user said:`、本轮不中断接着回复。`/agents2` 同时派两个后台子代理（`fake 子代理甲` / `fake 子代理乙`，本轮立即结束，各在后台跑约 20 秒；4 秒后列表行换成"进度摘要"）。列表焦点：输入框里 ↓ →（有后台 shell 时先到任务胶囊）→ 列表，↑/↓、x 停止（stoppedByUser + `<status>killed</status>` 通知、行 `stopped · Ns`，再按 x 清掉）、Esc 回输入框；焦点在列表时其它文字忽略。Ctrl+X Ctrl+K 没有后台子代理时显示 `No background agents running`；停止后的行留在列表里直到清掉或下一条消息。硬件光标在说明输入时停在说明末尾。

## 6. fixtures
- `fixtures/tui_screens_stream.ndjson`：`{"name","t","plain"[, "esc"]}` 每行一个画面；`stream_frames` 一行含 29 帧流式过程 `frames:[{t,s,status}]`；包含 trust、ready、after_stream、ask、ask_down、pasted、busy_count、interrupted 等（注意本次录制中 perm/model 画面因时序不准不可用）。
- `fixtures/tui_screens_dialogs.ndjson`：ready、slash_popup、model、model_right、model_down、model_after_esc、effort、effort_after_esc、perm（Bash）、perm_after_esc、perm_write（Write）、perm_write_after_3、final；含 `sess`（sessions json 实测）。
- `fixtures/transcript_interactive_59dd443a.jsonl`：交互模式 transcript。
- `fixtures/diff_panel/*.txt`：右侧 diff 面板真机画面（CLI v2.1.331，fullscreen，200×50 及 260/143/120/109 宽；路径已换成中性路径），含左栏权限框、流式输出、spinner、interrupted。
- `fixtures/image_paste/*.txt`：CLI 2.1.332 macOS 真机输入框里有图片的画面（只有图片、两张 + 文字、多行、忙时、只有图片的消息提交后、排队）与 `transcript_image.jsonl`（只保留 user / assistant 文本与图片块，路径换成 `/tmp/imgs/`、cwd `/tmp/proj`，状态栏用量数字换成中性值）；`fixtures/tui_screens_images.ndjson` 是其中 4 帧，供回放页第 1e 节使用。
- `fixtures/cli_2_1_332/slash_popup_wrapped.txt`、`slash_popup_builtin.txt`、`tasks_panel_busy.txt`：真机 / 补全列表（长说明折行；用户 skill 与插件名已换成中性的 `/long-skill`、`/demo-plugin:setup`）与 CLI 自己的任务清单面板；`fixtures/transcript_tasks_2_1_332.jsonl`：真机 Haiku 4.5 的 TaskCreate ×3 + TaskUpdate（含一次参数错误被拒），只留 user / assistant 条目、去掉 thinking，cwd 换成 `/tmp/proj`。
- `fixtures/cli_2_1_332/amend_*.txt`（权限框附带说明的各状态、Write 权限框、Esc 取消、发送后的画面）、`amend_cursor.json`（对应的终端光标）、`amend_transcript.jsonl`（只保留 user / assistant / turn_duration，路径换成 `/tmp/proj`）、`agents2_*.txt`（列表焦点、任务胶囊、x 停止 / 清掉、进度摘要、Ctrl+X Ctrl+K 两次）：CLI 2.1.332 真机，状态栏换成中性值；`fixtures/tui_screens_tuiact.ndjson` 是其中 8 帧（带后端解析结果）+ 该 transcript，供回放页第 14j 节使用。
- `fixtures/tui_screens_cli_2_1_353.ndjson`：CLI 2.1.353 真机权限框（2026-12-19，`{"name","plain"}`，第一行 `_about`）：`perm_safety_main` / `perm_safety_sub`（安全检查框，主代理带倒数 / 子代理带来源）、`perm_safety_main_clipped` / `perm_safety_sub_clipped`（顶部被挤出屏幕）、`perm_safety_sub_clipped_amend_yes` / `_no` / `_amend_no`（Tab 进入说明、光标在 No、No 上 Tab）、`perm_manual_bash` / `perm_manual_write`（manual 模式普通权限框，小写提示行）、`safety_autoblocked`（倒数结束后 CLI 自动拒绝的画面）。路径是测试目录 `/private/tmp/ccr-pend/work`。
- v1 的 stream-json fixtures 删除。

## 7. 前端—— Orca 风格保持不变，数据源改为 transcript + 屏幕
- 消息区：渲染 transcript entries（user/assistant/tool_use/tool_result/system，沿用 v1 历史渲染与 markdown 安全渲染），按 `uuid` 去重，`reset` 时整体重建。
- **实时草稿（逐字回显）**：当 `screen.state.busy` 或 `live` 非空时，在消息流底部显示"生成中"卡片：spinner 文本 + `live` 内容（等宽、弱化色、随每帧更新，自动滚动）；对应 assistant 条目到达后草稿隐藏（或空闲后隐藏）。
- **对话框卡片**（消息流底部、输入框上方）：
  - permission：工具名、描述、预览（等宽）、问题；每个选项一个按钮（`choose(index)`）；"Esc 取消"按钮。
    CLI 2.1.353：`agent` → 工具名旁的小标签「来自子代理 general-purpose」；`reason` → 醒目的一行「安全检查：…」（错误色）；`warning` → 弱化的一行；
    `auto_deny` →「Claude Code 将在 1:49 后自动拒绝（避免无人值守时一直卡着）」（警示色，悬停看终端原文），随屏幕每秒更新但**不重建卡片**
    （`dialogKey` 不含倒数，`renderDialogSlot` 里像 `updateSelection` 一样只改文字——否则「附说明…」输入框里用中文输入法打字会被打断）；
    `clipped` → 工具名位置显示「工具调用（工具名在终端里超出了屏幕）」，下面一行说明「终端里的确认框比屏幕高，顶部（工具名、命令开头）超出了终端，
    这里只显示看得到的部分；完整命令见上方的工具调用（子代理的在子代理抽屉里）」；`more_above` → 预览上方「↑ 上面还有 N 行」。小写提示行原样显示。
  - question：header、问题、选项（label+desc）按钮；`Type something.` 选项点击后显示文本框，提交 = `choose(index)` 后 `paste(text, enter=true)`（后端提供 `POST /message` 即可，或前端先 choose 再 message）。
    CLI 2.1.346 的新版提问框：`Type something else` 同样显示成「自己输入…」（以前认不出新版式 → generic 卡片、点了只在终端里选中这一项、没有输入框）；
    多选题选项前画勾选框（点一项 = `choose` = 终端里 Enter 勾选 / 取消），Next / Submit 显示成主按钮「下一题」/「提交」，自由输入的按钮叫「填好并勾上」；
    多题显示标签 chip（答过的打勾）和「← 上一题」「下一题 →」（= 在终端里按 ← / →，`POST /keys`），Submit 页列出各题答案、`Submit answers` 是主按钮。
    「自己输入」框只属于当前这道题：换到下一题 / Submit 页、或文字已经填进终端（那一项不再是自由输入项、光标也不在上面）就收起。
    `_dialog_sig`（按键后判断终端有没有响应）含问题与勾选状态；多题提问框的提示音指纹只看标题（标签名），用户点着往下答不算新的"需要操作"。
  - trust：路径 + 两个选项按钮（原文显示，含"home 目录仅本次有效"说明行）。
  - generic：原文行 + 选项按钮 + 键盘区（↑ ↓ ← → Enter Esc Tab）。
- **模型/effort**：输入框底栏的胶囊 `[✦ 模型 │ effort]` 显示当前模型与 effort（从 `status_line`/对话框解析，或来自 /model 面板的 current 行与 effort）；胶囊左半（切换模型）→ `POST /model_picker` → 弹窗：完整模型列表（name + desc，✔ 当前）、effort 分段选择（low/medium/high/xhigh/max）、按钮"仅本会话（s）"（主按钮）/"保存为默认（Enter）"/"取消（Esc）"→ `POST /model` 或 `cancel_dialog`。若屏幕出现 model 对话框而非由弹窗打开（用户自己输入 /model），也用同一弹窗呈现。胶囊右半（effort）→ 只调 effort 的弹窗 → `POST /effort`。两半各自 hover / title；已退出、有对话框、运行中、断线时都禁用（title 说明原因）。
  - effort 被锁定（meta `effort_locked`）：胶囊显示锁图标 + 实际档位、警示色，tooltip 写明原因与解决办法（清除环境变量后重启会话）；调整 effort 弹窗与切换模型弹窗都显示锁定提示；锁定失败显示「没有生效：…」并保持弹窗打开；effort 弹窗选 max（或模型弹窗提示行没有 `Enter to save`）时「保存为默认」置灰并说明原因。前端只接受 low/medium/high/xhigh/max 五档，提示（`appliedToast` / `resultText`）任何情况都不显示 null / undefined；`result_unknown` 显示「结果未知，请查看终端面板」。
- 权限模式：底栏模式 chip 显示 `mode`（中文名；英文 id 在 tooltip），点开模式列表（§13.3）；旁边「Shift+Tab」小按钮 → `mode/cycle`。
- **输入框底栏**（`static/composerbar.js` 的 `ComposerControls` + 统计条；参考 T3 Code 的 composer footer）：textarea 下方一行，固定 32px 高、`flex-wrap: nowrap`，从不换行（WebKit 没有滚动锚定，底栏高度一变时间线就跳）。左 = `[✦ 模型 │ effort] [🛡 模式 ▾] [Shift+Tab]`（统一 ghost 控件：28px 高、圆角 8px、透明底，hover / 菜单打开时填充，按下微缩，禁用变淡但仍显示 title）；右 = `◔ 3%  $0.04  35 tok/s` + 中断（busy 时）+ 发送。左侧控件组可收缩并裁切（模型名先省略号截断），右侧永远完整。模型/effort 部分与模式部分各有 key，内容不变不重建；模式列表打开时模式变了 → 在新 chip 上重新打开（内容刷新），换会话则关闭。运行中提示写进 textarea 的占位文字（先改占位文字再测高）。按底栏宽度用容器查询 `composer` 分级折叠：≤680px 中断只留图标、模型名最多 120px；≤600px 去 tok/s；≤520px 去花费、`Shift+Tab` 写成 `⇧Tab`、模式 chip 去下拉箭头；≤420px 只留上下文圆环、模式 chip 只留图标、模型名最多 72px。
- 会话头部：标题、状态、本机/job 徽章、cwd、API chip、后台 shell chip、错误 chip、中断/终端/重启/关闭按钮（头部按钮按容器查询 `chat-hd` ≤720px 只留图标）。
- **统计条**（`static/stats.js` 的 `StatsBar`，输入框底栏右侧、发送/中断按钮左边；只读，无任何按钮/请求）：数据 = `meta.stats`。上下文 = 16px SVG 圆环（viewBox 24、r=9.75、描边 3、旋转 -90°、`stroke-dasharray` = 周长、`stroke-dashoffset` 用 CSSOM 设置、0.5s ease-out 过渡，减弱动效时关闭）+ 百分比（>80% 警告色、≥95% 危险色，圆环与百分比同色；transcript 后备时前缀"约"；只有 token 数没有百分比时不画圆环、直接显示 `28.3k`），「上下文」与 `25k / 1M` 在 tooltip 第一行（`上下文已用 3% · 25k / 1M`，其后是来源说明）；transcript 后备时 tooltip 第 3 行写窗口来源（「窗口 1M：来自 /context（…）」「按模型 X 推断（Claude Code 2.1.331 内置模型目录）」「模型 X 不在内置模型目录里，按 Claude Code 的默认 1M 计」「模型名 / 状态栏 / /model 面板里有 [1m] 或 1M」「本会话 X 的上下文曾超过 200k，按 1M 计」「默认估算」，后几种附「运行一次 /context 可得到准确值」），百分比按 used / limit 的原始值显示；`$0.0037`（null → `—`，tooltip 说明"来自 Claude Code 状态栏、本程序不估价"）；忙时 `● 46 tok/s`（生成中；还没有 token 数时 `— tok/s`）/ 空闲时 `35 tok/s`（「上一轮」与口径 tokens ÷ 用时、含 thinking 在 tooltip）。数字等宽（tabular-nums + min-width），宽度不抖。该元素只建一次，boot 时挂进底栏的固定槽位 `#composer-stats`，之后原地更新、不随任何重建移动。折叠见上「输入框底栏」。颜色变量 `--stats-track/--stats-fill/--stats-live` 在浅色 `:root` 与深色 `:root[data-theme="dark"]` 都有定义。
- **终端面板**（可开关）：显示最新屏幕原文（等宽，`GET /screen` + screen 事件）+ 键盘区（↑ ↓ ← → Enter Esc Tab Shift+Tab 1–4 s y n Ctrl+C）→ `POST /keys`。用于任何未识别情况的兜底。
- 新建会话对话框：jobid、目录（浏览）、可选：模型（文本，带最近一次 model_list 的候选）、权限（默认=不加参数/各模式/跳过权限）、effort（默认/各档）、**API**、标题、侧栏「放进项目」（§15.2）。
- **API key**（`static/apikeys.js`）：
  - 「API」下拉（新建、从历史续接、重启、换 API 共用）：`服务器默认（settings.json）`（有服务器默认条目时附其名称与用量）+ 已保存的 key（`名称 · 掩码 · base_url 或"默认地址" · 近7天 $x`）+「管理 API key…」。所选 key 已删除 → 显示"（已删除，请改选）"并拦住提交。
  - 管理弹窗：每行 名称、掩码、base_url（空 = "默认地址"）、「近 7 天 $12.34 · 今日 $0.01」（tooltip：余额、更新时间或失败原因）、在用会话数、编辑（名称 / base_url）、删除（在用时二次确认 force）；"刷新用量"按钮（`?refresh=1`）；新增 = 名称 + key（密码框，提交后清空）+ 可选 base_url + "这是服务器默认 key"勾选。打开时拉取用量（后端 5 分钟缓存，过期自动重查）。
  - （2.17）同一时刻只有一个真正的模态对话框：已有对话框时新对话框挂在最上层对话框里面、用非模态 `show()` 打开，下层内容 inert，Esc 只关最上层，下层关闭时先关嵌套的（`dialogs.js` `modal()`；朋友在 dmg 版 WKWebView 里叠放 showModal 时 base_url 等输入框打不进字，根因未能复现，按最可能原因处理）。管理弹窗的新增表单每个输入框一行加标签；key 输入框是文本框 + `-webkit-text-security: disc`（整个弹窗不再有 `type=password`，避开密码自动填充），base_url 的 placeholder 只是 `https://…`、「留空 = 用什么地址」写在框下；每条 key 有「修改地址」（打开编辑弹窗、焦点落在 base_url 并全选）。地址显示顺序：自己的 → `xxx（默认）`（设置里的默认 base_url）→ `默认地址（settings.json）`。设置弹窗有「默认 base_url（API key）」（保存按钮 / 回车 / 失焦保存，格式错误就地提示；`GET /api/api_keys` 返回 `default_base_url`，`POST /api/config` 接受 `default_base_url`，"" = 清除）。
  - 会话头 API chip：显示所用 key 名称（服务器默认 = 服务器默认条目名称或"默认 API"；已删除标出），tooltip 含 base_url 与近 7 天/今日/余额；点击 =「换 API 重启续接」：说明 claude 只在启动时读 key、会 `/exit` 后以 `--resume` 用新 key 续接同一段对话（几秒到半分钟，模型/effort/模式保留），改选后提示"换 key 后提示缓存可能失效，下一条消息会在新 key 上重新读取整段历史，可能更慢、更贵一点"；正在回复或有对话框时再弹确认"切换会中断当前这一轮回复/对话框，确定？"。重启遇 409 `api_key_missing` → 直接弹改选。
  - 左侧会话列表每项、历史列表每项（有记录时）显示小标签（key 名称；服务器默认 = "默认"或服务器默认条目名称；已删除用警告色）。
  - 从历史续接：API 下拉默认选中该 claude 会话上次用的 key（`history[].api_key`），旁边提示"该会话上次使用：xxx"；上次的 key 已删除 → "上次使用的 key「x」已删除，请改选"；没有记录才默认"服务器默认"。改选其它 key 允许，并显示上面的代价提示。
  - 颜色变量 `--api-chip-*` / `--api-tag-*`（浅色 `:root` 与深色 `:root[data-theme="dark"]` 都定义）。
- 输入框：Enter 发送（IME 组字不发送）、Shift+Enter 换行；有对话框时禁用并提示"请先处理上方对话框"；运行中占位文字为"运行中：新消息会进入 claude 的输入队列"；"中断（Esc）"按钮在 busy 时显示（底栏与头部各一个）。
- **输入框 ↑/↓ 历史**（`static/prompthist.js` + `AutoSize.caretEdges`；用户需求，行为参考终端里 claude 的 ↑/↓）：纯前端，只改输入框，不发请求、不按任何键。历史 = 当前会话时间线上的用户文字消息（`kind:'user'`，跳过被截断的、只有图片的；/ 命令、! shell、系统注入消息本来就不是 user 条目）+ 本页发出、transcript 里还没出现的消息（运行中排队的；发送前就记 `{text, n=发送前的消息条数}`、发送失败撤回，在 transcript 第 n 条之后对上即去掉，之后又来了 3 条仍没对上也去掉；/clear 后照样能翻到）；相邻重复只留一条。不带修饰键、不在输入法组字中、没有选中文字、slash 补全列表没打开时：光标在**第一个视觉行**（自动折行也算行，用 AutoSize 的镜像量“开头到光标所在词末尾”的高度；“词”只算拉丁字母这类，遇到中日韩文字就停——中文可在任意两字之间折行）按 ↑ → 上一条、光标放开头（连按继续往前；最早一条之后交给浏览器）；正在浏览且光标在**最后一个视觉行**按 ↓ → 下一条、光标放末尾，翻过最新一条恢复开始浏览前的草稿。开始浏览时对列表做快照；输入框里正好是最新一条时跳过它。改过调出来的内容 → 退出浏览、改后的文字就是新草稿（不丢字）。浏览状态挂在该会话的草稿上；发送后重置。输入框禁用（对话框 / 已退出）时不处理。
- **左侧 prompt 小格子**（`static/minimap.js` 的 `PromptMinimap`；用户需求，移植自 T3 Code 的 TimelineMinimap，MIT）：纯前端只读覆盖层，不发请求、不按任何键、不碰剪贴板。`#chat-host` 里只挂一个（`position:absolute`，宽 72px、`z-index: 4`：高于时间线与「最新」按钮，低于输入框弹层 / 抽屉 / 侧栏抽屉 / 弹窗 / 灯箱；自身 `pointer-events:none`），跟随当前会话与历史预览（`renderAll` 里 `setSession`），没有会话时隐藏，子代理抽屉里没有；不改变 `.chat-col` 的宽度 / 位置和时间线高度。条目 = 时间线上每条 `kind:'user'`（含只有图片的），少于 2 条不显示；条目列表只在 render.js 的 `state.onFlush` 钩子（`flushSession` / 「显示更早」/ `revealItem` 之后）里增量同步，条数变了才重建横条。外观：每格 2px 高、24px 宽、左对齐，`top = i/(n-1)·100%`，小格子竖向居中、离左边 12px，高度 `min((n-1)·8px, max(4rem, 100% − 9rem))`（T3 是 100% − 14.75rem，它的时间线区域含输入框，我们的不含；上下各留 4.5rem 放得下两端的预览卡和箭头）；默认 `scaleX(.333)`，悬停（或键盘高亮）那一格 1、相邻 .667、再远一格 .417（`data-d`），只动 transform / opacity（0.15s，减弱动效时无过渡）。一轮 = 本条用户消息到下一条之前，与视口相交的轮次 `data-in-view=true` 加深（视口只剩尾部草稿 / 对话框时算最后一轮）；滚动时 rAF 节流、二分查找已渲染条目的位置，值不变不写 DOM。颜色 `--pmap-strip / --pmap-strip-hot / --pmap-strip-inview / --pmap-card-bg / --pmap-card-border`（浅色 / 深色各一套）。预览卡（悬停 / 键盘高亮时）：小格子右侧 32px、宽 320px（按 `#chat-host` 收窄，不出右边、不撑出横向滚动）、以该格为中线、`pointer-events:none`；第一行 = 用户文字（一行省略号；只有图片 → 「图片消息（n 张）」），下面 = 该轮最后一段助手文字最多 3 行；都是纯文本（粗略去 markdown 记号，最多处理 1500 字）。点击 / Enter / 空格：目标在 `renderStart` 之前 → `revealItem` 先补渲染（与「显示更早」同法保持滚动位置），再把消息顶端滚到视口顶端下方 24px（平滑；减弱动效时瞬移），离开底部时先 `view.stick=false`，之后新内容照旧出「最新」按钮；mousedown 拦掉，不抢输入框焦点、不开始选文字。当前下标 = 视口（顶端 25px 以下）里第一条可见的用户消息，没有就是正在读的那一轮；上 / 下箭头（悬停或聚焦小格子时出现）= 当前下标 ±1，最前一条时「上一轮」禁用、已到底（差 ≤1px）时「下一轮」禁用。键盘：小格子是一个可聚焦按钮，聚焦时高亮当前那一格，↑ / ↓ / Home / End 移动高亮，Enter / 空格跳转，失焦清除（只处理自己的按键，不影响输入框 ↑/↓）。滚轮在小格子上 → 转发给时间线（`passive:false` + `preventDefault`；deltaMode 行 = 16px、页 = 时间线可视高度；触控板直接滚，普通滚轮 150ms 缓动，减弱动效时直接滚）。从别处按下开始的拖动（选文字）经过小格子 → 整个小格子 `pointer-events:none` 穿透，松开（或下一次不带按键的 mousemove）后恢复。显示条件：左侧留白 = `#chat-host` 左边到 `.chat-col` 内容起点（含 col 的左内边距与滚动条槽：那里本来就空着；不含的话 1000px 宽窗口留白为 0、小格子完全不能用）≥ 48px 时常驻；否则平时透明，只在 `(pointer: fine)` 下悬停 / 聚焦时 0.15s 淡入（非精确指针不显示）；命中宽 = clamp(留白 − 12, 0, 40)，为 0 时不可交互，< 14 时箭头不可点。`#chat-host` 尺寸变化（窗口缩放、侧栏开合、终端面板 / 右侧预览面板 / 子代理抽屉）由 ResizeObserver 重新测量。
- **重启 / 续接进度横幅**（`static/opprogress.js`）：位于输入框上方（替换「在新作业上续接」等提示条，点哪里就在哪里看到反馈，不随时间线滚动）：当前阶段 + 转圈 + 「第 n/m 步」+ 已用秒数（每秒原地更新）+ 已完成阶段打勾并标用时；阶段超过 `slow_after` 显示 `slow_hint`（如「比平时慢，仍在进行（gpu-cluster 的 Slurm 偶尔不稳）」）；失败显示原因与「重试」，作业已结束时按钮换成「在新作业上续接」。进行中时会话头重启按钮转圈并显示「正在重启…」/「正在续接…」，换 API、改 jobid、关闭一并禁用；时间线尾部的「正在启动 claude…」不再重复显示；HTTP 请求本身失败也写进横幅，不再弹 toast。
- **本地命令输出**：/context → `static/ctxcard.js` 卡片（总量 + 用量条：颜色取 CLI 的 ANSI 颜色、自动压缩预留在最右用斜纹；分类表；自动压缩窗口；小节，有分组的可展开；原文可展开：ANSI 上色、方块固定 1ch 宽对齐、灰色用 `--text-3`）；其它带 ANSI 的命令输出显示为上色的等宽原文（以前 `[38;5;245m` 之类控制码原样露出）。颜色变量 `--ctx-free` / `--ctx-buf` 浅色、深色都有定义。
- **排版细节**（参考 T3 Code，`style.css` / `render.js`）：消息的「时间 + 复制原文」：时间一直显示（2026-11-28 用户要求），复制按钮悬停（或键盘聚焦）才出现（opacity，位置照占）——用户消息在气泡左侧，助手只在一轮最后一段文字下方，绝对定位在条目间距里、不改变布局；相邻工具卡拼成一组（共用圆角外框、1px 分隔，组摘要即组标题）；输入框与消息列同宽同中线；「最新」按钮是输入框上方居中的半透明胶囊；实时追加的少量条目/新对话框/草稿 0.24s 淡入，草稿"工作中"状态文字有闪光；`prefers-reduced-motion` 下所有动画停住（`animation-iteration-count: 1`）。
- 去掉 v1 的：审批 control_request 卡、v1 的 cost 计算（v2 花费见统计条）、v1 的 slash 自动补全（v2 的补全见下文「/ 命令与 @ 文件补全」）、v1 的图片附件上传（交互模式改为 claude 自己的 Ctrl+V / 粘贴图片路径，见下条）。
- **发图片（本机会话，`static/attach.js`；用户需求：截屏后不用先存文件再贴路径）**：做法 = 用户在终端里的操作，本程序不读写剪贴板、不另存文件。
  - ⌘V：输入框 `paste` 事件的 `clipboardData` 里有图片文件 → `POST /image/paste`（后端按 Ctrl+V，claude 自己读剪贴板）；只有图片时 `preventDefault`，同时有文字时文字照常粘进我们的输入框（只拦图片）。浏览器给的 File 只在本页内存里做一张缩略图（blob URL，屏幕上对应的 `[Image #N]` 消失时释放）。服务器会话 / 手机远程口 / 已退出 / 有对话框 / 断线：不发请求，toast 说明（服务器会话：「服务器会话暂不支持直接发图片：远端的 claude 读不到这台 Mac 的剪贴板（文字已照常粘贴）」）。
  - 拖放：`window` 上全局拦 `dragover` / `drop`（`dataTransfer.types` 含 `Files` 时 `preventDefault`，防止浏览器 / WKWebView 把文件当导航打开）。原生窗口（§14.6）把被拖入的本机文件路径以 `ccr-native-drag`（`phase: enter|leave`）/ `ccr-native-drop` 事件交给页面：图片 → `POST /image/paths`；其它文件 = 终端拖放：转义后的路径插到我们输入框的光标处（前后补空格）；服务器会话只提示。浏览器（以及原生窗口里没有文件路径的拖动，如从网页拖来的图片）拿不到路径：toast 提示改用 ⌘V（截屏时加按 Control 直接存进剪贴板）。拖动经过时 `.main` 上显示覆盖层（虚线框 + 卡片，`pointer-events:none`；可放 = 说明几张图片进 claude 输入框、几个文件以路径插入；不可放 = 警示色说明原因）。
  - 图片条（`ImageTray`，输入框 `composer-box` 顶部一行；用户需求「放进去图片之后能不能有个叉叉删除；既然是可视化，希望是小的预览图，也可以点击放大查看」）：数据 = 屏幕解析的 `input.images`（claude 输入框里此刻真正有的 `[Image #N]`）+ 进行中的图片操作。每张 = 56px 方形小缩略图（`object-fit: cover`、10px 圆角、左下角 `#N` 角标）：⌘V 的用浏览器 paste 事件给的图片（blob URL，只在本页内存里）；拖入的经 `GET image/file/<token>`（§4.3，带 token 头 fetch → blob URL；加载中转圈，读不到 / 太大显示图片图标）；页面刷新后 ⌘V 的没有数据了 → 图片图标 + tooltip 说明（不为此读剪贴板）。有缩略图的是按钮（`aria-label`「放大查看 [Image #N]」），点了用灯箱（§10.2）打开原图，图片条上有图的几张可 ←/→ 切换，拖入的另有「在 Finder 中显示」；右上角 ×（20px 圆钮，`aria-label`「删除 [Image #N]」，键盘可达）= `POST image/remove {n, expect: 图片条此刻的编号}`，只由点击触发、点 × 不会打开灯箱；删除进行中那一张变淡、说明换成「正在从 claude 的输入框里删掉 [Image #N]…」、× 暂时都不显示（一次一张）。服务器会话 / 已退出 / 对话框 / 断线 / 其它图片操作进行中没有 ×。说明「在 claude 的输入框里，发送时和文字一起发出」；进行中转圈「正在让 claude 读取剪贴板里的图片…」；输入框里还有别的文字时警示色说明「发送时会先确认清空（图片也会一起清掉）」（× 仍可用：后端按光标逐张删，文字不动）；「清除」= `POST /image/clear`（只由点击触发；有别的文字 / 进行中 / 已退出 / 对话框时不显示）。图片操作结束后马上 `GET /screen` 取一帧最新屏幕（推送的屏幕帧有节流，图片条不闪回旧状态）；缩略图在屏幕上出现过、之后又没了才释放（刚加进来、屏幕帧还没到的保留最多 10 秒）。很多张时横向滚动，不换行、不撑宽；内容不变不重建；输入框只多出这一行的高度（约 66px），textarea 的 autosize 不受影响。
  - 发送：图片操作进行中时先等它结束并 `GET /screen` 取一帧最新屏幕（等待期间再按回车不重复发）；总是带 `expect_images`（图片条上此刻的编号，可以是空数组：屏幕上冒出用户没看到的图片时后端 409 `images_changed`，不会把它一起发出去），有图片时文本框为空也能发（只发图片）；只有图片的消息不进 ↑/↓ 历史。409 `images_changed` 等错误照常 toast、文字放回输入框。
  - 时间线：带图片的用户消息里 CLI 把开头的 `[Image #1] [Image #2] ` 也写进了文字，图片已在气泡里显示，渲染时去掉这串开头的占位（↑/↓ 历史、小格子预览、待出现消息的对账都按去掉后的文字）；isMeta 的 `[Image: source: …]` 不显示。
  - 颜色只用现有变量（`--bg-subtle`、`--border-strong`、`--text-2/3`、`--accent(-soft)`、`--warn`），浅色 / 深色同一套写法（回放页第 1e 节量对比度）。
- **粘贴的内容**（`static/pasted.js`，CLI 2.1.336 冒烟发现；真机样例 `fixtures/transcript_pasted_bg_2_1_336.jsonl`）：CLI 把长粘贴写成用户消息里的 `<pasted_content id="3aab">\n原文\n</pasted_content id="3aab">`（结束标签也带 id，前后可以有用户自己打的文字）。时间线上每个粘贴块显示成用户气泡里的「粘贴的内容」折叠块（`details.paste-block`，回形针图标 + 「N 行 · M 字」，**默认折叠**，展开状态记在条目上、重新渲染不丢；正文最高 50vh 可滚动），前后的文字照旧是 `.user-text`。条目的 `text` 存**去掉标签后的纯文字**（粘贴原文接在前后文字之间）——↑/↓ 历史、左侧小格子预览、复制按钮、待出现消息的对账都按它；会话内查找搜粘贴原文（块头部的「粘贴的内容」/ 行数不算），命中在折叠的块里时展开它（「在折叠的「粘贴的内容」里」）；引用回复照常（选中块里的文字）。后端标题 / 历史列表（`history.clean_title_text`）去掉标签、保留内容。没有结束标签的不认（原样显示）。
- 对话框卡片的选项按钮 `choose` 总是带卡片渲染时的指纹 `expect`；409 `dialog_changed` → toast"对话框已变化，请重新确认"并立即 `GET /screen` 刷新卡片。
- 作业已结束（meta.link=`ended`）：横幅"作业 J 已结束，可在新作业上续接"+"在新作业上续接"按钮（= 改 jobid 续接），头部"重连"变成"换作业续接"，不再显示"正在自动重连…"。
- 关闭/重启遇 409 `link_down` → 确认框"强制关闭/强制重启"（带 `force:true`）；删除遇 409 → 确认框"强制删除"（`DELETE ?force=1`）。meta.state=waiting 但画面没识别出对话框时，横幅引导打开终端面板。
- **子代理**（`static/subagents.js`）：输入框上方的托盘**只列出正在运行的子代理**（状态图标、description、agentType · model、实时走秒、工具调用次数、最近一个动作）；子代理完成/失败/终止后立即从托盘移除，没有运行中的子代理时托盘隐藏（用户要求）；点击任一项（或 Agent 卡上的"查看过程"、结束通知行）打开右侧抽屉：顶部 prompt / 状态 / usage / 结果，下方复用主聊天渲染器显示完整过程并实时追加。主聊天里 Agent/Task 卡显示子代理状态行；`<task-notification>` 不再显示为用户消息，而是小系统行"子代理「…」已完成 · 2.8s · 0 次工具调用"（结果可展开）；其它 `promptSource=system` / 非 human 的 `origin.kind` 注入消息显示为系统行（历史预览同样处理，`ccr/history.py` 保留 `origin.kind`/`promptSource`）。
- **后台命令的结束通知**（`static/bgtask.js` + `ccr/subagents.is_bg_command_note`，CLI 2.1.336 冒烟发现）：Bash `run_in_background` 结束时 CLI 也注入一条 `<task-notification>`（`origin.kind = task-notification`、`promptSource = system`），但 summary 是 `Background command "<描述>" completed (exit code 0)`、没有 `<result>` / `<usage>`，task-id（如 `bkt13gx2f`）也符合子代理 id 的形状——以前被当成子代理（冒烟会话多出 6 个「子代理」、时间线写「子代理「Background command …」已完成 · 查看过程」）。现在：summary 以 `Background command|bash|shell "` 开头，或 tool-use-id 对应带 `run_in_background` 的 Bash 调用且没有结果 → 后台命令；tool-use-id 对应 Agent / Task 调用时一律按子代理。后端不为它建子代理（不进托盘、不计数）；时间线显示一行「后台命令已结束：<描述>（退出码 0）」（描述取 Bash 调用的 `description`，没有就取 summary 里的；退出码非 0 / failed = 「后台命令失败」红色，killed = 「后台命令已停止」黄色），没有「查看过程」与按钮；那张 Bash 卡的状态从「已在后台运行」变成「后台已结束（退出码 0）」/「后台失败（退出码 1）」/「后台已停止」。真的子代理通知不受影响。
- **输入框：/ 命令与 @ 文件补全**（`static/complete.js` + `static/slashcmds.js`，后端 `ccr/complete.py`；参考 Orca 的动态命令列表、T3 的 @ 文件补全，只看思路）：
  - `/`（只在输入框开头、`/` 后没有空白和 `/`）：弹层列出 CLI 内置命令 + 自定义命令。内置 = 按 CLI 版本的静态表（2.1.332：真机空输入框只输入 `/`、按 ↓ 翻完补全列表逐项记录，85 项 = 80 项内置命令与随 CLI 附带的 skill + 用户自己的 skill + 插件命令；别名取自同版本二进制里的命令定义；中文说明，英文原文在悬停提示），会话的版本取 transcript 条目的 `version`，表里没有这一版时用不晚于它的最近一版并在标题行注明。自定义 = `GET …/complete/commands`：项目（cwd 及往上到 home 之前的 `.claude/commands/**/*.md`、`.claude/skills/*/SKILL.md`，近的优先）→ 用户（`~/.claude/commands`、`~/.claude/skills`）→ 已启用插件（settings 的 `enabledPlugins` 为 true，安装位置取 `~/.claude/plugins/installed_plugins.json`，名字 `插件名:命令`）。命令名 = 子目录用 `:` 连起来（与 CLI 一致）；frontmatter 取 `description`（没有时取 `when_to_use`、再取正文第一行）、`argument-hint`、`name`，`user-invocable: false` 的不列。同名只留一个（自定义优先）。
  - 只读与上限：对 `~/.claude` 与项目 `.claude` 不跟随软链接（每级目录 lstat；文件 `O_NOFOLLOW` + fstat 普通文件，只读开头 16KB；软链接的命令 / skill 只列名字、说明处写「软链接，未读取说明」；`~/.claude` 本身是软链接时整个不读并在弹层里说明）；最多 400 项、读 400 个文件、命名空间 4 层；settings.json 只取 `enabledPlugins`（其它键读进来立刻丢掉、绝不返回）；插件安装目录必须在 `~/.claude/plugins/` 之下且每级都是真目录。
  - `@`（行首或空白之后，与 CLI 的 `(?:^|\s)@(\S*)$` 一致；`@"…` 是带空格的路径）：`GET …/complete/files` 列出会话 cwd 下的文件 / 文件夹（广度优先、不跟随软链接、跳过 .git / node_modules / __pycache__ / .venv 等，最多 8 层 / 5000 项 / 3000 个目录 / 2.5 秒，超了标「已截断」），前端模糊匹配（文件名精确 > 前缀 > 包含 > 路径包含 > 子序列；查询里有 `/` 按整条路径；以 `/` 结尾且是文件夹时先列它的直接子项），最多显示 60 项。选中文件 → 插入 `@相对路径 `（有空白的路径 `@"…"`，路径里还有 `"` 时用 `\ ` 转义空格），选中文件夹 → `@文件夹/` 并接着列它里面的内容（选的正好是已打完的文件夹 = 引用它本身）。路径由 claude 自己解析，我们不读文件内容。
  - 服务器会话：同一份只读脚本像 `ccr/history.py` 一样经 `ssh 登录节点 python3 -I -` 执行（home 与工作目录在共享盘上；不经计算节点上的 agent，node_agent 不变）；会话目录只在计算节点本地时报「会话目录不存在（或这台机器上看不到）」。本机会话在后端进程里直接调用；fake 模式用 fake 的 HOME（本机 / 服务器各一套）。
  - 键盘：列表打开时 ↑/↓ 选择（首尾循环，不翻 ↑/↓ 历史）、PageUp/PageDown、Tab / Enter 插入、Esc 关闭（这个词接着往后打不再弹出，删改了前面的字或换了词再弹出）；正好打完整个名字时 Enter 不拦（照常发送）；输入法组字中一律不处理（组字结束后再更新列表）；带 Alt/⌘/Ctrl 的键不处理；鼠标点选（`mousedown` 不让输入框失焦）。列表关闭后 ↑/↓ 照常翻历史；图片条、拖放与它无关。
  - 缓存：按会话 + cwd（`/cd` 换了目录就是另一份）；命令 10 分钟、文件 2 分钟，过期先照用旧的、后台刷新；同一份同时只请求一次；弹层标题行右侧「刷新」强制重读；会话删除时丢掉。读取失败在弹层里写原因，内置命令照常列出。
  - 发送前（`atSafeTail`）：消息以一个 `@引用` 结尾时补一个空格。实测 2.1.332：粘贴 `看看 @a.txt` 后终端里出现 claude 自己的 @ 补全（`+ a.txt`），末尾有空格就没有；不补的话回车可能被它的补全吃掉。
  - 发送 `/命令` 仍走 §4.2 的 slash 校验（补全高亮必须正好是它）。2.1.332 里 skill 的长说明会折到第二行（缩进到说明列）：tui_parse 的 `popup` 与 agent guard 的 `popup_selected` 都把这种续行算作列表的一部分（以前遇到续行就停，高亮项会被当成「没有补全列表」）。
- **置顶任务清单**（`static/todopin.js`，只读 transcript）：输入框上方（快捷键提示条之上）显示当前会话最新的任务清单：标题行「任务清单 完成数/总数 + 进度条」，列表里已完成打勾划线、进行中的高亮并显示 `activeForm`（「正在…」）。可折叠（记在 localStorage `ccr.todoPin.collapsed`）；收起时标题行带当前进行中的一项；全部完成时标题写「全部完成」并默认收起（点开后在清单变化前保持展开）；没有清单 / transcript reset（/clear）时不显示。数据：`TodoWrite`（`input.todos` 是整张清单）；`TaskCreate` / `TaskUpdate` / `TaskList`（CLI 2.1.332 实测：一次建一项，编号与规范的 `subject` 以结果为准——`toolUseResult.task` 或 "Task #N created successfully: …"，模型可能把 subject 写成 `title`；`TaskUpdate {taskId, status: pending|in_progress|completed|deleted}` 出错的不算、还没出结果的先按它显示；`TaskList` 的结果 "#1 [completed] 标题" 当整张快照）。两种都有时以最后更新的为准。实测 2.1.332 只对部分模型提供这些工具（Haiku 5.5 没有任何任务清单工具，Haiku 4.5 有 Task*）；CLI 自己在 spinner 下面也画一份（`⎿ ◻ …`，模式行多 `ctrl+t to hide tasks`），在实时草稿里照原样显示。时间线工具卡：TaskCreate「新建任务 标题」、TaskUpdate「更新任务 #N → 已完成」、TaskList「任务清单」，类别归入 todo（`static/tools.js`）。
- **草稿**（`static/drafts.js`）：输入框草稿按会话存 localStorage（键 `ccr.draft.<sid>` = `{t, at, w}`），退出 app / 重启后端 / ⌘R 都不丢。输入后 400ms 写一次，页面隐藏 / 关闭时立即写出；发送后立即删掉；会话删除时删掉；载入会话列表后删掉「不在列表里、10 分钟没人动过」的。每条最多 10 万字（超过不保存，提示一次）、最多 200 条（多了删最旧的；存储满了从最旧的删起）。多窗口同时开着同一会话：每个窗口只写自己真正输入过的内容，存储里的时刻比自己的输入晚就不覆盖（旧窗口关闭时不会把别的窗口刚打的字盖掉）；别的窗口写了更新的草稿 → `storage` 事件 → 本窗口没有没写出去的输入、不在组字、也不是 1.5 秒内刚打过字时换上（光标位置尽量不动），离开输入框时再核对一次——以最后输入为准，不丢字。以前存在 sessionStorage 的草稿第一次载入时搬过来。
- **会话内查找（⌘F）**（`static/finder.js` 的 `SessionFind`；用户需求，移植自 T3 Code threadFind / ThreadFindBar / threadFindHighlights 与 #38329，MIT）：纯前端只读，不发请求、不按键、不碰剪贴板。`#chat-host` 右上角一个覆盖层（`position:absolute`、`z-index: 6`，宽 `min(420px, 100% − 36px)`，不改变时间线的布局）：搜索图标、输入框（最多 200 字）、`n/m` 计数（等宽数字；没有命中 `0/0` 红色；超过 9999 处显示 `9999+`）、上一个 / 下一个、关闭；下方一行说明（只在需要时出现）。打开：⌘F（非 Mac Ctrl+F；页面上有选中的一行短文字时预填）、会话头「查找」按钮、原生窗口「编辑 → 查找…」（§14.5，派发 `ccr-find` 事件）；有模态弹窗 / 灯箱时不处理。Enter / Shift+Enter（输入法组字中的回车不算）、⌘G / ⇧⌘G = 下一个 / 上一个（循环）；Esc 关闭并把焦点还给原来的元素、清掉高亮与临时显示。忽略大小写（逐字转小写、长度不变）、中英文都可、不重叠计数；输入后 90ms 防抖。
  - 搜的是 `s.items` **全部条目**（含「显示更早」之前还没渲染的），不只是 DOM：用户消息与 Claude 的回复 = 用同一套渲染器（`userBody` / `renderMarkdown`，不带可视化钩子、不发请求）在页面外渲染后收集的文字（与界面上看到的一致：`**` 等记号不算、代码块的语言标签与「复制」不算）；工具卡 = 标题（工具名 + 摘要，一直显示）+ 正文（参数里的字符串、输出全文、子代理结果、提问的回答；平时折叠）；思考（折叠）、本地命令与输出、系统消息（详情在 `<details>` 里）、提示、子代理结束行（结果折叠）。每个条目的文字按相关字段的引用缓存，流式到达的新条目查找栏开着时 250ms 节流重新计数并保持当前那一处。
  - 新查询从视口里第一条（及以后）条目里的第一处开始；命中都在视口上方时从最近的一处（最后一处）开始；已在视口里就不滚。跳到某一处：在 `renderStart` 之前 → `revealItem` 先补渲染（与小格子同法保持滚动位置）；在折叠的工具卡 / 思考 / 子代理结果 / 系统消息详情里 → 展开，说明「在折叠的工具卡里，已展开」；条目被「工具调用显示」档位隐藏 → 查找期间临时显示这一条（`data-find-show`，虚线框），换到别处或关闭查找时恢复（保持阅读位置）。边输入边找时不展开、不临时显示，只在说明里提示「按 Enter 展开 / 临时显示」，第一次 Enter 先展开当前这一处（不跳到下一处）。界面上对应不上（例如超长输出只显示了前 6000 字）→ 先点开「显示全部」再找，仍找不到就整条闪一下并说明「这一处在原始记录里，界面上没有显示出来」。滚到位 = 命中离视口顶端约 1/3 高（至少 64px，查找栏压在右上角），离开底部时 `view.stick=false`。
  - 高亮：CSS Custom Highlight API（`ccr-find` = 所有命中、`ccr-find-active` = 当前那一处，`priority 1`），**只画视口上下各一屏以内**、且数据里有命中的条目（二分找起点；滚动 / 尺寸变化 rAF 重画）；不支持时退回 `<mark class="ccr-find-mark">`（每次重画先拆掉上一次的再包，关闭后文字原样）。颜色 `--find-bg` / `--find-active-bg` / `--find-active-fg` / `--find-flash`（浅色 / 深色各一套；回放页量对比度：命中底色上正文、当前那一处的文字都 ≥ 4.5）。
- **工具调用显示档位**（`static/toolview.js` 的 `ToolTiers`；用户需求，参考 T3 Code #30000，MIT）：会话头「工具」按钮（眼睛图标；非「全部」时高亮并显示档位名，窄时只留图标）→ 四档单选菜单：全部（默认）/ 隐藏成功的（只隐藏已成功完成的工具卡；运行中——含等待审批——、失败、被拒绝、已中断的照常；Agent 卡按子代理状态，子代理还在跑就显示）/ 全部隐藏（没有工具卡；Claude 的中间说明、思考、本轮改动卡片照常）/ 只看对话（每轮只有你的消息和 Claude 最后一段回复——回复中途追加消息之前的那段也留下——以及 API 错误、中断 / 退出提示、上下文压缩分隔线、警告 / 错误级系统消息）。对话框卡片、实时草稿、子代理托盘不受影响；子代理抽屉不受影响。纯前端：时间线根节点写 `data-tools`，CSS 按 render.js 已有的条目 class（`k-tool st-done` 等）`display:none`，「只看对话」要留的回复写 `data-zen=keep`（重渲染不会被 className 冲掉；流式时只留最新一段）；不重建列表、不改 `renderStart`，「显示更早」与小格子照常（小格子跳过没有位置的条目）。档位存 `localStorage ccr.tools`（全局，对所有会话与历史预览生效，其它标签页同步）。切换时保持阅读位置（WebKit 没有滚动锚定）：记下视口里第一条切换后仍显示的条目离视口顶端的距离（视口里都会被隐藏时用其后第一条），切换后补回 `scrollTop`；原本贴底就继续贴底。
- **引用回复**（`static/quote.js`；用户需求，参考 T3 Code #33124 / #34181、Orca #38251，MIT）：在时间线（含子代理抽屉）或右侧预览面板（文件文本、Markdown 预览、diff / 代码改动）里选中文字，松开鼠标（触屏：选字结束后）→ 选区末尾下方浮出「引用」小胶囊（`position:fixed`，放不下就放上方，滚动时跟着走，选区没了 / Esc / 点别处就收起；mousedown 不抢选区）。点它 → 加进当前会话的引用条（只在本页内存里，按会话分开；同出处同文字去重、最多 10 条、每条最多 8000 字），清掉选区、焦点回到输入框。引用条在输入框上方（`composer-box` 之前）：每条一行 = 图标 + 出处（「Claude 的回复」「你的消息」「时间线」「子代理 · …」或 `路径:行号`）+ 第一行预览 + ×（只删这一条），≥2 条时末行「N 条引用，发送时按顺序放在消息前面 · 全部清除」；最高 168px 可滚动；高度变化时贴底的时间线继续贴底。选区文字：克隆后去掉时间 / 复制按钮 / 代码块语言标签 / 行号等附属文字，按原来的 white-space 在页面外量 `innerText`（段落之间空一行、代码保留换行）；文件文本视图（`data-quote-path`，preview.js）按选区前的换行数算出起止行；diff（工具卡、diff 标签、代码改动栏）逐行带 `+` / `-` / 空格与新文件行号（纯删除行用旧行号），路径取自 `.chg-file[data-path]` / `data-quote-path` / 工具卡的文件 chip。输入框、查找栏、弹窗里的选区不算；历史预览没有输入框，不出按钮。
  - 发送（`composeMessage`）：引用块（每行前加 `> `，空行写成 `>`；文件 / diff 第一行是 `路径:行号`（cwd 里的用相对路径），有行号或是 diff 时正文放进代码围栏，围栏比正文里最长的反引号串长）+ 空行 + 用户文字（去掉开头的空行），多条引用之间空一行；只有引用没有文字也能发。以 `/` 或 `!` 开头的命令 / shell 消息不带引用（toast 说明，引用保留到下一条）。发出即清空引用条，发送失败放回。只改我们自己的输入框与状态：不碰剪贴板、不额外按键；↑/↓ 历史、图片条、排队消息照旧（待出现消息的对账按拼好的文字）。
  - 发出的消息开头的引用块（`userBody`）在气泡里显示成内嵌卡片：左侧色条 + 淡底（`--quote-card-bg` / `--quote-card-border`），正文按 Markdown 渲染（不带可视化钩子），最高 16em 可滚动；其余文字照旧是 `.user-text`；开头不是引用的消息与以前完全一样。
- **表格复制**（`static/mdtable.js`，markdown.js `parseTable` 的钩子；参考 T3 Code #33286 / #43435，MIT）：渲染出的每个 Markdown 表格包一层 `.md-table-box`，表格下方右对齐一行「复制表格 · Markdown · CSV」小按钮（悬停 / 键盘聚焦时 opacity 出现，位置照占、不改变布局；触屏一直显示；mousedown 不抢焦点）。Markdown = 解析出的单元格原文（保留行内代码 / 粗体等记号）+ 按对齐方式的分隔行，单元格里的 `|` 写成 `\|`、空白折叠；CSV = 界面上显示的文字，空白折叠成一个空格，含 `"` `,` 换行的加双引号并把 `"` 写成 `""`，行之间 `\n`。只在点击时调用 `copyText`（回放页 / 测试用 `_setTableCopy` 换成桩），按钮显示「已复制 / 复制失败」1.5 秒。
- **聊天宽度**（`static/chatwidth.js`；用户需求）：设置弹窗最上面「聊天宽度」分段按钮：标准（800px，原来的 `--col-w`）/ 宽（1000px）/ 很宽（1280px）/ 全宽（消息列左右各留 20px、与输入框左缘对齐；滚动条槽只留右侧）。存 `localStorage ccr.chatw`，写成 `<html data-chatw>`（theme.js 首帧前就写好；标准档不写属性，与以前完全相同；其它标签页同步），CSS 只改 `--col-w`：消息列与 `.composer-inner`（图片条、引用条、子代理托盘、快捷键提示、slash 列表都在里面）同宽同中线。切换时保持阅读位置（同上），小格子按新的留白重新测量（全宽时留白 48px 仍常驻）。回放页固定用标准宽度。
- **侧栏宽度可拖动**（`static/sidebarwidth.js`；用户需求「左侧的会话可以让我使用鼠标进行拉伸的，就是可以拉伸宽度」，同 Codex 等）：左侧侧栏右缘一个拖拽手柄，拖动 / 键盘改宽度（220–560px，存 `localStorage ccr.sbw`，双击复原 288px），只在宽窗口（≥ 821px）、Mac 上的窗口生效；窄窗口的抽屉与手机远程访问不受影响。详见 §15.3。


**审批时附带说明（`static/amend.js`）**：权限卡片里第一项 Yes / 最后一项 No 的按钮旁边各有一个「附说明…」（`amendable`；终端里已经在输入说明时不提供，改为一行提示"终端里正在给「Yes」写说明：…；Tab 收起，Esc 会拒绝"）。点了在卡片里展开一个单行输入框（换行转成空格，最多 2000 字）：Yes →「批准并附说明」（主色），No →「拒绝并附说明」（危险色），下面一行说明这样做在终端里等于什么、结果如何；Enter 提交，输入框里的 Esc 只收起输入框（不碰终端）；卡片因终端画面变化重建时输入保留。提交 = `POST /amend`（带卡片的对话框指纹）；失败时另外 toast。transcript 里的说明显示成用户气泡，顶部标「批准时附带的说明」（绿）/「拒绝时附带的说明」（红，只显示说明本身，不显示整段拒绝文字），属于当前这一轮（`midTurn`：不另起一轮）。
**子代理：停止（`static/agentstop.js`）**：输入框上方子代理托盘的每一项右侧「停止」：点一下变成「确认停止」（危险色，4 秒内再点才发 `POST agents/stop`），进行中显示「停止中」；托盘标题右侧「全部停止」→ 确认框（"会在终端里按两次 Ctrl+X Ctrl+K … 无法恢复"）→ `POST agents/stop_all`。终端里有对话框、输入框有文字 / 排队消息、会话不在运行、断线时按钮禁用并在 title 说明原因（托盘每秒检查一次）。结果 / 错误都用 toast；子代理随后由 transcript 变成「已终止」并从托盘移除。

## 8. 测试
- `python3 -m unittest discover -s tests -t . -v` 全过。
- A：node_agent 单测（白名单、引用、EOF 退出）+ 本机 tmux（`/opt/homebrew/bin/tmux`）+ fake_tui 的端到端（start/paste/keys/capture/watch 事件/kill/stop_keeper）。
- B：tui_parse 对全部 fixtures 画面的断言；SessionManager 用 fake 模式（依赖 A 的 AgentLink 与 fake_tui；A 未完成前用桩）；server 新接口。
- C：`static/dev/` 下用 fixtures 回放屏幕 + transcript 的自测页；fake 模式联调。
- 上下文窗口与 /context：`tests/test_stats.py::TestContextWindow`（用户日志的四个数字、带/不带 [1m]、按表、未知模型、/context 覆盖、网关模型名、超过窗口升到 1M、换模型、状态栏优先、持久化）、`tests/test_tui_parse.py::TestContextCmd`、`tests/test_ctxcard.py`（node 跑纯函数）、`tests/test_fake_tui.py::ContextCmdTests`、`tests/test_session.py::TestFakeEndToEnd::test_stats_window_from_context_cmd`；fixtures `context_cmd/`（屏幕）、`transcript_context_{fullscreen,classic}.jsonl`；回放页第 13 节加窗口来源与 100% 封顶，第 14d 节检查 /context 卡片。
- 统计：`tests/test_tui_parse.py`（状态栏/spinner 对全部 fixtures 帧与各种写法、解析失败）、`tests/test_stats.py`（stream_frames 与 subagent_sample 真机帧回放：生成中速率、换段/计数回落、上一轮平均、transcript 后备与上限推断、持久化校验）、`tests/test_session.py::TestStats`（meta.stats 节流、退出、重启恢复）与 fake 端到端（状态栏 / 无状态栏后备）；回放页 `static/dev/fixture.html?auto=1` 第 13 节检查统计条（圆环 dashoffset 与百分比一致、tooltip 含 25k / 1M、警告/危险色、后备"约"、只有 token 数、`—`、主题变量、不发请求），第 13b 节检查输入框底栏（胶囊两个点击区与分隔线、key 不变不重建、运行中/已退出/断线的禁用与原因、模式菜单向上弹且不出窗口、菜单打开时模式变化重新挂到新 chip、选模式/再点收起/Esc 关闭、5 档宽度下一行 32px 且右侧完整可见与分级折叠、长模型名截断不撑宽输入框）。
- 发图片：`tests/test_image_attach.py`（`ccr.attach` 魔数 / 转义 / 路径校验含 FIFO 与软链接；tui_parse 对 `fixtures/image_paste/` 真机画面；node_agent 的 `C-v`、`input_images_only` guard 与粘贴 guard、与 tui_parse 输入框判定一致；fake_tui 的路径识别 / Ctrl+V / 退格 / transcript 图片块与真机同形；server 路由与校验、手机远程口禁止；fake 本机端到端：⌘V、拖入（带空格 / 括号 / 中文路径）、`images_changed`、`images_with_command`、文字 + 图片、只有图片、清除、图片 + 残留文字、剪贴板里没有图片 504、忙时排队、对话框打开时 409、服务器会话 `not_local`；原生窗口 `ccrDropEventScript` 抽出单独编译，用 JavaScriptCore 核对刁钻路径原样到达页面）、`tests/test_attach.py`（node 跑 attach.js 纯函数，转义与 Python 逐字一致）；回放页第 1e 节（真机画面的图片编号、图片条位置 / 缩略图 / 高度 / 不重建 / 横向滚动 / 清除只来自点击 / 进行中 / 警示 / 浅色深色对比度、DataTransfer 与 ClipboardEvent、覆盖层、路径插入、带图片的用户消息渲染与 ↑/↓ 历史、不自动发请求）。删除单张 / 缩略图（2026-11-25）：`tests/test_image_attach.py` 另测 `tui_parse.input_caret` / `input_image_cells` / `caret_moves` 对真机实测（`fixtures/image_paste/caret_probe.json`：← / → 每一步的光标列、跨行、中文、退格后的空格）、node_agent `caret_before` 与 tui_parse 逐格一致、cursor guard（`input_images` / `cursor_image` / `cursor_space`）与 `capture cursor:true` 的 tmux 调用（同一条命令、不带 `-J`）、白名单没有多加键、fake 的光标列与真机逐步相同、`read_image_file`（同一 inode 才读、换文件 / 软链接 / 删除 404、太大 413、非图片 415、FIFO）、server 的 `image/remove` 校验与 `image/file` 响应头、远程口禁止 `image/file`；fake 端到端：删中间 / 第一张 / 最后一张后输入框文字与光标在末尾、再拖入接在末尾、删后发送只带剩下的图片、输入框里有别的文字时只删图片、只剩一张删完不再按键、`images_changed` 不按键、缩略图 token 在删除 / 清除 / 发送 / 换文件后作废、对话框时 409、服务器会话 `not_local`。回放页第 1e 节另查 56px 缩略图、占位不是按钮、× 的位置与命中、点缩略图开灯箱（原图、2 / 2、←）、点 × 只发一次 `image/remove` 且不开灯箱、删除中 / 服务器会话 / 加载中 / 有别的文字时的状态、#N 角标与 × 的对比度（浅色 / 深色）、时间线里用户消息的图片点击开灯箱。
- 输入框 ↑/↓ 历史：`tests/test_prompthist.py`（node 跑 prompthist.js：历史列表、待出现消息的对上 / 过期 / 上限、浏览状态与草稿恢复、按键过滤、无 sizer 时按换行符判断）；回放页第 1c 节在真实 textarea 上检查（2 条真实提示、连按 ↑/↓、草稿恢复、改后不丢字、多行与自动折行（含无空格的中文长段）时先移动光标、选区 / 修饰键 / 输入法 / 禁用不处理、排队消息、不发请求）。
- 输入框补全 / 任务清单 / 草稿：`tests/test_complete.py`（frontmatter 各种写法；用户 / 项目 / 上级目录 / 命名空间 / commands 里的 SKILL.md / user-invocable / 同名优先级；软链接只列名字、`~/.claude` 是软链接时不读、项目里的软链接目录不读；插件只认启用的且安装目录在 plugins 之下、settings 里的 key 不外泄；上限与截断；文件列表广度优先、忽略目录、不跟随软链接、上限；脚本只读（源码里没有写操作）且能 `python3 -I -` 单独跑；本机在进程里、服务器经 ssh、fake 用 fake HOME；HTTP 接口 401/404/409；真机折行补全列表的 popup 解析与 guard）、`tests/test_composer_js.py`（node 跑 complete.js / slashcmds.js / todopin.js / drafts.js：触发、排序、别名、版本选表、插入与引号、发送前补空格、缓存；真机 transcript 的 Task* 回放、TodoWrite / TaskList / 删除 / 未出结果；草稿防抖、空草稿删键、上限提示、多窗口以最后输入为准、清理、存储满、旧 sessionStorage 迁移）、`tests/test_remote_access.py`（远程口允许两个只读列表）；回放页第 14j 节（真实 textarea 上的按键、IME、Esc、刷新与失败、鼠标、@ 文件与文件夹、和 ↑/↓ 历史不冲突、真机 Task* 逐条回放、TodoWrite、折叠记忆、浅色 / 深色对比度、草稿读写，且不发任何请求）。
- 左侧 prompt 小格子：`tests/test_minimap.py`（node 跑 minimap.js 的纯函数：条目推导与增量扫描、预览纯文本化（标题 / 列表 / 链接 / 图片 / 代码 / 表格 / 转义、1500 字上限、只有图片）、高度与 top%、指针 → 下标、可见范围二分（尾部 / 空隙 / 零高度行）、一轮是否可见、当前下标、留白 → 常驻 / 命中宽度 / 箭头可点、上一轮 / 下一轮目标、滚轮换算）；回放页第 1d 节用同一个 minimap.js（条目数 = 用户消息数、少于 2 条隐藏、200 轮时 top% 与高度、宽 / 窄两档常驻与淡入、不改变 `.chat-col` 位置 / 宽度与 scrollHeight、悬停鱼眼 scaleX 与预览卡内容 / 位置 / 不溢出、点击已渲染与 renderStart 之前未渲染的条目后顶端在视口下方 24px、补渲染保持滚动位置、跳转后不贴底且新内容出「最新」、data-in-view 随滚动变化、上一轮 / 下一轮与禁用、键盘、滚轮转发、拖动穿透、浅色 / 深色对比度、无会话隐藏、不发请求）。

## 9. 本机模式（本地 Mac 上的交互式 Claude Code CLI）
用户要求：同一个 app 里多一个"运行位置"选项——**服务器**（上文 §1–§8，经 ssh + srun 在计算节点上）或**本机**（这台 Mac）；其它功能完全一样，同样是驱动**官方交互式** `claude`，不改 Claude Code 的任何配置、系统提示词、hook。

### 9.1 目标标识
- 本机 = 特殊 jobid 字符串 `"local"`（`remote.LOCAL_JOBID`）。按 jobid 分组的逻辑（`SessionManager._links`、`session.jobid`、sessions.json、SSE、meta）原样复用：本机所有会话共用一个 AgentLink。
- `remote.validate_target(s)`：`"local"` 或合法 Slurm jobid；会话的运行位置（`create`/`restart`/`_restore`/`AgentLink.__init__`）一律用它。`remote.validate_jobid` **仍只接受 Slurm 作业号**（srun/squeue 命令只用它，`build_agent_remote_command("local")`、`build_keeper_remote_command("local", …)` 直接 ValueError），config 的"当前作业"也仍只能是作业号。
- 本机与服务器作业**不能互相续接**（transcript 在各自机器的 `~/.claude/projects`）：`restart(sid, jobid=…)` 跨运行位置 → 409 `target_mismatch`（什么都不动）。前端本机会话没有"修改 jobid / 换作业续接"。

### 9.2 本机 agent（同一份 `ccr/node_agent.py`）
- AgentLink（jobid=`local`）：`argv = [sys.executable, "-I", "-u", <node_agent.py>, "--local"]`，本地 `subprocess`、`shell=False`、新会话。**本机模式只用 argv 标志传递，不用环境变量**（tmux server 与 claude 会继承 agent/keeper 的环境，绝不能让 `CCR_*` 之类的变量漏进 claude）。
- env = `agent_link.local_env()` = **白名单**，等同终端.app 新开窗口：只保留 `HOME USER LOGNAME SHELL TMPDIR SSH_AUTH_SOCK __CF_USER_TEXT_ENCODING` 与 `LANG`/`LC_*`，`PATH` 重置为 `/usr/bin:/bin:/usr/sbin:/sbin`（login(1) 默认），其余（Homebrew、npm-global、代理…）全部由 `$SHELL -l -i` 按用户自己的 ~/.zprofile、~/.zshrc 加载；没有 UTF-8 的 LANG 时按系统地区（`defaults read -g AppleLocale`）补 `LANG=<地区>.UTF-8`（与终端.app"启动时设置语言环境变量"一致）。**绝不原样继承 app 进程环境**：实测 app 若从另一个 Claude Code 会话里启动，环境里会有 `CLAUDECODE=1`、`CLAUDE_CODE_SESSION_ID`、`CLAUDE_CODE_MESSAGING_SOCKET`、`ANTHROPIC_AUTH_TOKEN`、`AI_AGENT` 等，原样传给本机 claude 会让它以为自己是别的会话的子进程。`TMUX*`、`CCR_*` 自然也不会带上。
- node_agent `LOCAL = "--local" in sys.argv[1:]`（远端以 `python3 -I -u -c <BOOT> <b64>` 运行，BOOT 执行源码前把 `sys.argv` 复原成 `["-c"]`，不可能误入）：
  - tmux：`shutil.which("tmux")`，再试 `/opt/homebrew/bin/tmux`、`/usr/local/bin/tmux`；找不到报"本机找不到 tmux（可用 brew install tmux 安装）"。所有调用仍是 `-L ccr -f /dev/null`。
  - `claude_command()`：`[<shell>, "-l", "-i", "-c", 'exec claude "$@"', "claude"]`。`<shell>` = `$SHELL`，必须是 `/etc/shells` 里列出的绝对路径、basename ∈ {zsh, bash, sh, ksh, dash, mksh}（命令串用了 POSIX 的 `"$@"`；fish 等不行）且可执行，否则 `/bin/zsh`（再否则 `/bin/bash`）。理由：等同用户在终端.app 里（登录 + 交互式 shell）敲 `claude`，PATH / 代理 / nvm 等与平时完全一致。远端同样是登录 + 交互式：`bash -l -i -c`（见 §2 start）。参数白名单（§0.2）与 `--settings` 规则完全相同，参数作为 `"$@"` 原样传给 claude，不经 shell 拼接。
  - `hello` 多返回 `"local": true`（远端/fake 为 false），本机 `slurm_node` 恒为 null。
  - 其余（读 `~/.claude/sessions/<pid>.json` —— 只认 `<数字>.json`，同目录的 `*.key`、`*.tmp`、`compaction-log.txt` 不读；transcript / subagents 监视；key 文件写在**本机** `~/.cc-remote-chat/keys/`）与远端完全相同。macOS 没有 `/proc`，进程树走 `ps -A -o pid=,ppid=` 分支。
- 作业状态：本机没有 Slurm。`probe_job` 恒为 `{"ended": False}`、`check_job()` 恒为 False、`_keeper_steps()` 恒为 `[]`，**不跑 ssh/squeue**；link 永远不会进入 `ended`。连不上/agent 崩溃 → `down` → 指数退避重连（与远端相同）。连接断开时关闭/删除 → 409 `link_down`（提示"本机 tmux 里的 claude 可能残留"），`force` 只在本地标记。
- keeper：与远端**同一份** `keeper_script(tmux_path)`（只用 POSIX/bash 3.2 语法：`$((…))`、`$(…)`、`[ … -ge … ]`、`printf | grep -q`），由 `subprocess.Popen(["/bin/bash", "-c", script], start_new_session=True, stdin/stdout/stderr=DEVNULL, cwd=$HOME, env=local_env())` 后台运行（macOS 自带 `/bin/bash` 3.2；有测试实跑）。`start_new_session`：不在 app 的进程组里，app 退出/崩溃/重启后 tmux server 与 claude 继续跑，app 再启动时按 §4.2 重新附着（与远端行为一致）；后台线程 `wait()` 回收，避免僵尸进程（app 先退出则由 launchd 接管）。已有 keeper → 新 keeper 立即退出；无 `ccr-` 会话 600s 自停；最后一个本机会话关闭时 `stop_keeper` 并关闭本机 link。
- fake 模式：本机仍走 fake_tui（`argv` 同样带 `--local`，但 env = `fake_env(cfg, local=True)`，fake 分支优先），HOME / TMUX_TMPDIR 是与 fake 服务器分开的一套（`remote.fake_home(cfg, local=True)` 默认 = fake_home 同级的 `local-home`，`fake_tmpdir(cfg, local=True)` = 同级的 `local-tmux`），模拟"另一台机器"（独立 tmux server、历史、key 文件）。keeper 仍是 `_start_fake_keeper`。

### 9.3 红线在本机的含义
- §0.1/§0.2/§0.5/§0.6 不变：不用 `-p`/stream-json/SDK；claude 参数严格白名单；按键只来自用户操作；`/model` "保存为默认" = 用户点了才按 Enter，由 **claude 自己**写本机 `~/.claude/settings.json`（与在终端里按 Enter 一样，本程序不写）。
- §0.3：不注入任何环境变量（env 只删 `TMUX`/`TMUX_PANE`/`CCR_*`，不加）。用户自己的 hooks / 插件 / statusline / `settings.json` 照常生效——那是用户自己的配置，本程序不碰。
- §0.4：本机运行时痕迹 = tmux 套接字 `${TMUX_TMPDIR:-/tmp}/tmux-<uid>/ccr`（及其 keeper 进程）+（仅当选择了 API key 时）`~/.cc-remote-chat/keys/<指纹>.json`（0600，规则同 §0.4）。**绝不写** `~/.claude*`、任何 dotfile。
- 开发/测试：不运行真实 claude（本机也不行）、不启动 `zsh -lic 'exec claude'`；所有用到 tmux 的测试都用 `/tmp` 下的临时 `TMUX_TMPDIR`，不在真实的 `/tmp/tmux-<uid>/ccr` 上起 server。

### 9.4 历史 / 目录
- `HistoryService.list_history(limit, target=None)`、`read_history(uid, target=None)`、`list_dirs(path, hidden, target=None)`：target ∈ {None/"server"（默认，与以前完全一致）, "local"}，其它 → 400。
- local：同一份只读 `REMOTE_SCRIPT` 用**本机** `python3 -I -`（`sys.executable`，不改环境）运行，读本机真实的 `~/.claude/projects`；目录默认 `~`（config 的 `default_cwd` 是服务器上的目录）；不占 ssh 并发名额（独立信号量），错误文案为"本机…"。fake：local 读 `fake_home(cfg, local=True)/.claude/projects`（fake_tui 写的，嵌套布局）。
- API：`GET /api/history?target=local`、`/api/history/<uuid>?target=local`、`/api/dirs?path=…&target=local`；缺省/`server` = 服务器（调用与以前完全一致，不带 target 参数）。`/api/history` 的 `api_key` 字段（session_keys.json）对本机同样适用。
- `POST /api/sessions {"jobid":"local", …}` 新建本机会话；不给 cwd 时本机默认 `~`。

### 9.5 API key、统计、其它
- 本机同样可以按会话选 key（同一套 `--settings` key 文件机制，写本机 `~/.cc-remote-chat/keys/`）；"默认" = 不加 `--settings` = 本机 `~/.claude/settings.json` 的 key。前端本机会话的默认显示为"本机默认 / 默认（本机 settings.json）"，不套用"服务器默认"条目的名称与用量。
- 统计条：本机 statusline 是用户自己的脚本、格式与服务器不同。不为它写死格式；`parse_status_stats` 解析不到的部分为 None，上下文自动回退 transcript 后备（"约"），花费无 `$x` 时为 `—`，绝不报错（`tests/test_local.py::TestLocalStatsFallback`）。真机画面由维护者补 fixture。
- 模型/effort 面板、子代理托盘与抽屉、权限/提问/信任对话框、终端面板、换 API、重启/重连：全部复用，不依赖 Slurm/ssh。

### 9.6 前端
- 新建会话对话框：「运行位置」二选一 `服务器（作业 J）` / `本机`（`localStorage["ccr.target"]` 记住上次选择；从历史续接时固定为该历史所在机器、不可切换）。本机隐藏 jobid、目录浏览走 `target=local`、默认目录 `~`（两边各记各的目录），说明文字与 API 默认项随之切换。
- 会话头：本机会话的徽章是绿色「本机」（不可点，不能改 jobid），没有"作业已结束 / 换作业续接"；连接断开横幅为"与本机 agent 的连接已断开…"；重启/重连/换 API/关闭照常。侧栏会话项显示「本机」代替 `job N`（项目里的会话行不再重复，位置标签在项目标题行上，§15.2）。
- 历史面板：顶部 `服务器 / 本机` 切换（`localStorage["ccr.histTarget"]`，两边列表各自缓存），预览与"在此继续"都带对应 target。
- 颜色只用现有变量（本机 = `--ok` / `--ok-soft`），亮/暗主题都已检查。

### 9.7 测试（`tests/test_local.py`）
目标标识校验；本机 agent argv/env（白名单，无 `CLAUDE*`/`ANTHROPIC_*`/`CCR_`）；`build_agent_remote_command("local")` 被拒；本机 link 不调用 ssh/squeue、永不 ended、文案为"本机"；keeper 用 `/bin/bash` + `start_new_session` + 干净 env（mock）以及 `/bin/bash` 3.2 实跑 keeper_script（临时 TMUX_TMPDIR）；node_agent `--local` 的 `claude_command`/`local_shell`/tmux 解析/`op_start` 的 tmux 命令（mock，不启动 shell）、子进程 `--local` 的 hello/list；HistoryService 的 target 路由（本机 runner、默认目录、fake 本机 HOME）；server `?target=`；SessionManager 的本机会话（meta、与作业 link 分开、跨运行位置 409、持久化/重新附着、link_down 文案、本机 key）；统计回退；fake 本机端到端（独立 tmux server、本机历史、app 重启重新附着、关闭后 keeper 停止）。

### 9.8 本机：发图片（2026-11-25，用户需求："截屏了一张图片，没法直接拉到聊天框中，必须保存之后，把截图的文件路径放进去"）
- 只在本机会话适配（服务器会话：远端 claude 读不到这台 Mac 的剪贴板和文件，给提示）。原则：**等价于用户在终端里操作**——⌘V 截图 = 在终端里按 Ctrl+V（claude 2.1.332 在 macOS 上自己读剪贴板图片，状态栏 Tip 也这么写）；拖入图片 = 终端把文件路径作为一次粘贴交给 claude（claude 自己把图片路径变成 `[Image #N]`，§1「图片」实测）。所以：不用 claude 的任何非交互接口、不注入环境变量、不改设置、**本程序不读写剪贴板、不另存文件**（只读被拖入文件的开头 16 字节核对魔数）；Ctrl+V 只在用户这一次 ⌘V 里有图片时发一次，guard 确认输入框在、没有对话框。
- 实现见 §4.2「图片」（`paste_image` / `attach_paths` / `clear_images` / `remove_image` / `read_drop_image`、`send_message` 的 `expect_images`）、§4.3、§7「发图片」、§14.6（原生窗口截下文件拖动）。
- 图片条上的小缩略图、点击放大、每张一个 ×（2026-11-25，用户需求："放进去图片之后，这个图片能不能有个叉叉按钮，可以进行删除，然后既然我们是可视化，我希望是小的预览图，然后也可以点击放大查看"）：× 等价于用户在终端里把光标移到那张图后面按退格（← / → / 退格，都是已有白名单里的键，每步带 guard 就地核对光标与图片编号）；拖入图片的缩略图只读刚拖入的那个文件（会话级白名单 + 同一 inode + 魔数，不是任意文件读取），⌘V 的缩略图只在页面内存里。
- 已知限制：① 浏览器 / Chrome 应用窗口里拖放拿不到文件路径，只能 ⌘V；② 原生窗口里没有文件 URL 的拖动（从网页拖来的图片、只给"文件承诺"的来源）同样拿不到路径，提示改用 ⌘V；③ ⌘V 时剪贴板里既有文字又有图片（例如从表格软件复制）会两样都要：文字进输入框、图片进 claude 输入框（不想要的图片点「清除」）；④ Ctrl+V 读剪贴板的是 claude，若用户在 `~/.claude/keybindings.json` 改掉了 Ctrl+V（`chat:imagePaste`），或剪贴板在 ⌘V 之后被别的程序改掉，claude 读不到图片 → 504 `image_not_found`；⑤ 真机只实测了"粘贴图片路径"（不碰剪贴板），Ctrl+V 由 fake 仿真，真机行为需用户在原生窗口里确认一次；⑥ 图片条只看得到屏幕上的 `[Image #N]`；⌘V 的缩略图只在本页内存里，刷新页面后只剩图标（图片仍在 claude 输入框里、照常发出）；拖入的缩略图读原文件，文件在发出前被移动 / 替换就只剩图标；发出后时间线里的图片来自 transcript；⑦ 逐张删除依赖 CLI 把终端光标停在输入框插入点（2.1.332 fullscreen 渲染器实测；经典渲染器按代码同样停放但未实测）——读不到光标、光标不在输入框、`[Image #N]` 被折行拆开时 409 `cursor_unknown`、一个键都不按，可用「清除」或终端面板；删除过程中用户同时在终端面板里打字，guard 会让它停下（可能停在光标已挪动、还没退格的状态，再点一次即可）。

## 10. 可视化

用户需求：Claude Code 生成网页、截图等内容时，在聊天界面里直接可视化（参考 T3 Code 的可视化/聊天部分）。**不修改 Claude Code 的任何配置、系统提示词与 hook**：全部功能是"只读 + 显示"，数据只来自 transcript 与（仅本机会话）本机文件的只读访问。

**本机会话** = `meta.jobid == "local"`（本机模式，`remote.LOCAL_JOBID`，含 fake 模式的"本机"运行位置）；后端 `ccr.preview.is_local(meta, cfg)`，前端 `viz.isLocal(s)`；历史预览（`hist:…`）一律不是。fake 模式里 jobid 是作业号的会话（2026-11-28 起）按**服务器会话**处理：文件经 agent 的只读 op 取回（§10.10），与真实服务器会话走同一条路径（以前 fake 模式下所有会话都当本机会话）。

| 功能 | 服务器会话 | 本机会话 |
|---|---|---|
| 截图/图片完整显示（ccr_ref + blob）、灯箱 | ✔ | ✔（灯箱另有"在 Finder 中显示""用默认应用打开"，需知道文件路径） |
| 本轮改动卡片 + 右侧面板 diff（structuredPatch） | ✔ | ✔ |
| 文件路径 chip | 点击 → 右侧面板预览服务器文件（经 agent 只读，§10.10；渲染时不查，点了才查） | 存在的文件可点 → 右侧面板预览 |
| 右侧面板 file 标签（图片 / 文本代码 / Markdown / HTML 沙箱 / PDF / 音视频）、GB18030 文本 | ✔（§10.10，另有「下载到本机」） | ✔ |
| 右侧面板 url 标签、网页预览卡片、本轮图片、localhost 预览、Finder / 默认应用 | ✘ | ✔ |
| 工具组摘要、代码高亮、彩色区分 | ✔ | ✔ |

### 10.1 图片引用（node agent）
- 转发条目（主 transcript 与子代理）时，`message.content[i]` 或 `message.content[i].content[j]`（tool_result 内）里 base64 长度 ≥ 16384 的图片块换成
  `{"type":"image","source":{"type":"ccr_ref","media_type":…,"ref":…,"bytes":解码后字节数}}`；更小的继续内联。
  `ref = m.<sessionId>.<该行字节偏移>.<块路径>.<data 的 sha256 前 16 位>`（子代理 `a.<sessionId>.<agentId>.<偏移>.<块路径>.<hash>`），块路径 `i` 或 `i-j`。
- `toolUseResult` 里的重复数据直接丢掉：Read 图片的 `file.base64`（换成 `file.ccr_dropped:"base64"`）、MCP 截图列表里的图片（`source.type:"ccr_dropped"`）；超过 20000 字符的 `originalFile`/`originalFileContents` 置 null（diff 用 structuredPatch）。
- `blob` op：ref 里的 sessionId 必须是该 sid 监视期间见过的（或本地随请求给出的当前 `claude_session_id`），文件路径只由 `find_transcript` / `subagents_dir` 推出（`~/.claude/projects/*/<uuid>.jsonl`、`<uuid>/subagents/agent-<id>.jsonl`），`O_NOFOLLOW` 打开普通文件，从偏移处**按 256KB 块读到换行为止**（上限 48MB，不会先读满），按块路径取出图片、校验 sha256 前缀（不符 → `code:"mismatch"`），base64 上限 16MB。不接受任意路径，不写任何文件。blob 在**独立线程**执行（信号量最多 2 个并发，排队超过 16 个回 `code:"busy"`），主循环继续处理 ping/keys/capture；响应经同一把输出锁整行写出。本地 `AgentLink` 按 64KB 块读 stdout 并记录最近收到数据的时间：ping 超时但数据一直在流入（正在传大图片）不算断开；`get_blob` 用独立的 90s 超时。前端同一时间最多取 2 张引用图片。
- 本地：`SessionManager.get_blob(sid, ref)`（ref 的 sessionId ≠ 当前 `claude_session_id` → 403）；`GET /api/sessions/<sid>/blob/<ref>`（token）→ 解码后**按文件头**识别 png/jpeg/gif/webp（其它 415），`Content-Type: image/*` + `nosniff` + `Cache-Control: private, max-age=86400, immutable` + CSP `default-src 'none'; sandbox`；服务端 LRU（64MB/256 张，`ccr/blobs.py`）。link 不可用时 503（前端显示"图片加载失败 · 点击重试"）。
- 前端（`static/blobimg.js`、`static/viz.js`）：小图 `data:`（`safeImageSrc` 白名单不变）；引用图片进入视口（IntersectionObserver，提前 600px）才用带 `X-CCR-Token` 的 fetch 取回 → objectURL（同一 ref 只取一次，最多缓存 200 个）。
- 历史回看（`/api/history/<uuid>` 走 `history.py` 的 `_image_placeholder`）本次不改，仍显示"[图片 … 已省略]"。

### 10.2 灯箱（`static/lightbox.js`，缩放算法移植自 T3 Code ZoomableImage，MIT）
点击任意聊天图片（用户附件、工具结果、工具卡缩略图条、markdown 本机图片、本轮图片；以及输入框图片条上的缩略图，§7）打开：适应窗口；单击 = 适应窗口 ↔ 原始尺寸（已是原尺寸时 2×）；Ctrl+滚轮 / 触控板捏合缩放（`wheel` 监听 `passive:false` + `preventDefault` 拦住页面缩放），以鼠标位置为锚点；`+`/`-`/`0`；放大后拖拽平移；同一条目及相邻连续工具卡内的图片 ←/→ 切换；Esc 关闭（`preventDefault`，不会顺带关掉子代理抽屉）；按钮：复制图片（`navigator.clipboard.write`，非 png 先经 canvas 转 png）、下载、本机且知道文件路径时"在 Finder 中显示""用默认应用打开"。Read 读图片、MCP 截图的工具卡在标题下直接显示缩略图条。

### 10.3 文件路径 chip（`static/filelinks.js`，规则移植自 T3 Code markdownLinks.ts / fileLinks.ts）
来源：文件工具（Read/Write/Edit/MultiEdit/NotebookEdit）标题行右侧的小 chip；markdown 行内代码与链接里像路径的文本（含 `/` 或带 `:行号`、末段有扩展名或是 Makefile 等、排除主机名/版本号/省略段 `…/`、带空格只认绝对路径）；markdown 图片 `![](本机路径)`（本机显示缩略图）；Bash 命令参数与输出里的绝对路径（工具卡展开后"涉及的文件 / 地址"）。相对路径（不以 `/`、`~` 开头）按 **chip 所在条目自己的 cwd**（transcript 条目的绝对 `cwd`，记在时间线条目上；Bash 卡片另记工具结果条目的 cwd）解析为「主路径」，条目没有 cwd 时按会话 cwd（最近条目的 cwd，其次 meta.cwd）——以前一律按渲染那一刻的会话 cwd，结果取决于渲染时机。
**相对路径的候选位置**（2026-12-01，`static/pathfind.js` 纯函数 + `filelinks.chipAlternates`）：claude 常 cd 到子目录干活，回复里写的相对路径未必相对会话目录（真实例子：会话目录 `exp`、回复写 `phase2/…/summ.sh`，文件在 `exp/pilot/phase2/…`）。主路径不存在时，按下面的顺序在候选里取**第一个存在的**（文件或目录，与主路径的处理一致）：
  1. 条目自己的 cwd（及工具结果条目的 cwd）+ 相对路径；
  2. 会话目录：渲染时的会话 cwd、当前的会话 cwd、meta.cwd（可能是 `~/…`，交给后端展开）+ 相对路径；
  3. transcript 里出现过的、以 `/` + 相对路径 结尾的绝对路径（或 `~/…`）：扫已加载的条目文字——assistant 文本、思考、工具参数与结果（含 toolUseResult 浅层）、系统行原文、本地命令与输出、子代理结束通知（task-notification 的 result / summary）、子代理抽屉缓存的条目；最近的条目先扫，总共最多扫 300 万字符、最多取 12 个。匹配要求在段边界上（`a/b.sh` 不匹配 `/x/xa/b.sh`，也不匹配 `/x/a/b.sh.bak`；`.sh` 后紧跟中文算边界），往左找起点到换行 / 引号 / 括号 / `=,;:` / 中文标点为止，有不含空格的起点只取最左边那个，否则才认带空格的路径（最多 4 个空格），`//` 开头的（URL）不算；相对路径含 `..` 的不做这一类；
  4. transcript 里出现过的其它 cwd（最近出现的优先，记最近 64 个）+ 相对路径。
  去重（不含主路径），最多 24 个；已经是绝对路径 / `~` 的 chip 不找候选。候选只在需要时才算（会话条目数不变时同一相对路径只算一次）。命中后 chip 加 `.alt`、`data-path` 换成真实路径、title 写「原路径 不存在，这是在其它位置找到的」；面板路径栏与标签显示真实绝对路径，路径栏旁有「其它位置」小标签（悬停说明原路径）。回放页 / 历史预览（`hist:`）照旧：历史预览的 chip 只复制路径，不查任何候选。
本机：`POST /local/stat` 批量确认（40ms 合批、每批 ≤200 个，多出来的连同等待者放回下一批；缓存 30s/不存在 4s），存在的文件可点 → 面板，目录 → 在 Finder 中显示，不存在灰显、点击复制路径；**主路径不存在的相对路径 chip** 再查一次候选（全部候选同时交给同一套合批，所以同一屏的这类 chip 合起来通常只多一次 `/local/stat`；每个 chip 最多一次额外查询），命中就变成可点，都不存在仍灰显、title 写「另试了 N 个位置」；服务器：chip 不预先查询，点击 → 面板 file 标签（§10.10；不存在 / 目录在面板里说明，可复制路径），工具卡标题行的小 chip 也是「预览」。
`http://localhost:PORT/…`、`http://127.0.0.1:PORT/…`（**排除本 app 自己的端口**）旁边有"预览"按钮（仅本机）→ 面板 url 标签。

### 10.4 右侧预览面板（`static/preview.js`）
`.app` 里 main 右侧的 `<aside class="pv">`：左缘拖拽改宽度（存 `localStorage ccr.pvw`，双击复原）、收起（右缘"预览 · N"胶囊展开）/ 关闭全部、每个会话一组标签（最多 12 个）；≤1100px 变成覆盖层。标签：
- **file**（本机；服务器会话见 §10.10）：image / svg（当图片显示）/ html（`<iframe sandbox="allow-scripts allow-forms allow-popups allow-modals">`，**绝不 allow-same-origin**）/ markdown（markdown.js，相对链接按该文件目录解析）/ 文本代码（行号、可跳到 `:行号`、极简高亮，>2MB 或 >2 万行截断）/ pdf（不加 sandbox 的 iframe：Chrome 的 PDF 查看器不能在沙箱里运行；响应是 `application/pdf` + nosniff）/ 音视频 / 二进制（"用默认应用打开"）。按钮：刷新、在浏览器中打开、在 Finder 中显示、用默认应用打开、复制路径。打开期间每 1.5s `POST /local/stat` 查 mtime/size（HTML 还盯本会话改过的同目录文件），变了自动刷新（iframe 加 `?ccr_v=`）。
- **url**（仅本机）：localhost 页面直接作为 iframe 地址（不同端口 = 不同 origin），默认同样的严格沙箱；Vite 等模块脚本页面在不透明 origin 下可能空白，可手动点"兼容模式"对**这一个 localhost 标签**加 `allow-same-origin`（它的 origin 是 localhost:其它端口，碰不到本程序；本程序不用 Cookie，API 需要 token 头），或"在浏览器中打开"。
- **diff**（服务器 + 本机）：本轮某文件的全部编辑，逐次显示 structuredPatch（hunk 头 + 新旧行号）；新建文件显示全部内容为 `+`；没有 structuredPatch 时退回 LCS（无行号）。只用 transcript 数据，不读文件。
- **changes「改动」**（服务器 + 本机，`static/changes.js`；用户需求，参考 CLI 自带的 `/diff` 面板、T3 Code DiffPanel、Orca 每轮改动，MIT）：固定在最左、不可关闭；会话头「改动」按钮（图标 + 改动文件数角标，窄时只留图标和角标）切换显示，开关状态全局记在 `localStorage ccr.chg`，面板右上角 × 连同「改动」一起关；窄窗口（≤1100px）启动时若记住打开，先收成右缘胶囊。数据**只**来自前端已有的 transcript 条目（主会话工具调用 + 子代理条目）：不跑 git、不读 file-history、不读文件、不发任何请求或按键（在 Claude Code 看来与用户本人交互式使用没有任何区别）。只统计成功的 Edit / Write / MultiEdit / NotebookEdit（失败、被拒绝、未完成的不算）。头部：范围下拉（「本会话（全部 N 轮）」+ 有改动的轮，最新在上，「第 N 轮 · 时间 · 第一句提问前 30 字（k 个文件）」）、「N 个文件 +A −D」（1.2k 紧凑计数，0 的一侧不显示）、全部展开/折叠。文件行：相对 cwd 的路径（目录灰、文件名粗，cwd 外保持绝对路径），按路径排序，标签「新建 / 单元格 / 子代理 / ≈（已截断或覆盖写入时不知道旧内容）」、「N 次」、+/−。展开后逐次编辑按时间顺序排列，每段标第几次、工具、第几轮、时间、子代理名；有 structuredPatch 的带新旧行号，新建文件用 content 生成全新增并带行号，NotebookEdit 用 old_source/new_source、其它没有 patch 的用 LCS（均无行号）；超过 400 行的段先放占位，进入视口才渲染。本机会话有「打开文件」（现有本机文件预览），都有「复制路径」（只在点击时 copyText）。底部固定一行口径说明：只统计 Edit / Write / NotebookEdit，Bash 或会话外的改动不在其中，+/− 是各次编辑相加、不是 git 净改动。增量维护：ChangeTracker 只看新条目和待定的调用，`s.items` 被整体替换（reset）时重建；子代理按 (gen, base, 条目数…) 判断变化；实时更新时内容没变的文件节点原样复用、锚定第一个可见文件，不动时间线。页面打开前就跑完的子代理条目可能不全，顶部提示「打开该子代理的抽屉即可加载」；不做合并后的净 diff（两次编辑之间可能有 Bash/外部修改，无法保证正确）。

### 10.5 每轮结束的卡片（`static/turnfiles.js`）
一轮的边界：`system` `turn_duration`、assistant `stop_reason:"end_turn"`、下一条用户消息、中断标记（`render.js` 的 `closeTurn`，同一轮只加一次）。本轮有 Write/Edit/MultiEdit/NotebookEdit 或 Bash 时追加 `turnsum` 条目：
- 「本轮改动 · N 个文件 +A −D」：每个文件一行（多次编辑合并显示"N 次"），点击 → 打开「改动」标签、切到这一轮、只展开该文件并滚到顶部（短暂高亮；面板不可用时退回 diff 标签）。Write 没有结构化结果时，结果文字以 `File created successfully` 开头才算新建（Orca 规则），否则算编辑。`+/−` 来自 structuredPatch；新建文件按内容行数；没有 structuredPatch 用 LCS。
- 「网页预览」（本机）：本轮写/改的 `*.html` → 320px 高的沙箱 iframe + 全屏（`requestFullscreen`）/ 侧栏打开 / 浏览器打开（`window.open(预览地址)`）；只有每个文件最新一轮的卡片自动加载，较早的点"加载预览"。
- 「本轮图片」（本机）：本轮 Write 的图片、Bash 命令/输出里出现且 stat 确认存在的 png/jpg/gif/webp…，缩略图点击进灯箱。
工具卡里的 Edit/Write/MultiEdit diff 也优先用 structuredPatch（带行号）。

### 10.6 彩色区分（`static/style.css`、`static/theme.js`）
`<html data-colorful="on|off">`（theme.js 首帧前写好；默认开；存 `localStorage ccr.colorful`，`'0'` = 关；侧栏主题按钮左边的调色板按钮切换）。所有彩色规则挂在 `:root[data-colorful="on"]` 下，关掉 = 原来的单色样式。颜色全部是 CSS 变量，浅色 `:root` / 深色 `:root[data-theme="dark"]` 各一套：用户 `--c-user*`（淡蓝气泡）、Claude 回答 `--c-claude*`（中性底 + 左侧 Claude 橙色条）、思考 `--c-think*`（靛紫淡底 + 左色条，标签"思考"，保持折叠）、工具按类别 `--c-read`（读取/搜索，青）`--c-edit`（编辑/写入，琥珀）`--c-bash`（命令，石板灰蓝，命令块终端风格 `--c-term-bg/fg`）`--c-mcp`（浏览器/MCP，紫）`--c-web`（联网，天蓝）`--c-agent`（子代理，玫红）`--c-todo`（绿）——左侧 3px 色条 + 图标/名称着色 + 标题行约 6–8% 色调；失败/拒绝 = 红色条，运行中 = 强调色 + 流光动画，成功 = 绿色小勾；权限/信任对话框 `--c-perm`（琥珀）；系统通知 / notice / 子代理结束行 `--c-sys-bg`（灰色淡底）；语法高亮 `--hl-*`。正文文字一律 `--text`/`--text-2`（对淡底 ≥ 4.5:1）。顺带把浅色 `--text-3` 从 `#8d939c`（约 3.1:1）改为 `#636973`（对白底 5.5:1、对 `--bg-subtle` 5.0:1）。

### 10.7 其它
- 连续工具调用组（中间夹着的思考不打断，≥2 个）在组首显示"N 个工具调用：读取 3 个文件、运行 2 条命令"（`static/toolgroups.js`，参考 T3 summarizeToolGroup；追加条目时 O(1) 维护）。
- 表格：下方有「复制为 Markdown / CSV」（`static/mdtable.js`，§7「表格复制」）。
- 代码块：已有复制按钮；加极简正则高亮（`static/highlight.js`：js/ts、py、sh、json、html/xml、css，只生成 span + 文本节点）。
- 页面 CSP（`server.CSP` 与 index.html 的 meta）增加 `frame-src 'self' http://127.0.0.1:* http://localhost:*`。

### 10.8 本机文件预览服务（`ccr/preview.py`，只读）
- `GET|HEAD /preview/<cap>/<绝对路径>`：不走 token（iframe 子资源带不了头），也不做 Origin/Sec-Fetch-Site 检查（沙箱页面 = 不透明 origin），**Host 校验保留**；其它方法 405。
- cap：每个（本机会话, 根目录）`secrets.token_urlsafe(24)`（32 字符），只在内存、app 重启即失效、只经 `/local/stat` 发给本机会话；会话被删或不再是本机会话 → 404。根目录 = 会话 cwd（文件在 cwd 下且 cwd 不是 `/`、home、`/tmp` 这类宽泛目录），否则 = 文件所在目录（宽泛目录下的文件只授权该文件本身）。页面里的第三方脚本即使读到自己的地址，也碰不到根目录以外。
- 路径策略（请求路径与 realpath 都查；字符串预检先做大小写折叠、去掉 `/System/Volumes/Data` 前缀，**最终按 `(st_dev, st_ino)` 从文件逐级向上比对**拒绝目录——APFS 不区分大小写、realpath 不规范大小写、firmlink 别名都绕不过；打开后再用 `fcntl F_GETPATH` 取当前路径复核一遍；cap 根目录的授权、宽泛目录/cwd 的判断同样按身份）：任何以 `.` 开头的路径段（`.ssh`、`.claude`、`.cc-remote-chat`、`.git`、`.env`、`..`…）、`~/Library`（含 Keychains）、`/Library/Keychains`、`/dev`、`/private/var/db`、本程序数据目录（fake 模式的假 HOME 除外）一律 403；目录不列（404）；设备/FIFO/套接字 403；>50MB 413；realpath 不在 cap 根目录内（软链接逃逸）403。`O_NOFOLLOW|O_NONBLOCK` 打开后 fstat 复核仍是同一个普通文件。
- 响应：按扩展名的 Content-Type（未知扩展名像文本就 `text/plain`，否则 `application/octet-stream` + `attachment`）、`nosniff`、`Referrer-Policy: no-referrer`、`Cache-Control: no-store`、`Cross-Origin-Resource-Policy: cross-origin`，不发 `X-Frame-Options`；HTML/XHTML/SVG/XML 带 `Content-Security-Policy: sandbox allow-scripts allow-forms allow-popups allow-modals allow-downloads`；PDF 不带 CSP；其它带 `default-src 'none'; style-src 'unsafe-inline'; media-src 'self'; sandbox`。只有 `Origin: null` 且 `Sec-Fetch-Dest ∈ {script, style, font}` 请求 JS/CSS/字体时回 `Access-Control-Allow-Origin: null`（模块脚本与 @font-face 需要 CORS）；fetch/XHR（dest=empty）、JSON、图片读不到内容。
- `GET /api/sessions/<sid>/local/info` → `{local, cwd, home}`；`POST /api/sessions/<sid>/local/stat {paths:[≤200]}` → `{results:[{path, abs, real, exists, type:"file|dir", size, mtime, ok, kind, url, reason}]}`（被策略拒绝的一律 `exists:false`，不透露隐藏文件是否存在）；`POST /api/sessions/<sid>/local/open {path, action:"reveal"|"open"}` → `open -R <realpath>` / `open <realpath>`（argv、`shell=False`、超时 15s）。`open`（用默认应用打开）是**白名单**：图片、PDF、文本/代码（不含 .py/.sh/.rb 等可能被解释器启动器直接运行的脚本）、Markdown、HTML（用浏览器打开）、音视频、常见 Office 文档、CSV/JSON，且无可执行位、不是目录；其余类型只能"在 Finder 中显示"。stat 结果带 `openable`，前端据此隐藏按钮。会话删除 / 重启时 `preview.forget(sid)` 作废其 cap（cap 指向已删会话时也顺手清理）。三者都需要 token，非本机会话 403 `not_local`；只在用户点击时调用 open。
- 只读：不写任何用户文件、不跑 git、不做 git 影子快照。
- 响应头由 `preview.response_headers(ctype, 请求头)` 统一生成（服务器文件 §10.10 共用同一个函数）；文本类按内容定 charset（`preview.text_body` / `ccr/textenc.py`，§10.10）：不是有效 UTF-8 而是 GB18030 → `charset=gb18030` + `X-CCR-Charset: gb18030`（HTML/XML 不是 UTF-8 时去掉 charset，交给页面的 `<meta charset>`）；`?ccr_utf8=1` → GB18030 转成 UTF-8 返回（`X-CCR-Charset` 仍说明原编码）。未知扩展名按内容判断时 GB18030 文本也算文本（以前只认 UTF-8，GBK 的 README 会被当成二进制下载）。

### 10.9 测试
- `tests/test_node_agent.py::ImageRefTests`：引用/偏移/块路径、toolUseResult 去重、伪造 hash/偏移/路径、越权 sessionId 与 sid、非法 ref 格式、子代理引用、软链接拒绝、不给 ref 时行为不变。
- `tests/test_srvfiles.py`（§10.10）：agent 的 `file_stat` / `file_read`（软链接逃逸 / 目录 / FIFO / `/dev` / 敏感目录 / dot 段 / `.` `..` / 超限 / 权限拒绝 / 授权根目录 / 打开后复核 / 检查后被替换 / 分块 / 签名、独立线程池、源码里没有写操作）、`ccr/textenc.py`、`SessionManager.file_op` 白名单、后端经**真正的 node_agent 子进程**的 HTTP 测试（响应头 / CSP / CORS 与本机一致、charset 与转码、只取开头、拒绝、cap 作废、缓存与签名、分块读与中途变化、下载 attachment / 分块 / 中途变化断开、链路断开 / 超时 / 作业结束 / 排队上限 / 下载并发、fake 模式的数据目录）与 `static/textdecode.js`（node）；`tests/test_remote_access.py` 远程口允许 `srvfile/stat` 与 `/preview` 下载。回放页 14j 节。
- `tests/test_pathfind.py`（node 跑 `static/pathfind.js`：解析与规范化、后缀匹配的段边界 / 中文 / 空格 / `~/` / URL / 行号、候选顺序 / 去重 / 上限 / 扫描上限、transcript 文字的扫描顺序、出现过的 cwd）；回放页 14p 节（服务器：渲染不查、点了先主路径再一次候选、真实路径与「其它位置」、下载、加载中点下载、试过的位置、段边界；本机：一次额外 `/local/stat`、可点、灰显、Bash 卡片按工具结果条目的 cwd；历史预览不查；浅色 / 深色对比度）。
- `tests/test_preview.py`：路径策略（dot 段、`..`、软链接逃逸、特殊文件、大小上限、数据目录与 fake HOME、`~/Library`）、根目录与 cap、HTTP（CSP、CORS、方法限制、Host、cap 错误、非本机/已删会话、HEAD、相对资源）、`/local/*`（仅本机、token、open 的 argv 与拒绝）、blob 路由（文件头识别、LRU、415/403/404、token）、`SessionManager.get_blob` 越权。
- `tests/test_changes.py`（node 跑 changes.js：紧凑计数、路径、各类编辑、卡片汇总、子代理条目解析、ChangeTracker 的轮 / 增量 / 待定结果 / reset / 子代理归轮与移除 / NotebookEdit / 长会话增量成本）；回放页第 14b 节「右侧代码改动栏」（空状态、文件数与 +/−、各标签、按轮切换、行号、懒渲染、全部展开/折叠、实时更新时时间线 scrollHeight / scrollTop / 列宽与会话头高度不变、联动、开关与记忆、浅色深色对比度 ≥ 4.5、不发请求）。
- `tests/test_timeline.py`（node 跑 finder.js / toolview.js / quote.js / mdtable.js / chatwidth.js 的纯函数：查找的匹配 / 条目内容 / 导航 / 计数 / 起点 / 找回 / 位置映射，档位过滤与「只看对话」、阅读位置锚点，引用拼接 / 拆分 / diff / 去重，表格转 Markdown / CSV 含转义，宽度档位）；回放页第 14j 节「时间线工具」（查找：未渲染区、折叠的工具卡 / 思考 / 详情、被档位隐藏的条目、只画视口附近、`<mark>` 退路、流式新条目、⌘F / ⌘G / Esc、浅色深色对比度；档位：四档逐条核对、阅读位置、贴底、菜单；引用：消息 / 代码块 / 跨条 / 文件行号 / diff 选区、引用条、发送拼接、命令不带、气泡里的引用卡片；表格复制（桩）；聊天宽度：列宽、对齐、小格子、阅读位置；全程不发请求、不碰真实剪贴板）。
- 回放页 `static/dev/fixture.html?auto=1` 第 14 节"可视化"（桩 api 与桩 blob，不连后端）；工具栏"可视化示例"按钮（可勾"服务器"看服务器会话效果）。
- fake 模式：消息里含 `/html`（在 cwd/ccr-demo 写网页 + Edit + 假装起 http.server）、`/shot`（MCP 截图 + 保存 + Read 图片 + markdown 图片）。

### 10.10 服务器会话的文件预览与下载、GB18030 文本（2026-11-28，`ccr/srvfiles.py`、`ccr/textenc.py`、`static/srvfiles.js`、`static/textdecode.js`）
用户需求（调研清单第 4 项、第 13 项的 GBK 预览；参考 Orca v1.4.244 / v1.4.278 的远端文件预览与下载、T3 #43833，只看思路）：服务器会话里 transcript 提到的文件以前只能复制路径；现在和本机一样能在右侧面板打开，并能下载到本机。**全部只读**，在 Claude Code 看来没有任何区别（不发按键、不跑命令、不写文件）。
- **入口**（都只在用户点击时）：transcript 的文件 chip（markdown 行内代码 / 链接 / 图片、Bash 参数与输出里的路径）、工具卡标题行的「预览」、「改动」栏与 diff 标签的「打开文件」。渲染聊天记录时**不发任何请求**（不像本机那样预先 stat：远端经 ssh + srun，长会话里几百个 chip 会挤占作业链路）；所以服务器 chip 一律显示为可点（`.fchip.remote.srv`，强调色），不存在 / 目录在面板里说明。
- **相对路径的候选位置**（§10.3）：渲染时同样不发请求、不算候选。点击后面板 `srvLoad`（`srvResolve`）先按原来的方式查主路径（一次 `srvfile/stat`，1 个路径）；不存在且是相对路径 chip 时，才算出候选（≤24 个），用**一次** `srvfile/stat`（paths 数组，后端一次 ≤200）查全部，取第一个存在的：标签与路径栏换成真实路径（`tab.key` 不变，再点同一个 chip 回到这个标签）、标「其它位置」、chip 记下真实路径，然后照常加载。全都不存在 →「文件不存在」+ 折叠的「试过 N 个位置」（列出主路径与全部候选）+「重试」「复制路径」。「下载」（预览头）带同一组候选：标签还没查完就点下载时，也是先主路径、再一次候选查询，下载找到的真实文件。后端协议与 agent 的路径策略都没有改。
- **链路**：前端 `POST /api/sessions/<sid>/srvfile/stat`（token）→ `ServerFiles.stat` → `SessionManager.file_op`（只允许 `file_stat` / `file_read`）→ 该作业的 agent（§2）。agent 按与本机相同的规则算出 cap 根目录（会话 cwd；cwd 是 home、`/`、`/tmp` 这类宽泛目录时只授权文件所在目录 / 文件本身），本地沿用本机预览的 cap 表（根目录带 `srv:` 前缀，与本机 cap 互不通用；会话删除 / 重启随 `preview.forget(sid)` 作废），返回 `/preview/<cap>/<远端 realpath>`：路径式地址让 HTML 的相对资源照常加载。`GET|HEAD /preview/<cap>/…` 先看 cap 是不是服务器 cap（`ServerFiles.owns`），是 → `ServerFiles.serve`：本地再做一层字符串预检（dot 段、`.`/`..`、敏感目录；fake 模式 agent 就在本机，另按身份查本程序数据目录，fake HOME 除外）→ agent `file_read`（agent 端完整策略，§2）→ 与本机**同一个** `response_headers`（nosniff、no-referrer、no-store、CORP、HTML/SVG 沙箱 CSP、PDF 不带 CSP、其它严格 CSP、只对沙箱页面的 script/style/font 回 ACAO: null）+ `text_body`（charset）。
- **允许的范围与本机预览一致**：同一套拒绝规则（任何以 `.` 开头的段——`.ssh` `.claude` `.cc-remote-chat` `.git` `.env`…、`~/Library`、`/dev` `/proc` `/sys` 等；目录不列；设备 / FIFO / 套接字拒绝；realpath 不在 cap 根目录内 = 软链接逃逸拒绝）、同一套根目录规则（软链接指向 cwd 以外时按目标所在目录另发 cap，与本机 `local/stat` 相同）；被拒绝的路径 stat 一律 `exists:false`，不透露隐藏文件是否存在。不同：大小上限（预览 20MB，下载 512MB；本机预览 50MB）；没有「在 Finder 中显示 / 用默认应用打开 / localhost 预览 / 网页预览卡片 / 本轮图片」（`openable:false`）。
- **读取**：预览整份读进内存（≤20MB，2MB 一块顺序取，`sig` 中途变了重读一次，还在变 → 409「文件在读取过程中发生了变化，请重试」）；超过 20MB → stat 给 `too_large`，面板说明并给「下载到本机」，GET 回 413。文本只取开头 `?ccr_head=2097152`（面板最多显示 2MB；`X-CCR-Partial: 1`、`X-CCR-Size: <总大小>`，提示「文件较大，只显示前 2MB」），超过 20MB 的日志也能看开头。**缓存**：最近打开的完整文件（每个 ≤20MB，合计 64MB / 64 个，10 分钟）；再次打开（含 HTML 先探测再由 iframe 加载、轮询发现变化后的刷新）把签名 `(size, mtime_ns, dev, ino)` 交给 agent，没变只回 `same`，变了重新取。**并发**：同时最多 4 个远端读取、排队超过 16 个回 503「服务器文件请求过多」（沙箱页面里的脚本也拿得到自己的预览地址，防止刷爆作业链路）；agent 端另有独立的 2 线程池。
- **下载**（预览头的「下载」/ 面板里的「下载到本机」，只在点击时）：先重新 `srvfile/stat`（文件可能变了 / 链路可能断了，失败 toast 原因），再用 `<a href="<预览地址>?download=1" download="<文件名>">` 交给浏览器 / 原生窗口：响应 `application/octet-stream` + `Content-Disposition: attachment; filename="<ASCII 兜底>"; filename*=UTF-8''<百分号编码>`（中文 / 空格 / 括号文件名都对）+ `Content-Length`，原生窗口按 §14.6 保存到「下载」文件夹、重名加 ` (1)`。后端先取到第一块再发响应头（链路断开、文件不存在、过大等能回正常的错误），之后 2MB 一块顺序取、边取边写；中途链路断开 / 文件变了 → 断开连接（浏览器 / 原生窗口显示下载失败，日志记原因）。上限 512MB（超过提示「请用 scp / rsync」：经 ssh + srun 的 JSON 管道传大文件会长时间占住这个作业所有会话共用的链路），同一时间最多 2 个下载。
- **面板**（`srvLoad` / `fillFile`）：点开立即显示「正在从服务器读取文件信息…」（转圈），查到后「正在从服务器读取…（大小）」；失败显示后端的中文原因（「与计算节点的连接已断开，正在重连…」「远端操作超时（file_read）」「作业 J 已结束」「文件不存在」「没有读取权限」…）+「重试」（不存在时另有「复制路径」）；目录 →「这是服务器上的目录（不列目录）」。图片先 `fetch` 再用 objectURL 显示（失败能说明原因，而不是一张破图）；HTML / PDF / 音视频先取一次确认读得到再交给 iframe / 播放器（后端缓存命中，不重复传）。预览头：「服务器」标签、刷新、下载、在浏览器中打开（同一个 `/preview` 地址，原生窗口交给默认浏览器）、复制路径。打开期间每 5s 查一次 mtime/size（一次 agent 请求，失败不打扰），变了自动刷新。手机远程口：`srvfile/stat` 与 `/preview` 下载都允许（只读，与本机文件预览在远程口的现状一致，`tests/test_remote_access.py`）。
- **GB18030 文本**（本机与服务器共用，`static/textdecode.js`，规则与后端 `ccr/textenc.py` 一致）：文本 / Markdown 按**字节**解码：BOM（UTF-8 / UTF-16LE / BE）→ 像二进制（有 NUL，或开头 64KB 里 `\t \n \v \f \r ESC` 以外的控制字符超过 1% 且至少 8 个）→ 不当文本，显示「看起来是二进制文件，不按文本显示」（本机给打开 / Finder，服务器给下载）→ 严格 UTF-8（只取了开头时截在多字节字符中间不算错）→ 严格 `TextDecoder('gb18030')`（GBK 的超集）→ 预览头标「GB18030」（悬停说明）→ 都不行按 UTF-8 宽松显示并标「编码未识别」。§14.8 没有记录 WKWebView 的 `TextDecoder('gb18030')`（WebKit 按 Encoding Standard 支持，未在原生窗口实测）：`new TextDecoder('gb18030')` 抛错时，若响应头 `X-CCR-Charset: gb18030`，前端带 `?ccr_utf8=1` 重取一次由后端转成 UTF-8（仍标「GB18030」）。后端同时把 `/preview` 响应的 charset 标对（「在浏览器中打开」直接看 GBK 文本也不乱码）。
- 测试见 §10.9；fake 端到端：fake 模式里 jobid 是作业号的会话就是服务器会话（agent 是本机子进程，HOME = fake HOME），在 `~/proj` 放文本 / GBK / 图片 / 25MB 日志 / HTML + 相对 CSS / 二进制文件，回复里的 chip 逐个点开、下载并核对内容。

## 11. CLI 快捷键提示（ctrl+b 转后台 / ctrl+x ctrl+s 立即发送排队消息）
维护者 2026-11-23 在 123456 上用真实 claude v2.1.330（tmux 200x50）实测（原样摘录见 `fixtures/tui_screens_keys.ndjson` 的 `bg_queued`，其余帧为按实测描述合成、待真机补）：
- 正在运行的 Bash 命令下方：`(ctrl+b ctrl+b (twice) to run in background)`（也兼容 `ctrl+b to run in background`）。tmux `send-keys` 不经过 tmux 前缀键，**发一次 `C-b`** 即转入后台；之后屏幕显示 `Ran 1 shell command`，底栏 `⏵⏵ auto mode on · 1 shell · esc to interrupt · ↓ to manage`，回合结束行 `✻ Crunched for 13s · done 12:13 AM · 1 shell still running`。
- 忙时提交的消息进入队列：多条排队消息是**连续的** `❯ <消息>` 块（多行消息续行两空格缩进），后面**只有一行**共用的 `  ⎿  Queued · ctrl+x ctrl+s to send now`（真机实测，fixture `three_queued_shared`）；输入框占位文字变成 `Press up to edit queued messages`（**不是用户输入**）。`C-x` 再 `C-s` = 立刻中断当前生成并发送排队的消息。
- 真机 v2.1.331：排队块之间也有空行（`❯ Q1` 空行 `❯ Q2` 空行 … `⎿ Queued`）。输入框里有文字时，CLI 的模式行**不显示** `esc to interrupt`（此时 Esc 是清空输入框），即使正在生成。
- 输入框正上方右对齐的 `○ low · /effort`、`tmux focus-events off · add 'set -g focus-events on' to ~/.tmux.conf …` 是 CLI 的提示行，不进草稿；我们**不**改 tmux 配置。

解析（`ccr/tui_parse.py`，纯函数）：`state.hints = {"background": bool, "send_now": bool, "queued": [排队消息文字…], "shells": int|null}`。
- 提示只认**整行**固定写法（`HINT_BACKGROUND_RE` / `HINT_SEND_NOW_RE`，与 `node_agent.GUARD_HINTS` 相同），回复正文里出现同样的字不算；对话框区域不算。
- `queued`：从每个 `⎿  Queued` 行往上收集连续的 `❯` 块（空行跳过；两空格缩进的行是候选续行，往上遇到 `❯` 才归入该块；遇到 `● `、`⎿`、spinner 等其它内容就停，没归属的候选行是助手正文、丢弃），按屏幕顺序；也兼容每条下面各有一行 Queued。排队消息不当作 `echo`（最后一条用户消息）、不进 `live`；后台提示行也不进 `live`（由按钮呈现）。本轮还没有输出（thinking）时，真正发出的那条消息紧挨在排队块上方：`_queued_blocks` 在 ≥2 个 ❯ 块、且再往上是本轮结束行 / `Interrupted` / 启动横幅时（`_turn_boundary_above`），把最上面那块当回显、不当排队消息（只有 1 块或排队块从屏幕顶端开始时保持原样——可能滚出屏幕，无法判断）。否则 echo 会退回上一轮，实时草稿把上一轮整段回复重复显示，开始输出时整段缩回，时间线大幅跳动（用户报告的「发出去之后聊天框一直抖」）。按 Up 会把排队消息拉回输入框编辑（此时 Esc = 中断当前回复），我们不提供 Up 操作。
- 忙时的 busy 补回：`SessionManager._apply_screen` 用 `_busy_hidden_by_input`——输入框有文字、解析为不忙、且没有对话框时，有排队或后台提示即为忙；否则看 claude 自己的 session status == busy（且画面上没有本轮的结束行），读不到 status 时看 spinner。这样忙时「粘贴 → 确认 → 回车」的几帧不会闪成空闲（占位文字、中断按钮、草稿、侧栏状态、统计都不再闪）。fake_tui 同样在输入框有文字时不显示 `esc to interrupt`。测试：`tests/test_queue_busy.py`（按真机版式重建的画面、busy 补回判断、fake 端到端忙时连发 3 条每帧都是 busy）。
- `input.text`：输入框内容**正好**是 `Press up to edit queued messages` 时为空串，另给 `input.placeholder`（`_ensure_input_empty` 等不会误判为残留文字）。
- `shells`：模式行里的 `N shell(s)`，其次结束行的 `N shell(s) still running`。

动作（用户点击按钮或键盘和弦才发送，§0.5 确认类按键）：
- `SessionManager.run_in_background(sid)` / `POST /api/sessions/<sid>/background`：先抓最新屏幕——有对话框（或 status=waiting、trust）→ 409 `dialog_open`；`hints.background` 不为真 → 409 `no_background_hint`；否则发 `["C-b"]`，guard `{input_box:true, hint:"background"}`（agent 发键前重抓屏复核，提示已消失 → 一个键都不按，409 `screen_changed`）。
- `SessionManager.send_now(sid)` / `POST /api/sessions/<sid>/send_now`：同上，`hints.send_now`，无提示 409 `no_send_now_hint`；发 `["C-x","C-s"]`（一次 keys 请求，间隔 40ms），guard `{input_box:true, hint:"send_now"}`。
- 前端（`static/hotkeys.js`）：输入框上方提示条——排队中的消息（标「排队中」）+「转到后台运行（Ctrl+B Ctrl+B）」「立即发送排队消息（Ctrl+X Ctrl+S）」按钮（有对话框 / 已退出 / 断线时不显示按钮）；会话头显示「后台 shell N」。键盘和弦 Ctrl+B Ctrl+B、Ctrl+X Ctrl+S（两次间隔 ≤ 1.5 秒）：**只在对应提示出现、没有对话框、没有弹窗时**拦截并 preventDefault，其余时候不影响输入（macOS textarea 里这些 Ctrl 组合是 emacs 光标键）。
- fake_tui：`/bg` 场景（进度 + ctrl+b 提示，Ctrl+B 转后台、`N shell`、结束行 `… · N shell still running`），忙时的排队消息显示 + 占位文字，Ctrl+X Ctrl+S（1.5 秒内）。


**Ctrl+X Ctrl+K（停止全部后台子代理）**：CLI 2.1.332 实测见 §1；只由子代理托盘的「全部停止」（确认后）触发，流程与 guard 见 §4.2 `stop_all_subagents`。键盘和弦不拦截 Ctrl+X Ctrl+K（在 macOS 输入框里 Ctrl+K 是删到行尾）。

## 12. 提示音（`ccr/notify.py`）
用户需求：做完了、或做到一半需要用户输入 / 授权时发出声音；声音与本机 Claude Code CLI 完成任务时一样（本机 `~/.claude/settings.json` 的 Stop hook = `/usr/bin/afplay /System/Library/Sounds/Blow.aiff`）。服务器会话与本机会话都适用。
- 由**本地后端**在 Mac 上执行 `/usr/bin/afplay <文件>`（argv、不经 shell、`start_new_session` 后台进程、后台线程回收，不阻塞）；浏览器不播放（播不了 aiff）。只被动观察会话状态，不发任何按键、不改 Claude 的任何配置。
- 触发（SessionManager 在每次 meta 推送前，若 `(state, 对话框指纹)` 变化就调用 `Notifier.observe`）：
  - 完成：`busy → idle`，且基线之后确实看到过 busy；用户中断（`interrupt`、`cancel_dialog`、终端面板 Esc/Ctrl+C）或屏幕 `interrupted` 的不响。`send_now` **不**压制（真机：被打断的一轮直接进入排队消息的新一轮、中间没有 idle，压制会吞掉新一轮的完成提示）。
  - 需要操作：从非 waiting 进入 `waiting` / `trust`，对话框种类不是 `model`/`effort`（本程序或用户自己打开的面板不响）；status=waiting 但没解析出对话框也响。同一对话框（指纹 = 种类、标题、问题、预览、非自由输入项的选项）已经提醒过、且用户没操作过就不再响；用户回答过（`choose`/`keys`/`cancel_dialog`/`amend`）后再出现算新的一次。"已提醒"只在真正播放（或因设置关闭而跳过）时记录，候选阶段不记。
  - **status 与屏幕不同步**（2026-11-30 真机 CLI 2.1.332 实测，v2.28 修复「待处理没有提示音」）：claude 的 session status（`~/.claude/sessions/*.json`）出现对话框时**先**变成 waiting，约 10ms 后屏幕才画出对话框（先 `waiting` 且指纹 None，再 `waiting(对话框)`）；回答 / 取消后对话框先没了，status 约 0.6–1s 后才改回来（`waiting(对话框)` → `waiting(None)` → busy / idle）。以前停在 waiting 里只要指纹变了、用户操作过就算新的一次：回答后的 `waiting(None)` 停够 0.8s 就**在用户刚回答完时误响一声**并把"已提醒"记成 None；下一个真正的对话框先是 `waiting(None)`（= 已提醒过、用户没操作 → 重复），再变成 `waiting(对话框)`（停在 waiting 里换指纹但 acted=False → 不算进入）→ **一声不响**（真机日志里与上一次误响交替出现）。现在停在 waiting 里：对话框 → None = 上一个的尾巴，不响；None → 对话框 = 进入这个对话框（刚为 None 响过就算同一个，不响第二次）；对话框 → 另一个 = 用户操作过、且种类 / 标题 / 问题 / 预览不同才算（权限框 Tab 附说明、提问框打字只改选项文字，不算）。为 None 提醒过的只在这一次 waiting 里有效（离开 waiting 即作废；None 没有指纹可比）；基线里的 `waiting(None)` 不记成"已提醒"。
  - 去抖：完成 = 0.8s 内状态一次都没变才播放（马上又忙起来不响）；需要操作 = 0.8s 后**此刻**仍处于 waiting/trust 且仍是候选时的那个对话框（种类、标题、问题、预览相同；首帧选项没画全也算同一个）就播放（真机出现时会短暂闪成 busy 再回来，不影响），判断与记录在同一把锁里，多个候选只响一次；全局 1.5s 内最多响一次——"需要操作"碰上这个间隔（刚为别的会话 / 别的事件响过）不丢，间隔过后再确认一次、仍停在同一个对话框就补响（最多推迟 3 次；系统通知的回调只在第一次确认时调用）；`reset()`（启动后、重新附着、重新 watch、link 断开/重连中）之后的首次状态同步与 2s 内的变化只当基线、不响；`starting`/`exited`/`error` 之后的首个状态也是基线。reset 后状态没变（例如断线重连前后一直 busy）时 SessionManager 也补交一次当前状态作基线（`Notifier.needs_baseline`）：以前 `(state, 指纹)` 没变就不调用 observe，基线一直空着，reset 后第一次真正的变化（出现对话框 / 回复完成）被当成基线吞掉。
  - 日志（app.log，INFO）：真正播放「提示音：<事件> <声音>.aiff（<sid>）」/ dry_run「提示音（不播放）：…」/ afplay 起不来「提示音没有播放出来：…」；"需要操作"被跳过「提示音跳过：<sid> attention（<原因>）」，原因 = `muted`（关闭 / 重启后的静音、reset 的安静期）/ `duplicate` / `disabled` / `global_gap`（推迟 3 次仍在间隔内）/ `no_sound`。只含 sid、事件、声音名、原因，**不含对话框内容**。`state_changed`（确认时对话框已变 / 已消失，屏幕抖动时很常见）与"完成"的跳过（`local_stop_hook` 每轮都有）只记 DEBUG；每次观察的细节（前后状态、对话框种类、指纹的 crc32 短标记、没成为候选的原因 `same_dialog` / `panel` / `duplicate`）也只记 DEBUG（`app.py --verbose`）。
- 设置（`config.json`，`config.py` 白名单校验）：`notify_enabled`（总开关，默认 true）、`notify_on_done`、`notify_on_attention`（默认 true）、`notify_sound`（只接受 `/System/Library/Sounds/<名>.aiff` 真实存在的普通文件名，默认 `Blow`；文件不在了读取时退回默认）。运行时覆盖 `notify_dry_run`（`app.py --no-sound`：只记日志不播放；不写盘、不给前端、不能经 API 设置）。
- API：`GET /api/notify` → `{sounds, default_sound, local_stop_hook, available}`；`POST /api/notify/test {sound?}` → 立即试听一次（不看开关；0.5s 内重复点 400）。设置经 `POST /api/config` 保存。前端：侧栏齿轮按钮 →「设置」弹窗（三个开关、声音下拉、试听、说明）。
- 本机会话防重复（预留给本机模式，jobid == `"local"`）：本机 `~/.claude/settings.json` 的 `hooks.Stop` 里已有含 `afplay` 的命令（**只读**检查，按 mtime/size 缓存）→ 跳过"完成时"（CLI 自己会响），"需要操作时"照常。设置弹窗显示说明与检测结果。
- `SessionManager(notifier=None)` 默认 `NullNotifier`（`Notifier` 的子类：状态机与回调照常，设置视为关闭、永不播放、没有试听；测试用）；`app.py` 传入真实 `Notifier(store.get)`。测试一律 mock afplay，不真的出声。
- **完成回调**（侧栏「新回复」，§15.1）：`Notifier.add_listener(fn)`。"完成"候选在 `_confirm` 里通过 muted（`quiet_until`）与 gen（确认延迟内状态没变）两步检查即为**本轮完成确认**，此时回调 `fn(sid, "done")`；之后的 disabled（总开关 / 完成时开关）、local_stop_hook、global_gap 只决定响不响，不影响回调。回调在释放 `Notifier._lock` 之后、在定时器线程里调用（锁顺序是 `s.lock → Notifier._lock`，反过来会死锁）；回调抛异常只记日志。"需要操作"不回调。
- **需要操作回调**（系统通知，§12.1）：`add_listener(fn, kinds=("done", "attention"))` 才会收到 `fn(sid, "attention")`（不带 kinds = 只有 "done"，与以前相同）。"需要操作"候选在 `_confirm` 里通过 muted、"此刻仍停在同一个对话框"、"不是已提醒过的同一个对话框（用户没操作过）"三步检查即回调；之后的 disabled（总开关 / 需要操作时开关）、global_gap 只决定响不响。回调同样在锁外、定时器线程里。`SessionManager._on_notify_event` 据此记 `_Session.attn_at`（`time.time()`，单调递增，只在内存里、`_restore` 不读）并推 meta；**不**设 `done_at`、不影响未读。

### 12.1 macOS 系统通知（原生窗口，2026-11-28，`static/sysnotify.js`；原生壳见 §14.12）
用户需求（T3 Code / Orca 调研清单第 11 项）：会话「完成一轮」或「需要你处理」时弹 macOS 系统通知，点通知打开对应会话。
- **判定不另造一套**：完成 = meta.`done_at` 变大（与提示音、侧栏「新回复」同一个判定，§12 / §15.1），且此刻 `unread`；需要操作 = meta.`attn_at` 变大（与「需要我操作时」提示音同一个去抖与去重），且此刻 state 仍是 `waiting` / `trust`。页面对每个会话记下看到过的最大 `done_at` / `attn_at`：bootstrap 后 `seed`（基线，不通知）；之后第一次见到的会话（新建 / 别的窗口新建的 `added` meta）也只记基线；SSE 重连回放、`/events` 回放的旧 meta 不会再通知；超过 10 分钟的时间戳不通知（防御）。`/events` 回放期间（`hold`）的 meta 只会更旧。
- **何时弹**：设置里的「系统通知」开关打开（存在原生壳的 UserDefaults `CCRSysNotify`，默认关闭，只对这个原生窗口生效），且（窗口不在前台 **或** 不是当前打开的会话）。页面用 `document.visibilityState === 'visible' && document.hasFocus()` 判断前台；消息带 `current`（是不是当前会话），原生壳再用 `NSApp.isActive && window.isKeyWindow && 可见` 核对一次。同一会话同一种通知 20 秒内只发一次（不同种类照发）；原生壳里同一会话用同一个 identifier（新的替换旧的，通知中心里每个会话只留一条）。
- **内容**：标题 = 会话标题（`display_title`，清掉控制字符，最多 120 字）；正文 = 「完成」/「需要审批：<工具>」（`Bash command` → `Bash`）/「需要回答：<问题标题>」/「需要确认：信任这个目录」/「需要处理：<对话框标题>」/「需要你处理」（最多 160 字）。通知不带声音（声音仍由 §12 的 afplay 负责）。
- **通道**：页面 → `window.webkit.messageHandlers.ccrNotify.postMessage({op, …})`（WKScriptMessageHandlerWithReply，返回 Promise）。op：`status` → `{available, enabled, auth, badge, open?, error?}`（`auth` 多一个 `unknown` = 原生壳还没接入通知中心、没去查；`badge` = `enabled` / `disabled` / `notSupported` / `unknown`，老原生壳没有这个字段 → 页面当作 `unknown`）；`enable {on}` → 同上（**只有用户第一次打开开关时**原生壳才请求系统授权，绝不在启动时请求）；`badge`（只由设置里角标按钮的点击触发）→ 同上；`post {sid, kind, title, body, current}` → `{ok, reason?}`；`clear {sid}`（用户打开会话时清掉它那条通知）。只有原生窗口里有这个 handler；浏览器 / Chrome / 手机里 `available = false`，什么都不做，设置里显示「只在 Mac 上的 CC Remote Chat 原生窗口里可用」（手机远程访问时整节不显示）。
- **点通知**：原生壳激活窗口并执行 `ccr-native-open-session` 事件脚本（detail.sid），页面监听者 `preventDefault` 表示接手，然后与点侧栏那一行相同：打开该会话并标为已读（§15.1 的「清除只认用户操作」：点通知就是用户操作）。会话还没加载出来（冷启动 / 页面正在重新加载）→ 页面先记下，bootstrap `seed` 之后再打开（60 秒内有效）；页面没接手 → 原生壳记下，页面下次 `op=status` 时取走。
- 设置弹窗（`sysNotifySection`）：开关 + 说明（何时弹、内容、不带声音、只对原生窗口）+ 按授权状态的提示（第一次会弹系统授权框——`auth` 为 `unknown` 时同样按这个口径 / 已授权 / 在「系统设置 → 通知」里被关掉时提示去那里打开，琥珀色圆点）。
- **程序坞角标与通知授权**（2026-12-01，用户报告：macOS 27 上 `lsappinfo` 显示 StatusLabel 已设、程序坞上却没有数字）：在新版 macOS 上，app 一旦接入过通知中心（哪怕只调用过 `getNotificationSettings`），程序坞角标（§15.1 的 `(n)`）就受「系统设置 → 通知 → 该 app → 标记应用程序图标」控制：授权 `notDetermined`、或授权时没申请 `.badge`，角标都被**静默**吞掉；只申请过 `.alert` 的 app 系统设置里没有角标开关；已决定过授权的 app 再申请 `[.alert, .badge]` 不会再弹框，只会静默加上角标开关（默认关）；从没接触通知中心的 app 角标照常显示（参考 cmux PR manaflow-ai/cmux#14242、crbug 579714589）。以前每次页面加载 `init → refresh → op=status` 都会让原生壳查一次授权，等于把从没打开过系统通知的 app 也接入了通知中心。现在：原生壳**懒接入**（§14.12，用户操作之前 `status` 不碰通知中心、回 `auth / badge = unknown`）；授权都申请 `[.alert, .badge]`；设置里「系统通知」开关下面加一行「程序坞角标」（只在原生窗口里、`available` 时显示），纯函数 `badgeInfo(status)` 按状态给说明和按钮：
  - `auth` 不是 denied 且 `badge = enabled`：「程序坞图标上会显示需要你看的会话数（新回复 + 待处理）」，没有按钮；
  - `auth` 为 `unknown` / `notDetermined`，或 `badge = unknown`（含老原生壳）：说明「macOS 要求通知授权后才显示程序坞图标上的数字」（`notDetermined` 明说「还没授权，所以现在不显示」、琥珀色圆点；`unknown` 时原生壳没去查，可能正常也可能已被吞掉，所以写「看得到数字就不用管；看不到就点按钮」），按钮「允许显示角标」，点了提示「在系统弹出的授权框里点『允许』；只授权，不会因此弹通知横幅」；
  - 已授权（authorized / provisional）但 `badge` 为 `disabled` / `notSupported`：「角标在系统设置里关着」，按钮「打开系统设置」，提示到「通知 → CC Remote Chat」里打开「标记应用程序图标」；
  - `denied`：通知被拒绝、角标也不显示，按钮「打开系统设置」。
  按钮 → `op=badge`（`SysNotify.requestBadge`），回包刷新这一行；进行中按钮禁用（防连点）；老原生壳不认这个 op（reject）→ 提示更新 app。设置弹窗开着时窗口 `focus`（从系统设置切回来）重读一次 `op=status`；弹窗关掉即移除监听。
- 测试：`tests/test_sysnotify.py`（Notifier 的 attention 回调与提示音同一规则、不看响不响；meta.attn_at；node：基线 / 回放 / 前台当前会话 / 合并 / 正文 / 消息字段 / 打开会话 / 没有 handler / `badgeInfo` 的各种 auth × badge 组合与老回包 / `setStatus` 的 badge 解析 / `requestBadge`；main.swift 的 ccr-notify-script 一段单独编译用 JavaScriptCore 核对；源码规则含懒接入、`[.alert, .badge]`、badge op 不动 enabled、强制重刷）；回放页第 14s 节（stub 掉 handler 核对调用时机与内容、设置里的开关只在点击时 op=enable、角标一行的各状态 / 按钮只在点击时 op=badge / 防连点 / focus 重读 / 老原生壳、浅色 / 深色）。

### 12.2 防休眠（2026-11-28，`ccr/keepawake.py`、`static/keepawake.js`）
用户需求（调研清单第 1 项）：有会话在干活时不让 Mac 空闲睡眠（服务器会话在跑时 Mac 睡着了 ssh 会断）。
- **在干活** = 侧栏的「在干活」（§15）：meta.`working`（主会话 busy，或 idle 但子代理在跑）且 state 是 busy / idle、link 不是 `down` / `ended`（侧栏显示「连接断开」/「作业已结束」的不算）。等审批 / 等回答（waiting / trust）、启动中、已退出、出错都不算。本机与服务器会话都算。
  另外（2026-12-04，§17.8）：**本机会话**（jobid=`local`）的 Codex 任务在跑（meta.`codex.running` > 0，link 不是 down / ended）也算在干活——Codex 跑在这台 Mac 上，睡着了它也停；服务器会话的 Codex 不算（跑在服务器上，Mac 睡不睡不影响它）。Codex 等你审批 / 在问不算在跑（与 Claude 的等审批一样）。`keepawake.local_codex_running(meta)`。
- **做法**：后端线程每 5 秒读一次 `SessionManager.list_sessions()`（只读 meta）。有会话在干活 → 运行 `/usr/bin/caffeinate -i -w <后端 pid>`（argv、不经 shell、`start_new_session`、stdin/stdout/stderr = /dev/null、不改环境变量）；全部空闲满 60 秒 → SIGTERM 结束（2 秒不退再 SIGKILL）。期间来回切换不重复起进程；caffeinate 意外退出 / 起不来 → 30 秒后再试；找不到可执行文件只警告一次。`-i` 只阻止**空闲**系统睡眠：合上盖子、手动睡眠照样会睡，显示器照常熄灭。后端正常退出时 `stop()` 结束它；被 kill -9 时 `-w` 让 caffeinate 自己退出。
- **设置**：config.json 的 `keep_awake`（布尔，默认 true）。`POST /api/config` 改它时 `poke()`：关掉立即放开、打开且有会话在干活立即开始。手机远程口不能改（Mac 本机的电源设置，`remote_access.forbidden_config` → 403 `remote_forbidden`，混在别的字段里也整体拒绝），能看 `GET /api/keepawake`；设置里显示为禁用并说明「只能在 Mac 上修改」。
- **fake 模式**（`app.py --fake`）：`dry_run` —— 状态机与 `/api/keepawake` 照常，只记日志「防休眠（演示模式，不运行 caffeinate）」，绝不起真进程。测试一律注入假 Popen / 时钟（`tests/test_keepawake.py`：开始干活 → 启动、argv、60 秒全空闲 → 结束、反复切换不重复起、关开关立即结束、后端关闭时结束、SIGTERM 不退 → SIGKILL、意外退出后的间隔、找不到可执行文件、演示模式不调用 Popen、后台线程 + poke、设置校验、server 挂钩；`tests/test_remote_access.py::TestRemoteKeepAwake`）。
- 设置弹窗（`keepAwakeSection`）：开关 + 说明 + 状态行（每 3 秒 `GET /api/keepawake`，关弹窗即停）：「正在阻止空闲睡眠：N 个会话在干活」（绿点）/「会话都空闲了，约 N 秒后恢复正常睡眠」/「没有会话在干活，Mac 正常睡眠」/「已关闭」/ 演示模式后缀。回放页第 14s 节。

## 13. 本机选目录（系统对话框）、默认跳过权限、权限模式选择栏
需求：本机用苹果自带的"选择文件夹"对话框选启动目录；新建对话框可选 `--dangerously-skip-permissions`（启动时没带，进入对话后就切不到 bypass），且按运行位置记住上次的选择；权限模式做成选择栏，能直接看到并选择所有模式。

### 13.1 本机：系统"选择文件夹"对话框（`ccr/macdialog.py`）
- `POST /api/local/choose_folder {"default"?: 路径}`（需要 token，只在用户点击「选择文件夹…」时调用）→ `{"path": "/Users/…/dir"}`（去掉末尾 `/`，根目录 `/` 除外）或 `{"cancelled": true}`（osascript 报 -128）。
- 执行 `/usr/bin/osascript -e <固定脚本行>… [默认目录]`：argv、不经 shell；默认目录只作为 `on run argv` 的 `item 1` 传入，**绝不**拼进 AppleScript 源码。脚本：`on run argv` → `tell me to activate` → `choose folder with prompt "选择 claude 的启动目录" [default location (POSIX file (item 1 of argv))]` → `return POSIX path of f`。只用 StandardAdditions，**不**用 `tell application "Finder"` / `"System Events"`（会触发 TCC 自动化授权）。
- 默认目录：`~` / `~/…` 展开为本机 HOME，规范化后必须是已存在的目录，否则对话框不带默认位置。
- 同一时间只允许一个对话框（再请求 → 409 `dialog_busy`）；超时 10 分钟（杀掉 osascript，504 `timeout`）；其它失败 502 `dialog_error`；fake 模式 / 非 macOS / 没有 `/usr/bin/osascript` → 501 `unavailable`。
- 前端：新建会话对话框运行位置为本机时，「浏览…」变成「选择文件夹…」= 这个接口（返回后填入工作目录，取消不变）；应用内目录浏览保留为次要入口（"应用内浏览"小链接）。服务器侧不变。测试一律 mock subprocess（测试类里另有"任何未 mock 的 osascript 调用直接失败"的安全网），绝不真的弹框。

### 13.2 新建会话的默认权限（`static/launchprefs.js`）
- 「权限」下拉按运行位置分别记住用户上次的选择（`localStorage` `ccr.perm.local` / `ccr.perm.server`，创建成功时保存）。初始值：本机、服务器都 = 默认（不加参数）。preset 明确给了权限参数时以 preset 为准；从历史续接时用该运行位置记住的值。
- 已确认本机与服务器的 settings.json 都有 `skipDangerousModePermissionPrompt: true`，带该参数启动不会弹警告；万一弹出也按通用对话框显示。

### 13.3 权限模式选择栏
真机实测（claude v2.1.330）Shift+Tab 循环与模式行：不带参数 `⏵⏵ auto mode on (shift+tab to cycle)` → `⏸ manual mode on` → `⏵⏵ accept edits on (shift+tab to cycle)` → `⏸ plan mode on (shift+tab to cycle)` → auto；带 `--dangerously-skip-permissions`：`⏵⏵ bypass permissions on …` → auto → manual → accept edits → plan → bypass；带 `--permission-mode manual`：manual → accept edits → plan → auto。模式行后面可能跟 ` · ← for agents`、` · esc to interrupt`、` · 1 shell` 等。**循环顺序固定为 manual → acceptEdits → plan → [bypassPermissions，仅以跳过权限启动] → auto → manual；dontAsk 不在循环里。** fake_tui 按此顺序模拟。
- `session.mode_cycle(launch, seen)` / meta `mode_cycle`：本次启动后能循环到的模式。bypass 只在 launch 带 `skip_permissions`、或 `permission_mode == bypassPermissions`、或模式行上实际看到过时才在循环里（`modes_seen` 每次重启清空）。
- `POST /api/sessions/<sid>/mode {"mode": X}` → `SessionManager.set_mode`：先抓最新屏幕——有对话框（含 status=waiting、trust）→ 409 `dialog_open`；看不到模式行 → 409 `no_mode_line`；已经是 X → `{"ok":true,"mode":X,"steps":0}`；X 不在循环里 → 409 `mode_needs_restart`（一个键都不按）。否则每次发一个 `BTab`（guard `{input_box:true}`：agent 发键前重抓屏复核，不通过 → 409 `screen_changed`，什么都没按），发完等模式行变成新模式再决定是否继续，最多 6 次：到达 → `{"ok":true,"mode":X,"steps":n}`；模式行没变 → 409 `mode_stuck`；途中出现对话框 → 409 `dialog_open`；转回已经过的模式（转了一圈）或次数用完 → 409 `mode_unreachable`。错误信息都说明当前停在哪个模式。忙碌（生成中）也允许切换。与 `mode/cycle`（单次 Shift+Tab）共存。
- `restart(sid, …, mode=X)` / `POST /restart {"mode": X}`：覆盖权限启动参数，在"会话里改过的模型/effort/模式沿用当前值"（`_carry_launch_locked`）**之后**应用：X = bypassPermissions → `--dangerously-skip-permissions`（去掉 `--permission-mode`）；其它 → `--permission-mode X`（去掉跳过权限）。不给 mode 时行为与以前完全一致。与 v2.2.1 的"还没有对话就以新会话启动"兼容：是否带 `--resume` 由 tx_loaded/tx_conv/tx_noconv 决定，与权限覆盖互不影响；覆盖后的参数写回 launch，之后"--resume 报 No conversation found 自动以新会话重启"也沿用它。
- 前端（`static/modes.js` + `static/composerbar.js`）：输入框底栏的模式 chip（中文名，英文 id 在 tooltip；点击弹出列表，下方放不下就向上弹、不出窗口，再点一次收起）列出 手动审批 manual、自动接受编辑 acceptEdits、计划模式 plan、跳过权限 bypassPermissions、自动 auto、不询问 dontAsk（附简短说明），标出「当前」；不在本次循环里的标「需重启」。选循环里的 → `POST /mode`；选「需重启」的 → 确认框（以 --resume 重启、对话历史保留、正在生成会被中断）→ `POST /restart {"mode": X}`。列表底部与 chip 旁各保留一个「Shift+Tab」小按钮（`mode/cycle`；底栏窄时写成 `⇧Tab`）。有对话框 / 已退出 / 断线时循环里的模式不可选（「需重启」仍可选）。

## 14. 原生 Mac 应用（`tools/macapp/main.swift`，分支 feat-native）
用户问题（2026-11-23）："打开这个软件，缩放之后看它是 Chrome，并不是 CC Remote Chat"——旧 `.app` 只是 shell 启动壳，窗口其实是 `open -na "Google Chrome" --args --app=…`，所以程序坞、Cmd+Tab、最小化后显示的都是 Chrome。现在 `.app` 是 **Swift + AppKit + WKWebView 的原生应用**（单文件，不用 Xcode 工程）。§0 红线不变：原生应用不碰 Claude Code 的任何配置/提示词/hook，不读写 `~/.claude*`，只读写数据目录里的 `window_request`、`window_login_url`、`logs/launcher.log`。

### 14.1 组成与进程关系
- 后端仍是 `python3 app.py`，**独立的后台进程**：关窗口、退出本应用（⌘Q）都不停后端（与 Chrome 方案一致）；远端/本机的 claude 本来就不受影响。停止后端仍用 `python3 app.py --stop`。
- 原生应用 = 窗口 + 菜单 + WKWebView（显示 `http://127.0.0.1:<端口>/`），以及"取登录链接 / 必要时启动后端"。认证不变：仍是一次性登录码（120 秒、只能兑换一次，放在 URL fragment）换 `X-CCR-Token`。
- 原生应用自己的数据只有系统按 bundle id 保存的：UserDefaults（缩放 `CCRPageZoom`、窗口位置）与 WebKit 存储（`~/Library/WebKit/<bundle id>`、`~/Library/Caches/<bundle id>` 等，里面是页面的 localStorage / sessionStorage）。

### 14.2 登录链接交接（`app.py`，`tests/test_app_window.py`）
- 原生应用先建 `<数据目录>/window_request`（0600），再运行 `python3 app.py`：没有实例就启动新实例；已有实例时沿用原逻辑发 SIGUSR1 → `reopen`。两条路径最终都调用 `open_window(server, data_dir, no_browser)`。
- `open_window` 每次生成新登录码；`take_window_request(data_dir)`：请求文件存在、是本人的普通文件、60 秒内创建（`WINDOW_REQUEST_MAX_AGE`，原生应用最多等 25 秒；容许 5 秒时钟偏差）→ 删掉它，`write_window_login_url` 把 URL **原子**写入 `<数据目录>/window_login_url`（同目录 mkstemp 0600 → fsync → `os.replace`，目标是软链接时替换链接本身），**不再**打开 Chrome，返回 `"native"`；日志只记"已把登录链接交给原生应用窗口"，不记链接。过期 / 软链接 / 不是普通文件的请求同样删除，但按原行为开窗（防残留请求劫持之后在终端里手动运行的实例）。没有请求 → 原行为（Chrome 应用窗口，或 `--no-browser` 打印）。有请求时 `--no-browser` 也写文件（请求优先）。写文件失败只记日志（返回 `"error"`，不退回去开 Chrome；原生窗口会超时并显示错误页）。
- 测试：请求的存在/过期/未来时间/软链接/目录、原子写与 0600/覆盖/不跟随软链接/失败清理、三种去向（浏览器用 mock）、请求失败不开 Chrome；fake 端到端（临时数据目录、`--port 0`）：新启动 → 写文件；再运行 app.py → SIGUSR1 → 写文件（新登录码、同端口）；没有请求 → 打印；`--stop`。

### 14.3 原生应用：连接（后台线程，`Backend.connect`）
1. 校验 Info.plist 的 `CCRPython`（可执行）与 `CCRAppPy`（存在），否则直接显示错误页（"重新运行 tools/make_app.sh"）。
2. 建数据目录与 `logs/`（0700）→ 删旧的 `window_login_url` → 删旧请求后 `O_CREAT|O_EXCL|O_NOFOLLOW` 0600 新建 `window_request`。
3. `posix_spawn` 运行 `<python> <app.py> [--data-dir D] [CCRArgs…]`：`POSIX_SPAWN_SETSID`（新会话，与本应用脱离）、`POSIX_SPAWN_CLOEXEC_DEFAULT`（只继承下面 3 个 fd）、信号屏蔽字清空 / 处置复位；stdin=`/dev/null`，stdout/stderr 追加到 `<数据目录>/logs/launcher.log`（0600），cwd=HOME。后台线程 `waitpid` 回收（常驻后端会一直阻塞在那里，属正常）。
4. **环境变量白名单**：`HOME USER LOGNAME SHELL TMPDIR SSH_AUTH_SOCK LANG __CF_USER_TEXT_ENCODING`（没有 LANG 时设 `zh_CN.UTF-8`；`__CF_USER_TEXT_ENCODING` 与终端.app 新开窗口一致、不是凭据），`PATH=/usr/bin:/bin:/usr/sbin:/sbin:/usr/local/bin:/opt/homebrew/bin`。绝不把调用者的 `CLAUDECODE`、`CLAUDE_CODE_*`、`ANTHROPIC_*` 等带进后端（之前出过问题）。实测后端进程的环境只有这些键（外加 python.org 框架版 python 自己设的 `__PYVENV_LAUNCHER__`）。
5. 每 0.1 秒轮询，最多 25 秒：读到 `window_login_url`（`O_NOFOLLOW`、本人的普通文件、<4KB、内容必须是 `http://127.0.0.1:<端口>/#code=…`）→ 删掉 → 主线程 `webView.load`。app.py 非 0 退出（如"无法确定其进程号"）→ 立即失败；超时 → 删掉 `window_request` 后失败。
6. 失败 → WKWebView 里显示本地错误页（`loadHTMLString`，无脚本）：失败原因、launcher.log 路径、提示"后端是旧版本（不支持原生窗口，会改开 Chrome）时先 `--stop`"、「重试」与「在 Finder 中显示日志」按钮（`ccr-native://retry`、`ccr-native://reveal-log`，只在主框架且当前是本地页时处理）。连接中显示"正在连接后端…"页（已在显示应用页面时不替换）。原生应用自己的事件也以 `[原生应用]` 前缀追加到 launcher.log。

### 14.4 重连
- 后端存活判断 `Backend.livePid`：读 `app.pid`（`{"pid": N}`）→ `kill(N, 0)` → `KERN_PROCARGS2` 读 argv，必须有 `app.py`（防 pid 复用）。
- 用户再次打开应用（`applicationShouldHandleReopen`：点程序坞图标 / 再次 `open`）或应用变为活动：后端不在 → 重新连接（会启动后端）；pid 与上次连接（成功或失败）时不同 → 重新取登录链接；页面正显示"会话已失效" → 重新取；否则只把窗口提到前面。上次失败时后端还活着（例如旧版后端）就不在每次激活时重试，等用户点「重试」/⌘R。
- 每 3 秒查一次 pid：变成新的存活 pid（后端被重启过，例如部署）→ 自动重连；后端死了**不**自动拉起（可能是用户主动 `--stop`；页面自己显示"连接断开，正在重连…"）。
- "会话已失效"探测：在**隔离的** `WKContentWorld.defaultClient` 里注入一段只看 `body > .auth-lost` 是否出现的脚本（MutationObserver 只观察 body 的直接子节点），经同一隔离世界的 `ccrNative` 消息通知原生应用；页面脚本看不到这个 handler；只接受主框架、本应用 origin 的消息。后端活着时自动重取登录链接（5 分钟内最多 3 次）。
- 加载新登录链接：页面已在 `/` 时是同文档 fragment 跳转 → 前端原有的 `hashchange` 处理兑换登录码并 `location.reload()`；在本地页时是普通加载。
- WebContent 进程崩溃 → 应用页面 `reload()`（token 在 sessionStorage，实测崩溃后仍在，无需重新登录；万一丢了会走上面的"会话已失效"自动重取）；本地页则重新显示/重新连接。

### 14.5 窗口与菜单
- 标题跟随 `document.title`（KVO `webView.title`，空时「CC Remote Chat」）；标题前缀 `(n) ` = 有新回复或待处理（/model、/effort 面板除外）的会话数 → 程序坞角标（§15.1）；`setFrameAutosaveName("CCRMainWindow")` 记住位置大小；`tabbingMode = .disallowed`、`isRestorable = false`。
- 关闭（⌘W / 红色按钮）= `orderOut` 隐藏，不销毁 WebView、不断开 SSE；全屏时先退出全屏再隐藏；点程序坞图标重新显示（最小化的先还原）。`applicationShouldTerminateAfterLastWindowClosed` = false。
- 菜单（中文）：应用菜单（关于、隐藏 ⌘H、隐藏其他 ⌥⌘H、全部显示、退出 ⌘Q）；编辑（撤销 ⌘Z、重做 ⇧⌘Z、剪切、拷贝、粘贴、全选——**必须有**，否则 WKWebView 里 ⌘C/⌘V 不工作；查找… ⌘F、查找下一个 ⌘G、查找上一个 ⇧⌘G——WKWebView 把带 ⌘ 的按键先交给网页，网页的查找栏处理了（preventDefault）菜单就不会再收到；从菜单栏点时向页面派发 `ccr-find` 事件，§7「会话内查找」）；显示（重新载入 ⌘R、实际大小 ⌘0、放大 ⌘=、缩小 ⌘-、进入全屏 ⌃⌘F）；窗口（最小化 ⌘M、缩放、关闭 ⌘W、前置全部窗口；`NSApp.windowsMenu`）。系统自动补的项（听写、表情与符号、全部关闭、平铺…）保留。缩放用 `pageZoom`（0.5–3.0 共 13 档），存 UserDefaults `CCRPageZoom`。
- `CFBundleDevelopmentRegion=zh_CN` + `CFBundleAllowMixedLocalizations`：系统提供的文字（关于面板、NSAlert、右键菜单、窗口菜单自动项）跟随系统语言显示中文。

### 14.6 WKWebView 行为
- 外部打开（`NSWorkspace.shared.open`，只允许 http/https/mailto，其它协议如 `file:` 忽略并记日志）：`target=_blank`（targetFrame 为 nil）、`window.open`（`createWebViewWith` 返回 nil）、主框架里跳到非本应用 origin 的导航、本应用的 `/preview/…` 地址（"浏览器打开""在浏览器中打开"）。子框架（预览 iframe）照常加载 http/https/about/data/blob。
- 下载（WKDownload）：`<a download>`、blob/data 链接（`shouldPerformDownload`）、`canShowMIMEType == false`、`Content-Disposition: attachment` → 保存到 `~/Downloads`（文件名取最后一段、去掉控制字符和 `/ : \`、去掉开头的点，重名加 ` (1)`），完成后发 `com.apple.DownloadFileFinished` 让程序坞"下载"叠放跳一下；失败弹 NSAlert。
- JS `alert`/`confirm`/`prompt` → NSAlert（窗口可见时用 sheet）；`<input type=file>` → NSOpenPanel（前端目前没有用到）。
- **拖入文件**（§9.8）：WebView 是 `CCRWebView`（`WKWebView` 子类），重写 `draggingEntered/Updated/Exited`、`prepareForDragOperation`、`performDragOperation`、`concludeDragOperation`：拖动粘贴板（不是系统剪贴板）上有本机文件 URL（`readObjects(forClasses:[NSURL], options:[.urlReadingFileURLsOnly])`，最多 20 个）且当前显示的是本应用页面（`pageState == .app`）时，这次拖动整个由本类处理、WebKit 完全不知道：进入 / 离开 / 放下分别在页面里派发 `ccr-native-drag`（`{phase:"enter"|"leave", paths}`）/ `ccr-native-drop`（`{phase:"drop", paths}`）事件（脚本由 `ccrDropEventScript` 用 `JSONSerialization` 生成，路径只是字符串内容），光标显示"拷贝"；不读文件内容、不转义（转义在页面 / 后端做，有单测）。其它拖动（页面里拖文字、侧栏排序、从网页拖来的没有文件 URL 的图片、错误页上的拖动）一律交给 WebKit；文件被当成导航时照旧被导航策略拦下（`file:` 不打开）。手工验证：打开原生窗口进入一个本机会话 → 从 Finder 拖一张 png 进窗口（出现覆盖层「松开即可 · 1 张图片…」）→ 松开后输入框顶部出现 `#N` 图片条、终端面板里 claude 输入框是 `[Image #N]`；截屏（⌘⇧4）后把右下角浮动缩略图拖进窗口同样；拖一个 .py 文件 → 转义后的路径插进输入框；服务器会话拖入 → 提示不支持。
- `isElementFullscreenEnabled = true`（12.3+，"网页预览"卡片的全屏）；`isInspectable = true`（13.3+，可用 Safari 的"开发"菜单调试）；`javaScriptCanOpenWindowsAutomatically = false`；`allowsMagnification`/返回手势关闭；UA 追加 `CCRemoteChat/1.0`；数据存储 `WKWebsiteDataStore.default()`（按 bundle id 持久化 localStorage）。

### 14.7 Info.plist 与 `tools/make_app.sh`
- 有 `xcrun swiftc`：`-O -swift-version 5 -target <arch>-apple-macos12.0 -framework Cocoa -framework WebKit`，可执行文件名 = `CFBundleExecutable` = 「CC Remote Chat」（ps、活动监视器、System Events 里的进程名也一致）；Info.plist 由 plistlib 生成：`CFBundleName`/`CFBundleDisplayName` = CC Remote Chat、`CFBundleIdentifier=local.cc-remote-chat`、图标 `AppIcon`、版本取 `git describe --tags --abbrev=0`、**没有** `LSUIElement`、`NSHighResolutionCapable`、`NSPrincipalClass=NSApplication`、`NSAppTransportSecurity{NSAllowsLocalNetworking}`、`LSMinimumSystemVersion=12.0`、`CCRPython`/`CCRAppPy`。然后 `codesign --force --sign - --timestamp=none <bundle>`（ad-hoc）、`touch`、`lsregister -f`。
- 没有 swiftc / 编译失败 / `CCR_NO_NATIVE=1`：回退为原来的 shell 启动壳（`LSUIElement`、Chrome 应用窗口），并打印提示。
- 仅自测用的环境变量（正式版不写这些键）：`CCR_BUNDLE_ID`（如 `local.cc-remote-chat.test`，与正式版的 LaunchServices 注册、UserDefaults、WebKit 数据分开）、`CCR_DATA_DIR`（→ `CCRDataDir`，后端加 `--data-dir`，launcher.log 也写在这里）、`CCR_ARGS`（→ `CCRArgs` 数组，如 `--fake --port 18765 --no-sound --no-browser`）、`CCR_SANDBOX_PROFILE`（→ `CCRSandboxProfile`，后端用 `/usr/bin/sandbox-exec -f <profile>` 包一层）、`CCR_DOWNLOAD_DIR`（→ `CCRDownloadDir`）、`CCR_SELFTEST=1`（`-D CCR_SELFTEST`：`<数据目录>/selftest/cmd-*.json` 命令文件驱动 eval / 合成点击与按键 / 菜单 / 关窗 / 重开 / 快照 / 网页进程 pid；外部链接只记录不打开；不提供读写系统剪贴板的操作。正式版不编译这段代码）。

### 14.8 兼容性（自测版 + fake 后端，WKWebView 实测，macOS 27.2 / arm64）
- 可用：登录码换 token；SSE（"已连接"、流式回复、后端重启后自动重连并重新附着 3 个会话）；`_check_origin`（WebKit 同源 POST/GET、SSE 全部通过，Host=127.0.0.1:端口）；剪贴板（代码块"复制"的 `navigator.clipboard.writeText` 成功、灯箱"复制图片"的 `ClipboardItem` 成功——127.0.0.1 是安全上下文；⌘A/⌘C/⌘V/⌘X/⌘Z/⇧⌘Z 经编辑菜单可用）；预览 iframe（sandbox + CSP 的网页预览卡片与右侧面板，样式/脚本/图片子资源正常）；灯箱（打开、+/- 缩放、下载、Esc）；提示条（toast、快捷键提示条与"转到后台运行"）；设置弹窗；主题与彩色区分切换（localStorage 持久化，重开应用后保留）；新建会话对话框（`<dialog>` showModal、运行位置切换）；PDF 预览（不加 sandbox 的 iframe 里由 WebKit 内置 PDF 查看器正常显示）；JS confirm（NSAlert sheet）；下载（`<a download>`、attachment、重名去重）；外链 / window.open / 预览地址交给默认浏览器、`file:` 被忽略。
- 差异与改动：① WebKit 里占位文字比输入框宽时会算出横向溢出，接了鼠标（传统滚动条）时横向滚动条把单行输入框挤得只剩半行 → `.composer-box textarea` 加 `overflow-x: hidden`；② 输入框隐藏时 `autosize()` 会把高度写成 0px（被 min-height 撑到 26px、比一行矮，出现竖向滚动条）→ `scrollHeight` 为 0 时保持 auto；③ Safari/WKWebView 的触控板捏合不发 ctrl+wheel，而是非标准 `gesturestart/gesturechange` → 灯箱加了这组监听（Chrome 没有这些事件，不受影响；真机捏合待验证）。
- 未实测（避免打扰正在使用这台 Mac 的用户）：⌃⌘F 窗口全屏与网页元素全屏（只确认 `document.fullscreenEnabled` 为 true）；`<input type=file>`（前端没用到）；Stage Manager 开启时 ⌘M 后 `isMiniaturized` 仍为 false（⌘M 已送达窗口，最小化后在程序坞里的标题 = 窗口标题）。

### 14.9 已知限制
- Chrome 应用窗口里 localStorage 存的偏好（主题、彩色区分、侧栏宽度、上次的运行位置/权限/目录、历史面板位置等）**不会迁移**到原生应用（WebKit 的存储按 bundle id 单独保存），需要重新设一次。
- ad-hoc 签名：每次重新生成 `.app` 签名都会变，macOS 可能把它当成新应用，之前授予的"文件夹访问 / 自动化"等隐私权限要重新允许（后端子进程的这类权限归属本应用）。Gatekeeper 不影响本机生成的应用。
- 正在运行的后端如果是旧版本（不认识 `window_request`），收到 SIGUSR1 会照旧打开 Chrome，原生窗口 25 秒后显示错误页：部署后先 `python3 app.py --stop` 再打开应用。
- 项目目录移动或换了 Python 后需要重新运行 `tools/make_app.sh`（路径写在 Info.plist）。

### 14.10 内置模式与 dmg（`tools/make_dmg.sh`，给没有开发环境的人用）
目标：Apple 芯片 Mac、macOS 12+，对方只要自己装好 Claude Code 并在终端里登录过一次；双击 dmg → 把 app 拖进「应用程序」→ 第一次打开在「系统设置 → 隐私与安全性」点一次「仍要打开」（ad-hoc 签名，没有开发者账号）即可用，不需要 Homebrew、Python、tmux 或任何配置。**所有新逻辑只在内置模式下生效**；没有 `CCRBundled` / `--bundled` 时（从源码运行、tools/make_app.sh 生成的 app）行为、argv、keeper 命令逐字不变（`tests/test_bundled.py` 锁定）。
- **组成**：`Contents/MacOS/CC Remote Chat`（原生壳，`-target arm64-apple-macos12.0`）；`Contents/Resources/`：`AppIcon.icns`、`python/`（python-build-standalone 20261110 的 CPython 3.12.16 `install_only_stripped`，裁剪掉 include/share/libpython 动态库/tcl-tk/idlelib/tkinter/turtledemo/ensurepip/lib2to3/pydoc_data/venv/config-3.12-darwin/pip/`_tkinter.so` 与 bin 里的多余文件）、`app/`（只有 `app.py`、`ccr/`、`static/`（不含 `static/dev/`）、`assets/`）、`bin/tmux`（tmux 3.6a，静态链接 libevent 2.1.12 与 utf8proc 2.11.3，动态链接系统 ncurses，`-mmacosx-version-min=12.0`，`--sysconfdir=/etc`）、`licenses/`（本项目 LICENSE/THIRD_PARTY_NOTICES 与 Python、tmux、libevent、utf8proc 的许可证，`BUNDLED_COMPONENTS.txt` 记版本、URL、SHA256）。
- **Info.plist**：`CFBundleIdentifier=local.cc-remote-chat.bundled`（与 tools/make_app.sh 生成的 `local.cc-remote-chat` 分开：LaunchServices、UserDefaults、WebKit 存储、隐私授权都不混）、`CCRBundled=true`、`CCRDataDir=~/.cc-remote-chat-app`（不带空格）、`LSMinimumSystemVersion=12.0`、`LSArchitecturePriority=[arm64]`、版本号（`--version` > `git describe --tags` > 项目根目录 `VERSION` 文件）、`NS*FolderUsageDescription`（系统询问「文稿/桌面/下载」访问权限时显示的说明）。
- **原生壳（`CCRBundled=true`）**：python = `<Resources>/python/bin/python3`，app.py = `<Resources>/app/app.py`；后端 argv = `[python, -I, -B, app.py, --bundled, --data-dir <CCRDataDir 展开>]`（`-I`：不看 `PYTHON*` 环境变量与用户 site-packages；`-B`：不往 .app 里写 `__pycache__`，否则会破坏签名）。环境变量白名单与 §14.3 相同。
  - 放错位置不启动后端：bundle 路径含 `/AppTranslocation/`（Gatekeeper 隔离运行，路径每次都变）、在 `/Volumes/` 下（还在 dmg 里）、或所在卷只读（`statfs` 的 `MNT_RDONLY`）→ 只显示「请先把 CC Remote Chat 拖到『应用程序』文件夹，再从那里打开」页面。
  - `livePid` 比对**完整的** app.py 路径；`app.pid` 里是活着的 app.py 但路径不是本 .app 的（app 被挪过位置 / 换了新版本放在别处）→ 先 SIGTERM 旧后端、最多等 15 秒退出（释放实例锁），再启动新的；tmux 里的 claude 不受影响。
  - 错误页不提 `make_app.sh`，改为「重试 / 退出重开 / 把日志发给给你 app 的人」。
- **升级（新 .app 原地替换旧 .app）**：后端在关窗口、⌘Q 后仍常驻，替换后路径不变，原生壳的 `livePid` 仍认它是自己的、`stalePid` 不触发；壳照常运行新的 app.py，以前新 app.py 发现已有实例只会 SIGUSR1 后退出 → 用户连上的一直是旧版 Python 后端（磁盘上的 `static/` 已是新版，前后端混用），也没有界面能重启后端。现在在 **app.py 的「已有实例」分支**处理（不改原生壳）：
  - 构建标识：`tools/make_dmg.sh` 写 `<Resources>/app/BUILD`（一行：`版本 构建时间(UTC) app 目录的代码哈希前 16 位`，同版本重新打包也不同；在预编译与签名之前写，属于签名内容）。`app.py --bundled` 读它（`read_build_id`：可打印 ASCII、≤200 字，否则当没有），拿到实例锁后写进 `app.pid`：`{"build": "…", "pid": N}`（`pid` 字段不变，原生壳只读 `pid`）。**非内置模式不读 BUILD，`app.pid` 仍只有 `{"pid": N}`**；deploy.sh 不读 `app.pid`。
  - 已有实例、本该发 SIGUSR1（重新开窗）时：自己有标识且与 `app.pid` 里的不同（包括旧版根本没有标识，例如 2.9）→ SIGTERM 旧后台，每 0.2 秒尝试拿实例锁，最多 15 秒（`TAKEOVER_TIMEOUT`，与壳的 `stopStale` 相同；旧后台退出时先关 HTTP 端口、断开 agent，再删 `app.pid`、释放锁），拿到后照常启动成为新实例（`window_request` 仍在，`open_window` 照常写 `window_login_url`），日志记「已停止旧版本的后台（pid、构建）由本进程接管」。标识相同 / 自己没有标识（从源码运行 `--bundled`）→ 照旧 SIGUSR1。`--stop`（SIGTERM）与 `--jobid --no-browser`（SIGUSR2）不变。
  - 15 秒内没拿到锁 → stderr（launcher.log）「旧版本的后台（pid N）15 秒内没有退出；没有强行结束它（tmux 里的 claude 不受影响）。请稍后重试」，退出码 1 → 壳立即显示「后端启动失败（app.py 退出码 1）」错误页（有「重试」）。绝不 SIGKILL。
  - tmux 里的 claude 不受影响（与 deploy.sh 重启后台同理：keeper 保活，新后台重新附着 `sessions.json` 里的会话）。原生壳：spawn 的 app.py 就是新后台，`window_login_url` 在 `app.pid` 更新之后才写，`connect` 成功时 `livePid` 读到的就是新 pid（路径相同，通过 argv 校验）→ `knownPid` = 新 pid，`checkPid` 不会再触发多余的重连；若窗口原本开着（旧页面），3 秒轮询看到 pid 变化也会自动重取登录链接、加载新版页面。
  - 测试（`tests/test_bundled.py`）：BUILD 读取与校验、`app.pid` 只在给了标识时带 `build`；进程内（假的旧实例拿住锁）：旧后台不退出 → 退出码 1、只发过一次 SIGTERM、旧进程仍活着；标识相同 / 自己没有标识 / 非内置模式 → SIGUSR1；`--stop`、`--jobid --no-browser` 不变；端到端（fake、临时数据目录与 TMUX_TMPDIR、`--port 0`）：无标识的旧实例 → 新构建接管（旧进程退出码 0、新 `app.pid` 带标识、拿到登录链接）→ 同一构建再运行只 SIGUSR1（同端口、新登录码）→ 另一构建再接管；非内置模式即使有 BUILD 也只 SIGUSR1、`app.pid` 只有 pid。
- **后端（`app.py --bundled`）**：运行时配置（不写盘）`local_tmux=<app.py 所在目录>/../bin/tmux`、`tmux_label=ccr-app`；没有 `--data-dir` 时默认 `~/.cc-remote-chat-app`。`public_config` 额外给前端 `tmux_label`（界面上"本机 tmux（-L …）"的说明据此显示；平时没有这个键）。
- **agent_link**：本机 agent argv 追加 `--tmux=<路径> --tmux-label=ccr-app`（只在运行时配置给了这两项时；路径允许空格，`_TMUX_PATH_RE` 放开空格，进 keeper 脚本前一律 `shlex.quote`）；本机 keeper 与 fake 的本机 keeper 用同一标签；fake 的 `CCR_FAKE_TMUX` 优先用 `local_tmux`。后端以 `-B` 运行（`sys.flags.dont_write_bytecode`）时，agent、fake_tui、历史脚本等 Python 子进程也加 `-B`。
- **node_agent `--local`**：`--tmux=` 指定的 tmux 只用它（不可执行就报错，不退回 PATH / Homebrew）；`--tmux-label=` 换掉 `-L ccr`；取值不合法直接退出（宁可起不来也不退回 `-L ccr`）。远端（`python3 -I -u -c <BOOT> <b64>`，执行时 argv 只有 `-c`）不受影响。
- **terminfo**：macOS 14 起系统才有 `/usr/share/terminfo/74/tmux-256color`。本机 agent 的 `start` 在该文件不存在时命令前加 `set-option -g default-terminal screen-256color ;`（macOS 12/13）；文件存在时（14+）命令与以前完全相同。所有本机会话都做这个判断（不只内置模式）：它只在缺文件时生效，14+ 上行为不变，用 Homebrew tmux 从源码运行的用户在 12/13 上也受益。不打包 terminfo、不设 `TERMINFO_DIRS`。
- **找不到 claude**：本机会话退出码 127（登录 shell 里没有 `claude`）时，时间线提示改为「找不到 claude 命令：请先安装 Claude Code，并确认在『终端』里能运行 claude」（`static/exitnotice.js`）；服务器会话与其它退出码文字不变。
- **`tools/make_dmg.sh`**：下载件固定版本 + URL + SHA256，缓存在 `build/dmg-cache/`（gitignore）；整个组装在 `mktemp -d /tmp/ccr-dmg.XXXXXX` 里进行（swift 源码也先拷进去再编译），PATH 只有系统目录、`PKG_CONFIG_LIBDIR` 指向自建依赖（不让 Homebrew 混进来）；`compileall --invalidation-mode unchecked-hash -s <Resources> -p /` 预编译标准库与 `app/`（pyc 里没有构建路径，运行时不检查 mtime、也不会回写）；`chmod`、`xattr -cr`；逐个 `codesign -f -s - --timestamp=none` 所有内部 Mach-O，最后签外层 app（不用 `--deep` 签名），`codesign --verify --deep --strict` 校验；暂存目录放 app、`Applications -> /Applications`、`先读我.txt`，`hdiutil create -fs HFS+ -format UDZO -imagekey zlib-level=9` 输出 `dist/CC Remote Chat <版本>.dmg`。不用 Finder/AppleScript 布置 dmg 窗口，不弹任何 GUI、不用 `open`。
- **数据与进程**：数据目录 `~/.cc-remote-chat-app`、tmux `-L ccr-app`，与从源码运行的实例（`~/.cc-remote-chat`、`-L ccr`）互不干扰；关掉窗口后后端与 claude 继续在后台运行，下次打开自动接上（§14.4）。claude 由 .app 自带的 tmux 启动，系统的「文稿/桌面」等隐私询问会以「CC Remote Chat」的名义弹出。
- **验证（不开 GUI）**：`hdiutil attach -nobrowse -readonly -noautoopen` 后 `codesign --verify --deep --strict`；把 app 拷到带空格的临时路径，`env -i` 下直接运行 bundle 里的 `python3 -I -B app.py --bundled --fake …`，headless Chrome 建会话收发消息；再用 `sandbox-exec` 禁止读 `/opt/homebrew`、`/usr/local`、`/Library/Frameworks/Python.framework`、`/Library/Developer` 重跑；运行前后 bundle 内文件不变；`otool -l` 看所有 Mach-O 的 minos ≤ 12.0、arm64，`otool -L` 只依赖 `/usr/lib` 与 `/System`；对解开的所有文件（二进制用 `strings`）做隐私扫描。


### 14.11 dmg 版自动更新（`ccr/updater.py`、`static/update.js`、`tools/release_key.sh`、`tools/release.sh`）
用户需求（2026-11-24）：dmg 版提示有新版本、用户点「立即更新」后一键更新（不静默）。发布在 GitHub 公开仓库的 Release 上。**只在内置模式、且 .app 里有 `Resources/app/UPDATE.json` 时启用**；从源码运行（私有版、make_app.sh 的 app）不创建更新器：没有 `/api/update*`、bootstrap 没有 `update` 键、SSE 不推 `event: update`，argv、app.pid、`--help` 与以前相同（`--update-test` 是 `argparse.SUPPRESS` 的测试钩子）。
- **发布签名**：`tools/release_key.sh init` 生成自签名代码签名证书（`/usr/bin/openssl`，RSA 3072，CN「CC Remote Chat Release」，codeSigning EKU，10 年）放在 `~/.cc-remote-chat-release/`（0700）：单独的 `release.keychain-db`（`security create-keychain -p`，**不加入搜索列表、不碰登录钥匙串**；`import -T /usr/bin/codesign` + `set-key-partition-list -S apple-tool:,apple:,codesign: -k`，codesign 用它不弹授权框）、`keychain-password`（0600）、`release-key.p12`（同一密码加密的备份）、`cert.pem`、`fingerprints.txt`；已存在就拒绝（绝不覆盖）；前后核对 `security list-keychains -d user` / `default-keychain` 不变；最后在 /tmp 的小 bundle 上自检签名 + 钉死要求。好处：更新来源可验证；指定要求稳定（`identifier … and certificate leaf = H"…"`），「文稿 / 桌面」等隐私授权在更新后保留。Gatekeeper 照旧（没有公证）：第一次仍要「仍要打开」。
- **`make_dmg.sh --release-key <目录> [--update-repo owner/name]`**：用 `codesign -s <证书 SHA-1> --keychain <钥匙串>` 逐个签内部 Mach-O、最后签外层（签名前 `security unlock-keychain -p`，签完 `lock-keychain`）；`--update-repo` 把 `{"cert_sha1", "cert_sha256", "repo"}` 写进 `Resources/app/UPDATE.json`（与 BUILD 一起在预编译与签名之前写）；签完再用 `codesign --verify --deep --strict -R "=identifier \"local.cc-remote-chat.bundled\" and certificate leaf = H\"<sha1>\""` 校验。`--update-repo` 必须同时给 `--release-key`；都不给 = ad-hoc + 自动更新关闭（别人自己从开源版打包）。
- **检查**（`Updater._loop`）：后端启动 30 秒后一次、之后每 24 小时一次；设置里「自动检查更新」（默认开，存 `<数据目录>/updates/state.json`，不进 config.json）+「立即检查」（不看开关）。GET `https://github.com/<repo>/releases/latest/download/update.json`（不用 API）。`urllib` + 显式 SSL 上下文（`/etc/ssl/cert.pem`、校验主机名、TLS ≥ 1.2、不走代理环境变量、不带 Cookie）；起始地址与每一跳重定向都必须是 https 且主机在白名单（github.com、objects / release-assets / github-releases.githubusercontent.com）；清单 ≤ 64KB、超时 30 秒；UA `CC-Remote-Chat/<版本>`，不带任何用户信息。404（仓库还没有 Release）→ 结果 `none`，不提示、不算错误（2026-11-24 对真实仓库实测：github.com 直接 404，无重定向）。
- **清单**：`{version, build, dmg: {name, sha256, size}, notes, min_macos}`，严格校验（版本 `^\d+(\.\d+){0,3}(-后缀)?$`、name `^[A-Za-z0-9][A-Za-z0-9._-]*\.dmg$`（GitHub 会把资源名里的空格换成点，所以不带空格）、sha256 小写 64 位、0 < size ≤ 512MB、notes ≤ 8000 字）；dmg 地址 = `https://github.com/<repo>/releases/download/v<version>/<name>`（不信任清单里的任何 URL）；版本的数字部分严格大于当前（`BUILD` 第一段）才算新版；`min_macos` 高于本机 → `unsupported`，不提示。
- **界面**（`static/update.js`，只有 bootstrap 带 `update` 时才挂）：主区域最上方、会话头之上的一条提示。新版本可用：「新版本 X 可用 · 更新说明（展开纯文本 + 在 GitHub 上查看）· [立即更新] [稍后]」（稍后 = 24 小时内不再提示同一版本）；等待：「等所有会话空闲后自动开始更新到 X（还在忙：…）[取消]」；下载 %（进度条）→ 校验 → 安装 → 「安装完成，即将重新打开窗口…」；失败：原因 + [重试] [打开下载页] [关闭]；无法自动替换：原因 + [打开已下载的安装包] [重试] [打开下载页] [关闭]；新版本第一次启动：「已更新到 X」[知道了]（确认前一直显示）。所有请求只在用户点击时发出；「打开下载页」「在 GitHub 上查看」是 `target=_blank` 链接（原生壳交给默认浏览器）。状态经 `event: update` 实时推送。设置弹窗多一节「更新」。回放自测页 §14c 覆盖各状态、点击才请求、浅色 / 深色对比度。
- **网络**（2.14 起；用户要求：不绕过系统代理、不直连、只走 GitHub 地址）：跟随 macOS 系统代理（`_scproxy`，python-build-standalone 内置；不看环境变量）。设了 HTTPS / HTTP 代理 → 每个请求（含每一跳重定向）都经该代理的 CONNECT 隧道，不做 proxy_bypass、代理连不上就报错、**不回退直连**；只有 PAC / 自动发现 / SOCKS（`scutil --proxy` 只读判断）→ 不发任何请求，状态里写明「暂不支持，未连接 GitHub」；完全没设代理 → 直接访问（与浏览器一致）。白名单（github.com、release-assets / objects / github-releases.githubusercontent.com）、TLS 校验、大小上限、sha256、签名钉死都不变。错误「无法连接 <主机>：<原因>（经系统代理 <主机:端口> / 未设置系统代理）」；日志只写主机名（下载 URL 带临时签名，不进日志与状态）。状态多 `network`、`hosts`、`available.snoozed_until`。2.12 / 2.13 强制直连、忽略系统代理：需要代理才能上 GitHub 的网络里它们检查不到新版，只能手动装一次 2.14。
- **设置「更新」一节**（2.14 起）：有新版本时**始终**显示「发现新版本 X」+ 立即更新 + 更新说明 + 打开下载页（与提示条共用 `UpdateBox`，进度 / 等待空闲 / 失败 / 手动安装同步）；显示「已暂时隐藏提醒（… 后再提醒）」、会访问的域名、网络方式（经系统代理 … / 未设置系统代理 / PAC·SOCKS 暂不支持）。提示条「稍后」改为「24 小时后再提醒」（按版本记，新版本不受影响）；**用户点「立即检查」时清除**，自动检查不清除（2.12 / 2.13 的「立即检查」不清除，所以设置里只看到「发现新版本」却没有安装按钮——用户实测问题）。
- **安装**（后台线程，用户点击后）：
  1. 会话忙（`busy_titles`：回复中 / 等审批或信任目录 / 启动中 / 有子代理在干活）→ `waiting`，每 2 秒看一次，可取消；
  2. 下载到 `<数据目录>/updates/<版本>/<name>`（目录 0700；`.part` → 校验 size + sha256 → `os.replace`；已下载且校验通过的直接用）；
  3. `hdiutil attach -nobrowse -readonly -noautoopen -mountpoint /tmp/ccr-upd-mnt.*` → 顶层唯一的 `.app` → `verify_app`：`CFBundleIdentifier=local.cc-remote-chat.bundled`、`CCRBundled=true`、`CCRVersion` 等于清单版本且大于当前、`Resources/app/BUILD` 等于清单 build、`codesign --verify --deep --strict -R "=<钉死要求>"`（证书 SHA-1 来自**当前**运行的 app 的 UPDATE.json）、`codesign -d --extract-certificates` 取叶证书比对 SHA-256 → `ditto` 到当前 .app 同目录的 `.CC Remote Chat.app.new-<版本>`（同一卷）→ 对副本再校验一次 → detach；
  4. 换装（`swap_bundles`）：rename 当前 .app → `.CC Remote Chat.app.old-<当前版本>`，rename 新 .app → 原名；第二步失败把旧的挪回来。EPERM / EACCES / EROFS（非管理员、macOS 13+「App 管理」拦截）或 ditto 没有写权限 → 删掉临时副本、当前 .app 原样保留，进入 `manual`：提示到「系统设置 → 隐私与安全性 → App 管理」允许后重试，或「打开已下载的安装包」（用户点击时 `open <dmg>`，由用户拖进「应用程序」）；
  5. 记 `state.json` 的 `installed = {version, from, old_bundle, at, acked:false}` → `relaunching`：找本 bundle 的原生壳（`proc_listallpids` + `proc_pidpath`，可执行路径必须正好是 `<bundle>/Contents/MacOS/<CFBundleExecutable>`；`window_request` 的内容（壳写的是它自己的 pid，app.py 现在读出来交给更新器）与 `getppid()` 只是优先看，同样要核对路径；换装**之前**找，因为换装后壳的路径变成隐藏旧名）→ SIGTERM → 最多等 5 秒退出（僵尸进程算已退出）→ `/usr/bin/open <bundle>`（启动器可注入，测试里只记录）。没有退出 / open 失败 → `failed`「新版本已安装…请退出后重新打开」。新壳 → 新 app.py → §14.10「升级」逻辑 SIGTERM 本进程（旧后台）并接管；tmux 里的 claude 不受影响。60 秒后还没被接管 → `failed`「请从『应用程序』重新打开」。不改原生壳（Swift）。
  6. 新版本启动（`_after_update`）：`installed.version == 当前` → `just_updated`；删掉 `old_bundle`（必须与当前 bundle 同目录、名字以 `.<bundle 名>.old-` 开头、是目录不是软链接）与 `updates/<版本>/` 下载件。
- **发布**（`tools/release.sh <prev> <new> --version X.Y`，私有，export-ignore）：export.sh 导出 → 导出目录 `tools/test.sh` → 发布密钥 + `--update-repo <发布仓库>` 打 dmg → `dist/release-X.Y/{CC-Remote-Chat-X.Y.dmg, update.json, notes.md}`（挂载核对 Info.plist / BUILD / UPDATE.json、codesign 钉死要求、`validate_manifest`）→ dmg 内容隐私扫描（只打印命中数）→ **只打印** `git push` / `gh release create` 命令。Release 不能是 draft / prerelease（`releases/latest` 不包含它们）。
- **测试**（`tests/test_updater.py`）：版本比较、清单校验、UPDATE.json、`create` 的关闭条件（没有 UPDATE.json / BUILD、`--fake` 没给测试源）；本机 https（openssl 临时证书）：可用 / 404 安静 / 不是新版 / 坏 JSON / 超大 / 500 / 重定向到 http 或白名单外主机 / 不信任的 TLS / 关闭开关后不发请求 / 打开开关立即检查；安装（测试证书由 release_key.sh 在临时目录生成，前后核对钥匙串搜索列表）：sha256 不符、ad-hoc 与另一张测试证书签的 app 被拒、Info.plist 版本不符、正确证书 → 换装（「Apps With Space」路径）+ 假壳（Contents/MacOS 上重新签名的 sleep）被 SIGTERM + 启动器收到 bundle 路径 + 新版本启动后「已更新」与清理、目录不可写 → manual + open_dmg 只交给启动器、rename EPERM → 回滚 manual、第二步 rename 失败回滚、会话忙时等待 / 取消 / 空闲后自动继续、window_request 里的 pid 不是本 bundle 的壳时不发信号；服务器：没有 updater 时 404 / bootstrap 无 update，有时各路由；端到端：真实 app.py（`--bundled --fake --update-test`），A 起后台建 fake 会话 → API 检查、安装 → 壳被 SIGTERM、启动器收到路径 → 按壳的方式运行新 app.py → 接管、会话还在能收发、tmux pane 不变、「已更新」、旧 .app 已删。
- **未在真机验证**（需要有 GUI 的 Mac）：「App 管理」权限是否拦截 ad-hoc 以外的自签名 app 改自己的 bundle、系统弹窗的样子；SIGTERM 原生壳后 `open` 新版的体验（窗口闪一下、程序坞图标）；自签名证书下「文稿 / 桌面」授权更新后是否保留。

### 14.12 原生应用：系统通知（UNUserNotificationCenter，2026-11-28；页面侧见 §12.1）
- **handler**：`AppController.sysNotifier`（`SysNotifier`，`WKScriptMessageHandlerWithReply`）以 `ccrNotify` 注册在**页面世界**（`.page`，页面脚本要能调用；§14.4 的 `ccrNative` 仍只在隔离世界）。每条消息都校验：主框架、`pageState == .app`、`isAppOrigin(frameInfo.securityOrigin)`（http://127.0.0.1:<当前端口>）、body 是不超过 8 个键的字典；预览 iframe（子框架）、错误页、别的 origin 一律 `replyHandler(nil, "rejected")`。`post` 的字段由 `ccrParseNotify` 校验：sid 与 `SID_RE` 相同、kind 只能 done / attention、title / body 是不超过 2000 个 UTF-16 单元的字符串（再清掉控制字符 / 换行 / U+2028/2029、合并空白，截到 120 / 160 字）、current 只能是布尔。每分钟最多 30 条。
- **开关与授权**：UserDefaults `CCRSysNotify`（默认 false）。启动时（`applicationDidFinishLaunching` → `sysNotifier.setUp`）只在开关打开过时设 `UNUserNotificationCenter.delegate`（为了点通知能打开会话）——**不请求授权、不弹任何框**。用户在设置里打开开关（`op=enable on=true`）：授权状态 `notDetermined` → 这时才 `requestAuthorization(options: [.alert])`（系统弹「是否允许通知」），结果写日志；`denied` → 保持关闭（页面提示去「系统设置 → 通知」）；已授权 → 打开。不是正常安装的 .app（没有 bundle id / 不在 `.app` 里）时 `UNUserNotificationCenter.current()` 会抛异常，所以先判断 `SysNotifier.supported`，不满足就回报 `available:false`。
- **发通知**：`UNMutableNotificationContent`（title、body、`threadIdentifier = sid`、`userInfo = {sid, kind}`，**不设 sound**），identifier `ccr.<sid>`（同一会话新的替换旧的），`trigger: nil`。`current == true` 且窗口在前台（`NSApp.isActive && window.isKeyWindow && isVisible && !isMiniaturized && occlusionState.contains(.visible)`）→ 不发（`reason: foreground`）。delegate 的 `willPresent` 返回 `[.banner, .list]`（应用在前台时也显示：页面已判断过不是当前会话才会发）。日志只记开关、授权结果与失败原因，不记通知内容。
- **点通知**（`didReceive`，默认动作）：`userInfo.sid` 校验后回到主线程 → `showWindow()` → 显示本应用页面且没在加载时 `evaluateJavaScript(ccrOpenSessionScript(sid))`：脚本由 `JSONSerialization` 生成、派发可取消的 `ccr-native-open-session` 事件并返回"页面是否接手"（监听者 `preventDefault`）；页面没接手 / 正在加载 → 记到 `pendingOpen`（60 秒内有效），页面下次 `op=status` 时取走。应用没在运行时点通知会启动应用，delegate 在启动时已设好（开关打开过），同样走 `pendingOpen`。
- `op=clear`：`removeDeliveredNotifications(withIdentifiers: ["ccr.<sid>"])`（用户打开会话时；只在开关打开着时调用）。
- **懒接入通知中心与程序坞角标**（2026-12-01，原因见 §12.1「程序坞角标与通知授权」）：UserDefaults `CCRNotifyTouched` 记「本 app 已经因为用户操作接入过通知中心」（`touched = enabled || CCRNotifyTouched`）。`op=enable on=true` 与 `op=badge` 先把它置 true，再调用 UN API；`op=status` 在 `touched == false` 时**不调用任何 UN API**，直接回 `{available:true, enabled:false, auth:"unknown", badge:"unknown"}`，已接入时照旧 `getNotificationSettings`（`badge` = `badgeSetting`：enabled / disabled / notSupported）。所以全新安装、从没点过开关 / 按钮的 app 不接入通知中心，角标直接能用。`setUp` 设 delegate 的条件不变（只看开关），启动时不请求授权、不弹框、不打开任何东西。已经被以前的版本接入过、但键不存在的机器（auth = notDetermined）页面显示 unknown + 按钮，用户点按钮走下面的 notDetermined 分支。
- **授权**：唯一的 `requestAuthorization` 在 `requestAuth(why:)` 里，申请 `[.alert, .badge]`，只由 `enable`（开关）和 `badge`（按钮）调用；结果写日志，并强制重刷角标。
- **`op=badge`**（只由用户点按钮触发，每一步写 NativeLog）：`notDetermined` → `requestAuth`（系统弹授权框），**不**把 `enabled`（横幅开关）设成 true——只授权、不发横幅；authorized / provisional 但 `badgeSetting != .enabled` → 先 `requestAuth`（已决定过的不弹框，只为让系统设置里出现「标记应用程序图标」开关），再打开系统设置里本 app 的通知页；已经 enabled → 只强制重刷；`denied` → 直接打开系统设置的通知页。打开系统设置：`NSWorkspace.shared.open(x-apple.systempreferences:com.apple.Notifications-Settings.extension?id=<bundle id>)`，打不开时退回 `x-apple.systempreferences:com.apple.preference.notifications`（macOS 12 的「系统偏好设置」先试后者）。回包与 `op=status` 相同。
- **强制重刷角标**：`AppController.applyBadge(force:)`（`updateTitle` 也走它，平时只在值变了才设）。AppKit 在客户端缓存 `badgeLabel`、值没变就不通知 Dock，所以 force 时先设 `nil` 再设回目标值；目标为 nil 时不折腾。时机：授权结果回来以后（enable / badge 都算）、`op=badge` 发现角标已允许时、`applicationDidBecomeActive`（用户可能刚从系统设置切回来；也顺带补救 Dock 重启后角标丢失）。
- 编译：`import UserNotifications` 由 swiftc 自动链接（`otool -L` 可见 `UserNotifications.framework`），`tools/make_app.sh` / `tools/make_dmg.sh` 的编译命令不用改；`-swift-version 5` 下零警告（正式版与 `-D CCR_SELFTEST` 自测版都编过）。`tests/test_sysnotify.py` 抽出 `// BEGIN ccr-notify-script` … `// END` 一段单独编译，用 JavaScriptCore 核对校验规则与事件脚本，并检查源码规则（`requestAuthorization` 只出现一次、在 `requestAuth` 里且申请 `[.alert, .badge]`、只由 `enable` / `badge` 调用；`status` 没接入时不碰 UN；`badge` 不动 `enabled`；没有 `.sound`、handler 的来源校验；`applyBadge` 先 nil 再设回、激活时强制重刷）。**不启动 GUI、不发通知**。
- 待真机确认（原生窗口里）：第一次打开开关时的系统授权框与横幅外观；点横幅回到窗口并打开会话；应用退出后点通知中心里的旧通知能启动应用并打开会话；dmg 内置模式（`local.cc-remote-chat.bundled`，自签名证书签名）下能否授权——UNUserNotificationCenter 要求应用有稳定的签名身份，ad-hoc（tools/make_app.sh）每次重新生成 .app 签名都会变，系统可能把它当成新应用、需要重新允许（与 §14.9 的隐私权限相同）。


## 15. 侧栏：会话标题、手动排序、"在干活"（v2.6）

- **标题**（`ccr/titles.py`）：与 CLI `/resume` 列表一致——`custom-title`（CLI 里 `/rename`）> `ai-title` > `summary` > 首条真正的用户输入（去掉 CLI 注入的标签）> 首条斜杠命令。node agent 额外转发这三种很小的条目（`TRANSCRIPT_TYPES`），前端渲染忽略它们。meta：`cli_title`、`title_user`（用户在本应用里起过名字 = True；清空改名 = False，回到 CLI 标题；旧记录 None = 待判断：目录名/"续接 xxxxxxxx" 视为自动，或等 transcript 到达后标题是 CLI 标题的前缀也视为自动）、`display_title`（前端显示用）。新建时填了标题 = 用户起的名字；从历史续接不再预填标题。
- **/rename 后的画面**：输入框上边线右侧嵌着会话名（`──── 名字 ─`），`tui_parse._RULE_RE` 与 node agent 的 `G_RULE_RE` 都允许这种上边线（否则整屏被当成未知对话框 = waiting）。会话有名字（`/rename` 或 CLI 2.1.332 自动起的名字）时，对话框（真机实测提问框）**下面**也多一条 `──── 名字 ─` 下边框、后面什么都没有：`_find_dialog_start` 跳过这种"屏幕最底下、后面没有内容"的横线（以前把它当成对话框起点 → 区域为空 → generic、没有选项，卡片点不了、自由输入 400），`_parse_dialog` 去掉区域末尾的这条下边框（提示行照常识别）。fixture：`fixtures/cli_2_1_332/ask_named_session.txt`（2026-11-30）。
- **手动排序**：meta.`order`（小的在上，持久化到 sessions.json）；没排过的（None）按创建时间、新的在最上并排在所有排过的前面。`POST /api/sessions/order {"sids": [从上到下]}` 把列出的会话依次设为 0,1,2…。前端：拖动、右键菜单（移到最上/最下）、悬停"移到最下"按钮、Alt+↑/↓（按项目分组后都只在所在项目 / 聊天区内，见 §15.2）。
- **会话删除与事件**（用户报告：删除的会话仍显示在侧栏）：新建会话的第一条 meta 带 `added:true`；删除后后端推一条 `app/removed`（不进缓冲）、标记 `s.removed`，之后该 sid 的任何发布都丢弃，同时取消它的定时器并尽力 `watch on=False`。前端只凭 bootstrap、新建接口的返回、`added` 的 meta 创建会话，其它未知 sid 的事件一律丢弃（以前 `applyEnvelope` 对任何信封 `ensureSession`，迟到的 exited meta / 子代理 / 屏幕事件会把已删会话「复活」）；`forgetSession` 记住本页删除过的 sid，永不复活；收到 `removed` 立即移除（含暂存中的）。前后端全部按 sid 路由，不按标题、cwd 或 claude_session_id 合并。顺带修复 `_events_since_locked`：screen / subagent 事件不进全局缓冲导致 gseq 不连续，以前按「gseq − 首条 gseq」当下标取事件会在重连回放时漏掉 transcript 与 meta，改为从尾部往前找。测试 `tests/test_session_remove.py`；回放页第 14f 节。
- **在干活**：meta.`working` = 主会话 busy，或主会话 idle 但 `subagents.running > 0`（子代理状态见 ccr/subagents.py：meta.json 的 `finished` + task-notification）。侧栏/会话头显示"子代理运行中"。提示音状态机看到的也是这个"有效状态"：子代理全部结束才算 busy→idle、才响"完成"（本机若 CLI 自己的 Stop hook 已 afplay 仍按原规则跳过）。

### 15.1 新回复（完成但未看）与等待审批（v2.7，参考 T3 Code 的 unseen completion）
用户需求：多个会话时分清"哪个会话刚完成、还没看"和"早就闲着"。
- **判定在后端**（`ccr/session.py`）：`_Session.done_at`（最近一次确认完成的后端 `time.time()`）、`seen_at`（已看水位）；meta 输出 `done_at`、`seen_at`、`unread = done_at is not None and done_at > (seen_at or 0)`。完成 = 提示音的同一个判定（§12「完成回调」→ `SessionManager._on_notify_event` → `done_at = now`（保证单调递增）→ `_emit_meta`，cmp 变化即落盘）。所以"响一声"与"变红"一一对应；声音被关掉、被 1.5s 间隔合并、本机由 CLI 的 Stop hook 去响时照样变红。对话框（attention）**不**设 `done_at`；子代理全部结束才算完成；用户中断（`suppress_done`）、关闭 / 重启（`mute`）、启动 / 重新附着的基线（`reset`）都不变红——全部继承提示音状态机。前端**绝不**自己根据状态跃迁判断完成（meta 会随 `/events` 回放）。
- **持久化**：`done_at` / `seen_at` 存在 sessions.json 的 meta 里；`_restore` 只接受 `1e9 < v < 1e11` 的数字（排除 bool / NaN / inf），没有 `done_at` 时 `seen_at` 丢弃。部署 / 重启 app 后状态还在；原生窗口与浏览器经 SSE 的 meta 天然同步。
- **app 停止期间完成的回复**：持久化时 `state == "busy"`（或记录里 `done_pending: true`）的存活会话恢复后 `done_pending = True`；重新附着后，有效状态（含子代理）为 idle、transcript 已从头收到（`tx_loaded` 非空）、且稳定 `resume_done_delay`（3s）→ 只设 `done_at`、不响。期间又忙起来就等它真正结束；退出 / 出错放弃；用户中断、发消息、回答对话框、关闭 / 重启都会取消。
- **清除**（只认用户操作）：`POST /api/sessions/<sid>/seen {"done_at": <客户端看到的 done_at>}` → `seen_at = max(seen_at, min(done_at, 服务器 done_at))`，只能往前推；用客户端看到的值而不是"现在"，客户端还没渲染出来的新一次完成不会被一起盖掉。`done_at` 必须是数字（否则 400）。`POST /unseen`（右键「标为未读」）→ `seen_at = done_at - 0.001`；从没完成过 → 400。`send_message`、`choose`、`cancel_dialog`、`interrupt`、终端面板 Esc / Ctrl+C 顺手把 `seen_at` 推到当前 `done_at`。
- **前端**（`static/sessrow.js` 纯函数，app.js 与回放自测共用）：状态优先级 作业已结束 / 错误 / 已退出 / 连接断开 / 启动中 > 待信任目录 / 待处理 > 运行中 / 子代理运行中 > **新回复**（只在本该显示「空闲」时）> 空闲。侧栏行 class：`unread`（浅红底 `--unread-bg*`、实心红点带 3px `--err-soft` 光圈且不闪、标签「新回复」红色加粗、标题 700）、`attn`（待处理 / 待信任目录整行浅琥珀 `--attn-bg*`，实时状态，对话框消失即恢复，与已读无关）。选中行不被选中灰底盖掉：更深一档的同色底 + `inset 3px` 左侧色条。错误行没有底色（只有无光圈的红点 / 红字）。这两种行的第二行文字用 `--text-2`（浅色下 `--text-3` 在选中档的浅红底上只有约 4.3:1）。
- **一律变红、点一下才清除**：即使正打开着这个会话、窗口在前台，完成时照样变红。清除 = 点侧栏那一行（含已选中的那一行；键盘 Enter 同）、在当前会话的时间线或输入框上 `pointerdown`（拖滚动条不算）、或上面的后端动作。窗口重新获得焦点、滚动、启动时自动选中上次的会话、删除后自动切换都**不**清除。乐观更新：本地记 `localSeen = done_at` 立即重画（迟到的旧 meta 不会让行重新变红），以服务器回推的 meta 为准；失败回滚并 toast。右键菜单：未读 →「标为已读」；有过完成、当前已读 →「标为未读」；没完成过不显示。
- **窗口标题 / 程序坞角标**：有要你看 / 要你处理的会话时 `document.title = "(n) CC Remote Chat"`，否则 `CC Remote Chat`。n（`sessrow.js badgeCount` / `needsYou`）= 侧栏显示「新回复」的行 + 显示「待处理 / 待信任目录」的行，一个会话最多算 1（2026-11-30 用户需求：待处理也算进「几条信息未处理」）；`/model`、`/effort` 面板（本程序或用户自己打开的，侧栏仍显示「待处理」）不算，与提示音的 `PANEL_KINDS` 同一口径（对话框种类看屏幕帧，没有帧时看 meta.`dialog_kind`），面板压住的新回复照样算 1；连接断开 / 已退出 / 运行中等不算。在 meta 合并的回调与屏幕帧回调（`onScreen`，待处理看屏幕帧里的对话框）里**直接**更新（不放进 rAF：窗口在后台时 rAF 不执行），bootstrap、断线重连、删除会话后也各算一次。原生壳 `updateTitle()`（KVO `webView.title`）解析前缀 `(n) ` → `applyBadge` → `NSApp.dockTile.badgeLabel`（n > 0 才显示；接入过通知中心的 app 还要「系统设置 → 通知 → 标记应用程序图标」打开，见 §12.1 / §14.12）；窗口标题照常显示含 `(n)` 的页面标题。关窗只是 `orderOut`、页面与 SSE 还活着，角标照常更新。不需要 JS 桥。

### 15.2 项目与聊天（2026-11-28，`static/projects.js`）
用户需求：「我希望左边这一栏可以做成 project，就是每个文件夹路径算一个 project。」「project 中可以增加聊天，就是在 project 中增加。然后开启新聊天，就是不在 project 中显示。」
- **归属是显式的**：meta.`in_project`（后端 `_Session.in_project`，存在 sessions.json 的会话记录里，经 SSE meta 下发，重启 app / 多窗口 / 手机远程都一致）。新建时由入口决定：项目标题行的「+」、「项目」分区标题的「+」（新建项目）= true；侧栏顶部「新建聊天」（原「新建会话」）、从历史续接 = false。新建对话框有「侧栏 ☐ 放进项目」勾选框（默认值按入口；提示写明会进哪个项目），所以从历史续接也可以直接勾上放进项目。`POST /api/sessions` 带 `project: true`（老前端不带 = false），`POST /api/sessions/<sid>/project {"in": bool}` 改归属（§4.3）。**升级前的记录没有这个字段 = true**（按 cwd 归入项目，现有会话一打开就有分组）。重启 / 换 API / 换作业续接是同一个会话，归属不变。
- **项目 = 运行位置 + 规范化后的 cwd**，只由 in_project 的会话组成：本机（jobid=local）与服务器各自分组；服务器上同一路径、不同作业号 = 同一个项目（文件系统共享）。规范化：去掉首尾空白、重复的 `/` 与末尾的 `/`（根目录保留）；`~` 形式在知道那台机器的 home 时展开——claude 启动前 meta.cwd 是用户填的 `~/x`，启动后是 CLI 报告的绝对路径，前端看到同一个会话从 `~` 形式变成绝对路径就记下那台机器的 home（`localStorage["ccr.projHomes"]`，只在本页），之后还是 `~` 形式的会话（例如启动失败的）也能归到同一个项目。没有 cwd 的会话归入「未知目录」组。项目里一个会话都没有时项目消失（不单独存空项目）。
- **显示**：「会话」标签页 = 分区标题「项目 +」→ 各项目 →（有聊天时）分区标题「聊天 n +」→ 聊天（扁平列表）。项目在上、聊天在下（同 ChatGPT / Claude.ai 的 Projects 与最近聊天；项目是常驻的工作区，聊天是零散的）。项目标题行（参考 T3 Code 的 SidebarProjectFolderHeader，MIT）：28px 高（触屏 38px）、chevron（折叠转 -90°）+ 文件夹名（加粗、省略号；home 显示 `~`、根目录 `/`；同一运行位置下同名时多带一级目录，如 `a/src` / `b/src`）+ 「本机」（绿，笔记本图标）/「服务器」（蓝，机架图标）+ 会话数 + 聚合状态点（同会话行的 `.dot`：待处理 > 新回复 > 在干活 > 出错，优先级同 T3 的 resolveSidebarFolderDot）；tooltip = 完整路径 + 「位置 · n 个会话 · 各状态个数」；整行是一个 `<button aria-expanded aria-controls>`，aria-label 读出名称、位置、数量、状态。**折叠时**把组内最要紧的状态画在标题行上：有待处理 → 整行浅黄（`--attn-bg*`）、有新回复 → 浅红（`--unread-bg*`，名称更粗），与会话行同一套变量；当前会话在折叠的项目里 → 标题行是会话行的选中底色（再叠新回复 / 待处理时更深一档 + 左侧 3px 色条）。这些底色上位置标签改用 `--text-2`、数量用 `--text-2`（对比度，回放页第 14i 节量）。组内会话行左内边距 14px、上下 7px（`:where(.proj-body) .sess`，不加权重，手机端 mobile.css 的触屏尺寸照常生效），行里不再重复「本机」和目录名（标题行已有），服务器会话仍显示 `job N`（同一项目可能有不同作业）。聊天区的行照旧显示位置与目录名（home 显示 `~`）。
- **折叠 / 展开**：点击标题行（或 Enter / 空格）；状态存 `localStorage["ccr.projCollapsed"]`（按项目 key，最多 300 个）。新建会话（以及移入项目、从历史「切换过去」）时它所在的项目自动展开；cwd 从 `~` 变成绝对路径、换了组时再展开一次（最多 60 秒）。键盘：侧栏里 ↑/↓ 在看得见的会话行与项目标题之间移动焦点（折叠的项目里的会话自然跳过；本来就没有切换会话的快捷键，这里只移动焦点、不切换）；整个列表重建后焦点放回原来那一项。
- **「+」新建**：标题行悬停 / 键盘聚焦时出现（触屏常显，28px）→ 新建会话对话框，标题「在项目「名」中新建会话」，预填运行位置、目录（规范化后的绝对路径）、勾上「放进项目」；服务器项目的作业号 = 当前作业（侧栏的 jobid），没有设置时用组里最新会话的作业。
  **目录直接就是项目目录（2026-11-29，`static/projdir.js`）**：用户反馈「点击增加新会话的时候，那个地址默认直接就是对应项目的地址，不要让我再去选择」。
  排查（fake + 真实形态的数据：本机项目 `~/x` 与绝对路径两种形态、服务器项目绝对路径、两个作业号、当前作业另设）：运行位置 / 目录 / 作业号**本来就预填对了**，
  没有被「上次用的目录」覆盖；让人觉得「还要再选」的是对话框本身——与「新建项目」一模一样：可编辑的路径框 + 醒目的「选择文件夹… / 浏览…」按钮、
  焦点落在路径框里；另外项目自己的「+」平时隐藏（悬停才出现），一直看得见的是「项目」分区旁的「+」= 新建项目（目录需要选，按设计）。
  现在 `newSessionDialog` 的 `preset.fixed_dir`（只由项目标题行的「+」/ 右键「新建会话」传）：目录显示成只读的卡片「项目：<名字>（完整路径）」+「更改…」小链接
  （点了才回到普通的路径框与选择按钮）；焦点在「创建会话」按钮上，回车即可创建（服务器项目还没有作业号时焦点在作业号）。切到另一个运行位置 → 那台机器上没有这个项目，
  用那边的默认目录（本机 `~`、服务器 `default_cwd`）；切回来且目录没改 → 又显示成项目目录。模型 / 权限 / effort / API 仍按原来的记忆默认值；「新建聊天」「新建项目」入口不变。
- **顺序**（尽量不改后端：仍是全局的 meta.order 与 `POST /api/sessions/order`）：会话的全局顺序规则不变；项目的位置 = 组内排过序的会话里最靠前那个的位置；组内全是没排过序的（新项目）→ 排在所有项目最前面，多个时按项目「建立」时间（组里最早的会话）、新的在上。所以往已有项目里新建会话只出现在该项目的最上面，项目本身不挪位置（对协调方案「项目位置 = 组内最靠前会话的位置」的调整：否则每新建一个会话，它的项目就跳到最上面）。任何一次调整都把「各项目依次 + 聊天」压平成新的全局顺序再保存（显示不变，只是把之前没排过的也定下来）。
- **拖动**：会话只能在所在项目（或聊天区）内拖动；拖到别的项目 / 项目↔聊天区 → 不接受（dragover 不 preventDefault，浏览器显示禁止光标、不会 drop；目标组画虚线框 +「不同项目，不能放这里」/「不能放这里」）；拖到本组标题行 = 放到该项目最上面。项目标题行可以拖动（`draggable` 在标题行上，按在按钮里也能拖），整组移动：插入线画在目标项目整块的上 / 下边，按指针在目标整块的上半 / 下半决定前后；项目不能拖进聊天区。右键菜单：会话 =（标为已读 / 未读）、移到最上 / 最下（所在组内）、移出项目 / 移入项目「名」、删除；项目标题行 = 新建会话、折叠 / 展开、移到最上 / 最下；Alt+↑/↓ 在会话行上 = 组内上下移动、在项目标题行上 = 项目上下移动。改归属只走菜单（手机上长按会话行 = 菜单，mobile.js 原有挂钩）。
- 不变的：「历史会话」标签页、窗口标题未读数与程序坞角标（仍按全部会话算）、提示音、删除会话后自动切到侧栏最上面那个（按显示顺序）。
- 测试：`tests/test_projects.py`（node：规范化、分组、显示名、布局与顺序、拖动落地、跨组拒绝、聚合状态、折叠与 home 记忆）、`tests/test_titles_order.py::TestInProject`（新建默认、校验、移入移出、持久化、旧记录迁移、重启保持）、`tests/test_server.py::test_project_membership`、`tests/test_remote_access.py::test_sidebar_membership_allowed`；回放页第 14i 节（标题行 DOM、颜色与对比度、折叠、截断、「+」，浅色 / 深色）。
- 已知限制：手机 / 触屏上 HTML5 拖动不可用（与以前一样）：会话可长按菜单「移到最上 / 最下」，项目标题行目前没有触屏的排序入口（mobile.js 的长按只认会话行、且跳过按钮；要支持需在 mobile.js 的长按选择器里加上项目标题行）；折叠状态与学到的 home 只在本机这个浏览器 / 窗口的 localStorage 里，不跨设备；home 要看到过一次 `~` → 绝对路径的变化才知道，之前 `~` 形式的会话会单独成组（只在 claude 启动前的几秒，或启动失败的会话上出现）。

### 15.3 侧栏宽度可拖动（2026-11-29，`static/sidebarwidth.js`）
用户需求：「左侧的会话可以让我使用鼠标进行拉伸的，就是可以拉伸宽度，因为我看 codex 啥的都是可以这么做到的。」做法与右侧预览面板左缘的手柄（§10.4）相同。纯前端：不发请求、不按键、不碰剪贴板。
- **手柄**：`<aside id="sidebar">` 的最后一个子元素 `.sb-resize`（8px 宽、跨在侧栏右边框上、`z-index: 5`，不被主区域盖住）：`role="separator"`、`aria-orientation="vertical"`、`aria-controls="sidebar"`、`aria-valuemin / max / now / valuetext`（max 随窗口变）、`tabindex=0`；悬停与拖动中显示同一种 30% 强调色的高亮线（同 `.pv-resize`），键盘聚焦时中间再加一条 2px 实线；光标 `col-resize`。
- **拖动**：`pointerdown`（左键、主指针）取消默认（不选中文字、不抢焦点）并 `setPointerCapture`（拖出窗口再松开也能正常结束；万一拿不到 capture 就靠 window 上的监听，之后的移动 `buttons = 0` 也算松开）；拖动中 `<html>.sb-resizing`：整页 `user-select: none`、光标保持 `col-resize`、iframe（预览面板里的网页）不吃指针事件。宽度 = 按下时的宽度 + 指针位移，每帧最多写一次（rAF）。松开 / `pointercancel` / 失去 capture / 窗口失焦都结束拖动；真的移动过才保存（双击的前两下不写）。双击 = 恢复默认 288px 并删掉保存值。
- **键盘**（手柄聚焦时）：←/→ 每次 10px、Shift 50px，Home = 最小 220，End = 当前允许的最大；带 ⌘ / Ctrl / Alt 的不处理。每次都保存；已经到头时不改偏好。
- **宽度与夹紧**（纯函数 `maxWidth` / `clampWidth` / `parseStored` / `keyWidth`）：偏好存 `localStorage ccr.sbw`（整数，读时夹在 220–560，非法值 = 默认）；实际宽度 = 偏好按当前窗口夹紧到 `[220, max]`，`max = max(220, min(560, ⌊窗口宽 × 40%⌋, 窗口宽 − 停靠的预览面板宽 − 400))`（主区域至少留 400px）。窗口变窄、右侧预览面板打开或变宽（`ResizeObserver` 盯着 `.pv`，覆盖层 / 收起时不算占位）时自动收窄，变回来时恢复到偏好（偏好本身不变）；所以把预览面板拖宽时侧栏会先让到 220，再压主区域（预览面板自己的上限不变）。
- **CSS**：宽度写成 `<html>` 上的 `--sb-w`，style.css 只在 `@media (min-width: 821px)` 里用 `.sidebar { width: var(--sb-w, var(--side-w)) }`；≤ 820px 的抽屉宽度照旧（`--side-w`，手机上 mobile.css 的 `min(86vw, 340px)`），手柄 `display: none`。
- **首帧**：theme.js 末尾一段在样式表之前按保存值写好 `--sb-w`（同一套夹紧规则，这时还不知道预览面板），侧栏不会先按 288px 排一遍再变宽；app.js 启动后 `SidebarResizer` 再按预览面板收一次。其它标签页改了偏好（`storage` 事件）跟着变。
- **手机远程访问**：`REMOTE` 时 app.js 不创建手柄，theme.js 也不写 `--sb-w`（只认 127.0.0.1 / localhost）；`:root.remote .sb-resize` 再兜底隐藏。所以手机上侧栏仍是抽屉、平板横屏等宽屏远程访问也是固定 288px。
- **时间线 / 输入框**：改宽度时用与聊天宽度相同的 `keepReading` 包一层（WebKit 没有滚动锚定）：不贴底时阅读位置不动、贴底的继续贴底；输入框的镜像测量（autosize.js）由它自己的 ResizeObserver 跟着重测，小格子 / 会话内查找同理。
- **侧栏内容自适应**：顶部「CC Remote Chat」放进 `.brand-name`（`flex: 1 1 0`、省略号），右侧三个按钮永远在同一行；会话行第二行的每一项（`.sess-sub > *`）单行省略号截断（长目录名以前会按连字符折成多行），标题、项目名照旧省略号；作业号输入区、标签页、历史会话列表在 220px 时都不横向溢出。
- 测试：`tests/test_sidebarwidth.py`（node：最大宽度、夹紧、保存值解析、键盘步长；theme.js 首帧那段与 `clampWidth` 一致、只在本机写；CSS 只在宽窗口用 `--sb-w`）；回放页第 14o 节（同源 iframe 里放 index.html 的真实 `#app`，iframe 宽度就是窗口宽度：手柄与 aria、拖动 / 夹紧 / 双击、键盘、保存与「刷新」、窗口变窄、右侧停靠面板、抽屉与远程不启用、220 / 512 宽时内容不横向溢出、浅色 / 深色）；headless Chrome 端到端用 CDP 真实鼠标 / 键盘（拖出窗口、Tab 聚焦、刷新首帧、预览面板同时拖、阅读位置、手机远程模拟）。
- 已知限制：触屏（手机 / 平板远程）不能拖（本来就不启用）；偏好只存在这个窗口 / 浏览器的 localStorage 里，原生窗口与浏览器各自一份，不跨设备；预览面板自己的最大宽度仍按「窗口宽 − 380」算（与以前相同），所以面板拖到很宽时侧栏收到 220 后主区域还可能更窄。
### 15.4 项目里久未活动的会话自动归档（2026-11-29，`ccr/autoarchive.py`、`static/autoarchive.js`）
用户需求：「项目中，如果一个聊天已经存在了 30 天还在会话的项目中并且没有任何聊天，就自动归档到历史会话，不要出现在会话中。」
- **只看「项目」里的会话**（meta.in_project=true）；「聊天」区的不动。设置 = config.json 的 `auto_archive_days`（默认 30；0 = 关闭；其余只接受 7–365 的整数，`autoarchive.validate_days`），设置弹窗「自动归档」一节：开关 + 天数（关掉 = 保存 0，再打开恢复原来的天数）。
- **最近活动** = max(`created_at`, `chat_at`, `touched_at`)，两个新字段在 `_Session` 上、随 sessions.json 的会话记录（`"activity"`）持久化：
  - `chat_at`：transcript 主线（非 isSidechain）user / assistant / system 条目（以及转发的 attachment）里 `timestamp` 最晚的那个，只升不降（比现在晚一天以上的忽略）。用条目自己的时间，所以重新附着时整份重发也不会变新。
  - `touched_at`：最近一次用户操作 = 经 agent 的 `keys` / `paste` / `start`（`SessionManager._req` 里一行挂钩；按键本来就只来自用户操作），含发消息、回答对话框、重启 / 续接。
  - **不用 `last_activity`**：它在每次重新附着（部署、重启 app）时被 transcript 重发刷成「现在」，常驻的会话会永远不到期。升级前的记录没有 `activity`：`touched_at` 先取 `last_activity`（真实最近活动的上界），宁可晚归档。
- **此刻空闲才归档**（`autoarchive.blocker`，返回短码）：不在回复（state / status / 屏幕 busy）、没有对话框 / 待审批 / 信任框、没有运行中的子代理、claude 输入框里没有文字 / 图片 / 排队消息 / 补全列表、焦点不在子代理列表、没有进行中的操作（op running、操作锁被占、启动中、关闭中）。已退出 / 出错的会话直接移走。
- **归档 = `SessionManager.remove(sid, closer=…)`**：与「删除会话」同一条路（`app/removed`、`s.removed` 之后不再发布任何事件、停监视、迟到事件不复活，§15），只是关闭方式换成 `AutoArchiver._close`，**不发任何按键**（红线 §0.5）：
  在操作锁里先用缓存的状态、再现抓一帧（`capture`，只读）核对一遍，任一条不满足 → 抛 `Skip`（remove 只吞 OpError，会话保持原样）；claude 还在运行 → agent 的 `kill`（= `tmux kill-session`，等同用户关掉终端窗口；本机与服务器都经各自的 agent）→ `_mark_exited`（期间 `closing=True`，不会把「No conversation found」当成需要自动重启）→ `_maybe_stop_keeper`。
  连接断开：服务器会话同步查一次作业（squeue）——已结束 → 只在本地标为已退出后移走；作业还在 / 查不到、本机 agent 断开 → 这次跳过（远端可能还在跑），下次再看。
  `app/removed` 的 data 带 `archived: {batch, days}`（`_Session.archived`，归档进行中才有）。
- **时机**：后端线程，启动 `FIRST_DELAY`（5 分钟）后第一次，之后每 `INTERVAL`（1 小时）一次；不在启动瞬间动手（重新附着要先完成）。`app.py --archive-delays "first=…,interval=…"`（隐藏参数，自测用）。
- **日志**：每归档一个一行：标题、运行位置（服务器带作业号）、目录、最后活动时间、已多少天没有活动、claude 是仍在运行（已结束 tmux 会话、没有发任何按键）还是已退出、有没有对话记录；一批结束后一行汇总。
- **归档记录** `<数据目录>/archived.json`（0600，原子写，最多 500 条）：`{claude_session_id, target, jobid, cwd, title, last_active, archived_at, has_chat, sid}` 与最近一批 `last: {id, at, count, days}`。
  `GET /api/history` 的结果经 `AutoArchiver.merge_history`：在列表里的已归档条目标 `archived: true, archived_at`；不在列表里的（历史只取最近 N 条）按最后活动补在后面（`size: null`；确定没有对话记录的 `has_chat: false` 不补；之后又在侧栏里续接了的不标不补）。预览 / 续接走原有流程（`read_history` 按 id 读，不受 N 条限制）；从「已归档」条目续接时「放进项目」默认勾上。
- **提示**：`GET /api/bootstrap` 多一个 `auto_archive: {days, last}`（`last` 只保留 3 天）。前端 `ArchiveNotice`：在线时把同一批的 `app/removed`（data.archived）在 1.5 秒内合成一条 toast「已自动归档 N 个 30 天没有活动的会话，可在「历史会话」里续接」；之后才打开 / 断线重连的窗口按 bootstrap 的 `last` 提示一次（`localStorage["ccr.archiveSeen"]` 记住提示过的批次）。历史列表里的条目带「已归档」小标签。
- **手机远程口**：`auto_archive_days` 在 `RemoteAccess.MAC_ONLY_CONFIG` 里（会让 Mac 上的后台定时结束本机 / 服务器上的 claude），远程口 POST 403、整体拒绝；手机上能看、开关显示为禁用。
- **注意 / 已知限制**：Claude Code 自己的 `cleanupPeriodDays`（CLI 2.1.332 内置说明 "Number of days to retain chat transcripts before automatic cleanup (default: 30)"）默认会在下次启动 claude 时删除 30 天没有活动的对话记录，被删了的就无法再预览 / 续接（历史里补上的条目点开会报找不到）；本程序不改 Claude Code 的设置，设置弹窗里写明了。
  前端输入框里没发出去的草稿（`DraftStore`，只在浏览器里）后端看不到，归档时随会话一起删除。正在看着的会话到期也会被归档（侧栏切到最上面那个，toast 说明）。
- 测试：`tests/test_autoarchive.py`（注入时钟；不该归档的各种情况、运行中的只 kill 不发键、本机 / 服务器、连接断开、作业已结束、归档后不复活、历史标记与补齐、活动时间不被重新附着刷新、旧记录兜底、设置校验、HTTP 挂钩）、`tests/test_remote_access.py::TestRemoteAutoArchive`、`tests/test_autoarchive_ui.py`（node 纯函数）；回放页第 14n 节。

### 15.5 没配置服务器时隐藏作业号（2026-11-29，`static/serverui.js`）
用户需求：「对于没有配置服务器的用户，不要在左上角显示"当前作业 jobid"这些内容。」
- 「没配置服务器」= 运行时 `config.host` 为空（开源版默认 `host=""`、设置里有 SSH 主机输入框；私有版默认有 host 且没有这个输入框 → 界面与以前完全相同）。不改默认值、不改后端校验。
- 隐藏：侧栏顶部的作业号面板（`.job-field`：当前作业 jobid、「我的作业」、提示文字）、「历史会话」的「服务器 / 本机」切换（历史只看本机，不改 `ccr.histTarget` 里记住的偏好）；空白页说明换成不提作业号的版本；`<html>` 带 `no-server` class。
- 新建会话对话框：「服务器」这一项**禁用**（副标题「未配置」、tooltip 与说明「在设置里填写 SSH 主机后可用」），默认本机，不记住这次的运行位置（没得选）。选禁用而不是隐藏：让用户知道还有服务器模式、在哪里打开。
  入口明确指定了服务器时（已有服务器项目的「+」、从服务器历史续接）仍选中服务器，说明行换成警告「还没有配置服务器（设置里的 SSH 主机），无法在服务器上启动」（不静默改成本机）。
- 已有的服务器会话（以前配置过 host、后来清空）照常显示与操作：侧栏行（`job N`）、项目标题行、会话头都不变（要真正连上需要 host，后端照旧报错）。
- 即时更新：`applyConfigUI`（bootstrap、SSE `event: config`——设置里保存 / 别的窗口改了 host 都会推）→ `applyServerUI(config)`；历史面板开着时按新的运行位置重新加载。
- 测试：`tests/test_autoarchive_ui.py::TestServerUI`、回放页第 14n 节（独立 HTML 文档里的显示 / 隐藏与恢复、对话框的禁用 / 提示 / 强制服务器）。

## 16. GPU 监控：服务器 Slurm 作业的显卡实时状态 + 后台空闲提醒（2026-12-02，`ccr/gpumon.py`、`ccr/gpumon_remote.py`、`static/gpumon.js`）
用户需求：「实时看到服务器上我自己的作业里每张 GPU 的温度、功率、利用率、张量核活跃度、显存、SM 活跃度；侧栏『我的作业』旁边一个 GPU 按钮，右侧显示面板；某张卡空闲超过 20 分钟（可设置）就提醒，面板没开也要提醒；手机远程访问里也能看。」

### 16.0 红线
- **完全不碰 claude**：不发键、不读写 `~/.claude*`、不改启动参数、不注入环境变量。远端只做只读的 `squeue` 与 `srun … nvidia-smi`，**不写任何文件**（源码经 argv 传，见 16.2）。
- 只在用户自己的作业里开 `--overlap` 的 step（名字固定 `ccr-gpumon`，只读 nvidia-smi，不加 `--gres`，不挡用户后续的 srun）；程序自己**从不 scancel**，清理全靠「关 stdin → 采样器自己退出 → srun 结束」（16.3）。
- 测试 / 自测：单测一律 `tools/test.sh`；临时实例用 `/tmp` 下的 `--data-dir` 与别的端口（ssh 控制套接字跟着 data-dir 走，不碰 `~/.cc-remote-chat/`）；真机测试结束后 `squeue --me -h -s -o "%i|%j"` 里没有 `ccr-gpumon`、登录节点 `pgrep -u $USER -af '[c]cr-gpumon-supervisor'` 为空。

### 16.1 实测的远端事实（2026-12-02，Slurm 26.05.1，驱动 590.48.01，H100 80GB HBM3）
- 登录节点没有 nvidia-smi；`squeue` / `srun` 只在 `bash -lc` 下可用；登录节点 python3 3.10.12，计算节点 `/usr/bin/python3` 3.10.x。
- `srun --jobid=J --overlap -N n -n n --ntasks-per-node=1 -J ccr-gpumon …` 不加 `--gres` 也能看到、且只看到该作业分到的全部 GPU（cgroup；`CUDA_VISIBLE_DEVICES=0,1,2,3`，dmon / query-gpu 的 index 都是作业内序号 0…n-1）。
- **计算节点与登录节点的时钟差约 13 秒**（同一时刻登录节点 `time.time()` 比计算节点慢 13 s）。以前「srun 约 14 秒才开始执行」的结论就是跨机器比时间戳得出的误判；本机计时（ssh 起总管为 0）：
  总管 hello ≈ 0.5 s；squeue + 起 step ≈ 0.6 s；**srun 进入作业 ≈ 1–2 s（偶尔 ≈ 10 s，同一时刻不同节点差别大）**；**首个采样 ≈ 2–4 s 后，首个 GPM 值再晚 ≈ 2–4 s**（dmon 前两轮 GPM 列是 "-"）。
  实测三次：首个采样 1.8 / 4.0 / 12.5 s，首个张量核值 6.0 / 6.5 / 17.1 s（三个作业：4 卡、1 卡、4 卡）。所以**所有时间戳一律用本机收到的时间**。
- `nvidia-smi dmon -s pucm -d 2 --gpm-metrics 1,2,3,5,6,7,9,10,11,12,13`：列名行 `# gpu pwr gtemp mtemp sm mem enc dec jpg ofa mclk pclk fb bar1 ccpm gract smutil smocc mmaact dfmat hmmat immat dram fp64 fp32 fp16`，单位行 `# Idx W C C % … GPM:% …`；
  **约每 44 行重印一次表头**；输出到管道也按行刷新。驱动不认识的 GPM 编号列名是 `id=99`、值恒为 "-"。普通用户能读 GPM（`RmProfilingAdminOnly: 1` 也行），没有 DCGM。
- `--query-gpu=index,uuid,name,power.limit,memory.total,clocks_event_reasons.active,temperature.gpu.tlimit --format=csv,noheader,nounits` → `0, GPU-…, NVIDIA H100 80GB HBM3, 700.00, 81559, 0x0000000000000004, 47`；
  旧名 `clocks_throttle_reasons.active` 同样可用；不认识的字段：rc=2、stdout `Field "x" is not a valid field to query.`。
- `--query-compute-apps=gpu_uuid,pid,process_name,used_memory --format=csv,noheader,nounits` 能看到作业里的进程（进程名可能是完整路径，也可能是 setproctitle 改过的名字）。
- **srun 被 kill -9 时 step 不会自己结束**（任务的 stdin 不会 EOF），所以采样器必须有自己的心跳超时（16.3）。srun 正常结束 / 关 stdin：任务立刻读到 EOF（stdin 默认广播给所有任务）。
- `squeue -u <用户> -h -t RUNNING -O "JobID:|,State:|,NumNodes:|,NodeList:|,TimeUsed:|,TimeLeft:|,tres-alloc:|,Name:"`：字段后缀 `|`、不填宽度 = 不补空格；Name 放最后（名字里可以有 `|`）。
  GPU 数取 `tres-alloc` 的 `gres/gpu=N`（没有就把 `gres/gpu:<型号>=N` 加起来）。

### 16.2 架构（`ccr/gpumon_remote.py`）
```
本机 GpuMonitor ──一条长连 ssh（remote.ssh_base_argv，复用 ControlMaster）──▶ 登录节点「总管」
   stdin：{"op":"hb"} 每 15 秒、{"op":"rescan"}        bash -lc 'exec python3 -I -u -c <BOOT> <b64> ccr-gpumon-supervisor <gpm> 2'
   stdout：JSON 行（固定带 "g" 键）                     ├─ 启动时 + 每 60 秒（rescan 立即）squeue，留 RUNNING 且有 GPU 的作业
                                                       ├─ 每个作业一个常驻 step：srun … -J ccr-gpumon python3 -I -u -c <BOOT> <b64> ccr-gpumon-sampler <gpm> 2 43200
                                                       │     采样器：常驻 nvidia-smi dmon（一轮合成一条 JSON）+ 每 15 秒 query-gpu / compute-apps
                                                       └─ 合流（每行加 "j": jobid）、转发作业列表 / step 启动与退出（带 stderr 尾部）
```
- **远端代码只有一份** `REMOTE_SCRIPT`（总管 + 采样器 + 解析纯函数，只用标准库、兼容 python3.6+）。本机导入时 exec 到私有命名空间导出纯函数做单测（与 `ccr/history.py` 同一做法）。
  传输：`zlib` + `base64` 成一个只含 `[A-Za-z0-9+/=]` 的参数（shlex.quote 不膨胀，ssh 命令约 10 KB），一行引导代码 `BOOT` 解码后 exec；总管把**同一个** b64 原样交给 srun（argv 列表、不经 shell）。不落盘。
  argv 里的 `ccr-gpumon-supervisor` / `ccr-gpumon-sampler` 是标记，便于 pgrep 核对。
- **为什么一个总管而不是每作业一条 ssh**：复用连接默认 MaxSessions=10，agent / 历史查询也在用；作业增减由远端自己发现。
- **为什么常驻 dmon**：srun 进入作业要 1–10 秒，dmon 的 GPM 要两轮之后才有值；常驻采样 2 秒一轮（面板开不开都一样，9 张卡约 1–2 KB/s）。srun **不加 -u**（多任务时 -u 不按行缓冲，可能在行中间交错）；采样器每行自己 flush，每行带 `h`（节点名，多节点区分）。
- 协议（每行一个 JSON；`bash -lc` 打印的杂讯行一律忽略、计数）：
  - 采样器：`{"g":"s","h":节点,"t":远端时间,"r":[{index,util,mem_util,power_w,temp_c,mem_temp_c,fb_used_mb,sm_clock_mhz,mem_clock_mhz,sm_active,sm_occupancy,tensor,tensor_hmma,tensor_imma,tensor_dfma,dram,fp16,fp32,fp64}]}`（值为 None 的键省略）；
    `{"g":"i","h":…,"gpus":[{index,uuid,name,power_limit_w,fb_total_mb,throttle_mask,temp_margin_c}],"procs":[{uuid,pid,name,mem_mb}]}`；`{"g":"w","h":…,"msg":中文}`（告警，只记日志）。
  - 总管：`{"g":"hello","v":1,"pid","py"}`、`{"g":"jobs","jobs":[{jobid,state,nnodes,nodes,elapsed,left,ngpus,name}]}`、`{"g":"step","j","ev":"start"}` / `{"g":"step","j","ev":"exit","rc","err","ran","retry_in"}`、`{"g":"err","msg"}`（squeue 失败）、`{"g":"bye","why"}`。
- dmon 解析（`DmonParser`，纯函数）：**按表头列名**映射字段（`gpu→index, pwr→power_w, gtemp→temp_c, mtemp→mem_temp_c, sm→util, mem→mem_util, mclk, pclk, fb→fb_used_mb, smutil→sm_active, smocc→sm_occupancy, mmaact→tensor, hmmat→tensor_hmma, immat→tensor_imma, dfmat→tensor_dfma, dram, fp64/32/16`；不认识的列忽略）；
  "-" / N/A → None；一轮结束 = 收齐 query-gpu 报的卡数，或同一序号再次出现，或表头重印；数据行比列名多 → 丢弃，少 → 缺的列当没有。
  注意 `sm` 列 = utilization.gpu（有 kernel 在跑的时间比例，100% ≠ 算力用满），`smutil` 才是 SM 活跃度。
- 采样器：不支持 `--gpm-metrics`（dmon 一轮都没出就退出）→ 去掉该参数重来（GPM 字段为空，发一条 `w`）；dmon 意外退出 5 秒后重开，连续 5 次失败退出（rc=3）。
  query-gpu 报不认识的字段 → 按 `QUERY_ALTS` 换旧名（clocks_event_reasons → clocks_throttle_reasons）或去掉该字段重试。
- 总管：step 退出 → 发 `step exit`（rc、stderr 尾部），退避 60 s → 120 s → 300 s 重开（运行满 10 分钟且出过数 = 重新从 60 s 开始；运行满 12 小时正常退出 = 立即重开）；作业从 squeue 消失 → 关它的 srun。

### 16.3 退出与清理（真机核对过三种场景）
- 总管：stdin EOF，或 90 秒没收到本机心跳 → 关掉各 srun 的 stdin（采样器读到 EOF 退出、srun 随之结束）→ 5 秒后还在的 SIGTERM → 再 5 秒 SIGKILL → 发 `bye` 退出。SIGTERM 总管本身也走这套清理。SIGPIPE 保持 Python 默认（stdout 断了是 OSError，照样清理）。
- 采样器：stdin EOF、**60 秒没从 stdin 收到总管的心跳**（总管每 10 秒往每个 srun 的 stdin 写一个换行；兜住 srun / 总管被 kill -9 的情况）、stdout 写失败、运行满 12 小时 → 结束 dmon、退出。
- 本机：`GpuMonitor.stop()`（app 退出，在关 ssh 复用连接之前）/ 不需要监控 / 设置变了 → 关 ssh 的 stdin，最多等 5 秒，再 killpg。
- 实测（2026-12-02，三个作业 9 张卡）：① 正常关 stdin：ssh 0.8 秒后退出，之后查 squeue 已无 `ccr-gpumon` step、pgrep 为空；② kill -9 本地 ssh：1 秒内远端全部清理干净；
  ③ 在登录节点 kill -9 某个作业的 srun：旧 step 在 45 秒时还在、76 秒时已消失（采样器心跳超时），总管 60 秒后重开了新 step；`GpuMonitor.stop()` 耗时 1.7 秒，12 秒后复查干净。

### 16.4 本机后端（`ccr/gpumon.py`）
- **何时运行**：`config.host` 非空，且（`gpu_idle_alert_min > 0`，或最近 120 秒内有人 `GET /api/gpu`）。否则停掉（关 stdin），state=off、清空数据。fake 模式不 ssh，用 `FakeSource`（16.7）。
- 后台线程每秒 tick：启停、每 15 秒心跳、看门狗（150 秒没收到任何行 → 杀掉重连）、提醒、fake 出数。`host` / `gpu_gpm` 变了 → 整体重启总管（`POST /api/config` 改了 host / gpu_* 会 poke）。
  ssh 失败 / 总管退出：退避 5 → 15 → 60 → 300 秒；`state = off|starting|running|error`（starting = 已起 ssh、还没收到 hello），`error` 是给人看的中文（如「ssh 连接失败：…（15 秒后重试）」、「squeue 失败（rc=1）：…」——后者 state 仍是 running）。
- **数据**：每张卡 key = `<jobid>/<node>/<index>`，最新一条做快照 + 最近 30 分钟历史（util、tensor、sm_active、power_w、temp_c、fb_used_mb）；**时间 = 本机收到的时间**。
  作业从 squeue 消失 → 删掉作业与卡。作业 `state`：step 启动 → starting（`started_at=null`）；收到第一轮 → running（`started_at` = 那一刻）；step 退出 → error（`error` = 「采样进程退出（rc=…）：stderr 尾部；60 秒后重试」）。
- **空闲判定**（`IdleTracker`，纯逻辑）：util（dmon 的 sm 列）**60 秒滑动均值 < 5%**（正好 5% 不算）= 空闲；`idle_since` = 窗口里最早样本的时间（不早于开始看到这张卡的时刻：启动前的时间不算）；均值 ≥ 5% → None；
  数据中断 > 5 分钟 → 不算空闲，数据回来后重新计时；这一轮没有 util → 保持原判定。
- **提醒**（`collect_alerts`，纯逻辑）：`alert_min = N > 0` 时，`now - idle_since ≥ N 分钟` 且这段空闲还没提醒过的卡，按 (jobid, node) 合并成**一条** Alert；标记已提醒（记住那段空闲的 idle_since；idle_since 变了 = 新的一段）。
  静音的作业不提醒、不标记（取消静音后照常提醒）、不计数。最近 20 条留在内存；`id` = 毫秒时间戳（同毫秒 +1，单调递增，跨重启也递增）。
  新 Alert：INFO 日志「GPU 空闲提醒：作业 J（名字）节点 N：GPU 2 已空闲 20 分钟（共 4 张）」；`Notifier.alert_sound("gpu")` 放提示音（与会话提示音同一个声音、同一个总开关 `notify_enabled`，不看 on_done / on_attention；`--no-sound` 只记日志；GPU 提醒自身 60 秒最多响一次）。
- **静音**：`<data>/gpu.json` `{"muted": {"<jobid>": <最近一次看到该作业（或静音）的时间>}}`（0600，原子写）；squeue 里还在的作业刷新时间（最多一天写一次盘），消失超过 7 天的清理。
- 线程安全：所有状态在一把锁里；HTTP 线程只拷快照，不阻塞（启动 ssh 在后台线程）。

### 16.5 配置（`config.json`，走现有 `POST /api/config` 与 bootstrap 的 config）
| 键 | 默认 | 说明 |
|---|---|---|
| `gpu_idle_alert_min` | 20 | 0 = 关闭后台空闲提醒（面板仍可手动看，看的时候才采）；否则 5–240 的整数（`gpumon.validate_alert_min`） |
| `gpu_gpm` | true | 是否采集张量核等 GPM 指标（用户在作业里用 nsys / ncu profiling 时可以关掉，避免抢性能计数器）；关掉时 GPM 字段与历史一律 null |

手机远程口：这两个键可以在手机上改（不在 `MAC_ONLY_CONFIG` 里）；`/api/gpu*` 在远程口都允许（`tests/test_remote_access.py::TestRemoteGpu` 锁定）。

### 16.6 HTTP 接口（字段名固定；所有数值都可能是 null；时间一律 Unix 秒 float）
- `GET /api/gpu/summary`（前端常驻每 30 秒；**不**算"有人在看"）：`{enabled, state, error, alert_min, idle, alerts}`。
  `enabled` = config.host 非空（false → 前端隐藏 GPU 按钮与设置）；`idle` = 当前「空闲 ≥ alert_min 分钟、且作业未静音」的卡数（alert_min=0 时为 0）；`alerts` = 最近 20 条，id 升序。
  `Alert = {id, t, jobid, name, node, gpus: [序号…], ngpus（该作业在该节点上的卡数）, idle_min（这些卡里最短的空闲分钟数）}`。
- `GET /api/gpu?window=<秒>&since=<t>`（面板打开时每 2 秒；**每次都算"有人在看"**）：summary 的全部字段 + `interval`（2）、`gpm`（= gpu_gpm）、`now`、`jobs`。
  `window` 60–1800（超出夹到范围内，默认 600；不是数字 → 400）；`since`：只返回 `t > since` 的历史点（仍不早于 now − window）。
  `jobs[] = {jobid, name, nodes, ngpus, elapsed, left, muted, state: starting|running|error, error, started_at, gpus}`（按 jobid 排序）；
  `gpus[] = {key, node, index, uuid, name, t, util, mem_util, power_w, power_limit_w, temp_c, mem_temp_c, temp_margin_c, fb_used_mb, fb_total_mb, sm_clock_mhz, mem_clock_mhz, sm_active, sm_occupancy, tensor, tensor_hmma, tensor_imma, tensor_dfma, dram, fp16, fp32, fp64, throttle, procs, idle_since, history}`（按 node、index 排序）；
  `throttle` = 限速位的英文名列表（`idle / app_clock / sw_power_cap / hw_slowdown / sync_boost / sw_thermal / hw_thermal / hw_power_brake / display_clock`，没数据为 null）；`procs = [{pid, name, mem_mb}]`；
  `history = {t, util, tensor, sm_active, power_w, temp_c, fb_used_mb}`（等长数组）。`elapsed` / `left` 是 squeue 的原样字符串（每 60 秒更新）。
- `POST /api/gpu/mute {"jobid","muted"}` → `{"ok":true}`（jobid 用 `remote.validate_jobid`，muted 必须是布尔，否则 400）。
- `POST /api/gpu/rescan {}` → `{"ok":true}`（立即重查 squeue；监控没在跑则启动，并算一次"有人在看"）。
- 认证、Origin、错误格式与其它接口相同。`CCRServer` 没有 GpuMonitor（测试桩）时：summary / gpu 照常返回 `enabled=false`，mute / rescan 404。

### 16.7 fake 模式（`app.py --fake`，前端自测用）
两个假作业：`900001 fake-train`（节点 node01，4 卡：0/1/3 数值随时间起伏，**2 号卡恒 0%、显存 4 MB、没有进程、限速 idle**）和 `900002 fake-eval`（node02，1 卡，起伏）；GPM 字段有值；进程名 `python`。
启动 3 秒后出数，并一次补齐 10 分钟历史（面板一打开就有曲线）；2 号卡的 `idle_since` 回拨到 (阈值 − 1 分钟)，**约 1 分钟后出现一次提醒**。rescan 立即重发作业列表。测试里用注入的时钟。

### 16.8 前端约定（`static/gpumon.js` 等，详见实现与 `tests/test_gpumon_ui.py`）
- 入口：侧栏「我的作业」右边的「GPU」按钮（summary.enabled=false 时隐藏，与 `static/serverui.js` 一致）；角标 = summary.idle（>0 时琥珀色），title「服务器作业的 GPU 状态；N 张卡空闲超过 M 分钟」；再点一次 = 关闭面板。
- 面板在右侧：**独立面板** `aside.pv.gpu-pv`（外观、拖宽度、窄窗口 / 手机全屏覆盖层都复用预览面板的样式；宽度存 localStorage `ccr.gpuW`，变量 `--gpu-w`）。
  没有做成预览面板里的固定标签：预览面板的标签挂在「当前会话」上（没选会话时打不开），而 GPU 与会话无关。
  **与预览面板互斥**（app.js 接线）：打开 GPU 面板时预览面板收成右缘胶囊（标签保留）、窄窗口顺带收起侧栏抽屉；预览重新展开（点胶囊 / 打开文件预览 / 「改动」）时 GPU 面板关掉。
  侧栏拖宽度的 reserve = 停靠的预览面板 + GPU 面板宽度（主区域至少 400 px）。Esc 关闭。
  打开时每 2 秒 `GET /api/gpu?since=…`（首次不带 since 拿 10 分钟），关闭 / 页面隐藏时停止。
- 内容：顶部采样间隔、状态（starting「srun 正在进入作业，通常几秒」/ 正常 / 出错 + 原因）、刷新（POST rescan）；每个作业一节（可折叠）：`jobid · 名字 · 节点 · N 卡 · 已运行 · 剩余`、汇总、铃铛 = 静音；
  每张卡：温度（按 temp_margin_c 变色：<10 红、<20 琥珀）、功率（W / 上限）、显存；活动条 GPU 利用率 / SM 活跃 / 张量核（tooltip 里 HMMA/IMMA/DFMA）/ DRAM / SM 占用率，null 显示「—」；
  10 分钟迷你曲线（利用率 + 张量核、功率、温度）；限速原因 chip（中文）；进程列表；空闲 chip「空闲 N 分钟」、超过阈值琥珀描边；说明「利用率 = 有 kernel 在跑的时间比例，100% 不代表算力用满；看 SM 活跃和张量核」。
- 提醒：常驻每 30 秒拉 summary。新 Alert（id > localStorage 里记的；首次加载只建基线；超过 10 分钟的旧 Alert 不提醒；多窗口以 localStorage 去重）→ 页面右上角提示（`.gpu-note`，带「查看」= 打开 GPU 面板并滚到该作业）；原生窗口**不在前台**时再经 `static/sysnotify.js` 发系统通知（`SysNotify.postOther`，sid = `gpu-<jobid>`、标题「GPU 空闲提醒」，跟随用户的系统通知开关；点通知经 `addRoute('gpu-', …)` 打开 GPU 面板并滚到该作业）。正文：单卡「作业 J（名字）：GPU 2 已空闲 20 分钟」，整节点全空闲「4/4 张卡已空闲 20 分钟，训练可能已结束或卡住」。程序坞角标**不**计入 GPU 空闲。
- 设置弹窗「GPU 监控」一节（enabled=false 时隐藏）：空闲提醒开关 + 分钟数（5–240，关 = 0）、「采集张量核等 GPM 指标」开关（profiling 时可关）、说明提示音跟随提示音总开关。
- 手机远程：侧栏抽屉里同样有 GPU 按钮，全屏面板、卡片单列；没有系统通知，只有角标和页面内提示；远程专用的 CSS/JS 只放在 export-ignore 的远程专用文件里。

### 16.9 测试
- `tests/test_gpumon_remote.py`：dmon（真机录屏 `fixtures/gpu/`，已脱敏：节点 node01…、UUID GPU-0000000N-…、作业 / 进程名通用名）含 GPM "-"、表头重印、按列名解析、缺列 / 多列、单卡、未知 GPM 编号；
  query-gpu（新旧限速字段名、坏字段报错、名字里有逗号、N/A）、compute-apps、squeue（多节点、名字带 |、数组作业、只有型号的 gres、过滤）、限速位解码、命令构造、远端脚本只读；
  **端到端**：本机用假的 `squeue` / `srun` / `nvidia-smi` 跑总管 + 采样器，核对协议、srun 参数（`--overlap -N 1 -n 1 --ntasks-per-node=1 -J ccr-gpumon`）与关 stdin 后采样器进程全部退出。
- `tests/test_gpumon.py`：空闲判定（阈值、窗口、中断重新计时）、提醒合并 / 每段一次 / 静音 / 关闭、接口契约字段、历史窗口与增量、GPM 关闭、提示音挂钩、作业消失、step 出错、杂讯、运行条件、ssh 失败退避、静音持久化与 7 天清理、
  进程启停（本机 python 模拟总管：hello / 杂讯 / rescan / gpm 变了重启 / stop）、fake 模式（约 1 分钟一次提醒）、HTTP 路由（认证、400/404、config poke）。

### 16.10 GPU 队列（gpuq）

**场景与红线**　同一个 Slurm 作业里的多个交互会话共享 GPU。队列只调度显式提交给 gpuq 的前台命令。CC Remote Chat 总管只读安装版本和 state.json，不写队列目录，不读 transcript、spec、环境或日志。只有用户点击面板按钮才通过登录节点调用 gpuq，写操作带 `--by user`，最近输出也只在点击后读取。程序绝不自动启动、停止、重载调度器或修改任务。队列集成不向 Claude 发键、不改启动参数、不注入环境变量。§16.0 的采样器保持只读。用户自行运行的独立工具可在提交时只读该会话的 transcript 以确定任务名。

**安装与协议**　单文件 `tools/gpuq/gpuq.py`（Python 3.8+，操作示例见同目录 README）。默认安装到 `~/.gpuq/app/1.0/gpuq.py`，bin/gpuq 固定安装时解释器并加 -I -B，VERSION 存版本号。每个 jobs/J/ 目录权限 0700。

- 客户端先在 tasks/UID/ 写 spec.json 和 env.json（0600），预建空 replies/请求号.json，再把请求文件原子改名放入 inbox/。按文件名顺序处理，写回复并删除请求。默认等待 10 秒，超时保留请求，未分配编号的提交可按 UID 查询。每小时清理超过 24 小时的回复。任务编号 seq 在作业内递增。
- start 先为不存在的 state.json 原子写占位 `{"v":1,"job":"900001","tasks":[],"gpus":[]}`，避开 NFS 负缓存。登录节点核对作业 RUNNING 后清除 SLURM_CPU_BIND*，脱离终端执行独立的 srun --overlap --cpu-bind=none -N1 -n1 -J gpuq，只用首节点。sbatch 脚本可用 --here。在交互 step 中不启动调度器。通过节点本地 flock 和心跳防止重复实例。
- 从占位到正常运行后只有调度器原子写 state.json 和 config.json。任务目录另有 record.json（恢复记录）、run.json（runner、任务进程组、启动时间及分配）、exit.json、log 和 runner.log。events.jsonl 按操作记录 by，daemon.log 轮转，srun.log 记录启动输出。环境变量不进入快照、事件或接口。
- runner 和任务各有独立进程组。任务清除提交环境里的 Claude、tmux、GPU 选择和 Slurm 变量，使用调度器的 Slurm 环境（去掉 CPU 绑定），设置 CUDA_VISIBLE_DEVICES、PCI_BUS_ID 顺序、GPUQ_TASK / GPUQ_JOB 和线程数。取消运行任务时给进程组发一次 TERM，30 秒后仍存活发一次 KILL，发送时间持久化。排空停止写 STOPPED，reload 以 75 退出交给独立循环重启并接管。坏请求单独回复，坏任务单独标失败或丢失，异常写日志。
- 有 CLAUDE_CODE_SESSION_ID 时只允许提交、查看以及修改本会话任务，--by user 不能覆盖会话身份。名字依次取 -n、GPUQ_NAME、会话标题、目录及命令摘要。

**调度**　默认每 2 秒查一次 GPU 和计算进程，任一查询失败则本轮不启动任务。有计算进程、显存未知或已用至少 1024 MiB 的外部卡不可用。外部释放后需连续空闲 60 秒，队列任务结束后 30 秒内清理干净可立即复用。用户保留卡不再分配，不中断已有任务。等待任务按优先级降序、seq 升序，跳过暂缓和超过非保留卡总数的任务。选最小可用序号，卡不足可让后面任务插空，等待满 30 分钟则为它保留空卡并停止插空。

**快照契约**　时间为调度器节点 Unix 秒，变更时写，心跳至少每 5 秒更新。CLI 首选 45 秒内的心跳。顶层 v=1、job、version、seq、updated_at 和下列字段。占位阶段缺少 daemon 视为未运行。

- daemon 含 pid、host、started_at、heartbeat、stopping、error。config 含 free_grace_s、reserve_after_min、busy_mem_mib、threads_per_gpu、reserved，缺键按默认值补齐。
- gpus[] 含 index、uuid、mem_used_mib、mem_total_mib、util、state（task / reserved / busy / free）、task、foreign_pids、free_since、usable、usable_in_s。
- tasks[] 含 seq、uid、name、note、session_id、by、priority、gpus、assigned、state（waiting / held / running / done / failed / cancelled / lost）、position（等待名次从 1 起）、reason、reserving、submitted_at、started_at、ended_at、rc、cmd、cwd。全部未结束任务加最近 24 小时内最多 30 个结束任务。ls --all 另读任务目录。

**监控与接口**

- 总管 hello 增加 gpuq 版本或 null。每 2 秒 stat 各运行作业的 state.json，仅 mtime_ns 或 size 变化时解析，损坏则下轮重试，消失发一次 null。发送 `{"g":"q","j":"900001","state":…}`，只转发约定字段，任务最多 60 个，字符串最多 512 字，运行与等待总数在裁剪前计算。
- GET /api/gpu/summary 和 GET /api/gpu 增加 queue_running、queue_waiting。后者 jobs[].queue 未安装且无状态时为 null，否则有 installed、alive、daemon、config、gpus、tasks、updated_at 和本作业计数。首次按本机时间与心跳差的绝对值小于 60 秒粗判，观察到心跳变化后按最近 30 秒内是否变化判断。任务 waited、ran 使用快照时间计算。server 按 session_id 匹配会话 claude_ids 并加 ccr_sid、ccr_title，未匹配为 null。
- POST /api/gpu/queue 接收 jobid、op 以及操作所需的 task、value。任务号 1–6 位数字。prio 的整数 −99…99 转为 =N，字符串 +1、-1、top 原样传递。hold、release、cancel 只需任务号。rename 最多 60 个可打印字符。reserve / unreserve 取 0–63 的整数列表，start 只需作业号。通过 remote.run_remote 在登录 shell 中逐参数引用，超时 30 秒（start 为 90 秒）。返回 ok、msg，成功后通知总管尽快检查状态。
- GET /api/gpu/queue/log?jobid=900001&task=12&n=40 返回 ok、log，最多 200 行，JSON 不超过 64 KiB。两个接口在手机远程口沿用认证与 Origin 检查，参数非法 400，缺少 GpuMonitor 为 404。

**界面与测试**　作业内卡片上方显示调度器、配置提示、运行、按名次等待、暂缓和默认折叠的最近结束列表。任务名可跳回关联会话，点行展开详情、编辑和最近输出。取消需 4 秒内点两次。卡片显示队列占用与保留操作。侧栏 title 加队列计数，角标仍只数空闲卡。手机沿用面板单列布局。--fake 的 900001 有内存队列，900002 不显示队列。tests/test_gpuq.py 用临时 HOME、假 Slurm、假 GPU 测调度与进程恢复。tests/test_gpumon_remote.py、test_gpumon.py、test_gpumon_ui.py 和 test_remote_access.py 覆盖只读协议、接口与会话、前端纯函数和远程口。

---

## 17. Codex 任务（codexd）可视化与插话（2026-12-03，`ccr/codextasks.py`、`static/codex.js`、`static/codexdata.js`）
用户需求：「我在服务器上让 Claude 指挥 Codex 干活，但看不到 Codex 在干什么。希望在 Claude 的聊天里看到 Codex 在干什么活，看到之后能直接给 Codex 输入指令，也要显示 Codex 的模型和 thinking effort。」参考 T3 Code / Orca 的可视化（调研笔记见提交说明）。
用户决定（2026-12-03）：**只支持 codexd 任务**（`~/slurm_jobs/codexd`，经 `codex app-server` 驱动，有 `run/feed.jsonl`）；旧的 `run_codex.sh`（`codex exec`）任务不显示。用户在界面上发给 Codex 的话由 codexd 写进任务的 `decisions.md`（17.7，codexd 侧改动）。

### 17.0 红线
- **完全不碰 Claude Code**：不发键、不读写 `~/.claude*`、不改启动参数。Codex 相关的读写都只针对 codexd。
- **只读这些文件**（agent 侧，`O_NOFOLLOW` 打开、必须是普通文件、有大小上限）：`<CODEXD_HOME>/registry.jsonl`（`CODEXD_HOME` = agent 环境变量 `CODEXD_HOME`，否则 `~/.codexd`），以及登记表里任务目录下的 `run/state.json`、`run/feed.jsonl`。
  任务目录必须是登记表里出现过的**绝对路径**（不含 `..`）。**绝不读** `~/.codexd/homes/**`（里面的 config.toml 是指向密钥配置的软链接）、`~/.codex/**`、`run/raw/`、任何 `*.config.toml`。
- **写只经 `codexctl`**，子命令白名单 = `steer`、`queue`、`interrupt`、`answer`、`approve`（2026-12-04，通用版 codexd 的审批，§17.8）；一律带 `--by 用户`；argv 列表、不经 shell、不落临时文件；超时 30 秒。
  **绝不调用** `wait`（会推进全局 `wait.cursor`，把 Claude 的事件吃掉）、`start`、`resume`、`handoff`、`stop`、`rework`、`ps`、`show`、`watch`、`feeds`。
  `codexctl` 的位置（2026-12-04 起，`node_agent.codex_find_ctl`）：① `~/.codexd/bin/codexctl`（通用版：指向 `~/.codexd/app/<版本>/codexctl` 的软链接，按链接目标判断——`os.stat` 跟随后必须是可执行的普通文件；本机 agent 的 PATH 被重置成系统默认，所以要显式查）→ ② agent 的 `PATH` 里的 `codexctl`（服务器上是 `~/.local/bin/codexctl` → 原版 `~/slurm_jobs/codexd/codexctl`）→ ③ `~/slurm_jobs/codexd/codexctl`（原版）；都没有 → `can_ctl=false`（只读查看，界面写「没找到 codexctl，只能查看」）。
  调 codexctl 时的环境 = agent 自己的环境去掉 `CLAUDECODE` 与**所有** `CLAUDE_CODE_` 开头的变量（按前缀删，`node_agent.codex_ctl_env`）。通用版的 `codexctl approve` 在环境里有 `CLAUDECODE`、`CLAUDE_CODE_SESSION_ID` 或 `CLAUDE_CODE_ENTRYPOINT` 时拒绝（退出码 2）——防止 Claude 在 Bash 里替用户批准；本程序照旧把 `CLAUDECODE` 与全部 `CLAUDE_CODE_*` 都去掉。
- **只由用户操作触发**（点按钮 / 在 Codex 输入框回车）：程序绝不自动插话、绝不自动回答 Codex 的提问（哪怕有推荐选项）。
  发送前 agent 就地复核：任务仍在登记表里；`answer` 时该问题仍待答（`run/answers/Q<n>.json` 不存在；codexctl 自己也会拒绝已答问题，退出码 3）。`approve` **不做**文件预检（2026-12-04 审查后决定：通用版 codexd 会把审批决定文件挪出任务的 `run/` 目录，防 Codex 在沙箱里自己写文件伪造批准，位置不归本程序管）：已决定 / 已失效只靠 codexctl 自己拒绝（退出码 3 → 409「A<n> 已经决定过或已失效」）；本机后端发送前仍按 feed / state 核对该请求待批（§17.8）。
- **审批只由用户点击**（2026-12-04）：Codex 要执行命令 / 改文件 / 要权限时，**只有用户**在 Codex 面板的审批卡上点按钮才会调用 `codexctl approve --by 用户`；程序绝不自动批准 / 拒绝（哪怕只有一个选项、哪怕「本会话都批准」过），Claude 和 codexd 驱动也不能代批（codexctl 在 Claude Code 的工具环境里——有 `CLAUDECODE`、`CLAUDE_CODE_SESSION_ID` 或 `CLAUDE_CODE_ENTRYPOINT`——拒绝 approve）。
- 消息：1–20000 字符；codexctl 把以 `@` 开头的消息当成文件路径，所以以 `@` 开头时前面补一个空格；以 `-` 开头时同样补空格（不依赖 argparse 对 `--` 的处理）。
- 测试**绝不**用真实的 `~/.codexd`、绝不对真实任务调用 codexctl：本程序的单测用临时 `CODEXD_HOME` + 假 codexctl（记录 argv 的脚本）；通用版 codexd 的契约测试与 fixture 生成脚本用本仓库 `plugins/codex-commander/codexd` 装进临时 HOME 的真 codexctl（§17.6，不起驱动 / 只起假 app-server）；重新生成契约 fixture（§17.6）时，只能在服务器上借 codexd 自己的测试夹具（`tests/test_driver.py` 的 DriverBase：临时 `CODEXD_HOME`、假 app-server，不起真 Codex）跑真 codexctl；服务器上的试点任务（P3b 的 `sol_durfmt` 等）不要碰。

### 17.1 实测的远端事实（2026-12-03，codex-cli 0.171，codexd FEED_VERSION=1；样例见 `fixtures/codex/`，已脱敏）
- 登记表 `<CODEXD_HOME>/registry.jsonl`：每行 `{"task_id","task_dir","feed","registered_at"}`，追加写；同一 `task_dir` 以**最后一行**为准（以后会多出 `claude_session_ids`，17.7）。
- `run/feed.jsonl`：每行一条记录，追加写（flock，一次 write 写完整行），`{"v":1,"ts":ISO+08:00 毫秒,"seq":任务内严格递增,"task","round","turn_id","thread_id","actor","kind","text","extra":{…}}`。
  - `actor`：`commander`（经 codexctl 的操作，`extra.by` = 决定人，默认 `Opus`；用户经本程序发的是 `用户`）、`driver`（驱动）、`codex`（Codex 主线程）、`codex_subagent`（Codex 的子代理线程，`thread_id` ≠ 主线程）。
  - `kind`（未知的一律当普通信息行显示）：
    `start / resume / handoff / answer / steer / queue / interrupt / stop / rework`（多为 commander）；
    `state_change`（`extra.from/to/current`）、`turn_start`（driver：本轮发给 Codex 的输入，`extra.why`；codex_subagent：子线程开始一轮）、`turn_end`（`extra.status/duration_ms/error`）、
    `agent_message`（`extra.phase` = `commentary` | `final_answer` | null）、`reasoning`（思考摘要，`extra.source` = summary|content；codexd 默认开 `reasoning_summary=detailed`）、
    `command_start`（text = 命令字符串，`extra.cwd/item_id`）、`command_end`（text = 输出，最多 3000 字符，`extra.command/exit_code/status/duration_ms/output_chars/truncated/item_id`）、
    `file_change`（text = 「kind path」每行一个，`extra.changes[{path,kind}]`、`extra.diff`（unified diff，最多 3000 字符）、`truncated`）、
    `tool_call`（`extra.tool` = ask_commander / report_progress / report_done / wait_for_job，`extra.args`…）、`question`（`extra.qid/options/recommend/why/impact/blocking`）、`tool_result`、`deliver`（插话 / 排队消息送达，`extra.via/what`）、
    `subagent`（`extra.activity/agent_thread_id/agent_path/model/effort` 或 `tool/receiver_thread_ids`）、`token_usage`（`extra.last/total`…）、`compaction`、`error`、`usage_limit`（`extra.reset_at`）、`circuit_open`、`retry`、`warn`、`info`、`done`（`extra.outcome/files_modified`，text = 三句话摘要）、`exit`、`item`（其它 item 的 JSON 摘要）。
- `run/state.json`（驱动原子写，心跳 `heartbeat_at` 约 30 秒）：`task_id, status（starting|running|waiting_answer|waiting_job|done|blocked|failed|stopped|lost）, round, thread_id, turn_id, model, effort, profile, workdir, current, last_progress,
  tokens{total,last,context_window}, subthreads[], pending_questions[Q 编号], waiting_job, error{class,message,reset_at}, outcome, summary, files_modified[], started_at, updated_at, last_event_at, heartbeat_at, driver_host, …`（未知字段忽略；时间是带时区的 ISO）。
- codexctl 的 steer / queue / interrupt / answer 只是往共享盘上的 `run/ctl/`（answer 写 `run/answers/Q<n>.json` + decisions.md）原子写文件，驱动约 0.5 秒轮询一次，**任意节点都能调用**；成功时 stdout「已投放 <路径>」，驱动不在运行时多一行「注意：…要等 codexctl resume 后才会被处理」；退出码 0 成功 / 2 参数或文件错误（stderr「codexctl <子命令>：<原因>」）/ 3 被拒绝（如已回答过）。
  插话在 Codex **两步之间**才会被读到（正在跑的命令结束后），驱动送达后 feed 里出现 `driver deliver`。
- 拓扑：Claude、codexd 驱动、本程序的 agent 目前都在同一个 interactive 作业的同一个计算节点；`/mnt/ssd` 是各节点共享的 NFS。

### 17.2 任务与 Claude 会话的关联
一个 codexd 任务属于某个 app 会话，当且仅当（任一）：
1. 登记表条目的 `claude_session_ids`（17.7 之后才有）含该 app 会话**用过的任一** claude session id（`/clear`、续接、重启都会换 id；app 会话记住自己用过的 id，最多 20 个，持久化在 sessions.json）；
2. 该会话的 transcript（主会话 + 全部子代理）里某条 Bash tool_use 的 `input.command` 中出现 `codexctl <子命令> <任务>`（子命令 ∈ start / resume / handoff / steer / queue / answer / interrupt / stop / rework / show），
   `<任务>` 是登记表里的 `task_id`，或是解析后等于 `task_dir` 的路径（绝对路径；相对路径按该条目的 `cwd` 与命令里前面的 `cd` 解析；`~`、`$HOME` 展开；heredoc 正文里的不算）。
- 解析顺序（2026-12-03 审查后）：先按路径解析，命中登记表就只用它；没命中且 `<任务>` 是名字时才按 task_id 找——只有一个目录就取它，重名时只取 cwd 下唯一的那个，否则放弃。每条提示最多对应一个任务（防止插话发到别的项目的同名任务）。
- 第 2 条同时给出**锚点**：哪条 tool_use（主会话或某个子代理里的）启动 / 续接 / 操作过这个任务，前端在那张 Bash 卡片上显示 Codex 任务卡（17.5）。第 1 条命中而第 2 条没命中的任务只出现在托盘和面板里。
- 只显示 codexd 任务（`run/feed.jsonl` 或 `run/state.json` 存在）；每个会话最多 50 个（最近更新的优先）。

### 17.3 agent（`ccr/node_agent.py`）
- 会话 watcher 每秒检查本会话关联的任务：`stat` `run/feed.jsonl` 与 `run/state.json`；feed 按字节偏移只读新增的**完整行**（半行留到下次；inode 变了或文件变短 → 从头读，reset）；第一次读只读最后 4 MB（从下一个换行开始，`truncated_head=true`）。
  state.json 只在 mtime/size 变了时重读（上限 256 KB）。登记表每 5 秒 stat 一次，变了才重读（上限 8 MB）。已结束（done/failed/stopped/blocked）且 10 分钟没变化的任务每 10 秒才 stat 一次。
- 单条记录裁剪：`text` ≤ 20000 字符、`extra` 里的字符串 ≤ 4000 字符（`diff` ≤ 20000）、单条序列化 ≤ 64 KB（超了只留 actor/kind/seq/ts 和前 2000 字符的 text，`clipped=true`）。
- 事件：`{"ev":"codex","sid",…,"task_dir","state":{…}|null,"records":[…],"reset":bool,"truncated_head":bool}`（具体字段由实现定，本机 `ccr/codextasks.py` 汇总）。
- 关联所需信息：本机把从 transcript 里解析出的「任务提示」（17.2 第 2 条的 `<任务>` 原文 + 解析用的 cwd）和该会话用过的 claude session id 列表交给 agent；agent 结合登记表决定要跟的任务目录。
- 操作 `codex_ctl {task_dir, action, text?, qid?, aid?, decision?}`：按 17.0 复核后执行 codexctl，返回 `{rc, stdout, stderr}`（各截 2000 字符）。`approve` 的 argv = `[codexctl, approve, --by, 用户, <task_dir>, <aid>, <decision>]`，aid 必须匹配 `A[0-9]{1,6}`、decision 匹配 `[A-Za-z][A-Za-z0-9_]{0,39}`（是不是该请求允许的选项由本机后端核对，§17.4）。state.json 多读 `pending_approvals`（§17.8）。
- 实现（2026-12-03）：`CodexWatcher` 独立线程；事件 `{"ev":"codex","sid","task_dir","task_id","matched","by_session","can_ctl","records","reset","truncated_head","state"}`（`state` 只在变化时非 null；按 300 条 / 2 MB 分批）、不再关联 → `{"ev":"codex","sid","task_dir","removed":true}`；`codex_ctl` 是异步 op（最多 2 个并发），策略拒绝返回 `{status, reason}`（404 / 409 / 503 / 504）；调 codexctl 时去掉环境里的 `CLAUDE_CODE_*` / `CLAUDECODE`，`cwd = CODEXD_HOME`；`op_kill` **不**停止跟踪（claude 退出后清理空壳也会 kill；只要连接还在、会话没删除就继续跟，重连 / 重新附着时给已退出的会话也补发 codex_watch）。登记表读失败（ESTALE、超时、读到内容却一条都解析不出）时保留上一份；任务从关联里消失要连续 3 轮或满 5 秒都不在才发 removed。agent 事件另有 `load`（首次加载 / 从头重读）与 `partial`（同一次读还有后续批次），分批上限 512 KB / 300 条；同一任务被多个会话关联时按 task_dir 共享读取、分别发事件。ctl 复核还要求「按刚读的登记表这个任务仍归这个会话」，登记表读不到 → 503。codexctl 用 `Popen(start_new_session=True)`，超时 killpg 后返回 504。
- fake 模式（`--fake`，代码在 `ccr/fake_codex.py`，由 node_agent 按路径加载，**不随 agent 源码发到服务器**；`CCR_FAKE_CODEX=0` 关掉、`CCR_FAKE_CODEX_SPEED` 时间缩放、`CCR_FAKE_CODEX_HISTORY=n` 开头先有 n 条演示记录（三者经 `agent_link.fake_env` 带给 fake agent）；fake claude 里输入 `/codex` 会写一条 `codexctl start fake_codex_demo` 的 Bash tool_use 演示锚点）：不读真实文件，fake agent 给每个演示会话一个假任务 `fake_codex_demo`，按时间吐出一套完整的 feed（启动 → 一轮里有思考摘要、说明、两条命令（其中一条 exit 1）、一次文件改动（带 diff）、进度、子代理、token 用量 → 一个阻塞提问（带选项和推荐）进入 waiting_answer）；
  `codex_ctl` 在 fake 模式下回写相应记录：steer → `commander steer`（by 用户）+ 两秒后 `driver deliver` + Codex 一条回应说明；queue 同理（本轮结束后送达）；interrupt → `turn_end interrupted`；answer → `commander answer` + `tool_result` + 继续干活，最后 `done`（三句话摘要）+ status=done。
  2026-12-04 起演示流程在提问之前多一次**命令审批**（§17.8）：Codex 说明「想装 hypothesis」→ `approval` A1（`item/commandExecution/requestApproval`，命令 `pip install --user hypothesis`，decisions = accept / acceptForSession / decline / cancel）→ status=waiting_approval、pending_approvals=[A1]；`codex_ctl approve` → `commander approval_decision`（by 用户）→ accept / acceptForSession：跑这条命令再继续；decline：Codex 说明「不装了」再继续；cancel：`turn_end interrupted`；已决定 / 不在待批 → rc 3，非法 decision → rc 2；interrupt 时待批请求记 `approval_decision expired`（by 驱动）。

### 17.4 本机后端（`ccr/codextasks.py` + `ccr/session.py` + `ccr/server.py`）
- 每个会话一个 Tracker（纯数据，在 `s.lock` 下调用，模式同 `ccr/subagents.py`）：任务 `key` = `sha1(task_dir)` 前 12 位 hex；每个任务最多缓存 5000 条记录 / 8 MB（超了丢最早的，`truncated_head=true`）。
- 记录原样转发并加 `t`（`ts` 转 Unix 秒 float）。下标是**绝对**的：缓存丢掉最早的记录后下标不重排，`base` = 缓存里最早那条的下标，`total` = 总条数（含已丢掉的）。
- **摘要（summary）**，字段名固定，取不到为 null：
  `key, task_id, task_dir, workdir, status, tracking（false = agent 不再跟（连接断开 / 关闭），数据冻结、不判失联）, stale（tracking 为真、status 属于 starting/running/waiting_answer/waiting_job、heartbeat_at 早于 120 秒前，**且**本机已超过 120 秒没收到该任务任何新数据 → true，界面显示「可能失联」；第二个条件防 Mac 与服务器时钟偏差误报）, round, turn_id,
   model, effort, profile, current, last_progress, tokens{total,last,context_window}, error{class,message,reset_at}, waiting_job, outcome, summary, files_modified[],
   pending_questions[{qid, question, options[], recommend, why, impact, blocking, from_subagent, asked_at, source（2026-12-04，§17.8）}]（qid 来自 state.pending_questions，内容取 feed 里最新的同 qid 的 question 记录）,
   pending_approvals[{aid, method, text, command, cwd, reason, changes[{path,kind}], diff, permissions, message, decisions[], thread_id, from_subagent, asked_at}]（§17.8；任务已结束恒为 `[]`）,
   started_at, updated_at, last_event_at, heartbeat_at（Unix 秒）, subthreads（个数）, total（总条数）, base, gen, truncated_head, can_ctl,
   anchors[{tool_use_id, agent_id（主会话为 null）, action}], last_seq（缓存里最后一条记录的 feed seq，没有 seq 时 null）, hidden（null 或 {seq, total}，见下）`。
- SSE（kind=`codex`，进会话的事件缓冲，回放只留每个任务最新的摘要，同子代理）：`{"type":"codex","key","gen","summary","entries":[新记录…],"start":新记录在缓存里的起始下标,"reset":bool}`；任务不再关联 → `{"type":"codex","key","removed":true}`。
  客户端按 `start` 与本地已有条数发现缺口 / `gen` 变化时用 GET 补齐。**首次加载 / reset 只推最后 50 条**（`codextasks.PUSH_TAIL`，`start = total − 条数`；多批的首次加载只在最后一批推一次），其余由前端打开面板时 GET；增量批次照旧全推。
- 会话 meta 增加 `codex: {"running": n, "waiting": m, "approvals": k, "attn": {kind, task_id, text}|null}`（approvals / attn 见 §17.8；waiting = 未失联、未结束且（status == waiting_answer 或有待答提问）；running = 未失联、不在等回答且 status ∈ starting/running/waiting_job；没有任务时为 `null`（键不省略，前端合并 meta 才能清掉旧标记）；已结束任务的 pending_questions 恒为 `[]`），侧栏据此显示。
- HTTP（认证、Origin、错误格式同其它接口；路径按惯例用复数 `/api/sessions/<sid>/…`，下面写的单数 `/api/session/` 是别名；key 必须是 12 位小写 hex）：
  - `GET /api/session/<sid>/codex` → `{"tasks":[summary…]}`（按 updated_at 倒序）。
  - `GET /api/session/<sid>/codex/<key>?start=<n>` → `{"summary","entries":[第 n 条起…],"start":n,"gen","more","total","base"}`（一次最多 2000 条，`more:true` 表示还有；`start < base` 时从 base 给）。
  - `POST /api/session/<sid>/codex/<key>/ctl` `{"action":"steer|queue|interrupt|answer","text":"…","qid":"Q3"}` 或 `{"action":"approve","aid":"A1","decision":"accept"}`（§17.8）：
    200 `{"ok":true,"message":codexctl stdout 首行,"warning":含「注意」的那行或 null}`；400 参数不对；404 没有这个任务；409 `{"error":"Q3 已经回答过"}`（codexctl rc=3）；503 `{"error":…}`（没有 codexctl / agent 断开）；500 codexctl 失败（stderr 首行，≤500 字符）；409 `上一条操作还没返回`（同一任务的上一条超过 50 秒没返回）；504 codexctl 或 agent 超时（消息可能其实已投放，前端提示看面板确认）。
    同一任务的操作串行（上一条没返回不发下一条）；不做自动重试。
  - `POST /api/session/<sid>/codex/<key>/hide` `{"hidden": true|false}`（2026-12-03，用户：「结束了的 Codex 任务一直挂在托盘里删不掉」）：
    「从托盘列表移除」/ 撤销。**只改本程序自己的显示状态**，绝不删改服务器上 codexd 的任何文件、不调用 codexctl、不发任何 agent 操作。
    200 `{"ok":true,"hidden":{seq,total}|null}`；400 body 不对；404 没有这个任务（撤销时任务已不在但还记着 → 照样 200）；409 任务还没结束（只允许已结束 = status ∈ done/failed/stopped/blocked/lost，或不再跟踪 tracking=false 的任务，与前端 × 的显示条件一致）。
    变了就重发该任务的摘要（SSE，所有窗口同步；回放里的最新摘要也带 hidden）。
- **codex_hidden**（每个会话，`codextasks.Tracker.hidden`，sessions.json 的 `codex_hidden`）：`{task_key: {"seq": 移除时 last_seq, "total": 移除时 total}}`，最多 200 条（超了丢最早移除的），
  key 必须是 12 位小写 hex，读回时值不合法的丢掉。与任务对象无关：任务 reset（agent 重连后从头重读）、暂时不再关联、app 重启后都还在；摘要的 `hidden` 就是这里的值（原样，是否真的隐藏由前端判断，§17.5）。
  用 seq 而不用 gen：gen 是本机后端给任务对象的编号，agent 每次重连（首次发送 reset=true）、app 重启都会重新编号，用它会让已移除的任务每次重连后又冒出来；codexd 的 seq 在任务内严格递增、跨重读稳定。
- 手机远程口：`/api/session/<sid>/codex*` 允许 GET；POST ctl、POST hide 也允许（和发消息一样是用户的主动操作；hide 只改显示）。

### 17.5 前端（`static/codexdata.js` 纯函数 + `static/codex.js`；参考 T3 Code / Orca，见提交说明里的调研笔记）
- **Claude 时间线里的 Codex 任务卡**：summary.anchors 里的 Bash tool_use（主时间线和子代理抽屉都算）在原工具卡下方多一张卡（原命令仍可展开）：
  `[Codex 图标 + 状态点]  任务名  模型·effort 胶囊  一行实时动态  计时  ›`；点击打开 Codex 面板。实时动态 = 最近一条未结束命令「正在运行 pytest -q」/ 最近的说明或思考摘要标题 / `current`；结束后换成 `done` 摘要首句或错误。
- **托盘**：输入框上方，和子代理托盘并排的一个胶囊「Codex · 1 个等你回答 · 2 个在跑」（点的颜色 = 最差状态：等回答琥珀 > 出错红 > 在跑动画 > 完成绿），点开是任务列表（状态、任务名、模型·effort、一行动态 / 提问、年龄），点行打开面板。会话没有 Codex 任务时不显示。
- **从托盘列表移除**（2026-12-03）：已结束（`statusOf().ended`）或不再跟踪（`frozen`）的任务，托盘行右侧有 ×（title「从列表移除（只是不在这里显示，不影响 Codex 任务本身）」）；
  在跑 / 等回答 / 可能失联的任务**没有 ×**（免得以为 × 会停止 Codex）。一行 = `div.cx-titem[role=listitem]` 里并列两个按钮：主体 `.cx-tmain`（点了打开面板）与 `.cx-tx`（按钮里不能嵌按钮；两个都能 Tab 到、回车触发）。
  点 × → `POST …/hide {"hidden":true}` → 托盘不再列它（被移除的正好在 Codex 面板里打开着就关掉面板），右下角 toast「已从 Codex 列表移除「X」…」带「撤销」按钮（7 秒内可点，调同一接口 `hidden:false`；`dialogs.toast` 的第 4 个参数 `{action:{label,onClick}}`，不传时行为不变）。
  **是否隐藏**由纯函数 `codexdata.isHidden(summary)` 判断：`summary.hidden` 非空，且任务仍是 ended 或 frozen，且（有 seq 时）`last_seq === hidden.seq`（没有 seq 的旧 feed：`total <= hidden.total`）→ 隐藏；
  否则（有了新记录、feed 被替换使 seq 变小、又跑起来、在问、可能失联）→ 自动重新出现。比较的是记录序号 / 条数，不是时间戳（服务器与本机时钟可能有偏差）。
  托盘头部文字、列表、`trayModel` 只算没被隐藏的任务，全部隐藏时托盘整体不显示；「Codex 在问」钉卡、侧栏标记、后端 `meta.codex` 不变（它们只算在跑 / 等回答的任务，被隐藏的都已结束）。
  Claude 时间线里 Bash 卡下方的任务卡**保留**（是历史记录），从那里照常能打开面板；别的窗口移除了当前面板里的任务（SSE 摘要从「没隐藏」变成「隐藏」的那一下）也关掉面板，之后从任务卡打开的不受影响。
- **Codex 面板**（右侧抽屉，布局与子代理抽屉同一套：宽屏主区让出右侧、窄屏覆盖；与子代理抽屉互斥；Esc 关闭）：
  - 头部：任务名、模型 │ effort 胶囊（effort 直接写字：low / medium / high / xhigh，已知档位统一小写，其它原样；tooltip 写中文名，如「high（高）」）、状态（中文）+ 计时、上下文用量圆环（tokens.last / context_window，≥80% 黄、≥90% 红）、第几轮、工作目录（可复制）、「在 Claude 里定位」（滚到锚点卡片）。
  - 正文按轮分段：driver `turn_start` = 分隔线「第 n 轮 · 原因」+ 本轮输入（折叠）；commander 的 start / steer / queue / answer / interrupt = 右对齐气泡，署名「你」（by=用户）或「Claude（by）」，你的插话在送达（之后出现 `driver deliver`）前标「等 Codex 读到」；
    `agent_message` commentary = 灰色小字说明，final_answer = markdown 气泡；`reasoning` = 可折叠「思考」块，标题取第一个 `**粗体**`；`command_start`+`command_end`（按 item_id 配对）= 命令卡：命令（去掉 `bash -lc '…'` 外壳）、运行中转圈 / 退出码（非 0 红）/ 耗时，输出折叠（显示「已截断」）；
    `file_change` = 文件列表 + `+n −m`，diff 折叠；`tool_call`（工具全名在 `extra.name`：report_progress / ask_commander / report_done / wait_for_job，`extra.tool` 只是简写）report_progress = 进度行，wait_for_job = 「等作业 …」；`question` = 提问卡（见下）；`subagent` / `codex_subagent` 的记录缩进并标「子代理」；`done` = 完成卡（三句话摘要 + 改动文件）；`error` / `usage_limit` / `circuit_open` 红色系统行；`token_usage` 不成行（只更新圆环）；其它 = 灰色系统行。
  - 连续的命令 / 文件改动 / 工具调用合成一组「运行了 3 条命令、改了 1 个文件」（规则同 `static/toolgroups.js`）；本轮进行中尾部只显示一行实时动态 +「已运行 2m13s」；本轮结束后整轮折叠成「工作了 3m12s」，只露出最终回答、提问和完成卡（点开看全部）。
  - **输入框**（`can_ctl` 为真且任务未结束时可用；IME 组字时回车不发送）：Enter = **插话**（steer），⌘Enter = **排队**（queue），按住 ⌘ 时按钮文字实时变；输入框为空且 Codex 在跑时按钮 = **打断本轮**（interrupt；点了显示「正在打断…」直到本轮结束或 15 秒）。
    任务已结束 / 失联：输入框禁用并说明「任务已结束（状态），要继续请让 Claude 续接」。`can_ctl=false`：说明「服务器上没找到 codexctl，只能查看」。发送成功 toast「已插话：Codex 会在下一步之间读到」/「已排队：本轮结束后发给 Codex」，有 warning 就显示 warning；失败显示错误。
  - **提问**：有待答提问时，面板输入框上方是提问卡（问题、选项按钮（推荐的标「推荐」）、理由 / 影响、阻塞与否、「自己写答案」= 输入框进入「回答 Q1」模式，Enter 发 answer）；
    同时 Claude 主输入框上方钉一张小卡「Codex 任务 X 在问：……  [去回答]」。已被回答的提问显示「你回答了：…」/「Claude（Opus）回答了：…」（feed 里的 commander answer 记录）。
  - **审批**（2026-12-04，§17.8）：有待批请求时提问卡之前是审批卡；Claude 输入框上方的钉卡优先显示「Codex 任务 X 等你批准：……  [去处理]」。
  - 侧栏：会话 meta.codex.approvals > 0 时显示琥珀「Codex 等你审批」（优先于「在问」），否则 meta.codex.waiting > 0 时该会话行显示琥珀「Codex 在问」标记；running > 0 时显示小的 Codex 在跑标记（不影响现有排序和「在干活」判断）。
- 实现时的取舍（2026-12-03）：整轮折叠后**你和 Claude 发给 Codex 的气泡仍然显示**（用户最关心自己说了什么、送达没有）；托盘叠在子代理托盘下面、默认收起（并排会挤输入框）；提问卡的选项按钮点一下就发送（仍是用户点击，推荐项只加标签、绝不自动发）；失联（stale）的任务算「可能失联」（红），不算在跑；driver 的 info 记录不进分组；`turn_end` 的 actor 是 codex；插话「已送达」按 `driver deliver` 先后顺序匹配（deliver 记录没有带被送达消息的 seq，等 17.7 补）；焦点在 Codex 输入框里时 Ctrl+B / Ctrl+X 和弦不发给 claude 终端。
- 回放自测页（`static/dev/fixture.html`）继续全部通过；新增纯函数在 `tests/test_codex_ui.py`（node）里测。

### 17.6 测试
- `tests/test_codex.py`：登记表 / feed / state 解析（`fixtures/codex/` 真实样例：一个完成的任务、一个在等回答的任务）、增量读（半行、文件替换、截短、只读末尾 4 MB）、裁剪、关联规则（session id、`codexctl` 命令解析：cd、相对路径、`~`、heredoc 不算、变量放弃）、摘要字段、SSE 事件与回放、HTTP 路由（400/404/409/503）、
  ctl 用假 codexctl（核对 argv = `[codexctl, <action>, --by, 用户, <task_dir>, …]`、`@`/`-` 开头补空格、白名单之外的动作拒绝、超时）、红线（不读 homes/、不跟随软链接、不调用 wait 等）、fake 模式整套流程。
  从托盘列表移除：`TrackerTests.test_hidden`（只允许已结束 / 不再跟踪、seq + total、reset / removed 后仍记着、持久化格式校验与 200 条上限）、`SessionCodexTests.test_hide`（不发 agent 操作、SSE 与回放带 hidden、重复移除不重发、409 / 404 / 400、重启 SessionManager 后仍在、撤销、坏数据丢掉）、`ServerCodexApiTests.test_hide_route`（复数 / 单数别名、400 / 404 / 405 / 409 / 401）、`tests/test_remote_access.py` 放行。
- `tests/test_codex_ui.py`：codexdata.js 的纯函数（状态文案与优先级、effort 文字、命令外壳剥离、配对与分组、整轮折叠、实时动态、提问状态、插话「等 Codex 读到」判定、计时格式；
  `isHidden` 各分支（新记录、feed 被替换、gen 变了仍隐藏、只读了末尾仍隐藏、又跑起来、在问、失联、不再跟踪、没有 seq 时按条数）与 trayModel 只算没隐藏的任务）。
- 与真的**通用版** codexd 的契约（§17.8）：`fixtures/codex/generic_link/`（registry.jsonl、feed.jsonl、state.json、snapshots.json = A1 / A2 待批与 Q1 / Q2 待答时的 state 和当时 feed 的最后 seq、ctl_log.json = 本程序发的 codexctl 调用与结果）
  由 `python3 tools/gen_codex_generic_fixture.py` 重新生成（约 5 秒，可重复运行）：用 `plugins/codex-commander/codexd` 自己的 `install.sh` 装进临时 `HOME/.codexd`，真驱动 + codexd 自带的假 app-server（`tests/fake_appserver.py` 剧本），
  临时 HOME / CODEXD_HOME / CODEX_HOME / TMPDIR，macOS 上整个脚本在 sandbox-exec 里跑（禁止读写真实 `~/.codex`、`~/.codexd`，禁止写 `~/.claude`、`~/.claude.json`），不起真 Codex；产物脱敏（临时目录 → `/home/user`，主机名 / 用户名换掉，写出前扫描）。
  场景：Claude 会话 X（`CLAUDECODE=1`、`CLAUDE_CODE_SESSION_ID`）`codexctl start` → 命令审批 A1：先用带 CLAUDE 变量的环境调 approve（rc 2）→ 按本程序的 argv + `codex_ctl_env` 批准（rc 0）→ 再批（rc 3）→ 改文件审批 A2 → 用户打断（A2 失效，actor=driver）→ 用户排队 →
  requestUserInput 提问 Q1（用户答）→ ask_commander 提问 Q2（Claude 答）→ 用户插话（`-` 开头）→ done。codexd 改字段时重跑脚本再看测试。
  `RealGenericCodexdContractTests`（登记表 claude_session_ids 关联、两种 actor 的决定、expired、question 的 source、各快照的 pending_approvals / pending_questions、meta.codex 计数里 waiting_approval 算等你不算在跑、ctl_outcome 对 stdout 后缀与 rc 3）、
  `RealGenericCodexctlApproveTests`（用 install.sh 装进临时 HOME 的真 codexctl：codex_find_ctl / codexd_info 认出安装布局；真驱动 + 假 app-server 剧本出两个命令审批，codex_ctl_argv + codex_ctl_env 第一次 rc 0、再批 rc 3、带 CLAUDE 变量时 rc 2、非法决定 rc 2；只经 codexctl 与 state / feed 观察，不依赖请求 / 决定文件的位置）、
  `tests/test_codex_ui.py::TestApprovals.test_real_generic_codexd_feed`（审批卡 / 时间线文案、「你批准了」/「已失效」、Codex 提问标签、默认 by Claude、插话 / 排队按 extra.files 已送达）。没有 `plugins/codex-commander/codexd` 时（如开源导出不带插件）真 codexctl 那组跳过。
- 通用版 codexd / 审批 / 设置（§17.8）：`tests/test_codex_approval.py`、`tests/test_codex.py`（含 approve 的整套 fake 流程、拒绝与打断）、`tests/test_codex_ui.py::TestApprovals`、`tests/test_remote_access.py`（approve 与 GET codex/setup 放行）。
- 与真 codexd 的契约：`fixtures/codex/ccr_link/` 是用真 `codexctl` + 真 `codex_drive.py` + codexd 自带的假 app-server、临时 `CODEXD_HOME` 跑出来的任务（已脱敏；会话 X 执行 start 与指挥者插话、会话 Y 执行 show，再用本程序的 argv 发 `-` 开头的用户插话、`@` 开头的用户排队），`RealCodexdContractTests` / `test_real_codexd_feed_delivery` 锁定登记表合并的 `claude_session_ids`、commander 记录的 `file` / `decision_id`、deliver 的 `extra.files`。codexd 改字段时先在服务器上重跑同样的场景、更新这份 fixture。

### 17.7 codexd 侧配合（2026-12-03 已上线：codexd `plan.md` R10，报告 `~/tasks/codex_driver_20261203/p5_ccr_link/report.md`；本程序不依赖它也能工作）
1. `codexctl` 的任何子命令带任务时，若环境变量 `CLAUDE_CODE_SESSION_ID`（Claude Code 的 Bash 工具环境里有，子代理里也是父会话 id）是 UUID，就并进该任务的 `claude_session_ids`：在登记表追加一行（合并后的完整列表）；codexctl 写的 feed 记录 `extra.claude_session_id`。
2. `steer` / `queue` / `interrupt` 带 `--by 用户` 时：decisions.md 追加 `U<k> [第 r 轮 用户插话|用户排队|用户打断] <消息前 300 字>`（flock，与 D/S 条目同一套编号规则之外单独编号）；驱动送给 Codex 时前缀「[用户插话] 」/「[用户排队消息] 」，protocol.md 说明「以 [用户…] 开头的是用户本人的话，优先于指挥者」。
3. 驱动写的 `deliver` 记录在 `extra.files` 里带上送达的控制文件名（`steer-….md` / `queue-….md`，与 codexctl 写的 commander steer / queue 记录的 `extra.file` 对应），前端据此精确标「已送达」（没有这个字段时按先后顺序匹配）。

实际实现（codexd 侧）：
- 会话 id 取自 `CLAUDE_CODE_SESSION_ID`，必须是 UUID，统一小写；`codexctl wait` 的监督循环（自动续接 / 交接 / 标失联）不记。已记过的 id 不再追加行。
- `--by 用户` 的控制文件名带 `-user` 后缀（`steer-<时间>-user.md` / `queue-<时间>-user.md`），驱动据此加「[用户插话] 」/「[用户排队消息] 」前缀，不再叠加「[指挥者…] 」；commander 记录的 `extra.decision_id` = `U<k>`。本程序发的消息以 `@` / `-` 开头时补的那个空格，驱动送达前与写 U 条目前都会去掉。
- protocol.md 的说明：「[用户插话]」「[用户排队消息]」开头的是用户本人的话，优先于指挥者，与 task.md 冲突时按用户的话做，插话以最新一条为准，这两点在汇报里注明（只对新开的 Codex 会话生效，续接的旧会话没有这条）。
- 排队送达是 `log_kind: queue` 的 deliver 记录，每个控制文件一条，`extra.files` 只有一个文件名。

### 17.8 通用版 codexd：本机会话、审批、设置（2026-12-04，`ccr/codexsetup.py`、`static/codexsetup.js`）
用户需求：codexd 做成通用版（Claude Code 插件 `codex-commander`，本机 Mac 和服务器都能装），本机会话里 Claude 指挥 Codex 时同样能看、能插话；Codex 的沙箱与审批**跟随用户自己的 Codex 配置**，Codex 需要批准时由**用户在 CC Remote Chat 的 Codex 面板里点**——Claude 和驱动都不能代批。服务器上原版 codexd（`~/slurm_jobs/codexd`）保留，两种都要认。
- **两种 codexd**（契约见 §17.1，FEED_VERSION=1 不变）：通用版装在 `~/.codexd/app/<版本>/`，`~/.codexd/bin/codexctl` 是指向 `~/.codexd/app/<版本>/codexctl` 的软链接，`CODEXD_HOME` 默认 `~/.codexd`；原版没有审批记录。codexctl 的查找顺序见 §17.0。
- **本机会话**：本机 agent 与服务器 agent 是同一份代码，CodexWatcher / codex_ctl 照常工作；本机 agent 的环境走 `agent_link.local_env()` 白名单，PATH = 系统默认、**不带** `CODEXD_HOME`，所以本机只认默认的 `~/.codexd`（自定义 `CODEXD_HOME` 的本机安装看不到）。
  装好的 codexctl 是个 sh 薄封装：用安装时固定的 python3（`app/<版本>/python.path` 里的绝对路径，不靠调用方 PATH），没设 `CODEXD_HOME` 时按自己的安装位置推出来——所以本机 agent 用系统 PATH 调它没问题。
- **审批的 feed / state**（codexd 写，本程序只读）：
  - 请求：`{"actor":"codex","kind":"approval","text":"Codex 想运行命令：…","extra":{"aid":"A<n>","method":…,"command"?,"cwd"?,"reason"?,"changes"?:[{"path","kind"}],"diff"?,"permissions"?,"message"?,"approval_kind"?,"decisions":[…],"item_id"?,"thread_id","from_subagent"?:true}}`。
    实测（2026-12-04，`fixtures/codex/generic_link`）：子代理线程的请求 actor 仍是 `codex`，只多 `from_subagent:true`（主线程的不写这个键 → 本程序当 false）；空值的键不写；
    命令审批多 `approval_kind`（`command`，0.171 还可能是 `humanCommand` / `writeStdin`；本程序按 method 分类，不依赖它）；`decisions` 是**该请求**可选的决定——命令 / 文件审批是 accept / acceptForSession / decline / cancel 的子集，0.171 带 `availableDecisions` 时按它收窄，要填字段的 MCP elicitation 只有 decline / cancel；本程序的按钮只按 decisions 生成。
  - 决定：用户的 `{"actor":"commander","kind":"approval_decision","text":"A1 accept","extra":{"aid","decision","by":"用户","decision_id":"U<n>"}}`（codexctl approve 写，同时 decisions.md 记 U 条目）；
    失效 `{"actor":"driver","kind":"approval_decision","extra":{"aid","decision":"expired","by":"驱动","reason"}}`（Codex 撤回 / 本轮结束或被打断 / 驱动重启 / stop）。本程序不看 actor，只看 kind + `extra.aid`；有决定（含失效）的请求一律不再待批。
  - state.json：`pending_approvals:["A1",…]`，有待批时 `status:"waiting_approval"`（codexd 把它算作「活动」状态；本程序算「等你」，见下）；
    `requestUserInput` 以 `kind:"question"` + `extra.source:"requestUserInput"`（另有 `header`、`option_details`、`is_other`、`is_secret`）出现，答案仍用 `codexctl answer`；ask_commander 的提问没有 `source`。
  - `codexctl approve` 成功：退出码 0，stdout「已投放 <决定文件路径>，记为 decisions.md U<n>」（决定文件的位置是 codexd 的内部细节，本程序不读也不预检；只取首行当消息，toast 不显示它）；已决定 / 已失效 3；决定不在可选范围、`--by` 不是用户、环境里有 `CLAUDECODE` / `CLAUDE_CODE_SESSION_ID` / `CLAUDE_CODE_ENTRYPOINT` 时 2。
  - 默认 `--by`：通用版 `Claude`，原版 `Opus`；前端 `byLabel` 把 `Claude` 显示成「Claude」（不写成「Claude（Claude）」）。
- **后端**（`codextasks.Task`）：`pending_approvals()` = state 的列表去掉 feed 里已有决定的（审批编号任务内唯一、决定不可改，所以不比较时间——state 的 updated_at 只到秒）；state 没有这个字段、或 status=waiting_approval 而列表为空时按 feed（有请求没决定）推；任务已结束恒为 `[]`。每条 `{aid, method, text, command, cwd, reason, changes, diff, permissions, message, decisions（只留合法名字）, thread_id, from_subagent, asked_at}`（字段固定，取不到为 null）。
  摘要的 `pending_questions` 每项多一个 `source`（`"requestUserInput"` 或 null）。通知正文里的命令去掉 `bash -lc '…'` 外壳（`codextasks.strip_shell`，与前端 `stripShell` 一致）。
  `waiting_approval` 属于「未结束」；`meta.codex.approvals` = 待批请求数（未失联、未结束的任务），`waiting` 也包含等审批；`meta.codex.attn` = 最早的一条待处理（审批优先）`{kind:"approval"|"question", task_id, text}`。
- **ctl `approve`**：`POST …/codex/<key>/ctl {"action":"approve","aid":"A1","decision":"accept"}`。后端核对：aid 格式；该请求此刻待批（已决定 / 已失效 → 409「A1 已经决定过或已失效」，不认识 → 404）；decision 必须在**该请求**的 decisions 里（否则 400）；
  agent 只复核登记表与会话关联，不预检决定文件（见 §17.0）；codexctl 退出码 3 → 409、2 → 500。成功 toast「已批准 A1：…」。手机远程口放行（用户的主动操作）。
- **前端**：
  - 状态 `waiting_approval` 显示「等你审批」（琥珀，与「等回答」同级，排在最前）；托盘「N 个等你审批」；实时动态「等你批准：…」。
  - 面板输入框上方（提问卡之前）是**审批卡**：标题按 method（要执行命令 / 要改文件 / 要权限 / MCP 要你确认 / 其它原样）+ A 编号、命令（`bash -lc` 外壳剥掉）与 cwd、文件列表 + diff 折叠、permissions（JSON）、MCP message、理由；按钮由 `codexdata.approvalButtons(decisions)` 生成：accept=批准（主按钮）、acceptForSession=本会话都批准、decline=拒绝、cancel=拒绝并打断本轮（红框），未知值原样显示；去重；**只由用户点击发送，绝不自动发**（只有一个选项也一样；键盘长按的重复事件忽略）。卡片底部写「只有你能批准：Claude 和驱动都不会替你点」。
  - 时间线里的审批行：「Codex 要执行命令 A1」+ 一行内容 + 结果「等你批准（在下方的审批卡里处理）」/「你批准了」/「你拒绝了」/「Claude（by）批准了」/「已失效」（决定记录先到也能对上）。
  - Claude 输入框上方的钉卡优先显示审批：「Codex 任务 X 等你批准：…  [去处理]」（琥珀，点了打开面板并滚到那张审批卡）；侧栏行「Codex 等你审批」（琥珀，优先于「Codex 在问」）。
- **Codex 自动审查与沙箱 / 审批策略**（真 Codex 冒烟后补，2026-12-04）：
  - feed：用户自己的 Codex 配置里 `approvals_reviewer = auto_review` 时，越权操作由 Codex 自带的自动审查直接批准 / 拒绝，驱动收不到 requestApproval，只记 `{"actor":"codex"|"codex_subagent","kind":"auto_review","text":"自动审查已批准：运行 …","extra":{"status":"inProgress|approved|denied|timedOut|aborted|…","command"?,"changes"?:[{"path","kind"?}],"target"?,"protocol"?,"tool"?,"permissions"?,"reason"?,"process_id"?,"cwd"?,"rationale"?,"risk"?,"user_authorization"?,"action_type"?,"review_id"?,"item_id"?,"thread_id","decision_source"?}}`（item/autoApprovalReview/started 与 completed 各一条，同一个 `review_id`；两条通知在 Codex 0.163 / 0.171 都标 [UNSTABLE]，驱动解析失败只记 `status:"unknown"`，本程序显示「Codex 自动审查（unknown）」）。
  - 面板时间线（`codexdata.reviewInfo` + `codex.js reviewEl`）：一行系统记录，同一 `review_id`（没有就 `item_id`）的 started → completed 合成同一行；文字「Codex 自动审查已批准：<做什么>」（做什么 = 驱动 text 冒号后面的部分，没有就按 command / changes 拼）；批准 = 中性色 + 绿色盾牌图标，拒绝 = 红底「已拒绝」，超时 / 中止 = 黄，审查中 = 转圈，未知状态原样写在括号里。有细节时整行可点、展开 理由 / 风险（low/medium/high/critical → 低/中/高/严重，后附原值）/ 命令 / 文件 / 网络 / 工具 / 申请理由 / 权限 / 目录 / 用户授权。一轮结束后批准的跟工作过程一起折叠（折叠行写「自动审查 N 次」），**被拒绝的仍露出来**。auto_review **不算待处理**：不进 pending_approvals、不改状态 / 计数 / 托盘 / 侧栏，不响提示音、不发系统通知。
  - state.json 的设置分两组（键名照 codexd）：**实际生效值** `effective_sandbox`（如 `readOnly` / `workspaceWrite`）/ `effective_network_access`（bool）/ `effective_approval_policy`（granular 对象存成紧凑 JSON）/ `effective_approvals_reviewer`——驱动每次开 / 续接会话时按 thread/start、thread/resume 的响应重写；**显式指定值** `sandbox` / `approval_policy` / `approvals_reviewer`——只有用户 `codexctl start --sandbox/--approval/--approvals-reviewer` 显式给了才有（没给 = 沿用 Codex 配置）。agent 原样转发这七项（`CODEX_STATE_KEYS`）；摘要（`codextasks.policy_fields`）用同样的键名给出（字符串 ≤100 字；对象 / JSON 取 `type` 或第一个键名，如 `granular`；network_access 只认 bool），没有就是 null。原版 codexd 没有这些字段 → 全是 null。
  - 面板头部 chip（`codexdata.policyChip`）：**只看 effective_***（没有就不显示，包括只有指定值、驱动还没开会话的时候和原版 codexd）。盾牌图标 +「沙箱 · 审批 · 审查者」的中文名，如「工作区可写 · 需要时请求 · 自动审查」；沙箱 readOnly / workspaceWrite / dangerFullAccess / externalSandbox（连字符写法同）= 只读 / 工作区可写 / 完全访问 / 外部沙箱，审批 untrusted / on-failure / on-request / never / granular = 不信任时请求 / 失败时请求 / 需要时请求 / 从不请求 / 细粒度，审查者 user / auto_review = 你审批 / 自动审查；不认识的值原样显示；只显示有值的项。tooltip 写原值（「实际生效（Codex 返回）」+ 沙箱 / 审批策略 / 审批者 / 联网：允许 | 不允许）与「启动时指定：…」或「启动时没有指定，沿用你的 Codex 配置」。fake 演示（§17.6）的 state 带 effective_* 演示这个 chip（工作区可写 · 需要时请求 · 你审批）。
- **待处理**（§12 / §12.1 / §15）：「Codex 等你审批」与「Codex 在问」都算该会话需要你处理——侧栏待处理行、窗口标题 / 程序坞角标计数（`sessrow.needsYou` 看 `meta.codex.waiting/approvals`，Claude 已退出也算）、提示音（`Notifier.codex_attention`：与「需要操作」同一个声音、同一组开关和全局间隔；审批 0.8 秒确认，提问等 15 秒仍没被回答才响——Claude 通常会先答）、系统通知（后端确认后记 `attn_at` + `meta.attn_kind="codex"`，通知正文「Codex 等你审批（任务）：…」/「Codex 在问（任务）：…」）。同一个 A<n> / Q<n> 只提醒一次；首次加载 / reset 时已有的待处理当基线，不响。
- **防休眠**：本机会话的 Codex 在跑算在干活，服务器的不算（§12.2）。
- **设置「Codex 协作」**（`static/codexsetup.js`，设置弹窗里自动归档之后）：说明 + 折叠的「安装状态与安装说明」。**第一次展开时**才 `GET /api/codex/setup?where=local|server`（host 为空时只有本机），不轮询，有「重新检查」。
  - 后端 `ccr/codexsetup.py`（只读，同一份 SCRIPT：本机在进程里调用，服务器经 ssh `python3 -I -`）：codexd 只 lstat / readlink `~/.codexd/bin/codexctl`（**不执行**）→ 指向 `app/<版本>/codexctl` 的软链接、或至少有 `~/.codexd/app/` → `{kind:"generic", version: 链接目标里的版本或 null, broken}`，其它形式的 `~/.codexd/bin/codexctl` 当原版；没有就看原版 `~/slurm_jobs/codexd/codexctl` 可执行 → `{kind:"original"}`；都没有 → `{kind:"none"}`（显示「通用版 X」/「原版」/「未安装」）。
    Codex CLI：在登录交互 shell 里跑一次 `codex --version`（本机 = 用户的 $SHELL `-l -i -c`、环境同本机会话；服务器 = `bash -l -i -c`），stdin=/dev/null、新进程组、10 秒超时整组杀掉 → `{found, version, error}`。fake 模式用 fake HOME、不运行 codex（演示值）。手机远程口放行这个 GET。
  - 安装说明：三条在 claude 里输入的命令（`codexdata.INSTALL_STEPS`），每条有「复制」按钮（`copyText`；测试里换成桩，绝不碰真剪贴板）。本程序**不读** `~/.claude` 下的插件信息、**不替用户执行**这些命令。
