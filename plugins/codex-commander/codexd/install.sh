#!/bin/sh
# codexd 安装 / 状态检查入口（插件的 /codex-commander:setup 在 Bash 里运行它）。
#   sh install.sh            安装或升级：复制到 $CODEXD_HOME/app/<版本>/，原子地把 $CODEXD_HOME/bin/codexctl 指过去
#   sh install.sh --status   只检查、只打印，不写任何文件
# 只写 $CODEXD_HOME（默认 ~/.codexd）；绝不写 ~/.claude*、~/.codex*，不改 PATH、不改 shell 配置。
#
# 这里选定一个 ≥3.9 的 python3，把它的绝对路径交给 install.py 记进 app/<版本>/python.path，
# 之后 codexctl 和它拉起的驱动都只用这个解释器（不靠调用方的 PATH）。
# macOS 的 /usr/bin/python3 在没装 Xcode 命令行工具时是占位程序，一运行就弹系统安装窗口：
# 绝不运行它；只有 xcode-select -p 指向的开发者目录里真有 python3 时，才改用那里的 python3（记它的路径）。
# 查找顺序：$CODEXD_PYTHON → 用户登录 shell 的 PATH → 当前 PATH → Homebrew / python.org 常见位置
#          → macOS：命令行工具里的 python3；Linux：/usr/bin/python3。
# pyenv / asdf / mise 的 shim（路径里有 /shims/）不能直接记：它按当前目录选版本，选到 system 时在没装命令行工具的 Mac 上
# 还会去运行占位程序。所以不运行 shim，用版本管理器自己的 `which python3` 查出真解释器再判断（查不出就跳过）。
# 下面几个 CODEXD_SETUP_* 变量只给测试用（模拟没装命令行工具的 Mac），平时不要设。
D=$(cd -P "$(dirname "$0")" && pwd)
STUB_DIR=${CODEXD_SETUP_STUB_DIR:-/usr/bin}
XCSEL=${CODEXD_SETUP_XCODE_SELECT:-/usr/bin/xcode-select}
FIXED=${CODEXD_SETUP_FIXED-"/opt/homebrew/bin/python3 /usr/local/bin/python3 /Library/Frameworks/Python.framework/Versions/Current/bin/python3"}
if [ -n "${CODEXD_SETUP_DARWIN:-}" ]; then
  DARWIN=$CODEXD_SETUP_DARWIN
elif [ "$(uname -s)" = Darwin ]; then
  DARWIN=1
else
  DARWIN=0
fi

resolve() {   # 跟随软链接到最终文件（不依赖 readlink -f）
  r=$1
  n=0
  while [ -L "$r" ] && [ $n -lt 40 ]; do
    rd=$(cd -P "$(dirname "$r")" 2>/dev/null && pwd) || break
    r=$(readlink "$r")
    case $r in /*) ;; *) r=$rd/$r ;; esac
    n=$((n + 1))
  done
  echo "$r"
}

clt_python() {   # macOS：命令行工具 / Xcode 已装时，返回开发者目录里的 python3；没装就失败（不运行任何占位程序）
  [ -x "$XCSEL" ] || return 1
  dev=$("$XCSEL" -p 2>/dev/null </dev/null) || return 1
  [ -n "$dev" ] && [ -x "$dev/usr/bin/python3" ] || return 1
  echo "$dev/usr/bin/python3"
}

unshim() {   # 输出候选对应的真实路径；shim 查不出真解释器时失败
  c=$1
  case $c in */shims/*) ;; *) echo "$c"; return 0 ;; esac
  root=${c%/shims/*}
  for t in "$root/bin/pyenv" "$root/bin/asdf" "$root/bin/mise" "$root/../../bin/mise" pyenv asdf mise; do
    case $t in
      /*) [ -f "$t" ] && [ -x "$t" ] || continue ;;
      *) t=$(command -v "$t" 2>/dev/null) || continue ;;
    esac
    r=$("$t" which python3 2>/dev/null </dev/null | tail -n 1) || continue
    case $r in */shims/*) continue ;; /*) [ -x "$r" ] && { echo "$r"; return 0; } ;; esac
  done
  return 1
}

PY=
STUB_SEEN=0
try() {   # 候选可用就设 PY 并返回 0
  c=$1
  [ -n "$c" ] || return 1
  case $c in /*) ;; *) return 1 ;; esac
  [ -f "$c" ] && [ -x "$c" ] || return 1
  c=$(unshim "$c") || return 1
  if [ "$DARWIN" = 1 ]; then
    rc=$(resolve "$c")
    case "$c|$rc" in
      "$STUB_DIR"/*|*"|$STUB_DIR"/*)
        STUB_SEEN=1
        c=$(clt_python) || return 1 ;;
    esac
  fi
  "$c" -c 'import sys; sys.exit(0 if sys.version_info >= (3, 9) else 1)' >/dev/null 2>&1 </dev/null || return 1
  PY=$c
  return 0
}

login_python() {   # 用户登录 shell 的 PATH 里的 python3（只问路径，不运行它）
  s=${SHELL:-}
  case $s in /*) ;; *) return 1 ;; esac
  [ -x "$s" ] || return 1
  "$s" -l -c 'command -v python3' </dev/null 2>/dev/null | tail -n 1
}

find_python() {
  try "${CODEXD_PYTHON:-}" && return 0
  try "$(login_python)" && return 0
  try "$(command -v python3 2>/dev/null)" && return 0
  for c in $FIXED; do
    try "$c" && return 0
  done
  if [ "$DARWIN" = 1 ]; then
    c=$(clt_python) && try "$c" && return 0
  else
    try /usr/bin/python3 && return 0
  fi
  return 1
}

if find_python; then
  CODEXD_INSTALL_PYTHON=$PY exec "$PY" "$D/install.py" "$@"
fi
echo "codexd 安装：没找到可用的 python3（需要 3.9 或更新）。" >&2
if [ "$DARWIN" = 1 ]; then
  if [ "$STUB_SEEN" = 1 ]; then
    echo "  /usr/bin/python3 只是系统占位程序（还没装 Xcode 命令行工具），codexd 不会运行它，免得弹出安装窗口。" >&2
  fi
  echo "  任选一种安装后重新运行 /codex-commander:setup：" >&2
  echo "  1. 在终端运行 xcode-select --install（装 Xcode 命令行工具，自带 python3）；" >&2
  echo "  2. Homebrew：brew install python3；" >&2
  echo "  3. python.org 的 macOS 安装包。" >&2
else
  echo "  请用系统的包管理器安装 python3（例如 apt install python3 / dnf install python3），然后重新运行 /codex-commander:setup。" >&2
fi
exit 2
