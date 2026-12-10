## Why

原生 Windows 版（§3.2，PR #43）是一条单独的分支，装法是「克隆仓库 + 计划任务跑克隆里的代码」。macOS / Linux 的自动更新（§11）建立在受管安装上——`~/.ticketd/app/current` 符号链接、`launcher.py`（`fcntl`、`fork`、`exec /bin/sh`）、launchd / systemd 按退出码 75 拉起——这些在 Windows 上一样都没有，所以 `ticket update` 在 Windows 上直接报「暂不支持」。结果：

- Windows 同事只能手动重跑安装那一行才能更新，控制台的版本提醒对 Windows 只能比分支版本（T0117 的过渡办法）；
- 版本线是两条：每次发版都要把 main 再合一次进 Windows 分支，Windows 上的版本号还会落后于 Mac；
- 更新没有签名校验：安装那一行直接拉 GitHub 分支上的代码。

用户选了「并主线」：Windows 和 Mac 用同一套签名发版、同一个版本号，发一次版两边一起更新。

## What Changes

- **Windows 并进 main**：PR #43（`sanr/T0094-windows-native`，含 T0097 的一行安装）先合进 main，之后只有一条版本线。`docs/spec.md` §3.2 的「第一版只支持从仓库目录安装」改为本变更的做法。
- **Windows 最低版本门槛**：第一个支持 Windows 受管安装的版本之前的包不会被装到 Windows 上（切换、更新、回滚都不落到它以下），所以合并可以先于发版。
- **Windows 上的受管安装**：代码同样放在 `~/.ticketd/app/versions/<版本>/`；`current` 在 Windows 上是**目录联接点**（junction，普通用户就能建，不像符号链接要开发者模式或管理员），切换用两次改名 + 启动器补救，切换和补救都在状态锁里，所有按 `app/current/...` 写的路径不变。
- **Windows 上的启动器**：计划任务改为跑版本目录外的 `~/.ticketd/app/launcher.py`。常驻的外层只做现在托管进程做的事；每一轮用子进程重新跑一次启动器，做和 macOS 同一套试用期判断（计次、超时切回、重启后重给试用期），守护进程作为子进程运行，退出码 75 立即下一轮；看门狗是那一轮里的一个线程。新启动器下一轮就生效，出错只影响一轮。Windows 快速启动的「关机」认不出开机时刻变化，所以外层新起的第一轮按重启处理。
- **验签**：`ssh-keygen` 在 Windows 上只在固定候选里找（注册表记录的 Git for Windows、`Program Files\Git`、系统自带的 OpenSSH），不按 PATH 找；探测签名不变。
- **发版包**：同一个 `larkyard-<版本>.tar.gz` 给所有平台。打包时 `.cmd` / `.ps1` 按 `.gitattributes` 换成 CRLF；仓库自己的文件出现 Windows 上建不出来的文件名（保留名、非法字符、大小写冲突、过长路径）就拒绝打包，`vendor/` 只告警、Windows 解包时跳过。
- **服务只跑签名包，克隆只当安装工具**：一行安装（`bootstrap.ps1` → `winsetup`）照旧补前置、克隆仓库，但入网过控制台的电脑不再让服务跑克隆里的代码：`winsetup` 用入网时按指纹核对过的两把公钥，从控制台的更新源取当前通道的清单、验签、下载包、核对大小和 SHA-256，解成受管安装（和 macOS 的 `bootstrap` 同一套），再把服务改成跑启动器。可以带控制台给的入网参数（`LARKYARD_ENROLL`），在认主人之后入网，装和入网一行完成。没入网、也没配更新源的电脑（开源用户）照旧从克隆运行，不自动更新。
- **已装的 Windows 电脑切过去**：重跑一次安装那一行（T0117 已经在这么提醒），或者在克隆装法上执行 `ticket enroll`，都会走同一个切换步骤：停旧服务、注册跑启动器的计划任务、用户 PATH 里的克隆 `bin` 换成 `current\bin`、主会话约定里的 `ticket` 路径改到 `current`、重启 bridge（让它的启动脚本拿到新 PATH），失败按备份退回。之后不用再重跑。一行安装的默认分支改为 `main`，旧的分支地址在合并后指向同一个提交，同事不管跑新的还是旧的那一行都能切过去。克隆目录不删（`ticket update adopt --undo` 退回要用）。
- **`ticket update` 在 Windows 上放开**：`status / check / hold / resume / rollback / trust / adopt [--undo]` 都可用。
- **第一批不做**（仍报「暂不支持」，后续变更）：Windows 上的打包 bridge 和 bridge 自动换新（Windows 继续用 npm 装的 bridge，不随 Larkyard 更新）、`ticket bridge adopt / restart`、`ticket migrate`（早期私有版没有 Windows 机器）、离线升级包。

## Capabilities

### New Capabilities
- `windows-self-update`: Windows 上的受管安装、联接点切换、常驻启动器（试用期、看门狗、自身更新）、验签工具定位、跨平台发版包、入网电脑从签名包装起、从克隆装法切过去和退回。

### Modified Capabilities
（无。现有行为以 `docs/spec.md` 为准；落地时改 §3.2、§11、§13 的一行安装处，并在 §11 记「调整（Windows）」。）

## Impact

- 代码：`ticketd/launcher.py`（Windows 分支：锁、开机时刻、睡眠不计时的时钟、常驻托管、看门狗线程）、`ticketd/update.py`（联接点、Windows 的 `_install_sh` 对应物、`adopt` / `undo_adopt`）、`ticketd/updsig.py`（`ssh-keygen` 位置）、`ticketd/bootstrap.py`（Windows 上不装 Node 运行时、不建 `bridge/current`）、`ticketd/wininstall.py` / `winsetup.py`（受管模式、从克隆切过去）、`ticketd/cli.py`（放开 `update`；`enroll` 之后接切换步骤）、`scripts/release.py`（CRLF、文件名检查）、`scripts/windows/bootstrap.ps1`（默认分支改 `main`、带入网码）。
- macOS / Linux：行为不变。生成的 plist / unit、`launcher.py` 的 POSIX 路径、包里原有文件的字节都不变（`.cmd` / `.ps1` 换行变了，这两类文件 macOS / Linux 不执行）。
- CI：windows-latest 新增「自动更新演练」任务（真装旧版、真发新版、真切换和确认、坏版本真切回）。
- 控制台（另一个仓库，另开单）：「开通同事」的 Windows 段改回一行（一行安装带入网码，地址改 `main`）；版本落后提醒对 Windows 改回和 Mac 比同一个版本（撤掉 T0117 的「比分支」）。
- 发版：第一个带本变更的版本发出后，Windows 同事各自重跑一次新的一行；在那之前 T0117 的提醒照常。
- 上线前必须在一台真实的 Windows 公司电脑上过一遍验收表（tasks 第 8 节）。
