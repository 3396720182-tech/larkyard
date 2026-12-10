"""运行平台。支持 macOS 和 Linux（含 WSL2）；原生 Windows 在做（平台路线图 P2-2 先把缝留好）。

平台差异集中在这里、procs.py、perms.py、bridge.py（CLAUDE.md）。规则（openspec platform-enum）：
- system() 只有 DARWIN / LINUX / WINDOWS 三个值，其他平台抛 UnsupportedPlatform；
- 每个平台分支都点名，不写「不是 A 就是 B」；没为当前平台实现的抛 UnsupportedPlatform；
- POSIX 专有的系统调用（文件锁、fd 路径、进程组）只在这个文件里（launcher.py 按设计不导入 ticketd，是例外）。
tests/test_platform.py 静态检查后两条。"""
from __future__ import annotations

import os
import sys
from pathlib import Path
from typing import Optional


DARWIN, LINUX, WINDOWS = "darwin", "linux", "windows"


class UnsupportedPlatform(RuntimeError):
    """这个平台不支持，或者这个功能在这个平台上还没实现。宁可报错，也不悄悄走另一个平台的分支。"""

    def __init__(self, what: str = ""):
        super().__init__("不支持的平台：%s" % (what or sys.platform))


def system() -> str:
    """DARWIN、LINUX 或 WINDOWS；其他平台抛 UnsupportedPlatform。测试里 mock 这个函数来走另一个平台的分支。"""
    if sys.platform == "darwin":
        return DARWIN
    if sys.platform.startswith("linux"):
        return LINUX
    if sys.platform in ("win32", "cygwin"):
        return WINDOWS
    raise UnsupportedPlatform(sys.platform)


def is_darwin() -> bool:
    return system() == DARWIN


def real_is_darwin() -> bool:
    """这台机器真的是 macOS（不跟着测试 mock 的 system() 走）。只给探测本机真实环境的地方用，比如
    /usr/bin/git 是不是 Xcode 命令行工具的占位程序；按平台走哪套逻辑一律用 system() / is_darwin()。"""
    return sys.platform == "darwin"


def is_linux() -> bool:
    return system() == LINUX


def is_windows() -> bool:
    return system() == WINDOWS


def unsupported(what: str) -> "UnsupportedPlatform":
    """在没实现的平台分支里 raise host.unsupported("做什么")。"""
    return UnsupportedPlatform("%s（%s）" % (system(), what))


def lark_cli_data_dir() -> str:
    """lark-cli 存加密凭据和主密钥的目录（刷新令牌时要写）。
    macOS：~/Library/Application Support/lark-cli；Linux：$LARKSUITE_CLI_DATA_DIR/lark-cli，没设为 ~/.local/share/lark-cli
    （见 lark-cli 源码 internal/keychain 的 StorageDir；Linux 上不用系统钥匙串，主密钥就是这个目录里的文件）。"""
    if is_linux():
        base = os.environ.get("LARKSUITE_CLI_DATA_DIR", "")
        if not os.path.isabs(base):
            base = str(Path.home() / ".local" / "share")
        return str(Path(base) / "lark-cli")
    if is_darwin():
        return str(Path.home() / "Library" / "Application Support" / "lark-cli")
    raise unsupported("lark-cli 数据目录")


def shared_tmp() -> str:
    """/tmp 的真实路径：macOS 上 /tmp 是 /private/tmp 的软链，沙箱规则要写真实路径。"""
    if is_linux():
        return "/tmp"
    if is_darwin():
        return "/private/tmp"
    raise unsupported("共享临时目录")


def os_info() -> dict:
    """系统名称、版本和架构（控制台入网和心跳用，原样上报前由 console 按字符集规整）。
    macOS：("macOS", mac_ver)；Linux：/etc/os-release 的 NAME / VERSION_ID（读不到为 "Linux" 和内核版本）。"""
    import platform
    if system() == "darwin":
        return {"name": "macOS", "version": platform.mac_ver()[0] or platform.release(), "arch": platform.machine()}
    if is_linux():
        name, version = "Linux", platform.release()
        try:
            rel = {}
            for line in Path("/etc/os-release").read_text(encoding="utf-8", errors="replace").splitlines():
                k, sep, v = line.partition("=")
                if sep:
                    rel[k.strip()] = v.strip().strip("\"'")
            name = rel.get("NAME") or name
            version = rel.get("VERSION_ID") or version
        except OSError:
            pass
        return {"name": name, "version": version, "arch": platform.machine()}
    return {"name": system(), "version": platform.release(), "arch": platform.machine()}


# ---------- POSIX 专有调用（Windows 分支变基时在这里补实现） ----------
def _posix(what: str) -> None:
    if not (is_darwin() or is_linux()):
        raise unsupported(what)


def file_lock(f, blocking: bool = True) -> bool:
    """给打开的文件加独占锁（跨进程）。blocking=False 时拿不到立即返回 False。"""
    _posix("文件锁")
    import fcntl
    try:
        fcntl.flock(f.fileno() if hasattr(f, "fileno") else f, fcntl.LOCK_EX | (0 if blocking else fcntl.LOCK_NB))
    except BlockingIOError:
        return False
    return True


def file_unlock(f) -> None:
    _posix("文件锁")
    import fcntl
    fcntl.flock(f.fileno() if hasattr(f, "fileno") else f, fcntl.LOCK_UN)


def fd_path(fd: int) -> Optional[str]:
    """已打开文件的真实路径（macOS F_GETPATH / Linux /proc/self/fd）；拿不到返回 None。"""
    if is_darwin():
        import fcntl
        try:
            return os.fsdecode(fcntl.fcntl(fd, fcntl.F_GETPATH, bytes(1024)).split(b"\0", 1)[0])
        except (OSError, AttributeError):
            return None
    if is_linux():
        try:
            return os.readlink("/proc/self/fd/%d" % fd)
        except OSError:
            return None
    raise unsupported("从文件句柄取路径")


def spawn_group_kwargs() -> dict:
    """subprocess.Popen 的参数：子进程自成一个进程组（组号就是它的 pid），之后能用 kill_group 整组结束。"""
    _posix("进程组")
    return {"start_new_session": True}


def kill_group(pid: int, sig: int) -> None:
    """给进程组 pid 发信号。组不存在时抛 ProcessLookupError，没权限抛 PermissionError（调用方按原来的逻辑处理）。"""
    _posix("进程组")
    os.killpg(pid, sig)
