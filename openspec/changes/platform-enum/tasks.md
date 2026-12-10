> 状态：已实现（平台路线图 P2-2）。2026-12-10 用户审过，「待拍板」5 条全按推荐（第 5 条：变基 Windows 分支前先问 sanr）。原生 Windows 的前置（路线图第 5 节「已拍板」第 4 条：先做本 change 再合并 PR #43 / #59）。

## 1. 规格

- [x] 1.1 proposal / design / specs（platform-enum），和用户确认「待拍板」

## 2. 测试（先写，跑一遍确认失败）

- [x] 2.1 `tests/test_platform.py`：`system()` 的三个值和未知平台抛错；`is_darwin` / `is_linux` / `is_windows`
- [x] 2.2 同一文件：静态守卫（D5）
- [x] 2.3 Windows 上走不通的地方抛 `UnsupportedPlatform`：bridge 服务文件 / 标签 / 装载、`update.service_file`、procs 的进程表、`host.shared_tmp`、`lark_cli_data_dir`、`file_lock`、`kill_group`；perms 不加 Mach lookup
- [x] 2.4 `host.file_lock`（阻塞 / 非阻塞拿不到返回 False）、`fd_path`、`kill_group` 在本机上的真实行为

## 3. 实现

- [x] 3.1 `ticketd/host.py`：枚举、`UnsupportedPlatform`、`is_darwin` / `is_windows`；`shared_tmp`、`lark_cli_data_dir` 三分；`file_lock` / `file_unlock` / `fd_path` / `spawn_group_kwargs` / `kill_group`
- [x] 3.2 procs、perms、bridge、update、workspace 的平台分支按 D2 改
- [x] 3.3 daemon、bridge、migrate、telemetry 的 `fcntl.flock` 改 `host.file_lock`；outbox 的 `_fd_path` 改 `host.fd_path`；scheduler 的 `start_new_session` / `os.killpg` 改 `host.spawn_group_kwargs` / `kill_group`
- [x] 3.4 `launcher.py`：只加注释说明例外

## 4. 文档

- [x] 4.1 spec §3.1（平台）加「调整」：平台枚举、未知平台拒、POSIX 调用在 host
- [x] 4.2 CLAUDE.md「结构」一节：平台差异的文件清单加上「POSIX 专有调用只在 host.py」
- [x] 4.3 CHANGELOG「未发布」：没有用户可见变化，写一行开发者说明

## 5. 验证

- [x] 5.1 全量单测（CI 在 ubuntu 和 macOS 上各跑一遍）
- [x] 5.2 `scripts/check_private.py`
- [x] 5.3 `scripts/selftest.py`（改了 scheduler 的进程组和 procs 的孤儿清理）

## 待拍板（2026-12-10 已定：全按推荐）

1. **未知平台（FreeBSD 等）直接抛错，不再悄悄走 macOS 或 Linux 的分支？** 推荐**是**（路线图「未知平台拒」）。ticketd 从来没在这些平台上测过。
2. **Windows 上没实现的地方抛 `UnsupportedPlatform`，这一期不写任何 Windows 实现？** 推荐**是**。Windows 的实现在 sanr 的分支里，变基时填进 host 的几个函数，这一期只把缝留好。
3. **`launcher.py` 作为例外留着自己的 `fcntl` / `fork`？** 推荐**是**。它按设计不导入 ticketd 包（单测钉着），改它要另想办法（比如复制一份最小的锁函数），收益不大。
4. **静态守卫只放行 `host.py` 和 `launcher.py`，procs / perms / bridge 也不能直接用 `sys.platform` 和 `fcntl`？** 推荐**是**。CLAUDE.md 说平台差异只放在这几个文件里，指的是「按平台分支」可以在这里写；具体的系统调用收进 host，Windows 实现就只填一处。
5. **做完后把三个 Windows 分支变基到新 main 上（不合并）？** 推荐**做，但先问过 sanr**：变基会改写它们的提交历史，sanr 如果正拿着分支验收，会对不上。
