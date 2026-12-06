"""定期清理旧数据（openspec add-db-migrations D6 / D7，平台路线图 P1-4）。

一行能删：早于「现在 − 保留天数」，而且（属于某张单时）早于这张单当前一轮的开始。在这个前提下：
发件箱只删已发出 / 放弃的，且不是当前状态卡；汇报只删 progress，且不是这张单最新的一条、没被还要用的发件箱行引用；
事件每张单每种留最新一条，故障起止（outage_start / outage_end）和故障等待中的单不删；inputs 不删。
"""
from __future__ import annotations

import contextlib
import io
import os
import sqlite3
import time
from unittest import mock

from helpers import TicketdTestCase

DAY = 86400.0
NOW = 2_000_000_000.0
OLD = NOW - 100 * DAY      # 超过默认保留期（90 天）
RECENT = NOW - 5 * DAY


class PruneRulesTest(TicketdTestCase):
    def setUp(self):
        super().setUp()
        from ticketd import prune
        self.prune = prune
        os.environ.pop("TICKETD_RETENTION_DAYS", None)

    # ---------- 造数据 ----------

    def ticket(self, tid, started_at=OLD + DAY, card_message_id=None, outage_since=None):
        self.con.execute(
            "INSERT INTO tickets(id, slug, title, chat_id, origin_message_id, request_text, ack_text, workdir,"
            " session_id, state, started_at, created_at, updated_at, card_message_id, outage_since)"
            " VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (tid, "s", "t", "oc_1", "om_%s" % tid, "r", "a", "/tmp/w", "sid", "idle", started_at, OLD - DAY, OLD,
             card_message_id, outage_since))

    def report(self, tid, status, at):
        return self.con.execute("INSERT INTO reports(ticket_id, status, summary, created_at) VALUES(?,?,?,?)",
                                (tid, status, "%s@%d" % (status, at), at)).lastrowid

    def out(self, tid, status, at, sent=None, report_id=None):
        return self.con.execute("INSERT INTO outbox(ticket_id, reply_to, text, status, sent_message_id, report_id,"
                                " created_at) VALUES(?,?,?,?,?,?,?)",
                                (tid, "om_1", "x", status, sent, report_id, at)).lastrowid

    def event(self, tid, kind, at):
        return self.con.execute("INSERT INTO events(ticket_id, kind, created_at) VALUES(?,?,?)",
                                (tid, kind, at)).lastrowid

    def inp(self, tid, at):
        return self.con.execute("INSERT INTO inputs(ticket_id, kind, text, status, created_at) VALUES(?,?,?,?,?)",
                                (tid, "followup", "原话", "delivered", at)).lastrowid

    def ids(self, table):
        return {r[0] for r in self.con.execute("SELECT id FROM %s" % table)}

    def run_prune(self, days=None):
        return self.prune.prune(self.con, now=NOW, days=90 if days is None else days)

    # ---------- 规则 ----------

    def test_old_round_progress_and_sent_outbox_go_current_round_stays(self):
        """一张三个月没动的单：上一轮的过程数据删掉，本轮（95 天前开始）的全留，终态汇报、原话都留。"""
        self.ticket("T1", started_at=NOW - 95 * DAY)
        p1 = self.report("T1", "progress", OLD)
        f1 = self.report("T1", "ready", OLD + 10)
        o1 = self.out("T1", "sent", OLD + 11, sent="om_r1", report_id=f1)
        o0 = self.out("T1", "dead", OLD + 12)
        i1 = self.inp("T1", OLD)
        p2 = self.report("T1", "progress", NOW - 94 * DAY)
        f2 = self.report("T1", "ready", NOW - 94 * DAY + 5)
        o2 = self.out("T1", "sent", NOW - 94 * DAY + 6, sent="om_r2", report_id=f2)
        self.run_prune()
        self.assertEqual(self.ids("reports"), {f1, p2, f2})
        self.assertNotIn(p1, self.ids("reports"))
        self.assertEqual(self.ids("outbox"), {o2})
        self.assertNotIn(o0, self.ids("outbox"))
        self.assertNotIn(o1, self.ids("outbox"))
        self.assertEqual(self.ids("inputs"), {i1})

    def test_rows_newer_than_retention_stay_even_before_round_start(self):
        self.ticket("T1", started_at=RECENT + DAY)
        p = self.report("T1", "progress", RECENT)
        o = self.out("T1", "sent", RECENT, sent="om_x")
        e = self.event("T1", "round", RECENT)
        self.event("T1", "round", RECENT + 2 * DAY)
        self.run_prune()
        self.assertIn(p, self.ids("reports"))
        self.assertIn(o, self.ids("outbox"))
        self.assertIn(e, self.ids("events"))

    def test_never_started_ticket_keeps_everything(self):
        self.ticket("T1", started_at=None)
        p = self.report("T1", "progress", OLD)
        self.report("T1", "progress", OLD + 1)
        o = self.out("T1", "sent", OLD, sent="om_x")
        e = self.event("T1", "created", OLD)
        self.event("T1", "created", OLD + 1)
        self.run_prune()
        self.assertIn(p, self.ids("reports"))
        self.assertIn(o, self.ids("outbox"))
        self.assertIn(e, self.ids("events"))

    def test_pending_outbox_is_never_deleted(self):
        self.ticket("T1", started_at=NOW - DAY)
        o = self.out("T1", "pending", NOW - 120 * DAY)
        self.run_prune()
        self.assertIn(o, self.ids("outbox"))

    def test_outbox_row_of_current_status_card_stays(self):
        """card._delivered_card 靠这一行重画已发出的结果卡。"""
        self.ticket("T1", started_at=NOW - DAY, card_message_id="om_card")
        o = self.out("T1", "sent", OLD, sent="om_card")
        self.run_prune()
        self.assertIn(o, self.ids("outbox"))

    def test_latest_report_of_each_ticket_stays(self):
        """ticket show / ls 和调度器选单都看「最近一条汇报」，哪怕它是很久以前的 progress。"""
        self.ticket("T1", started_at=NOW - DAY)
        p1 = self.report("T1", "progress", OLD)
        p2 = self.report("T1", "progress", OLD + 1)
        self.run_prune()
        self.assertEqual(self.ids("reports"), {p2})
        self.assertNotIn(p1, self.ids("reports"))

    def test_progress_referenced_by_pending_outbox_stays(self):
        self.ticket("T1", started_at=NOW - DAY)
        p = self.report("T1", "progress", OLD)
        self.report("T1", "progress", OLD + 1)
        self.out("T1", "pending", OLD, report_id=p)
        self.run_prune()
        self.assertIn(p, self.ids("reports"))

    def test_progress_referenced_by_current_card_row_stays(self):
        self.ticket("T1", started_at=NOW - DAY, card_message_id="om_card")
        p = self.report("T1", "progress", OLD)
        self.report("T1", "progress", OLD + 1)
        self.out("T1", "sent", OLD, sent="om_card", report_id=p)
        self.run_prune()
        self.assertIn(p, self.ids("reports"))

    def test_final_reports_are_never_deleted(self):
        self.ticket("T1", started_at=NOW - DAY)
        finals = {self.report("T1", s, OLD + i) for i, s in enumerate(("ready", "blocked", "failed", "dropped", "waiting"))}
        self.report("T1", "progress", NOW - DAY)
        self.run_prune()
        self.assertTrue(finals <= self.ids("reports"))

    def test_events_keep_latest_of_each_ticket_and_kind(self):
        """按种类取最近一条的读法（成本提示、更新去重、控制台心跳）和控制台的游标（全表最大 id）都不受影响。"""
        self.ticket("T1", started_at=NOW - DAY)
        c1 = self.event("T1", "compact_failed", OLD)
        c2 = self.event("T1", "compact", OLD + 1)
        r1 = self.event("T1", "round", OLD + 2)
        r2 = self.event("T1", "round", OLD + 3)
        self.run_prune()
        self.assertEqual(self.ids("events"), {c1, c2, r2})
        self.assertNotIn(r1, self.ids("events"))

    def test_global_max_event_stays(self):
        self.ticket("T1", started_at=NOW - DAY)
        self.event("T1", "round", OLD)
        last = self.event("T1", "round", OLD + 1)
        self.run_prune()
        self.assertEqual(max(self.ids("events")), last)

    def test_outage_events_are_never_deleted(self):
        """故障起止按事件算（用户追问会清掉 tickets.outage_since），删掉起点会算错持续时间。"""
        self.ticket("T1", started_at=NOW - DAY)
        keep = {self.event("T1", "outage_start", OLD), self.event("T1", "outage_end", OLD + 1),
                self.event("T1", "outage_start", OLD + 2), self.event("T1", "outage_end", OLD + 3)}
        self.run_prune()
        self.assertTrue(keep <= self.ids("events"))

    def test_ticket_in_outage_wait_keeps_events(self):
        self.ticket("T1", started_at=NOW - DAY, outage_since=OLD)
        e = self.event("T1", "api_error", OLD)
        self.event("T1", "api_error", OLD + 1)
        self.run_prune()
        self.assertIn(e, self.ids("events"))

    def test_system_rows_only_look_at_age(self):
        """不属于任何工单的行（_ticketd：更新、控制台、周报事件，系统推送）只看天数。"""
        sys_tid = "_ticketd"
        u1 = self.event(sys_tid, "update", OLD)
        u2 = self.event(sys_tid, "update", OLD + 1)
        u3 = self.event(sys_tid, "update", RECENT)
        o1 = self.out(sys_tid, "sent", OLD, sent="om_s")
        self.run_prune()
        self.assertEqual({u2, u3} & self.ids("events"), {u3})
        self.assertNotIn(u1, self.ids("events"))
        self.assertNotIn(o1, self.ids("outbox"))

    def test_inputs_are_never_deleted(self):
        self.ticket("T1", started_at=NOW - DAY)
        keep = {self.inp("T1", OLD), self.inp("T1", OLD + 1), self.inp("_ticketd", OLD)}
        self.run_prune()
        self.assertEqual(self.ids("inputs"), keep)

    def test_zero_days_deletes_nothing(self):
        self.ticket("T1", started_at=NOW - DAY)
        self.report("T1", "progress", OLD)
        self.report("T1", "progress", OLD + 1)
        before = self.ids("reports")
        self.run_prune(days=0)
        self.assertEqual(self.ids("reports"), before)

    def test_batches_are_capped_per_run(self):
        self.ticket("T1", started_at=NOW - DAY)
        for i in range(12):
            self.report("T1", "progress", OLD + i)
        with mock.patch.object(self.prune, "BATCH", 2), mock.patch.object(self.prune, "MAX_BATCHES", 3):
            n = self.run_prune()
            self.assertEqual(n["reports"], 6)
            self.assertEqual(len(self.ids("reports")), 6)
            self.run_prune()
        self.assertEqual(len(self.ids("reports")), 1)  # 剩下的下一次接着删，最新一条留着


class RetentionConfigTest(TicketdTestCase):
    def days(self, value):
        from ticketd import config
        if value is None:
            os.environ.pop("TICKETD_RETENTION_DAYS", None)
        else:
            os.environ["TICKETD_RETENTION_DAYS"] = value
        return config.retention_days()

    def test_values(self):
        self.assertEqual(self.days(None), 90)
        self.assertEqual(self.days("0"), 0)
        self.assertEqual(self.days("10"), 30)   # 下限 30：大于卡片能编辑的 14 天和各处 7 天的窗口
        self.assertEqual(self.days("30"), 30)
        self.assertEqual(self.days("365"), 365)
        self.assertEqual(self.days("abc"), 90)
        self.assertEqual(self.days("-5"), 90)
        self.assertEqual(self.days(""), 90)


class PrunerScheduleTest(TicketdTestCase):
    """守护进程里的定期任务：启动满 10 分钟后第一次，之后距上次成功满 24 小时再跑；库忙或出错一小时后再试。"""

    def setUp(self):
        super().setUp()
        from ticketd import metrics, prune
        self.prune, self.metrics = prune, metrics
        os.environ.pop("TICKETD_RETENTION_DAYS", None)
        self.calls = []
        real = prune.prune

        def spy(con, now=None, days=None):
            self.calls.append(now)
            return real(con, now=now, days=days)
        p = mock.patch.object(prune, "prune", spy)
        p.start()
        self.addCleanup(p.stop)

    def test_waits_ten_minutes_after_start_then_daily(self):
        p = self.prune.Pruner(started_at=NOW)
        p.tick(self.con, now=NOW + 60)
        self.assertEqual(self.calls, [])
        p.tick(self.con, now=NOW + 601)
        self.assertEqual(self.calls, [NOW + 601])
        self.assertEqual(float(self.metrics.kv_get(self.con, "prune.last_at")), NOW + 601)
        p.tick(self.con, now=NOW + 601 + 23 * 3600)
        self.assertEqual(len(self.calls), 1)
        p.tick(self.con, now=NOW + 601 + 24 * 3600 + 1)
        self.assertEqual(len(self.calls), 2)

    def test_last_run_survives_restart(self):
        self.metrics.kv_set(self.con, "prune.last_at", str(NOW))
        p = self.prune.Pruner(started_at=NOW + 3600)
        p.tick(self.con, now=NOW + 3600 + 601)
        self.assertEqual(self.calls, [])  # 重启后不因为「启动满 10 分钟」就再跑一次

    def test_off_means_never(self):
        os.environ["TICKETD_RETENTION_DAYS"] = "0"
        p = self.prune.Pruner(started_at=NOW)
        p.tick(self.con, now=NOW + 3 * DAY)
        self.assertEqual(self.calls, [])

    def test_busy_database_gives_up_quickly_and_retries_in_an_hour(self):
        from ticketd import config
        self.con.execute("INSERT INTO tickets(id, slug, title, chat_id, origin_message_id, request_text, ack_text,"
                         " workdir, session_id, state, started_at, created_at, updated_at)"
                         " VALUES('T1','s','t','oc_1','om_1','r','a','/tmp','sid','idle',?,?,?)", (NOW, OLD, OLD))
        for i in range(3):
            self.con.execute("INSERT INTO reports(ticket_id, status, summary, created_at) VALUES('T1','progress','p',?)",
                             (OLD + i,))
        holder = sqlite3.connect(str(config.db_path()), isolation_level=None)
        holder.execute("BEGIN IMMEDIATE")
        try:
            p = self.prune.Pruner(started_at=NOW)
            t0 = time.monotonic()
            p.tick(self.con, now=NOW + 601)  # 不抛、不长时间卡住主循环
            self.assertLess(time.monotonic() - t0, 3.0)
        finally:
            holder.execute("ROLLBACK")
        self.assertEqual(self.con.execute("SELECT COUNT(*) FROM reports").fetchone()[0], 3)
        self.assertIsNone(self.metrics.kv_get(self.con, "prune.last_at"))
        self.assertEqual(self.con.execute("PRAGMA busy_timeout").fetchone()[0], 10000)  # 主循环的等锁时间还原了
        p.tick(self.con, now=NOW + 601 + 1800)
        self.assertEqual(len(self.calls), 1)
        p.tick(self.con, now=NOW + 601 + 3601)
        self.assertEqual(len(self.calls), 2)
        self.assertEqual(self.con.execute("SELECT COUNT(*) FROM reports").fetchone()[0], 1)

    def test_other_errors_are_raised_but_not_retried_every_second(self):
        def boom(con, now=None, days=None):
            self.calls.append(now)
            raise sqlite3.DatabaseError("database disk image is malformed")
        p = self.prune.Pruner(started_at=NOW)
        with mock.patch.object(self.prune, "prune", boom):
            with self.assertRaises(sqlite3.DatabaseError):
                p.tick(self.con, now=NOW + 601)
            p.tick(self.con, now=NOW + 602)
        self.assertEqual(len(self.calls), 1)

    def test_cli_never_prunes(self):
        from ticketd import cli
        self.con.execute("INSERT INTO events(ticket_id, kind, created_at) VALUES('_ticketd','update',?)", (OLD,))
        self.con.execute("INSERT INTO events(ticket_id, kind, created_at) VALUES('_ticketd','update',?)", (OLD + 1,))
        with contextlib.redirect_stdout(io.StringIO()):
            cli.main(["ls"])
        self.assertEqual(self.con.execute("SELECT COUNT(*) FROM events").fetchone()[0], 2)
        self.assertEqual(self.calls, [])

    def test_daemon_loop_runs_pruner(self):
        from ticketd import daemon
        import inspect
        src = inspect.getsource(daemon.main)
        self.assertIn("prune.Pruner(", src)
        self.assertRegex(src, r'_guarded\(throttle, "prune"')


class ReadHistoryRegressionTest(TicketdTestCase):
    """清理前后，读历史的功能输出相同：ticket show / ls、最近 7 天统计、昨天的匿名统计、控制台问题上报。"""

    def test_outputs_unchanged(self):
        from ticketd import cli, console, core, metrics, outbox, prune, telemetry
        from ticketd.scheduler import Scheduler
        os.environ.pop("TICKETD_RETENTION_DAYS", None)
        sched = Scheduler(self.con)
        try:
            tid = self.new_ticket(request="做个测试 [[fake:progress]]")
            self.wait(lambda: core.get(self.con, tid)["state"] == "idle" and tid not in sched.running, sched)
            outbox.flush(self.con)
            # 把第一轮整体挪到 100 天前
            shift = 100 * DAY
            for table in ("inputs", "reports", "outbox", "events", "rounds"):
                self.con.execute("UPDATE %s SET created_at=created_at-?" % table if table != "rounds"
                                 else "UPDATE rounds SET started_at=started_at-?, ended_at=ended_at-?",
                                 (shift,) if table != "rounds" else (shift, shift))
            self.con.execute("UPDATE tickets SET created_at=created_at-?, started_at=started_at-?, updated_at=updated_at-?",
                             (shift, shift, shift))
            old_progress = {r[0] for r in self.con.execute("SELECT id FROM reports WHERE status='progress'")}
            core.send_followup(self.con, tid, "om_2", "再来一次 [[fake:progress]]")
            self.wait(lambda: core.get(self.con, tid)["state"] == "idle" and tid not in sched.running
                      and self.con.execute("SELECT COUNT(*) FROM reports WHERE status='ready'").fetchone()[0] == 2,
                      sched)
            outbox.flush(self.con)
        finally:
            sched.shutdown()
        metrics.kv_set(self.con, console.CURSOR_KEY, '{"event": 0, "round": 0}')

        def snapshot():
            out = {}
            for args in (["show", tid], ["ls"]):
                buf = io.StringIO()
                with contextlib.redirect_stdout(buf):
                    cli.main(args)
                out[" ".join(args)] = buf.getvalue()
            out["stats"] = metrics.stats(self.con, 7)
            day = time.strftime("%Y-%m-%d", time.localtime(time.time() - DAY))
            out["telemetry"] = telemetry.build(self.con, day, "iid")
            out["problems"] = console._problems_part(self.con)[0]
            return out

        before = snapshot()
        n = prune.prune(self.con, days=90)
        self.assertGreater(sum(n.values()), 0)  # 真删了东西：上一轮的 progress 汇报
        self.assertFalse(old_progress & {r[0] for r in self.con.execute("SELECT id FROM reports")})
        after = snapshot()
        for k in before:
            self.assertEqual(before[k], after[k], k)


class StatsRetentionNoteTest(TicketdTestCase):
    def stats(self, *args):
        from ticketd import cli
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            cli.main(["stats"] + list(args))
        return buf.getvalue()

    def test_note_when_days_exceed_retention(self):
        os.environ.pop("TICKETD_RETENTION_DAYS", None)
        self.assertIn("只保留最近 90 天", self.stats("--days", "120"))
        self.assertNotIn("只保留最近", self.stats("--days", "7"))
        os.environ["TICKETD_RETENTION_DAYS"] = "0"
        self.assertNotIn("只保留最近", self.stats("--days", "120"))
