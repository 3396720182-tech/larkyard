## Why

授权目录原来只禁「工单区和 `$TICKETD_HOME`」。授权 `~/.claude`、`~/Library/LaunchAgents`、`~/.config/systemd`、`~/.lark-channel`、主会话工作区或 Larkyard 代码目录后，worker 写进去的钩子、设置、服务定义、bridge 配置会在沙箱外执行，沙箱形同虚设（平台路线图 P0-5，已对照 `ticketd/core.py` `_norm_grant` 核实）。

## What Changes

- `perms.protected_dirs()`：列出写进去就会在沙箱外执行的目录（`$TICKETD_HOME`、`config.REPO`、`~/.claude`、`~/Library/LaunchAgents`、`~/.config/systemd`、`$LARK_CHANNEL_HOME`、主会话工作区的 `.claude/`、`TICKETD_CODEX_HOME`）；工作区整个不禁，只另外保护 `CLAUDE.md`、`CLAUDE.local.md`、`AGENTS.md`、`AGENTS.override.md`、`.mcp.json` 这几个控制文件（只进 denyWrite）；家目录本身或它的上级不列。
- `core._norm_grant`：拒绝授权这些目录、它们的上级和下级。
- `perms.build_settings`：写进 `denyWrite` 和 `Edit` / `Write` / `NotebookEdit` 的 deny（挡旧版本已授权的单）；装着工单目录或必需附带路径（lark-cli 配置）的不写；Linux 只写存在的。

## Non-goals

不保护授权的项目目录自己的 `.claude/`、`CLAUDE.md`（主会话进到该项目时会读，见 spec §6）；不禁读（S-2 另做）；不改 Codex 的可写根以外的东西；不清理库里已有的授权行。

## Impact

`ticketd/perms.py`、`ticketd/core.py`、`tests/test_perms.py`、`tests/test_core.py`、`docs/spec.md` §6。回退：还原这两个文件即可，库不变。
