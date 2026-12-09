## Why

工单的状态（`tickets.state`）有 6 种：`queued` / `running` / `idle` / `failed` / `held` / `stopped`（`waiting`、`blocked` 这些是汇报的状态 `reports.status`，不是工单状态）。改状态的地方散在两个文件里：`core.py` 5 处、`scheduler.py` 20 处，加上建单的 1 处 INSERT，一共 26 处。每处自己决定「从哪些状态可以改过来」：

- 18 处用 `touch_if(…, ("running",), state=…)`，只在 `running` 时改；
- 7 处用 `touch(…, state=…)`，不看当前状态，直接覆盖（`core.stop` / `hold` / `release` / `restart`，`scheduler._compact`、`_start`、`_start_run` 的开跑，以及重启恢复）。

这样有三个问题：

- **没有一张表能回答「从 X 能不能到 Y」**。加一个新状态（路线图里的「等审批」「远程执行中」）要逐处翻这 26 处，漏一处就是一条没人发现的非法迁移。
- **状态变了不留痕**。events 里没有状态变化的记录，`ticket show`、诊断包、控制台都只能看到「现在是什么」，看不到「怎么变成这样的」。P2-11（事件钩子）要按状态变化触发，也没有东西可挂。
- **有一处已知的竞态**（12-06 复核发现，核实属实）：服务重启时 `Scheduler.recover()` 先读出所有 `running` 的单（`scheduler.py:271`），逐个杀进程、等它退出、收汇报（每张单可能要几秒），最后用 `core.touch`（不看当前状态）改成 `idle`（`:290`）。用户在这几秒里执行 `ticket stop`，`stopped` 会被改回 `idle`，下一轮恢复输入照样投递，worker 又跑起来。

## What Changes

- **迁移表**：新建 `ticketd/states.py`，集中定义状态枚举和允许的迁移 `(from, to)`。每条迁移带一个名字（`start`、`finish`、`user_stop` …），说明为什么会走这条边。
- **唯一入口**：新增 `states.move(con, ticket_id, to, why, expect=…, **fields)`。它在同一条 `UPDATE … WHERE state IN (…)` 里检查当前状态、写新状态和其余字段，返回是否改成了。`expect` 不给时取迁移表里所有能到 `to` 的状态。不在表里的迁移直接抛 `IllegalTransition`（代码错误，测试里会报）。
- **26 处全部改走 `states.move`**（建单那处 INSERT 改用 `states.INITIAL`）。`core.touch` 以后传 `state=` 直接报错，只用来改别的列。单测静态检查 `ticketd/` 里没有别处写 `state=`。
- **状态变化写 events**：每次改成功记一条 `kind='state'`，`detail` 是 `from→to`，`code` 是迁移名。和状态改动在同一个事务里。
- **修掉重启恢复的竞态**：恢复时改用 `states.move(…, "idle", "recover", expect=("running",))`。用户在恢复过程中停单或暂停的，不再被改回来，恢复输入也不投递。

分两期：

- **第 1 期（本 change）**：迁移表、`states.move`、26 处改造、`state` 事件、恢复竞态。不加新状态，不改任何对外行为（除了竞态修复）。
- **第 2 期（另开 change）**：`ticket show` 和诊断包显示最近几次状态变化；P2-11 的事件钩子挂在 `state` 事件上。

## Non-goals

- 不加新状态（「等审批」「远程执行中」留到真要用的时候，加的时候只改迁移表）。
- 不改表结构，不加迁移步骤：`state` 列照旧是 TEXT，不加 CHECK（P1-4 的规则不允许，旧代码也会写这列）。
- 不改状态卡、总览卡、`ticket ls` 怎么显示状态。
- 不改调度策略（选单条件、并发上限、重试次数）。
