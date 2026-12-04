#!/bin/sh
# 跑 codexd 全部测试（假驱动 / 假 app-server，绝不启动真 Codex）。macOS / Linux 通用。
#   run_tests.sh [--once] [unittest 参数…]     --once：只用一个 python 跑（默认 python3 之外再用 /usr/bin/python3 跑一遍，
#                                             它在 macOS 上是 3.9、没有 tomllib，覆盖兼容性和回退的 TOML 解析）
# 隔离：HOME、CODEXD_HOME、CODEX_HOME 都指向新建的临时目录，CODEXD_CODEX_BIN 指向假 app-server；
#       去掉 CLAUDECODE / CLAUDE_CODE_* 变量（测试自己按需设置）；
#       macOS 上再用 sandbox-exec 禁止读写真实的 ~/.codex、~/.codexd，禁止写 ~/.claude、~/.claude.json。
set -u
D=$(cd -P "$(dirname "$0")" && pwd)
ONCE=0; [ "${1:-}" = --once ] && { ONCE=1; shift; }
REAL_HOME=$HOME
T=$(mktemp -d "${TMPDIR:-/tmp}/codexd-tests.XXXXXX") || exit 2
T=$(cd -P "$T" && pwd)
trap 'rm -rf "$T"' EXIT INT TERM
mkdir -p "$T/home" "$T/codexd" "$T/codex" "$T/tmp"
for k in $(env | awk -F= '/^(CLAUDECODE|CLAUDE_CODE_[A-Za-z0-9_]*)=/{print $1}'); do unset "$k"; done
unset CODEXD_DRIVER CODEX_SQLITE_HOME CODEXD_FS_TYPE CODEXD_SLURM CODEXD_PYTHON CODEXD_BY CODEXD_BOOT_ID CODEXD_TASK_DIR
export HOME="$T/home" CODEXD_HOME="$T/codexd" CODEX_HOME="$T/codex" CODEXD_CODEX_BIN="$D/fake_appserver.py" TMPDIR="$T/tmp"
SANDBOX=""
if [ "$(uname)" = Darwin ] && [ -x /usr/bin/sandbox-exec ]; then
  SANDBOX="$T/sandbox.sb"
  cat > "$SANDBOX" <<SB
(version 1)
(allow default)
(deny file-read* file-write* (subpath "$REAL_HOME/.codex") (subpath "$REAL_HOME/.codexd"))
(deny file-write* (subpath "$REAL_HOME/.claude") (literal "$REAL_HOME/.claude.json"))
SB
fi
run() {   # run <python> [unittest 参数…]
  py=$1; shift
  echo "== $("$py" --version 2>&1)${SANDBOX:+（sandbox-exec）}"
  if [ -n "$SANDBOX" ]; then
    (cd "$T" && CODEXD_PYTHON="$py" /usr/bin/sandbox-exec -f "$SANDBOX" "$py" -W ignore::ResourceWarning -W ignore::DeprecationWarning \
       -m unittest discover -s "$D" -p 'test_*.py' "$@")
  else
    (cd "$T" && CODEXD_PYTHON="$py" "$py" -W ignore::ResourceWarning -W ignore::DeprecationWarning \
       -m unittest discover -s "$D" -p 'test_*.py' "$@")
  fi
}
PY=$(command -v python3)
run "$PY" "$@"; rc=$?
# macOS 没装命令行工具时 /usr/bin/python3 是会弹安装窗口的占位程序：只有 xcode-select -p 成功才运行它
if [ $ONCE = 0 ] && [ -x /usr/bin/python3 ] && { [ "$(uname)" != Darwin ] || /usr/bin/xcode-select -p >/dev/null 2>&1; }; then
  a=$("$PY" -c 'import os,sys;print(os.path.realpath(sys.executable))')
  b=$(/usr/bin/python3 -c 'import os,sys;print(os.path.realpath(sys.executable))' 2>/dev/null)
  if [ -n "$b" ] && [ "$a" != "$b" ] && /usr/bin/python3 -c 'import sys;sys.exit(0 if sys.version_info>=(3,9) else 1)'; then
    run /usr/bin/python3 "$@" || rc=1
  fi
fi
exit $rc
