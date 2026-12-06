## Why

bridge 处理完任何命令（含 `/status`、`/help`）都会 `pending.cancel(scope)`，清掉这个会话里还没交给主会话的消息，用户在命令前发的追问被静默丢掉（平台路线图 P0-8，已对照 `bridge/src/bot/channel.ts` 核实）。

## What Changes

- 新增 `commandClearsPending(msg, controls)`（`bridge/src/commands/index.ts`）：只有 `/new`、`/reset`、不带参数的 `/stop`、带路径的 `/cd`、`/ws use <名>`、`/resume use <id>` 清队列；管理员命令发送人没权限时不清。
- `intakeMessage` 改为按它决定清不清。

## Non-goals

不改命令本身、不改防抖和排队；消息乱序（P0-9）另做。

## Impact

`bridge/src/commands/index.ts`、`bridge/src/bot/channel.ts`、`bridge/tests/unit/commands/clears-pending.test.ts`、`docs/spec.md` §13.z。日志 `intake command` 的 `droppedPending` 字段不变。
