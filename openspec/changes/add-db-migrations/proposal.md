## Why

现在建表、加列是这样做的：每个进程每次打开库，都先跑一遍 `CREATE TABLE IF NOT EXISTS`（`ticketd/db.py:11-88`、`:143`）。然后按 `MIGRATIONS` 列表逐列查 `PRAGMA table_info`，缺哪列就 `ALTER TABLE ADD COLUMN`（`:91-133`）。库里没有任何版本号，`PRAGMA user_version` 一直是 0。

这套做法只能加表、加列。加索引、清数据、以后「只跑一次」的步骤都没地方放。

- **没有索引**：`inputs` / `reports` / `outbox` / `events` 四张表只有自增主键。守护进程主循环每秒跑一次（`ticketd/daemon.py:306`）。每次 `_launch`（`ticketd/scheduler.py:328-335`）和 `card.refresh`（`ticketd/card.py:420-424`）都要对每张单去 inputs 里找待投递的输入。`outbox._heads`（`ticketd/outbox.py:918-925`）每次扫整张发件箱。`ticket ls` 和总览卡要对每张单查好几次 reports（`card.py:134-153`）。SQLite 只能全表扫，或者每次查询临时建一个自动索引。所以开销按「单数 × 行数」往上涨。
- **从不清理**：全仓库没有任何对这四张表的 `DELETE`。每条结果卡的整份卡片 JSON、每条 progress 汇报都一直留着。
- **以后要用**：P2-4 要加 `tickets.requester`，以后还有 `channel`。需要一个有序、有版本、回滚路径有测试的地方来放这些步骤。

眼下库还很小，不慢。这一期是给以后打底，不是救火。

## What Changes

- **结构版本**：用 `PRAGMA user_version` 记库已经迁到第几步。`db.py` 新增一个有序列表 `STEPS`，每一步是一组只加不删的 SQL。打开库时：
  1. 先照旧跑基线（建表 + 补列，原样保留）；
  2. 再把没跑过的步骤放进一个 `BEGIN IMMEDIATE` 事务里跑完，同一个事务里写版本号。

  库已经是最新时不拿写锁。
- **库比代码新**（回滚后、或升级切换的那几秒里）：照常运行，不跑迁移，不改版本号。`kv` 里记一条 `db.min_compatible`，意思是「这份库至少要第几步的代码」。这一期钉死为 0：任何版本都能用，包括没有这套框架的旧版。代码比这个值旧时拒绝启动；这条路这一期走不到，是给以后留的。
- **迁移规则（测试强制）**：只允许三种语句：
  - `CREATE INDEX IF NOT EXISTS`（不能带 UNIQUE）
  - `CREATE TABLE IF NOT EXISTS`
  - `ALTER TABLE … ADD COLUMN`（新列可空，或带默认值）
- **第 1 步**：补 7 个索引，按查询来定（见 design）。
- **清理旧数据**：守护进程每天一次。只删「这张单上一轮及更早、超过保留天数、已经结束」的三类行：已发出的发件箱行、progress 汇报、事件。用户的原话（inputs）和终态汇报不删。新增配置 `TICKETD_RETENTION_DAYS`：默认 90，最少 30，0 = 不清理。
- **`ticket doctor`** 多一行，显示库结构版本；比本版新时说明这是回滚后的状态。`ticket stats --days` 超过保留天数时，末尾注明事件只保留最近 N 天。
- **回滚测试**：
  - 把现在的 `db.py` 冻结成一份副本，当「上一版代码」。新代码迁移后，用它打开同一个库，读写都要正常。
  - 模拟以后的步骤：给步骤列表加一个假的第 2 步，迁移后再把列表截回去，当「上一版」打开。

## Non-goals

- 不加 `requester` / `channel` 列。P2-4 再加，作为第 2 步。
- 不清理 `inputs`、`tickets`、`bindings`、`rounds`、`runs`、`cap_calls` 和发布相关的表，不删工单目录。
- 不 `VACUUM`，不改 `auto_vacuum`。删出来的空页 SQLite 会复用。
- 不支持破坏性迁移（重建表、删列、改约束），不做迁移前自动备份和回滚时恢复库。
- 不改心跳、匿名统计、控制台的字段（契约不动）。
- 旧的补列列表不搬进新框架，原样留着当基线。

## Capabilities

### New Capabilities
- `db-migrations`：结构版本、有序迁移、库比代码新时的处理、只加不删的规则、第 1 步的索引、定期清理旧数据、可见性。

### Modified Capabilities
（无。落地时在 `docs/spec.md` §4 数据模型、§10 上线与回滚各写一条「调整」。）

## Impact

- 代码：`ticketd/db.py`（步骤列表和版本处理）；新增 `ticketd/prune.py`；`ticketd/daemon.py` 主循环加一行；`ticketd/config.py` 加 `retention_days()`；`ticketd/cli.py` 改 doctor 和 stats 各一处。
- 测试：新增 `tests/test_db_migrations.py`、`tests/test_prune.py`、`tests/fixtures/db_v0.py`（冻结的上一版 `db.py`）。
- 文档：`docs/spec.md` §4 / §10、`config.example.env`、README 配置表、`CHANGELOG.md`。
- 不碰平台文件（`host.py` / `procs.py` / `perms.py` / `bridge.py` / 安装脚本），不碰 bridge。
- 回滚：自动更新切回上一版（没有这套框架的版本）是安全的。旧代码不读 `user_version`；它每次打开库照旧跑 `CREATE TABLE IF NOT EXISTS` 和补列，遇到多出来的索引和少掉的旧行都不受影响。
- 发版：跟着下一个版本走，不需要专门发版。
