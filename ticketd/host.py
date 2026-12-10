"""运行平台：macOS、Linux（含 WSL2）和原生 Windows（spec §3.2）。

平台差异集中在这里、procs.py、perms.py、bridge.py（CLAUDE.md）。规则（openspec platform-enum，平台路线图 P2-2）：
- system() 只有 DARWIN / LINUX / WINDOWS 三个值，其他平台抛 UnsupportedPlatform；
- 每个平台分支都点名，不写「不是 A 就是 B」；没为当前平台实现的抛 UnsupportedPlatform；
- 平台专有的系统调用（文件锁、fd 路径、进程组）只在这个文件里（launcher.py 按设计不导入 ticketd，是例外）。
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


def real_is_windows() -> bool:
    """这台机器真的是 Windows（不跟着测试 mock 的 system() 走）。只给模块导入时决定系统接口能不能用的地方
    （winapi 的 ctypes、safefs 的 O_ 标志）；按平台走哪套逻辑一律用 system() / is_windows()。"""
    return sys.platform == "win32"


def is_linux() -> bool:
    return system() == LINUX


def is_windows() -> bool:
    return system() == WINDOWS


def unsupported(what: str) -> "UnsupportedPlatform":
    """在没实现的平台分支里 raise host.unsupported("做什么")。"""
    return UnsupportedPlatform("%s（%s）" % (system(), what))


def is_windows() -> bool:
    return system() == "windows"


def lark_cli_data_dir() -> str:
    """lark-cli 存加密凭据和主密钥的目录（刷新令牌时要写）。
    macOS：~/Library/Application Support/lark-cli；Linux：$LARKSUITE_CLI_DATA_DIR/lark-cli，没设为 ~/.local/share/lark-cli
    （见 lark-cli 源码 internal/keychain 的 StorageDir；Linux 上不用系统钥匙串，主密钥就是这个目录里的文件）。"""
    if is_windows():
        # Windows 版 lark-cli 把凭据用 DPAPI 加密后放在 HKCU 注册表里（internal/keychain/keychain_windows.go），
        # 不落文件；这里返回空串，调用方（沙箱可写路径）跳过
        return ""
    if is_linux():
        base = os.environ.get("LARKSUITE_CLI_DATA_DIR", "")
        if not os.path.isabs(base):
            base = str(Path.home() / ".local" / "share")
        return str(Path(base) / "lark-cli")
    if is_darwin():
        return str(Path.home() / "Library" / "Application Support" / "lark-cli")
    raise unsupported("lark-cli 数据目录")


def shared_tmp() -> str:
    """/tmp 的真实路径：macOS 上 /tmp 是 /private/tmp 的软链，沙箱规则要写真实路径。Windows 没有共享的 /tmp，返回空串。"""
    if is_linux():
        return "/tmp"
    if is_darwin():
        return "/private/tmp"
    if is_windows():
        return ""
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
    if is_windows():
        # platform.release() 在 Windows 11 上也可能是 "10"；版本号用内部版本（10.0.22631），一看就分得清
        return {"name": "Windows", "version": platform.version() or platform.release(), "arch": platform.machine()}
    return {"name": system(), "version": platform.release(), "arch": platform.machine()}


def is_link(path) -> bool:
    """是不是链接：符号链接，或 Windows 上的目录联接点（受管安装的 current，openspec windows-self-update D1）。
    Python 3.12 之前 Path.is_symlink() 不认联接点。"""
    p = str(path)
    if os.path.islink(p):
        return True
    if not is_windows():
        return False
    try:
        st = os.lstat(p)
    except OSError:
        return False
    import stat
    return getattr(st, "st_reparse_tag", 0) == getattr(stat, "IO_REPARSE_TAG_MOUNT_POINT", 0xA0000003)


# ---------- Windows ----------
def argv(cmd, path: str = None) -> list:
    """要交给 subprocess 的命令行：Windows 上把 cmd[0]（claude / codex / lark-cli 这类裸命令名）解析成可以直接
    CreateProcess 的程序，其他平台原样返回。见 exe_argv。"""
    cmd = list(cmd)
    if not cmd or not is_windows():
        return cmd
    return exe_argv(cmd[0], path) + cmd[1:]


def exe_argv(name: str, path: str = None) -> list:
    """Windows：命令名 → 程序和前置参数。.exe 原样；npm 装的 .cmd 包装脚本换成它真正调用的程序
    （node <脚本>，或包里的 .exe）。不能直接跑 .cmd：参数会经 cmd.exe 再解析一遍，worker 写的汇报文字里的
    & | " % 会被当成命令（BatBadBut 一类问题），守护进程在沙箱外，这等于命令注入。解析不了就报错，不冒险。"""
    import re
    import shutil
    p = name
    if not os.path.dirname(name) or not os.path.splitext(name)[1]:
        p = shutil.which(name, path=path) or name
    low = p.lower()
    if not low.endswith((".cmd", ".bat")):
        return [p]
    try:
        text = Path(p).read_text(encoding="utf-8", errors="replace")
    except OSError:
        text = ""
    base = Path(p).parent
    # npm 的包装脚本里先有一行 IF EXIST "%dp0%\node.exe"（找自带的 node），真正的目标在后面：跳过 node.exe
    m = None
    for c in re.finditer(r'"%~?dp0%?\\?([^"%]+?\.(?:exe|js|cjs|mjs))"', text, re.IGNORECASE):
        if c.group(1).replace("\\", "/").rsplit("/", 1)[-1].lower() != "node.exe":
            m = c
    if m:
        target = base / m.group(1).replace("\\", os.sep)
        if target.suffix.lower() == ".exe":
            return [str(target)]
        node = base / "node.exe"
        node_s = str(node) if node.exists() else (shutil.which("node", path=path) or "node")
        return [node_s, str(target)]
    raise OSError("%s 是批处理文件，参数会经 cmd.exe 转义，不安全：请装原生版本（.exe），"
                  "或在 config.env 里把对应的 TICKETD_CLAUDE / TICKETD_CODEX / TICKETD_LARK 指向 .exe" % p)


def replace(src: str, dst: str, tries: int = 10, wait: float = 0.1) -> None:
    """os.replace。Windows 上目标正被别的进程打开（没给共享删除权限，比如同时在读档案的 Python、杀毒软件）时
    会报 PermissionError：等一会儿再试，最多约 1 秒，还不行就照样抛出。其他平台直接 os.replace。"""
    if not is_windows():
        os.replace(src, dst)
        return
    import time
    for i in range(tries):
        try:
            os.replace(src, dst)
            return
        except PermissionError:
            if i == tries - 1:
                raise
            time.sleep(wait)


_WIN_RESERVED = {"CON", "PRN", "AUX", "NUL"} | {"COM%d" % i for i in range(1, 10)} | {"LPT%d" % i for i in range(1, 10)}


def filename_problem(name: str) -> str:
    """name 当一级目录名用有什么问题（只查平台限制；空串 = 没问题）。macOS / Linux 不额外限制。
    Windows：不能含 < > : " | ? *（冒号会被当成 NTFS 备用数据流），不能以 . 或空格结尾（会被悄悄去掉，
    两个名字落到同一个目录），不能是 CON、NUL、COM1 这类设备名（带扩展名也不行）。"""
    if not is_windows():
        return ""
    if any(c in name for c in '<>:"|?*'):
        return '原生 Windows 上不能含 < > : " | ? *'
    if name.endswith((".", " ")):
        return "原生 Windows 上不能以 . 或空格结尾"
    if name.split(".")[0].strip().upper() in _WIN_RESERVED:
        return "原生 Windows 上不能用 CON、NUL、COM1 这类设备名"
    return ""


def git_bash() -> str:
    """Windows 上的 Git Bash（bash.exe）路径；找不到返回空串。
    Claude Code 在 Windows 上用 Git Bash 跑 Bash 工具，worker 写的沙箱外脚本也用它跑。顺序：
    CLAUDE_CODE_GIT_BASH_PATH（Claude Code 自己认的变量）→ git.exe 所在安装目录下的 bin/bash.exe → 常见安装位置。
    不用 PATH 上的 bash：System32/bash.exe 是 WSL 的入口（公司禁用 WSL 时直接报错）。"""
    import shutil
    cand = []
    env = os.environ.get("CLAUDE_CODE_GIT_BASH_PATH", "")
    if env:
        cand.append(env)
    git = shutil.which("git")
    if git:
        root = Path(git).resolve().parent.parent  # <Git>\cmd\git.exe 或 <Git>\mingw64\bin\git.exe
        cand += [str(root / "bin" / "bash.exe"), str(root.parent / "bin" / "bash.exe")]
    for base in (os.environ.get("ProgramFiles", r"C:\Program Files"), os.environ.get("ProgramFiles(x86)", ""),
                 os.path.join(os.environ.get("LOCALAPPDATA", ""), "Programs")):
        if base:
            cand.append(os.path.join(base, "Git", "bin", "bash.exe"))
    for c in cand:
        if c and os.path.isfile(c) and "system32" not in c.lower():
            return c
    return ""


# ---------- 平台专有的系统调用（平台路线图 P2-2：调用方只用这几个函数） ----------
def file_lock(f, blocking: bool = True) -> bool:
    """给打开的文件加独占锁（跨进程）。blocking=False 时拿不到立即返回 False。
    POSIX 用 flock；Windows 用 msvcrt.locking 锁第一个字节（LK_LOCK 只重试 10 秒，阻塞时这里一直等）。
    用哪套系统接口看本机真实环境（real_is_windows），不跟着测试 mock 的 system() 走：在 macOS 上模拟 Windows 的
    测试照样能拿锁（Windows 分支原来的 FileLock 就是按 sys.platform 选的）。"""
    fd = f.fileno() if hasattr(f, "fileno") else f
    if real_is_windows():
        import msvcrt
        import time
        while True:
            os.lseek(fd, 0, os.SEEK_SET)
            try:
                msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
                return True
            except OSError:
                if not blocking:
                    return False
                time.sleep(0.05)
    system()  # 不支持的平台在这里报错
    import fcntl
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | (0 if blocking else fcntl.LOCK_NB))
    except BlockingIOError:
        return False
    return True


def file_unlock(f) -> None:
    fd = f.fileno() if hasattr(f, "fileno") else f
    if real_is_windows():
        import msvcrt
        os.lseek(fd, 0, os.SEEK_SET)
        try:
            msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
        except OSError:
            pass
        return
    system()
    import fcntl
    fcntl.flock(fd, fcntl.LOCK_UN)


class FileLock:
    """按 fd 的进程间互斥锁（Windows 分支的写法，内部走 file_lock）。blocking=False 时拿不到锁抛 OSError。
    同一进程里不要对同一个文件嵌套。"""

    def __init__(self, fd: int):
        self.fd = fd

    def acquire(self, blocking: bool = True) -> None:
        if not file_lock(self.fd, blocking):
            raise BlockingIOError("锁被占用")

    def release(self) -> None:
        file_unlock(self.fd)


def fd_path(fd: int) -> Optional[str]:
    """已打开文件的真实路径（macOS F_GETPATH / Linux /proc/self/fd / Windows GetFinalPathNameByHandle）；拿不到返回 None。"""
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
    if is_windows():
        from . import winapi
        return winapi.final_path(fd)  # GetFinalPathNameByHandle
    raise unsupported("从文件句柄取路径")


def spawn_group_kwargs() -> dict:
    """POSIX：subprocess.Popen 的参数，子进程自成一个进程组（组号就是它的 pid），之后能用 kill_group 整组结束。
    Windows 不走这里：procs.spawn 把进程放进命名作业（Job Object），按作业结束整棵进程树。"""
    if is_darwin() or is_linux():
        return {"start_new_session": True}
    raise unsupported("进程组（Windows 用 procs.spawn 的作业）")


def kill_group(pid: int, sig: int) -> None:
    """POSIX：给进程组 pid 发信号。组不存在抛 ProcessLookupError，没权限抛 PermissionError。
    Windows 不走这里：procs.signal_group 按作业结束。"""
    if is_darwin() or is_linux():
        os.killpg(pid, sig)
        return
    raise unsupported("进程组")
