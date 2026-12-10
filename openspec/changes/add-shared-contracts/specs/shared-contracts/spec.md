## ADDED Requirements

### Requirement: 契约文件
开源仓库根目录 SHALL 有 `contracts/`，至少包含 `bridge-log.json`、`heartbeat.json` 和 `README.md`。每份 JSON SHALL 有整数 `version`。只增加条目时 MUST NOT 升版本；删除条目或改变含义时 SHALL 升版本，并在 `README.md` 记一节说明改了什么、为什么。`README.md` SHALL 列出 `ticketd/telemetry_schema.json`，说明它也是两方共用的契约。运行时代码 MUST NOT 读 `contracts/` 下的文件。

#### Scenario: 契约文件不在也能跑
- **WHEN** 受管安装的版本目录里删掉 `contracts/`（发版包会带上它，但运行时不依赖）
- **THEN** ticketd 和 bridge 照常运行

### Requirement: bridge 日志契约
`contracts/bridge-log.json` SHALL 列出 ticketd 读的全部 bridge 日志事件和字段：在线事件、启动事件、算活动的 phase、噪音事件、并发池事件及其整数字段 `active`、快速通道的 phase / event 和消息 id 的取法、主会话成本和认主人读的 `(phase, event)` 和字段。ticketd 的 `bridge.ONLINE_EVENTS`、`STARTED_EVENT`、`ACTIVITY_PHASES`、`ACTIVITY_NOISE` SHALL 与它逐项一致。

#### Scenario: bridge 改了事件名
- **WHEN** 有人把 bridge 里的 `log.info('ws', 'connected', …)` 改成别的事件名
- **THEN** bridge 侧的契约测试失败，指出契约里的 `ws/connected` 在 `bridge/src` 里找不到

#### Scenario: ticketd 改了常量
- **WHEN** 有人往 `bridge.ACTIVITY_PHASES` 里加了一个 phase，没改契约
- **THEN** ticketd 侧的契约测试失败

#### Scenario: 契约里的字段 bridge 没带
- **WHEN** bridge 的 `pool/released` 不再带 `active`
- **THEN** bridge 侧的契约测试失败

#### Scenario: 只看 event 的读法
- **WHEN** bridge 日志里有一行 `comment/enter`，带 `sender` 和 `preview`
- **THEN** 认主人和主会话成本都不把它当成私聊消息（只认 `intake/enter`）

### Requirement: 心跳契约
`contracts/heartbeat.json` SHALL 列出心跳 schema 版本、`update.last_code` 的全部取值、出错记录的 `step` 枚举和代号格式、用量类别、采集清单的版本列表、最新版本、`problems` 和 `usage` 各从哪一版起上报，以及版本的比较规则（`c` 后面的十进制整数）。ticketd 的 `update.CODES` 的键、`console.PROBLEM_STEPS`、`console.PROBLEM_CODE_RE`、`usage.CATS`、`console.CONSENTS`、`CONSENT_VERSION`、`PROBLEMS_FROM`、`USAGE_FROM` 和 `build_heartbeat()` 的 `schema` SHALL 与它一致。

#### Scenario: 加了一个更新事件代号
- **WHEN** 有人在 `update.CODES` 里加了一个代号，没改契约
- **THEN** ticketd 侧的契约测试失败（控制台按契约校验，会拒收这个代号）

#### Scenario: 版本按整数比
- **WHEN** 比较 `c10` 和 `c9`
- **THEN** ticketd 判定 `c10` 更新
