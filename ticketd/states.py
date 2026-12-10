"""工单状态和状态迁移（openspec explicit-ticket-states，平台路线图 P1-7）。

改 tickets.state 只能经过 move()：迁移表在这里，每次改成功在同一个事务里记一条 kind='state' 的事件。
起点集合照抄本模块之前每处代码实际认的状态（第 1 期不收紧、不放宽，见 design D1）。
waiting / blocked / ready / dropped 是汇报的状态（reports.status），不是工单状态。
"""
from __future__ import annotations

import sqlite3

QUEUED, RUNNING, IDLE, FAILED, HELD, STOPPED = "queued", "running", "idle", "failed", "held", "stopped"
ALL = (QUEUED, RUNNING, IDLE, FAILED, HELD, STOPPED)
INITIAL = QUEUED
RUNNABLE = (QUEUED, IDLE, FAILED)  # 调度器选单的起点

# 迁移名 -> (允许的起点, 终点)。同一条边可能有不同原因（finish 和 recover 都是 running -> idle），事件里按名字分开
TRANSITIONS = {
    "start": ((QUEUED, IDLE, FAILED), RUNNING),                       # worker / 压缩轮开跑
    "start_run": ((IDLE, FAILED), RUNNING),                           # 沙箱外执行开跑
    "finish": ((RUNNING,), IDLE),                                     # 本轮结束、重试排队、换会话后续做
    "fail": ((RUNNING,), FAILED),                                     # 本轮失败、起不来、故障等待到期
    "user_stop": ((QUEUED, RUNNING, IDLE, FAILED, HELD), STOPPED),
    "user_hold": ((QUEUED, RUNNING, IDLE, FAILED), HELD),
    "user_release": ((HELD, STOPPED), IDLE),
    "user_restart": ((IDLE, FAILED, HELD, STOPPED), IDLE),            # 换新会话：状态可能不变，也记一条
    "recover": ((RUNNING,), IDLE),                                    # 服务重启，被打断的一轮安排恢复
}


class IllegalTransition(ValueError):
    """迁移名不在 TRANSITIONS 里：代码写错了，不是运行时会碰到的情况。"""


def move(con: sqlite3.Connection, ticket_id: str, name: str, **fields) -> bool:
    """按迁移名改状态，顺带写 fields。当前状态不在起点里时什么都不改、返回 False（和 touch_if 一样）。
    读当前状态、条件更新、记事件在同一个事务里：调用方已开事务就用它，没开就自己开。
    记事件失败时异常往外抛，状态跟着回滚（状态和时间线要一致，design D4）。"""
    if name not in TRANSITIONS:
        raise IllegalTransition(name)
    if "state" in fields:
        raise ValueError("move() 的终点由迁移名决定，不要再传 state")
    if con.in_transaction:
        return _move(con, ticket_id, name, fields)
    from . import db
    with db.tx(con):
        return _move(con, ticket_id, name, fields)


def _move(con: sqlite3.Connection, ticket_id: str, name: str, fields: dict) -> bool:
    from . import db
    sources, dst = TRANSITIONS[name]
    row = con.execute("SELECT state FROM tickets WHERE id=?", (ticket_id,)).fetchone()
    if row is None or row[0] not in sources:
        return False
    now = db.now()
    fields = dict(fields, state=dst, updated_at=now)
    cols = ", ".join("%s=?" % k for k in fields)
    cur = con.execute("UPDATE tickets SET %s WHERE id=? AND state=?" % cols,
                      list(fields.values()) + [ticket_id, row[0]])
    if cur.rowcount != 1:
        return False
    con.execute("INSERT INTO events(ticket_id, kind, detail, code, created_at) VALUES(?, 'state', ?, ?, ?)",
                (ticket_id, "%s→%s" % (row[0], dst), name, now))
    return True
