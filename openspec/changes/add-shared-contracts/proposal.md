## Why

ticketd、bridge、控制台之间有几处接口靠「两边各写一份常量、人记得对齐」维持。12-09 对 main 和控制台 origin/main 逐处核过：

- **bridge 日志 → ticketd**：ticketd 读 bridge 的 JSONL 日志判断它在线、刚启动、在不在忙（`ticketd/bridge.py:34-39`），另外三处读日志统计快速通道（`metrics.py:375`）、主会话成本（`metrics.py:405`）、认主人（`setup.py:165`）。事件名写在 bridge 的 TypeScript 里（`log.info('ws','connected')` 等），ticketd 这边是 Python 字面量。**两边都没有测试对照**：bridge 改了一个事件名，ticketd 的单测照样过（它们用的是自己造的日志行）。
  - 已经漂了一处：`ACTIVITY_NOISE` 里的 `meeting/poll-page` 在 bridge 源码里不存在。
  - 快速通道统计按顶层 `msgId` 去重，但 `msgId` 是 bridge 日志的保留键（`bridge/src/core/logger.ts:113-121`），调用处传的会被改名成 `_msgId`，现在能用只是因为外层 trace 上下文正好带了它。
- **心跳 → 控制台**：`UPDATE_CODES`、`PROBLEM_STEPS`、用量类别 `CATS` 在 ticketd 和控制台各写一份，今天值一样。只有 `UPDATE_CODES` 有对照测试，而且在控制台的端到端测试里，没设 `LARKYARD_SRC` 时整个跳过；控制台仓库没有 CI。
- **采集清单版本**：ticketd 按整数比（`console.py:76-85`），控制台按字符串比（`console/consent.py:52-57`，注释写着「到 c9 之前按字符串比较即可」）。到 `c10` 时 `"c10" >= "c2"` 为假，控制台会悄悄不存这些设备的出错记录和用量。
- 路线图把「c3 测试过期」记为已经发生的漂移（控制台的端到端测试还断言 c2，客户端已默认 c3），P0-11 修过一次。

## What Changes

本 change 在开源仓库里做；控制台那边另开 `consume-shared-contracts`，互相引用。

- **新建 `contracts/` 目录**（仓库根），放机器可读的 JSON，每份带 `version` 和说明：
  - `contracts/bridge-log.json`：ticketd 读的 bridge 日志事件——在线事件、启动事件、算活动的 phase、噪音事件，以及快速通道、主会话成本、认主人三处读的 phase / event 和字段名。
  - `contracts/heartbeat.json`：心跳 schema 版本、`update.last_code` 的枚举、出错记录的 `step` 枚举和代号格式、用量类别、采集清单版本列表和比较规则（按 `c` 后面的整数）。
- **运行时不读契约文件**。常量照旧写在代码里，由测试对照：
  - ticketd：`tests/test_contracts.py` 断言 `bridge.ONLINE_EVENTS` 等常量、`update.CODES`、`console.PROBLEM_STEPS`、`usage.CATS`、`CONSENTS` 和契约文件逐项一致。
  - bridge：`tests/unit/contracts/bridge-log.test.ts` 扫 `bridge/src` 里的 `log.*(phase, event)` 调用，断言契约里列的每个事件在源码里真有人发；契约要求的字段（`pool` 的 `active`、`agent/usage` 的 `costUsd` 等）在发出处带着。
  - 控制台（另一个 change）：读开源仓库的 `contracts/heartbeat.json` 对照自己的 `validate.py` 和 `consent.py`。
- **顺手修两处已经漂了的**：
  - `ACTIVITY_NOISE` 去掉不存在的 `meeting/poll-page`。
  - 主会话成本、认主人两处读日志只看 event、不看 phase，补上 phase 检查（`intake`）。
  - 快速通道统计：契约写明消息 id 取顶层 `msgId`（trace 上下文给的），没有再取 `_msgId`（调用处自己传、被保留键改名的那份）。ticketd 照这个顺序读；bridge 不改。

## Non-goals

- 不改心跳的字段和格式（契约只是把现状写下来）。
- 快速通道输出改 JSON：路线图复核时已定拆到第 2 期（现在没有文本装不下的字段）。
- 不动 `ACTIVITY_PHASES` 的成员：`cardAction`（卡片按钮）、`comment`（文档评论会话）现在不算活动，要不要算是行为变化，另议（见 tasks「待拍板」）。
- 不做控制台 CI（P1-2）。
- 不改匿名统计的 `telemetry_schema.json`：它已经是两边共用一份文件，留在原处。
