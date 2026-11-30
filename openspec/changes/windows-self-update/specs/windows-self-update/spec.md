## ADDED Requirements

### Requirement: Windows 最低版本门槛
代码 SHALL 定义 `WINDOWS_MIN`（第一个支持 Windows 受管安装的版本）。在 Windows 上，切到受管安装、守护进程安装更新、执行回滚清单、`ticket update rollback`、启动器切回 MUST NOT 落到低于 `WINDOWS_MIN` 的版本；切到受管安装时通道版本低于它 SHALL 保持克隆装法。

#### Scenario: 发版前重跑安装
- **WHEN** PR #43 已合进 main、带门槛的版本还没进 stable，同事重跑安装那一行
- **THEN** 保持克隆装法、照常可用，提示新版本发出后再跑一次

#### Scenario: 切回目标太旧
- **WHEN** 试用期内新版本崩溃，而 `from` 低于 `WINDOWS_MIN`
- **THEN** 不切回，接着跑新版本并私信主用户

### Requirement: Windows 的受管安装用目录联接点指向当前版本
在 Windows 上，受管安装的 `~/.ticketd/app/current` SHALL 是指向 `versions/<版本>` 的目录联接点，建立和切换 MUST NOT 需要管理员权限或开发者模式。切换 SHALL 按「建新联接点 → 旧的改名 → 新的改名为 `current` → 删旧联接点（只删链接）」进行。所有切换和补救 SHALL 在 `update-state.json.lock` 里进行；`current` 缺失而有切换残留时，只有启动器和持锁的写路径 SHALL 补救（优先新的，其次旧的），只读路径 MUST NOT 改名。代码 SHALL 按联接点解析后的真实版本目录运行（守护进程和 `ticket.cmd` 都是）。判断「是不是链接」SHALL 在三个平台上都认联接点。macOS / Linux 的 `current` 仍是相对符号链接，行为不变。

#### Scenario: 普通用户切换版本
- **WHEN** 普通权限的 Windows 用户上，守护进程空闲时装好 0.3.17
- **THEN** `current` 解析到 `versions\0.3.17`，`versions\0.3.16` 目录和里面的文件都还在

#### Scenario: 切换到一半断电
- **WHEN** `current` 已改名为 `current.old-123`、`current.new-123` 还没改名时电脑断电
- **THEN** 下次登录时启动器把 `current.new-123` 改成 `current`，按试用期流程启动新版本

#### Scenario: 切换时有命令在读
- **WHEN** 守护进程正在切换，同时用户执行 `ticket update status`
- **THEN** `status` 不改名、按状态显示版本，切换照常完成，状态和 `current` 一致

#### Scenario: 删旧联接点不删目标
- **WHEN** 切换完成、删除旧的联接点
- **THEN** 旧联接点指向的版本目录内容不变

### Requirement: Windows 上常驻托管循环 + 每轮子进程执行试用期
在 Windows 上，计划任务（或退回的「启动」文件夹快捷方式）SHALL 运行版本目录外的 `~/.ticketd/app/launcher.py`。它的常驻外层 SHALL 只负责现有托管进程的职责（单实例锁与克隆装法共用、`winsvc.pid`、清残留停机请求、注入 `service.env`、`TICKETD_SUPERVISOR_PID`）并循环起「一轮」；每一轮 SHALL 是一个重新读取 `launcher.py` 的子进程：执行和 macOS / Linux 相同的试用期判断（计启动次数、超时或启动 3 次切回 `from`、试用期内重启过就重给一次试用期），再把守护进程作为子进程、以 `current` 解析后的版本目录运行。外层这次登录起的第一轮 SHALL 视为重启过（Windows 快速启动的关机不清零开机时长）。守护进程退出码 75 SHALL 立即重新拉起；收到用户的停机请求 SHALL 随之退出；其他退出等 10 秒后重新拉起。试用期内 SHALL 有看门狗：按不计睡眠的时钟等到剩余试用期 + 30 秒仍未确认，就记 `timed_out`、请求守护进程停机（用户的停机请求已在时不覆盖）、60 秒后结束它，下一轮按超时切回并拉黑。新的 `launcher.py` 运行出错时 SHALL 只影响这一轮，连续失败时外层退回上一份启动器。写 `update-state.json` 遇到文件被占用 SHALL 短暂重试。

#### Scenario: 新版本起不来
- **WHEN** 0.3.17 的守护进程启动后立刻崩溃，连续 3 次
- **THEN** 启动器把 `current` 切回 0.3.16，旧版本守护进程启动后私信主用户「更新到 0.3.17 失败，已回到 0.3.16」，0.3.17 被拉黑

#### Scenario: 新版本卡住不确认
- **WHEN** 0.3.17 的守护进程一直在跑但主循环卡住，试用期过了也没确认
- **THEN** 看门狗请求停机、60 秒后结束它，启动器按超时切回 0.3.16

#### Scenario: 笔记本合盖过夜
- **WHEN** 试用期刚开始电脑就睡眠 8 小时，醒来后新版本正常运行并确认
- **THEN** 睡眠时间不算进试用期，不切回

#### Scenario: 试用期内关机（快速启动）
- **WHEN** 新版本装好后试用期还没满，用户关机，第二天开机登录
- **THEN** 新版本重新得到一次完整的试用期，不被切回

#### Scenario: 用户停服务
- **WHEN** 用户执行 `python -m ticketd.winsvc stop`
- **THEN** 守护进程按正常停机流程退出，启动器随之退出，不再拉起

#### Scenario: 启动器自身更新
- **WHEN** 0.3.17 确认后替换了 `app/launcher.py`
- **THEN** 下一轮用的是新文件里的判断逻辑，外层托管进程不用重启

#### Scenario: 新启动器有错
- **WHEN** 替换后的 `launcher.py` 每次运行都抛异常
- **THEN** 外层几次失败后退回上一份启动器，守护进程重新跑起来

### Requirement: Windows 上按固定位置找 ssh-keygen
在 Windows 上，验签 SHALL 只在固定候选里找 `ssh-keygen.exe`（注册表记录的 Git for Windows 安装目录、`%ProgramFiles%\Git`、系统 OpenSSH），MUST NOT 按 PATH 查找，也 MUST NOT 经由 PATH 上的 `git` 推出位置；两者都验不过内置的探测签名时，自动更新 SHALL 显示为未启用并说明原因。

#### Scenario: PATH 里有假的 ssh-keygen
- **WHEN** PATH 最前面的目录里有一个总是返回成功的 `ssh-keygen.exe` 和一个假的 `git.exe`
- **THEN** 验签不用它，篡改过的清单仍被拒绝

### Requirement: 一个发版包在三个平台都能装
发版包 SHALL 对所有平台相同。打包时 `.gitattributes` 标为 `eol=crlf` 的文件 SHALL 以 CRLF 写入包内；仓库自己的文件路径里有 Windows 保留名、非法字符、以点或空格结尾、大小写不同的重名、或相对路径超过 150 个字符时 MUST 拒绝打包；`vendor/` 下的第三方文件只告警，Windows 上解包时跳过 `vendor/`。`ticket update adopt` 从克隆拷文件时 SHALL 做同样的换行转换。同一 tag 两次打包的 SHA-256 SHALL 相同。

#### Scenario: 批处理文件的换行
- **WHEN** 从 tag 打包
- **THEN** 包里的 `bin/ticket.cmd` 是 CRLF，`bin/ticket`（Git Bash 用）是 LF

#### Scenario: 不合法的文件名
- **WHEN** tag 里有一个 `docs/aux.md`
- **THEN** 打包失败并指出这个路径

### Requirement: 入网的 Windows 电脑从签名包装起
Windows 一行安装（`bootstrap.ps1` → `winsetup`）在电脑已入网控制台（或配了更新源并信任了两把公钥）时，SHALL 从更新源取当前通道清单，做和 §11 相同的换钥、暂停、验签、格式、通道检查（序号允许等于已接受的最大序号），下载并核对大小和 SHA-256，用 `bootstrap.install` 解成受管安装，服务运行启动器；MUST NOT 让服务运行克隆里的代码，MUST NOT 留下待安装记录。一行安装 SHALL 接受控制台给的入网参数（`LARKYARD_ENROLL`：地址、入网码、两个公钥指纹），在认主人之后、标准输入是终端时交互执行入网；不在终端里就跳过并提示。没入网也没配更新源时 SHALL 照旧从克隆运行。一行安装的默认分支 SHALL 是 `main`。

#### Scenario: 新同事一行装好并入网
- **WHEN** 新同事在 PowerShell 里执行带入网码的一行安装，完成扫码和入网确认
- **THEN** 服务跑的是 `versions\<通道当前版本>`，`ticket update status` 显示自动更新已启用

#### Scenario: 清单签名不对
- **WHEN** 更新源上的清单被篡改
- **THEN** 不装受管安装、服务照旧（或保持克隆装法），安装结尾记 ⚠️ 并说明原因

#### Scenario: 开源用户没入网
- **WHEN** 没有入网、没有配 `TICKETD_UPDATE_URL`
- **THEN** 和现在一样从克隆运行，`ticket update status` 显示「没有配置更新源」

### Requirement: 已装的 Windows 电脑切到受管安装，失败退回
在 Windows 的克隆装法上，重跑一行安装、`ticket enroll` 成功之后、或 `ticket update adopt`，SHALL 执行同一个切换：确认没有正在运行的工单 → 装好受管安装 → 备份服务定义、用户 PATH、主会话约定 → 停旧托管进程并等数据库锁放开 → 计划任务改跑启动器、用户 PATH 和服务环境里的克隆 `bin` 换成 `current\bin`、主会话约定里的 `ticket` 路径改到 `current` → 启动并在 90 秒内确认新心跳 → 重启 bridge。任何一步失败（含 Ctrl-C）SHALL 按已完成的步骤倒序退回到克隆装法。在 worker 里或 `LARK_CHANNEL=1` 时 MUST 拒绝。克隆目录 MUST NOT 被删除。`ticket update adopt --undo` SHALL 按备份退回克隆装法。

#### Scenario: 同事重跑一次就切过去
- **WHEN** 0.3.14 克隆装法的电脑重跑安装那一行
- **THEN** 之后服务跑签名包，主会话约定里的 `ticket` 指向 `current`，bridge 的启动脚本里 PATH 是 `current\bin` 而没有克隆的 `bin`，主会话和 worker 都能执行 `ticket`，下一次发版自动更新

#### Scenario: 撤销后再切回
- **WHEN** 执行过 `ticket update adopt --undo`，再重跑安装那一行，通道清单没变
- **THEN** 照样切到受管安装，当前版本不被拉黑

#### Scenario: 有工单在跑
- **WHEN** 重跑安装时有一张 `running` 的工单
- **THEN** 不切换，提示等工单结束后再跑一次，其余步骤照做

#### Scenario: 新守护进程起不来
- **WHEN** 切换后 90 秒内没有新心跳
- **THEN** 计划任务、PATH、主会话约定都改回克隆装法，克隆的托管进程重新起来，提示原因

### Requirement: Windows 上 worker 能在沙箱里执行 ticket
受管安装后，worker 沙箱（srt）SHALL 能读取并执行守护进程所在版本目录的代码，包括之后自动更新解出的新版本目录；`~/.ticketd/console` 和 `~/.ticketd/diag` 仍 MUST 禁读，`~/.ticketd` 仍 MUST 禁写。

#### Scenario: worker 交汇报
- **WHEN** 受管安装的 Windows 电脑上一个 worker 执行 `ticket report --status ready`
- **THEN** 汇报登记成功；同一个 worker 读 `~/.ticketd/console` 下的文件被拒绝

#### Scenario: 自动更新之后
- **WHEN** 自动更新换上新版本后派一张单
- **THEN** worker 照样能执行 `ticket report`

### Requirement: Windows 上可以管理自动更新
在 Windows 上，`ticket update status | check | trust | hold | resume | rollback | adopt [--undo]` SHALL 可用（worker 里只有 `status`、`check`）。bridge 相关命令在 Windows 上仍报「暂不支持」，更新确认时 MUST NOT 记 bridge 待生效。

#### Scenario: 暂停更新
- **WHEN** Windows 用户执行 `ticket update hold`
- **THEN** 守护进程不装新版本，直到 `ticket update resume`

### Requirement: macOS / Linux 不变
本变更 MUST NOT 改变 macOS / Linux 上生成的 plist / unit、`launcher.py` 的 POSIX 行为和包内除 CRLF 文件外的字节。

#### Scenario: 服务模板不变
- **WHEN** 在 macOS 和 Linux 上用受管模式渲染服务模板
- **THEN** 和 `tests/fixtures/service/*.golden` 逐字节相同
