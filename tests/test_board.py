from __future__ import annotations

import json
import os
import subprocess
import time

from helpers import REPO, TicketdTestCase

TICKET = str(REPO / "bin" / "ticket")


def _texts(card):
    out = []

    def walk(els):
        for e in els:
            if e.get("tag") == "div":
                out.append(e["text"]["content"])
            elif e.get("tag") == "button":
                out.append("[%s]" % e["text"]["content"])
            for k in ("elements",):
                walk(e.get(k, []))
    walk(card["body"]["elements"])
    return out


class BoardTest(TicketdTestCase):
    def setUp(self):
        super().setUp()
        from ticketd import board, core
        self.board, self.core = board, core
        self.n = 0

    def make(self, state="idle", status=None, summary="一句话结论。细节", ask=None, chat="oc_1", age=0.0):
        self.n += 1
        tid = self.new_ticket(message="om_%d" % self.n, chat_id=chat, title="单%d" % self.n)
        now = time.time()
        self.con.execute("UPDATE inputs SET status='delivered' WHERE ticket_id=?", (tid,))
        self.con.execute("UPDATE tickets SET state=?, started_at=?, last_action_at=?, updated_at=? WHERE id=?",
                         (state, now - 600 - age, now - 30, now - age, tid))
        if status:
            self.core.add_report(self.con, tid, status, summary, [], ask)
            self.con.execute("UPDATE reports SET created_at=? WHERE ticket_id=?", (now - age, tid))
            self.con.execute("UPDATE tickets SET updated_at=? WHERE id=?", (now - age, tid))
        return tid

    def test_groups_waiting_first(self):
        done = self.make(status="ready", summary="海报 4 张出好了。推荐第 2 张")
        run = self.make(state="running")
        self.core.add_report(self.con, run, "progress", "读资料")
        wait = self.make(status="blocked", ask="要推送分支并开 PR 吗？推荐：执行")
        failed = self.make(status="failed", summary="对方接口一直超时。")
        g = self.board.collect(self.con)
        self.assertEqual([r["id"] for r in g["waiting"]], [wait])
        self.assertEqual([r["id"] for r in g["running"]], [run])
        self.assertEqual(sorted(r["id"] for r in g["done"]), sorted([done, failed]))
        self.assertIn("要推送分支并开 PR 吗", g["waiting"][0]["info"])
        self.assertIn("读资料", g["running"][0]["info"])
        info = {r["id"]: r["info"] for r in g["done"]}
        self.assertEqual(info[done], "海报 4 张出好了")
        self.assertTrue(info[failed].startswith("❌ 对方接口一直超时"))
        texts = _texts(self.board.board_card(g, time.time()))
        heads = [t for t in texts if t.startswith(("👉", "🔄", "✅"))]
        self.assertEqual(heads, ["👉 等你拍板（1）", "🔄 在跑（1）", "✅ 做完（2）"])

    def test_ready_with_ask_is_waiting_dropped_is_done(self):
        a = self.make(status="ready", summary="写好了", ask="要发给谁？推荐：发群里")
        d = self.make(status="dropped", summary="不需要做", ask="已经被 T0001 替代")
        g = self.board.collect(self.con)
        self.assertEqual([r["id"] for r in g["waiting"]], [a])
        self.assertEqual([r["id"] for r in g["done"]], [d])

    def test_stopped_and_held(self):
        s = self.make(status="blocked", ask="要不要？")
        self.core.stop(self.con, s)
        h = self.make(state="held")
        g = self.board.collect(self.con)
        self.assertEqual([r["id"] for r in g["waiting"]], [])
        self.assertEqual(g["done"][0]["info"], "⏹️ 已停止")
        self.assertEqual(g["running"][0]["id"], h)
        self.assertTrue(g["running"][0]["info"].startswith("已暂停"))

    def test_stalled_running_is_marked(self):
        t = self.make(state="running")
        self.con.execute("UPDATE tickets SET last_action_at=? WHERE id=?", (time.time() - 3600, t))
        self.assertIn("疑似卡住", self.board.collect(self.con)["running"][0]["info"])

    def test_done_sorted_newest_first_and_truncated(self):
        ids = [self.make(status="ready", summary="结论%d" % i, age=i * 100) for i in range(10)]
        g = self.board.collect(self.con)
        self.assertEqual([r["id"] for r in g["done"]], ids)  # age 越小越新
        texts = _texts(self.board.board_card(g, time.time()))
        self.assertEqual(sum(1 for t in texts if t.startswith("T0")), 8)
        self.assertIn("还有 2 单，说「我所有的单」看完整列表", texts)
        texts = _texts(self.board.board_card(g, time.time(), all_rows=True))
        self.assertEqual(sum(1 for t in texts if t.startswith("T0")), 10)

    def test_group_chat_scope(self):
        a = self.make(status="ready", chat="oc_1")
        self.make(status="ready", chat="oc_2")
        self.assertEqual([r["id"] for r in self.board.collect(self.con, "oc_1")["done"]], [a])
        self.assertEqual(len(self.board.collect(self.con)["done"]), 2)

    def test_paths_and_code_stripped(self):
        self.make(status="ready", summary="改了 `ticketd/x.py`，跑了 `make test`")
        info = self.board.collect(self.con)["done"][0]["info"]
        self.assertNotIn("`", info)

    def test_empty_replies_text_and_sends_nothing(self):
        self.assertEqual(self.board.send_board(self.con, "om_q"), "手上没有单")
        self.assertEqual(self.con.execute("SELECT COUNT(*) FROM outbox").fetchone()[0], 0)

    def test_send_board_replies_to_message_and_does_not_bind(self):
        from ticketd import outbox
        self.make(status="ready")
        self.con.execute("UPDATE outbox SET status='sent'")
        self.assertEqual(self.board.send_board(self.con, "om_q"), "")
        row = self.con.execute("SELECT * FROM outbox WHERE status='pending'").fetchone()
        self.assertEqual((row["ticket_id"], row["reply_to"]), ("_ticketd", "om_q"))
        card = json.loads(row["card_json"])
        self.assertTrue(card["header"]["title"]["content"].startswith("我手上的单 · 截至 "))
        outbox.flush(self.con)
        row = self.con.execute("SELECT * FROM outbox WHERE id=?", (row["id"],)).fetchone()
        self.assertEqual(row["status"], "sent")
        # 引用总览卡不算追问哪张单：交给主会话按工单号找
        self.assertIsNone(self.core.lookup(self.con, row["sent_message_id"]))
        calls = [json.loads(x) for x in (self.tmp / "lark.log").read_text(encoding="utf-8").splitlines()]
        self.assertEqual(calls[-1][:4], ["im", "+messages-reply", "--as", "bot"])
        self.assertIn("om_q", calls[-1])

    def test_hello_card_examples_follow_installed_skills(self):
        texts = _texts(self.board.hello_card([]))
        buttons = [t for t in texts if t.startswith("[")]
        self.assertEqual(len(buttons), 2)
        self.assertNotIn("· 出图、出视频、改图", texts)
        texts = _texts(self.board.hello_card(["gen-image", "asset-search"]))
        buttons = [t for t in texts if t.startswith("[")]
        self.assertEqual(len(buttons), 4)
        self.assertIn("[出 4 张春节活动海报，暖色调]", buttons)
        card = self.board.hello_card(["gen-image"])
        vals = [b["behaviors"][0]["value"] for b in card["body"]["elements"] if b.get("tag") == "button"]
        self.assertEqual(vals[-1], {"cmd": "larkyard.say", "arg": "poster"})
        for v in vals:  # 按钮里只有编号，不带句子
            self.assertEqual(set(v), {"cmd", "arg"})
            self.assertIsNotNone(self.board.example(v["arg"]))

    def test_hello_without_message_dms_owner(self):
        self.board.send_hello(self.con)
        row = self.con.execute("SELECT * FROM outbox").fetchone()
        self.assertEqual((row["ticket_id"], row["reply_to"]), ("_ticketd", "@owner"))

    def test_cli(self):
        env = dict(os.environ)
        run = lambda *a: subprocess.run([TICKET] + list(a), capture_output=True, text=True, env=env)  # noqa: E731
        p = run("board", "--message", "om_q")
        self.assertEqual((p.returncode, p.stdout.strip()), (0, "手上没有单"), p.stderr)
        p = run("hello", "--message", "om_q")
        self.assertEqual((p.returncode, p.stdout.strip()), (0, ""), p.stderr)
        p = run("example", "poster")
        self.assertEqual((p.returncode, p.stdout.strip()), (0, "出 4 张春节活动海报，暖色调"))
        p = run("example", "nope")
        self.assertEqual((p.returncode, p.stdout.strip()), (1, ""))
