"""工单状态机显式化（openspec explicit-ticket-states，平台路线图 P1-7）。"""
from __future__ import annotations

import re
import sqlite3
from unittest import mock

from helpers import REPO, TicketdTestCase

from test_scheduler import SchedulerTest

# design 背景表：本 change 之前每处代码实际认的起点。改迁移表要连这里一起改（第 1 期不收紧、不放宽）
EXPECTED = {
    "start": ({"queued", "idle", "failed"}, "running"),
    "start_run": ({"idle", "failed"}, "running"),
    "finish": ({"running"}, "idle"),
    "fail": ({"running"}, "failed"),
    "user_stop": ({"queued", "running", "idle", "failed", "held"}, "stopped"),
    "user_hold": ({"queued", "running", "idle", "failed"}, "held"),
    "user_release": ({"held", "stopped"}, "idle"),
    "user_restart": ({"idle", "failed", "held", "stopped"}, "idle"),
    "recover": ({"running"}, "idle"),
}


def _code_only(text):
    """去掉注释和字符串字面量（保留行数），静态守卫只看代码。"""
    import io as _io
    import tokenize
    out = list(text)
    lines = text.splitlines(True)
    offs = [0]
    for l in lines:
        offs.append(offs[-1] + len(l))
    for tok in tokenize.generate_tokens(_io.StringIO(text).readline):
        if tok.type in (tokenize.STRING, tokenize.COMMENT):
            a = offs[tok.start[0] - 1] + tok.start[1]
            b = offs[tok.end[0] - 1] + tok.end[1]
            for i in range(a, b):
                if out[i] != "\n":
                    out[i] = " "
    return "".join(out)


def _sources():
    return {p.name: p.read_text(encoding="utf-8") for p in sorted((REPO / "ticketd").glob("*.py"))}


class TransitionTableTest(TicketdTestCase):
    def setUp(self):
        super().setUp()
        from ticketd import states
        self.states = states

    def test_table_matches_current_behaviour(self):
        got = {k: (set(v[0]), v[1]) for k, v in self.states.TRANSITIONS.items()}
        self.assertEqual(got, EXPECTED)

    def test_all_states_known(self):
        self.assertEqual(set(self.states.ALL), {"queued", "running", "idle", "failed", "held", "stopped"})
        self.assertEqual(self.states.INITIAL, "queued")
        for name, (src, dst) in self.states.TRANSITIONS.items():
            self.assertLessEqual(set(src), set(self.states.ALL), name)
            self.assertIn(dst, self.states.ALL, name)

    def test_every_transition_is_used(self):
        used = set()
        for name, text in _sources().items():
            if name == "states.py":
                continue
            used |= set(re.findall(r"states\.move\([^,]+,\s*[^,]+,\s*\"(\w+)\"", text))
        self.assertEqual(used, set(self.states.TRANSITIONS))


class MoveTest(TicketdTestCase):
    def setUp(self):
        super().setUp()
        from ticketd import core, states
        self.core, self.states = core, states
        self.tid = core.create_ticket(self.con, chat_id="oc_1", message_id="om_1", title="测试", slug="test",
                                      request_text="做个测试", ack_text="开工")

    def set_state(self, s):
        self.con.execute("UPDATE tickets SET state=?, pid=42 WHERE id=?", (s, self.tid))

    def state_events(self):
        return [(r["detail"], r["code"]) for r in self.con.execute(
            "SELECT detail, code FROM events WHERE ticket_id=? AND kind='state' ORDER BY id", (self.tid,))]

    def test_legal_move(self):
        self.set_state("running")
        self.assertTrue(self.states.move(self.con, self.tid, "fail", pid=None))
        t = self.core.get(self.con, self.tid)
        self.assertEqual(t["state"], "failed")
        self.assertIsNone(t["pid"])
        self.assertEqual(self.state_events(), [("running→failed", "fail")])

    def test_wrong_source_changes_nothing(self):
        self.set_state("stopped")
        before = dict(self.core.get(self.con, self.tid))
        self.assertFalse(self.states.move(self.con, self.tid, "finish", pid=None))
        self.assertEqual(dict(self.core.get(self.con, self.tid)), before)
        self.assertEqual(self.state_events(), [])

    def test_unknown_transition(self):
        with self.assertRaises(self.states.IllegalTransition):
            self.states.move(self.con, self.tid, "teleport")

    def test_self_loop_is_recorded(self):
        self.set_state("idle")
        self.assertTrue(self.states.move(self.con, self.tid, "user_restart"))
        self.assertEqual(self.state_events(), [("idle→idle", "user_restart")])

    def test_opens_its_own_transaction(self):
        from ticketd import db
        self.set_state("running")
        self.assertFalse(self.con.in_transaction)
        self.states.move(self.con, self.tid, "finish")
        self.assertFalse(self.con.in_transaction)
        with db.tx(self.con):  # 已在事务里：不另开（嵌套 BEGIN 会报错）
            self.states.move(self.con, self.tid, "start")
        self.assertEqual(self.core.get(self.con, self.tid)["state"], "running")

    def test_event_failure_rolls_back_state(self):
        self.set_state("running")
        self.con.execute("CREATE TRIGGER no_state_ev BEFORE INSERT ON events WHEN NEW.kind='state'"
                         " BEGIN SELECT RAISE(ABORT, 'boom'); END")
        with self.assertRaises(sqlite3.Error):
            self.states.move(self.con, self.tid, "finish")
        self.assertEqual(self.core.get(self.con, self.tid)["state"], "running")

    def test_touch_refuses_state(self):
        with self.assertRaises(ValueError):
            self.core.touch(self.con, self.tid, state="idle")
        with self.assertRaises(ValueError):
            self.core.touch_if(self.con, self.tid, ("running",), state="idle")

    def test_new_ticket_starts_in_initial_state(self):
        self.assertEqual(self.core.get(self.con, self.tid)["state"], self.states.INITIAL)


class StaticGuardTest(TicketdTestCase):
    """改状态只能走 states.move：以后有人在别处直接写 state，这里就会报。"""

    def test_no_direct_state_writes(self):
        bad = []
        for name, text in _sources().items():
            if name == "states.py":
                continue
            code = _code_only(text)
            for m in re.finditer(r"\btouch(?:_if)?\((?:[^()]|\([^()]*\))*?\bstate\s*=", code):
                bad.append("%s:%d" % (name, text.count("\n", 0, m.start()) + 1))
            for m in re.finditer(r"UPDATE\s+tickets\s+SET[^\"']*\bstate\s*=", text, re.I):
                bad.append("%s:%d" % (name, text.count("\n", 0, m.start()) + 1))
        self.assertEqual(bad, [])

    def test_insert_uses_initial_state(self):
        text = _sources()["core.py"]
        m = re.search(r"INSERT INTO tickets\(.*?VALUES\([^)]*\)\",\s*\((.*?)\)\)\n", text, re.S)
        self.assertIsNotNone(m)
        self.assertIn("states.INITIAL", m.group(1))
        self.assertNotIn('"queued"', m.group(1))


class StateTimelineTest(SchedulerTest):
    """状态变化写进 events：一轮的时间线能从事件里读出来。"""

    def timeline(self, tid):
        return [(r["detail"], r["code"]) for r in self.con.execute(
            "SELECT detail, code FROM events WHERE ticket_id=? AND kind='state' ORDER BY id", (tid,))]

    def test_ready_round(self):
        tid = self.new_ticket()
        self.wait(lambda: self.state(tid) == "idle", self.sched)
        self.assertEqual(self.timeline(tid), [("queued→running", "start"), ("running→idle", "finish")])

    def test_failed_round(self):
        tid = self.new_ticket(request="做个测试 [[fake:noreport]]")
        self.wait(lambda: self.state(tid) == "failed", self.sched)
        self.assertEqual(self.timeline(tid), [("queued→running", "start"), ("running→failed", "fail")])

    def test_stop_while_running(self):
        tid = self.new_ticket(request="做个测试 [[fake:sleep]]")
        self.wait(lambda: tid in self.sched.running, self.sched)
        self.core.stop(self.con, tid)
        self.wait(lambda: tid not in self.sched.running, self.sched)
        self.assertEqual(self.state(tid), "stopped")
        self.assertEqual(self.timeline(tid), [("queued→running", "start"), ("running→stopped", "user_stop")])

    def test_hold_then_release(self):
        tid = self.new_ticket()
        self.core.hold(self.con, tid)
        self.core.release(self.con, tid)
        self.assertEqual(self.timeline(tid), [("queued→held", "user_hold"), ("held→idle", "user_release")])

    def test_restart_is_a_self_loop(self):
        tid = self.new_ticket()
        self.wait(lambda: self.state(tid) == "idle", self.sched)
        self.core.restart(self.con, tid)
        self.assertEqual(self.timeline(tid)[-1], ("idle→idle", "user_restart"))


class RecoverRaceTest(SchedulerTest):
    """服务重启恢复时，用户在收汇报那几秒里停单：不能被改回 idle、不能再续做（12-06 复核发现）。"""

    def _running(self, tid):
        from ticketd import db
        self.con.execute("UPDATE tickets SET state='running', pid=NULL, started_at=? WHERE id=?", (db.now() - 5, tid))
        self.con.execute("UPDATE inputs SET status='delivered' WHERE ticket_id=?", (tid,))

    def _recovery_inputs(self, tid):
        return self.con.execute("SELECT COUNT(*) FROM inputs WHERE ticket_id=? AND kind='recovery'",
                                (tid,)).fetchone()[0]

    def test_stop_during_recover_is_kept(self):
        from ticketd import core, db
        tid = self.new_ticket()
        self._running(tid)
        real = core.ingest_spool

        def ingest_then_user_stops(con, ticket_id, *a, **kw):
            n = real(con, ticket_id, *a, **kw)
            other = db.connect()  # 另一个进程里的 ticket stop
            try:
                core.stop(other, ticket_id)
            finally:
                other.close()
            return n
        with mock.patch.object(core, "ingest_spool", ingest_then_user_stops):
            self.sched.recover()
        self.assertEqual(self.state(tid), "stopped")
        self.assertEqual(self._recovery_inputs(tid), 0)
        codes = [r["code"] for r in self.con.execute("SELECT code FROM events WHERE ticket_id=? AND kind='state'",
                                                     (tid,))]
        self.assertNotIn("recover", codes)

    def test_plain_recover(self):
        tid = self.new_ticket()
        self._running(tid)
        self.sched.recover()
        self.assertEqual(self.state(tid), "idle")
        self.assertEqual(self._recovery_inputs(tid), 1)
        self.assertIn(("running→idle", "recover"), [(r["detail"], r["code"]) for r in self.con.execute(
            "SELECT detail, code FROM events WHERE ticket_id=? AND kind='state'", (tid,))])


class StatsHideStateEventsTest(TicketdTestCase):
    def test_stats_and_telemetry_skip_state(self):
        from ticketd import db, metrics, telemetry
        now = db.now()
        for _ in range(3):
            self.con.execute("INSERT INTO events(ticket_id, kind, detail, code, created_at) VALUES('T1','state',"
                             "'running→idle','finish',?)", (now - 60,))
        line = [x for x in metrics.stats(self.con, 7, now).splitlines() if x.startswith("事件：")]
        self.assertFalse(line and "state" in line[0], line)
        schema_keys = set(telemetry.SCHEMA["fields"]["events"]["keys"])
        self.assertNotIn("state", schema_keys)
