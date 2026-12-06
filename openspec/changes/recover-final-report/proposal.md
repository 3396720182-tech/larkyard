## Why

`Scheduler.recover` 对所有 `running` 工单一律补 `recovery` 输入，不看这一轮是不是已经交了终态汇报。worker 交了 ready 但进程还没退、或 `_settle` 写到一半时守护进程被杀，重启后 worker 会再跑一轮、再发一张结果卡（平台路线图 P0-7，已对照 `ticketd/scheduler.py` 核实）。

## What Changes

- 重启恢复：收完待收件后，查这一轮（`created_at >= started_at`）有没有非 progress 的汇报；有就照正常结束收尾，不补恢复输入。
- 新增 `Scheduler._close_round`，`_settle` 和重启恢复共用；「已恢复」事件和状态迁移在一个事务里。

## Non-goals

不改分轮依据（仍是 `tickets.started_at`）；不把 `_settle` 整个并进一个事务（收件自己开事务，SQLite 不能嵌套，中间崩了由重启收尾兜住）。

## Impact

`ticketd/scheduler.py`（`recover`、`_settle`、`_close_round`）、`tests/test_scheduler.py`、`docs/spec.md` §8。库不变。
