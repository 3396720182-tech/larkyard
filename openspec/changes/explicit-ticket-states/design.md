## 背景（12-09 对 main e76b437 核实）

- **状态只有 6 种**：`queued`（建单，`core.py:162`）、`running`、`idle`、`failed`、`held`、`stopped`。`waiting` / `blocked` / `ready` / `dropped` 是汇报状态（`reports.status`），不写进 `tickets.state`。本机真实库 150 张单：idle 135、stopped 12、held 2、failed 1。
- **怎么改的**：`core.touch(con, id, **fields)`（`core.py:26`）直接 `UPDATE tickets SET …`；`core.touch_if(con, id, expected, **fields)`（`:32`）多一个 `AND state IN (…)`，返回是否改成。两者都可以顺带改任意列。
- **26 处写状态**，按迁移归类（行号为 main e76b437）：

| 迁移 | 位置 | 现在怎么写 | 现在认的起点 |
|---|---|---|---|
| 建单 → queued | `core.create` `:162` | INSERT | — |
| 开跑 → running | `scheduler._start_compact` `:372`、`_start` `:424`、`_start_run` `:710` | `touch` | 事务里先读一次 `state`，在 `queued/idle/failed`（`_start_run` 只认 `idle/failed`）才改 |
| 本轮正常结束 → idle | `_start_compact` `:386`（压缩起不来）、`_watch_run` `:741` `:782`、`_settle_compact` `:925` `:959`、`core.session_lost` `:709`、`_missed_bg` `:1029`、`_settle` `:1070` `:1076` `:1088` | `touch_if(("running",))` | running |
| 本轮交了汇报 → idle / failed | `_close_round` `:1040` | `touch_if(("running",))` | running |
| 重试排队 → idle | `_schedule_retry` `:803` | `touch_if(("running",))` | running |
| 本轮失败 → failed | `_start_failed` `:482`、`_outage` `:840`、`_reap` `:908`、`_session_lost` `:988`、`_settle` `:1122` | `touch_if(("running",))` | running |
| 用户停止 → stopped | `core.stop` `:611` | `touch` | 除 stopped 外任何状态 |
| 用户暂停 → held | `core.hold` `:619` | `touch` | 除 stopped / held 外任何状态 |
| 放开 / 恢复 → idle | `core.release` `:634` | `touch` | held / stopped（事务里先检查） |
| 换新会话 → idle | `core.restart` `:649` | `touch` | 除 running / queued 外（事务里先检查） |
| 重启恢复 → idle | `scheduler.recover` `:290` | `touch` | **不检查**（见 D5） |

- **用户停止 / 暂停正在跑的单**：`core.stop` / `hold` 只改状态，不碰进程。调度器下一拍在 `_watch`（`:857-867`）里看到状态不再是 `running`，就给进程发信号；进程退出后 `_settle` 里所有 `touch_if(("running",))` 都落空，用户的状态留住。这条路径已经正确，本 change 不改它的行为。
- **读状态的地方**：scheduler 11 处、core 10 处、card 8 处、cli 6 处，其余模块各 1～2 处。都是读，本 change 不动。

## 决定

### D1 迁移表放在新模块 `ticketd/states.py`

```python
QUEUED, RUNNING, IDLE, FAILED, HELD, STOPPED = "queued", "running", "idle", "failed", "held", "stopped"
ALL = (QUEUED, RUNNING, IDLE, FAILED, HELD, STOPPED)
INITIAL = QUEUED
RUNNABLE = (QUEUED, IDLE, FAILED)          # 调度器选单的起点（scheduler._launch 的 SQL 也用它拼）

# 迁移名 -> (允许的起点, 终点)
TRANSITIONS = {
    "start":        ((QUEUED, IDLE, FAILED), RUNNING),   # worker / 压缩轮开跑
    "start_run":    ((IDLE, FAILED), RUNNING),           # 沙箱外执行开跑
    "finish":       ((RUNNING,), IDLE),                  # 本轮结束、交了非失败汇报、重试排队、换会话后续做
    "fail":         ((RUNNING,), FAILED),                # 本轮失败、起不来、故障等待到期
    "user_stop":    ((QUEUED, RUNNING, IDLE, FAILED, HELD), STOPPED),
    "user_hold":    ((QUEUED, RUNNING, IDLE, FAILED), HELD),
    "user_release": ((HELD, STOPPED), IDLE),
    "user_restart": ((IDLE, FAILED, HELD, STOPPED), IDLE),
    "recover":      ((RUNNING,), IDLE),                  # 服务重启，被打断的一轮安排恢复
}
```

- 起点集合照抄现在每处实际认的状态（上表最后一列），**不收紧、不放宽**。第 1 期的目标是「行为不变，规则显式」。
- `user_restart` 从 `idle` 到 `idle` 是自环：换会话不改状态，但要清 `retries`、换 `session_id`。自环也记 `state` 事件（D4），这样换会话在时间线上看得到。
- 迁移按**名字**查，不按 `(from, to)` 查：同一条边可能有不同的原因（`finish` 和 `recover` 都是 running → idle），事件里要分得开。

### D2 唯一入口 `states.move()`

```python
def move(con, ticket_id, name, **fields) -> bool:
    """按迁移名改状态。起点不对返回 False（和 touch_if 一样）；name 不在表里抛 IllegalTransition。
    同一条 UPDATE 里检查起点、写终点和 fields；改成了记一条 state 事件。调用方负责事务。"""
```

- 签名用迁移名，不用目标状态：`states.move(con, tid, "fail", pid=None, auto_halted=1)`。读代码的人一眼看到「这里是失败」，查表就知道起点。
- `_close_round` 的终点取决于汇报（failed → `fail`，其余 → `finish`），调用处选名字。
- 返回值和 `touch_if` 一样，调用处现有的 `if not touch_if(...)` 判断原样保留。
- `move` 内部先 `SELECT state` 再条件 `UPDATE`，两步要在同一个事务里，否则两步之间状态可能被别的连接改掉，事件里的 `from` 就是错的。核过 26 处：16 处已经在 `db.tx` 里；10 处是单条 `touch_if`，没有事务（`scheduler.py` `:386` `:482` `:908` `:925` `:959` `:988` `:1070` `:1076` `:1088` `:1122`）。`move` 自己检查 `con.in_transaction`，不在事务里就自己包一层 `db.tx`，调用点不用改结构。要读旧状态是因为事件要记 `from`。
- `core.touch` 收到 `state=` 时抛 `ValueError`。`touch_if` 保留给不改状态、但要按状态过滤的写（目前没有，留着不删，免得动无关代码）。

### D3 静态守卫

单测扫 `ticketd/*.py`：

- 除 `states.py` 外，不允许出现 `state=` 作为 `touch` / `touch_if` 的关键字参数，也不允许 `UPDATE tickets SET` 里出现 `state`。
- `INSERT INTO tickets` 里的状态值必须是 `states.INITIAL`。
- 每个迁移名至少被一个调用点用到（防止表里留死边）。

这和 P1-4 的 `POSITIONAL_INSERT_TABLES` 是同一种做法：让以后加代码的人在测试里撞上规则，而不是靠评审记得。

### D4 状态变化写 events

- 每次 `move` 改成功，在同一个事务里 `INSERT INTO events(ticket_id, kind, detail, code, created_at)`：`kind='state'`，`detail='running→idle'`，`code` 为迁移名。
- 不用 `metrics.record`：它吞掉所有异常（「指标不能挡住正事」）。状态事件和状态改动要么一起成功要么一起回滚，所以直接写，异常往外抛，让外层事务回滚。
- **量**：每轮大约 2 条（开跑、结束）。本机 150 单、约 900 轮，相当于再多 1800 条事件，P1-4 的每日清理照常处理（`state` 事件按「每单每种留最新一条」保留，见 P1-4 D7）。
- **不影响的读法**（逐个核过）：
  - `ticket stats` 的「事件」一行：`state` 加进不列出的种类（和 `run_requested` 一样），不然每天几十条会刷屏。
  - 匿名统计：只上报白名单里的事件种类（`telemetry_schema.json`），`state` 不在里面，不加。
  - 控制台问题上报：按 `FAULT_EVENT_KINDS` 过滤，不受影响。
  - 诊断包的「最近 30 条事件」：会多出 state 行，正好是想要的（排障时能看到状态怎么变的）。

### D5 重启恢复的竞态

现在（`scheduler.py:271-291`）：

```
rows = SELECT * FROM tickets WHERE state='running'     # 一次读出
for t in rows:
    杀进程、等退出、清孤儿、收汇报                      # 每张单可能几秒
    if 这一轮交了终态汇报: _close_round(...)            # touch_if(running)，没问题
    else: touch(state='idle'); add_input('recovery')   # 不看当前状态
```

用户在「杀进程…收汇报」那几秒里执行 `ticket stop`，状态被改回 `idle`，恢复输入照样加上，下一拍 worker 又起来了。

改成：

```
    with db.tx:
        if states.move(con, tid, "recover", pid=None, bg_wait=None):
            add_input('recovery')
        else:
            记日志「恢复时用户已经停止 / 暂停，不再续做」
```

- 只在仍是 `running` 时改成 `idle` 并加恢复输入；用户已经停了，就什么都不做（进程已经杀了，锁在循环结束后统一清）。
- 测试：在收汇报的钩子里模拟另一个连接执行 `core.stop`，断言结束后状态是 `stopped`、没有 `recovery` 输入。修复前这个测试失败。

### D6 不加 CHECK、不改表

`tickets.state` 照旧是 `TEXT NOT NULL`。加 CHECK 要重建表，P1-4 的迁移规则不允许，而且试用期切回的旧代码也在写这一列。合法性由 `states.move` 和静态守卫保证。

## 风险

| 风险 | 处理 |
|---|---|
| 26 处改造漏了或改错起点，行为悄悄变了 | 起点照抄现状（D1），每处改造前后跑全量单测；selftest 跑一遍（动了调度） |
| `move` 多一次 `SELECT`，主循环变慢 | 每轮 2 次、按主键查，可忽略 |
| 状态事件写失败把正事回滚掉 | 有意为之（D4）：状态和事件要一致。失败的唯一原因是库错误，这时状态本来也写不进 |
| 旧版本（试用期切回）不写 state 事件 | 只是那段时间时间线有空缺，不影响功能 |
| 第 2 期要的东西第 1 期没留好 | 事件格式（kind / detail / code）在 spec 里写死，第 2 期只读不改 |

## 和在途工作的关系

- Windows PR #43 / #59 改了 `scheduler.py` 和 `core.py`（各自的平台分支）。本 change 合并后它们要变基，冲突在状态写入那几行，按「改成 `states.move`」解。路线图已定 Windows 等 P2-2 之后再合，顺序上不冲突。
- P2-11（事件钩子）依赖本 change 的 `state` 事件。

## 没做的

- 第 2 期：`ticket show` / 诊断包显示状态时间线。
- 新状态。
- 把 `touch_if` 删掉（没有调用点后再删）。
