"""群聊里的工单：导入的云文档、传到云空间的视频默认共享给本群（群成员可编辑，T0081）。"""
from __future__ import annotations

import json
import os

from helpers import TicketdTestCase

MP4 = b"\x00\x00\x00\x18ftypisom" + b"0" * 64


class ShareTest(TicketdTestCase):
    def setUp(self):
        super().setUp()
        from ticketd import core, outbox, share
        self.core, self.outbox, self.share = core, outbox, share
        os.environ["FAKE_LARK_CHAT_MODE"] = "group"

    def new_ticket(self, *a, **kw):
        tid = super().new_ticket(*a, **kw)
        self.con.execute("UPDATE tickets SET card_wanted=0 WHERE id=?", (tid,))
        return tid

    def sent(self):
        p = self.tmp / "lark.log"
        return [json.loads(x) for x in p.read_text(encoding="utf-8").splitlines()] if p.exists() else []

    def calls(self, *prefix):
        return [a for a in self.sent() if a[:len(prefix)] == list(prefix)]

    def alerts(self):
        p = self.tmp / "home" / "logs" / "alerts.log"
        return p.read_text(encoding="utf-8") if p.exists() else ""

    def ready_with(self, tid, name="稿子.md", text="# 稿子\n正文"):
        wd = self.core.get(self.con, tid)["workdir"]
        p = os.path.join(wd, name)
        os.makedirs(wd, exist_ok=True)
        with open(p, "w", encoding="utf-8") as f:
            f.write(text)
        self.core.add_report(self.con, tid, "ready", "好了", [p])
        return wd, p

    def last_card(self):
        a = self.calls("im", "+messages-reply")[-1]
        return json.loads(a[a.index("--content") + 1])

    # ---------- 群聊：默认共享、可编辑 ----------
    def test_group_doc_shared_with_chat_as_editor(self):
        tid = self.new_ticket()
        self.ready_with(tid)
        self.outbox.flush(self.con)
        adds = self.calls("drive", "+member-add")
        self.assertEqual(len(adds), 1)
        a = adds[0]
        url = self.con.execute("SELECT url FROM published").fetchone()["url"]
        self.assertEqual(a[a.index("--as") + 1], "user")
        self.assertEqual(a[a.index("--token") + 1], url)
        self.assertEqual(a[a.index("--member-type") + 1], "openchat")
        self.assertEqual(a[a.index("--member-id") + 1], "oc_1")
        self.assertEqual(a[a.index("--perm") + 1], "edit")
        self.assertIn("--yes", a)
        self.assertNotIn("--need-notification", a)
        q = self.calls("im", "chats", "get")[0]
        self.assertEqual((q[q.index("--as") + 1], q[q.index("--chat-id") + 1]), ("bot", "oc_1"))
        row = self.con.execute("SELECT * FROM doc_shares").fetchone()
        self.assertEqual((row["url"], row["chat_id"], row["status"]), (url, "oc_1", "ok"))
        # 共享在发卡之前做完，卡上没有失败说明
        self.assertNotIn("共享", json.dumps(self.last_card(), ensure_ascii=False))

    def test_same_doc_not_shared_twice_and_chat_mode_cached(self):
        tid = self.new_ticket()
        wd, p = self.ready_with(tid)
        self.outbox.flush(self.con)
        self.core.add_report(self.con, tid, "ready", "再看一眼", [p])
        self.outbox.flush(self.con)
        self.assertEqual(len(self.calls("drive", "+member-add")), 1)
        self.assertEqual(len(self.calls("im", "chats", "get")), 1)

    def test_overwritten_doc_keeps_share_and_new_import_is_shared(self):
        tid = self.new_ticket()
        wd, p = self.ready_with(tid, "表.xlsx", "a,b")
        self.outbox.flush(self.con)
        with open(p, "w", encoding="utf-8") as f:
            f.write("a,b,c")
        os.utime(p, (os.path.getmtime(p) + 5,) * 2)
        self.core.add_report(self.con, tid, "ready", "改好了", [p])
        self.outbox.flush(self.con)
        adds = self.calls("drive", "+member-add")
        self.assertEqual(len(adds), 2)  # xlsx 改过之后另导入一份：新文档也共享
        self.assertNotEqual(adds[0][adds[0].index("--token") + 1], adds[1][adds[1].index("--token") + 1])

    def test_view_perm_and_off(self):
        os.environ["TICKETD_GROUP_DOC_PERM"] = "view"
        tid = self.new_ticket()
        self.ready_with(tid)
        self.outbox.flush(self.con)
        a = self.calls("drive", "+member-add")[0]
        self.assertEqual(a[a.index("--perm") + 1], "view")
        os.environ["TICKETD_GROUP_DOC_PERM"] = "off"
        n = len(self.sent())
        tid2 = self.new_ticket(message="om_2")
        self.ready_with(tid2, "另一份.md")
        self.outbox.flush(self.con)
        new = self.sent()[n:]
        self.assertEqual([a for a in new if a[:2] == ["drive", "+member-add"] or a[:3] == ["im", "chats", "get"]], [])

    def test_bad_perm_value_falls_back_to_edit(self):
        from ticketd import config
        os.environ["TICKETD_GROUP_DOC_PERM"] = "full_access"
        self.assertEqual(config.group_doc_perm(), "edit")
        os.environ["TICKETD_GROUP_DOC_PERM"] = " View "
        self.assertEqual(config.group_doc_perm(), "view")

    def test_topic_group_is_shared(self):
        os.environ["FAKE_LARK_CHAT_MODE"] = "topic"
        tid = self.new_ticket()
        self.ready_with(tid)
        self.outbox.flush(self.con)
        self.assertEqual(len(self.calls("drive", "+member-add")), 1)

    # ---------- 私聊：不共享 ----------
    def test_p2p_doc_not_shared(self):
        os.environ["FAKE_LARK_CHAT_MODE"] = "p2p"
        tid = self.new_ticket()
        wd, p = self.ready_with(tid)
        self.outbox.flush(self.con)
        self.assertEqual(self.calls("drive", "+member-add"), [])
        self.assertEqual(len(self.calls("im", "chats", "get")), 1)
        # 私聊已缓存：之后不再查，也不让结果进媒体通道
        from ticketd import publish
        self.assertFalse(publish.has_pending(self.con, tid, wd, [p]))
        self.core.add_report(self.con, tid, "ready", "再看一眼", [p])
        self.outbox.flush(self.con)
        self.assertEqual(len(self.calls("im", "chats", "get")), 1)

    def test_chat_lookup_failure_skips_share_and_retries_later(self):
        os.environ["FAKE_LARK_CHAT_MODE"] = "broken"
        tid = self.new_ticket()
        wd, p = self.ready_with(tid)
        self.outbox.flush(self.con)
        self.assertEqual(self.calls("drive", "+member-add"), [])
        self.assertIn("查不到", self.alerts())
        self.assertEqual(self.con.execute("SELECT status FROM outbox").fetchone()["status"], "sent")
        from ticketd import publish
        self.assertTrue(publish.has_pending(self.con, tid, wd, [p]))  # 没缓存：下一份结果再试
        os.environ["FAKE_LARK_CHAT_MODE"] = "group"
        self.core.add_report(self.con, tid, "ready", "再看一眼", [p])
        self.outbox.flush(self.con)
        self.assertEqual(len(self.calls("drive", "+member-add")), 1)
        self.assertFalse(publish.has_pending(self.con, tid, wd, [p]))

    # ---------- 失败：结果照常送达，卡上写原因和下一步 ----------
    def test_share_failure_explained_on_card_and_retried_next_result(self):
        os.environ["FAKE_LARK_SHARE_FAIL_JSON"] = json.dumps(
            {"type": "api", "code": 1063002, "message": "Permission denied"})
        tid = self.new_ticket()
        wd, p = self.ready_with(tid)
        self.outbox.flush(self.con)
        self.assertEqual(self.con.execute("SELECT status FROM outbox").fetchone()["status"], "sent")
        card = json.dumps(self.last_card(), ensure_ascii=False)
        self.assertIn("📄 打开 稿子.md", card)  # 按钮照旧
        self.assertIn("稿子.md 没能自动共享给本群", card)
        self.assertIn("Permission denied", card)
        self.assertIn("右上角「分享」", card)
        text = self.con.execute("SELECT text FROM outbox").fetchone()["text"]  # 文字兜底同样带上（发卡时现加，不写回）
        self.assertNotIn("共享", text)
        self.assertIn("没能共享给群", self.alerts())
        self.assertEqual(self.con.execute("SELECT status FROM doc_shares").fetchone()["status"], "fail")
        from ticketd import publish
        self.assertTrue(publish.has_pending(self.con, tid, wd, [p]))
        del os.environ["FAKE_LARK_SHARE_FAIL_JSON"]
        self.core.add_report(self.con, tid, "ready", "再看一眼", [p])
        self.outbox.flush(self.con)
        self.assertEqual(len(self.calls("drive", "+member-add")), 2)
        self.assertNotIn("没能自动共享", json.dumps(self.last_card(), ensure_ascii=False))
        self.assertEqual(self.con.execute("SELECT status FROM doc_shares").fetchone()["status"], "ok")

    def test_share_failure_in_text_fallback(self):
        os.environ["FAKE_LARK_SHARE_FAIL_JSON"] = json.dumps({"type": "api", "code": 1, "message": "nope"})
        tid = self.new_ticket()
        self.ready_with(tid)
        texts = []
        self.outbox.flush(self.con, sender=lambda to, t, k: (texts.append(t), (True, "om_t", False))[1],
                          card_sender=lambda to, c, k: (False, "rc=1 卡片被拒", True))
        self.assertIn("稿子.md 没能自动共享给本群", texts[-1])

    def test_share_auth_failure_requests_auth_link(self):
        os.environ["FAKE_LARK_SHARE_FAIL_JSON"] = json.dumps(
            {"type": "authorization", "subtype": "missing_scope", "message": "missing docs:permission.member:create"})
        tid = self.new_ticket()
        self.ready_with(tid)
        self.outbox.flush(self.con)
        from ticketd import metrics, userauth
        self.assertTrue(metrics.kv_get(self.con, userauth.NEED_KEY))  # 守护进程会私信授权链接
        card = json.dumps(self.last_card(), ensure_ascii=False)
        self.assertIn("授权链接", card)
        self.assertNotIn("missing_scope", card)

    def test_member_scope_requested_in_auth_link_but_not_required_by_check(self):
        from ticketd import userauth
        self.assertIn("docs:permission.member:create", userauth.SCOPES)
        self.assertNotIn("docs:permission.member:create", userauth.CHECK_SCOPES)

    # ---------- 媒体通道 ----------
    def test_share_runs_in_media_lane_for_cached_unshared_doc(self):
        """升级前导入过、还没共享的稿子：再次汇报时由媒体通道补共享，主循环不调 lark-cli。"""
        os.environ["TICKETD_GROUP_DOC_PERM"] = "off"
        tid = self.new_ticket()
        wd, p = self.ready_with(tid)
        self.outbox.flush(self.con)
        os.environ["TICKETD_GROUP_DOC_PERM"] = "edit"
        self.core.add_report(self.con, tid, "ready", "再看一眼", [p])
        r = self.con.execute("SELECT * FROM outbox WHERE status='pending'").fetchone()
        self.assertTrue(self.outbox.needs_media(r, self.con))
        cards = []
        ok_card = lambda to, c, k: (cards.append(c), (True, "om_c", False))[1]  # noqa: E731
        self.outbox.flush(self.con, card_sender=ok_card, lane=self.outbox.LANE_FAST)
        self.assertEqual((self.calls("drive", "+member-add"), cards), ([], []))
        self.outbox.flush(self.con, card_sender=ok_card, lane=self.outbox.LANE_MEDIA)
        self.assertEqual(len(self.calls("drive", "+member-add")), 1)
        self.outbox.flush(self.con, card_sender=ok_card, lane=self.outbox.LANE_FAST)
        self.assertEqual(len(cards), 1)

    # ---------- 视频 ----------
    def test_group_video_on_drive_shared(self):
        tid = self.new_ticket()
        wd = self.core.get(self.con, tid)["workdir"]
        os.makedirs(wd, exist_ok=True)
        with open(os.path.join(wd, "片子.mp4"), "wb") as f:
            f.write(MP4)
        self.core.add_report(self.con, tid, "ready", "片子好了", ["片子.mp4"])
        self.outbox.flush(self.con)
        adds = self.calls("drive", "+member-add")
        self.assertEqual(len(adds), 1)
        self.assertTrue(adds[0][adds[0].index("--token") + 1].startswith("https://example.feishu.cn/file/"))

    # ---------- 授权后补发 ----------
    def test_backfilled_doc_shared(self):
        from ticketd import publish, userauth
        tid = self.new_ticket()
        wd, p = self.ready_with(tid)
        self.con.executescript(publish.SCHEMA)
        userauth.remember(self.con, tid, os.path.realpath(p), "om_1")
        self.assertEqual(userauth.backfill(self.con), 1)
        adds = self.calls("drive", "+member-add")
        self.assertEqual(len(adds), 1)
        self.assertEqual(adds[0][adds[0].index("--member-id") + 1], "oc_1")
