## Why

`core.ingest_spool` 只接住文件和格式错误。`add_report` 写库遇到 `sqlite3.Error`（库被占着）时异常逃出，文件停在 `.claimed-*`，而收件只看不以点开头的文件，这份汇报（可能是终态结果）永久丢失，工单一直停在 running（平台路线图 P0-6，已对照源码核实）。

## What Changes

- 写库遇到库忙（`db.is_busy`）：改回原名，本轮不再收这个目录后面的文件（保持顺序），下一轮再收。写库在 `BEGIN IMMEDIATE` 事务里，已回滚，重收不会重复。
- 整库的 `sqlite3.Error`（磁盘满、I/O 错误、只读、缺表、库损坏）：和这份汇报无关，换下一份也一样，同样改回原名、停收，记 `alerts.log`；标 `.bad` 会把这一轮所有汇报作废。
- 和这份汇报内容有关的错（`IntegrityError` / `DataError`，重收不会好）和其他意料之外的异常：标 `.bad`，接着收后面的，不挡住这张单后面的汇报。
- 每次收件先把孤儿 `.claimed-*` 改回原名重收（守护进程在认领后被杀）。
- 收完删不掉的改名 `.done-*`，和孤儿区分，不会再收一遍。
- `add_report` 里事务之后的 `projects.on_final_report` 出错不往外抛（汇报已落库，抛出去会被重收一遍）。

## Non-goals

不改汇报格式、不改每轮上限、不改调度。

## Impact

`ticketd/core.py`（`ingest_spool`、`_drop_claimed`、`add_report`）、`tests/test_core.py`、`docs/spec.md` §8。库不变；回退只还原代码。
