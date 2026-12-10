## 背景（12-10 对 main 1d2def7 核实）

### 平台判断（`host.system()` / `host.is_linux()` 的调用）

| 位置 | 现在 | 走到 Windows 会怎样 |
|---|---|---|
| `host.py:26` `lark_cli_data_dir` | `if is_linux(): … ; return ~/Library/…` | 返回 macOS 路径 |
| `host.py:36` `shared_tmp` | `"/tmp" if is_linux() else "/private/tmp"` | 返回 `/private/tmp` |
| `host.py:43-56` `os_info` | darwin / linux / 兜底 | 兜底返回 `win32`（已经是显式的） |
| `procs.py:20` `:34` `:46` `:70` `:99` | `if host.is_linux(): <读 /proc> else <ps / libproc>` | 走 macOS 的 `ps` |
| `perms.py:32` `:204` | `if not host.is_linux()` | 当成 macOS（加 Mach lookup） |
| `perms.py:192` `:197` | `if host.is_linux()` | 跳过过滤（macOS 行为） |
| `bridge.py:417` `:428` `:434` `:479` `:509` `:621` `:642` `:650` `:1061` `:1105` `:1318` | `if host.system() == "darwin": <launchd> else <systemd>` | 写 systemd unit、调 `systemctl` |
| `bridge.py:449` `:451` `:463` | `host.is_linux() and …/mnt/` | 不走（WSL 专用的过滤） |
| `bridge.py:96` `platform_key` | `"%s-%s" % (host.system(), arch)`，在发版包里找这个平台的 bridge | 拼出 `win32-x64`；改枚举后是 `windows-x64`（只是标识，不是分支） |
| `update.py:1231` `service_file` | darwin / 否则 systemd 路径 | 返回 systemd 路径 |
| `setup.py:430` | `== "linux"` 时提示 linger | 不提示（显式，没问题） |
| `telemetry.py:216` `_os_name` | darwin / linux / `"other"` | `"other"`（显式，没问题） |
| `telemetry.py:230` `_os_major` | darwin 读 mac_ver，否则 release | 读 release（无害） |
| `workspace.py:66` `_windows` | `host.system() in ("windows", "win32")` | 已经是显式的；改用 `is_windows()` |
| `launcher.py:66` `boot_time` | `sys.platform.startswith("linux")` | 走 macOS 的时钟 |
| `migrate.py:167` | `sys.platform == "darwin" and git 是 /usr/bin/git` | 不走（显式，没问题） |

### POSIX 专有调用

| 调用 | 位置 | 用途 |
|---|---|---|
| `fcntl.flock` | `daemon.py:282`（守护进程单例锁）、`bridge.py:835`（bridge 重启锁）、`migrate.py:498`（迁移时探测锁）、`telemetry.py:130`（统计发送锁）、`launcher.py:53`（启动器状态锁） | 跨进程互斥 |
| `fcntl.F_GETPATH` | `outbox.py:182` | macOS 上从 fd 取真实路径（Linux 读 `/proc/self/fd`） |
| `start_new_session=True` | `scheduler.py:449`（worker）、`:737`（沙箱外执行）、`:385`（压缩轮） | 让子进程自成一组，好整组结束 |
| `os.killpg` | `scheduler.py:44` `_signal_group` | 整组发信号（失败时退回只发给该 pid） |
| `os.fork` | `launcher.py:230` `:240` | 启动器两次 fork 脱离 |

## 决定

### D1 枚举和未知平台

```python
DARWIN, LINUX, WINDOWS = "darwin", "linux", "windows"

class UnsupportedPlatform(RuntimeError): ...

def system() -> str:
    if sys.platform == "darwin": return DARWIN
    if sys.platform.startswith("linux"): return LINUX
    if sys.platform in ("win32", "cygwin"): return WINDOWS
    raise UnsupportedPlatform(sys.platform)

def is_darwin(): return system() == DARWIN
def is_linux(): return system() == LINUX
def is_windows(): return system() == WINDOWS
```

- FreeBSD 等以前会原样返回 `sys.platform`、然后在各处走 macOS 或 Linux 的分支；现在直接报错。ticketd 从来没在这些平台上测过，报错比悄悄走错路好。
- 测试照旧 mock `host.system()`。

### D2 二选一改成显式，未实现的抛错

规则：**每个平台分支都要点名**。

```python
# 改前                                   # 改后
if host.system() == "darwin":            if host.is_darwin():
    <launchd>                                <launchd>
else:                                    elif host.is_linux():
    <systemd>                                <systemd>
                                         else:
                                             raise host.UnsupportedPlatform(host.system())
```

- bridge 的 11 处服务文件 / launchctl / systemctl：按上面改。Windows 上抛错，Windows 分支变基时在这里加 Windows 的实现（它现在是在 `winsvc.py` 里另起一套）。
- procs、perms 的 `is_linux()` / `not is_linux()`：同上，`not is_linux()` 改成 `is_darwin()`。
- `host.shared_tmp`、`lark_cli_data_dir`：显式三分；Windows 抛错（Windows 分支有自己的实现，变基时填进来）。
- `update.service_file`：同 bridge。
- `workspace._windows`：改成 `host.is_windows()`。
- `setup`、`telemetry`、`migrate`：本来就是显式的，不动。
- 所有改动在 macOS / Linux 上走的还是原来那一行代码。

### D3 POSIX 调用收进 host

```python
def file_lock(f, blocking=True) -> bool        # flock(LOCK_EX[|LOCK_NB])；非阻塞拿不到返回 False
def file_unlock(f) -> None
def fd_path(fd) -> Optional[str]               # macOS F_GETPATH，Linux /proc/self/fd/<fd>
def spawn_group_kwargs() -> dict               # {"start_new_session": True}
def kill_group(pid, sig) -> None               # os.killpg(pid, sig)
```

- 这一期 macOS / Linux 的实现就是原来的代码，Windows 抛 `UnsupportedPlatform`。
- `fcntl` 只在 `host.py` 里导入（函数内导入，Windows 上 import host 不会失败）。
- `outbox.py:182` 原来就有「Linux 读 /proc」的分支，整段搬进 `fd_path`。

### D4 `launcher.py` 例外

启动器装在 `~/.ticketd/app/launcher.py`，不在版本目录里；文件头写明「只用标准库，绝不导入 ticketd 包」，`test_update_install.test_launcher_imports_nothing_from_version_dirs` 钉着。所以它的 `fcntl.flock`、`os.fork`、`boot_time` 的 `sys.platform` 留在原处，只加一行注释指向本 change。Windows 分支的启动器改动（`launcher.py +421`）在变基时单独处理。

### D5 静态守卫

`tests/test_platform.py` 扫 `ticketd/*.py`：

- 只有 `host.py`、`launcher.py` 可以出现 `sys.platform`；
- 只有 `host.py`、`launcher.py` 可以 `import fcntl`、调 `os.killpg`、`os.fork`、写 `start_new_session=True`；
- 任何文件都不允许 `not host.is_linux()`、`not is_linux()`（换成 `is_darwin()`）；
- `host.system() == "<值>"` 的值只能是三个枚举之一。

和 P1-1 的契约对照、P1-7 的状态写入守卫是同一种做法。

## 风险

| 风险 | 处理 |
|---|---|
| 改二选一时把 macOS / Linux 的分支写反 | 每处改动都有现成的两平台单测（CLAUDE.md 要求平台文件两个分支都有测试）；CI 在 ubuntu 和 macOS 上都跑 |
| 某处以前在未知平台上「碰巧能用」，现在抛错 | 只有 FreeBSD 之类没支持过的平台会碰到；Windows 原本就跑不起来 main |
| Windows 分支变基冲突更多 | 冲突集中到 host 的几个函数，比现在散在 29 个文件里好解；这正是本 change 的目的 |

## 没做的

- Windows 实现（变基 Windows 分支时做）。
- `scripts/install.sh` / `uninstall.sh`。
