## ADDED Requirements

### Requirement: 工单状态和迁移集中定义
`ticketd/states.py` SHALL 定义工单的全部状态（`queued`、`running`、`idle`、`failed`、`held`、`stopped`）、初始状态 `INITIAL = "queued"`，以及迁移表 `TRANSITIONS`：迁移名 → (允许的起点集合, 终点)。第 1 期的迁移表 MUST 与本 change 之前每处代码实际认的起点一致（design D1），不得收紧或放宽。

#### Scenario: 表里的状态都是已知状态
- **WHEN** 遍历 `TRANSITIONS`
- **THEN** 每个起点和终点都在 `states.ALL` 里

#### Scenario: 每个迁移名都有人用
- **WHEN** 扫描 `ticketd/*.py`（不含 `states.py`）里的 `states.move(` 调用
- **THEN** `TRANSITIONS` 里的每个迁移名至少出现一次

### Requirement: 改状态只能经过 states.move
改 `tickets.state` SHALL 只经过 `states.move(con, ticket_id, name, **fields)`。它 SHALL 在一个事务里读出当前状态，当前状态在该迁移的起点集合里时，用一条 `UPDATE … WHERE id=? AND state=?` 写入终点、`updated_at` 和 `fields`，并返回 True；否则 MUST NOT 改任何列，返回 False。调用方不在事务里时它 SHALL 自己开事务。`name` 不在 `TRANSITIONS` 里时 SHALL 抛 `states.IllegalTransition`。`core.touch` 收到 `state` 参数时 SHALL 抛 `ValueError`。建单的 INSERT SHALL 写 `states.INITIAL`。

#### Scenario: 合法迁移
- **WHEN** 工单是 `running`，调用 `states.move(con, tid, "fail", pid=None)`
- **THEN** 返回 True，状态是 `failed`，`pid` 为空

#### Scenario: 起点不对
- **WHEN** 工单是 `stopped`，调用 `states.move(con, tid, "finish")`
- **THEN** 返回 False，工单的所有列都没变，没有新的 `state` 事件

#### Scenario: 不存在的迁移
- **WHEN** 调用 `states.move(con, tid, "teleport")`
- **THEN** 抛 `IllegalTransition`

#### Scenario: 静态守卫
- **WHEN** 扫描 `ticketd/*.py`（不含 `states.py`）
- **THEN** 没有 `touch(…, state=…)` / `touch_if(…, state=…)`，没有在 `UPDATE tickets SET` 里写 `state` 的语句

### Requirement: 状态变化写事件
`states.move` 改成功时 SHALL 在同一个事务里写一条事件：`kind='state'`，`detail` 为 `<起点>→<终点>`，`code` 为迁移名。写事件失败 SHALL 让整个事务回滚（状态也不改）。`ticket stats` 的「事件」一行 MUST NOT 列出 `state`；匿名统计 MUST NOT 上报它。

#### Scenario: 一轮正常跑完
- **WHEN** 一张新单被调度、跑完一轮交 `ready`
- **THEN** events 里依次有 `queued→running`（start）和 `running→idle`（finish）两条 `state` 事件

#### Scenario: 用户停止正在跑的单
- **WHEN** 工单 `running` 时用户执行 `ticket stop`，随后 worker 进程退出
- **THEN** 有一条 `running→stopped`（user_stop）事件；之后没有别的 `state` 事件，状态仍是 `stopped`

#### Scenario: 事件写不进去
- **WHEN** 写 `state` 事件时数据库报错
- **THEN** `move` 抛出异常，工单状态没变

### Requirement: 重启恢复不覆盖用户的停止和暂停
服务重启时，`Scheduler.recover()` 对还是 `running` 的单 SHALL 用迁移 `recover`（起点只有 `running`）改成 `idle`，并且只在改成功时加 `recovery` 输入。恢复过程中用户已经停止或暂停的单 MUST 保持 `stopped` / `held`，MUST NOT 加 `recovery` 输入。

#### Scenario: 恢复过程中用户停单
- **WHEN** 服务重启，`recover()` 读出工单为 `running`；在它收汇报的过程中，另一个连接执行 `core.stop`
- **THEN** `recover()` 结束后工单是 `stopped`，没有 `recovery` 输入，没有 `running→idle` 的事件

#### Scenario: 正常恢复
- **WHEN** 服务重启时工单是 `running`、这一轮没交终态汇报、期间没人改它
- **THEN** 工单是 `idle`，有一条 `recovery` 输入和一条 `running→idle`（recover）事件
