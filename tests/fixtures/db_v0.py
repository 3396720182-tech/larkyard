"""冻结：本仓库引入结构版本（openspec add-db-migrations，平台路线图 P1-4）之前的 ticketd/db.py。

回滚测试拿它当「上一版代码」：今天所有已发布的版本都是这样打开库的（不读 PRAGMA user_version，
每次跑一遍建表和补列）。SCHEMA / MIGRATIONS / _migrate / connect 原样照抄 0.3.20，只去掉了 config 依赖；
下面的 WRITES / READS 是旧代码对五张表的主要写入和查询。

不要改这个文件：它代表已经发出去的代码。新的表、列、索引写进 ticketd/db.py 的 STEPS。
"""
from __future__ import annotations

import sqlite3
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS tickets(
  id TEXT PRIMARY KEY,
  slug TEXT NOT NULL,
  title TEXT NOT NULL,
  chat_id TEXT NOT NULL,
  origin_message_id TEXT NOT NULL,
  request_text TEXT NOT NULL,
  router_note TEXT,
  ack_text TEXT NOT NULL,
  workdir TEXT NOT NULL,
  session_id TEXT NOT NULL,
  session_started INTEGER NOT NULL DEFAULT 0,
  state TEXT NOT NULL,
  pid INTEGER,
  started_at REAL,
  retries INTEGER NOT NULL DEFAULT 0,
  retry_at REAL NOT NULL DEFAULT 0,
  created_at REAL NOT NULL,
  updated_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS grants(
  ticket_id TEXT NOT NULL, path TEXT NOT NULL, created_at REAL NOT NULL,
  PRIMARY KEY(ticket_id, path)
);
-- 文件系统以外的沙箱授权（issue #20）：kind=local（本机网络：bind/listen、连本机端口）/ socket（unix socket 路径）
CREATE TABLE IF NOT EXISTS net_grants(
  ticket_id TEXT NOT NULL, kind TEXT NOT NULL, value TEXT NOT NULL, created_at REAL NOT NULL,
  PRIMARY KEY(ticket_id, kind, value)
);
-- 运营指标（metrics.py）：每轮的成本和结果、关键事件、少量键值状态（周报时刻、推送节流）
CREATE TABLE IF NOT EXISTS rounds(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  ticket_id TEXT NOT NULL, started_at REAL NOT NULL, ended_at REAL NOT NULL, cost_usd REAL NOT NULL DEFAULT 0,
  outcome TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS events(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  ticket_id TEXT NOT NULL, kind TEXT NOT NULL, detail TEXT NOT NULL DEFAULT '', created_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS kv(key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS bindings(message_id TEXT PRIMARY KEY, ticket_id TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS inputs(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  ticket_id TEXT NOT NULL, kind TEXT NOT NULL, text TEXT NOT NULL,
  source_message_id TEXT, status TEXT NOT NULL DEFAULT 'pending', created_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS reports(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  ticket_id TEXT NOT NULL, status TEXT NOT NULL, summary TEXT NOT NULL,
  artifacts_json TEXT NOT NULL DEFAULT '[]', ask TEXT, created_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS outbox(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  ticket_id TEXT NOT NULL, reply_to TEXT NOT NULL, text TEXT NOT NULL,
  status TEXT NOT NULL DEFAULT 'pending', attempts INTEGER NOT NULL DEFAULT 0,
  next_at REAL NOT NULL DEFAULT 0, last_error TEXT, sent_message_id TEXT, created_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS locks(path TEXT PRIMARY KEY, ticket_id TEXT NOT NULL);
-- 沙箱外执行（worker 用 ticket report --run 申请，用户批准后由 ticketd 在沙箱外执行）：script 是汇报时的快照，
-- 执行的是这份快照（写到 ~/.ticketd/runs/），不是工单目录里 worker 还能改的那个文件
CREATE TABLE IF NOT EXISTS runs(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  ticket_id TEXT NOT NULL, report_id INTEGER, path TEXT NOT NULL, script TEXT NOT NULL,
  status TEXT NOT NULL DEFAULT 'pending',  -- pending / approved / running / done / superseded / expired / interrupted
  exit_code INTEGER, pid INTEGER, created_at REAL NOT NULL, approved_at REAL, started_at REAL, finished_at REAL
);
-- 能力调用（openspec add-usage-report）：worker 调用控制台下发的技能脚本，按过程日志记一次；只有技能名和写死的归类码
CREATE TABLE IF NOT EXISTS cap_calls(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  ticket_id TEXT NOT NULL, cap TEXT NOT NULL, ok INTEGER NOT NULL, code TEXT, created_at REAL NOT NULL
);
-- 视频传到云空间后的链接（按工单 + 内容哈希）：同一个视频再次汇报时复用，不重复上传
CREATE TABLE IF NOT EXISTS drive_links(
  ticket_id TEXT NOT NULL, sha256 TEXT NOT NULL, url TEXT NOT NULL, created_at REAL NOT NULL,
  PRIMARY KEY(ticket_id, sha256)
);
"""

# 上线后加的列：老库用 ALTER TABLE 补上（CLI 和守护进程都会跑，重复添加的报错忽略）
MIGRATIONS = [
    ("tickets", "card_wanted", "INTEGER NOT NULL DEFAULT 0"),   # 1 = 这张单要状态卡（上线前的老单为 0）
    ("tickets", "card_message_id", "TEXT"),
    ("tickets", "card_key", "TEXT"),                              # 上次刷新时的里程碑签名
    ("tickets", "card_at", "REAL NOT NULL DEFAULT 0"),            # 上次成功发出/刷新的时间
    ("tickets", "card_attempts", "INTEGER NOT NULL DEFAULT 0"),
    ("tickets", "card_retry_at", "REAL NOT NULL DEFAULT 0"),
    ("tickets", "last_action_at", "REAL"),                        # 最后一次工具调用/结果（过程日志观测）
    ("tickets", "last_step", "TEXT"),
    ("tickets", "stall_alerted", "INTEGER NOT NULL DEFAULT 0"),
    ("tickets", "card_closed", "INTEGER NOT NULL DEFAULT 0"),    # 1 = 当前状态卡已收起成终态，不再改动
    ("tickets", "card_round", "REAL"),                            # 当前状态卡显示的是哪一轮（该轮的 started_at）
    ("tickets", "card_sent_at", "REAL"),                          # 当前状态卡的发出时间（飞书只能编辑 14 天内的消息）
    ("tickets", "executor", "TEXT NOT NULL DEFAULT 'claude'"),   # 建单时定下，之后不变（会话不能跨执行器迁移）
    ("tickets", "outage_since", "REAL"),
    ("tickets", "ctx_tokens", "INTEGER NOT NULL DEFAULT 0"),      # 上一轮的上下文峰值（token），到阈值下一轮先压缩会话
    ("rounds", "ctx_tokens", "INTEGER NOT NULL DEFAULT 0"),       # 这一轮的上下文峰值
    ("tickets", "cost_usd", "REAL NOT NULL DEFAULT 0"),           # 这张单 worker 累计花了多少（美元，Claude 报的）
    ("tickets", "session_cost", "REAL NOT NULL DEFAULT 0"),       # 当前会话的累计成本（Claude 的 total_cost_usd 按会话累计）                          # 非空 = 故障等待中（断网、余额不足等），从这一刻起算时限
    ("tickets", "bg_wait", "TEXT"),                               # 非空 = 本轮已结束但还在等后台任务（内容是任务描述）
    ("tickets", "auto_halted", "INTEGER NOT NULL DEFAULT 0"),     # 1 = 停止自动调度（故障等待到期、worker 起不来），等用户追问 / 放开 / 换会话
    ("outbox", "card_json", "TEXT"),                             # 非空 = 发卡片（text 是卡片发不出去时的兜底）
    ("outbox", "report_id", "INTEGER"),                           # 这条消息对应的汇报
    ("outbox", "media_json", "TEXT"),                             # 非空 = 发视频消息（结果卡里放不进的视频；text 是发不出去时的兜底）
    # 事件的归类结果（只放代码里写死的枚举值，如 balance / 230011 / image:ok）：匿名统计只读这一列，不读 detail 原文
    ("events", "code", "TEXT NOT NULL DEFAULT ''"),
    ("events", "seconds", "REAL"),                                # 媒体上传 / 导入用了多久
    ("events", "size", "INTEGER"),                                # 媒体文件多大（字节）
    ("tickets", "project", "TEXT"),                               # 归入的项目名（NULL = 不属于任何项目）：建单时定
    ("tickets", "cat", "TEXT"),                                   # 大类代号（usage.CATS）：建单时定，用量统计只读这一列
]


def _migrate(con: sqlite3.Connection) -> None:
    for table, col, decl in MIGRATIONS:
        have = {r["name"] for r in con.execute("PRAGMA table_info(%s)" % table)}
        if col in have:
            continue
        try:
            con.execute("ALTER TABLE %s ADD COLUMN %s %s" % (table, col, decl))
        except sqlite3.OperationalError as e:
            if "duplicate column" not in str(e):
                raise


def connect(path: Path) -> sqlite3.Connection:
    con = sqlite3.connect(str(path), timeout=10, isolation_level=None)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA journal_mode=WAL")
    con.execute("PRAGMA busy_timeout=10000")
    con.executescript(SCHEMA)
    _migrate(con)
    return con


# 旧代码的写入（0.3.20：core.create_ticket / add_input / 收汇报、metrics.event、outbox 入队）
WRITES = [
    ("INSERT INTO tickets(id, slug, title, chat_id, origin_message_id, request_text, router_note,"
     " ack_text, workdir, session_id, state, card_wanted, created_at, updated_at, executor, cat, project)"
     " VALUES(?,?,?,?,?,?,?,?,?,?,?,1,?,?,?,?,?)",
     ("T9001", "old", "旧代码建的单", "oc_1", "om_old", "做点什么", None, "收到", "/tmp/w", "s-old", "queued",
      1.0, 1.0, "claude", None, None)),
    ("INSERT INTO inputs(ticket_id, kind, text, source_message_id, created_at) VALUES(?,?,?,?,?)",
     ("T9001", "assignment", "做点什么", "om_old", 1.0)),
    ("INSERT INTO reports(ticket_id, status, summary, artifacts_json, ask, created_at) VALUES(?,?,?,?,?,?)",
     ("T9001", "ready", "做完了", "[]", None, 2.0)),
    ("INSERT INTO outbox(ticket_id, reply_to, text, card_json, report_id, created_at) VALUES(?,?,?,?,?,?)",
     ("T9001", "om_old", "结果", "{}", 1, 2.0)),
    ("INSERT INTO events(ticket_id, kind, detail, created_at, code, seconds, size) VALUES(?,?,?,?,?,?,?)",
     ("T9001", "round", "", 2.0, "", None, None)),
    ("UPDATE tickets SET state=?, updated_at=? WHERE id=?", ("idle", 3.0, "T9001")),
    ("UPDATE outbox SET status='sent', sent_message_id=? WHERE ticket_id=?", ("om_card_old", "T9001")),
]

# 旧代码的查询（调度器选单、取待投递、最近汇报、发件箱队头、按种类取最近事件）
READS = [
    ("SELECT * FROM inputs WHERE ticket_id=? AND status='pending' ORDER BY id", ("T9001",)),
    ("SELECT * FROM reports WHERE ticket_id=? ORDER BY id DESC LIMIT 1", ("T9001",)),
    ("SELECT * FROM outbox WHERE id IN (SELECT MIN(id) FROM outbox WHERE status='pending' GROUP BY ticket_id)", ()),
    ("SELECT code, detail, created_at FROM events WHERE kind=? ORDER BY id DESC LIMIT 1", ("round",)),
    ("SELECT * FROM tickets WHERE id=?", ("T9001",)),
]
