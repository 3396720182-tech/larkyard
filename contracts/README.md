# 共享契约

ticketd、bridge、控制台之间靠这些约定通信。这里写下来，两边的测试各自对照（openspec `add-shared-contracts`，平台路线图 P1-1）。

**运行时不读这些文件。** 常量照旧写在各自的代码里；改接口时，契约文件和两边的常量都要改，漏改的那一边测试会挂。

| 文件 | 谁写 → 谁读 | 生产方的测试 | 消费方的测试 |
|---|---|---|---|
| `bridge-log.json` | bridge 日志（`bridge/src/core/logger.ts`）→ ticketd（`ticketd/bridge.py`、`metrics.py`、`setup.py`） | `bridge/tests/unit/contracts/bridge-log.test.ts`：契约里的每个事件在 `bridge/src` 里有人发，要求的字段带着 | `tests/test_contracts.py`：常量一致；按契约造的日志行读得出 |
| `heartbeat.json` | ticketd 心跳（`ticketd/console.py`）→ 控制台（`console/validate.py`、`console/consent.py`） | `tests/test_contracts.py`：`update.CODES`、`PROBLEM_STEPS`、`usage.CATS`、清单版本等一致 | 控制台 `tests/test_contracts.py`（控制台仓库，`consume-shared-contracts`） |
| `ticketd/telemetry_schema.json` | ticketd 匿名统计 → 统计后端（`server/telemetry/`） | `tests/test_telemetry.py` | `server/telemetry` 的 `npm test`（后端直接 import 这一份） |

`telemetry_schema.json` 是运行时会读的白名单，路径写死在后端的 import 里，所以留在原处，不搬进这里。改它按 `docs/telemetry.md` 末尾的清单来。

## 版本

每份契约有整数 `version`。

- 只增加条目（多一个更新代号、多一个算活动的 phase）：不升版本。
- 删除条目、改变含义（字段改名、比较规则变了）：升版本，并在下面「历史」里写一节：改了什么、为什么、两边怎么过渡。

## 约定

- **bridge 日志**：一行一个 JSON，`{ts, level, phase, event, ...trace 上下文, ...字段}`。调用处传的字段和保留键（`ts`、`level`、`phase`、`event`、`traceId`、`chatId`、`msgId`）重名时会被改名成 `_<键>`，所以快速通道的消息 id 先读顶层 `msgId`、没有再读 `_msgId`。
- **ticketd 读日志时同时看 phase 和 event**：bridge 不同模块会发同名的 event（比如 `intake/enter` 和 `comment/enter`）。
- **采集清单版本**按 `c` 后面的十进制整数比，`c10` 比 `c9` 新。
- **算活动的 phase**只列 ticketd 认为「有人在用 bridge」的。bridge 还有三十多个 phase 不在里面，这是有意的。`cardAction`（卡片按钮）和 `comment`（文档评论会话）现在也不算活动：算进去会让空闲换 bridge 推迟，要改先单独讨论（2026-12-09 定）。

## 历史

- v1（2026-12-09）：初版，照当时两边代码的实际值写下。同时删掉了 ticketd 噪音名单里不存在的 `meeting/poll-page`。
- `heartbeat.json` v2（2026-12-09，平台路线图 P1-3，openspec heartbeat-caps）：心跳能力协商。加 `optional_parts`、`negotiation`（请求 `caps` / 响应 `accepts`）、`unknown_enum`（三处枚举遇到不认识的值降成 `other`，不整包拒）；`update_codes` 加 `other`（客户端自己不报，只为两边一致）。升版本是因为含义变了：控制台不再整包拒不认识的枚举值。过渡：新客户端没收到 `accepts` 时和 v1 一样；旧客户端不带 `caps`，新控制台照常收。
