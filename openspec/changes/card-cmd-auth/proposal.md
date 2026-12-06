## Why

bridge 卡片上的 `cmd` 按钮没签名也执行（`bridge/src/card/dispatcher.ts` 只在带了 `bridge_token` 时才验），点击生成的命令消息 `chatType` 写死 `'p2p'`。主会话用 lark-cli 发的卡片可以放任意 `cmd` 按钮，主人一点就以主人身份执行；群里的点击能绕过「仅私聊」的命令（平台路线图 P0-4，已对照源码核实）。

## What Changes

- `CallbackAuth.signCommand` / `verifyCommand`：命令按钮签名，HMAC 覆盖 `cmd`、`arg`、`name`、30 天有效期，无 nonce、不绑定运行；签名输入带前缀，和运行回调令牌不能互换。
- `card/command-signing.ts`：`signCardCommands`（给卡片里所有 `cmd` 值加 `bridge_cmd_sig`，已带运行回调令牌的不加）、`withSignedCommandCards`（包住 channel，`send` 带卡片 / `createCard` / `updateCard` / `updateCardById` 出口签名）。
- `startChannel` 用包过的 channel；出口含 `send` / `reply` / `stream`（初始卡和每次 update）/ `createCard` / `updateCard` / `updateCardById`。
- 签名密钥换成 bridge 自己生成的随机密钥（`card/callback-key.ts`，`<profile>/callback-key`，0600），不用飞书应用密钥（agent 的 lark-cli 配置里有）；ticketd 的 Claude worker 设置禁读写这个文件（`perms.secret_files()`）；主会话 agent 和 Codex worker 仍读得到（见 Non-goals）。
- `dispatcher`：`cmd` 按钮必须带有效运行回调令牌或 `bridge_cmd_sig`，否则丢弃并记 `callback denied`；`makeFakeMsg` 按会话类型填 `chatType`。

## Non-goals

挡住主会话 agent（和 bridge 同一个用户、不在沙箱里）和 Codex worker（沙箱不限制读）读签名密钥；命令注册表（P2-10）另做；不改 ticketd 的 `larkyard.say` 例句按钮；不改运行回调令牌。

## Impact

`bridge/src/card/{callback-auth,command-signing,dispatcher}.ts`、`bridge/src/bot/channel.ts`；测试 `tests/unit/card/command-signing.test.ts`、`tests/integration/card/cmd-auth.test.ts`，`resume-command` 和会议模拟的测试夹具改为走同一个签名出口。升级前发出的卡片按钮失效（重新发命令即可）。`docs/spec.md` §6。
