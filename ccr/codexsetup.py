"""设置里「Codex 协作」一节的数据（SPEC §17.8，**只读**）：codexd 装了没有 / 哪个版本、Codex CLI 的版本。

- codexd：只 lstat / readlink `~/.codexd/bin/codexctl`（通用版：指向 `~/.codexd/app/<版本>/codexctl` 的软链接，版本取自链接目标，
  **不执行**它；不是这种软链接、也没有 `~/.codexd/app/` 的当原版）；没有就看原版 `~/slurm_jobs/codexd/codexctl` 是不是可执行的普通文件（显示「原版」）；都没有 =「未安装」。
- Codex CLI：在用户的登录交互 shell 里跑一次 `codex --version`（本机：用户的 $SHELL，环境同本机会话 agent_link.local_env()；
  服务器：`bash -l -i -c`，与启动 claude 相同），stdin = /dev/null、新进程组、超时 10 秒（超时整组杀掉）。只在用户打开设置里
  这一节时由前端请求一次，不轮询。
- 不读 `~/.claude` 下的插件信息、不读 `~/.codex/**`、不替用户执行任何安装命令（安装说明只是给用户复制的文字）。
- 同一份脚本（SCRIPT）：本机在本进程里调用；服务器经 ssh 在登录节点 `python3 -I -` 执行（同 ccr/complete.py）；
  fake 模式用 fake 的 HOME 在本进程里调用，**不运行** codex（返回演示值）。
"""
from __future__ import annotations

import json
import os
import subprocess
import threading
from typing import Any, Callable, Dict, List, Optional, Tuple

SCRIPT = r'''
import json
import os
import re
import signal
import stat
import subprocess
import sys

CLI_TIMEOUT = 10
VER_RE = re.compile(r"(?:^|/)app/([A-Za-z0-9][A-Za-z0-9._+\-]{0,63})/codexctl$")
CLI_RE = re.compile(r"\b(\d+\.\d+(?:\.\d+)?(?:[-+.][0-9A-Za-z.\-+]{1,40})?)\b")
SHELLS = ("zsh", "bash", "sh", "ksh", "dash", "fish")


def _exec_file(p):
    try:
        st = os.stat(p)
    except OSError:
        return False
    return stat.S_ISREG(st.st_mode) and os.access(p, os.X_OK)


def codexd_info(home):
    """→ {kind: generic|original|none, version, path, broken}（只 lstat / readlink / stat，不执行任何东西）。"""
    link = os.path.join(home, ".codexd", "bin", "codexctl")
    try:
        lst = os.lstat(link)
    except OSError:
        lst = None
    if lst is not None:
        version = None
        if stat.S_ISLNK(lst.st_mode):
            try:
                target = os.readlink(link)
            except OSError:
                target = ""
            m = VER_RE.search(target.replace("\\", "/"))
            version = m.group(1) if m else None
        # 通用版 = 指向 app/<版本>/codexctl 的软链接，或者至少有 ~/.codexd/app/；否则（不是这种布局的 bin/codexctl）当原版
        if version is not None or os.path.isdir(os.path.join(home, ".codexd", "app")):
            return {"kind": "generic", "version": version, "path": "~/.codexd/bin/codexctl",
                    "broken": not _exec_file(link)}
        return {"kind": "original", "version": None, "path": "~/.codexd/bin/codexctl", "broken": not _exec_file(link)}
    orig = os.path.join(home, "slurm_jobs", "codexd", "codexctl")
    if _exec_file(orig):
        return {"kind": "original", "version": None, "path": "~/slurm_jobs/codexd/codexctl", "broken": False}
    return {"kind": "none", "version": None, "path": None, "broken": False}


def codex_cli(shell_argv, env=None, timeout=CLI_TIMEOUT):
    """在登录交互 shell 里 `codex --version` → {found, version, error}（只读命令；stdin=/dev/null、超时整组杀掉）。"""
    script = "command -v codex >/dev/null 2>&1 || exit 127; codex --version"
    try:
        p = subprocess.Popen(list(shell_argv) + [script], stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                             stderr=subprocess.PIPE, env=env, start_new_session=True)
    except OSError as e:
        return {"found": None, "version": None, "error": "无法启动 shell：%s" % (e.strerror or e)}
    try:
        out, _err = p.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        try:
            os.killpg(p.pid, signal.SIGKILL)
        except OSError:
            pass
        try:
            p.communicate(timeout=3)
        except subprocess.TimeoutExpired:
            pass
        return {"found": None, "version": None, "error": "查询超时（%d 秒）" % timeout}
    if p.returncode == 127:
        return {"found": False, "version": None, "error": None}
    lines = [x.strip() for x in out.decode("utf-8", "replace").splitlines() if x.strip()]
    for line in reversed(lines):
        if CLI_RE.search(line) and len(line) <= 200:
            return {"found": True, "version": line, "error": None}
    return {"found": None, "version": None, "error": "codex --version 没有输出版本号（退出码 %s）" % p.returncode}


def main(argv):
    """argv = [home, "cli"|"nocli"]（服务器：home = "~"）。"""
    home = os.path.expanduser(argv[0]) if argv else os.path.expanduser("~")
    res = {"codexd": codexd_info(home)}
    if len(argv) > 1 and argv[1] == "cli":
        res["cli"] = codex_cli(["bash", "-l", "-i", "-c"])
    return res


def _run():
    try:
        res = main(sys.argv[1:])
    except Exception as e:  # noqa
        res = {"__error__": "error", "message": "查询脚本异常：%s: %s" % (type(e).__name__, e)}
    sys.stdout.write(json.dumps(res, ensure_ascii=False, separators=(",", ":")) + "\n")
    sys.stdout.flush()


if __name__ == "__main__":
    _run()
'''

_NS: Dict[str, Any] = {"__name__": "ccr_codexsetup_remote_lib"}
exec(compile(SCRIPT, "<ccr.codexsetup.SCRIPT>", "exec"), _NS)

codexd_info = _NS["codexd_info"]
codex_cli = _NS["codex_cli"]
SHELLS = _NS["SHELLS"]
WHERES = ("local", "server")
DEMO_CLI = {"found": True, "version": "codex-cli 0.171.0（演示）", "error": None, "demo": True}


class SetupError(Exception):
    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status
        self.message = message


def _remote():
    import importlib
    return importlib.import_module("ccr.remote")


def _local_env() -> dict:
    import importlib
    return importlib.import_module("ccr.agent_link").local_env()


def local_shell(env: dict) -> List[str]:
    """本机会话同款的登录交互 shell：用户的 $SHELL（绝对路径、常见 shell、可执行），否则 /bin/zsh。"""
    sh = env.get("SHELL") or ""
    if not (sh.startswith("/") and os.path.basename(sh) in SHELLS and os.access(sh, os.X_OK)):
        sh = "/bin/zsh"
    return [sh, "-l", "-i", "-c"]


RunPython = Callable[[dict, str, List[str], int], Tuple[int, str, str]]


def _default_run_python(cfg, script, args, timeout):
    return _remote().run_remote_python(cfg, script, args, timeout=timeout)


class CodexSetupService:
    """GET /api/codex/setup?where=local|server 背后的逻辑（只读）。同一时刻每个位置最多一个查询。"""

    def __init__(self, get_config: Callable[[], dict], *, run_python: Optional[RunPython] = None,
                 run_cli: Optional[Callable[[List[str], dict], dict]] = None):
        self.get_config = get_config
        self._run_python = run_python or _default_run_python
        self._run_cli = run_cli or (lambda argv, env: codex_cli(argv, env))
        self._locks = {w: threading.Lock() for w in WHERES}

    def get(self, where: str) -> Dict[str, Any]:
        if where not in WHERES:
            raise SetupError(400, "where 必须是 local 或 server")
        cfg = self.get_config() or {}
        fake = bool(cfg.get("fake"))
        if where == "server" and not fake and not (cfg.get("host") or "").strip():
            raise SetupError(400, "没有配置服务器")
        lk = self._locks[where]
        if not lk.acquire(timeout=30):
            raise SetupError(503, "上一次查询还没结束，请稍后再试")
        try:
            if fake:   # 演示模式：fake 的 HOME，不运行真的 codex
                res = {"codexd": codexd_info(_remote().fake_home(cfg, local=where == "local")), "cli": dict(DEMO_CLI)}
            elif where == "local":
                env = _local_env()
                res = {"codexd": codexd_info(os.path.expanduser("~")), "cli": self._run_cli(local_shell(env), env)}
            else:
                res = self._remote_call(cfg)
        finally:
            lk.release()
        res["where"] = where
        return res

    def _remote_call(self, cfg: dict) -> Dict[str, Any]:
        try:
            rc, out, err = self._run_python(cfg, SCRIPT, ["~", "cli"], 40)
        except subprocess.TimeoutExpired:
            raise SetupError(504, "服务器查询超时") from None
        except (OSError, ValueError) as e:
            raise SetupError(502, "无法执行服务器命令：%s" % e) from None
        for line in reversed((out or "").strip().splitlines()):
            line = line.strip()
            if line.startswith("{"):
                try:
                    res = json.loads(line)
                except ValueError:
                    break
                if isinstance(res, dict) and "__error__" not in res and isinstance(res.get("codexd"), dict):
                    return res
                raise SetupError(502, str((res or {}).get("message") or "服务器查询失败"))
        tail = (err or "").strip().splitlines()[-1:] or [""]
        if rc == 255:
            raise SetupError(502, "ssh 连接失败：%s" % tail[0][:300])
        raise SetupError(502, "服务器查询失败（退出码 %s）：%s" % (rc, tail[0][:300]))
