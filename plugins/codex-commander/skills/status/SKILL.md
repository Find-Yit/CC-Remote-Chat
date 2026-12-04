---
name: status
description: 查看 codexd 安装状态和正在跑的 Codex 任务（只读）。
disable-model-invocation: true
---

# codexd 状态（只读）

用 Bash 依次运行：

```sh
sh "${CLAUDE_PLUGIN_ROOT}/codexd/install.sh" --status
~/.codexd/bin/codexctl ps
```

第二条在没安装时会失败，那就告诉用户先运行 `/codex-commander:setup`。
把结果用几行总结给用户：装的版本（与插件自带版本不同就建议重新 setup）、Codex CLI 版本、各任务状态，
有「待审批」的任务要提醒用户在 CC Remote Chat 的 Codex 面板里处理（Claude 不能代批）。
