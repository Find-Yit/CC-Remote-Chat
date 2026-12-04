#!/usr/bin/env python3
"""codexd 安装 / 状态检查（由 install.sh 用 ≥3.9 的 python3 调用；只用标准库）。

安装：把本目录的运行文件复制到 $CODEXD_HOME/app/<版本>/（同版本已装且内容一致就跳过），
     再把 $CODEXD_HOME/bin/codexctl 原子地换成指向 app/<版本>/codexctl 的软链接。
     旧版本目录保留不删（正在跑的驱动还在用）。CC Remote Chat 只读软链接目标的目录名来得知版本。
--status：只检查、只打印，不写任何文件。
绝不写 ~/.claude*、~/.codex*，不改 PATH。
解释器：install.sh 选定的 python3 绝对路径（环境变量 CODEXD_INSTALL_PYTHON）记进 app/<版本>/python.path，
       codexctl 封装只用它（不解析软链接：Homebrew 的 /opt/homebrew/bin/python3 升级后路径不变）。
原版 codexd：$CODEXD_HOME 已被原版（没有 app/ 的那种布局）占用时拒绝安装，见 legacy_markers()。
"""
import filecmp
import os
import re
import shutil
import subprocess
import sys
import tempfile

HERE = os.path.dirname(os.path.realpath(__file__))
FILES = ["common.py", "codex_drive.py", "codexctl.py", "codexctl", "codexd-detach", "protocol.md", "README.md",
         "VERSION"]
EXEC = {"codexctl", "codexd-detach", "codexctl.py", "codex_drive.py"}
MIN_CODEX = (0, 163)
TESTED_CODEX = ("0.163", "0.171")


def version():
    with open(os.path.join(HERE, "VERSION"), encoding="utf-8") as f:
        return f.read().strip()


def codexd_home():
    return os.environ.get("CODEXD_HOME") or os.path.expanduser("~/.codexd")


def find_codex():
    v = os.environ.get("CODEXD_CODEX_BIN")
    if v:
        return v
    w = shutil.which("codex")
    if w:
        return w
    for c in ("~/.local/bin/codex", "/opt/homebrew/bin/codex", "/usr/local/bin/codex", "~/.npm-global/bin/codex"):
        c = os.path.expanduser(c)
        if os.access(c, os.X_OK):
            return c
    return None


def codex_version(path):
    try:
        r = subprocess.run([path, "--version"], capture_output=True, text=True, timeout=30)
    except (OSError, subprocess.TimeoutExpired) as e:
        return None, str(e)
    out = (r.stdout or "") + (r.stderr or "")
    m = re.search(r"(\d+)\.(\d+)(?:\.(\d+))?", out)
    if not m:
        return None, out.strip()[:120]
    return (int(m.group(1)), int(m.group(2)), int(m.group(3) or 0)), out.strip().splitlines()[0][:120]


# 原版 codexd（代码在别处、直接用 ~/.codexd 放数据）留下的东西。通用版自己也会写其中几个，
# 但通用版的 CODEXD_HOME 一定先有 app/（安装时建）；sqlite_template/ 只有原版会建（通用版不复制状态库）。
LEGACY_ONLY = ("sqlite_template",)
LEGACY_STATE = ("registry.jsonl", "events.jsonl", "events.seq", "wait.cursor", "homes")


def legacy_markers(home):
    """返回 home 里表明「原版 codexd 在用」的条目；空列表 = 可以安装。
    规则：有 sqlite_template/ 一律算；没有 app/ 时，登记表 / 事件 / 游标 / homes/ 任何一个都算，
    bin/codexctl 存在却不是指向 app/ 的软链接也算。只有 policy.toml、protocol.local.md 不算（用户可能先写好配置）。"""
    if not os.path.isdir(home):
        return []
    found = [n + ("/" if os.path.isdir(os.path.join(home, n)) else "")
             for n in LEGACY_ONLY if os.path.exists(os.path.join(home, n))]
    if not os.path.isdir(os.path.join(home, "app")):
        found += [n + ("/" if os.path.isdir(os.path.join(home, n)) else "")
                  for n in LEGACY_STATE if os.path.lexists(os.path.join(home, n))]
        link = os.path.join(home, "bin", "codexctl")
        if os.path.lexists(link):
            found.append("bin/codexctl")
    return found


def legacy_message(home, found):
    return (f"错误：{home} 已被原版 codexd 使用（发现 {'、'.join(found)}，但没有通用版的 app/ 目录），不安装。\n"
            "  两个版本共用同一个 CODEXD_HOME 会互相干扰：任务登记表 registry.jsonl、事件 events.jsonl、"
            "wait 游标 wait.cursor 都是全局唯一的。\n"
            "  可以：继续用原版（什么都不用做）；或者先用原版 codexctl stop 停掉所有任务、"
            f"把 {home} 改名备份后再运行 /codex-commander:setup。\n"
            "  CC Remote Chat 只认 ~/.codexd/bin/codexctl，所以不建议用 CODEXD_HOME=<别的目录> 另装一份。")


def chosen_python():
    p = os.environ.get("CODEXD_INSTALL_PYTHON") or sys.executable
    return os.path.abspath(p)


def same_tree(a, b):
    for f in FILES:
        pa, pb = os.path.join(a, f), os.path.join(b, f)
        if not os.path.exists(pb) or not filecmp.cmp(pa, pb, shallow=False):
            return False
    return True


def install(home, ver, py):
    app = os.path.join(home, "app")
    dst = os.path.join(app, ver)
    os.makedirs(app, exist_ok=True)
    if os.path.isdir(dst):
        if not same_tree(HERE, dst):
            if "--force" not in sys.argv:
                print(f"错误：{dst} 已存在但内容不同（同一版本号的文件变了）。正式发布应升版本号；开发时加 --force 覆盖。")
                return None
            for f in FILES:
                tmp = os.path.join(dst, f".{f}.tmp")
                shutil.copy2(os.path.join(HERE, f), tmp)
                os.replace(tmp, os.path.join(dst, f))
            print(f"已覆盖 {dst}（--force）")
        else:
            print(f"版本 {ver} 已安装在 {dst}，文件一致，不重复复制")
    else:
        tmpd = tempfile.mkdtemp(prefix=f".{ver}.tmp-", dir=app)
        for f in FILES:
            shutil.copy2(os.path.join(HERE, f), os.path.join(tmpd, f))
        os.rename(tmpd, dst)
        print(f"已安装到 {dst}")
    for f in EXEC:
        os.chmod(os.path.join(dst, f), 0o755)
    for f in FILES:
        if f not in EXEC:
            os.chmod(os.path.join(dst, f), 0o644)
    pp = os.path.join(dst, "python.path")
    cur = None
    try:
        with open(pp, encoding="utf-8") as fh:
            cur = fh.read().strip()
    except OSError:
        pass
    if cur != py:
        tmp = pp + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            fh.write(py + "\n")
        os.replace(tmp, pp)
    os.chmod(dst, 0o755)
    bind = os.path.join(home, "bin")
    os.makedirs(bind, exist_ok=True)
    link = os.path.join(bind, "codexctl")
    target = os.path.join(dst, "codexctl")
    if os.path.islink(link) and os.readlink(link) == target:
        print(f"{link} 已指向 {target}")
    else:
        if os.path.exists(link) and not os.path.islink(link):
            print(f"错误：{link} 存在且不是软链接，不覆盖；请先手动挪走")
            return None
        tmpl = os.path.join(bind, f".codexctl.tmp-{os.getpid()}")
        os.symlink(target, tmpl)
        os.replace(tmpl, link)   # 原子替换：正在运行的旧驱动用的是旧版本目录，不受影响
        print(f"已把 {link} 指向 {target}")
    return dst


def status(home):
    ok = True
    py = chosen_python()
    print(f"python3：{py}（{sys.version.split()[0]}）{'✓' if sys.version_info >= (3, 9) else '✗ 需要 3.9+'}")
    legacy = legacy_markers(home)
    if legacy:
        ok = False
        print(legacy_message(home, legacy).replace("错误：", "✗ ", 1).replace("，不安装。", "，setup 会拒绝安装。", 1))
    cx = find_codex()
    if not cx:
        ok = False
        print("codex：没找到（先安装 Codex CLI 并登录：npm i -g @openai/codex 或 brew install codex，然后运行 codex 登录）")
    else:
        v, raw = codex_version(cx)
        if v is None:
            ok = False
            print(f"codex：{cx} 无法读取版本（{raw}）")
        elif v[:2] < MIN_CODEX:
            ok = False
            print(f"codex：{cx} 版本 {'.'.join(map(str, v))} 太旧，最低支持 {'.'.join(map(str, MIN_CODEX))}")
        else:
            note = "" if f"{v[0]}.{v[1]}" in TESTED_CODEX else f"（已验证 {' / '.join(TESTED_CODEX)}，更新的版本一般也能用）"
            print(f"codex：{cx}（{raw}）✓{note}")
    link = os.path.join(home, "bin", "codexctl")
    if os.path.islink(link):
        tgt = os.readlink(link)
        inst = os.path.basename(os.path.dirname(tgt))
        exists = os.path.exists(os.path.join(os.path.dirname(link), tgt) if not os.path.isabs(tgt) else tgt)
        print(f"codexd：已安装版本 {inst}（{link} → {tgt}）{'' if exists else '✗ 目标不存在'}；本插件自带版本 {version()}"
              + ("" if inst == version() else "（运行 /codex-commander:setup 升级）"))
        ok = ok and exists
        tabs = tgt if os.path.isabs(tgt) else os.path.join(os.path.dirname(link), tgt)
        try:
            with open(os.path.join(os.path.dirname(tabs), "python.path"), encoding="utf-8") as fh:
                ipy = fh.readline().strip()
        except OSError:
            ipy = ""
        good = bool(ipy) and os.path.isabs(ipy) and os.access(ipy, os.X_OK)
        print(f"codexctl 用的 python3：{ipy or '未记录'}" + ("" if good else "  ✗ 不可用，请重新运行 /codex-commander:setup"))
        ok = ok and good
    else:
        ok = False
        print(f"codexd：未安装（{link} 不存在）；本插件自带版本 {version()}")
    sys.path.insert(0, HERE)
    import common as C   # noqa: E402
    ch = C.codex_home()
    fst = C.fs_type(ch)
    net = C.is_network_fs(ch, probe=lambda _p: fst)
    print(f"CODEX_HOME：{ch}（文件系统 {fst or '未知'}）"
          + ("——在网络盘上，codexd 会给每个任务单独的 CODEX_SQLITE_HOME" if net else "——用 Codex 默认状态库"))
    print(f"Slurm：{'检测到，启用作业等待与迁移续接' if C.slurm_available() else '没有（只用本机进程等待）'}")
    print(f"CODEXD_HOME：{home}")
    return ok


def main():
    home = codexd_home()
    if "--status" in sys.argv:
        return 0 if status(home) else 1
    ver = version()
    legacy = legacy_markers(home)
    if legacy:
        print(legacy_message(home, legacy))
        return 2
    py = chosen_python()
    dst = install(home, ver, py)
    if not dst:
        return 2
    print("---- 状态 ----")
    ok = status(home)
    print("---- 完成 ----" if ok else "---- 安装完成，但上面有 ✗ 的项需要处理 ----")
    print(f"命令：{os.path.join(home, 'bin', 'codexctl')}（用绝对路径调用，不需要改 PATH）")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
