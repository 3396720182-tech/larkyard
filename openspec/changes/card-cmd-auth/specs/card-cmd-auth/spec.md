## ADDED Requirements

### Requirement: 只执行 bridge 签过名的命令按钮

bridge SHALL 给自己发出的每张卡片上的 `cmd` 按钮加签名；点击时 `cmd` 按钮 MUST 带有效的运行回调令牌或命令签名才执行，否则丢弃并记日志。没有回调密钥时 MUST NOT 执行任何 `cmd` 按钮。

#### Scenario: bridge 自己的按钮
- **WHEN** 用户点 `/resume` 卡片上的「恢复」按钮
- **THEN** 验签通过，执行 `/resume use <id>`

#### Scenario: agent 伪造的按钮
- **WHEN** 主会话用 lark-cli 发了一张带 `{cmd: 'cd', arg: '/'}` 按钮的卡片，主人点了
- **THEN** 不执行，日志记 `callback denied reason=unsigned`

#### Scenario: 篡改参数
- **WHEN** 按钮的签名是给 `resume.use abc` 的，`arg` 被改成 `other`
- **THEN** 不执行（`context-mismatch`）

#### Scenario: 流式卡片上的按钮
- **WHEN** 用户在 `/doctor` 或运行中的流式卡片上点按钮
- **THEN** 初始卡和每次更新都带签名，按钮照常执行

### Requirement: 签名密钥不是应用密钥，Claude worker 拿不到

签名密钥 SHALL 是 bridge 自己生成、只存在 profile 目录 `callback-key`（0600）的随机密钥，MUST NOT 是飞书应用密钥；ticketd 的 Claude worker MUST NOT 能读写它。不在范围内：主会话 agent（和 bridge 同一个用户、默认不在沙箱里）和 Codex worker（沙箱不限制读）读得到它，见 docs/spec.md §6。

#### Scenario: agent 知道应用密钥
- **WHEN** agent 用应用密钥给伪造按钮算签名
- **THEN** 验签失败，不执行

### Requirement: 点击按真实会话类型执行

卡片按钮生成的命令消息 SHALL 按会话类型填 `chatType`：私聊为 `p2p`，群和话题群为 `group`。

#### Scenario: 群里点按钮
- **WHEN** 在群里点一个签过名的命令按钮
- **THEN** 命令看到的 `chatType` 是 `group`，「仅私聊」的命令照常拒绝
