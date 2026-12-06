## ADDED Requirements

### Requirement: 结构版本和有序迁移
`db.connect()` SHALL 先照旧执行基线（`SCHEMA` 建表、`MIGRATIONS` 补列），再读 `PRAGMA user_version`。小于本版 `db.latest()` 时，SHALL 在一个 `BEGIN IMMEDIATE` 事务里重读版本号，按顺序执行 `STEPS` 里还没执行的步骤，把 `user_version` 设为 `db.latest()`，把 `kv['db.min_compatible']` 设为 `MIN_COMPATIBLE`，然后提交。等于 `db.latest()` 时 MUST NOT 开写事务。任一条语句失败 SHALL 回滚整个事务并抛出异常。版本号和已建对象 MUST 保持迁移前的样子。步骤 MUST NOT 用 `executescript` 执行。

#### Scenario: 新装机
- **WHEN** 第一次打开一个不存在的库
- **THEN** 建好全部表，`user_version` 等于 `db.latest()`，第 1 步的 7 个索引都在

#### Scenario: 已有的库（没有版本号）
- **WHEN** 打开一个由上一版代码建的、`user_version` 为 0 的库，里面有工单、汇报、发件箱、事件
- **THEN** 原有行一条不少，索引建好，`user_version` 等于 `db.latest()`

#### Scenario: 两个进程同时打开
- **WHEN** 守护进程和一条 `ticket` 命令同时打开一个 `user_version` 为 0 的库
- **THEN** 步骤只执行一次，两边都正常返回

#### Scenario: 迁移到一半失败
- **WHEN** 某一步的第二条语句出错
- **THEN** `connect()` 抛出异常，`user_version` 仍是原值，这一步的第一条语句建的对象不存在

#### Scenario: 已是最新
- **WHEN** 另一个连接正拿着写锁，这时打开一个已是 `db.latest()` 的库
- **THEN** 不等写锁，立即返回

### Requirement: 旧代码能读新库
`STEPS` 里的语句 MUST 只有三种：`CREATE INDEX IF NOT EXISTS`（不带 UNIQUE、WHERE、表达式）、`CREATE TABLE IF NOT EXISTS`、`ALTER TABLE … ADD COLUMN`（新列可空，或带 DEFAULT）。MUST NOT 出现 `DROP`、`RENAME`、`UNIQUE`、`CHECK`、`REFERENCES`、`TRIGGER`、`VIEW`、`UPDATE`、`DELETE`、`STRICT`、生成列，以及没有 DEFAULT 的 `NOT NULL`。单测 SHALL 静态检查这一条。新的表、列、索引 SHALL 写进 `STEPS`，MUST NOT 再加进基线。

#### Scenario: 回滚到没有这套框架的上一版
- **WHEN** 新代码迁移、清理过的库，被冻结的上一版 `db.py`（`tests/fixtures/db_v0.py`）打开，并执行上一版的写入和查询语句
- **THEN** 不报错，读写正常；之后新代码再打开，`user_version` 不变，不重复迁移，`PRAGMA integrity_check` 为 ok

#### Scenario: 静态检查拦下破坏性步骤
- **WHEN** 测试往 `STEPS` 里放一条 `ALTER TABLE tickets DROP COLUMN x` 或 `CREATE UNIQUE INDEX …`
- **THEN** 检查函数报出这一步和原因

### Requirement: 库比代码新
`user_version` 大于本版 `db.latest()` 时，`db.connect()` SHALL 读 `kv['db.min_compatible']`（没有按 0）。它不大于 `db.latest()` 时 SHALL 照常返回，MUST NOT 执行步骤，MUST NOT 改 `user_version` 和这条标记。大于 `db.latest()` 时 SHALL 抛 `db.SchemaTooNew`，说明这份库至少要第几步的代码。本期 `MIN_COMPATIBLE` MUST 为 0。

#### Scenario: 以后的版本加了一列，又切回本版
- **WHEN** 库已由带第 2 步（加一个可空列）的代码迁到 2，再用只有第 1 步的代码打开
- **THEN** 照常运行，插入工单成功（新列为空），`user_version` 仍是 2；再用带第 2 步的代码打开，不重复执行

#### Scenario: 库声明不兼容
- **WHEN** `kv['db.min_compatible']` 大于本版 `db.latest()`
- **THEN** `connect()` 抛 `SchemaTooNew`，库里什么都不改

### Requirement: 第 1 步补索引
第 1 步 SHALL 建这 7 个索引：`inputs(ticket_id, status)`、`reports(ticket_id)`、`outbox(status, ticket_id)`、`outbox(report_id)`、`outbox(ticket_id)`、`events(ticket_id, kind)`、`events(kind)`。下面这些查询的 `EXPLAIN QUERY PLAN` 都 MUST 用到索引，MUST NOT 出现对这四张表的全表 SCAN 或 AUTOMATIC 临时索引：调度器选单、状态卡刷新选单、发件箱取队头、按汇报查推送消息、按单查最近终态汇报、按单取待投递输入、按单和种类查事件、按种类取最近事件。

#### Scenario: 调度器选单用上索引
- **WHEN** 对 `_launch` 的选单语句取查询计划
- **THEN** inputs 走 `inputs(ticket_id, status)`，reports 走 `reports(ticket_id)`

### Requirement: 定期清理旧数据
守护进程 SHALL 在启动满 10 分钟后、之后每距上次成功满 24 小时，执行一次清理，上次时间记在 `kv['prune.last_at']`。`ticket` 命令 MUST NOT 清理。`TICKETD_RETENTION_DAYS` 为 0 时 MUST NOT 删任何行；小于 30 按 30；不是数字按 90；没设按 90。

一行能删，要同时满足：`created_at` 早于「现在 − 保留天数」；而且这一行属于某张单时，`created_at` 早于这张单的 `started_at`（`started_at` 为空时不删）。在这个前提下：

- outbox SHALL 只删 `sent` / `dead`，MUST NOT 删 `pending`，MUST NOT 删 `sent_message_id` 等于任一工单 `card_message_id` 的行；
- reports SHALL 只删 `progress`，MUST NOT 删这张单 id 最大的那条，MUST NOT 删被 `pending` 发件箱行或当前状态卡对应的发件箱行引用的；
- events MUST NOT 删每张单每种事件（`ticket_id, kind`）id 最大的那条（全表 id 最大的那条因此也在），MUST NOT 删 `outage_start` / `outage_end`，MUST NOT 删 `outage_since` 不为空的单的事件；
- inputs MUST NOT 删。

每批 SHALL 不超过 500 行、一个短事务，每次每张表不超过 20 批。清理时等写锁 SHALL 不超过 0.5 秒（之后还原主循环的等锁时间）；库忙时 SHALL 停止这一次，一小时后再试；其他错误照常抛给主循环记录，同样一小时后再试，MUST NOT 每秒重试。

#### Scenario: 一张三个月没动的单
- **WHEN** 保留 90 天，一张单 100 天前做过两轮，最后一轮开始于 95 天前
- **THEN** 第一轮的 progress 汇报和已发出的发件箱行被删；第二轮的全部行、两轮的终态汇报、全部 inputs 都在；`ticket show` 的「最近汇报」和清理前相同

#### Scenario: 还在等发送的消息
- **WHEN** 一条 120 天前的发件箱行仍是 `pending`
- **THEN** 不删

#### Scenario: 控制台游标
- **WHEN** 最近 90 天没有新事件，所有事件都早于保留期
- **THEN** id 最大的那条事件保留，下一次心跳的游标不被重置

#### Scenario: 读历史的功能不受影响
- **WHEN** 一份库里既有 100 天前的数据，也有最近 7 天的数据，在清理前后分别执行 `ticket ls`、`ticket stats --days 7`、昨天的匿名统计、控制台的问题上报
- **THEN** 两次输出相同

#### Scenario: 关掉清理
- **WHEN** `TICKETD_RETENTION_DAYS=0`
- **THEN** 一行都不删

### Requirement: 能看到结构版本
`ticket doctor` SHALL 在末尾打印「数据库：结构版本 N（本版 M）」，N > M 时说明「是回滚后的状态，照常运行」。这一行 MUST NOT 加进 `doctor_checks`（控制台心跳读它的检查项）。`ticket stats --days D` 中 D 大于保留天数时，SHALL 在末尾注明「事件只保留最近 N 天」。

#### Scenario: 回滚后看 doctor
- **WHEN** `user_version` 比本版 `db.latest()` 大 1
- **THEN** doctor 末尾写明版本，并说明这是回滚后的状态
