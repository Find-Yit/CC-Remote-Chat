# codexd（通用版）

让 Claude Code 指挥 OpenAI Codex 干活的小驱动：每个任务一个后台驱动进程，经官方 `codex app-server`
（JSON-RPC over stdio）一轮一轮地跑 Codex，把过程写成文件；Claude 用 `codexctl` 派活、回答提问、插话、验收。
只用 Python 标准库（3.9+），macOS / Linux 通用；有 Slurm 时额外支持等作业和作业迁移后的续接。

## 安装

在 Claude Code 里依次运行：

```
/plugin marketplace add Find-Yit/CC-Remote-Chat
/plugin install codex-commander@cc-remote-chat
/codex-commander:setup
```

或手动：

```sh
sh install.sh            # 复制到 ~/.codexd/app/<版本>/，~/.codexd/bin/codexctl 指过去（原子替换，旧版本目录保留）
sh install.sh --status   # 只检查：python3、codex 版本（最低 0.163）、已装版本与它用的 python3、原版占用、CODEX_HOME 文件系统、Slurm
```

之后一律用绝对路径 `~/.codexd/bin/codexctl …`（不改 PATH）。`CODEXD_HOME` 可改全局目录（默认 `~/.codexd`；
装好的 codexctl 没设 `CODEXD_HOME` 时按自己的安装位置推出）。安装只写 `$CODEXD_HOME`，不碰 `~/.claude*`、`~/.codex*`、shell 配置。

**固定解释器**：setup 选定一个 ≥3.9 的 python3，把绝对路径记进 `app/<版本>/python.path`；装好的 `codexctl` 和它拉起的驱动
只用这个解释器，不看调用方的 PATH（CC Remote Chat 本机 agent 调用时 PATH 只有系统目录）。查找顺序：`$CODEXD_PYTHON`
→ 登录 shell（`$SHELL -l`）PATH 里的 python3 → 当前 PATH → `/opt/homebrew/bin`、`/usr/local/bin`、python.org 安装位置
→ macOS：`xcode-select -p` 成功且开发者目录里有 python3 时用那个（记 `<开发者目录>/usr/bin/python3`）；Linux：`/usr/bin/python3`。
macOS 没装命令行工具时 `/usr/bin/python3` 是一运行就弹系统安装窗口的占位程序，codexd **绝不运行它**（落到 `/usr/bin/` 的候选
一律改走上面的 xcode-select 判断）；找不到就报错并说明三种装法（`xcode-select --install`、Homebrew、python.org）。
记下的解释器没了（例如卸载了 Homebrew 的 python），codexctl 报错让你重新 setup，不会退回 PATH 里的 python3。
记的是找到时的路径、不解析软链接（Homebrew 升级小版本后 `/opt/homebrew/bin/python3` 仍然有效）。
pyenv / asdf / mise 的 shim（路径里有 `/shims/`）不直接记、也不运行：用版本管理器自己的 `which python3` 查出真解释器再判断
（shim 按当前目录选版本；选到 system 时在没装命令行工具的 Mac 上会运行占位程序）。

**不和原版 codexd 共用目录**：`$CODEXD_HOME` 已被原版 codexd（代码放在别处、直接拿 `~/.codexd` 放数据的那种）使用时，
setup 拒绝安装（`--status` 也标 ✗），因为登记表 `registry.jsonl`、`events.jsonl`、`wait.cursor` 都是全局唯一的，两个版本会互相干扰。
判断条件：有 `sqlite_template/`（只有原版会建）；或者没有 `app/`（通用版安装时一定先建它）却有 `registry.jsonl`、`events.jsonl`、
`events.seq`、`wait.cursor`、`homes/`、`bin/codexctl` 之一。只有 `policy.toml` / `protocol.local.md` 不算。
要换成通用版：先用原版停掉所有任务，把原目录改名备份，再运行 setup。

## 和 Codex 的关系（尽量「官方」）

- clientInfo 如实写 `codexd`；`initialize` 打开 `experimentalApi`；app-server 只加 `-c thread_unload_delay_secs=0`。
- 注入的只有：`developerInstructions`（工作协议 `protocol.md`，按有没有 Slurm 生成）、四个 dynamicTools
  （ask_commander / report_progress / report_done / wait_for_job）、每轮的 `additionalContext.codexd_round`。
  每次模型调用都要带上这些，所以规则只在协议里写一份，工具描述不重复；report_progress 只在关键节点报、可与其它工具同一步调用，
  汇报正文经 report_done 交给驱动写（不另写文件），小任务的调用次数因此少一半左右。
- **模型、推理强度、推理摘要、沙箱、审批、审批审查者**默认全部沿用你自己的 Codex 配置（`~/.codex/config.toml`）。
  只有 `codexctl start` 显式给了 `--model/--effort/--sandbox/--approval/--approvals-reviewer` 才传（`--approvals-reviewer`
  → thread/start 的 `approvalsReviewer`：`user` 每次越权都问用户，`auto_review` 交给 Codex 自带的自动审查）；这几项记进
  state.json（`sandbox` / `approval_policy` / `approvals_reviewer`），续接 / 交接时沿用。thread/start、thread/resume 响应里
  实际生效的值原样记在 `effective_sandbox`（如 `readOnly`）/ `effective_network_access` / `effective_approval_policy` /
  `effective_approvals_reviewer`，`codexctl show` 显示。
  `policy.toml` 的 `[feed] reasoning_summary` 显式设置时才在 turn/start 传 `summary`。
- 状态库用 Codex 默认的（不设 `CODEX_SQLITE_HOME`）。只有 CODEX_HOME 在网络盘（nfs / smb / afp / webdav / lustre…）上时，
  才给每个任务一个空的 `$CODEXD_HOME/homes/<任务>/sqlite` 作 `CODEX_SQLITE_HOME`（不复制任何东西）。
  Linux 上宁可多给：只有确定是本地盘的类型（ext4 / xfs / btrfs / zfs / tmpfs / overlay …）才算本地，fuse / fuseblk /
  认不出 / 取不到类型的一律按网络盘处理（有 `/proc/self/mountinfo` 时读它拿带子类型的 `fuse.sshfs` 之类）。
  codexd 绝不读、写、复制 CODEX_HOME 里的文件。
- 驱动和 app-server 的环境去掉 `CLAUDECODE`、所有 `CLAUDE_CODE_*` 和其它父代理会话变量（列表见 `common.PARENT_AGENT_ENV_KEYS`）；
  默认不加任何线程数之类的变量，需要的写进 `policy.toml` 的 `[env]`。
- `$CODEXD_HOME/protocol.local.md` 存在时原样附在工作协议后面（例如你自己的代码规范）；codexd 只读它。

## 审批与提问

- Codex 发来审批请求（`item/commandExecution/requestApproval`、`item/fileChange/requestApproval`、
  `item/permissions/requestApproval`、`mcpServer/elicitation/request`）时，驱动扣住请求，写一条 feed 记录
  `kind:"approval"`（`extra.aid` = `A<n>`），state 里 `pending_approvals`、`status:"waiting_approval"`，并发唤醒事件 `approval`。
  **只等用户决定，绝不自动批，没有超时。**
- 用户的 Codex 配置是 `approvals_reviewer = auto_review` 时，越权操作由 Codex 自带的自动审查直接批准 / 拒绝，驱动收不到
  审批请求；驱动把 `item/autoApprovalReview/started|completed` 写成 feed 记录 `kind:"auto_review"`（一行摘要，如
  「自动审查已批准：写入 hello.txt」；`extra.status` 原样 inProgress / approved / denied / timedOut / aborted，另有
  `action_type`、`command`、`cwd`、`changes[{path,kind}]`、`rationale`、`risk`、`user_authorization`、`review_id`、
  `item_id`、`thread_id`，空的不写）。只记录，不代批、不改设置。这两条通知在 0.163 / 0.171 都标 [UNSTABLE]，解析失败也只记一条
  `status:"unknown"`。
- 审批的权威文件在任务目录之外：`$CODEXD_HOME/approvals/<任务键>/A<n>.request.json`（请求）和 `A<n>.json`（决定），
  任务键 = `<任务目录名>-<真实路径 sha1 前 10 位>`。任务目录一般在 Codex 可写的工作目录里，决定文件要是放在 `run/` 下，
  沙箱里的 Codex 就能自己批自己。`run/approvals/A<n>.request.json` 只是给人看的镜像，驱动和 codexctl 都不信它；
  驱动还会核对决定文件的 `by` 必须是「用户」、决定必须在它内存里记的可选范围内。
  工作目录包含 `$CODEXD_HOME`（例如工作目录是 `~`）时 codexctl 拒绝启动（退出码 2），因为那样沙箱挡不住。
- 用户决定：在 CC Remote Chat 里点，或在自己的终端运行
  `~/.codexd/bin/codexctl approve --by 用户 <任务> A<n> <accept|acceptForSession|decline|cancel>`。
  在 Claude Code 的工具环境里（有 `CLAUDECODE`、`CLAUDE_CODE_SESSION_ID` 或 `CLAUDE_CODE_ENTRYPOINT`——Claude Code
  给 Bash 工具设的变量）运行一律拒绝（退出码 2），Claude 不能代批；用户自己 export 的 `CLAUDE_CODE_USE_BEDROCK` 之类配置变量不影响。
  已决定或已失效：退出码 3；决定不在该请求的可选范围：退出码 2。
- 请求失效（Codex 撤回、本轮结束 / 被打断、app-server 重启、驱动退出或重启）时写 `approval_decision`，
  `decision:"expired"`、`by:"驱动"`。作废和用户决定争同一个原子占位（决定文件，谁先建谁算）：用户先占到的，
  驱动不写作废、照常把用户的决定回给 Codex；驱动先占到的，`codexctl approve` 退出码 3。
- 用户打断本轮（`codexctl interrupt --by 用户`）或在审批里选了 cancel：本轮结束后发唤醒事件 `user_interrupted`，
  指挥者的 `wait --any` 会醒来去问用户下一步。
- 要填表的 MCP 请求只能拒绝 / 取消；不需要填任何字段的表单可以接受。
- Codex 的官方提问 `item/tool/requestUserInput` 当作提问（Q 编号，`source:"requestUserInput"`），
  用 `codexctl answer` 回答，和 ask_commander 一样；保密问题（isSecret）的答案不写进 decisions.md，feed 里遮住。

## 长作业

工作协议里给 Codex 的是带固定解释器的完整命令（`<python3 绝对路径> <app 目录>/codexd-detach --log 日志 -- 命令…`，
不要直接执行 `codexd-detach`，那会走 PATH 里的 python3）。它脱离启动长命令（不依赖 `setsid` 命令，macOS 也能用）、打印进程号，
Codex 再调用 `wait_for_job(kind=pid)` 交给驱动等。环境变量 `CODEXD_TASK_DIR`（驱动只给 app-server 设）让 codexd-detach 把作业登记到
`<任务>/run/detached/<pid>.json`，`codexctl stop` 按进程组一并结束这些作业。

**沙箱**：在 Codex 的沙箱里 codexd-detach 拒绝运行（退出码 3），并告诉 Codex 申请在沙箱外运行（用户审批）。原因（待真机确认）：
- Linux：Codex 0.163 / 0.171 用 bubblewrap 跑沙箱里的每条命令，带 `--unshare-pid --die-with-parent`（`linux-sandbox/src/bwrap.rs`），
  命令一结束 PID 命名空间就没了，里面脱离出去的作业全被内核杀掉，打印的进程号也只在命名空间里有效。
  识别：驱动把自己的 PID 命名空间（`/proc/self/ns/pid`）作为 `CODEXD_PIDNS` 传给 app-server，codexd-detach 发现不同就拒绝。
- macOS：Seatbelt 没有 PID 命名空间，`setsid` 出去的作业不会随命令被杀，但会一直受沙箱限制（写不了工作目录外、常常不能联网）。
  识别：Codex 在 Seatbelt 下设 `CODEX_SANDBOX=seatbelt`；沙箱禁网时设 `CODEX_SANDBOX_NETWORK_DISABLED=1`。

## 进程与存活判定（不依赖 /proc）

- 驱动由 codexctl 以新会话启动（自成进程组）；app-server 也自成进程组。stop 时按进程组 TERM→KILL：驱动、app-server、
  它们的子孙，以及登记过的后台作业。
- 存活：先查 `run/.driver.lock` 的 flock（驱动运行期间一直持有，同一台机器上最可靠），再核对 pid + 启动时间
  （macOS 读内核进程表，Linux 用 `ps -o lstart=`，没有 ps 时可选地读 `/proc/<pid>/stat`；允许 ±2 秒误差），最后才看开机标识。
  stop 以「锁仍被持有 或 启动时间吻合」判断驱动还在，不会因为校时把还活着的驱动当成已退出。
- 开机标识：macOS `sysctl kern.bootsessionuuid`（每次开机一个 UUID，不随校时变），Linux 内核 boot_id。
- Linux 上 app-server 设了 `PR_SET_PDEATHSIG`（驱动被 SIGKILL 也不留孤儿）；macOS 没有它，靠 app-server 在 stdin 关闭后退出。

## 文件

```
$CODEXD_HOME/  registry.jsonl  events.jsonl  events.seq  wait.cursor  policy.toml  protocol.local.md（可选）
               app/<版本>/  bin/codexctl → app/<版本>/codexctl  homes/<任务>/sqlite（仅网络盘）
               approvals/<任务键>/{A<n>.request.json, A<n>.json}（审批的权威文件）
<任务目录>/    task.md  decisions.md  run/{state.json, feed.jsonl, events.log, progress.log, driver.log, raw/,
               questions/Q<n>.json, answers/Q<n>.json, approvals/A<n>.request.json（镜像，只给人看）,
               ctl/, detached/<pid>.json, codex_report.r<n>.md, handoff.r<n>.md}
```

feed.jsonl 的格式（FEED_VERSION=1）与原版兼容，只新增了 `approval` / `approval_decision` / `auto_review` 三种记录和若干 extra 字段。

汇报：Codex 把汇报正文放进 `report_done` 的 `report` 参数（markdown），由驱动写成 `run/codex_report.r<n>.md`——Codex 不写
`run/` 下任何东西，只读沙箱下也不会因为写汇报多一次审批。兼容：旧版驱动开的会话（state 里没有 `report_protocol: 2`）
工具定义里没有 `report`，仍按旧做法让 Codex 自己写文件；`report_path` 给了且文件存在照旧复制。
`codexctl help` 看全部子命令；测试：`tests/run_tests.sh`（假 app-server，HOME / CODEXD_HOME / CODEX_HOME 都是临时目录）。
