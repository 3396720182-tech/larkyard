## ADDED Requirements

### Requirement: 平台枚举
`host.system()` SHALL 只返回 `host.DARWIN`（`"darwin"`）、`host.LINUX`（`"linux"`）、`host.WINDOWS`（`"windows"`）之一；其他平台 SHALL 抛 `host.UnsupportedPlatform`。`host.is_darwin()`、`is_linux()`、`is_windows()` SHALL 各自判断一个平台。

#### Scenario: Windows
- **WHEN** `sys.platform` 是 `"win32"`
- **THEN** `host.system()` 返回 `"windows"`，`is_windows()` 为真，`is_darwin()`、`is_linux()` 为假

#### Scenario: 没支持过的平台
- **WHEN** `sys.platform` 是 `"freebsd14"`
- **THEN** `host.system()` 抛 `UnsupportedPlatform`

### Requirement: 平台分支都点名
有平台差异的代码 SHALL 对每个支持的平台显式判断，MUST NOT 用「不是 A 就是 B」。没有为当前平台实现的功能 SHALL 抛 `UnsupportedPlatform`，MUST NOT 走另一个平台的分支。macOS 和 Linux 上的行为 MUST 与本 change 之前一致。

#### Scenario: Windows 上写 bridge 服务文件
- **WHEN** 在 `host.system()` 为 `"windows"` 时调用 `bridge.bridge_service_file(profile)`
- **THEN** 抛 `UnsupportedPlatform`，不返回 systemd 的路径

#### Scenario: Windows 上生成沙箱设置
- **WHEN** 在 `host.system()` 为 `"windows"` 时生成工单的权限设置
- **THEN** 不加 macOS 的 Mach lookup 规则

#### Scenario: macOS 和 Linux 不变
- **WHEN** 分别在 `host.system()` 为 `"darwin"`、`"linux"` 时生成服务文件、沙箱设置、进程表
- **THEN** 结果和本 change 之前逐字节相同（现有的两平台单测全部照旧通过）

### Requirement: POSIX 调用收进 host
跨进程文件锁、从 fd 取路径、子进程自成进程组、整组发信号 SHALL 分别经 `host.file_lock` / `file_unlock`、`host.fd_path`、`host.spawn_group_kwargs`、`host.kill_group`。除 `host.py` 和 `launcher.py` 外，`ticketd/` 下 MUST NOT 出现 `sys.platform`、`import fcntl`、`os.killpg`、`os.fork`、`start_new_session=True`、`not host.is_linux()`。`launcher.py` 是例外：它按设计不导入 ticketd 包。

#### Scenario: 静态守卫
- **WHEN** 有人在 `ticketd/scheduler.py` 里写了 `os.killpg(pid, sig)`
- **THEN** `tests/test_platform.py` 失败，指出文件和行号
