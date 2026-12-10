## Why

T0017 起结果直接覆盖到状态卡上，飞书「编辑消息」不响铃，所以单子做完、没做成时用户收不到任何通知，只有需要回答（blocked、带问题）时才另推一行。用户反馈做完容易漏看（T0136 方案 A，用户 12 月 4 日同意改）。Larkyard 的定位是「派出去不用盯、做好了叫你」，做好了却不叫，是缺口。

## What Changes

- **做完提醒**（`ticketd/outbox.py` `_ping`、`ticketd/templates.py` `ping_message`）：结果覆盖到卡上之后，`ready` / `failed` 且不带 `--ask` 的，另推一行「✅ T0001 好了：<结论>」/「❌ T0001 没做成：<结论>」+「点上面的卡片看结果，引用这条可追问」。回复在本单的状态卡下面（聊天往下走了也点一下就回到结果），绑定到工单；「需要你决定」的提醒不变，仍回复用户最近一条消息。
- **不打扰**：从用户最近一次开口（派单、追问、授权、放开）到结果送达不到 120 秒的不推；同一次开口之后只推一次；`waiting`、`dropped` 不推；结果本身作为新消息发出的不推。
- **开关**（`ticketd/config.py`）：`TICKETD_DONE_PING`（默认 `on`）、`TICKETD_DONE_PING_AFTER`（默认 `120` 秒）。

## Capabilities

### New Capabilities
- `done-ping`：结果覆盖到状态卡后的做完 / 没做成提醒：什么时候推、推什么、开关。

### Modified Capabilities
（无。现有行为以 `docs/spec.md` 为准；本变更在 §7.1 加「T0137 调整」。）

## Impact

- 代码：`outbox._ping`（新增 `_done_ping_due`，按用户最近一次开口算到送达等了多久，并去掉同一次开口后的重复提醒）、`templates.ping_message`（新增 `done` 参数和两种文案）、`config.done_ping` / `done_ping_after`。
- 不变：卡片结构（不用跑 `validate_cards.py`）、数据库、汇报接口、需要回答时的提醒。
- 回退：`TICKETD_DONE_PING=off`。
- 风险：几单接连做完会接连推几行；第一期不合并，嫌吵再改成短时间内做完的合成一行。
