## 背景（12-09 对开源 main 27c7eb6、控制台 origin/main 8345f4f 核实）

### bridge 日志（bridge 写，ticketd 读）

bridge 所有日志都经 `emit()`（`bridge/src/core/logger.ts:236`）写成一行 JSON：`{ts, level, phase, event, ...trace 上下文, ...字段}`。调用处传的字段如果和保留键（`ts`、`level`、`phase`、`event`、`traceId`、`chatId`、`msgId`，`:113-121`）重名，会被改名成 `_<键>`。

| ticketd 读的 | 读法（ticketd） | 发出处（bridge） |
|---|---|---|
| 在线：`ws/connected`、`supervisor/profile-online` | `bridge.ONLINE_EVENTS`（`bridge.py:34`），`online_since()` `:681-704` | `bot/channel.ts:572`、`runtime/supervisor.ts:362` |
| 启动：`supervisor/profile-online` | `STARTED_EVENT`（`:35`），`activity()` `:758` | 同上 |
| 活动：17 个 phase | `ACTIVITY_PHASES`（`:37-38`），`activity()` `:767` | 17 个都有人发 |
| 并发池：`pool/*` 带整数 `active` | `activity()` `:765`（只看 phase 和 `active`） | `bot/process-pool.ts:30-55`：`acquired`、`released`、`wait`、`full` 都带 `active` |
| 噪音：不算活动 | `ACTIVITY_NOISE`（`:39`）：`meeting/poll-failed`、`meeting/poll-page` | `poll-failed` 在 `meeting/session.ts:832`；**`poll-page` 不存在** |
| 快速通道统计 | `metrics.fast_path_counts()` `:375-402`：`phase=intake`，event `larkyard-fast-path` / `queued`，按顶层 `msgId` 去重 | `larkyard/ticket-fast-path.ts:226`、`bot/channel.ts:876`；顶层 `msgId` 来自 `withTrace({chatId, msgId})`（`channel.ts:371`），调用处传的 `msgId` 被改名成 `_msgId` |
| 主会话成本 | `metrics.bridge_costs()` `:405-438`：**只看 event**（`enter` / `usage`），读 `chatId`、`chatType`、`costUsd` | `channel.ts:778` `intake/enter`、`:1734` `agent/usage`；另外 `bot/comments.ts:96` 也发 `comment/enter`（没有 `chatType`） |
| 认主人 | `setup.sender_with_code()` `:165-189`：**只看 event** `enter`，读 `chatType`、`preview`、`sender` | `channel.ts:778`（`preview` 截到 80 字） |

- 没有测试把这些常量和 bridge 源码对照。ticketd 的测试（`test_bridgeidle.py`、`test_bridge.py:359`、`test_metrics.py:385-434`、`test_setup.py:94`）都用自己造的日志行。
- `comment/enter` 被成本统计当成一个 `chatType` 为空的聊天：它没有 `costUsd`，现在不影响结果，但这是巧合。

### 心跳（ticketd 写，控制台校验）

| 契约 | ticketd | 控制台 | 对照测试 |
|---|---|---|---|
| schema 版本 1 | `console.build_heartbeat()` `:1102` | `validate.HEARTBEAT` `:244`（`const(1)`） | 没有 |
| `update.last_code` 枚举（22 个） | `update.CODES` 的键（`update.py:36-44`） | `validate.UPDATE_CODES` `:181-186` | 控制台端到端 `test_contracts_match`（没设 `LARKYARD_SRC` 时跳过） |
| 出错记录 `step` 枚举（8 个） | `console.PROBLEM_STEPS` `:903` | `validate.PROBLEM_STEPS` `:190` | 没有 |
| 出错记录代号格式 | `PROBLEM_CODE_RE` `:902` | `validate.PROBLEM_CODE_RE` `:192` | 没有 |
| 用量类别（7 个） | `usage.CATS` `:18` | `validate.USAGE_CATS` `:232` | 没有 |
| 采集清单版本 | `CONSENTS` / `CONSENT_VERSION` / `PROBLEMS_FROM` / `USAGE_FROM`（`console.py:69-73`），**按整数比**（`_vnum` `:76-85`） | `consent.VERSIONS` / `PROBLEMS_FROM` / `USAGE_FROM` / `LATEST`（`consent.py:47-50`），**按字符串比**（`:52-57`） | 清单正文逐字对照在端到端里；比较规则没有 |

今天两边的值完全一致。控制台仓库没有 CI。

## 决定

### D1 契约放开源仓库根目录的 `contracts/`，JSON 格式

- 放开源仓库：两类契约的生产方都在这里（bridge、ticketd），控制台已经在用 `LARKYARD_SRC` 读开源仓库的源码做端到端测试。
- 用 JSON：Python 和 TypeScript 都能直接读，不加依赖。匿名统计的 `ticketd/telemetry_schema.json` 已经是这个做法（客户端和 Worker 后端读同一份），这次照它来。
- 不把 `telemetry_schema.json` 搬进来：它是运行时会读的白名单，路径被 Worker 的 import 写死，搬动收益小。`contracts/README.md` 里列出它，说明它也是契约。

### D2 运行时不读契约，测试对照

复核时已定。运行时读契约文件要处理「文件不在」「打包漏了」，而常量本来就在代码里。所以：

- 代码里的常量照旧（`bridge.ONLINE_EVENTS` 等）。
- 每一方各有一个测试，断言自己的常量和契约文件一致。改了一边没改契约，那一边的测试挂；改了契约没改另一边，另一边的测试挂。
- 契约文件带 `version`（整数）。只加内容不升版本；删除或改含义时升版本，并在 `contracts/README.md` 写一节。

### D3 `contracts/bridge-log.json` 的内容

```json
{
  "version": 1,
  "online": [["ws", "connected"], ["supervisor", "profile-online"]],
  "started": ["supervisor", "profile-online"],
  "activity_phases": ["intake", "queue", "pool", "run", "agent", "flush", "prompt", "session", "card",
                      "outbound", "reaction", "command", "stream", "quote", "media", "attachment", "meeting"],
  "noise": [["meeting", "poll-failed"]],
  "pool": {"phase": "pool", "events": ["acquired", "released", "wait", "full"], "int_fields": ["active"]},
  "fast_path": {"phase": "intake", "events": ["larkyard-fast-path", "queued"], "message_id": ["msgId", "_msgId"]},
  "session_cost": {"enter": ["intake", "enter"], "usage": ["agent", "usage"],
                   "fields": {"enter": ["chatId", "chatType"], "usage": ["chatId", "costUsd"]}},
  "owner_claim": {"event": ["intake", "enter"], "fields": ["chatType", "preview", "sender"], "preview_max": 80}
}
```

- **bridge 侧测试**（`bridge/tests/unit/contracts/bridge-log.test.ts`）：扫 `bridge/src/**/*.ts` 里字面量形式的 `log.info|warn|debug|error('<phase>', '<event>'`，断言：
  - `online`、`started`、`noise`、`pool.events`、`fast_path.events`、`session_cost`、`owner_claim` 里的每个 `(phase, event)` 都至少有一处发出；
  - `activity_phases` 里的每个 phase 至少有一处发出；
  - 要求的字段出现在那次调用的字段对象里（按调用处到下一个 `)` 的文本找键名，够用；做不到的在测试里显式列为例外）。
  - 不断言「bridge 没有契约以外的 phase」：bridge 有三十多个 phase，契约只管 ticketd 读的。
- **ticketd 侧测试**（`tests/test_contracts.py`）：`bridge.ONLINE_EVENTS`、`STARTED_EVENT`、`ACTIVITY_PHASES`、`ACTIVITY_NOISE` 和契约一致；另外喂一行按契约造的日志给 `fast_path_counts` / `bridge_costs` / `sender_with_code`，确认读得出来。

### D4 `contracts/heartbeat.json` 的内容

```json
{
  "version": 1,
  "heartbeat_schema": 1,
  "update_codes": ["check_failed", "..."],
  "problem_steps": ["round", "model", "stall", "outage", "feishu", "media", "skills", "other"],
  "problem_code_re": "[a-z0-9_]{1,32}",
  "ticket_re": "T[0-9]{1,8}",
  "usage_cats": ["media", "asset", "doc", "research", "sheet", "code", "other"],
  "consent": {"versions": ["c1", "c2", "c3"], "latest": "c3", "problems_from": "c2", "usage_from": "c3",
              "compare": "c 后面的十进制整数"}
}
```

- 清单正文不进契约：它已经由端到端测试逐字对照，正文很长，放进 JSON 只会让两份一起改。
- ticketd 侧测试：`update.CODES` 的键、`console.PROBLEM_STEPS`、`PROBLEM_CODE_RE`、`usage.CATS`、`CONSENTS`、`CONSENT_VERSION`、`PROBLEMS_FROM`、`USAGE_FROM`、`build_heartbeat()["schema"]` 和契约一致；`_vnum("c10") > _vnum("c9")`。
- 控制台侧（`consume-shared-contracts`）：`validate.py`、`consent.py` 和契约一致；`reports_problems` / `reports_usage` 改成按整数比，加 `c10` 的用例。

### D5 两处已经漂了的，顺手修

- **噪音事件**：`ACTIVITY_NOISE` 去掉 `meeting/poll-page`（bridge 里没有，删掉不改行为）。`meeting/poll-slowed-push-active`（`session.ts:426`）每场会议只在收到第一条推送时打一次，那一刻会上本来就有事件进来，算不算噪音对空闲判断没有实际影响，**不加进名单**（不改行为）。
- **只看 event 的两处读法**（主会话成本、认主人）：加上 phase 检查（`intake`）。现在不影响结果（`comment/enter` 没有 `costUsd`、没有 `preview`），但不加的话，bridge 哪天在别的 phase 发一个带这些字段的 `enter`，统计就悄悄错了。
- **快速通道的消息 id**：先取顶层 `msgId`，没有再取 `_msgId`。bridge 不改。

### D6 跨仓库怎么跑

- 开源仓库里两个测试（Python、TypeScript）都读本仓库的 `contracts/`，CI 照常跑，不需要别的仓库。
- 控制台读开源仓库的 `contracts/heartbeat.json`：沿用现有的 `LARKYARD_SRC`。没设置时，控制台测试读仓库里一份副本 `tests/fixtures/contracts/heartbeat.json`，另有一个测试在设了 `LARKYARD_SRC` 时断言副本和开源仓库的一致。这样控制台没有 CI 时，本地跑单测也能抓到「控制台自己改歪了」；副本过期由端到端发现。等 P1-2 有了 CI，让 CI 拉开源仓库最新 tag 跑端到端。

## 风险

| 风险 | 处理 |
|---|---|
| bridge 侧扫源码的测试太脆（换个写法就误报） | 只认字面量的 `log.*('phase', 'event'`；找不到字段时测试报出位置，真有必要就在测试里列例外 |
| 契约文件和常量两处要改，嫌麻烦 | 这是有意的：改接口就该在两边的测试里各撞一次 |
| 控制台副本过期 | D6：设了 `LARKYARD_SRC` 时断言副本一致；P1-2 之后由 CI 保证 |

## 没做的

- 快速通道输出改 JSON（第 2 期）。
- `cardAction`、`comment` 要不要算活动（待拍板）。
- 控制台 CI（P1-2）。
