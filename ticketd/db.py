from __future__ import annotations

import re
import sqlite3
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Optional

from . import config

# 基线：冻结。每次打开库都跑一遍（建表 + 下面的补列），今天所有装机的库都靠它补齐，旧版本也跑同一份。
# 新的表、列、索引一律写进后面的 STEPS，不再往这里和 MIGRATIONS 里加（openspec add-db-migrations）。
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

# 上线后加的列：老库用 ALTER TABLE 补上（CLI 和守护进程都会跑，重复添加的报错忽略）。冻结，同上：新列写进 STEPS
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


# 结构版本（openspec add-db-migrations，spec §4「调整」）：PRAGMA user_version 记库迁到了第几步。
# 第 i 步是 STEPS[i-1]，一组 SQL，在同一个事务里和版本号一起提交。只能加不能改（check_step，单测强制）：
# 旧代码不读版本号，照常读写迁过的库——自动更新切回上一版、升级切换的那几秒都靠这一条。
STEPS = [
    # 第 1 步：按查询补索引（守护进程每秒选单、刷卡、取发件箱队头，按单查汇报和事件）
    ("CREATE INDEX IF NOT EXISTS ix_inputs_ticket_status ON inputs(ticket_id, status)",
     "CREATE INDEX IF NOT EXISTS ix_reports_ticket ON reports(ticket_id)",
     "CREATE INDEX IF NOT EXISTS ix_outbox_status_ticket ON outbox(status, ticket_id)",
     "CREATE INDEX IF NOT EXISTS ix_outbox_report ON outbox(report_id)",
     "CREATE INDEX IF NOT EXISTS ix_outbox_ticket ON outbox(ticket_id)",
     "CREATE INDEX IF NOT EXISTS ix_events_ticket_kind ON events(ticket_id, kind)",
     "CREATE INDEX IF NOT EXISTS ix_events_kind ON events(kind)"),
    # 第 2 步：直出（openspec direct-gen）。同一条消息只直出一次由 direct.accept 在写事务里查（规则不许 UNIQUE）
    ("CREATE TABLE IF NOT EXISTS direct_jobs(id INTEGER PRIMARY KEY AUTOINCREMENT, message_id TEXT NOT NULL,"
     " chat_id TEXT NOT NULL, kind TEXT NOT NULL, model TEXT NOT NULL, params_json TEXT NOT NULL, prompt TEXT NOT NULL,"
     " idem TEXT, task_id TEXT, status TEXT NOT NULL, error TEXT, created_at REAL NOT NULL, finished_at REAL)",
     "CREATE INDEX IF NOT EXISTS ix_direct_jobs_message ON direct_jobs(message_id)",
     "CREATE INDEX IF NOT EXISTS ix_direct_jobs_status ON direct_jobs(kind, status)"),
]

# 「这份库至少要第几步的代码」，迁移时写进 kv['db.min_compatible']。钉死为 0：任何版本都能用这份库。
# 抬高它等于宣布旧代码打不开新库，试用期切回之后服务就起不来——要抬先另开 change 做迁移前备份和切回时恢复。
MIN_COMPATIBLE = 0


class SchemaTooNew(RuntimeError):
    """库明确声明本版代码太旧、不能用（kv['db.min_compatible'] 大于本版的步数）。"""


def latest() -> int:
    """本版代码认得的结构版本（STEPS 的步数）。"""
    return len(STEPS)


def schema_version(con: sqlite3.Connection) -> int:
    return con.execute("PRAGMA user_version").fetchone()[0]


_FORBIDDEN = re.compile(r"\b(DROP|RENAME|UNIQUE|CHECK|REFERENCES|TRIGGER|VIEW|UPDATE|DELETE|INSERT|REPLACE|"
                        r"STRICT|GENERATED)\b", re.I)
_STEP_INDEX = re.compile(r"CREATE INDEX IF NOT EXISTS \w+ ON \w+ ?\( ?\w+( ?, ?\w+)* ?\)", re.I)
_STEP_TABLE = re.compile(r"CREATE TABLE IF NOT EXISTS \w+ ?\(.*\)", re.I)
_STEP_COLUMN = re.compile(r"ALTER TABLE [\"`]?(\w+)[\"`]? ADD COLUMN \w+(.*)", re.I)
_SQL_COMMENT = re.compile(r"/\*.*?(\*/|$)|--[^\n]*", re.S)

# 代码里写 INSERT … VALUES(?,?) 不带列名的表（单测从 ticketd/ 源码找出来对上）：给它们加列后，
# 还没升级的旧代码一插入就报「has N columns but M values」，所以这些表不能 ADD COLUMN。要加列先把所有
# INSERT 改成带列名、发一版，等旧版不会再被切回后才能从这里拿掉。
POSITIONAL_INSERT_TABLES = frozenset({
    "auth_backfill", "bindings", "doc_failures", "doc_shares", "doc_targets", "drive_links", "grants",
    "kv", "locks", "net_grants", "published",
})


def check_step(sql: str) -> Optional[str]:
    """一条迁移语句合不合规：合规返回 None，否则返回原因。只允许三种只加不改的语句——
    CREATE INDEX IF NOT EXISTS（普通列，不带 UNIQUE / WHERE / 表达式）、CREATE TABLE IF NOT EXISTS、
    ALTER TABLE … ADD COLUMN（可空，或 NOT NULL 带 DEFAULT，不是生成列；表不在 POSITIONAL_INSERT_TABLES 里）。
    先去掉注释再查：`NOT/**/NULL` 这类写法 SQLite 照样认，不能绕过。"""
    s = " ".join(_SQL_COMMENT.sub(" ", sql).split())
    if ";" in s:
        return "一条只能放一个语句"
    m = _FORBIDDEN.search(s)
    if m:
        return "不能用 %s：旧代码原本合法的读写会受影响" % m.group(1).upper()
    if _STEP_INDEX.fullmatch(s) or _STEP_TABLE.fullmatch(s):
        return None
    m = _STEP_COLUMN.fullmatch(s)
    if m:
        if m.group(1).lower() in POSITIONAL_INSERT_TABLES:
            return "%s 表的 INSERT 不带列名：加列后旧代码写不进去" % m.group(1)
        decl = m.group(2)
        if re.search(r"\bAS ?\(", decl, re.I):
            return "不能加生成列"
        if re.search(r"\bNOT NULL\b", decl, re.I) and not re.search(r"\bDEFAULT\b", decl, re.I):
            return "NOT NULL 的新列要带 DEFAULT：旧代码的 INSERT 不写这一列"
        return None
    return "只允许 CREATE INDEX IF NOT EXISTS、CREATE TABLE IF NOT EXISTS、ALTER TABLE … ADD COLUMN"


def _min_compatible(con: sqlite3.Connection) -> int:
    row = con.execute("SELECT value FROM kv WHERE key='db.min_compatible'").fetchone()
    try:
        return int(row[0]) if row else 0
    except ValueError:
        return 0


def _check_newer(con: sqlite3.Connection, top: int) -> None:
    """库比代码新（回滚后，或升级切换时新的 ticket 命令先迁了库）：照常运行，不动版本号；
    只有库明确声明需要更新的代码时才拒绝。"""
    need = _min_compatible(con)
    if need > top:
        raise SchemaTooNew("这份库至少要结构版本 %d 的代码，本版是 %d：升级 Larkyard 后再试" % (need, top))


def _upgrade(con: sqlite3.Connection) -> None:
    steps = STEPS
    top = len(steps)
    v = schema_version(con)
    if v == top:
        return  # 已是最新：不拿写锁
    if v > top:
        _check_newer(con, top)
        return
    with tx(con):
        v = schema_version(con)  # 拿到写锁后重读：别的进程可能刚迁完
        if v > top:
            _check_newer(con, top)
        elif v < top:
            for step in steps[v:]:
                for sql in step:
                    con.execute(sql)  # 不用 executescript：它会先 COMMIT，步骤就不在这个事务里了
            con.execute("PRAGMA user_version=%d" % top)
            con.execute("INSERT OR REPLACE INTO kv(key, value) VALUES('db.min_compatible', ?)", (str(MIN_COMPATIBLE),))


def version_line(con: sqlite3.Connection) -> str:
    """ticket doctor 末尾的一行（不进 doctor_checks：控制台心跳读那里的检查项 id）。"""
    v, top = schema_version(con), latest()
    line = "数据库：结构版本 %d（本版 %d）" % (v, top)
    if v > top:
        line += "：库是更新的版本迁过的（回滚后的状态），照常运行"
    return line


def connect(path: Optional[Path] = None) -> sqlite3.Connection:
    p = path or config.db_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(str(p), timeout=10, isolation_level=None)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA journal_mode=WAL")
    con.execute("PRAGMA busy_timeout=10000")
    con.executescript(SCHEMA)
    _migrate(con)
    try:
        _upgrade(con)
    except BaseException:
        con.close()
        raise
    return con


@contextmanager
def tx(con: sqlite3.Connection):
    con.execute("BEGIN IMMEDIATE")
    try:
        yield con
    except BaseException:
        con.execute("ROLLBACK")
        raise
    con.execute("COMMIT")


def now() -> float:
    return time.time()


SQLITE_BUSY, SQLITE_LOCKED = 5, 6
# sqlite3_errmsg 对 BUSY/LOCKED 及其扩展码给出的文字（Python 3.11 之前异常上没有错误码，只能认文字）
_BUSY_TEXT = ("database is locked", "database table is locked", "database schema is locked", "database is busy",
              "cannot commit transaction - sql statements in progress")


def is_busy(e: BaseException) -> bool:
    """是不是「库被别的写者占着」这类等一等就会好的错误（SQLITE_BUSY / SQLITE_LOCKED）。
    磁盘 I/O 错误、只读库、缺表缺列、库文件损坏等都不算：那是故障，不能当锁等待无限重试。"""
    if not isinstance(e, sqlite3.OperationalError):
        return False
    code = getattr(e, "sqlite_errorcode", None)  # Python 3.11+：扩展错误码，低 8 位是主错误码
    if isinstance(code, int):
        return code & 0xFF in (SQLITE_BUSY, SQLITE_LOCKED)
    msg = str(e).lower()
    return any(t in msg for t in _BUSY_TEXT)
