## Why

同一会话的消息可能乱序进主会话（平台路线图 P0-9，已对照源码核实）。bridge 关掉了 SDK 的按群排队（`bridge/src/bot/channel.ts` 的 `safety.chatQueue.enabled: false`），SDK 收到一条就交一条，不等上一条处理完；`intakeMessage` 入队前要等工作区 `realpath` / `stat`、冷缓存的群类型、话题 `thread_id` 补查、引用回复的 `ticket lookup` 子进程，快慢不一。实测：引用回复（查单 300ms）后紧跟一句普通消息，主会话收到的批次里后一句在前。

## What Changes

- 新增 `bridge/src/bot/intake-order.ts` 的 `IntakeOrder`：按 key 串行执行任务，不同 key 并行；前一个任务超过 10 秒不再等，回调告警。
- `startChannel` 的 `message` 处理按 `msg.chatId` 套上它，整段收件流程（含命令、快速通道、入队）按到达顺序进行。等超时记 `intake order-wait-timeout`。

## Non-goals

不改防抖、批次合并、命令和快速通道本身；不管 SDK 交出消息之前的乱序（合并转发拉子消息）；卡片「示例」按钮直接入队的路径不变。

## Impact

`bridge/src/bot/intake-order.ts`（新）、`bridge/src/bot/channel.ts`（只改 `channel.on` 的 `message` 接线）、`bridge/tests/unit/bot/intake-order.test.ts`（新）、`bridge/tests/integration/bot/ticket-fast-path.test.ts`（加一例）、`docs/spec.md` §13.x。现有日志事件不变（`ticketd/bridge.py` 读的事件、`ticket stats` 读的 `queued` / `larkyard-fast-path` 都不受影响）。
