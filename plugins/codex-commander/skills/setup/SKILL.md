---
name: setup
description: 安装或升级 codexd（让 Claude 指挥 Codex 的本地驱动，命令 ~/.codexd/bin/codexctl），并检查 python3 与 Codex CLI。
disable-model-invocation: true
---

# 安装 / 升级 codexd

用 Bash 运行下面这一条命令（只写 `~/.codexd`；不写 `~/.claude*`、`~/.codex*`，不改 PATH 和 shell 配置）：

```sh
sh "${CLAUDE_PLUGIN_ROOT}/codexd/install.sh"
```

然后把输出整理成几行告诉用户：

- 装好的版本、命令路径 `~/.codexd/bin/codexctl` 和它固定使用的 python3；
- 有 ✗ 的项和怎么处理：
  - 没有可用的 3.9+ python3：照输出里的办法装（macOS：`xcode-select --install`、Homebrew 或 python.org；Linux：包管理器）。
    不要自己去运行 `/usr/bin/python3` 或 `xcode-select --install`（会弹系统窗口），让用户自己装；
  - 「已被原版 codexd 使用」：说明原因（两个版本共用同一个目录会互相干扰），按输出的建议由用户决定，不要自己挪动或删除 `~/.codexd`；
  - 没找到 codex 或版本低于 0.163：让用户自己安装 / 升级 Codex CLI 并运行 `codex` 登录（不要替用户登录）；
- CODEX_HOME 在网络盘上时，说明 codexd 会给每个任务单独的状态库目录。

不要做别的：不要运行 `codex`，不要修改任何配置文件，不要启动任务。
