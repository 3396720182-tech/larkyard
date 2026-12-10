## 1. 并主线

- [x] 1.1 把 origin/main 的新提交合进 `sanr/T0094-windows-native`，全部单测、Windows 单测和一行安装 CI 通过（合在本分支里；CI 待推送后跑）
- [ ] 1.2 PR #43 合进 main；`sanr/T0094-windows-native` 快进到合并提交（旧的一行安装地址拿到新脚本）
- [x] 1.3 `docs/spec.md` §3.2 写「调整（T0118）」：受管安装和自动更新在 Windows 上支持；§11 写「调整（Windows）」

## 2. 门槛、联接点和平台判断（先写测试）

- [x] 2.0 门槛（实现为启动器里的 `WINDOWS_MANAGED` 标记，见 design「实现记录」）：切受管、装更新、回滚清单、手工切回、启动器切回都不落到它以下

- [x] 2.1 `host.is_link`、`host.make_dir_link`（Windows 联接点，其他平台相对符号链接）；`update` / `bootstrap` / `workspace` 里的 `is_symlink()` 换成它
- [x] 2.2 `launcher.switch` 的 Windows 分支：三步切换 + `current` 缺失时的补救，都在 `update-state.json.lock` 里；`_manual_rollback`、`adopt` 的切换挪进锁里；只读路径不补救；单测覆盖每一步之间被打断、切换时有并发读
- [x] 2.2a `bin/ticket.cmd` 先 `realpath` 再进 `sys.path`
- [x] 2.3 `update.prune` 删不掉（被占用）时跳过、下次再删

## 3. 启动器（`ticketd/launcher.py`，只用标准库）

- [x] 3.1 开机时刻（`GetTickCount64`）、`--fresh` 视为重启、不计睡眠的时钟（`QueryUnbiasedInterruptTime`）、`write_state` 遇占用短重试（锁的 Windows 分支已有）
- [x] 3.2 外层 `supervise`：单实例锁 `winsvc.lock`、`winsvc.pid`、清残留停机请求、`service.env` / `PYTHONUTF8` / `TICKETD_SUPERVISOR_PID`、按每轮退出码决定下一步、连续失败退回 `launcher.prev.py`
- [x] 3.3 每轮 `once`：补救 `current` → `decide` → 起守护进程（真实版本目录）→ 看门狗线程（`O_EXCL` 写带标记的停机请求，不覆盖用户的）→ 以守护进程退出码退出
- [x] 3.4 单测（mock `host.system()` 和子进程）：崩 3 次切回、卡住超时切回、睡眠不计时、快速启动关机后重给试用期、用户停机退出、看门狗停机立即下一轮、新启动器出错退回旧的、状态文件被占用
- [x] 3.5 POSIX 分支行为不变（现有 launcher 单测全过）

## 4. 验签、打包

- [x] 4.1 `updsig` 在 Windows 上只试固定候选（注册表的 Git 安装目录 → `%ProgramFiles%\Git` → 系统 OpenSSH），不按 PATH、不经 `git_bash()`；单测：PATH 里放假的 `ssh-keygen.exe` 和 `git.exe`
- [x] 4.2 `release.py build_package`：`eol=crlf` 的文件换成 CRLF；仓库文件有 Windows 建不出来的路径就拒绝，`vendor/` 只告警；同一 tag 两次打包相同
- [x] 4.3 `update.copy_tracked` 同样换行；Windows 上解包跳过 `vendor/`

## 5. 受管安装和切换（`update.py`、`bootstrap.py`、`wininstall.py`、`winsetup.py`）

- [x] 5.1 `bootstrap` 的 Windows 分支：不装 Node 运行时、不建 `bridge/current`；`update.confirm` 在 Windows 上不调 `bridge.note_pending`
- [x] 5.2 从更新源装受管安装（入网电脑）：单独的取包函数（复用换钥 / 暂停 / 验签 / 格式检查，序号允许相等，不低于 `WINDOWS_MIN`，不写 `update.pending`）→ `bootstrap.install(update_url=False)`
- [x] 5.3 切换函数（D9，复用 `migrate.py` 骨架，记录在 `migrate/windows-adopt.json`）：前提检查、备份、停旧托管进程、计划任务和启动文件夹快捷方式改指外层启动器（工作目录 `~/.ticketd/app`）、用户 PATH 和 `service.env` 去掉克隆 `bin`、主会话约定、启动并确认心跳、用显式构造的 PATH 执行 bridge start（失败只告警，不退回）；第 1～6 步每步记 `done`，失败倒序退回
- [x] 5.4 三个入口：`winsetup` 服务那一步、`ticket enroll` 成功之后、`ticket update adopt`；`adopt --undo`
- [x] 5.5 `bootstrap.ps1`：默认分支 `main`，旧分支干净时切过去；`LARKYARD_ENROLL`（完整入网参数）传给 `winsetup`；`winsetup` 顺序改为认主人 → 入网 → 切受管
- [ ] 5.6 （未做，改由真机验收 8.2 确认）先在 windows-latest 上用真实 srt 试：`srt windows-install` 授予的读权限是否覆盖新解出的版本目录；不覆盖就按 D10 的退路补；`console` / `diag` 禁读不变
- [x] 5.7 `cli.py`：Windows 上放开 `update`，bridge 相关仍报暂不支持；`doctor` 的自动更新一项（克隆装法提示「重跑安装那一行」）；`doctor` 在 Windows 上给的修复命令能在 PowerShell 里直接跑
- [x] 5.8 单测：bridge start 失败时切换保留、只告警；切换第 1～6 步每一步失败都退回到逐字节相同的服务定义、PATH、主会话约定；有工单在跑不切；通道版本低于门槛不切；`--undo` 后再切不拉黑；worker / `LARK_CHANNEL=1` 拒绝；macOS / Linux 的 golden 不变

## 6. CI（windows-latest）

- [x] 6.1 （已写好，待推送后 CI 跑）新任务「Windows 自动更新演练」：临时密钥签两版包 → `file://` 更新源 → 装 v1 受管安装、真注册计划任务 → 发 v2 → 守护进程下载、切换、退出 75、启动器拉起、确认 → 发一个启动即崩的 v3 → 切回 v2 并拉黑 → `adopt --undo` 回到克隆
- [ ] 6.2 现有 macOS / Ubuntu 任务全过

## 7. 文档

- [x] 7.1 README 中英「原生 Windows」一节：自动更新、重跑一次切过去、退回办法
- [x] 7.2 CHANGELOG；`docs/spec.md` 的调整

## 8. 真机验收（一台公司 Windows 电脑，约 30 分钟，上线前必须做）

- [ ] 8.1 重跑安装那一行：从克隆装法切到受管安装，没有弹管理员确认（沙箱已装过的前提下）
- [ ] 8.2 主会话里派一张小单：worker 能执行 `ticket report`，读不到 `~/.ticketd/console`
- [ ] 8.3 发一个测试版本到 canary 通道（只这台电脑在 canary）：空闲时自动换上、试用期确认、没有窗口闪出来
- [ ] 8.4 发一个故意起不来的测试版本：自动切回，收到私信
- [ ] 8.5 合盖睡眠一晚、重启电脑、注销再登录、试用期内直接关机（快速启动）：服务都自己回来，试用期内关机的不被切回
- [ ] 8.6 `ticket update adopt --undo` 回到克隆装法，再重跑一行切回来
- [ ] 8.7 杀毒软件 / 公司终端管控没有拦截（看 Windows 安全中心的记录）
