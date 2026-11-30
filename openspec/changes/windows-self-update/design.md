## Context

- macOS / Linux 的自动更新（§11）：受管安装把每个版本解到 `~/.ticketd/app/versions/<版本>/`，`current` 是相对符号链接；服务跑版本目录外的 `launcher.py`，它每次被 launchd / systemd 拉起时做试用期判断，然后 `exec /bin/sh current/bin/ticketd`；守护进程装好新版本后按退出码 75 退出，由服务管理器重新拉起；试用期内 `fork` 出看门狗，超时 SIGTERM / SIGKILL。开机时刻读 `sysctl kern.boottime` / `/proc/stat`，验签用 `ssh-keygen -Y verify`。
- 原生 Windows（§3.2，`sanr/T0094-windows-native`，PR #43）：计划任务（登录时触发）用 `pythonw -m ticketd.winsvc run` 起常驻的托管进程，它拉起守护进程（子进程），退出码 75 立即重拉，其他退出等 10 秒；停机靠 `daemon.stop` 文件；托管进程还负责 `winsvc.pid`（`winsvc stop` 超时后按它结束）、`TICKETD_SUPERVISOR_PID`（守护进程把 worker 作业对象的句柄复制给它，重启后才找得回作业）、注入 `service.env`、`PYTHONUTF8`、启动时清掉残留的 `daemon.stop`。跨平台文件锁 `host.FileLock` 和 `launcher.locked` 的 Windows 分支都已经用 `msvcrt.locking`（非阻塞 + 循环）。服务跑的就是克隆里的代码；`launcher.py` 在 Windows 上只要求能导入，`ticket update` 报「暂不支持」。
- 远端 Windows 分支已合过 main 到 0.3.14 之后，落后 main 3 个提交，和 main 的差异约 43 个文件、+3400 行，都在 PR #43 里审过。
- Windows 同事都入网了：`ticket enroll` 已按控制台给的指纹信任了 main / backup 两把发版公钥，更新源是控制台的 `/api/v1/updates/`。入网要求 `TICKETD_OWNER` 已是有效 open_id、在终端里执行、输入 yes 和私信里的确认码。

## Goals / Non-Goals

**Goals**
- Windows 和 macOS / Linux 同一条版本线、同一个签名包、同一套检查 / 下载 / 试用期 / 切回 / 拉黑逻辑；平台差异只在「怎么指向当前版本」「谁来拉起守护进程」「去哪找 ssh-keygen」「怎么判断重启过」四处。
- 入网的 Windows 电脑上服务跑的一律是验过签名的包。
- 已装的 Windows 电脑重跑一次安装那一行就切过去，失败自动退回到克隆装法。
- macOS / Linux 的行为和生成文件逐字节不变。

**Non-Goals（第一批）**
- Windows 上的打包 bridge、bridge 随版本换新、`ticket bridge adopt / restart`、空闲换新：Windows 继续用 npm 装的 bridge。
- `ticket migrate` 的早期私有版迁移、离线升级包。
- 没入网的开源 Windows 用户的签名安装器（他们照旧从克隆运行；配了 `TICKETD_UPDATE_URL` 并 `trust` 过公钥的可以手动 `ticket update adopt`）。

## Decisions

### D0 Windows 最低版本门槛

- 第一个支持 Windows 受管安装的版本记为 `WINDOWS_MIN`（代码常量，等于本变更发出的版本号）。在 Windows 上：切到受管安装（D8）时通道上的版本低于它就保持克隆装法；守护进程不装、回滚清单不切、`ticket update rollback` 不切、启动器不切回到低于它的版本（低于它的版本里的启动器不支持 Windows：`os.symlink`、`exec /bin/sh`）。启动器要切回的 `from` 低于门槛时按 `rollback_failed` 处理（接着跑新版本、私信），不切。
- 这样合并 PR #43、一行安装改默认分支可以在发版之前做：这段时间里重跑的同事照旧是克隆装法，等带门槛的版本进 stable 之后再重跑一次才切。

### D1 `current` 在 Windows 上用目录联接点，切换和补救都在状态锁里

- 选项：符号链接（Windows 上要开发者模式或管理员，公司电脑上不可控）；指针文件（所有按 `app/current/...` 写的路径——PATH、主会话约定、bridge 的 `LARKYARD_TICKET_BIN`、`workspace.py`、`update.is_managed`——都要改成先读文件）；**目录联接点**（junction，普通用户就能建，`_winapi.CreateJunction`；Python 3.8+ 的 `os.readlink`、`os.path.realpath` 认得它）。
- 联接点不能像符号链接那样 `rename` 覆盖，切换分三步：建 `current.new-<pid>` → `current` 改名为 `current.old-<pid>` → `current.new-<pid>` 改名为 `current` → `os.rmdir` 删旧的联接点（只删链接本身；**不用** `shutil.rmtree`）。
- **所有切换和补救都在 `update-state.json.lock` 里做**（现在 `install` 的切换在锁内，`_manual_rollback` 和 `adopt` 的切换在锁外，Windows 上一并挪进锁里；macOS / Linux 上挪进锁里不改变行为）。补救只由持锁的写路径和启动器做：`current` 不在而有 `current.new-*` 就把它改成 `current`（试用期状态已经指向它），只有 `current.old-*` 就改回来，多余的残留删掉。只读路径（`ticket update status`、worker 里、守护进程每拍的读）遇到 `current` 缺失不改名，按状态里的 `to` / `version` 推断。
- 判断「是不是链接」统一走 `host.is_link(path)`：`islink` 或 Windows 上 `st_reparse_tag == IO_REPARSE_TAG_MOUNT_POINT`。`update.py`、`bootstrap.py`、`workspace.py` 里的 `is_symlink()` 都换成它（macOS / Linux 上等价）。
- 代码按真实版本目录跑：启动器给守护进程的是 `versions\<版本>`；`bin\ticket.cmd` 现在把 `%~dp0..`（经过联接点）放进 `sys.path`，改成先 `os.path.realpath` 再放，否则切换发生在一条命令运行期间时，晚导入的模块会来自另一个版本（`bin/ticket` 已经用 `pwd -P`）。

### D2 常驻的托管循环固定不变，每一轮用子进程跑一次启动器

- macOS 上启动器是「每次被服务管理器拉起、判断完就 exec」，所以新启动器下一次拉起就生效。Windows 的计划任务只在登录时拉起一次。为了保持同样的语义，拆成两层：
  - **外层（常驻，固定）**：计划任务跑 `pythonw ~/.ticketd/app/launcher.py supervise --home <数据目录>`。它只做现在 `winsvc.run` 做的事：单实例锁（沿用 `winsvc.lock`，和克隆装法的托管进程互斥）、写 `winsvc.pid`、启动时清掉残留的停机请求、注入 `service.env` 和 `PYTHONUTF8`、设 `TICKETD_SUPERVISOR_PID`（作业对象句柄仍交给这个常驻进程）、循环起「一轮」并按它的退出码决定立即重来 / 等 10 秒 / 退出。这一层几行，刻意不放判断逻辑。
  - **一轮（子进程，每次重新读文件）**：`python ~/.ticketd/app/launcher.py once [--fresh]`：补救 `current`（D1）→ `decide()`（和 macOS 同一份：计启动次数、超时或启动 3 次切回、重启后重给一次试用期）→ 起守护进程（`python.exe`，无窗口，以真实版本目录运行，输出追加到原来的日志）→ 试用期内起看门狗线程 → 等守护进程退出 → 以守护进程的退出码退出。
- 启动器确认时照旧原子替换 `app/launcher.py`；下一轮自然用新文件。新文件运行时出错只影响这一轮：外层按「其他退出」等 10 秒重来，连续失败时外层退回到上一份能用的启动器（替换前把旧文件留成 `launcher.prev.py`），不会让服务停到下次登录。外层自己的代码要等下次登录才换，所以外层的接口（参数、退出码约定）只增不改。
- 看门狗：线程，用不计睡眠的时钟（D4）等到剩余试用期 + 30 秒；在锁里重读状态，还是同一个 `token` 且没确认就记 `timed_out`，用 `O_EXCL` 写一个带 `watchdog` 标记的停机请求（用户的停机请求已经在就不覆盖，按用户的来），60 秒后守护进程还在就结束它。这一轮退出码表示「看门狗停的」，外层立即起下一轮，`decide()` 按超时切回。
- 退出码约定：75（装了更新）立即下一轮；用户停机请求在 → 外层退出；看门狗停的 → 立即下一轮；其他 → 10 秒后下一轮。
- 计划任务和「启动」文件夹快捷方式的工作目录改为 `~/.ticketd/app`（现在是克隆目录，克隆被删任务就起不来）。

### D3 停服务

- `python -m ticketd.winsvc stop` 和卸载照旧写 `daemon.stop`、按 `winsvc.pid` 等待和兜底结束，外层看到用户停机请求就退出。命令行入口在受管安装里从 `current` 运行。

### D4 Windows 上怎么判断「重启过」、怎么计时

- **重启判断**：Windows 默认开着快速启动，「关机」是内核休眠，开机时长不清零，按 `GetTickCount64` 算开机时刻认不出这种关机；而更新恰好在空闲时装，下班前装好、试用期内关机很常见，不处理的话第二天登录会被按超时切回并拉黑。所以 Windows 上把「外层是这次登录新起的」当成重启信号：外层起的第一轮带 `--fresh`，`decide()` 在 `--fresh` 时把 `rebooted` 当真（只影响「过了 deadline 要不要重给一次试用期」，仍然只给一次）。开机时刻照旧记 `time.time() - GetTickCount64()/1000`，两者任一成立都算。注销再登录也会被当成重启，代价只是多给一次试用期。
- **计时**：看门狗用 `QueryUnbiasedInterruptTime`（不含睡眠和休眠）。Windows 上 `time.monotonic` 包含睡眠，合盖过夜会被当成试用期超时。

### D5 写状态文件要能重试

- Windows 上 `open()` 打开的文件不能被改名覆盖，守护进程每拍、看门狗每 5 秒都不加锁读 `update-state.json`，杀毒软件扫描新文件也会占着；`os.replace` 这时报 `PermissionError`。启动器不能导入 `host`（`host.replace` 有重试），所以 `launcher.write_state` 自带同样的短重试（最多约 2 秒），再失败才抛。否则会出现「已经切回、状态没写成」。

### D6 ssh-keygen 的位置

- Windows 上只试固定候选，不经过 PATH，也不经过 `host.git_bash()`（它会按 `CLAUDE_CODE_GIT_BASH_PATH` 和 PATH 上的 `git` 找）：注册表里 Git for Windows 的安装目录（`HKLM` / `HKCU\Software\GitForWindows\InstallPath`）下的 `usr\bin\ssh-keygen.exe` → `%ProgramFiles%\Git\usr\bin\ssh-keygen.exe` → `%SystemRoot%\System32\OpenSSH\ssh-keygen.exe`。都验不过内置的探测签名就报「自动更新未启用」。探测签名挡得住「总是返回成功」的假程序，固定候选是再加一层。
- POSIX 分支不在本变更里改（它找不到 `/usr/bin/ssh-keygen` 时会退回 PATH，这是现状）。技能签名（§12）也走这个函数。

### D7 同一个包给所有平台

- `release.py build_package` 按 `.gitattributes` 的 `eol=crlf`（`*.cmd`、`*.ps1`）把这些文件换成 CRLF 再打包（git 对象里存的是 LF）。`update.copy_tracked`（`adopt` 从克隆拷文件）做同样的转换，同一版本两种来源的文件一致。同一 tag 两次打包仍然逐字节相同。签名针对整个包，主会话约定的摘要只算 `.tmpl`，不受影响。
- 打包时检查 Windows 上建不出来的路径（保留名、`<>:"|?*` 和控制字符、以点或空格结尾、大小写不同的重名、相对路径超过 150 个字符）：仓库自己的文件出现就拒绝打包；`vendor/`（第三方依赖，Windows 第一批不用）只告警，Windows 上解包时跳过 `vendor/`，免得一个依赖的文件名挡住全平台发版。

### D8 入网的电脑从签名包装起；克隆只当安装工具

- 选项：做一个 PowerShell 版签名安装器 `install.ps1`（对标 `install.sh`）；或**复用入网建立的信任**：安装工具（克隆里的 `winsetup`）用已信任的两把公钥从控制台取签名包。选后者：不用在 PowerShell 里重写验签（PowerShell 5.1 的管道会把字节按字符串重新编码，传给 `ssh-keygen` 的数据要绕开管道，容易错），控制台也不用多发一个文件。代价：第一次安装时跑的安装工具来自 GitHub（和现在一样），服务跑的代码是签名包。
- **取包不走 `update.check`**：它在序号等于已接受的最大序号时判「same」不下载（`adopt --undo` 后再切回就是这样），克隆比通道新时判「降级」，还会写 `update.pending`——新守护进程起来后去装它，解包报「就是当前版本」，接着把当前版本拉黑。改为单独一个函数：取通道清单和签名 → 换钥、暂停、验签、格式、产品名、通道检查（复用 `update` 里的这些函数）→ 序号允许等于最大序号 → 版本不低于 `WINDOWS_MIN` → 包下到临时目录、核对大小和 SHA-256 → 调现成的 `bootstrap.install(..., update_url=False)`（它已经做了解包、拷启动器、在锁里切 `current`、写 `confirmed`、信任公钥、记下清单），不写 `update.pending`。
- `winsetup` 的顺序：Claude 登录 → 沙箱 → bridge profile → 工作区约定 → 克隆服务（和现在一样）→ `lark-channel-bridge start` → 认主人 → **入网**（给了 `LARKYARD_ENROLL` 且还没入网、标准输入是终端时，交互执行 `ticket enroll`；`LARKYARD_ENROLL` 是控制台给的完整参数串：地址、入网码、两个指纹；不在终端里就跳过并提示）→ **切到受管安装**（D9，已入网或配了更新源并信任了公钥时）→ `ticket doctor`。入网必须在认主人之后：它要 `TICKETD_OWNER`。
- `ticket enroll` 在 Windows 的克隆装法上成功之后，接着走 D9（控制台现在给的「先装、再入网」两行也能切过去）。
- 一行安装的默认分支改为 `main`。克隆当前在 `sanr/T0094-windows-native` 且工作树干净时切到 `main`；有本地改动就照旧用克隆、提示一句。PR #43 合并后把 `sanr/T0094-windows-native` 快进到合并提交。

### D9 从克隆装法切到受管安装（Windows）

- 复用 `ticketd/migrate.py` 已有的骨架（查 running 工单、等 `daemon.lock` 放开、等心跳、先记再改、每步记 `done`、倒序退回），加一个 Windows 服务后端；记录放在 `~/.ticketd/migrate/windows-adopt.json`，不和 `ticket migrate` 的 `state.json` 混用（以后在 Windows 上放开 `migrate` 时不会被当成「迁移过」）。三个入口（`winsetup`、`ticket enroll` 之后、`ticket update adopt`）调同一个函数。
1. 前提：不在 worker 里、不在 `LARK_CHANNEL=1` 的会话里；没有 `running` 的工单；能建联接点；`ssh-keygen` 可用；通道版本不低于 `WINDOWS_MIN`。不满足就保持克隆装法并说明原因（`winsetup` 里记 ⚠️，其余照做）。
2. 取包并装好受管安装（D8），`update-state.json` 记 `label`、`service_env`、`adopted_from=<克隆目录>`。
3. 备份：`service.env`、导出的计划任务 XML、用户 PATH 原值、「启动」文件夹快捷方式、主会话约定。
4. 停旧托管进程（`winsvc.stop`），拿得到 `daemon.lock` 才算旧守护进程退出（最多 90 秒）。
5. `service.env` 的 PATH 和用户 PATH：去掉克隆的 `bin`，`current\bin` 放最前（`wininstall.service_path` 加受管模式）；计划任务改跑外层启动器，工作目录 `~/.ticketd/app`；主会话约定里的 `<克隆>/bin/ticket`（`C:/…`、`C:\…` 两种写法）改成 `current` 的路径（`update._rewrite`）。
6. 启动，90 秒内要有新心跳，且跑的是 `current` 指向的版本。
7. 重启 bridge：bridge 只在 `start` 时把**当前进程的** PATH 写进它的启动脚本，而 `ticket enroll` / `adopt` 是在旧 PATH 的窗口里跑的，改注册表、广播都改不到这个进程。所以显式构造新 PATH（同第 5 步）传给 `lark-channel-bridge start`，不用继承来的。**这一步失败只告警、不退回**：真机上 npm 装的 bridge 会因为和本变更无关的原因起不来（2026-11-30 一台公司电脑重跑安装时 `start` 退出码 1）；主会话约定里写的是 `current` 的绝对路径，bridge 沿用旧 PATH 时 `ticket` 照样指向受管安装，为它退回整个切换反而让电脑卡在克隆装法上。告警里给出 bridge 日志位置，`doctor` 单列。
- 第 1～6 步任何一步失败（含 Ctrl-C）按 `done` 倒序退回：计划任务、PATH、`service.env`、主会话约定放回，重新起克隆的托管进程；这次建的 `current` 和 `launcher.py` 撤掉（版本目录留着）。
- `ticket update adopt --undo`（Windows）：有 `running` 的工单或克隆目录不在了就不动；否则按备份改回克隆装法（含第 7 步的 bridge），删 `current` 和启动器，记 `unadopted`。

### D10 worker 沙箱里执行 `ticket`

- srt 的设置只有可写 / 禁读 / 禁写三项，`srt-sandbox` 账户的读权限是 `srt windows-install` 时一次授予的；worker 用的 `bin` 已经是守护进程自己的版本目录。要确认的是：那次授予的读权限会不会自动带到之后新解出的 `versions\<版本>` 上（看授予的是不是可继承的 ACL、作用在哪一级目录）；`~/.ticketd/console`、`~/.ticketd/diag` 仍禁读。
- 带不上的话：解包后由守护进程（非沙箱）给新版本目录补上同样的读权限，或者把受管安装的代码目录放到 `~/.ticketd` 之外（`TICKETD_APP`）。实现前先在 windows-latest 上用真实 srt 试出来，结论写回这里。真机验收单列。

### D11 `ticket update` 在 Windows 上放开

- `status / check / trust / hold / resume / rollback / adopt [--undo]` 可用（worker 里照旧只能 `status`、`check`）；`ticket doctor` 的自动更新一项在 Windows 上照常显示；克隆装法上「不是受管安装」的提示在 Windows 上改成「重跑一次安装那一行」（现在提示的 `ticket update adopt` 在 Windows 上还不能用）。`doctor` 在 Windows 上给的修复命令要能在 PowerShell 里直接跑（现在「主会话约定不一致」提示的是 `scripts/setup-workspace.sh`，PowerShell 里跑不了）。
- bridge 相关仍报「暂不支持」：`update.confirm` 在 Windows 上不调 `bridge.note_pending`，`bootstrap` 不装 Node 运行时、不建 `bridge/current`，`update.prune` 不看 bridge。

## Risks / Trade-offs

- **杀毒软件 / 公司终端管控**：常驻的 `pythonw.exe` 拉起 `python.exe`、改名联接点、在用户目录下解出脚本，可能被拦或隔离。缓解：真机验收；状态写入有重试（D5）。
- **删旧版本目录时文件被占用**（日志、`__pycache__`）：`prune` 删不掉就跳过、下次再删。
- **外层托管循环的代码要等下次登录才换**：所以外层刻意很小、接口只增不改（D2）。
- **计划任务的失败重试**是否会在外层非零退出时重新拉起，要真机确认；「启动」文件夹的退路没有重试。
- **首次安装工具不签名**（D8）：和现状一样；服务代码签名。
- **Windows 的 bridge 版本落后**：第一批里 Windows 的 bridge 仍是 npm 上的上游 0.7.1。

## Migration Plan

1. 合 PR #43 进 main（先把 main 的 3 个新提交合进分支，全部单测、Windows 单测和一行安装 CI 通过）；旧分支快进到合并提交。因为有 D0 的门槛，这一步可以在发版前做。
2. 按本变更实现，单测（mock `host.system()` 两个平台）+ windows-latest 上的自动更新演练任务（含真实 srt 的读权限试验）。
3. 在一台真实的 Windows 公司电脑上过验收表（tasks 第 8 节）。
4. 发版（`release.py ship`，同一个包，版本号写进 `WINDOWS_MIN`）。macOS / Linux 照常自动更新。
5. Windows 同事重跑一次安装那一行（T0117 的提醒本来就是这么说的），之后自动更新。
6. 控制台另开单：Windows 版本提醒改回和 Mac 比同一个版本，开通页的 Windows 段改成带入网参数的一行。
- 回滚：单台电脑 `ticket update adopt --undo` 回到克隆装法；整体有问题就发回滚清单（不会切到 `WINDOWS_MIN` 以下）。

## Open Questions

- bridge 什么时候也在 Windows 上随版本更新（第二批）。
- D10 srt 读权限能否自动覆盖新版本目录。

## 审查记录

规格草案经一路独立审查（只读、对照代码），提出 12 条，全部采纳并改进本文：发版前就切换会切到不支持 Windows 的旧包（→ D0）；切换和补救不在同一把锁里（→ D1）；常驻进程热加载启动器出错会停服务（→ D2 改成每轮子进程）；入网排在认主人之前（→ D8 顺序）；复用 `update.check` 会被「same / 降级」挡住并留下导致拉黑的待安装记录（→ D8 单独取包）；快速启动认不出关机（→ D4）；bridge 拿不到新 PATH（→ D9 第 7 步）；状态文件改名和读取冲突（→ D5）；漏了托管进程的几项职责和任务的工作目录（→ D2）；和 `migrate` 的状态文件冲突（→ D9）；ssh-keygen 仍间接依赖 PATH（→ D6）；`ticket.cmd` 不解析联接点、srt 没有「可读范围」设置、`copy_tracked` 的换行、`vendor/` 文件名挡发版（→ D1、D10、D7）。

## 实现记录（2026-11-30）

- **D0 的门槛改成内容标记，不用版本号常量**：`ticketd/launcher.py` 里有 `WINDOWS_MANAGED = 1` 的版本才支持 Windows 受管安装。`launcher.windows_capable(版本目录)` 读文件判断（不导入）；`winadopt` 在解包前读包里的这一个文件判断。好处：不用在代码里预先写死「下一个版本号」，发版时版本号怎么定都不影响门槛。挡住的地方和设计一致：切到受管安装（通道上的包没有标记就保持克隆装法）、`update.unpack`（Windows 上拒绝，拉黑这个版本）、`launcher.switch`（Windows 上抛错：启动器切回按 `rollback_failed` 处理，手工切回记 `install_failed`）、`update.rollback_target`（只选带标记的）。
- **D2 外层退回上一份启动器**：连续 3 轮不到 30 秒就非正常结束时改用 `launcher.prev.py`（`update.install_launcher` 在 Windows 上替换前留下的）。守护进程本身反复崩溃也会触发，这时两份启动器做的是同样的判断，无害。
- **D9 第 6 步**只核对「90 秒内有新心跳」，没有另外核对「跑的是 current 指向的版本」：外层每一轮都按 `realpath(current)` 起守护进程，新心跳只能来自它；版本不对时守护进程自己的 `self_check` 也会报。
- **D9 的服务环境**用 `wininstall.Layout(managed=…)` 区分两种布局（PATH 里的 bin、计划任务的命令和工作目录），切换和退回都是「按另一种布局重装服务」；退回时 `service.env` 和用户 PATH 用备份的原值。
- **D10 没有在 CI 上试**（CI 的 Windows 任务按 `TICKETD_WIN_SANDBOX=off` 跑，不装 srt 的系统账户）：留给真机验收 8.2。如果 srt 授予的读权限不覆盖新解出的版本目录，现象是 worker 里执行 `ticket report` 报找不到文件或没有权限；退路按 D10。
- **`ticket doctor` 的「主会话约定不一致」提示**在 Windows 上给出能在 PowerShell 里直接粘贴的命令（经 Git Bash 跑 `setup-workspace.sh`）。

- **代码审查补的三处**（独立审查代理，2026-11-30）：
  - `launcher.switch` 第 3 步改名失败时把旧链接改回 `current`。否则守护进程里的安装或手工切回失败后，`current` 要等到下一轮启动器补救才回来。
  - Windows 上一个固定位置都找不到 `ssh-keygen` 时，返回系统 OpenSSH 的固定路径，验签如实失败，不再用裸名交给 PATH 去找。
  - 已经是受管安装时，`adopt` 从哪里跑都直接返回。以前从原来的克隆里跑会重新走一遍切换，失败时会把服务退回克隆装法。
- **退回时 `current` 晚十几秒再撤**（CI 真机演练发现）：`ticket update adopt --undo` 一般是经 `current\bin\ticket.cmd` 跑的。cmd 在 Python 退出后还要再读一次这个批处理文件，当场撤掉 `current` 会让它报「The batch file cannot be found.」，退出码变成 1（退回本身是成功的）。同一行里写 `& exit /b` 也没用，`exit /b` 同样要读文件。
  - 现在退回时先把状态写成 `unadopted`，另起一个脱离窗口的进程，等 15 秒后在状态锁里撤 `current`；状态已经不是 `unadopted` 就不动。
  - 这期间 `adopted()` 已经返回假；这期间再切换，会先撤掉残留的 `current`，再按全新切换来。
