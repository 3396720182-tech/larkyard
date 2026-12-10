from __future__ import annotations

import json
import os
import time

from helpers import TicketdTestCase


class _Lark:
    """记录发卡/改卡调用的假发送器。"""

    def __init__(self):
        self.created = []
        self.patched = []
        self.fail = None  # (info, permanent)

    def create(self, reply_to, card, idem):
        if self.fail:
            return (False,) + self.fail
        self.created.append((reply_to, card, idem))
        return True, "om_card_%d" % len(self.created), False

    def patch(self, mid, card):
        if self.fail:
            return (False,) + self.fail
        self.patched.append((mid, card))
        return True, "", False


class CardTest(TicketdTestCase):
    def setUp(self):
        super().setUp()
        from ticketd import card, core, outbox
        self.card, self.core, self.outbox = card, core, outbox
        self.lark = _Lark()

    def refresh(self, now=None):
        self.card.refresh(self.con, self.lark.create, self.lark.patch, now=now)

    def t(self, tid):
        return self.core.get(self.con, tid)

    def texts(self, card):
        return [e["text"]["content"] for e in card["body"]["elements"] if e.get("tag") == "div"]

    def run_state(self, tid, started):
        self.con.execute("UPDATE tickets SET state='running', started_at=? WHERE id=?", (started, tid))
        self.con.execute("UPDATE inputs SET status='delivered' WHERE ticket_id=?", (tid,))

    # ---------- 发卡 ----------
    def test_new_ticket_gets_card_replying_origin_and_bound(self):
        tid = self.new_ticket()
        self.refresh()
        reply_to, c, idem = self.lark.created[0]
        self.assertEqual(reply_to, "om_1")
        self.assertTrue(idem.startswith("ticketd-card-T0001-"))
        self.assertLessEqual(len(idem), 50)
        self.assertEqual(c["schema"], "2.0")
        self.assertTrue(c["config"]["update_multi"])
        self.assertIn("排队中", c["header"]["subtitle"]["content"])
        self.assertEqual(self.t(tid)["card_message_id"], "om_card_1")
        self.assertEqual(self.core.lookup(self.con, "om_card_1"), tid)  # 引用卡片可以追问
        self.refresh()
        self.assertEqual(len(self.lark.created), 1)
        self.assertEqual(self.lark.patched, [])  # 没有变化就不刷

    def test_untrusted_text_stays_plain(self):
        tid = self.new_ticket()
        self.refresh()
        self.run_state(tid, time.time())
        self.core.add_report(self.con, tid, "progress", "<at id=all></at> **粗**")
        self.refresh(now=time.time() + 20)
        c = self.lark.patched[-1][1]
        for e in c["body"]["elements"]:
            if e.get("tag") == "div":
                self.assertEqual(e["text"]["tag"], "plain_text")
        self.assertTrue(any("<at id=all>" in x for x in self.texts(c)))
        self.assertNotIn("markdown", json.dumps(c))

    def test_legacy_ticket_gets_no_card(self):
        tid = self.new_ticket()
        self.con.execute("UPDATE tickets SET card_wanted=0 WHERE id=?", (tid,))
        self.refresh()
        self.assertEqual(self.lark.created, [])

    def test_finished_before_card_never_gets_late_card(self):
        tid = self.new_ticket()
        self.con.execute("UPDATE tickets SET state='idle' WHERE id=?", (tid,))
        self.con.execute("UPDATE inputs SET status='delivered'")
        self.refresh()
        self.assertEqual(self.lark.created, [])
        self.assertEqual(self.t(tid)["card_wanted"], 0)

    def test_send_failure_backoff_then_permanent_gives_up(self):
        tid = self.new_ticket()
        self.lark.fail = ("boom", False)
        now = time.time()
        self.refresh(now)
        t = self.t(tid)
        self.assertEqual((t["card_attempts"], t["card_wanted"]), (1, 1))
        self.assertGreater(t["card_retry_at"], now)
        self.lark.fail = ("bad card", True)
        self.refresh(t["card_retry_at"] + 1)
        self.assertEqual(self.t(tid)["card_wanted"], 0)
        alerts = (self.tmp / "home" / "logs" / "alerts.log").read_text(encoding="utf-8")
        self.assertIn("状态卡发送失败，已放弃", alerts)

    # ---------- 和结果消息的先后 ----------
    def test_result_waits_for_card_then_overwrites_it(self):
        tid = self.new_ticket()
        self.core.add_report(self.con, tid, "ready", "好了")
        self.outbox.flush(self.con)
        self.assertFalse((self.tmp / "lark.log").exists())  # 卡片没发出去之前，结果先等着
        self.card.refresh(self.con)  # 真实发送器（fake lark）
        self.outbox.flush(self.con)
        sent = [json.loads(x) for x in (self.tmp / "lark.log").read_text(encoding="utf-8").splitlines()]
        self.assertEqual(len(sent), 2)
        self.assertIn("interactive", sent[0])  # 状态卡
        self.assertEqual(sent[1][:3], ["api", "PATCH", "/open-apis/im/v1/messages/om_fake_1"])  # 结果覆盖到状态卡上
        body = json.loads(sent[1][sent[1].index("--data") + 1])
        result = json.loads(body["content"])
        self.assertEqual(result["config"]["summary"]["content"], "✅ T0001 完成：好了")
        self.assertTrue(result["config"]["update_multi"])

    def test_result_not_held_forever_by_missing_card(self):
        tid = self.new_ticket()
        self.con.execute("UPDATE tickets SET created_at=? WHERE id=?", (time.time() - 3600, tid))
        self.core.add_report(self.con, tid, "ready", "好了")
        self.outbox.flush(self.con)
        self.assertEqual(self.con.execute("SELECT status FROM outbox").fetchone()["status"], "sent")

    # ---------- 刷新节奏 ----------
    def test_refresh_on_milestones_and_heartbeat_only(self):
        tid = self.new_ticket()
        t0 = time.time()
        self.refresh(t0)
        self.run_state(tid, t0)
        self.refresh(t0 + 1)  # 状态变了，但离上次不到最小间隔
        self.assertEqual(len(self.lark.patched), 0)
        self.refresh(t0 + 11)
        self.assertEqual(len(self.lark.patched), 1)
        self.assertIn("进行中", self.lark.patched[-1][1]["header"]["subtitle"]["content"])
        self.con.execute("UPDATE tickets SET last_action_at=?, last_step=? WHERE id=?",
                         (t0 + 30, "跑全部单测", tid))
        self.refresh(t0 + 40)  # 只有最近一步变了：等心跳
        self.assertEqual(len(self.lark.patched), 1)
        self.refresh(t0 + 11 + 150)
        self.assertEqual(len(self.lark.patched), 2)
        self.assertTrue(any(x.startswith("最近：跑全部单测 · ") for x in self.texts(self.lark.patched[-1][1])))
        self.core.add_report(self.con, tid, "progress", "对抗审查")
        self.refresh(t0 + 11 + 165)  # 阶段切换：立即刷新
        self.assertEqual(len(self.lark.patched), 3)
        c = self.lark.patched[-1][1]
        self.assertIn("● 对抗审查", self.texts(c))
        self.assertIn("对抗审查", c["config"]["summary"]["content"])

    def flush(self):
        self.outbox.flush(self.con, card_patcher=self.lark.patch)

    def pushed(self):
        """发件箱作为新消息发出的内容（fake lark 记录；覆盖状态卡走的是 self.lark.patch）。"""
        p = self.tmp / "lark.log"
        return [json.loads(x) for x in p.read_text(encoding="utf-8").splitlines()] if p.exists() else []

    def test_result_overwrites_status_card(self):
        tid = self.new_ticket()
        t0 = time.time()
        self.refresh(t0)
        self.run_state(tid, t0)
        self.core.add_report(self.con, tid, "progress", "写代码")
        self.refresh(t0 + 20)
        n = len(self.lark.patched)
        self.core.add_report(self.con, tid, "ready", "做好了", ["结果.md"])
        self.con.execute("UPDATE reports SET created_at=? WHERE status='ready'", (t0 + 30,))
        self.refresh(t0 + 45)  # 结果还在发件箱：先不刷卡，免得闪一下
        self.assertEqual(len(self.lark.patched), n)
        self.flush()
        self.assertEqual(self.pushed(), [])  # 不另发结果消息
        mid, c = self.lark.patched[-1]
        self.assertEqual(mid, "om_card_1")
        self.assertEqual(c["header"]["template"], "green")
        self.assertIn("✅ 完成", c["header"]["subtitle"]["content"])
        self.assertIn("做好了", self.texts(c))
        row = self.con.execute("SELECT * FROM outbox").fetchone()
        self.assertEqual((row["status"], row["sent_message_id"]), ("sent", "om_card_1"))
        self.assertEqual(self.con.execute("SELECT COUNT(*) FROM outbox").fetchone()[0], 1)  # 没有问题要问：不提醒
        t = self.t(tid)
        self.assertEqual((t["card_closed"], t["card_round"]), (1, t0))
        self.assertEqual(self.card.view(self.con, t, t0 + 46)["form"], "result")
        n = len(self.lark.patched)
        self.refresh(t0 + 46)  # 结果已经在卡上：之后不再改动
        self.con.execute("UPDATE tickets SET state='idle', updated_at=? WHERE id=?", (t0 + 600, tid))
        self.refresh(t0 + 700)
        self.refresh(t0 + 4000)
        self.assertEqual(len(self.lark.patched), n)

    def fold(self, tid, t0):
        """跑一轮并交 ready、结果覆盖到状态卡上。"""
        self.refresh(t0)
        self.run_state(tid, t0)
        self.core.add_report(self.con, tid, "ready", "第一版")
        self.flush()
        self.refresh(t0 + 40)
        self.assertEqual(self.t(tid)["card_closed"], 1)

    def test_second_final_in_same_round_overwrites_again_and_pings(self):
        tid = self.new_ticket()
        t0 = time.time()
        self.fold(tid, t0)
        n = len(self.lark.patched)
        self.core.add_report(self.con, tid, "blocked", "还缺一步", ask="可以吗？")
        self.flush()
        self.assertEqual(len(self.lark.patched), n + 1)
        self.assertIn("需要你决定", self.lark.patched[-1][1]["header"]["subtitle"]["content"])
        self.assertEqual(self.pushed(), [])
        self.flush()  # 需要用户回答：另推一行文字提醒（覆盖卡片不会推送提醒）
        sent = self.pushed()
        self.assertEqual(len(sent), 1)
        self.assertEqual(sent[0][:2], ["im", "+messages-reply"])
        self.assertEqual(sent[0][sent[0].index("--text") + 1],
                         "⚠️ T0001 需要你决定：可以吗？\n详情已更新在上方状态卡，引用这条回复即可")
        self.assertEqual(self.core.lookup(self.con, "om_fake_1"), tid)  # 引用提醒可以回答
        self.refresh(t0 + 60)
        self.con.execute("UPDATE tickets SET state='idle', updated_at=? WHERE id=?", (t0 + 61, tid))
        self.refresh(t0 + 100)  # 进程退出不改变卡上的结果，不再刷
        self.assertEqual(len(self.lark.patched), n + 1)

    def test_ping_rules(self):
        from ticketd import templates
        self.assertIsNone(templates.ping_message("T1", "ready", "好了", None))
        self.assertIsNone(templates.ping_message("T1", "dropped", "不属于本单", "原因"))
        self.assertIsNone(templates.ping_message("T1", "failed", "做不到", None))
        self.assertTrue(templates.ping_message("T1", "ready", "好了", "要不要顺便改 B？").startswith(
            "✅ T1 完成 · 👉 需要你：要不要顺便改 B？\n"))

    def test_blocked_without_ask_pings_with_summary(self):
        tid = self.new_ticket()
        t0 = time.time()
        self.refresh(t0)
        self.run_state(tid, t0)
        self.core.add_report(self.con, tid, "blocked", "缺 ~/x 的写权限")
        self.flush()
        self.flush()
        sent = self.pushed()
        self.assertEqual(sent[0][sent[0].index("--text") + 1].splitlines()[0], "⚠️ T0001 需要你决定：缺 ~/x 的写权限")

    # ---------- 做完提醒（T0137）：结果覆盖到卡上不推送，做完 / 做不成另推一行 ----------
    def finish(self, status, summary, ask=None, waited=600, round_secs=None):
        """用户 waited 秒前派单、跑一轮交终态汇报、结果覆盖到状态卡上，返回另推的文字（没推为 None）。
        round_secs：这一轮本身跑了多久（默认和 waited 一样，即派单后马上开跑）。"""
        self._n = getattr(self, "_n", 0) + 1
        tid = self.new_ticket(message="om_req_%d" % self._n)
        now = time.time()
        self.con.execute("UPDATE inputs SET created_at=? WHERE ticket_id=?", (now - waited, tid))
        self.refresh(now - waited)
        self.run_state(tid, now - (waited if round_secs is None else round_secs))
        before = len(self.pushed())
        self.core.add_report(self.con, tid, status, summary, ask=ask)
        self.flush()
        self.assertEqual(self.lark.patched[-1][0], self.t(tid)["card_message_id"])  # 结果覆盖在卡上
        self.flush()
        sent = self.pushed()[before:]
        self.assertLessEqual(len(sent), 1)
        self.target = sent[0][sent[0].index("--message-id") + 1] if sent else None  # 提醒回复的是哪条消息
        return sent[0][sent[0].index("--text") + 1] if sent else None

    def test_done_ping_for_ready(self):
        self.assertEqual(self.finish("ready", "海报 4 张出好了，推荐第 2 张。共用时 12 分钟"),
                         "✅ T0001 好了：海报 4 张出好了，推荐第 2 张\n点上面的卡片看结果，引用这条可追问")
        self.assertEqual(self.core.lookup(self.con, "om_fake_1"), "T0001")  # 引用提醒可以追问
        # 回复在状态卡下面（聊天往下走了也点一下就到结果），不回复用户最近那条消息
        self.assertEqual(self.target, self.t("T0001")["card_message_id"])

    def test_ask_ping_still_replies_to_users_message(self):
        # 需要你回答的提醒不变：仍回复用户最近一条消息
        self.finish("blocked", "缺权限", ask="能放开吗？")
        self.assertEqual(self.target, "om_req_1")

    def test_done_ping_failed(self):
        self.assertEqual(self.finish("failed", "对方接口一直超时。试了 3 次"),
                         "❌ T0001 没做成：对方接口一直超时\n点上面的卡片看结果，引用这条可追问")

    def test_done_ping_headline_is_short_and_has_no_code(self):
        msg = self.finish("ready", "改好了 `src/a.py` 里的登录重试逻辑，另外顺手把三个相关的单测也一起补上并全部跑通了。")
        head = msg.splitlines()[0]
        self.assertTrue(head.startswith("✅ T0001 好了："))
        self.assertNotIn("`", head)
        self.assertLessEqual(len(head) - len("✅ T0001 好了："), 40)

    def test_done_ping_text_edge_cases(self):
        from ticketd import templates
        self.assertEqual(templates.ping_message("T1", "ready", "```\nx = 1\n```", None, done=True),
                         "✅ T1 好了\n点上面的卡片看结果，引用这条可追问")  # 只有代码：不把代码当结论
        self.assertEqual(templates.ping_message("T1", "failed", "", None, done=True).splitlines()[0], "❌ T1 没做成")
        self.assertIsNone(templates.ping_message("T1", "ready", "好了", None))  # 调用方没放行：不推

    def test_no_done_ping_for_quick_rounds(self):
        # 派单后不到 2 分钟就有结果：用户多半还在看，不推
        self.assertIsNone(self.finish("ready", "好了", waited=60))
        self.assertIsNone(self.finish("failed", "做不到", waited=60))

    def test_done_ping_counts_from_users_message_not_round_start(self):
        # 排队 / 故障等待了很久、这一轮本身只跑了 30 秒：用户早就走开了，照样推
        self.assertTrue(self.finish("ready", "好了", waited=900, round_secs=30).startswith("✅ T0001 好了：好了"))

    def test_no_done_ping_for_waiting_or_dropped(self):
        self.assertIsNone(self.finish("waiting", "等对方审批"))
        self.assertIsNone(self.finish("dropped", "不属于本单", ask="另开一单更合适"))

    def test_done_ping_off_switch(self):
        os.environ["TICKETD_DONE_PING"] = "off"
        self.assertIsNone(self.finish("ready", "好了"))
        # 需要你回答的提醒不受开关影响
        self.assertTrue(self.finish("blocked", "缺权限", ask="能放开吗？").startswith("⚠️ T0002 需要你决定：能放开吗？"))

    def test_done_ping_threshold_configurable(self):
        os.environ["TICKETD_DONE_PING_AFTER"] = "0"
        self.assertIsNotNone(self.finish("ready", "好了", waited=5))

    def test_bad_threshold_falls_back_and_never_blocks_delivery(self):
        os.environ["TICKETD_DONE_PING_AFTER"] = "2m"
        self.assertIsNone(self.finish("ready", "好了", waited=60))  # 按默认 120 秒
        self.assertIsNotNone(self.finish("ready", "好了", waited=600))
        self.assertEqual(self.con.execute("SELECT COUNT(*) FROM outbox WHERE status<>'sent'").fetchone()[0], 0)

    def test_done_ping_counts_until_delivery_not_report(self):
        # 汇报时才 60 秒，但结果拖了 10 分钟才覆盖到卡上（传大视频、断网）：用户早已走开，照推
        tid = self.new_ticket(message="om_late")
        now = time.time()
        self.con.execute("UPDATE inputs SET created_at=? WHERE ticket_id=?", (now - 660, tid))
        self.refresh(now - 660)
        self.run_state(tid, now - 660)
        self.core.add_report(self.con, tid, "ready", "好了")
        self.con.execute("UPDATE reports SET created_at=? WHERE ticket_id=?", (now - 600, tid))
        self.flush()
        self.flush()
        self.assertEqual(len(self.pushed()), 1)

    def test_one_done_ping_per_user_message(self):
        # 同一轮里改口又交了一份终态：卡片再覆盖一次，但不再推第二行
        self.assertIsNotNone(self.finish("ready", "第一版"))
        n = len(self.pushed())
        self.core.add_report(self.con, "T0001", "ready", "改一下")
        self.flush()
        self.flush()
        self.assertIn("改一下", json.dumps(self.lark.patched[-1][1], ensure_ascii=False))
        self.assertEqual(len(self.pushed()), n)
        # 用户追问之后的新结果照常推（追问在前两份汇报之后）
        self.con.execute("UPDATE reports SET created_at=? WHERE ticket_id='T0001'", (time.time() - 700,))
        self.core.add_input(self.con, "T0001", "followup", "再改改", "om_follow")
        self.con.execute("UPDATE inputs SET status='delivered', created_at=? WHERE source_message_id='om_follow'",
                         (time.time() - 600,))
        self.core.add_report(self.con, "T0001", "ready", "第三版")
        self.flush()
        self.flush()
        self.assertEqual(len(self.pushed()), n + 1)

    def test_asks_still_ping_even_when_quick(self):
        self.assertTrue(self.finish("blocked", "缺权限", ask="能放开吗？", waited=10).startswith("⚠️ "))
        self.assertTrue(self.finish("ready", "好了", ask="要不要顺便改 B？", waited=10).startswith(
            "✅ T0002 完成 · 👉 需要你：要不要顺便改 B？"))

    def test_no_done_ping_when_result_sent_as_new_message(self):
        tid = self.new_ticket()
        now = time.time()
        self.con.execute("UPDATE inputs SET created_at=? WHERE ticket_id=?", (now - 600, tid))
        self.con.execute("UPDATE tickets SET card_wanted=0 WHERE id=?", (tid,))  # 没有状态卡
        self.run_state(tid, now - 600)
        self.core.add_report(self.con, tid, "ready", "好了")
        self.flush()
        self.flush()
        sent = self.pushed()
        self.assertEqual(len(sent), 1)  # 只有结果本身（新消息自带提醒）
        self.assertIn("interactive", sent[0])

    def test_patch_permanent_failure_falls_back_to_new_message(self):
        tid = self.new_ticket()
        t0 = time.time()
        self.refresh(t0)
        self.run_state(tid, t0)
        self.core.add_report(self.con, tid, "blocked", "还缺一步", ask="可以吗？")
        self.lark.fail = ("message deleted", True)
        self.flush()
        sent = self.pushed()
        self.assertEqual(len(sent), 1)
        self.assertIn("interactive", sent[0])  # 结果卡作为新消息发出（自带提醒，不再另推）
        self.flush()
        self.assertEqual(len(self.pushed()), 1)
        self.assertEqual(self.t(tid)["card_wanted"], 0)
        self.assertIn("结果覆盖状态卡失败", (self.tmp / "home" / "logs" / "alerts.log").read_text(encoding="utf-8"))

    def test_patch_transient_failure_retries_on_card(self):
        tid = self.new_ticket()
        t0 = time.time()
        self.refresh(t0)
        self.run_state(tid, t0)
        self.core.add_report(self.con, tid, "ready", "好了")
        self.lark.fail = ("timeout", False)
        self.flush()
        row = self.con.execute("SELECT * FROM outbox").fetchone()
        self.assertEqual((row["status"], row["attempts"]), ("pending", 1))
        self.assertEqual(self.pushed(), [])
        self.lark.fail = None
        self.con.execute("UPDATE outbox SET next_at=0")
        self.flush()
        self.assertEqual(self.con.execute("SELECT status FROM outbox").fetchone()["status"], "sent")
        self.assertEqual(self.pushed(), [])
        self.assertIn("✅ 完成", self.lark.patched[-1][1]["header"]["subtitle"]["content"])

    def test_trailing_progress_does_not_hide_result(self):
        tid = self.new_ticket()
        t0 = time.time()
        self.refresh(t0)
        self.run_state(tid, t0)
        self.core.add_report(self.con, tid, "ready", "好了")
        self.core.add_report(self.con, tid, "progress", "收尾")
        self.con.execute("UPDATE tickets SET state='idle' WHERE id=?", (tid,))
        self.flush()
        self.refresh(t0 + 40)
        self.assertIn("✅ 完成", self.lark.patched[-1][1]["header"]["subtitle"]["content"])
        self.assertIn("好了", self.texts(self.lark.patched[-1][1]))

    def test_recovery_round_gets_no_new_card(self):
        tid = self.new_ticket()
        t0 = time.time()
        self.fold(tid, t0)
        self.core.add_input(self.con, tid, "recovery", "服务重启")
        self.con.execute("UPDATE inputs SET status='delivered'")
        self.con.execute("UPDATE tickets SET state='running', started_at=? WHERE id=?", (t0 + 100, tid))
        self.refresh(t0 + 400)
        self.assertEqual(len(self.lark.created), 1)

    def test_round_card_failure_skips_only_that_round(self):
        tid = self.new_ticket()
        t0 = time.time()
        self.fold(tid, t0)
        self.core.send_followup(self.con, tid, "om_2", "再改")
        self.run_state(tid, t0 + 100)
        self.lark.fail = ("bad", True)
        self.refresh(t0 + 300)
        t = self.t(tid)
        self.assertEqual((t["card_wanted"], t["card_round"]), (1, t0 + 100))
        self.lark.fail = None
        self.refresh(t0 + 400)  # 这一轮不再重试
        self.assertEqual(len(self.lark.created), 1)
        self.core.send_followup(self.con, tid, "om_3", "再改")
        self.run_state(tid, t0 + 500)
        self.refresh(t0 + 700)  # 下一轮照常
        self.assertEqual(self.lark.created[-1][0], "om_3")

    def test_unsent_result_written_on_card(self):
        tid = self.new_ticket()
        self.refresh()
        self.run_state(tid, time.time())
        self.core.add_report(self.con, tid, "dropped", "复现不了")  # 不带 --ask：不推消息
        self.con.execute("UPDATE tickets SET state='idle', updated_at=? WHERE id=?", (time.time(), tid))
        self.refresh(time.time() + 20)
        c = self.lark.patched[-1][1]
        self.assertEqual(c["header"]["template"], "grey")
        self.assertIn("⏭️ 无需处理", c["header"]["subtitle"]["content"])
        self.assertIn("复现不了", self.texts(c))
        self.assertEqual(self.t(tid)["card_closed"], 1)

    def test_short_followup_round_only_pushes_result(self):
        tid = self.new_ticket()
        t0 = time.time()
        self.refresh(t0)
        self.con.execute("UPDATE tickets SET card_closed=1 WHERE id=?", (tid,))  # 上一轮的卡已收起
        self.core.send_followup(self.con, tid, "om_2", "再改一下")
        self.run_state(tid, t0)
        self.refresh(t0 + 60)
        self.assertEqual(len(self.lark.created), 1)
        self.core.add_report(self.con, tid, "ready", "改好了")
        self.refresh(t0 + 200)  # 已有结果：不再补发状态卡
        self.assertEqual(len(self.lark.created), 1)
        n = len(self.lark.patched)
        self.flush()  # 上一轮的卡已收起（显示上一轮的结果）：这一轮的结果作为新消息回复追问
        self.assertEqual(len(self.lark.patched), n)
        sent = self.pushed()
        self.assertEqual(len(sent), 1)
        self.assertEqual(sent[0][sent[0].index("--message-id") + 1], "om_2")
        self.assertIn("interactive", sent[0])

    def test_long_followup_round_gets_own_card(self):
        tid = self.new_ticket()
        t0 = time.time()
        self.refresh(t0)
        self.con.execute("UPDATE tickets SET card_closed=1 WHERE id=?", (tid,))
        self.core.send_followup(self.con, tid, "om_2", "再改一下")
        self.run_state(tid, t0)
        self.refresh(t0 + 121)
        self.assertEqual(len(self.lark.created), 2)
        reply_to, c, idem = self.lark.created[-1]
        self.assertEqual(reply_to, "om_2")  # 挂在这一轮的追问下面
        self.assertIn("进行中", c["header"]["subtitle"]["content"])
        t = self.t(tid)
        self.assertEqual((t["card_message_id"], t["card_closed"]), ("om_card_2", 0))
        self.assertEqual(self.core.lookup(self.con, "om_card_2"), tid)
        self.refresh(t0 + 200)
        self.assertEqual(len(self.lark.created), 2)
        self.core.add_report(self.con, tid, "ready", "改好了")
        self.flush()  # 结果覆盖到这一轮的卡上
        self.assertEqual(self.pushed(), [])
        self.assertEqual(self.lark.patched[-1][0], "om_card_2")

    def test_show_and_ls_reflect_report_before_process_exits(self):
        import argparse
        from ticketd import cli
        tid = self.new_ticket()
        t0 = time.time() - 300
        self.run_state(tid, t0)
        self.core.add_report(self.con, tid, "progress", "写核心代码")
        self.con.execute("UPDATE tickets SET last_action_at=?, last_step=? WHERE id=?",
                         (t0 + 200, "调用 Bash：pytest", tid))
        out = cli.cmd_show(self.con, argparse.Namespace(ticket=tid))
        self.assertIn("状态：running（🔄 进行中）  用时 5 分钟", out)
        self.assertIn("阶段：● 写核心代码", out)
        self.assertIn("最近一步：调用 Bash：pytest", out)
        self.core.add_report(self.con, tid, "ready", "好了")
        out = cli.cmd_show(self.con, argparse.Namespace(ticket=tid))
        self.assertIn("📮 已汇报，正在发送结果", out)
        self.assertIn("📮 已汇报，正在发送结果", cli.cmd_ls(self.con, None))

    def test_unobserved_round_not_called_stalled(self):
        tid = self.new_ticket()
        self.run_state(tid, time.time() - 3600)  # 老版本守护进程跑的轮次：没有 last_action_at
        v = self.card.view(self.con, self.t(tid), time.time())
        self.assertFalse(v["stalled"])
        self.assertIn("进行中", v["label"])

    def test_bg_wait_view_not_stalled(self):
        tid = self.new_ticket()
        t0 = time.time()
        self.refresh(t0)
        self.run_state(tid, t0)
        self.con.execute("UPDATE tickets SET last_action_at=?, bg_wait='后台批量出镜头' WHERE id=?", (t0 + 5, tid))
        now = t0 + 5 + 1200
        v = self.card.view(self.con, self.t(tid), now)
        self.assertFalse(v["stalled"])
        self.assertEqual(v["label"], "⏳ 等后台任务")
        self.refresh(now)
        dumped = json.dumps(self.lark.patched[-1][1], ensure_ascii=False)
        self.assertIn("等后台任务：后台批量出镜头", dumped)
        self.assertNotIn("疑似卡住", dumped)

    def test_stalled_view(self):
        tid = self.new_ticket()
        t0 = time.time()
        self.refresh(t0)
        self.run_state(tid, t0)
        self.con.execute("UPDATE tickets SET last_action_at=? WHERE id=?", (t0 + 5, tid))
        v = self.card.view(self.con, self.t(tid), t0 + 5 + 600)
        self.assertTrue(v["stalled"])
        self.assertEqual(v["color"], "orange")
        self.refresh(t0 + 5 + 600)
        c = self.lark.patched[-1][1]
        last = [e for e in c["body"]["elements"] if e.get("tag") == "div" and "没有新动作" in e["text"]["content"]]
        self.assertEqual(last[0]["text"]["text_color"], "red")
        self.assertIn("⚠️ 已 10 分钟没有新动作", last[0]["text"]["content"])

    def test_patch_permanent_failure_stops_refreshing(self):
        tid = self.new_ticket()
        self.refresh()
        self.run_state(tid, time.time())
        self.lark.fail = ("message deleted", True)
        self.refresh(time.time() + 20)
        self.assertEqual(self.t(tid)["card_wanted"], 0)

    # ---------- 卡上写明在等什么（T0143 块 4） ----------
    def request_run(self, tid, script="echo hi\n"):
        """worker 报 blocked 带 --run：卡上应写「等你批准」。返回申请编号。"""
        self.core.add_report(self.con, tid, "blocked", "要在沙箱外跑一下", run={"path": "r.sh", "script": script})
        return self.core.pending_run(self.con, tid)["id"]

    def test_pending_run_says_waiting_for_approval(self):
        tid = self.new_ticket()
        t0 = time.time()
        self.refresh(t0)
        self.run_state(tid, t0)
        rid = self.request_run(tid)
        self.con.execute("UPDATE tickets SET state='idle' WHERE id=?", (tid,))
        v = self.card.view(self.con, self.t(tid), t0 + 10)
        self.assertEqual(v["label"], "👉 等你批准：沙箱外执行 R%d" % rid)
        self.assertIn("回复此卡「执行」", v["wait_note"])
        self.assertIn("R%d" % rid, v["wait_note"])

    def test_running_run_says_script_is_running(self):
        tid = self.new_ticket()
        t0 = time.time()
        self.refresh(t0)
        self.run_state(tid, t0)
        rid = self.request_run(tid)
        self.con.execute("UPDATE runs SET status='running', started_at=? WHERE id=?", (t0 + 10, rid))
        self.con.execute("UPDATE tickets SET state='running', last_step=? WHERE id=?",
                         ("沙箱外执行 R%d" % rid, tid))
        v = self.card.view(self.con, self.t(tid), t0 + 10 + 180)
        self.assertEqual(v["label"], "⚙️ 沙箱外脚本在跑：R%d" % rid)
        self.assertIn("3 分钟", v["wait_note"])

    def test_queued_behind_another_ticket_names_it(self):
        tid = self.new_ticket()
        other = self.new_ticket(message="om_other")
        t0 = time.time()
        self.refresh(t0)
        d = str(self.tmp / "shared")
        self.con.execute("INSERT INTO grants VALUES(?,?,?)", (tid, d, t0))
        self.con.execute("INSERT INTO locks VALUES(?,?)", (d, other))
        self.con.execute("UPDATE tickets SET state='queued' WHERE id=?", (tid,))
        v = self.card.view(self.con, self.t(tid), t0 + 10)
        self.assertEqual(v["label"], "🕒 排队中：等 %s 释放目录" % other)
        self.assertIn(other, v["wait_note"])
        self.assertIn("shared", v["wait_note"])

    def test_queued_without_overlap_stays_plain(self):
        tid = self.new_ticket()
        t0 = time.time()
        self.refresh(t0)
        self.con.execute("UPDATE tickets SET state='queued' WHERE id=?", (tid,))
        v = self.card.view(self.con, self.t(tid), t0 + 10)
        self.assertEqual(v["label"], "🕒 排队中")
        self.assertIsNone(v["wait_note"])

    def test_wait_label_changes_the_key_so_the_card_refreshes(self):
        """这些状态要进 key，否则状态变了卡不刷新。"""
        tid = self.new_ticket()
        t0 = time.time()
        self.refresh(t0)
        self.run_state(tid, t0)
        rid = self.request_run(tid)
        self.con.execute("UPDATE tickets SET state='idle' WHERE id=?", (tid,))
        waiting = self.card.view(self.con, self.t(tid), t0 + 10)["key"]
        self.con.execute("UPDATE runs SET status='running', started_at=? WHERE id=?", (t0 + 11, rid))
        self.con.execute("UPDATE tickets SET state='running' WHERE id=?", (tid,))
        running = self.card.view(self.con, self.t(tid), t0 + 12)["key"]
        self.assertNotEqual(waiting, running)

    def test_show_displays_the_wait_note(self):
        """ticket show 和卡共用 view()。"""
        import argparse
        from ticketd import cli
        tid = self.new_ticket()
        t0 = time.time()
        self.refresh(t0)
        self.run_state(tid, t0)
        self.request_run(tid)
        self.con.execute("UPDATE tickets SET state='idle' WHERE id=?", (tid,))
        out = cli.cmd_show(self.con, argparse.Namespace(ticket=tid))
        self.assertIn("等你批准", out)

    def deliver_run_result(self, tid, t0):
        """worker 报 blocked 带 --run，结果卡覆盖到状态卡上（卡片随之收起）。返回申请编号。"""
        self.run_state(tid, t0)
        rid = self.request_run(tid)
        self.flush()
        return rid

    def wait_notes(self, card):
        return [e["text"]["content"] for e in card["body"]["elements"]
                if e.get("element_id") == self.card.WAIT_NOTE_ID]

    def test_wait_note_lands_on_the_delivered_result_card(self):
        """结果卡已经覆盖上去（卡片收起）后，仍要在它末尾写明在等什么，且不动结果本身。"""
        tid = self.new_ticket()
        t0 = time.time()
        self.refresh(t0)
        rid = self.deliver_run_result(tid, t0)
        self.con.execute("UPDATE tickets SET state='idle' WHERE id=?", (tid,))
        n = len(self.lark.patched)
        self.refresh(t0 + 60)
        self.assertEqual(len(self.lark.patched), n + 1)
        c = self.lark.patched[-1][1]
        self.assertEqual(c["header"]["subtitle"]["content"], "👉 等你批准：沙箱外执行 R%d" % rid)
        self.assertEqual(self.wait_notes(c), ["👉 等你批准：沙箱外执行 R%d（回复此卡「执行」）" % rid])
        # 结果里的脚本面板还在：这张卡是在已发出的那份上改的，不是重渲染
        self.assertTrue(any(e.get("tag") == "collapsible_panel" for e in c["body"]["elements"]))

    def test_wait_note_is_replaced_not_stacked(self):
        tid = self.new_ticket()
        t0 = time.time()
        self.refresh(t0)
        rid = self.deliver_run_result(tid, t0)
        self.con.execute("UPDATE tickets SET state='idle' WHERE id=?", (tid,))
        self.refresh(t0 + 60)
        self.con.execute("UPDATE runs SET status='running', started_at=? WHERE id=?", (t0 + 120, rid))
        self.con.execute("UPDATE tickets SET state='running', updated_at=? WHERE id=?", (t0 + 120, tid))
        self.refresh(t0 + 300)
        c = self.lark.patched[-1][1]
        self.assertEqual(self.wait_notes(c), ["⚙️ 沙箱外脚本在跑：R%d · 已跑 3 分钟" % rid])
        self.assertEqual(c["header"]["subtitle"]["content"], "⚙️ 沙箱外脚本在跑：R%d" % rid)

    def test_queued_behind_lock_shown_on_delivered_card(self):
        tid = self.new_ticket()
        other = self.new_ticket(message="om_other")
        t0 = time.time()
        self.refresh(t0)
        rid = self.deliver_run_result(tid, t0)
        d = str(self.tmp / "shared")
        self.con.execute("UPDATE runs SET status='done' WHERE id=?", (rid,))
        self.con.execute("INSERT INTO grants VALUES(?,?,?)", (tid, d, t0))
        self.con.execute("INSERT INTO locks VALUES(?,?)", (d, other))
        self.con.execute("UPDATE tickets SET state='queued', updated_at=? WHERE id=?", (t0 + 200, tid))
        self.refresh(t0 + 210)
        c = self.lark.patched[-1][1]
        self.assertEqual(c["header"]["subtitle"]["content"], "🕒 排队中：等 %s 释放目录" % other)
        self.assertIn("shared", self.wait_notes(c)[0])

    def test_stopped_or_held_does_not_ask_for_approval(self):
        """已停止 / 已暂停时批准会被拒（core.approve 要求 idle/failed）：卡上不写「等你批准」。"""
        for verb in ("stop", "hold"):
            tid = self.new_ticket(message="om_%s" % verb)
            t0 = time.time()
            self.run_state(tid, t0)
            self.request_run(tid)
            getattr(self.core, verb)(self.con, tid)
            v = self.card.view(self.con, self.t(tid), t0 + 10)
            self.assertNotIn("等你批准", v["label"])
            self.assertIsNone(v["wait_note"])

    def test_delivered_card_untouched_when_nothing_to_wait_for(self):
        tid = self.new_ticket()
        t0 = time.time()
        self.refresh(t0)
        self.run_state(tid, t0)
        self.core.add_report(self.con, tid, "ready", "好了")
        self.flush()
        n = len(self.lark.patched)
        self.con.execute("UPDATE tickets SET state='idle', updated_at=? WHERE id=?", (t0 + 60, tid))
        self.refresh(t0 + 70)
        self.assertEqual(len(self.lark.patched), n)

    def test_one_bad_ticket_does_not_block_others(self):
        a = self.new_ticket(message="om_a")
        b = self.new_ticket(message="om_b")
        orig = self.lark.create

        def create(reply_to, card, idem):
            if reply_to == "om_a":
                raise RuntimeError("坏卡")
            return orig(reply_to, card, idem)

        self.card.refresh(self.con, create, self.lark.patch)
        self.assertIsNone(self.t(a)["card_message_id"])
        self.assertEqual(self.t(b)["card_message_id"], "om_card_1")


    def test_network_failure_stops_this_round(self):
        a = self.new_ticket(message="om_a")
        b = self.new_ticket(message="om_b")
        self.lark.fail = ('rc=4 {"type": "network", "retryable": true}', False)
        self.refresh()
        self.assertEqual(self.t(a)["card_attempts"], 1)
        self.assertEqual(self.t(b)["card_attempts"], 0)  # 没再浪费 30 秒去试第二张

    def test_missing_message_id_retries_with_same_key(self):
        tid = self.new_ticket()
        self.lark.create = lambda reply_to, card, idem: (True, "", False)
        self.refresh()
        t = self.t(tid)
        self.assertEqual((t["card_wanted"], t["card_attempts"]), (1, 1))

    def test_patch_transient_giveup_only_drops_this_card(self):
        # issue #11：断网约 3 小时，刷新失败满 30 次后整单再也不发卡
        tid = self.new_ticket()
        t0 = time.time()
        self.refresh(t0)
        self.run_state(tid, t0)
        self.con.execute("UPDATE tickets SET card_attempts=? WHERE id=?", (self.card.PATCH_MAX_ATTEMPTS - 1, tid))
        self.lark.fail = ('rc=4 {"type": "network", "retryable": true}', False)
        self.refresh(t0 + 20)
        t = self.t(tid)
        self.assertEqual((t["card_wanted"], t["card_closed"], t["card_attempts"]), (1, 1, 0))
        self.assertIsNone(self.card.live_card(t, t0 + 30))  # 这一轮的结果改发新消息
        self.assertIn("这张卡不再刷新", (self.tmp / "home" / "logs" / "alerts.log").read_text(encoding="utf-8"))
        # 网络恢复后，用户追问的新一轮跑久了照常另发一张卡
        self.lark.fail = None
        self.core.add_report(self.con, tid, "ready", "第一轮好了")
        self.con.execute("UPDATE tickets SET state='idle' WHERE id=?", (tid,))
        self.core.send_followup(self.con, tid, "om_2", "再改一下")
        t1 = t0 + 1000
        self.run_state(tid, t1)
        n = len(self.lark.created)
        self.refresh(t1 + 200)
        self.assertEqual(len(self.lark.created), n + 1)
        self.assertEqual(self.lark.created[-1][0], "om_2")

    def test_patch_gives_up_after_edit_window(self):
        tid = self.new_ticket()
        self.refresh()
        self.run_state(tid, time.time())
        self.con.execute("UPDATE tickets SET card_sent_at=? WHERE id=?", (time.time() - 15 * 86400, tid))
        self.lark.fail = ("boom", False)
        self.refresh(time.time() + 20)
        self.assertEqual(self.t(tid)["card_wanted"], 0)

    def test_finished_unchanged_ticket_not_reselected(self):
        tid = self.new_ticket()
        t0 = time.time()
        self.refresh(t0)
        self.con.execute("UPDATE tickets SET state='stopped', updated_at=? WHERE id=?", (time.time(), tid))
        self.refresh(t0 + 20)
        n = len(self.lark.patched)
        self.con.execute("UPDATE tickets SET updated_at=? WHERE id=?", (t0 + 30, tid))  # 只是 pid 之类变了
        self.refresh(t0 + 40)
        self.assertEqual(len(self.lark.patched), n)
        self.assertEqual(self.t(tid)["card_at"], t0 + 40)
        rows = self.con.execute("SELECT id FROM tickets WHERE card_wanted=1 AND updated_at>card_at").fetchall()
        self.assertEqual(rows, [])


class LarkCommandTest(TicketdTestCase):
    def sent(self):
        return [json.loads(x) for x in (self.tmp / "lark.log").read_text(encoding="utf-8").splitlines()]

    def test_send_and_patch_commands(self):
        from ticketd import outbox
        card = {"schema": "2.0", "body": {"elements": []}}
        ok, mid, _ = outbox.send_card("om_1", card, "k1")
        self.assertTrue(ok)
        ok, _, _ = outbox.patch_card(mid, card)
        self.assertTrue(ok)
        a, b = self.sent()
        self.assertEqual(a[:4], ["im", "+messages-reply", "--as", "bot"])
        self.assertEqual(a[a.index("--msg-type") + 1], "interactive")
        self.assertEqual(json.loads(a[a.index("--content") + 1]), card)
        self.assertEqual(b[:5], ["api", "PATCH", "/open-apis/im/v1/messages/" + mid, "--as", "bot"])
        self.assertEqual(json.loads(json.loads(b[b.index("--data") + 1])["content"]), card)

    def test_patch_rejects_bad_message_id(self):
        from ticketd import outbox
        ok, info, permanent = outbox.patch_card("om_x/../../chats", {})
        self.assertEqual((ok, permanent), (False, True))
        self.assertFalse((self.tmp / "lark.log").exists())

    def test_migration_adds_columns_to_old_db(self):
        import sqlite3
        from ticketd import db
        p = self.tmp / "old.db"
        old = sqlite3.connect(str(p))
        old.executescript(db.SCHEMA)
        old.close()
        con = db.connect(p)
        cols = {r["name"] for r in con.execute("PRAGMA table_info(tickets)")}
        con.close()
        self.assertTrue({"card_wanted", "card_message_id", "last_action_at", "stall_alerted"} <= cols)
        db.connect(p).close()  # 重复迁移不报错


class SpoolClaimTest(TicketdTestCase):
    def test_undeletable_report_ingested_once(self):
        from ticketd import core
        tid = self.new_ticket()
        spool = self.tmp / "spool"
        core.write_spool(str(spool), "ready", "好了")
        real_unlink = os.unlink

        def no_unlink(*a, **kw):
            raise OSError("read-only")

        os.unlink = no_unlink
        try:
            core.ingest_spool(self.con, tid, str(spool))
            core.ingest_spool(self.con, tid, str(spool))
        finally:
            os.unlink = real_unlink
        self.assertEqual(self.con.execute("SELECT COUNT(*) FROM reports").fetchone()[0], 1)

    def test_limit_marks_rest_bad(self):
        from ticketd import core
        tid = self.new_ticket()
        spool = self.tmp / "spool"
        for i in range(3):
            core.write_spool(str(spool), "progress", "阶段%d" % i)
        self.assertEqual(core.ingest_spool(self.con, tid, str(spool), limit=1), 1)
        self.assertEqual(len(list(spool.glob("*.bad"))), 2)


class SchedulerCardTest(TicketdTestCase):
    def setUp(self):
        super().setUp()
        from ticketd import core
        from ticketd.scheduler import Scheduler
        self.core = core
        self.sched = Scheduler(self.con)

    def tearDown(self):
        self.sched.shutdown()
        super().tearDown()

    def state(self, tid):
        return self.core.get(self.con, tid)["state"]

    def test_progress_and_activity_recorded(self):
        tid = self.new_ticket(request="[[fake:progress]]")
        self.wait(lambda: self.state(tid) == "idle", self.sched)
        t = self.core.get(self.con, tid)
        self.assertEqual(t["last_step"], "运行 echo")
        self.assertIsNotNone(t["last_action_at"])
        self.assertEqual(self.core.last_progress(self.con, tid)["summary"], "写核心代码")
        texts = [r["text"] for r in self.con.execute("SELECT text FROM outbox")]
        self.assertEqual(len(texts), 1)  # progress 不发消息
        self.assertTrue(texts[0].startswith("✅ T0001 完成：分阶段完成"))

    def test_report_delivered_while_process_lingers_then_reaped(self):
        os.environ["TICKETD_LINGER_GRACE"] = "1"
        tid = self.new_ticket(request="[[fake:linger]]")
        # 汇报在进程还活着时就进了发件箱（不再等进程退出）
        self.wait(lambda: self.con.execute("SELECT 1 FROM outbox").fetchone() is not None, self.sched)
        self.assertEqual(self.state(tid), "running")
        start = time.time()
        self.wait(lambda: self.state(tid) == "idle", self.sched, timeout=20)
        self.assertLess(time.time() - start, 20)
        self.assertEqual(self.core.last_report(self.con, tid)["status"], "ready")
        self.assertEqual(self.con.execute("SELECT COUNT(*) FROM outbox").fetchone()[0], 1)
        from pathlib import Path
        log = (Path(self.core.get(self.con, tid)["workdir"]) / "过程.log").read_text(encoding="utf-8")
        self.assertIn("已汇报且本轮已结束", log)

    def test_stall_alert_once(self):
        os.environ["TICKETD_STALL_SECONDS"] = "1"
        tid = self.new_ticket(request="[[fake:stall]]")
        self.wait(lambda: self.core.get(self.con, tid)["stall_alerted"] == 1, self.sched)
        for _ in range(15):
            self.sched.tick()
            time.sleep(0.1)
        rows = self.con.execute("SELECT text FROM outbox").fetchall()
        self.assertEqual(len(rows), 1)
        self.assertIn("疑似卡住", rows[0]["text"])
        self.assertIn("最近：运行 sleep", rows[0]["text"])
        self.assertEqual(self.state(tid), "running")  # 只提醒，不杀
        # 纯文字输出不算新动作，不会解除提醒、再推一次
        r = self.sched.running[tid]
        r.last_step, r.activity_dirty = "说：还在想", True
        for _ in range(5):
            self.sched.tick()
            time.sleep(0.1)
        self.assertEqual(self.con.execute("SELECT COUNT(*) FROM outbox").fetchone()[0], 1)
        self.core.stop(self.con, tid)
        self.wait(lambda: tid not in self.sched.running, self.sched)

    def test_bg_wait_after_round_end_is_not_a_stall(self):
        # T0005：本轮已结束、在等后台任务时被报「疑似卡住」，用户停单，后台出图一起被杀
        os.environ["TICKETD_STALL_SECONDS"] = "1"
        # 后台任务时间要明显长于下面的观察期：CI 的 macOS 机器慢，4 秒时观察期还没完后台任务就结束了、worker 交了 ready
        os.environ["FAKE_BG_SECONDS"] = "10"
        tid = self.new_ticket(request="[[fake:bg_wait]]")
        self.wait(lambda: self.core.get(self.con, tid)["bg_wait"] is not None, self.sched)
        self.assertEqual(self.core.get(self.con, tid)["bg_wait"], "后台批量出镜头")
        for _ in range(25):  # 等待期间远超卡住阈值（1 秒）
            self.sched.tick()
            time.sleep(0.1)
        t = self.core.get(self.con, tid)
        self.assertEqual(t["stall_alerted"], 0)
        texts = [r["text"] for r in self.con.execute("SELECT text FROM outbox")]
        self.assertFalse([x for x in texts if "疑似卡住" in x])  # 只断言没推卡住提醒（结果消息不归这里管）
        # 后台任务结束 → 模型被唤醒、交汇报
        self.wait(lambda: self.state(tid) == "idle", self.sched)
        t = self.core.get(self.con, tid)
        self.assertIsNone(t["bg_wait"])
        self.assertEqual(t["stall_alerted"], 0)
        self.assertEqual(self.core.last_report(self.con, tid)["summary"], "后台任务跑完了")
        log = open(os.path.join(t["workdir"], "过程.log"), encoding="utf-8").read()
        self.assertIn("等后台任务：后台批量出镜头", log)
        self.assertNotIn("疑似卡住", log)

    def test_api_error_while_bg_running_alerts_once_then_fails_with_reason(self):
        os.environ["TICKETD_STALL_SECONDS"] = "1"
        os.environ["FAKE_BG_SECONDS"] = "8"  # 要长于提醒出现、检查状态这段时间（CI 的 macOS 机器慢）
        tid = self.new_ticket(request="[[fake:bg_api_error]]")
        self.wait(lambda: self.con.execute("SELECT 1 FROM outbox").fetchone() is not None, self.sched)
        self.assertEqual(self.state(tid), "running")  # 后台任务还在跑，不杀
        first = self.con.execute("SELECT text FROM outbox ORDER BY id").fetchall()
        self.assertEqual(len(first), 1)
        self.assertIn("模型接口报错（余额不足）", first[0]["text"])
        self.assertIn("后台批量出镜头", first[0]["text"])
        self.wait(lambda: self.state(tid) == "failed", self.sched)
        rep = self.core.last_report(self.con, tid)
        self.assertIn("模型接口余额不足", rep["summary"])
        self.assertIn("继续", rep["ask"])
        texts = [r["text"] for r in self.con.execute("SELECT text FROM outbox ORDER BY id")]
        self.assertEqual(len(texts), 2)  # 提醒一次 + 失败结果
        self.assertEqual(sum("疑似卡住" in x for x in texts), 0)

    def test_stall_shown_on_live_card_not_pushed(self):
        os.environ["TICKETD_STALL_SECONDS"] = "1"
        tid = self.new_ticket(request="[[fake:stall]]")
        self.con.execute("UPDATE tickets SET card_message_id='om_card_1', card_sent_at=? WHERE id=?",
                         (time.time(), tid))
        self.wait(lambda: self.core.get(self.con, tid)["stall_alerted"] == 1, self.sched)
        self.assertEqual(self.con.execute("SELECT COUNT(*) FROM outbox").fetchone()[0], 0)
        self.assertEqual(self.state(tid), "running")
        self.core.stop(self.con, tid)
        self.wait(lambda: tid not in self.sched.running, self.sched)
