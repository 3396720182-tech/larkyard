"""库结构版本和有序迁移（openspec add-db-migrations，平台路线图 P1-4）。

「上一版代码」用 tests/fixtures/db_v0.py：引入这套框架之前的 db.py 原样副本。
"""
from __future__ import annotations

import contextlib
import importlib.util
import io
import re
import sqlite3
import threading
import time
from unittest import mock

from helpers import REPO, TicketdTestCase


def _load_v0():
    spec = importlib.util.spec_from_file_location("db_v0", REPO / "tests" / "fixtures" / "db_v0.py")
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


V0 = _load_v0()

STEP1_INDEXES = {
    ("inputs", ("ticket_id", "status")),
    ("reports", ("ticket_id",)),
    ("outbox", ("status", "ticket_id")),
    ("outbox", ("report_id",)),
    ("outbox", ("ticket_id",)),
    ("events", ("ticket_id", "kind")),
    ("events", ("kind",)),
}


def indexes(con):
    """库里显式建的索引：{(表, (列, …))}（不含主键自带的 sqlite_autoindex_*）。"""
    out = set()
    for r in con.execute("SELECT name, tbl_name FROM sqlite_master WHERE type='index' AND sql IS NOT NULL"):
        cols = tuple(c[2] for c in con.execute("PRAGMA index_info(%s)" % r[0]))
        out.add((r[1], cols))
    return out


def version(con) -> int:
    return con.execute("PRAGMA user_version").fetchone()[0]


class MigrationTest(TicketdTestCase):
    def setUp(self):
        super().setUp()
        from ticketd import db
        self.db = db
        self.path = self.tmp / "t.db"

    def test_fresh_install_gets_latest_version_and_step1_indexes(self):
        con = self.db.connect(self.path)
        self.assertEqual(version(con), self.db.latest())
        self.assertGreaterEqual(self.db.latest(), 1)
        self.assertTrue(STEP1_INDEXES <= indexes(con), STEP1_INDEXES - indexes(con))
        row = con.execute("SELECT value FROM kv WHERE key='db.min_compatible'").fetchone()
        self.assertEqual(row[0], str(self.db.MIN_COMPATIBLE))

    def test_existing_v0_database_is_upgraded_without_losing_rows(self):
        old = V0.connect(self.path)
        for sql, args in V0.WRITES:
            old.execute(sql, args)
        before = {t: old.execute("SELECT COUNT(*) FROM %s" % t).fetchone()[0]
                  for t in ("tickets", "inputs", "reports", "outbox", "events")}
        self.assertEqual(version(old), 0)
        old.close()
        con = self.db.connect(self.path)
        self.assertEqual(version(con), self.db.latest())
        self.assertTrue(STEP1_INDEXES <= indexes(con))
        for t, n in before.items():
            self.assertEqual(con.execute("SELECT COUNT(*) FROM %s" % t).fetchone()[0], n, t)

    def test_concurrent_opens_run_each_step_once(self):
        V0.connect(self.path).close()
        # 加列重复执行会报 duplicate column：两个连接都执行了这一步，就会有一个报错
        steps = self.db.STEPS + [("ALTER TABLE tickets ADD COLUMN probe_col TEXT",)]
        errors, barrier = [], threading.Barrier(4)

        def opener():
            try:
                barrier.wait()
                self.db.connect(self.path).close()
            except Exception as e:  # noqa: BLE001
                errors.append(e)

        with mock.patch.object(self.db, "STEPS", steps):
            threads = [threading.Thread(target=opener) for _ in range(4)]
            for t in threads:
                t.start()
            for t in threads:
                t.join()
            self.assertEqual(errors, [])
            self.assertEqual(version(self.db.connect(self.path)), len(steps))

    def test_failed_step_rolls_back_everything(self):
        V0.connect(self.path).close()
        bad = self.db.STEPS + [("CREATE INDEX IF NOT EXISTS probe_idx ON tickets(state)",
                                "CREATE INDEX IF NOT EXISTS broken ON no_such_table(x)")]
        with mock.patch.object(self.db, "STEPS", bad):
            with self.assertRaises(sqlite3.OperationalError):
                self.db.connect(self.path)
        con = V0.connect(self.path)
        self.assertEqual(version(con), 0)
        self.assertEqual(indexes(con), set())  # 第 1 步的索引也一起回滚了
        self.assertIsNone(con.execute("SELECT 1 FROM kv WHERE key='db.min_compatible'").fetchone())

    def test_up_to_date_open_does_not_wait_for_write_lock(self):
        self.db.connect(self.path).close()
        holder = sqlite3.connect(str(self.path), isolation_level=None)
        holder.execute("BEGIN IMMEDIATE")
        try:
            t0 = time.monotonic()
            con = self.db.connect(self.path)
            self.assertLess(time.monotonic() - t0, 2.0)
            self.assertEqual(version(con), self.db.latest())
        finally:
            holder.execute("ROLLBACK")

    def test_steps_use_execute_not_executescript(self):
        """executescript 会先 COMMIT：步骤就不在同一个事务里了。"""
        V0.connect(self.path).close()
        calls = []
        real = sqlite3.Connection.executescript

        class Spy(sqlite3.Connection):
            def executescript(self, sql):
                calls.append(sql)
                return real(self, sql)

        with mock.patch.object(sqlite3, "connect", lambda *a, **k: Spy(*a, **k)):
            self.db.connect(self.path)
        self.assertEqual(calls, [self.db.SCHEMA])  # 只有基线


class NewerDatabaseTest(TicketdTestCase):
    """库比代码新：回滚后，或者升级切换的那几秒（新的 ticket 命令先迁了库，旧守护进程还没退）。"""

    def setUp(self):
        super().setUp()
        from ticketd import db
        self.db = db
        self.path = self.tmp / "t.db"
        self.future = db.STEPS + [("ALTER TABLE tickets ADD COLUMN future_col TEXT",)]

    def test_older_code_keeps_running_on_newer_database(self):
        with mock.patch.object(self.db, "STEPS", self.future):
            self.db.connect(self.path).close()
        con = self.db.connect(self.path)  # 本版代码：比库少一步
        self.assertEqual(version(con), len(self.future))
        for sql, args in V0.WRITES[:1]:
            con.execute(sql, args)  # 不写新列也能插
        self.assertIsNone(con.execute("SELECT future_col FROM tickets").fetchone()[0])
        con.close()
        with mock.patch.object(self.db, "STEPS", self.future):  # 再升回来：不重复加列（重复会报 duplicate column）
            con = self.db.connect(self.path)
        self.assertEqual(version(con), len(self.future))

    def test_declared_incompatible_database_is_refused_untouched(self):
        con = self.db.connect(self.path)
        n = self.db.latest() + 3
        con.execute("PRAGMA user_version=%d" % n)
        con.execute("UPDATE kv SET value=? WHERE key='db.min_compatible'", (str(n),))
        con.close()
        with self.assertRaises(self.db.SchemaTooNew) as cm:
            self.db.connect(self.path)
        self.assertIn(str(n), str(cm.exception))
        raw = sqlite3.connect(str(self.path))
        self.assertEqual(version(raw), n)
        self.assertEqual(raw.execute("SELECT value FROM kv WHERE key='db.min_compatible'").fetchone()[0], str(n))

    def test_min_compatible_is_pinned_to_zero(self):
        """抬高它等于宣布「旧代码打不开新库」：试用期切回之后服务就起不来了。要抬先另开 change 做迁移前备份。"""
        self.assertEqual(self.db.MIN_COMPATIBLE, 0)


class RollbackToV0Test(TicketdTestCase):
    """切回没有这套框架的版本（今天所有已发布的版本）。"""

    def test_v0_code_reads_and_writes_migrated_database(self):
        from ticketd import db
        path = self.tmp / "t.db"
        db.connect(path).close()
        old = V0.connect(path)
        for sql, args in V0.WRITES:
            old.execute(sql, args)
        for sql, args in V0.READS:
            old.execute(sql, args).fetchall()
        self.assertEqual(old.execute("SELECT state FROM tickets WHERE id='T9001'").fetchone()[0], "idle")
        old.close()
        con = db.connect(path)
        self.assertEqual(version(con), db.latest())
        self.assertEqual(con.execute("PRAGMA integrity_check").fetchone()[0], "ok")
        plan = " ".join(r[3] for r in con.execute(
            "EXPLAIN QUERY PLAN SELECT * FROM reports WHERE ticket_id='T9001' ORDER BY id DESC LIMIT 1"))
        self.assertIn("USING INDEX", plan)
        self.assertEqual(con.execute("SELECT summary FROM reports WHERE ticket_id='T9001'").fetchone()[0], "做完了")


class StepRulesTest(TicketdTestCase):
    """STEPS 只能加不能改：旧代码照常读写新库靠的就是这一条。"""

    def setUp(self):
        super().setUp()
        from ticketd import db
        self.db = db

    def test_every_shipped_step_passes(self):
        for i, step in enumerate(self.db.STEPS, 1):
            self.assertTrue(step, "第 %d 步是空的" % i)
            for sql in step:
                self.assertIsNone(self.db.check_step(sql), "第 %d 步：%s" % (i, sql))

    def test_allowed_statements(self):
        for sql in ("CREATE INDEX IF NOT EXISTS ix_a ON tickets(state)",
                    "CREATE INDEX IF NOT EXISTS ix_b ON events(ticket_id, kind)",
                    "CREATE TABLE IF NOT EXISTS later(id INTEGER PRIMARY KEY, v TEXT NOT NULL DEFAULT '')",
                    "ALTER TABLE tickets ADD COLUMN requester TEXT",
                    "ALTER TABLE tickets ADD COLUMN n INTEGER NOT NULL DEFAULT 0"):
            self.assertIsNone(self.db.check_step(sql), sql)

    def test_destructive_statements_are_rejected(self):
        for sql in ("ALTER TABLE tickets DROP COLUMN x",
                    "ALTER TABLE tickets RENAME COLUMN a TO b",
                    "ALTER TABLE tickets RENAME TO t2",
                    "DROP TABLE kv",
                    "DROP INDEX ix_a",
                    "CREATE UNIQUE INDEX IF NOT EXISTS ix_u ON tickets(slug)",
                    "CREATE INDEX ix_no_guard ON tickets(state)",
                    "CREATE INDEX IF NOT EXISTS ix_p ON tickets(state) WHERE state='idle'",
                    "CREATE INDEX IF NOT EXISTS ix_e ON tickets(lower(slug))",
                    "ALTER TABLE tickets ADD COLUMN x TEXT NOT NULL",
                    "ALTER TABLE tickets ADD COLUMN x TEXT CHECK(x<>'')",
                    "ALTER TABLE tickets ADD COLUMN x TEXT REFERENCES kv(key)",
                    "ALTER TABLE tickets ADD COLUMN x TEXT UNIQUE",
                    "ALTER TABLE tickets ADD COLUMN x TEXT GENERATED ALWAYS AS (slug)",
                    "ALTER TABLE tickets ADD COLUMN x TEXT AS (slug)",
                    "CREATE TABLE IF NOT EXISTS s(id INTEGER) STRICT",
                    "CREATE TABLE later(id INTEGER)",
                    "CREATE TRIGGER IF NOT EXISTS tr AFTER INSERT ON tickets BEGIN SELECT 1; END",
                    "CREATE VIEW IF NOT EXISTS v AS SELECT 1",
                    "UPDATE tickets SET state='idle'",
                    "DELETE FROM events",
                    "INSERT INTO kv VALUES('a','b')",
                    "CREATE INDEX IF NOT EXISTS a ON t(x); DROP TABLE kv",
                    # 注释不能用来绕过检查
                    "ALTER TABLE tickets ADD COLUMN x TEXT NOT/**/NULL",
                    "ALTER TABLE tickets ADD COLUMN x TEXT NOT -- c\nNULL",
                    "ALTER TABLE tickets ADD COLUMN x TEXT /* DEFAULT 1 */ NOT NULL",
                    "ALTER TABLE tickets ADD COLUMN x TEXT NOT NULL -- DEFAULT 1"):
            self.assertIsNotNone(self.db.check_step(sql), sql)

    def test_comments_do_not_change_an_allowed_statement(self):
        self.assertIsNone(self.db.check_step("CREATE INDEX IF NOT EXISTS ix_a /* 选单 */ ON tickets(state) -- 每秒"))

    def test_no_add_column_on_tables_with_positional_inserts(self):
        """旧代码对这些表写 INSERT … VALUES(?,?) 不带列名：加一列后旧代码插入就报列数不对，切回上一版就坏了。"""
        for t in sorted(self.db.POSITIONAL_INSERT_TABLES):
            for decl in ("x TEXT", "x INTEGER NOT NULL DEFAULT 0"):
                sql = "ALTER TABLE %s ADD COLUMN %s" % (t, decl)
                self.assertIsNotNone(self.db.check_step(sql), sql)
        self.assertIsNotNone(self.db.check_step('ALTER TABLE "kv" ADD COLUMN x TEXT'))

    def test_positional_insert_tables_match_the_source(self):
        """名单从源码里找出来对上：以后谁在 ticketd/ 里新写了不带列名的 INSERT，这里就会报。"""
        pat = re.compile(r"INSERT(?:\s+OR\s+\w+)?\s+INTO\s+[\"`]?(\w+)[\"`]?\s*(VALUES|SELECT)\b", re.I)
        found = set()
        for p in sorted((REPO / "ticketd").rglob("*.py")):
            for m in pat.finditer(p.read_text(encoding="utf-8")):
                found.add(m.group(1).lower())
        self.assertTrue(found)
        self.assertEqual(found, set(self.db.POSITIONAL_INSERT_TABLES))


class QueryPlanTest(TicketdTestCase):
    """第 1 步的索引按查询定：这些每秒、每张单都要跑的查询不能再全表扫。
    语句取自代码里的真实查询（12-07 跑全量单测录下 ticketd/ 发出的 SQL 对过），参数用占位值。"""

    QUERIES = [
        # 调度器选单（scheduler._launch）
        ("SELECT * FROM tickets t WHERE t.state IN ('queued','idle','failed') AND t.retry_at<=1 AND t.auto_halted=0"
         " AND EXISTS(SELECT 1 FROM inputs i WHERE i.ticket_id=t.id AND i.status='pending'"
         "   AND (i.kind NOT IN ('project_brief','project_set_failed') OR COALESCE((SELECT r.status FROM reports r"
         "        WHERE r.ticket_id=t.id ORDER BY r.id DESC LIMIT 1), 'progress')='progress'))"
         " ORDER BY t.created_at"),
        # 取待投递输入（scheduler._start）、状态卡有没有待投递（card）
        "SELECT * FROM inputs WHERE ticket_id='T1' AND status='pending' ORDER BY id",
        "SELECT 1 FROM inputs WHERE ticket_id='T1' AND status='pending' LIMIT 1",
        # 回复目标（core._reply_target）
        ("SELECT source_message_id FROM inputs WHERE ticket_id='T1' AND kind IN ('assignment','followup')"
         " AND status='delivered' AND source_message_id IS NOT NULL ORDER BY id DESC LIMIT 1"),
        # 按单查最近汇报 / 最近终态汇报（core、metrics、scheduler 重启收尾）
        "SELECT * FROM reports WHERE ticket_id='T1' ORDER BY id DESC LIMIT 1",
        ("SELECT * FROM reports WHERE ticket_id='T1' AND status<>'progress' AND created_at>=1"
         " ORDER BY id DESC LIMIT 1"),
        "SELECT COALESCE(MAX(id),0) FROM reports WHERE ticket_id='T1'",
        # 发件箱取队头（outbox._heads）
        "SELECT * FROM outbox WHERE id IN (SELECT MIN(id) FROM outbox WHERE status='pending' GROUP BY ticket_id)",
        # 按汇报查推送消息（card._delivery）
        "SELECT status, sent_message_id FROM outbox WHERE report_id=1 ORDER BY id DESC LIMIT 1",
        # 回复目标撤回后改发到会话（outbox._redirect_to_chat）
        "UPDATE outbox SET reply_to='oc_1' WHERE ticket_id='T1' AND reply_to='om_1' AND status='pending'",
        # 成本提示看最近一次压缩（core._cost_hint）
        ("SELECT kind FROM events WHERE ticket_id='T1' AND kind IN ('compact','compact_failed')"
         " ORDER BY id DESC LIMIT 1"),
        # 故障起止配对（metrics.open_outage_since）
        "SELECT COALESCE(MAX(id), 0) FROM events WHERE ticket_id='T1' AND kind='outage_end'",
        "SELECT MIN(created_at) FROM events WHERE ticket_id='T1' AND kind='outage_start' AND id>1",
        # 按种类取最近事件（update、控制台心跳）
        "SELECT code, detail, created_at FROM events WHERE kind='update' ORDER BY id DESC LIMIT 1",
    ]

    def test_hot_queries_use_indexes(self):
        from ticketd import db
        con = db.connect(self.tmp / "t.db")
        for q in self.QUERIES:
            plan = [r[3] for r in con.execute("EXPLAIN QUERY PLAN " + q)]
            for step in plan:
                for t in ("inputs", "reports", "outbox", "events"):
                    self.assertNotRegex(step, r"^SCAN %s\b" % t, "%s\n%s" % (q, plan))
                self.assertNotIn("AUTOMATIC", step, "%s\n%s" % (q, plan))


class DoctorVersionLineTest(TicketdTestCase):
    def doctor(self):
        from ticketd import cli
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            cli.main(["doctor"])
        return buf.getvalue()

    def test_doctor_prints_schema_version(self):
        from ticketd import db
        out = self.doctor()
        self.assertIn("数据库：结构版本 %d（本版 %d）" % (db.latest(), db.latest()), out)
        self.assertNotIn("回滚", out.splitlines()[-1])

    def test_doctor_explains_newer_database(self):
        from ticketd import db
        con = db.connect()
        con.execute("PRAGMA user_version=%d" % (db.latest() + 1))
        con.close()
        last = self.doctor().strip().splitlines()[-1]
        self.assertIn("结构版本 %d（本版 %d）" % (db.latest() + 1, db.latest()), last)
        self.assertIn("回滚", last)

    def test_version_line_is_not_a_doctor_check(self):
        """控制台心跳读 doctor_checks 的检查项 id：新加一项等于改契约（P1-1 的范围）。"""
        from ticketd import cli, db
        ids = [k for k, _ in cli.doctor_checks(db.connect())]
        self.assertFalse(any("schema" in k or "db" == k for k in ids), ids)


class StatsEventOrderTest(TicketdTestCase):
    """12-07 拿真实库副本对出来的：加 events(kind) 索引前后，ticket stats 里同数的事件先后不一样（看查询计划）。
    现在 SQL 里写明同数按种类名排，不靠索引；这里守住输出顺序。"""

    def test_ties_sorted_by_kind(self):
        from ticketd import db, metrics
        now = db.now()
        for kind in ("stall_flag", "outage_start", "compact", "compact"):
            self.con.execute("INSERT INTO events(ticket_id, kind, created_at) VALUES('T1', ?, ?)", (kind, now - 60))
        line = [x for x in metrics.stats(self.con, 7, now).splitlines() if x.startswith("事件：")][0]
        labels = [part.rsplit(" ", 1)[0] for part in line[len("事件："):].split("，")]
        ties = [metrics.EVENT_LABELS.get(k, k) for k in sorted(("stall_flag", "outage_start"))]
        self.assertEqual(labels[0], metrics.EVENT_LABELS.get("compact", "compact"))
        self.assertEqual(labels[1:], ties)
