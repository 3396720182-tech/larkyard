## 背景（核实过的现状）

- **打开库**：`db.connect()`（`ticketd/db.py:136-145`）依次做四件事：WAL、`busy_timeout`、`executescript(SCHEMA)`（`:143`，全部 `CREATE TABLE IF NOT EXISTS`）、`_migrate`（`:124-133`，按 `MIGRATIONS` 逐列补，重复添加的报错忽略）。没有版本号。
- **谁会打开库**：
  - 守护进程：启动时（`daemon.py:287`）、媒体通道每个线程（`daemon.py:156`、`:201`）。
  - 除 `migrate` 外的每条 `ticket` 命令（`cli.py:745`），包括 bridge 快速通道调的 `ticket lookup`。
  - bootstrap（`bootstrap.py:165`）、更新（`update.py:969`）、控制台（`console.py:1286`）、bridge（`bridge.py:967`、`:1166`）等。
  - worker 不开库：它的 `ticket report` / `project set` 只写待收件（`cli.py:705-733`）。
  - 另有三处按需建表：`publish.py:31`（含 `auth_backfill`）、`share.py:26`，都在用到时 `CREATE TABLE IF NOT EXISTS`。
- **索引**：仓库里没有一条 `CREATE INDEX`。库里只有主键自带的自动索引（tickets、grants、bindings、locks、kv、net_grants、drive_links、发布相关表）。inputs / reports / outbox / events 是 `INTEGER PRIMARY KEY AUTOINCREMENT`，除了 rowid 什么都没有。
- **清理**：仓库里的 `DELETE` 只针对 kv、locks、`auth_backfill`（`userauth.py:535`，保留 7 天）。四张表从不删。
- **四张表都是 AUTOINCREMENT**（`db.py:48`、`:54`、`:59`、`:64`），删掉的 id 不会被重用。有几处读法靠这一点：调度器按「本轮开始时的最大 id」分轮（`scheduler.py:361`、`:413`、`:588`、`:596`、`:957`、`:1058`），控制台按 events 的 id 游标上报（`console.py:952`、`:1078`）。

## 决定

### D1 用 `PRAGMA user_version`，基线保留不动

- `user_version` 是 SQLite 自带的整数，写它和 DDL 在同一个事务里，回滚时一起撤销（在 3.54 上验证过：`BEGIN; PRAGMA user_version=5; CREATE INDEX…; ROLLBACK` 之后两样都没留下）。
- 现有的 `SCHEMA` + `MIGRATIONS`（补列）原样保留，当作第 0 步，每次打开照旧跑。原因有三：
  - 今天所有装机的库都靠它补齐；
  - 它本身是幂等的；
  - 旧代码也在跑同一份。
- 从这一期起，**新的表、列、索引都写进 `STEPS`**，不再往基线里加。基线的两段加注释写明这一点。

### D2 迁移的执行

```
connect():
  基线（原样）
  v = PRAGMA user_version
  if v > latest():  按 D3 处理，返回
  if v == latest(): 返回（不拿写锁）
  BEGIN IMMEDIATE
    重读 v（别的进程可能刚迁完）
    逐条执行 STEPS[v:] 的 SQL（用 execute，不用 executescript：后者会先 COMMIT）
    PRAGMA user_version = latest()
    kv['db.min_compatible'] = MIN_COMPATIBLE
  COMMIT（出错 ROLLBACK 并往外抛）
```

- **并发**：守护进程、CLI、媒体线程可能同时打开库。`BEGIN IMMEDIATE` 加上事务里重读版本号，保证只迁一次。`busy_timeout` 是 10 秒，第 1 步只建索引，几毫秒就完。
- **失败要抛出来，不吞**：
  - 守护进程启动就失败 → 退出 → 服务管理器拉起 → 试用期里的启动器连败 3 次后切回上一版（`launcher.py`，spec §11「启动器」）。事务已回滚，切回去的旧代码看到的还是没迁过的库。
  - CLI 失败照旧报「内部错误」。

### D3 库比代码新时

`user_version > db.latest()` 只在两种情况下出现：

- 回滚后：试用期切回、`ticket update rollback`、`adopt --undo`、`ticket migrate --undo`；
- 升级切换的那几秒：`current` 已经切到新版本，新的 `ticket` 命令先把库迁了，旧守护进程还没退出。spec §11 写过 CLI 和守护进程短时间跑不同版本的情况。

所以「旧代码能读新库」不只是回滚时才要的，**每次升级都会碰到**。

处理：读 `kv['db.min_compatible']`（没有就当 0）。

- 它 ≤ 本版 `db.latest()`：照常运行，不跑步骤，不改版本号和标记。
- 它 > 本版 `db.latest()`：抛 `db.SchemaTooNew`，提示「这份库至少要第 N 步的代码」。

`MIN_COMPATIBLE` 这一期钉死为 0，测试也钉住。所以拒绝这条路走不到，只是给以后留的缝。以后真要做破坏性变更，得先另开 change 解决「迁移前备份、切回时恢复」，否则试用期切回之后旧代码会起不来。

**参考控制台 P0-3**：控制台默认「库比代码新就拒绝」，所以补了 `min_compatible` 让兼容的旧代码能启动。ticketd 反过来：默认照常运行（自动更新切回之后没有下一层兜底，拒绝启动等于服务停掉），`min_compatible` 只用来在以后明确声明「不兼容」。两边字段的意思一样，默认值相反。

### D4 只加不删的规则（`tests/test_db_migrations.py` 静态检查 `STEPS`）

| 允许 | 原因 |
|---|---|
| `CREATE INDEX IF NOT EXISTS`（不带 UNIQUE、不带 WHERE、不用表达式） | 旧代码的读写不受影响 |
| `CREATE TABLE IF NOT EXISTS` | 旧代码不知道这张表，不读不写 |
| `ALTER TABLE x ADD COLUMN y …`：可空，或 `NOT NULL DEFAULT …` | 旧代码的 INSERT 不写这一列，取默认值 |

拒绝：`DROP`、`RENAME`、`UNIQUE`、`CHECK`、`REFERENCES`、`TRIGGER`、`VIEW`、没有默认值的 `NOT NULL`、`UPDATE` / `DELETE`（数据回填以后另开口子）、`STRICT`、生成列。

UNIQUE 和 CHECK 会让旧代码原本合法的写入失败；触发器会改变旧代码写入的效果。

### D5 第 1 步：索引按查询来定

每秒执行和按单逐个执行的查询要用上索引；一天一次的统计不建索引。在一份真实库的内存副本上，用 `EXPLAIN QUERY PLAN` 对照过建索引前后的计划（不跑 ANALYZE）。

| 索引 | 服务的查询 | 频率 | 建之前的计划 |
|---|---|---|---|
| `inputs(ticket_id, status)` | `_launch` 的 EXISTS（`scheduler.py:328-335`）、`card.refresh`（`card.py:420-424`）、`card.view` 待投递（`card.py:143`）、取待投递（`scheduler.py:408`）、追问去重（`core.py:178`）、最近一次开口（`scheduler.py:968`、`:997`，`outbox.py:757`，`card.py:350`，`core.py:189`） | 每秒 × 单数 | SCAN；`_launch` 每次临时建自动索引 |
| `reports(ticket_id)`（rowid 自带在索引末尾，`ORDER BY id`、`id>?` 也能用） | `card.view` 的终态 / 阶段（`core.py:480-502`）、分轮标记（`scheduler.py:361`、`:413`、`:588`、`:596`、`:957`、`:1058`）、`_launch` 的最近汇报、`projects.py:823`、`outbox.py:763`、P0-7 的重启收尾 | 每秒 × 单数；`ticket ls` × 单数 | SCAN |
| `outbox(status, ticket_id)` | `_heads`（`outbox.py:918-925`，主循环和媒体通道） | 每秒两次 | SCAN + 临时 B 树 |
| `outbox(report_id)` | `card._delivery`（`card.py:32`） | 每次刷卡 | SCAN |
| `outbox(ticket_id)` | `card._delivered_card`（`card.py:82`）、`outbox.py:795` | 每次刷结果卡 | SCAN |
| `events(ticket_id, kind)` | 故障等待（`metrics.py:65-67`）、成本提示（`core.py:616`）、控制台故障分段（`console.py:1042-1054`）、`diag.py:217` | 按单 | SEARCH 但要扫 |
| `events(kind)` | 更新状态和去重（`update.py:219`、`:1507`）、控制台（`console.py:539`、`:848`、`:1078`） | 每次心跳 / 检查 | SCAN |

建索引之后，上表的查询都变成 `SEARCH … USING INDEX`。

不建的：
- `created_at` 上的索引：只有 `ticket stats`、周报、匿名统计（一天一份）、诊断包用，全表扫几千行没关系。
- `bindings` 已有主键；`rounds`、`cap_calls` 只在统计里用。

### D6 清理是守护进程的定期任务，不是迁移

不放进迁移，原因有四：

1. 迁移在每个进程里跑，包括 bridge 快速通道的 `ticket lookup`。大量 DELETE 会拿着写锁卡住主会话。
2. 清理是持续要做的事，迁移只跑一次。
3. 保留天数是配置，迁移不应该依赖配置。
4. 删行不改表结构，不需要版本号保护。

做法：新增 `ticketd/prune.py`，守护进程主循环里加一行 `_guarded(throttle, "prune", …)`，放在 `daemon.py:312` 的 digest 旁边。

- 启动满 10 分钟后第一次跑，避开试用期自检（`update.py:917`）；之后距上次成功满 24 小时再跑。上次时间记在 `kv['prune.last_at']`。
- 每批最多删 500 行，用 `WHERE id IN (SELECT … LIMIT 500)` 写法，每批一个短事务；每次每张表最多 20 批，剩下的留到明天。
- 库忙（`db.is_busy`）就停下，一小时后再试。
- 出错记在 `prune` 这个来源下，不算进自检看的 `tick`（`daemon.py:322`）。
- CLI 永远不清理。

### D7 删什么、留什么

通用条件：`created_at < 现在 − 保留天数`，**而且**早于这张单当前一轮的开始（`created_at < tickets.started_at`）。没跑过的单（`started_at` 为空）什么都不删。发件箱和事件里不属于任何工单的系统行（`_ticketd`，`metrics.py:20`）只看天数。

| 表 | 删 | 留 | 为什么能删 / 为什么要留 |
|---|---|---|---|
| outbox | `status IN ('sent','dead')` | `pending`；当前状态卡对应的那一行（`sent_message_id = tickets.card_message_id`） | 读旧行的只有：`card._delivery` / `_delivered_card`（只看本轮、卡片 14 天内，`card.py:25`）、`cli.py:535`（刚插的行）、`stats` 的 dead 计数（按 `--days`） |
| reports | `status='progress'`，并且不是这张单 id 最大的那条 | 全部终态汇报（ready / blocked / failed / dropped / waiting） | progress 只在本轮里读（`core.py:480`、`:500`，`scheduler.py:957`）；终态汇报给 `ticket show` / `ls`（`cli.py:156`）、`_has_ready`（`projects.py:823`）、P0-7、匿名统计（`telemetry.py:387`）、`stats` 用 |
| events | 符合通用条件的 | 全表 id 最大的那条；正在故障等待（`outage_since` 不空）的单的事件 | 控制台游标比 `MAX(id)` 大时会当成「库被换过」而重置（`console.py:1072-1074`），所以最大那条不能删；故障分段要看本次故障的起点（`metrics.py:65-67`） |
| inputs | **不删** | 全部 | 用户原话要用：换会话时列历次追问（`core.py:553`）、回复目标（`core.py:189`）、追问去重（`core.py:178`）、「开口之后」的判断（`scheduler.py:968`、`:997`）；系统输入行数很少，删了省不了多少 |

**保留天数**：`TICKETD_RETENTION_DAYS`，默认 90；小于 30 按 30 算；0 = 关；写错按 90 算。

下限 30 天，是为了大于所有固定窗口：
- 飞书卡片只能编辑 14 天内的（`card.py:25`）；
- 诊断包 7 天（`diag.py:29`）、补发文档 7 天（`userauth.py:54`）、匿名统计补报 7 天（`telemetry.py:42`）、周报 7 天、用量 2 天（`usage.py:127`）；
- 故障等待默认 24 小时。

**对读历史的功能的影响**（逐一查过）：

- `ticket show` / `ticket ls` / 总览卡：最近一条汇报和本轮数据都在，不受影响。
- 重启恢复（`scheduler.py:271-282` 和 P0-7）：只看 running 单的本轮，不受影响。
- 卡片重发、刷新：本轮的发件箱行和当前卡对应的行都在，不受影响。
- 换会话：inputs 不删，不受影响。
- 控制台心跳：游标和最大 id 都在。故障分段读的是「全部历史」，删掉 90 天前的故障只会让判断更准。
- 匿名统计、诊断包、周报：窗口都在 30 天以内，不受影响。
- `ticket stats --days N`（N 大于保留天数）：事件那一行不全，终态汇报和 rounds 是全的。末尾加一句说明。

**实现时收紧（2026-12-07，对源码逐处核过）**：上表三处改得更保守——

- events：由「全表 id 最大的那条」改为**每张单每种事件留最新一条**。`core._cost_hint`（`core.py:681`）按单比较 `compact` / `compact_failed` 哪个最新，`update.event` 的去重、控制台心跳的 `last_code` 按种类取最近一条；只留全表最大那条时，最近一次压缩失败在保留期外就会被删、成本提示跟着变。全表最大那条是它所属（单, 种类）的最新一条，所以控制台游标照样不受影响。
- events：`outage_start` / `outage_end` 一律不删。`metrics.open_outage_since` 按事件配对故障起止，注释写明用户追问会清掉 `tickets.outage_since`，所以只保护 `outage_since` 不为空的单挡不住「起点被删、终点还在等」的情况。两类事件行数很少。
- reports：还在等发送（`pending`）的、或当前状态卡对应的发件箱行引用的 progress 不删。progress 汇报也会进发件箱（`core._add_report` 对 progress 也 `enqueue_message`），读这些行的 `outbox._doc_sources` 等虽然处理了汇报不存在，但留着更稳。

另：清理时等写锁最多 0.5 秒（`Pruner.tick` 临时改 `busy_timeout`，结束还原 10 秒），不然库忙时主循环会被卡 10 秒。

### D8 可见性

`ticket doctor` 末尾加一行「数据库：结构版本 N（本版 M）」，库比代码新时说明「是回滚后的状态，照常运行」。

这一行加在 `cmd_doctor`（`cli.py:490-499`），**不加进 `doctor_checks`**：控制台心跳读 `doctor_checks` 的检查项 id（`console.py:880`），新加 id 等于改契约（P1-1 的范围）。

## 备选

- **每步写成 Python 函数**：更灵活，但没法静态检查「只加不删」。这一期只用 SQL 列表；以后真要做数据回填，再加一种受检的函数步骤。
- **自己建一张 `schema_version` 表**：`user_version` 是现成的、事务性的，备份接口也会原样拷过去（`migrate.py:525` 的快照）。不需要另建。
- **和控制台一样，库比代码新就拒绝**：自动更新切回之后没有下一层兜底，拒绝等于服务停掉。不采用。
- **在迁移里一次性清理**：见 D6。
- **按单整体归档（整张单的历史搬进归档表或文件）**：工单没有「关闭」状态，idle 的单随时能追问。太重，不做。
- **按单删 inputs 里的系统输入（只留每类最新一条）**：省得太少，又要改 `scheduler.py:968` 那类「开口之后」的推理。不做。
- **建索引后跑 `ANALYZE`**：不跑也选得对（验证过），少一张 `sqlite_stat1` 表。

## 迁移与回滚

- **升级**：新代码第一次打开库，就在一个事务里补 7 个索引，`user_version` 从 0 变 1。几千行的库是毫秒级。
- **切回没有这套框架的旧版**（今天所有已发布的版本）：旧代码不读 `user_version`，照旧跑基线。多出来的索引由 SQLite 在它写入时自动维护；被清掉的行，它的读法也用不到（见 D7）。不需要动库。
- **切回有框架但更旧的版本**（以后）：走 D3。`min_compatible` 是 0，照常运行，不降版本号。再升回来时不重复迁移。
- **测试怎么模拟「上一版代码」**：
  1. `tests/fixtures/db_v0.py`：本 change 之前 `db.py` 的 `SCHEMA`、`MIGRATIONS`、`_migrate`、`connect` 的原样副本（去掉 `config` 依赖），外加旧代码对五张表的主要 INSERT / 查询语句，文件头写明「冻结，不要改」。新代码迁移并清理后，用它打开同一个库：不报错，能读写；再用新代码打开，版本号不变、不重复迁移，旧代码写的行能通过索引查到，`PRAGMA integrity_check` 是 ok。
  2. 往 `STEPS` 里临时加一个只加不删的第 2 步（比如 `ALTER TABLE tickets ADD COLUMN future_col TEXT`），迁到 2；再截回 1 步当「上一版」打开：照常运行，版本号仍是 2，插入工单不写新列也成功；再加回第 2 步打开，不重复执行。
  3. 把 `min_compatible` 设成大于 `db.latest()`：打开时抛 `SchemaTooNew`。另有测试钉住 `MIN_COMPATIBLE == 0`。
- **手工验证（维护者，不进仓库）**：在临时 HOME 里，用上一版发布包的 `ticket ls` / `show` / `stats` / `doctor` 和守护进程（假 claude、假 lark-cli）读一份迁移、清理过的库副本。

## 风险

| 风险 | 处理 |
|---|---|
| 迁移事务拿写锁时，旧守护进程或 bridge 的 `ticket` 正在写 | 第 1 步毫秒级，`busy_timeout` 10 秒；超时就抛出，下次打开再试，事务已回滚 |
| 清理删了还有人读的行 | D7 逐一对过读法。删除规则由 `PruneRulesTest` 逐条守（改坏任何一条都会报）；`ReadHistoryRegressionTest` 只证明 `show` / `ls` / `stats --days 7` / 匿名统计 / 控制台问题上报不读旧行，清理前后输出一致，它本身守不住规则 |
| 清理拿锁太久，P0-6 的收汇报因为库忙推迟 | 每批 500 行、短事务；P0-6 遇到库忙会改回原名、下一轮再收 |
| 以后有人往基线里加东西，或者在 `STEPS` 里写了破坏性语句 | 基线加注释；`STEPS` 有静态检查；`MIN_COMPATIBLE` 有测试钉住 |
| 删行后库文件不变小 | 预期如此，空页会复用。真要变小以后再考虑 `incremental_vacuum` |

## 和在途分支的关系

- `fenshen-a/P0-6-ingest-spool-errors`：只改 `core.py` 的收汇报和 spec §8。不冲突。它接住了 `sqlite3.Error`，正好兜住清理和迁移造成的短暂库忙。
- `fenshen-a/P0-7-recover-final-report`：在 `scheduler.py:279` 加了按单、按本轮查终态汇报的语句，`reports(ticket_id)` 索引覆盖它。清理不删终态汇报，也不碰本轮的行，P0-7 的判断不受影响。
- 文件重叠只有 `CHANGELOG.md`「未发布」列表的末尾。spec 改 §4 / §10，避开 P0 系列都改过的 §8 表尾。建议等 P0 批量合并后，从新的 main 切 `fenshen-a/P1-4-db-migrations`。

## 没做的

- 不加 requester / channel 列（P2-4 作为第 2 步加）。
- 不清理其他表；不清 `runs` 里的脚本快照（以后可能是个候选）。
- 不支持破坏性迁移、不做迁移前备份。
- 不改契约（心跳、匿名统计、doctor 的检查项 id）。
