## ADDED Requirements

### Requirement: 禁止授权会在沙箱外执行的目录

`ticket new --grant` / `ticket grant` SHALL 拒绝和禁写目录相等、是其上级或下级的授权目录。禁写目录是家目录本身或其上级时 MUST NOT 参与判断。

#### Scenario: 授权 ~/.claude 被拒
- **WHEN** 用户让主会话授权 `~/.claude`、`~/.claude/hooks` 或 `~/Library`
- **THEN** 报错说明原因，工单不建、授权不加

#### Scenario: 工作区下的项目可以授权
- **WHEN** `TICKETD_WORKSPACE=~/Projects`，授权 `~/Projects/ticketd`
- **THEN** 正常授权；授权 `~/Projects` 或 `~/Projects/.claude` 被拒

#### Scenario: 工作区配成家目录
- **WHEN** `TICKETD_WORKSPACE=~`，授权 `~/Documents/proj`
- **THEN** 正常授权

### Requirement: 已授权的单也不能写禁写目录

Claude worker 的设置 SHALL 把禁写目录写进 `sandbox.filesystem.denyWrite` 和 `permissions.deny` 的 `Edit` / `Write` / `NotebookEdit`；装着工单目录或必需附带路径的目录除外；Linux 上只写存在的目录。

#### Scenario: 旧版本授权过整个家目录
- **WHEN** 库里这张单的授权是 `~`
- **THEN** 设置里 `~/.claude`、`~/Library/LaunchAgents`、`$TICKETD_HOME` 都在 denyWrite 里，读不受影响

#### Scenario: lark-cli 配置仍可写
- **WHEN** `LARKSUITE_CLI_CONFIG_DIR` 在 `~/.lark-channel` 下面
- **THEN** `~/.lark-channel` 不进 denyWrite，lark-cli 配置目录照常在 allowWrite

#### Scenario: 工作区控制文件禁写
- **WHEN** 库里这张单的授权是主会话工作区本身（旧版本授权的）
- **THEN** 工作区的 `.claude/`、`CLAUDE.md`、`CLAUDE.local.md`、`AGENTS.md`、`AGENTS.override.md`、`.mcp.json` 在 denyWrite 里，工作区下的项目目录不在
