## Why

ticketd 判断平台的方式是「不是 Linux 就是 Mac」。`host.system()`（`ticketd/host.py:9`）返回 `"darwin"`、`"linux"`，其他平台原样返回 `sys.platform`（Windows 上是 `"win32"`）。调用处大多写成二选一：

- `if host.is_linux(): … else: <macOS 的做法>`——procs 5 处、perms 4 处、bridge 3 处、host 自己 2 处；
- `if host.system() == "darwin": … else: <Linux 的做法>`——bridge 11 处、update 1 处。

在 Windows 上，第一种会走进 macOS 的分支（去读 `~/Library/…`、用 `/private/tmp`），第二种会走进 Linux 的分支（去写 systemd unit）。没有一处会报「不支持这个平台」，都是悄悄走错路。路线图的原则是「未知平台拒」（第 1 节「结构化原则」第 6 条）。

另外，POSIX 专有的调用散在各模块里：`fcntl.flock` 5 处（daemon、bridge、migrate、telemetry、launcher）、`fcntl.F_GETPATH` 1 处（outbox，macOS 专有）、`os.killpg` / `start_new_session` / 进程组信号在 scheduler。Windows 分支（PR #43 / #59，sanr/T0094、T0118、T0119）为了跑起来，在这些地方各自加了 `if is_windows()`，一共改了 `ticketd/` 下 29 个文件，和 main 冲突越来越多。

路线图已定：**先做本 change，再合并 Windows 的 PR**（第 5 节「已拍板」第 4 条）。

## What Changes

- **平台枚举**：`host.system()` 只返回 `"darwin"`、`"linux"`、`"windows"` 三个值之一（`host.DARWIN` / `LINUX` / `WINDOWS`），其他平台抛 `host.UnsupportedPlatform`。加 `host.is_darwin()`、`host.is_windows()`。
- **二选一改成显式**：所有 `not is_linux()` 改成 `is_darwin()`；`system() == "darwin"` 的 else 分支改成显式判断 Linux。走到「这个功能在本平台没有实现」的地方抛 `UnsupportedPlatform`，不再悄悄走另一个平台的路。**macOS 和 Linux 上的行为一点不变。**
- **POSIX 调用收进 host**：
  - `host.file_lock(f, blocking)`：替代 daemon、bridge、migrate、telemetry 里的 `fcntl.flock`。
  - `host.fd_path(fd)`：替代 outbox 里 macOS 专有的 `F_GETPATH`。
  - `host.spawn_group_kwargs()`、`host.kill_group(pid, sig)`：替代 scheduler 里的 `start_new_session=True` 和 `os.killpg`。
  - 这一期这些函数只实现 macOS / Linux（就是把现有代码搬过来），Windows 上抛 `UnsupportedPlatform`。Windows 分支变基时把它的实现填进这几个函数，而不是散在各处。
- **`launcher.py` 例外**：它装在版本目录外，按设计只用标准库、不导入 ticketd 包（文件头和单测都钉着），自己的 `fcntl` 和 `fork` 留在原处，加注释说明。
- **静态守卫**：单测扫 `ticketd/`（除 `host.py`、`launcher.py`、`procs.py`、`perms.py`、`bridge.py` 这几个 CLAUDE.md 列明的平台文件外），不允许出现 `sys.platform`、`import fcntl`、`os.killpg`、`not host.is_linux()`。

## Non-goals

- 不实现任何 Windows 功能（Windows 分支变基时再填）。
- 不改 macOS / Linux 的任何行为、配置、生成的服务文件和沙箱设置。
- 不动 `scripts/install.sh` / `uninstall.sh`（shell 脚本自己按 `uname` 分支，已经是显式的）。
- 不合并 Windows PR。
