"""运营指标：成本落库、紧急事件私信、ticket stats、每周概况。"""
from __future__ import annotations

import json
import os
import time
from pathlib import Path

from helpers import TicketdTestCase


class CostTest(TicketdTestCase):
    def setUp(self):
        super().setUp()
        from ticketd import core
        from ticketd.scheduler import Scheduler
        self.core = core
        self.sched = Scheduler(self.con)

    def tearDown(self):
        self.sched.shutdown()
        super().tearDown()

    def idle(self, tid):
        self.wait(lambda: self.core.get(self.con, tid)["state"] == "idle" and tid not in self.sched.running, self.sched)

    def rounds(self, tid):
        return [(round(r["cost_usd"], 2), r["outcome"]) for r in
                self.con.execute("SELECT * FROM rounds WHERE ticket_id=? ORDER BY id", (tid,))]

    def test_session_cumulative_cost_becomes_round_cost(self):
        os.environ["FAKE_COST"] = "1.5"
        tid = self.new_ticket()
        self.idle(tid)
        os.environ["FAKE_COST"] = "4.0"  # 同一会话的累计值
        self.core.send_followup(self.con, tid, "om_2", "再改 [[fake:ready]]")
        self.wait(lambda: len(self.rounds(tid)) == 2, self.sched)
        self.idle(tid)
        t = self.core.get(self.con, tid)
        self.assertEqual(self.rounds(tid), [(1.5, "ready"), (2.5, "ready")])
        self.assertAlmostEqual(t["cost_usd"], 4.0)
        self.assertAlmostEqual(t["session_cost"], 4.0)
        # 换新会话：累计值从头算
        self.core.restart(self.con, tid)
        self.assertEqual(self.core.get(self.con, tid)["session_cost"], 0)
        os.environ["FAKE_COST"] = "0.7"
        self.wait(lambda: len(self.rounds(tid)) == 3, self.sched)
        self.idle(tid)
        self.assertEqual(self.rounds(tid)[-1], (0.7, "ready"))
        self.assertAlmostEqual(self.core.get(self.con, tid)["cost_usd"], 4.7)
        # 实时记账和从原始 stream 重算的一致（跨了续做和换会话）
        from ticketd import metrics
        self.assertEqual(metrics.reconcile_costs(self.con), (1, []))
        self.con.execute("UPDATE tickets SET cost_usd=9 WHERE id=?", (tid,))  # 人为记错
        checked, bad = metrics.reconcile_costs(self.con)
        self.assertEqual(bad[0][0], tid)

    def test_failed_round_recorded(self):
        tid = self.new_ticket(request="[[fake:noreport]]")
        self.wait(lambda: len(self.rounds(tid)) == 1, self.sched)
        self.assertEqual(self.rounds(tid)[0][1], "failed")


class NotifyTest(TicketdTestCase):
    def setUp(self):
        super().setUp()
        from ticketd import core, metrics, outbox
        self.core, self.metrics, self.outbox = core, metrics, outbox

    def owner_rows(self):
        return self.con.execute("SELECT * FROM outbox WHERE ticket_id=?", (self.metrics.SYSTEM_TICKET,)).fetchall()

    def test_dead_result_pushes_owner_once_per_hour(self):
        tid = self.new_ticket()
        self.con.execute("UPDATE tickets SET card_wanted=0 WHERE id=?", (tid,))  # 不等状态卡，结果直接发
        self.core.add_report(self.con, tid, "ready", "好了")
        fail = self.tmp / "fail"
        fail.write_text("10")  # 重试满 24 小时、最后的文字兜底也失败：这一行彻底没送达
        os.environ["FAKE_LARK_FAIL_FILE"] = str(fail)
        self.con.execute("UPDATE outbox SET created_at=?", (time.time() - 25 * 3600,))
        self.outbox.flush(self.con)
        os.environ.pop("FAKE_LARK_FAIL_FILE")
        self.assertEqual(self.con.execute("SELECT status FROM outbox WHERE ticket_id=?", (tid,)).fetchone()[0], "dead")
        rows = self.owner_rows()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["reply_to"], self.metrics.OWNER)  # 收件人由守护进程发送时解析
        self.assertIn("结果没送达", rows[0]["text"])
        self.assertIn("ticket show %s" % tid, rows[0]["text"])
        # 私信这条用 --user-id 发出去
        self.outbox.flush(self.con)
        self.assertEqual(self.owner_rows()[0]["status"], "sent")
        self.assertEqual(self.owner_rows()[0]["reply_to"], "ou_owner")  # 发送时按本进程的配置解析成主用户
        sent = [json.loads(x) for x in (self.tmp / "lark.log").read_text(encoding="utf-8").splitlines()]
        self.assertTrue(any("--user-id" in a and "ou_owner" in a for a in sent))
        # 一小时内同一类只推一次，其余只落库
        self.metrics.notify(self.con, tid, "delivery_dead", "又一条")
        self.assertEqual(len(self.owner_rows()), 1)
        self.assertEqual(self.con.execute("SELECT COUNT(*) FROM events WHERE kind='delivery_dead'").fetchone()[0], 2)

    def test_no_owner_no_push(self):
        os.environ["TICKETD_OWNER"] = ""
        self.metrics.notify(self.con, "T0001", "media_stuck", "卡了")
        self.assertEqual(self.owner_rows(), [])


class StatsTest(TicketdTestCase):
    def setUp(self):
        super().setUp()
        from ticketd import core, metrics
        self.core, self.metrics = core, metrics

    def test_stats_summarizes_week(self):
        now = time.time()
        a = self.new_ticket(title="生图提示词")
        b = self.new_ticket(message="om_2", title="推送")
        ins = "INSERT INTO rounds(ticket_id, started_at, ended_at, cost_usd, outcome) VALUES(?,?,?,?,?)"
        self.con.execute(ins, (a, now - 100, now - 50, 6.0, "ready"))
        self.con.execute(ins, (a, now - 40, now - 30, 7.5, "blocked"))
        self.con.execute(ins, (b, now - 20, now - 10, 0.5, "failed"))
        self.con.execute(ins, (b, now - 20 * 86400, now - 20 * 86400, 99.0, "ready"))  # 窗口外
        self.con.execute("UPDATE tickets SET session_cost=40 WHERE id=?", (a,))
        self.core.add_report(self.con, a, "blocked", "要推送", run={"path": "push.sh", "script": "git push\n"})
        self.core.add_report(self.con, b, "failed", "模型接口余额不足")
        self.core.send_followup(self.con, a, "om_9", "可以")
        self.metrics.record(self.con, a, "stall_flag")
        text = self.metrics.stats(self.con, 7, now)
        self.assertIn("新开 2 张，跑了 3 轮，worker 成本约 $14", text)
        self.assertIn("最花钱：%s「生图提示词」$14" % a, text)
        self.assertIn("会话已很长", text)
        self.assertIn("申请沙箱外执行 1 次", text)
        self.assertIn("失败 1 次", text)
        self.assertIn("疑似卡住 1", text)
        self.assertIn("你的回复：中位 0 分钟", text)

    def test_context_and_executor_lines(self):  # 审查 C、D
        now = time.time()
        a = self.new_ticket(title="长单")
        b = self.new_ticket(message="om_2", title="codex 单", executor="codex")
        ins = ("INSERT INTO rounds(ticket_id, started_at, ended_at, cost_usd, outcome, ctx_tokens)"
               " VALUES(?,?,?,?,?,?)")
        for row in ((a, now - 50, now - 49, 6.0, "ready", 900000), (a, now - 40, now - 39, 2.0, "compact", 0),
                    (a, now - 30, now - 29, 0.1, "ready", 30000), (b, now - 20, now - 19, 0.0, "ready", 0)):
            self.con.execute(ins, row)
        text = self.metrics.stats(self.con, 7, now)
        self.assertIn("上下文：每轮平均 46 万 token（最大 %s 90 万）" % a, text)
        self.assertIn("自动压缩 1 次（失败 0 次，花 $2.00），压缩前一轮平均 90 万 → 压缩后一轮平均 3 万 token", text)
        self.assertIn("按执行器：Claude 3 轮 $8.10，Codex 1 轮 $0.00（不报成本、不自动压缩）", text)

    def test_stats_project_line(self):
        from ticketd import projects
        now = time.time()
        self.assertNotIn("项目档案", self.metrics.stats(self.con, 7, now))  # 没有项目不显示
        projects.create("控制台", ["控制台"], [])
        projects.create("官网", ["官网"], [])
        a = self.new_ticket()
        for _ in range(3):
            self.metrics.record(self.con, a, "project_merge", "控制台 ready")
        self.metrics.record(self.con, a, "project_sections_missing", "控制台")
        text = self.metrics.stats(self.con, 7, now)
        self.assertIn("项目档案：2 个项目；本期合并 3 次，1 次缺小节", text)
        self.assertNotIn("档案该整理了", text)
        path = projects.archive_path("官网")
        lines = ["- D%d 决定%d（T0001 2026-11-29）" % (i, i) for i in range(1, 42)]
        path.write_text(path.read_text(encoding="utf-8").replace(
            "## 已定的决定\n", "## 已定的决定\n" + "\n".join(lines) + "\n", 1), encoding="utf-8")
        text = self.metrics.stats(self.con, 7, now)
        self.assertIn("档案该整理了：官网（有效决定 41 条）", text)

    def test_stats_code_cost_line(self):
        now = time.time()
        self.assertNotIn("写代码单", self.metrics.stats(self.con, 7, now))
        for i, c in enumerate((1.0, 3.0)):
            tid = self.new_ticket(message="om_c%d" % i)
            self.con.execute("UPDATE tickets SET cat='code', cost_usd=? WHERE id=?", (c, tid))
        other = self.new_ticket(message="om_d")
        self.con.execute("UPDATE tickets SET cat='doc', cost_usd=9 WHERE id=?", (other,))
        self.assertIn("写代码单：2 张，平均每张 $2.00", self.metrics.stats(self.con, 7, now))

    def test_backfill_from_stream(self):
        tid = self.new_ticket()
        wd = Path(self.core.get(self.con, tid)["workdir"])
        wd.mkdir(parents=True, exist_ok=True)
        evs = [{"type": "result", "total_cost_usd": c} for c in (1.0, 3.0, 0.5, 2.0)]  # 0.5 = 换了会话
        (wd / ".stream.jsonl").write_text("\n".join(json.dumps(e) for e in evs) + "\n")
        self.assertEqual(self.metrics.backfill_costs(self.con), 1)
        self.assertAlmostEqual(self.core.get(self.con, tid)["cost_usd"], 5.0)
        self.assertEqual(self.metrics.backfill_costs(self.con), 0)  # 可重复执行
        text = self.metrics.stats(self.con, 7, time.time())
        self.assertIn("跑了 4 轮，worker 成本约 $5.00（其中 4 轮是从老工单补算的", text)


class StreamCostTest(TicketdTestCase):
    def costs(self, evs):
        p = self.tmp / "s.jsonl"
        p.write_text("\n".join(json.dumps(e) for e in evs) + "\n")
        from ticketd import metrics
        return metrics.stream_costs(p)

    def test_new_session_bigger_than_old_is_not_undercounted(self):  # 外部评测：旧会话 $2、新会话首轮 $5
        rows, last = self.costs([
            {"type": "system", "subtype": "init", "session_id": "s1"},
            {"type": "result", "session_id": "s1", "total_cost_usd": 2.0},
            {"type": "system", "subtype": "init", "session_id": "s2"},
            {"type": "result", "session_id": "s2", "total_cost_usd": 5.0}])
        self.assertAlmostEqual(sum(rows), 7.0)
        self.assertEqual(last, 5.0)

    def test_session_from_init_when_result_has_none_and_legacy_fallback(self):
        rows, _ = self.costs([
            {"type": "system", "subtype": "init", "session_id": "s1"}, {"type": "result", "total_cost_usd": 2.0},
            {"type": "system", "subtype": "init", "session_id": "s1"}, {"type": "result", "total_cost_usd": 3.0},
            {"type": "system", "subtype": "init", "session_id": "s2"}, {"type": "result", "total_cost_usd": 5.0}])
        self.assertEqual([round(x, 2) for x in rows], [2.0, 1.0, 5.0])
        rows, _ = self.costs([{"type": "result", "total_cost_usd": c} for c in (1.0, 3.0, 0.5)])  # 老记录没有 session_id
        self.assertEqual([round(x, 2) for x in rows], [1.0, 2.0, 0.5])


class DigestTest(TicketdTestCase):
    def setUp(self):
        super().setUp()
        from ticketd import metrics
        self.metrics = metrics

    def sent(self):
        return self.con.execute("SELECT COUNT(*) FROM outbox WHERE ticket_id=?",
                                (self.metrics.SYSTEM_TICKET,)).fetchone()[0]

    def test_sends_once_per_slot_and_not_on_first_run(self):
        os.environ["TICKETD_DIGEST"] = "mon 10:00"
        monday = time.mktime((2026, 11, 9, 10, 30, 0, 0, 0, -1))  # 周一 10:30
        self.assertFalse(self.metrics.maybe_digest(self.con, monday))  # 第一次运行只记下时刻
        self.assertTrue(self.metrics.maybe_digest(self.con, monday + 7 * 86400))
        self.assertFalse(self.metrics.maybe_digest(self.con, monday + 7 * 86400 + 60))
        self.assertEqual(self.sent(), 1)
        self.assertIn("运行概况", self.con.execute("SELECT text FROM outbox").fetchone()[0])

    def test_disabled(self):
        os.environ["TICKETD_DIGEST"] = ""
        self.assertFalse(self.metrics.maybe_digest(self.con, time.time()))
        self.assertEqual(self.sent(), 0)


class CostHintTest(TicketdTestCase):
    def setUp(self):
        super().setUp()
        from ticketd import core
        self.core = core
        os.environ["TICKETD_COMPACT_TOKENS"] = "0"  # 提示只在关掉自动压缩时出现

    def last(self):
        return self.con.execute("SELECT text, card_json FROM outbox ORDER BY id DESC LIMIT 1").fetchone()

    def test_hint_hidden_when_auto_compaction_on(self):
        os.environ["TICKETD_COMPACT_TOKENS"] = "150000"
        tid = self.new_ticket()
        self.con.execute("UPDATE tickets SET session_cost=88 WHERE id=?", (tid,))
        self.core.add_report(self.con, tid, "ready", "好了")
        self.assertNotIn("会话已累计", self.last()["card_json"])

    def test_long_session_gets_hint_on_result(self):
        tid = self.new_ticket()
        self.con.execute("UPDATE tickets SET session_cost=88 WHERE id=?", (tid,))
        self.core.add_report(self.con, tid, "ready", "好了")
        row = self.last()
        self.assertIn("会话已累计约 $88", row["card_json"])
        self.assertIn("换新会话重来 %s" % tid, row["card_json"])
        self.assertIn("会话已累计约 $88", row["text"])
        card = json.loads(row["card_json"])
        self.assertIn("引用此卡可追问", json.dumps(card["body"]["elements"][-1], ensure_ascii=False))  # 页脚仍在最后

    def test_short_session_or_dropped_no_hint(self):
        tid = self.new_ticket()
        self.con.execute("UPDATE tickets SET session_cost=5 WHERE id=?", (tid,))
        self.core.add_report(self.con, tid, "ready", "好了")
        self.assertNotIn("会话已累计", self.last()["card_json"])
        self.con.execute("UPDATE tickets SET session_cost=88 WHERE id=?", (tid,))
        self.core.add_report(self.con, tid, "dropped", "不属于本单", ask="另一个目标")
        self.assertNotIn("会话已累计", self.last()["card_json"] or "")


class OwnerConfigTest(TicketdTestCase):
    """2026-11-09 实例：config.env 里的 TICKETD_OWNER 是旧应用的 open_id，Claude Code 环境变量里是对的；
    派单正常，守护进程的周报私信报 open_id cross app，静默重试了 51 次。"""

    def doctor(self):
        import contextlib
        import io
        from ticketd import cli
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            cli.main(["doctor"])
        return buf.getvalue()

    def test_doctor_flags_env_and_file_mismatch(self):
        from ticketd import config
        config.home().mkdir(parents=True, exist_ok=True)
        config.config_file().write_text("TICKETD_OWNER=ou_old_app\n", encoding="utf-8")
        os.environ["TICKETD_OWNER"] = "ou_owner"
        out = self.doctor()
        self.assertIn("❌ TICKETD_OWNER：当前环境和 config.env 不一致", out)
        config.config_file().write_text("TICKETD_OWNER=ou_owner\n", encoding="utf-8")
        self.assertNotIn("TICKETD_OWNER：当前环境和 config.env 不一致", self.doctor())

    def test_doctor_flags_missing_owner_in_file(self):
        out = self.doctor()  # 测试环境里 TICKETD_OWNER 只在环境变量里
        self.assertIn("只在当前环境里有", out)
        self.assertIn("config.env 里没有有效的 TICKETD_OWNER", out)

    def test_cross_app_dm_fails_fast_with_hint(self):
        from ticketd import metrics, outbox
        metrics.send_owner(self.con, "周报")
        fail = self.tmp / "fail"
        fail.write_text("5")
        os.environ.update({"FAKE_LARK_FAIL_FILE": str(fail), "FAKE_LARK_FAIL_JSON": json.dumps(
            {"type": "api", "code": 99992361, "message": "open_id cross app"})})
        outbox.flush(self.con)
        row = self.con.execute("SELECT status, attempts FROM outbox").fetchone()
        self.assertEqual((row["status"], row["attempts"]), ("dead", 1))  # 不再静默重试一整天
        alerts = (self.tmp / "home" / "logs" / "alerts.log").read_text(encoding="utf-8")
        self.assertIn("私信主用户失败", alerts)
        self.assertIn("ticket doctor", alerts)
        self.assertEqual(self.con.execute("SELECT COUNT(*) FROM outbox").fetchone()[0], 1)  # 不嵌套通知


class DaemonViewOwnerTest(TicketdTestCase):
    """收件人在发送时按发送进程（守护进程）的配置解析，不用放进发件箱那一刻的配置。"""

    def test_owner_resolved_at_send_time(self):
        from ticketd import metrics, outbox
        rid = metrics.send_owner(self.con, "测试")
        os.environ["TICKETD_OWNER"] = "ou_daemon_view"  # 发送时的配置和放进来时不同
        outbox.flush(self.con)
        row = self.con.execute("SELECT status, reply_to FROM outbox WHERE id=?", (rid,)).fetchone()
        self.assertEqual((row["status"], row["reply_to"]), ("sent", "ou_daemon_view"))

    def test_no_owner_at_send_time_dies_with_hint(self):
        from ticketd import metrics, outbox
        rid = metrics.send_owner(self.con, "测试")
        os.environ["TICKETD_OWNER"] = ""
        outbox.flush(self.con)
        self.assertEqual(self.con.execute("SELECT status FROM outbox WHERE id=?", (rid,)).fetchone()[0], "dead")
        self.assertIn("ticket doctor", (self.tmp / "home" / "logs" / "alerts.log").read_text(encoding="utf-8"))


class WorkspaceDriftTest(TicketdTestCase):
    def test_drift_detected_and_cleared(self):
        from ticketd import cli, config
        ws = self.tmp / "ws"
        ws.mkdir()
        os.environ["TICKETD_WORKSPACE"] = str(ws)
        want = (config.REPO / "workspace" / "CLAUDE.md.tmpl").read_text(encoding="utf-8").replace(
            "@LARKYARD@", str(config.REPO))
        (ws / "CLAUDE.md").write_text(want.replace("ticket stats", "ticket ls"), encoding="utf-8")  # 落后的旧版
        self.assertTrue(cli._workspace_drift()[0].startswith("❌ 主会话约定"))
        (ws / "CLAUDE.md").write_text(want, encoding="utf-8")
        self.assertEqual(cli._workspace_drift(), ["✅ 主会话约定和本仓库的模板一致"])


class SetupWorkspaceTest(TicketdTestCase):
    def test_local_file_has_no_example_rules(self):
        import subprocess
        from helpers import REPO
        ws = self.tmp / "ws"
        ws.mkdir()
        p = subprocess.run(["/bin/sh", str(REPO / "scripts" / "setup-workspace.sh"), str(ws)],
                           capture_output=True, text=True)
        self.assertEqual(p.returncode, 0, p.stderr)
        local = (ws / "CLAUDE.local.md").read_text(encoding="utf-8")
        self.assertNotIn("（例）", local)  # 示例句不进个人覆盖，免得主会话当真
        self.assertIn("CLAUDE.local.example.md", local)
        self.assertIn(str(REPO) + "/bin/ticket", (ws / "CLAUDE.md").read_text(encoding="utf-8"))


class BridgeCostTest(TicketdTestCase):
    def setUp(self):
        super().setUp()
        from ticketd import metrics
        self.metrics = metrics
        home = Path(os.environ["LARK_CHANNEL_HOME"])
        logs = home / "profiles" / "p1" / "logs"
        logs.mkdir(parents=True)
        (home / "config.json").write_text(json.dumps({"activeProfile": "p1"}))
        day = time.strftime("%Y%m%d")
        evs = [{"phase": "intake", "event": "enter", "chatId": "oc_a", "chatType": "p2p"},
               {"phase": "agent", "event": "usage", "chatId": "oc_a", "costUsd": 3.0},
               {"phase": "agent", "event": "usage", "chatId": "oc_a", "costUsd": 35.0},
               {"phase": "intake", "event": "enter", "chatId": "oc_b", "chatType": "group"},
               {"phase": "agent", "event": "usage", "chatId": "oc_b", "costUsd": 0.5}]
        (logs / ("bridge-%s.jsonl" % day)).write_text("\n".join(json.dumps(e) for e in evs) + "\nnot json\n")

    def test_latest_cost_per_chat(self):
        got = self.metrics.bridge_costs(time.time() - 86400)
        self.assertEqual(got, [("私聊", 35.0), ("群聊 1", 0.5)])

    def test_stats_suggests_new_over_threshold(self):
        text = self.metrics.stats(self.con, 7)
        self.assertIn("主会话当前累计：私聊 $35，群聊 1 $0.50", text)
        self.assertIn("发 /new", text)
        os.environ["TICKETD_COST_HINT_USD"] = "100"
        self.assertNotIn("/new", self.metrics.stats(self.con, 7))

    def test_missing_bridge_logs_is_fine(self):
        os.environ["LARK_CHANNEL_HOME"] = str(self.tmp / "nope")
        self.assertEqual(self.metrics.bridge_costs(0), [])
        self.assertNotIn("主会话", self.metrics.stats(self.con, 7))


class FastPathStatsTest(TicketdTestCase):
    """工单快速通道（spec §13.x）的效果：bridge 日志里 intake 阶段的 larkyard-fast-path（交给 ticketd）和 queued（进主会话）。"""

    def setUp(self):
        super().setUp()
        from ticketd import metrics
        self.metrics = metrics
        home = Path(os.environ["LARK_CHANNEL_HOME"])
        self.logs = home / "profiles" / "p1" / "logs"
        self.logs.mkdir(parents=True)
        (home / "config.json").write_text(json.dumps({"activeProfile": "p1"}))

    def _write(self, when, evs):
        p = self.logs / ("bridge-%s.jsonl" % time.strftime("%Y%m%d", time.localtime(when)))
        ts = time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(when)) + ".123" + time.strftime("%z", time.localtime(when))
        ts = ts[:-2] + ":" + ts[-2:]  # bridge 写的是 +08:00
        with p.open("a", encoding="utf-8") as f:
            for e in evs:
                f.write(json.dumps(dict({"ts": ts, "phase": "intake"}, **e)) + "\n")

    def test_counts_fast_path_and_main_session(self):
        now = time.time()
        self._write(now - 3600, [
            {"event": "enter", "msgId": "om_1"}, {"event": "larkyard-fast-path", "msgId": "om_1"},
            {"event": "enter", "msgId": "om_2"}, {"event": "queued", "msgId": "om_2"},
            {"event": "enter", "msgId": "om_3"}, {"event": "queued", "msgId": "om_3"},
            {"event": "queued", "msgId": "om_3"},  # 同一条消息重复记录只算一次
            {"event": "enter", "msgId": "om_4"}, {"event": "command", "msgId": "om_4"},  # 斜杠命令两边都不算
        ])
        with (self.logs / ("bridge-%s.jsonl" % time.strftime("%Y%m%d", time.localtime(now - 3600)))).open("a") as f:
            f.write("not json\n")
        self.assertEqual(self.metrics.fast_path_counts(now - 86400), (1, 2))
        self.assertIn("快速通道：1 条直接交给 ticketd，主会话收到 2 条（快速通道占 33%）",
                      self.metrics.stats(self.con, 7))

    def test_window_filters_by_timestamp(self):
        now = time.time()
        self._write(now - 10 * 86400, [{"event": "larkyard-fast-path", "msgId": "om_old"}])
        self._write(now - 3600, [{"event": "larkyard-fast-path", "msgId": "om_new"}])
        self.assertEqual(self.metrics.fast_path_counts(now - 7 * 86400), (1, 0))
        # 同一个日志文件里，早于窗口起点的按 ts 排除
        self._write(now - 60, [{"event": "queued", "msgId": "om_late"}])
        self.assertEqual(self.metrics.fast_path_counts(now - 1800), (0, 1))

    def test_no_messages_or_no_logs_skips_line(self):
        self.assertEqual(self.metrics.fast_path_counts(0), (0, 0))
        self.assertNotIn("快速通道", self.metrics.stats(self.con, 7))
        os.environ["LARK_CHANNEL_HOME"] = str(self.tmp / "nope")
        self.assertEqual(self.metrics.fast_path_counts(0), (0, 0))
        self.assertNotIn("快速通道", self.metrics.stats(self.con, 7))


class CompactTest(TicketdTestCase):
    """上一轮上下文到阈值：下一轮开始前先压缩会话（2026-11-09 实测 T0005 91 万 → 2.4 万 token）。"""

    def setUp(self):
        super().setUp()
        from ticketd import core
        from ticketd.scheduler import Scheduler
        self.core = core
        self.sched = Scheduler(self.con)
        os.environ["TICKETD_COMPACT_TOKENS"] = "150000"

    def tearDown(self):
        self.sched.shutdown()
        super().tearDown()

    def argv_log(self, tid):
        p = Path(self.core.get(self.con, tid)["workdir"]) / ".fake_argv.jsonl"
        return [json.loads(x) for x in p.read_text(encoding="utf-8").splitlines()]

    def idle(self, tid):
        return self.core.get(self.con, tid)["state"] == "idle" and tid not in self.sched.running

    def outcomes(self, tid):
        return [r["outcome"] for r in self.con.execute("SELECT outcome FROM rounds WHERE ticket_id=? ORDER BY id", (tid,))]

    def test_big_context_compacts_before_next_round(self):
        os.environ["FAKE_CTX"] = "200000"
        tid = self.new_ticket()
        self.wait(lambda: self.idle(tid), self.sched)
        t = self.core.get(self.con, tid)
        self.assertEqual(t["ctx_tokens"], 200110)
        self.assertEqual(self.con.execute("SELECT ctx_tokens FROM rounds WHERE ticket_id=?", (tid,)).fetchone()[0], 200110)
        os.environ["FAKE_CTX"] = "30000"
        self.core.send_followup(self.con, tid, "om_2", "再改一下 [[fake:ready]]")
        self.wait(lambda: len(self.outcomes(tid)) == 3 and self.idle(tid), self.sched)
        calls = self.argv_log(tid)
        compact = calls[1]["argv"]
        self.assertTrue(compact[-1].startswith("/compact "))
        self.assertIn("不能再做", compact[-1])  # 带着保留要求
        self.assertEqual(compact[compact.index("--resume") + 1], t["session_id"])
        self.assertEqual(compact[compact.index("--model") + 1], "sonnet")
        self.assertEqual(calls[1]["card"], "")  # 压缩轮不投递任何输入
        self.assertIn("再改一下", calls[2]["card"])  # 追问在压缩之后照常投递
        self.assertEqual(self.outcomes(tid), ["ready", "compact", "ready"])
        self.assertEqual(self.core.get(self.con, tid)["ctx_tokens"], 30110)
        self.assertEqual(self.con.execute("SELECT COUNT(*) FROM events WHERE kind='compact'").fetchone()[0], 1)

    def test_small_context_or_off_or_codex_does_not_compact(self):
        os.environ["FAKE_CTX"] = "50000"
        tid = self.new_ticket()
        self.wait(lambda: self.idle(tid), self.sched)
        self.core.send_followup(self.con, tid, "om_2", "再改一下 [[fake:ready]]")
        self.wait(lambda: len(self.outcomes(tid)) == 2 and self.idle(tid), self.sched)
        self.assertNotIn("compact", self.outcomes(tid))
        self.con.execute("UPDATE tickets SET ctx_tokens=900000 WHERE id=?", (tid,))
        os.environ["TICKETD_COMPACT_TOKENS"] = "0"
        self.core.send_followup(self.con, tid, "om_3", "又改 [[fake:ready]]")
        self.wait(lambda: len(self.outcomes(tid)) == 3 and self.idle(tid), self.sched)
        self.assertNotIn("compact", self.outcomes(tid))
        from ticketd.scheduler import Scheduler
        t = dict(self.core.get(self.con, tid))
        t.update(executor="codex", ctx_tokens=900000)
        os.environ["TICKETD_COMPACT_TOKENS"] = "150000"
        self.assertFalse(Scheduler(self.con)._needs_compact(t))

    def test_transient_compaction_failure_retries_compaction_not_the_round(self):  # 审查 A
        os.environ["FAKE_CTX"] = "200000"
        tid = self.new_ticket()
        self.wait(lambda: self.idle(tid), self.sched)
        os.environ.update({"FAKE_COMPACT_FAIL": "API Error: 529 overloaded", "FAKE_COMPACT_FAIL_ONCE": "1"})
        os.environ["FAKE_CTX"] = "30000"
        self.core.send_followup(self.con, tid, "om_2", "再改一下 [[fake:ready]]")
        self.wait(lambda: len(self.outcomes(tid)) == 4 and self.idle(tid), self.sched)
        self.assertEqual(self.outcomes(tid), ["ready", "compact_failed", "compact", "ready"])  # 压缩成功前不续做
        calls = self.argv_log(tid)
        self.assertTrue(calls[1]["argv"][-1].startswith("/compact") and calls[2]["argv"][-1].startswith("/compact"))
        self.assertNotIn("上一轮因网络", calls[3]["card"])  # 压缩轮的重试不往真正的输入里塞「上一轮中断」
        self.assertIn("再改一下", calls[3]["card"])

    def test_balance_during_compaction_stops_until_user_continues(self):  # T0173：账户级故障不再每 15 分钟空跑
        os.environ["FAKE_CTX"] = "200000"
        tid = self.new_ticket()
        self.wait(lambda: self.idle(tid), self.sched)
        os.environ["FAKE_COMPACT_FAIL"] = "Failed to authenticate. API Error: 403 insufficient balance"
        self.core.send_followup(self.con, tid, "om_2", "再改一下 [[fake:ready]]")
        self.wait(lambda: self.core.last_report(self.con, tid)["status"] == "waiting" and self.idle(tid), self.sched)
        t = self.core.get(self.con, tid)
        self.assertEqual(t["ctx_tokens"], 200110)  # 保留：用户回复「继续」后先压缩，再续做
        self.assertEqual(t["auto_halted"], 1)      # 不再自动调度
        self.assertEqual(t["retry_at"], 0)          # 不排下一次重试
        self.assertIsNone(t["outage_since"])
        self.assertEqual(self.outcomes(tid), ["ready", "compact_failed"])
        rep = self.core.last_report(self.con, tid)
        self.assertIn("余额不足", rep["summary"])
        self.assertIn("继续", rep["ask"])
        n = len(self.argv_log(tid))
        for _ in range(5):
            self.sched.tick()
        self.assertEqual(len(self.argv_log(tid)), n)  # 不再一拍接一拍地重试压缩
        self.assertEqual(self.con.execute("SELECT COUNT(*) FROM inputs WHERE ticket_id=? AND status='pending'",
                                          (tid,)).fetchone()[0], 1)  # 追问还没投递
        # 用户充值后回复「继续」：先压缩，再把原追问和「继续」一起投递
        del os.environ["FAKE_COMPACT_FAIL"]
        os.environ["FAKE_CTX"] = "30000"
        self.core.send_followup(self.con, tid, "om_3", "继续")
        self.wait(lambda: self.outcomes(tid)[-1] == "ready" and len(self.outcomes(tid)) > 2 and self.idle(tid),
                  self.sched)
        calls = self.argv_log(tid)
        self.assertTrue(calls[-2]["argv"][-1].startswith("/compact"))
        self.assertIn("再改一下", calls[-1]["card"])
        self.assertIn("继续", calls[-1]["card"])

    def test_auth_failure_during_compaction_stops_too(self):
        """认证失败和余额不足一样：重试不会好，不进故障等待。"""
        os.environ["FAKE_CTX"] = "200000"
        tid = self.new_ticket()
        self.wait(lambda: self.idle(tid), self.sched)
        os.environ["FAKE_COMPACT_FAIL"] = "Failed to authenticate. API Error: 401 invalid api key"
        self.core.send_followup(self.con, tid, "om_2", "再改一下 [[fake:ready]]")
        self.wait(lambda: self.core.get(self.con, tid)["auto_halted"] == 1 and self.idle(tid), self.sched)
        t = self.core.get(self.con, tid)
        self.assertEqual(t["retry_at"], 0)
        self.assertIn("认证失败", self.core.last_report(self.con, tid)["summary"])

    def test_network_compaction_failure_still_retries(self):  # 临时故障维持原行为：会自己好，不拿大上下文硬续做
        os.environ.update({"TICKETD_OUTAGE_RETRY_HOURS": "1", "TICKETD_OUTAGE_RETRY_EVERY": "3600"})
        os.environ["FAKE_CTX"] = "200000"
        tid = self.new_ticket()
        self.wait(lambda: self.idle(tid), self.sched)
        os.environ["FAKE_COMPACT_FAIL"] = "API Error: 529 overloaded"
        self.core.send_followup(self.con, tid, "om_2", "再改一下 [[fake:ready]]")
        self.wait(lambda: self.core.get(self.con, tid)["outage_since"] is not None and self.idle(tid), self.sched)
        self.con.execute("UPDATE tickets SET retry_at=0, outage_since=? WHERE id=?", (time.time() - 7200, tid))
        self.wait(lambda: self.core.get(self.con, tid)["state"] == "failed" and tid not in self.sched.running,
                  self.sched)
        n = len(self.argv_log(tid))
        for _ in range(5):
            self.sched.tick()
        self.assertEqual(len(self.argv_log(tid)), n)  # 到时限后不再重试
        t = self.core.get(self.con, tid)
        self.assertEqual(t["auto_halted"], 1)
        self.assertEqual(t["ctx_tokens"], 200110)

    def test_hold_during_compaction_keeps_context_and_compacts_after_release(self):  # 外部评测 P2
        os.environ["FAKE_CTX"] = "200000"
        tid = self.new_ticket()
        self.wait(lambda: self.idle(tid), self.sched)
        os.environ["FAKE_COMPACT_SLEEP"] = "30"
        self.core.send_followup(self.con, tid, "om_2", "再改一下 [[fake:ready]]")
        self.wait(lambda: tid in self.sched.running and self.sched.running[tid].compact, self.sched)
        self.core.hold(self.con, tid)
        self.wait(lambda: tid not in self.sched.running, self.sched)
        t = self.core.get(self.con, tid)
        self.assertEqual(t["state"], "held")
        self.assertEqual(t["ctx_tokens"], 200110)  # 原来被清成 0
        self.assertEqual(self.outcomes(tid), ["ready", "held"])  # 不算压缩失败
        self.assertEqual(self.con.execute("SELECT COUNT(*) FROM events WHERE kind='compact_failed'").fetchone()[0], 0)
        del os.environ["FAKE_COMPACT_SLEEP"]
        os.environ["FAKE_CTX"] = "30000"
        self.core.release(self.con, tid)
        self.wait(lambda: len(self.outcomes(tid)) == 4 and self.idle(tid), self.sched)
        calls = self.argv_log(tid)
        # 被暂停杀掉的那次压缩可能来不及写 argv；放开后重新判断，先压缩成功，再投递追问
        self.assertEqual(self.outcomes(tid), ["ready", "held", "compact", "ready"])
        self.assertTrue(calls[-2]["argv"][-1].startswith("/compact"))
        self.assertIn("再改一下", calls[-1]["card"])
        self.assertEqual(self.core.get(self.con, tid)["ctx_tokens"], 30110)

    def test_release_after_signal_before_reap_still_keeps_context(self):  # 外部复查：发信号 → 继续 → 收尾
        os.environ["FAKE_CTX"] = "200000"
        tid = self.new_ticket()
        self.wait(lambda: self.idle(tid), self.sched)
        os.environ["FAKE_COMPACT_SLEEP"] = "30"
        self.core.send_followup(self.con, tid, "om_2", "再改一下 [[fake:ready]]")
        self.wait(lambda: tid in self.sched.running and self.sched.running[tid].compact, self.sched)
        self.core.hold(self.con, tid)
        self.sched._watch(tid)  # 只发停止信号，进程还没被收尾
        r = self.sched.running[tid]
        self.assertIsNotNone(r.term_at)
        del os.environ["FAKE_COMPACT_SLEEP"]
        os.environ["FAKE_CTX"] = "30000"
        self.core.release(self.con, tid)  # 收尾前用户就点了「继续」，工单状态已经是 idle
        self.wait(lambda: len(self.outcomes(tid)) == 4 and self.idle(tid), self.sched)
        self.assertEqual(self.con.execute("SELECT COUNT(*) FROM events WHERE kind='compact_failed'").fetchone()[0], 0)
        self.assertEqual(self.outcomes(tid), ["ready", "held", "compact", "ready"])  # 原来跳过压缩直接续做
        calls = self.argv_log(tid)
        self.assertTrue(calls[-2]["argv"][-1].startswith("/compact"))
        self.assertIn("再改一下", calls[-1]["card"])
        self.assertEqual(self.core.get(self.con, tid)["ctx_tokens"], 30110)

    def test_release_after_signal_before_reap_normal_round_not_failed(self):  # 同一时序下的普通轮
        tid = self.new_ticket("[[fake:sleep]]")
        self.wait(lambda: tid in self.sched.running, self.sched)
        self.core.hold(self.con, tid)
        self.sched._watch(tid)
        self.assertIsNotNone(self.sched.running[tid].term_at)
        self.core.release(self.con, tid)
        self.wait(lambda: tid not in self.sched.running or self.sched.running[tid].term_at is None, self.sched)
        self.assertEqual(self.outcomes(tid)[0], "held")
        self.assertFalse(any(rep["status"] == "failed" for rep in self.con.execute(
            "SELECT status FROM reports WHERE ticket_id=?", (tid,))))  # 原来记成「未交汇报就退出」

    def test_failed_compaction_still_runs_the_round(self):
        os.environ["FAKE_CTX"] = "200000"
        tid = self.new_ticket()
        self.wait(lambda: self.idle(tid), self.sched)
        os.environ["FAKE_COMPACT_FAIL"] = "1"
        self.core.send_followup(self.con, tid, "om_2", "再改一下 [[fake:ready]]")
        self.wait(lambda: len(self.outcomes(tid)) == 3 and self.idle(tid), self.sched)
        self.assertEqual(self.outcomes(tid), ["ready", "compact_failed", "ready"])
        self.assertEqual(self.core.last_report(self.con, tid)["status"], "ready")
        # 审查 B：开着自动压缩、但压缩失败了：结果卡上要说会话仍然很长
        card = self.con.execute("SELECT card_json FROM outbox ORDER BY id DESC LIMIT 1").fetchone()[0]
        self.assertIn("没能自动压缩", card)
        # 审查 C：压缩轮有自己的开始时间，不和前一轮共用
        rows = self.con.execute("SELECT started_at FROM rounds WHERE ticket_id=? ORDER BY id", (tid,)).fetchall()
        self.assertGreater(rows[1]["started_at"], rows[0]["started_at"])
        from ticketd import cli
        self.assertIn("压缩过 1 次（失败 1 次）", cli._ctx_text(self.con, self.core.get(self.con, tid)))
        self.assertEqual(self.con.execute("SELECT COUNT(*) FROM events WHERE kind='compact_failed'").fetchone()[0], 1)
