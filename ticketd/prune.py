"""定期清理旧的过程记录（平台路线图 P1-4，openspec add-db-migrations D6 / D7，spec §4「调整」）。

只在守护进程里跑（Pruner.tick，每天一次），ticket 命令从不清理。保留天数见 config.retention_days()。

一行能删，要同时满足：早于「现在 − 保留天数」；属于某张单时，还要早于这张单当前一轮的开始（tickets.started_at，
为空 = 没跑过，不删）。不属于任何工单的系统行（_ticketd）只看天数。在这个前提下：

- outbox：只删已发出（sent）和放弃的（dead）；不删当前状态卡对应的那一行（card._delivered_card 靠它重画结果卡）。
- reports：只删 progress；每张单最新的一条不删（ticket show / ls、调度器选单都看它）；还在等发送的、或当前状态卡
  对应的发件箱行引用的不删。终态汇报一条都不删。
- events：每张单每种事件留最新一条（按种类取最近一条的读法、控制台的 id 游标都不受影响）；故障起止
  （outage_start / outage_end）不删：起止按事件配对，用户追问会清掉 tickets.outage_since；故障等待中的单不删。
- inputs：不删（用户原话：换会话、回复目标、追问去重都要用）。
"""
from __future__ import annotations

import sqlite3
from typing import Dict, Optional

from . import config, db, metrics

BATCH = 500             # 每批最多删这么多行，一批一个短事务
MAX_BATCHES = 20        # 每次每张表最多这么多批，剩下的留到下一次
FIRST_AFTER = 600.0     # 启动满 10 分钟后才第一次跑：避开新版本试用期的自检
EVERY = 86400.0         # 距上次成功满 24 小时再跑
RETRY_AFTER = 3600.0    # 库忙或出错：一小时后再试
BUSY_MS = 500           # 清理时等写锁最多这么久（主循环的连接平时等 10 秒）：库忙就让开，不卡住调度
LAST_KEY = "prune.last_at"
KEEP_EVENT_KINDS = ("outage_start", "outage_end")

# 早于这张单当前一轮的开始；不属于任何工单的系统行只看天数
_BEFORE_ROUND = ("(NOT EXISTS(SELECT 1 FROM tickets t WHERE t.id=x.ticket_id)"
                 " OR x.created_at < (SELECT t.started_at FROM tickets t WHERE t.id=x.ticket_id))")
_CARD_MIDS = "SELECT card_message_id FROM tickets WHERE card_message_id IS NOT NULL"

_RULES = (
    ("outbox",
     "x.created_at<? AND x.status IN ('sent','dead')"
     " AND (x.sent_message_id IS NULL OR x.sent_message_id NOT IN (%s)) AND %s" % (_CARD_MIDS, _BEFORE_ROUND)),
    ("reports",
     "x.created_at<? AND x.status='progress'"
     " AND x.id NOT IN (SELECT MAX(id) FROM reports GROUP BY ticket_id)"
     " AND x.id NOT IN (SELECT report_id FROM outbox WHERE report_id IS NOT NULL"
     "                  AND (status='pending' OR sent_message_id IN (%s)))"
     " AND %s" % (_CARD_MIDS, _BEFORE_ROUND)),
    ("events",
     "x.created_at<? AND x.kind NOT IN (%s)"
     " AND x.id NOT IN (SELECT MAX(id) FROM events GROUP BY ticket_id, kind)"
     " AND NOT EXISTS(SELECT 1 FROM tickets t WHERE t.id=x.ticket_id AND t.outage_since IS NOT NULL)"
     " AND %s" % (",".join("'%s'" % k for k in KEEP_EVENT_KINDS), _BEFORE_ROUND)),
)


def prune(con: sqlite3.Connection, now: Optional[float] = None, days: Optional[int] = None) -> Dict[str, int]:
    """按上面的规则删一次，返回每张表删了多少行。days 为 0 时什么都不删。
    库忙时抛 sqlite3.OperationalError（db.is_busy 为真），已经提交的批次保留。"""
    now = db.now() if now is None else now
    days = config.retention_days() if days is None else days
    counts = {table: 0 for table, _ in _RULES}
    if not days:
        return counts
    cutoff = now - days * 86400.0
    for table, where in _RULES:
        sql = "DELETE FROM %s WHERE id IN (SELECT x.id FROM %s x WHERE %s ORDER BY x.id LIMIT %d)" % (
            table, table, where, BATCH)
        for _ in range(MAX_BATCHES):
            with db.tx(con):
                n = con.execute(sql, (cutoff,)).rowcount
            counts[table] += n
            if n < BATCH:
                break
    return counts


class Pruner:
    """守护进程主循环里每秒调一次 tick；到点才真的清理。"""

    def __init__(self, started_at: Optional[float] = None):
        self.started_at = db.now() if started_at is None else started_at
        self.next_try = 0.0
        self.last: Optional[float] = None   # 上次成功的时间（kv 里那条的缓存）

    def tick(self, con: sqlite3.Connection, now: Optional[float] = None) -> Optional[Dict[str, int]]:
        now = db.now() if now is None else now
        if now < self.started_at + FIRST_AFTER or now < self.next_try:
            return None
        days = config.retention_days()
        if not days:
            return None
        if self.last is None:
            try:
                self.last = float(metrics.kv_get(con, LAST_KEY) or 0)
            except ValueError:
                self.last = 0.0
        if now - self.last < EVERY:
            return None
        self.next_try = now + RETRY_AFTER   # 先占上：出错时不会每秒重试
        old_timeout = con.execute("PRAGMA busy_timeout").fetchone()[0]
        con.execute("PRAGMA busy_timeout=%d" % BUSY_MS)
        try:
            counts = prune(con, now=now, days=days)
            metrics.kv_set(con, LAST_KEY, repr(now))
        except sqlite3.OperationalError as e:
            if db.is_busy(e):
                return None  # 库忙：让开，一小时后再试（已经提交的批次保留）
            raise
        finally:
            con.execute("PRAGMA busy_timeout=%d" % old_timeout)
        self.last, self.next_try = now, 0.0
        return counts
