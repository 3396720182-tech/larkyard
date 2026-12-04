## Why

T0136 方案 B、C（用户 12 月 4 日同意，T0139 规格 12 月 5 日确认）：用户想一眼看到手上所有的单、哪些在等自己拍板；新装的人不知道能对机器人说什么。

## What Changes

- `ticket board`：回复用户的消息发「我手上的单」总览卡，分等你拍板 / 在跑 / 做完三组，等你的在最前。
- `ticket hello`：报到卡，能做什么、怎么用、例句按钮；`ticket setup` 认完主人后私信一张。
- `ticket example <编号>`：例句原话，bridge 点按钮时用。
- bridge 快速通道认「我手上的单」「你能做什么」等整句，直接交给 ticketd；卡片回调 `larkyard.say` 把例句当作点击人发的消息交给主会话。
- `core.lookup` 不再把系统消息（`_ticketd`）当工单。

## Capabilities

### New Capabilities
- `board-hello`：总览卡、报到卡、例句按钮。

### Modified Capabilities
（无。现有行为以 `docs/spec.md` 为准；本变更在 §5.6 加「T0139 调整」。）

## Impact

- 代码：新 `ticketd/board.py`；`cli.py`、`setup.py`、`core.lookup`；bridge `ticket-fast-path.ts`、`card/dispatcher.ts`；`workspace/CLAUDE.md.tmpl`。
- 不变：数据库结构、现有卡片、派单流程、周报。
- 回退：不调用新命令就没有；bridge 的两处改动只在有 `LARKYARD_TICKET_BIN` 时生效。
- 生效：要发新版本、bridge 换新后才在飞书里看到。
