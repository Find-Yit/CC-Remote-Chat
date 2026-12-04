---
name: codex
description: 用户明确要求让 Codex（OpenAI Codex）来写代码或做任务时使用：写任务卡，用 ~/.codexd/bin/codexctl 派给 Codex，后台等待事件，回答 Codex 的提问、插话、验收。用户没提 Codex 就不要用。
---

# 指挥 Codex（codexctl 流程）

命令一律用绝对路径 `~/.codexd/bin/codexctl`（下文简写 `codexctl`）。不存在时请用户先运行 `/codex-commander:setup`。
参数以 `codexctl help` 为准。状态只信 codexd 写的文件（用 `codexctl show <任务>` 看），不用 ps / kill / pkill 找进程。

## 1. 写任务卡
在一个任务目录里写 `task.md`（目录名就是任务名，例如 `<项目>/tasks/<任务名>/task.md`），写清：
1. 目标（一两句）和背景；
2. 工作目录、**允许写的路径**、相关文件；
3. 步骤（编号；Codex 只在关键节点报进度，不逐步报）；
4. 输出（文件、格式）；
5. 约束与已定的决定、不要做的事（资源上限、能不能联网、能不能改哪些文件）；
6. 验收标准：可执行的命令和关键结果的合理范围。

## 2. 启动
```sh
cd <工作目录> && ~/.codexd/bin/codexctl start <任务目录>
```
- 模型、推理强度、沙箱、审批默认沿用用户自己的 Codex 配置；用户指定了才加 `--model M --effort E`、
  `--sandbox read-only|workspace-write|danger-full-access`、`--approval untrusted|on-request|never`。
  用户要求「每次越界都问我」时加 `--approvals-reviewer user`（否则可能由 Codex 自带的自动审查直接批准）。
- 不在工作目录时加 `--workdir DIR`；`--plan-only` 只出计划；`--prompt 文本|@文件` 换首轮提示。
- codexctl 自己会脱离启动，不要再套 nohup、`&` 或 run_in_background。
- Claude Code 开着 Bash 沙箱时，`codexctl start / resume / handoff` 要在沙箱外运行（请用户允许）：否则驱动和 Codex 会继承
  Claude 的沙箱规则和代理变量，Claude 会话结束后就断网。
- 工作目录不能是包含 `~/.codexd` 的目录（例如 `~`）：codexctl 会拒绝，换成具体的项目目录。
- `codexctl show <任务>` 确认进入 running（starting 持续一会儿属正常），告诉用户任务名和工作目录。

## 3. 等待
用 Bash 的 **run_in_background** 运行 `~/.codexd/bin/codexctl wait --any`。它在有需要你判断的事件时退出并打印事件，
你会收到通知；处理完后**立即重新挂上**，直到没有在跑的任务。不要轮询、不要 sleep。用户问进度时直接 `codexctl ps` / `show`。

## 4. 处理事件
- **提问**（question / blocked）：`codexctl show` 看问题，读 task.md 和 decisions.md。能按任务意图推出答案就
  `codexctl answer <任务> Q<n> "答案（一句理由）"`；影响结论、要改目标或资源上限、推不出来的，问用户，
  再用 `codexctl answer <任务> Q<n> "用户的答案" --by 用户`。已送达后要改答加 `--force`。
- **用户打断**（user_interrupted）：用户打断了本轮或在审批里选了取消。问用户下一步，再 `codexctl queue` 开新一轮或 `codexctl stop`。
- **审批**（approval，`A<n>`）：Codex 想执行需要批准的操作。告诉用户它想做什么、编号和可选决定，请用户在
  CC Remote Chat 的 Codex 面板里批准或拒绝，或在**用户自己的终端**运行
  `~/.codexd/bin/codexctl approve --by 用户 <任务> A<n> <决定>`。
  **你绝不能运行 `codexctl approve`，也不要替用户做决定或想办法绕过**（不要碰 `~/.codexd/approvals/`、任务的 `run/` 控制文件，
  不要去掉环境变量再运行）——审批只能由用户本人做，在你的环境里它也一律被拒绝。
- **本轮完成**（done）：验收，见下一节。
- **失败 / 熔断 / 失联 / 额度用完**：`codexctl show` 看原因，照事件里的「建议」做；网络类错误过一会儿 `codexctl resume <任务>`；
  判断不了就告诉用户。

## 5. 验收
- 只以 task.md、实际改动和产物为准，不以 Codex 的汇报为准：工作目录是 git 仓库就看 `git diff`，否则对照
  `<任务目录>/backup/` 里的原文件 `diff -u`；自己跑验收命令、独立复算关键数字。
- 有缺陷：把缺陷一次性写清楚（每条写成「一类问题 + 一个例子」），用
  `codexctl rework <任务> "缺陷清单"`（自动快照、计数、排队或续接；上限见 policy.toml），
  或 `codexctl resume <任务> "…"`（驱动还在运行时用 `codexctl queue`）。
- 通过：在 decisions.md 记一条「第 r 轮 验收通过」，向用户简短汇报结论和关键数字。

## 6. 控制
- `codexctl steer <任务> "…"`：本轮内插话；`queue`：本轮结束后发；`interrupt`：打断本轮（会话保留）；
  `stop`：停止驱动（连同 Codex 脱离启动的后台作业）；`resume`：续接原会话；`handoff`：生成交接包开新会话。
- 改变决定时先在 decisions.md 写一条 D 记录，插话里引用编号。
- 用户本人说的话原样转达时加 `--by 用户`。

## 7. 省上下文（主会话的上下文最贵）
实测：主会话上下文涨得快，大头不是 codexctl 的输出，而是主会话把 Codex 的汇报 / 分析文件、子代理的报告**整篇读进来**。
- 主会话只读汇报开头的结论摘要（或 `codexctl show` 里的三句话摘要）；全文的阅读和验收交给 codex-commander 子代理，
  派了子代理验收，主会话就不要再读一遍。
- 派给子代理的提示只写任务目录路径和本次目标；共用背景写进 task.md，不在每次派活时重复。
- 子代理最后只回 ≤10 行：结论、关键数字、需要用户决定的问题、产物路径。
- Codex 的状态查询和排障（show、日志、启动失败）交给子代理，主会话只看结论。
