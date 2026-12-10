from __future__ import annotations

import json
import os
import sys
import time

from helpers import TicketdTestCase

# 按环境变量匹配的用例不能用 /bin/sleep：macOS 15 起 ps -E 看不到系统自带程序的环境变量
SLEEPER = [sys.executable, "-c", "import time; time.sleep(60)"]


class SchedulerTest(TicketdTestCase):
    def setUp(self):
        super().setUp()
        from ticketd import core
        from ticketd.scheduler import Scheduler
        self.core = core
        self.sched = Scheduler(self.con)
        self._child_markers = []

    def tearDown(self):
        self.sched.shutdown()
        for m in self._child_markers:  # 测试失败时也要清掉 fake 留下的子进程
            try:
                os.kill(int(open(m).read()), 9)
            except (OSError, ValueError):
                pass
        super().tearDown()

    def child_marker(self, tid):
        m = os.path.join(self.core.get(self.con, tid)["workdir"], ".child_pid")
        self._child_markers.append(m)
        return m

    def state(self, tid):
        return self.core.get(self.con, tid)["state"]

    def argv_log(self, tid):
        p = os.path.join(self.core.get(self.con, tid)["workdir"], ".fake_argv.jsonl")
        with open(p, encoding="utf-8") as f:
            return [json.loads(x) for x in f]

    def test_ready_flow(self):
        tid = self.new_ticket()
        self.wait(lambda: self.state(tid) == "idle", self.sched)
        self.assertEqual(self.core.last_report(self.con, tid)["status"], "ready")
        t = self.core.get(self.con, tid)
        self.assertEqual(t["session_started"], 1)
        self.assertIn("--session-id", self.argv_log(tid)[0]["argv"])
        log = open(os.path.join(t["workdir"], "过程.log"), encoding="utf-8").read()
        self.assertIn("会话就绪", log)
        self.assertIsNone(self.con.execute("SELECT * FROM locks").fetchone())

    def _events(self, tid):
        return [r["kind"] for r in self.con.execute("SELECT kind FROM events WHERE ticket_id=?", (tid,))]

    def test_ready_report_merges_into_archive(self):
        from ticketd import projects
        projects.create("控制台", ["控制台"], [])
        tid = self.new_ticket(request="改控制台 [[fake:ready]]", project="控制台")
        wd = self.core.get(self.con, tid)["workdir"]
        os.makedirs(wd, exist_ok=True)
        with open(os.path.join(wd, "结果.md"), "w", encoding="utf-8") as f:
            f.write("## 本单决定\n- 用 SQLite —— 零依赖\n\n## 禁区\n- 无\n\n## 项目现状\n基于档案版本：1\n已完成第一版\n")
        self.wait(lambda: self.state(tid) == "idle", self.sched)
        a = projects.parse(projects.archive_path("控制台").read_text(encoding="utf-8"))
        self.assertEqual(a["version"], 2)
        self.assertIn("D1", [e["id"] for e in projects.entries(a, "D")])
        self.assertTrue(any(l.startswith("- %s " % tid) for l in a["sections"]["相关工单"]))
        self.assertIn("project_merge", self._events(tid))

    def test_project_brief_wakes_only_mid_work_ticket(self):
        from ticketd import db, projects
        projects.create("A", ["甲甲"], [])
        projects.create("B", ["乙乙"], [])
        ok = "## 本单决定\n- 无\n\n## 禁区\n- 无\n\n## 项目现状\n基于档案版本：1\n- 无\n"

        def result_md(t):
            wd = self.core.get(self.con, t)["workdir"]
            os.makedirs(wd, exist_ok=True)
            with open(os.path.join(wd, "结果.md"), "w", encoding="utf-8") as f:
                f.write(ok)
        tid = self.new_ticket(project="A")
        result_md(tid)
        self.wait(lambda: self.state(tid) == "idle", self.sched)
        self.assertEqual(self.core.last_report(self.con, tid)["status"], "ready")
        projects.reassign(self.con, tid, "B")  # 已做完的单：摘要留给下一次追问，不为它单独起一轮
        for _ in range(3):
            self.sched.tick()
        self.assertEqual(len(self.argv_log(tid)), 1)
        # worker 读到新摘要后按 B 的当前版本重写「项目现状」（改归属合并不把本单记成 B 的「最近合并」，不能沿用旧版本号）
        bv = projects.parse(projects.archive_path("B").read_text(encoding="utf-8"))["version"]
        with open(os.path.join(self.core.get(self.con, tid)["workdir"], "结果.md"), "w", encoding="utf-8") as f:
            f.write(ok.replace("基于档案版本：1", "基于档案版本：%d" % bv))
        with db.tx(self.con):
            self.core.add_input(self.con, tid, "followup", "再改改", "om_9")
        self.wait(lambda: len(self.argv_log(tid)) == 2 and self.state(tid) == "idle", self.sched)
        self.assertIn("## 项目档案：B", self.argv_log(tid)[1]["card"])
        # worker 自己改归属后报 progress 结束本轮：不算「未交汇报」，摘要触发下一轮
        tid2 = self.new_ticket(message="om_2", slug="s2", project="A", request="改 [[fake:reassign_b]]")
        result_md(tid2)
        log2 = os.path.join(self.core.get(self.con, tid2)["workdir"], ".fake_argv.jsonl")
        self.wait(lambda: os.path.exists(log2) and len(self.argv_log(tid2)) == 2 and self.state(tid2) == "idle",
                  self.sched)
        self.assertIn("## 项目档案：B", self.argv_log(tid2)[1]["card"])
        self.assertEqual([r["status"] for r in self.con.execute(
            "SELECT status FROM reports WHERE ticket_id=? ORDER BY id", (tid2,))], ["progress", "ready"])
        self.assertEqual(self.core.get(self.con, tid2)["project"], "B")
        # 交接轮的轮次结果记成「改归属交接」，不记成收尾后的工单状态 idle
        self.assertEqual(self._outcomes(tid2), ["handoff", "ready"])

    def _outcomes(self, tid):
        return [r[0] for r in self.con.execute("SELECT outcome FROM rounds WHERE ticket_id=? ORDER BY id", (tid,))]

    def test_reassign_to_same_project_is_a_handoff_not_a_failure(self):
        from ticketd import projects
        projects.create("A", ["甲甲"], [])
        tid = self.new_ticket(project="A", request="改 [[fake:reassign_same]]")
        log = os.path.join(self.core.get(self.con, tid)["workdir"], ".fake_argv.jsonl")
        self.wait(lambda: os.path.exists(log) and len(self.argv_log(tid)) == 2 and self.state(tid) == "idle",
                  self.sched)
        self.assertEqual([r["status"] for r in self.con.execute(
            "SELECT status FROM reports WHERE ticket_id=? ORDER BY id", (tid,))], ["progress", "ready"])
        self.assertIn("本来就在项目「A」", self.argv_log(tid)[1]["card"])
        self.assertEqual(self._outcomes(tid), ["handoff", "ready"])

    def test_handoff_round_that_crashes_still_retries(self):
        from ticketd import projects
        projects.create("A", ["甲甲"], [])
        projects.create("B", ["乙乙"], [])
        tid = self.new_ticket(project="A", request="改 [[fake:reassign_b_crash]]")
        self.wait(lambda: (self.core.last_report(self.con, tid) or {"status": ""})["status"] == "ready"
                  and self.state(tid) == "idle", self.sched, timeout=30)
        # 第一轮改了归属、报了 progress 却是崩溃退出：按临时故障退避重试，不当成正常结束的交接轮
        self.assertEqual(self._outcomes(tid), ["retry", "ready"])
        self.assertIn("改到项目「B」", self.argv_log(tid)[1]["card"])

    def test_ready_without_sections_records_missing(self):
        from ticketd import projects
        projects.create("控制台", ["控制台"], [])
        tid = self.new_ticket(request="改控制台", project="控制台")
        wd = self.core.get(self.con, tid)["workdir"]
        os.makedirs(wd, exist_ok=True)
        with open(os.path.join(wd, "结果.md"), "w", encoding="utf-8") as f:
            f.write("## 本单决定\n- 无\n")
        self.core.add_report(self.con, tid, "ready", "做完了")
        self.assertIn("project_sections_missing", self._events(tid))
        a = projects.parse(projects.archive_path("控制台").read_text(encoding="utf-8"))
        self.assertTrue(any(l.startswith("- %s " % tid) for l in a["sections"]["相关工单"]))

    def test_result_md_symlink_or_huge_is_safe(self):
        from ticketd import projects
        for kind in ("link", "huge"):
            projects.create("控制台" + kind, ["控制台" + kind], [])
            tid = self.new_ticket(request="x", message="om_" + kind, project="控制台" + kind)
            wd = self.core.get(self.con, tid)["workdir"]
            os.makedirs(wd, exist_ok=True)
            p = os.path.join(wd, "结果.md")
            if kind == "link":
                outside = self.tmp / "outside.md"
                outside.write_text("## 本单决定\n- 外部秘密 —— x\n\n## 禁区\n- 无\n\n## 项目现状\n基于档案版本：1\n外部\n",
                                   encoding="utf-8")
                os.symlink(str(outside), p)
            else:
                with open(p, "w", encoding="utf-8") as f:
                    f.write("## 本单决定\n- 大文件决定 —— x\n" + "x" * (300 * 1024))
            self.core.add_report(self.con, tid, "ready", "做完了")
            text = projects.archive_path("控制台" + kind).read_text(encoding="utf-8")
            self.assertNotIn("外部秘密", text)
            self.assertNotIn("大文件决定", text)
            self.assertTrue(set(self._events(tid)) & {"project_sections_missing", "project_merge_failed"})
            self.assertIn("- %s " % tid, text)

    def test_followup_resumes_session(self):
        tid = self.new_ticket()
        self.wait(lambda: self.state(tid) == "idle", self.sched)
        self.core.send_followup(self.con, tid, "om_2", "再改一下 [[fake:ready]]")
        self.wait(lambda: len(self.con.execute("SELECT * FROM reports").fetchall()) == 2, self.sched)
        self.wait(lambda: self.state(tid) == "idle", self.sched)
        second = self.argv_log(tid)[1]
        self.assertIn("--resume", second["argv"])
        self.assertIn("用户追问（消息 om_2）", second["card"])
        self.assertNotIn("# 工单", second["card"])
        last = self.con.execute("SELECT * FROM outbox ORDER BY id DESC").fetchone()
        self.assertEqual(last["reply_to"], "om_2")

    def test_concurrency_limit(self):
        ids = [self.new_ticket(request="[[fake:sleep]]", message="om_%d" % i) for i in range(4)]
        self.sched.tick()
        states = [self.state(t) for t in ids]
        self.assertEqual(states.count("running"), 3)
        self.assertEqual(states.count("queued"), 1)

    def test_project_lock(self):
        proj = self.tmp / "proj"
        proj.mkdir()
        a = self.new_ticket(request="[[fake:sleep]]", message="om_a", grant_paths=[str(proj)])
        b = self.new_ticket(request="[[fake:ready]]", message="om_b", grant_paths=[str(proj)])
        self.sched.tick()
        self.assertEqual((self.state(a), self.state(b)), ("running", "queued"))
        self.core.stop(self.con, a)
        self.wait(lambda: self.state(b) == "idle", self.sched)

    def test_noreport_marks_failed(self):
        tid = self.new_ticket(request="[[fake:noreport]]")
        self.wait(lambda: self.state(tid) == "failed", self.sched)
        rep = self.core.last_report(self.con, tid)
        self.assertEqual(rep["status"], "failed")
        self.assertIn("我忘了汇报", rep["summary"])

    def test_missed_bg_result_gets_one_followup_round(self):
        # T0140：后台子代理的完成通知夹在轮中，模型没看到，以为还在跑；本轮结束、没交汇报就退出。
        # ticketd 把已结束的后台任务和结果位置交给下一轮，而不是直接记失败（也不是空等）
        tid = self.new_ticket(request="[[fake:bg_agent_missed]]")
        self.wait(lambda: self.core.last_report(self.con, tid) is not None, self.sched)
        rep = self.core.last_report(self.con, tid)
        self.assertEqual(rep["status"], "ready")
        self.assertEqual(rep["summary"], "读了审查结果接着做完了")
        cards = [x["card"] for x in self.argv_log(tid)]
        self.assertEqual(len(cards), 2)
        self.assertIn("/tmp/fake-tasks/a1.output", cards[1])
        self.assertIn("对抗审查", cards[1])
        self.assertIn("审查发现 3 个问题", cards[1])
        self.assertIn("【结论末尾】", cards[1])  # 子代理交回的全文不截成几百字
        # 前台命令、子代理自己的命令不算 worker 放到后台的任务
        self.assertNotIn("跑全部单测", cards[1])
        self.assertNotIn("子代理里的命令", cards[1])
        # 进程退出时还在跑的后台任务（中途转到后台的）也告诉下一轮
        self.assertIn("还没结束、已被清理", cards[1])
        self.assertIn("后台端到端", cards[1])

    def test_foreground_task_events_do_not_delay_noreport_failure(self):
        # 审查发现：2.1.316 对较长的前台命令也发 task_started / task_notification，不能因此补一轮
        tid = self.new_ticket(request="[[fake:fg_task_noreport]]")
        self.wait(lambda: self.state(tid) == "failed", self.sched)
        self.assertEqual(len(self.argv_log(tid)), 1)
        self.assertIn("我忘了汇报", self.core.last_report(self.con, tid)["summary"])

    def test_missed_bg_followup_once_even_across_retry(self):
        # 补的那一轮遇到临时故障重试、重试轮又不汇报：用户没再说话，不再补第二次
        tid = self.new_ticket(request="[[fake:bg_agent_missed_always]]")
        self.wait(lambda: self.state(tid) == "failed", self.sched)
        self.core.add_input(self.con, tid, "retry", "上一轮因网络或模型接口临时故障中断，请从中断处继续。")
        self.con.execute("UPDATE tickets SET state='idle' WHERE id=?", (tid,))
        self.wait(lambda: len(self.argv_log(tid)) == 3 and self.state(tid) == "failed", self.sched)
        kinds = [r["kind"] for r in self.con.execute("SELECT kind FROM inputs WHERE ticket_id=?", (tid,))]
        self.assertEqual(kinds.count("bg_missed"), 1)

    def test_missed_bg_result_followup_only_once(self):
        tid = self.new_ticket(request="[[fake:bg_agent_missed_always]]")
        self.wait(lambda: self.state(tid) == "failed", self.sched)
        self.assertEqual(len(self.argv_log(tid)), 2)  # 只补一轮，补的那轮还不汇报就照常记失败
        self.assertEqual(self.core.last_report(self.con, tid)["status"], "failed")

    def test_restart_right_after_stop_kills_old_session(self):  # T0140
        # stop 和 restart 之间调度器一个 tick 都没跑：旧进程不能接着跑，也不能把新会话标成已建立
        tid = self.new_ticket(request="[[fake:sleep]]")
        self.wait(lambda: self.core.get(self.con, tid)["session_started"] == 1, self.sched)  # 旧会话已建立、在跑
        old = self.core.get(self.con, tid)["session_id"]
        proc = self.sched.running[tid].proc
        self.core.stop(self.con, tid)
        self.core.restart(self.con, tid)
        os.environ["FAKE_MODE_OVERRIDE"] = "ready"
        self.wait(lambda: proc.poll() is not None, self.sched)
        self.wait(lambda: len(self.argv_log(tid)) == 2 and self.state(tid) == "idle"
                  and tid not in self.sched.running, self.sched)
        t = self.core.get(self.con, tid)
        self.assertNotEqual(t["session_id"], old)
        second = self.argv_log(tid)[1]["argv"]
        self.assertEqual(second[second.index("--session-id") + 1], t["session_id"])  # 新会话真的建出来了
        log = open(os.path.join(t["workdir"], "过程.log"), encoding="utf-8").read()
        self.assertIn("工单已换了会话", log)

    def test_restart_between_pick_and_start_uses_new_session(self):  # T0142 复查
        # 调度器读出候选行之后、开轮之前用户「换会话」：这一轮要用新会话，不能 --resume 旧会话再被当成换过会话杀掉
        tid = self.new_ticket()
        self.wait(lambda: self.state(tid) == "idle" and tid not in self.sched.running, self.sched)
        self.core.send_followup(self.con, tid, "om_2", "接着做 [[fake:ready]]")
        stale = self.core.get(self.con, tid)
        self.core.restart(self.con, tid)
        new = self.core.get(self.con, tid)["session_id"]
        self.assertNotEqual(stale["session_id"], new)
        self.assertTrue(self.sched.start(stale))
        self.assertEqual(self.sched.running[tid].session_id, new)
        self.wait(lambda: tid not in self.sched.running and self.state(tid) == "idle", self.sched)
        argv = self.argv_log(tid)[-1]["argv"]
        self.assertNotIn("--resume", argv)
        self.assertEqual(argv[argv.index("--session-id") + 1], new)
        self.assertEqual(self.core.last_report(self.con, tid)["status"], "ready")
        self.assertFalse(self.con.execute("SELECT 1 FROM inputs WHERE ticket_id=? AND status='pending'",
                                          (tid,)).fetchone())

    def test_late_init_from_old_session_does_not_touch_new_session(self):  # T0140
        from ticketd.scheduler import Running
        tid = self.new_ticket()
        self.core.touch(self.con, tid, session_id="new-sid", session_started=0)
        r = Running(None, tid, self.core.get(self.con, tid)["workdir"], [], 0, 0, 0, "claude", "old-sid")
        self.sched._on_event(r, {"type": "system", "subtype": "init", "session_id": "old-sid"})
        t = self.core.get(self.con, tid)
        self.assertEqual((t["session_id"], t["session_started"]), ("new-sid", 0))

    def test_missing_session_switches_to_new_session_and_keeps_followup(self):  # T0140
        tid = self.new_ticket()
        self.wait(lambda: self.state(tid) == "idle", self.sched)
        t = self.core.get(self.con, tid)
        with open(os.path.join(t["workdir"], ".lost_sessions"), "w") as f:
            f.write(t["session_id"])
        self.core.send_followup(self.con, tid, "om_2", "执行 [[fake:ready]]")
        self.wait(lambda: len(self.argv_log(tid)) == 3 and self.state(tid) == "idle"
                  and tid not in self.sched.running, self.sched)
        third = self.argv_log(tid)[2]
        self.assertIn("--session-id", third["argv"])
        self.assertNotEqual(third["argv"][third["argv"].index("--session-id") + 1], t["session_id"])
        self.assertIn("找不到了", third["card"])
        self.assertIn("执行", third["card"])  # 用户的消息原样交给新会话，没被吞掉
        self.assertEqual(self.core.last_report(self.con, tid)["status"], "ready")
        self.assertFalse(self.con.execute("SELECT 1 FROM reports WHERE ticket_id=? AND status='failed'",
                                          (tid,)).fetchone())
        self.assertIn("session_lost", self._events(tid))
        self.assertIn("session_lost", [r["outcome"] for r in self.con.execute(
            "SELECT outcome FROM rounds WHERE ticket_id=?", (tid,))])  # 不记成用户停止

    def test_missing_session_again_fails_instead_of_looping(self):  # T0140 审查：本机存不住会话时不无限换
        tid = self.new_ticket()
        self.wait(lambda: self.state(tid) == "idle", self.sched)
        wd = self.core.get(self.con, tid)["workdir"]
        self.core.touch(self.con, tid, session_id="lost-1")
        with open(os.path.join(wd, ".lost_sessions"), "w") as f:
            f.write("lost-1")
        self.core.add_input(self.con, tid, "session_lost", "上一次自动换的会话")  # 用户上次说话以来已经换过一次
        self.core.send_followup(self.con, tid, "om_2", "继续 [[fake:ready]]")
        self.con.execute("UPDATE inputs SET created_at=0 WHERE ticket_id=? AND kind='followup'", (tid,))
        self.con.execute("UPDATE inputs SET id=id+1000 WHERE ticket_id=? AND kind='session_lost'", (tid,))
        self.wait(lambda: self.state(tid) == "failed" and tid not in self.sched.running, self.sched)
        self.assertIn("又找不到了", self.core.last_report(self.con, tid)["summary"])
        self.assertEqual(len(self.argv_log(tid)), 2)

    def test_stopped_process_leftover_report_is_discarded(self):  # T0140 审查
        tid = self.new_ticket(request="[[fake:sleep]]")
        self.wait(lambda: self.core.get(self.con, tid)["session_started"] == 1, self.sched)
        wd = self.core.get(self.con, tid)["workdir"]
        self.core.stop(self.con, tid)
        os.makedirs(os.path.join(wd, ".reports"), exist_ok=True)
        with open(os.path.join(wd, ".reports", "late.json"), "w") as f:
            json.dump({"status": "ready", "summary": "旧进程的汇报"}, f)
        self.wait(lambda: tid not in self.sched.running, self.sched)
        self.assertTrue(os.path.exists(os.path.join(wd, ".reports", "late.json.bad")))
        self.assertIsNone(self.core.last_report(self.con, tid))

    def test_missing_session_on_compaction_switches_too(self):  # T0140：01:42 先跑的是压缩轮
        os.environ["FAKE_CTX"] = "200000"
        os.environ["TICKETD_COMPACT_TOKENS"] = "150000"
        tid = self.new_ticket()
        self.wait(lambda: self.state(tid) == "idle", self.sched)
        t = self.core.get(self.con, tid)
        with open(os.path.join(t["workdir"], ".lost_sessions"), "w") as f:
            f.write(t["session_id"])
        os.environ["FAKE_CTX"] = "100"
        self.core.send_followup(self.con, tid, "om_2", "再改一下 [[fake:ready]]")
        self.wait(lambda: len(self.argv_log(tid)) == 3 and self.state(tid) == "idle"
                  and tid not in self.sched.running, self.sched)
        calls = self.argv_log(tid)
        self.assertTrue(calls[1]["argv"][-1].startswith("/compact"))
        self.assertIn("--session-id", calls[2]["argv"])
        self.assertIn("再改一下", calls[2]["card"])
        self.assertEqual(self.core.last_report(self.con, tid)["status"], "ready")

    def test_balance_error_fails_with_reason_and_no_retry(self):
        tid = self.new_ticket(request="[[fake:balance]]")
        self.wait(lambda: self.state(tid) == "failed", self.sched)
        rep = self.core.last_report(self.con, tid)
        self.assertEqual(rep["status"], "failed")
        self.assertTrue(rep["summary"].startswith("模型接口余额不足"))
        self.assertIn("403 insufficient balance", rep["summary"])
        self.assertIn("继续", rep["ask"])
        self.assertEqual(len(self.argv_log(tid)), 1)  # 账户级故障不重试
        self.assertEqual(self.core.get(self.con, tid)["retries"], 0)

    def test_client_error_failure_suggests_fresh_session(self):  # issue #14
        tid = self.new_ticket(request="[[fake:poison]]")
        self.wait(lambda: self.state(tid) == "failed", self.sched)
        rep = self.core.last_report(self.con, tid)
        self.assertIn("换新会话重来 %s" % tid, rep["ask"])
        self.assertEqual(len(self.argv_log(tid)), 1)

    def test_restart_runs_new_session_with_original_request(self):  # issue #14
        tid = self.new_ticket(request="[[fake:noreport]] 原话在这")
        self.wait(lambda: self.state(tid) == "failed", self.sched)
        self.core.send_followup(self.con, tid, "om_2", "追问一句 [[fake:ready]]")
        self.wait(lambda: self.state(tid) == "idle", self.sched)
        self.core.restart(self.con, tid)
        self.wait(lambda: len(self.argv_log(tid)) == 3, self.sched)
        self.wait(lambda: self.state(tid) == "idle", self.sched)
        third = self.argv_log(tid)[2]
        self.assertIn("--session-id", third["argv"])
        self.assertIn("原话在这", third["card"])
        self.assertIn("换了新会话", third["card"])
        self.assertIn("追问一句", third["card"])

    def _outbox_texts(self):
        return [r["text"] for r in self.con.execute("SELECT text FROM outbox ORDER BY id")]

    def test_balance_outage_waits_then_resumes_automatically(self):
        os.environ["TICKETD_OUTAGE_RETRY_HOURS"] = "24"
        os.environ["TICKETD_OUTAGE_RETRY_EVERY"] = "3600"
        tid = self.new_ticket(request="[[fake:balance_until_marker]]")
        self.wait(lambda: self.core.get(self.con, tid)["outage_since"] is not None, self.sched)
        t = self.core.get(self.con, tid)
        self.assertEqual(t["state"], "idle")
        self.assertGreater(t["retry_at"], time.time() + 3000)
        rep = self.core.last_report(self.con, tid)
        self.assertEqual(rep["status"], "waiting")
        self.assertIn("模型接口余额不足", rep["summary"])
        self.assertIn("会自动接着做", rep["ask"])
        n = len(self._outbox_texts())
        # 到点自动重试，还是余额不足：不再推消息
        self.con.execute("UPDATE tickets SET retry_at=0 WHERE id=?", (tid,))
        self.wait(lambda: len(self.argv_log(tid)) == 2 and tid not in self.sched.running
                  and self.state(tid) == "idle", self.sched)
        self.assertEqual(len(self._outbox_texts()), n)
        self.assertEqual(self.core.get(self.con, tid)["outage_since"], t["outage_since"])
        # 用户充值后，下一次自动重试接着做完
        open(os.path.join(t["workdir"], ".topped_up"), "w").close()
        self.con.execute("UPDATE tickets SET retry_at=0 WHERE id=?", (tid,))
        self.wait(lambda: self.core.last_report(self.con, tid)["status"] == "ready", self.sched)
        self.wait(lambda: self.state(tid) == "idle" and tid not in self.sched.running, self.sched)
        t = self.core.get(self.con, tid)
        self.assertIsNone(t["outage_since"])
        self.assertEqual(t["retries"], 0)
        self.assertIn("上一轮因网络或模型接口临时故障中断", self.argv_log(tid)[-1]["card"])

    def test_network_outage_after_short_retries_waits_quietly(self):
        os.environ["TICKETD_OUTAGE_RETRY_HOURS"] = "24"
        os.environ["TICKETD_OUTAGE_RETRY_EVERY"] = "3600"
        tid = self.new_ticket(request="[[fake:transient]]")
        self.wait(lambda: self.core.get(self.con, tid)["outage_since"] is not None, self.sched)
        self.assertEqual(len(self.argv_log(tid)), 4)  # 首次 + 3 次短重试
        rep = self.core.last_report(self.con, tid)
        self.assertEqual(rep["status"], "waiting")
        self.assertIn("恢复后会自动接着做", rep["summary"])
        self.assertIsNone(rep["ask"])
        self.assertEqual(self.state(tid), "idle")

    def test_outage_gives_up_after_limit(self):
        os.environ["TICKETD_OUTAGE_RETRY_HOURS"] = "1"
        tid = self.new_ticket(request="[[fake:balance]]")
        self.wait(lambda: self.core.get(self.con, tid)["outage_since"] is not None, self.sched)
        self.con.execute("UPDATE tickets SET retry_at=0, outage_since=? WHERE id=?", (time.time() - 7200, tid))
        self.wait(lambda: self.state(tid) == "failed", self.sched)
        t = self.core.get(self.con, tid)
        self.assertIsNone(t["outage_since"])
        rep = self.core.last_report(self.con, tid)
        self.assertEqual(rep["status"], "failed")
        self.assertIn("继续", rep["ask"])

    def test_outage_expiry_halts_until_user_says_continue(self):  # 外部评测 P1
        os.environ["TICKETD_OUTAGE_RETRY_HOURS"] = "1"
        tid = self.new_ticket(request="[[fake:balance]]")
        self.wait(lambda: self.core.get(self.con, tid)["outage_since"] is not None, self.sched)
        self.con.execute("UPDATE tickets SET retry_at=0, outage_since=? WHERE id=?", (time.time() - 7200, tid))
        self.wait(lambda: self.state(tid) == "failed" and tid not in self.sched.running, self.sched)
        n = len(self.argv_log(tid))
        self.assertEqual(self.core.get(self.con, tid)["auto_halted"], 1)
        for _ in range(5):
            self.sched.tick()
        self.assertEqual(len(self.argv_log(tid)), n)  # 留着的输入不会让调度器再选中它
        self.core.send_followup(self.con, tid, "om_2", "继续 [[fake:ready]]")
        self.wait(lambda: self.core.last_report(self.con, tid)["status"] == "ready", self.sched)

    def test_followup_during_outage_runs_now(self):
        os.environ["TICKETD_OUTAGE_RETRY_HOURS"] = "24"
        os.environ["TICKETD_OUTAGE_RETRY_EVERY"] = "3600"
        tid = self.new_ticket(request="[[fake:balance]]")
        self.wait(lambda: self.core.get(self.con, tid)["outage_since"] is not None, self.sched)
        self.core.send_followup(self.con, tid, "om_2", "继续 [[fake:ready]]")
        self.assertIsNone(self.core.get(self.con, tid)["outage_since"])
        self.wait(lambda: self.core.last_report(self.con, tid)["status"] == "ready", self.sched)

    def test_net_grant_lands_in_next_round_settings(self):  # issue #20
        import json as _json
        from ticketd import config
        tid = self.new_ticket()
        self.wait(lambda: self.state(tid) == "idle", self.sched)
        path = config.settings_dir() / ("%s.json" % tid)
        self.assertNotIn("allowLocalBinding", _json.loads(path.read_text())["sandbox"]["network"])
        self.core.grant_net(self.con, tid, local=True)
        self.wait(lambda: len(self.argv_log(tid)) == 2, self.sched)
        self.wait(lambda: self.state(tid) == "idle", self.sched)
        self.assertIs(_json.loads(path.read_text())["sandbox"]["network"]["allowLocalBinding"], True)
        self.assertIn("用户已授权本机网络", self.argv_log(tid)[1]["card"])

    def _fast_stall(self, interrupt="2", abort="100"):
        from ticketd import scheduler
        os.environ.update({"TICKETD_STALL_SECONDS": "1", "TICKETD_STALL_INTERRUPT": interrupt,
                           "TICKETD_STALL_ABORT": abort})
        orig = scheduler.STALL_SAMPLE
        scheduler.STALL_SAMPLE = 0.2
        self.addCleanup(setattr, scheduler, "STALL_SAMPLE", orig)

    def _log(self, tid):
        with open(os.path.join(self.core.get(self.con, tid)["workdir"], "过程.log"), encoding="utf-8") as f:
            return f.read()

    def test_stalled_tool_is_interrupted_and_worker_continues(self):  # issue #16
        self._fast_stall()
        tid = self.new_ticket(request="[[fake:hang_tool]]")
        self.child_marker(tid)
        self.wait(lambda: self.core.last_report(self.con, tid) is not None, self.sched, timeout=30)
        rep = self.core.last_report(self.con, tid)
        self.assertEqual(rep["status"], "blocked")
        self.assertIn("卡住被中断", rep["summary"])  # worker 收到工具报错后自己交了汇报：会话和上下文都在
        self.assertIn("已结束这次命令的 1 个进程", self._log(tid))
        self.wait(lambda: self.state(tid) == "idle", self.sched)

    def test_busy_command_is_not_interrupted(self):
        self._fast_stall()
        os.environ["FAKE_BUSY_SECONDS"] = "5"
        tid = self.new_ticket(request="[[fake:busy_tool]]")
        self.child_marker(tid)
        self.wait(lambda: self.core.last_report(self.con, tid) is not None, self.sched, timeout=30)
        self.assertEqual(self.core.last_report(self.con, tid)["summary"], "慢命令跑完了")
        log = self._log(tid)
        self.assertIn("还在消耗 CPU", log)
        self.assertNotIn("已结束这次命令", log)

    def test_no_progress_aborts_round_as_blocked(self):
        self._fast_stall(interrupt="2", abort="4")
        tid = self.new_ticket(request="[[fake:stall]]")  # 没有子进程：模型自己卡住，中断不了，只能中止
        self.wait(lambda: self.core.last_report(self.con, tid) is not None, self.sched, timeout=30)
        rep = self.core.last_report(self.con, tid)
        self.assertEqual(rep["status"], "blocked")
        self.assertIn("没有进展，已中止这一轮", rep["summary"])
        self.assertIn("继续", rep["ask"])
        self.wait(lambda: self.state(tid) == "idle", self.sched)
        self.assertIn("没有找到可中断的命令进程", self._log(tid))

    def test_transient_retry_then_ready(self):
        tid = self.new_ticket(request="[[fake:transient_once]]")
        self.wait(lambda: self.state(tid) == "idle" and self.core.last_report(self.con, tid) is not None,
                  self.sched)
        self.assertEqual(self.core.last_report(self.con, tid)["summary"], "重试后完成")
        self.assertEqual(len(self.argv_log(tid)), 2)

    def test_transient_gives_up(self):
        tid = self.new_ticket(request="[[fake:transient]]")
        self.wait(lambda: self.state(tid) == "failed", self.sched)
        self.assertEqual(len(self.argv_log(tid)), 4)  # 首次 + 3 次重试

    def test_timeout_reports_blocked(self):
        os.environ["TICKETD_TURN_TIMEOUT"] = "1"
        tid = self.new_ticket(request="[[fake:sleep]]")
        self.wait(lambda: self.core.last_report(self.con, tid) is not None, self.sched)
        rep = self.core.last_report(self.con, tid)
        self.assertEqual(rep["status"], "blocked")
        self.assertIn("已中止", rep["summary"])
        self.wait(lambda: self.state(tid) == "idle", self.sched)

    def test_stop_kills_running_worker(self):
        tid = self.new_ticket(request="[[fake:sleep]]")
        self.sched.tick()
        self.assertEqual(self.state(tid), "running")
        self.core.stop(self.con, tid)
        self.wait(lambda: tid not in self.sched.running, self.sched)
        self.assertEqual(self.state(tid), "stopped")
        self.assertIsNone(self.core.last_report(self.con, tid))

    def test_hold_queues_until_release(self):
        tid = self.new_ticket(request="[[fake:sleep]]")
        self.sched.tick()
        self.core.hold(self.con, tid)
        self.wait(lambda: tid not in self.sched.running, self.sched)
        self.core.send_followup(self.con, tid, "om_2", "换个做法 [[fake:ready]]")
        for _ in range(5):
            self.sched.tick()
        self.assertEqual(self.state(tid), "held")
        self.core.release(self.con, tid)
        self.wait(lambda: self.core.last_report(self.con, tid) is not None, self.sched)
        card = self.argv_log(tid)[-1]["card"]
        self.assertIn("用户已放开暂停", card)
        self.assertIn("换个做法", card)

    def test_recover_running_ticket(self):
        tid = self.new_ticket()
        self.con.execute("UPDATE tickets SET state='running', pid=NULL WHERE id=?", (tid,))
        self.sched.recover()
        self.assertEqual(self.state(tid), "idle")
        self.wait(lambda: self.core.last_report(self.con, tid) is not None, self.sched)
        card = self.argv_log(tid)[0]["card"]
        self.assertIn("服务重启打断了上一轮", card)
        self.assertIn("# 工单 T0001", card)  # 会话从未建立过，所以要带上原始任务

    # ---------- 平台路线图 P0-7：本轮已交终态汇报的，重启后不再多跑一轮 ----------
    def _recovery_inputs(self, tid):
        return self.con.execute("SELECT COUNT(*) FROM inputs WHERE ticket_id=? AND kind='recovery'",
                                (tid,)).fetchone()[0]

    def _running_round(self, tid):
        from ticketd import db
        self.con.execute("UPDATE tickets SET state='running', pid=NULL, started_at=? WHERE id=?", (db.now() - 5, tid))
        self.con.execute("UPDATE inputs SET status='delivered' WHERE ticket_id=?", (tid,))  # 这一轮已经领走了输入

    def test_recover_after_final_report_in_db(self):
        tid = self.new_ticket()
        self._running_round(tid)
        self.core.add_report(self.con, tid, "ready", "做好了")
        self.sched.recover()
        self.assertEqual(self.state(tid), "idle")
        self.assertEqual(self._recovery_inputs(tid), 0)
        for _ in range(3):
            self.sched.tick()
        self.assertNotIn(tid, self.sched.running)
        self.assertEqual(self.con.execute("SELECT COUNT(*) FROM reports WHERE ticket_id=?", (tid,)).fetchone()[0], 1)

    def test_recover_after_final_report_in_spool(self):
        from pathlib import Path
        tid = self.new_ticket()
        self._running_round(tid)
        t = self.core.get(self.con, tid)
        self.core.write_spool(str(Path(t["workdir"]) / ".reports"), "failed", "没做成")
        self.sched.recover()
        self.assertEqual(self.state(tid), "failed")
        self.assertEqual(self._recovery_inputs(tid), 0)

    def test_recover_ignores_final_report_of_earlier_round(self):
        from ticketd import db
        tid = self.new_ticket()
        self.core.add_report(self.con, tid, "ready", "上一轮的结果")
        self.con.execute("UPDATE reports SET created_at=created_at-100 WHERE ticket_id=?", (tid,))
        self._running_round(tid)
        self.core.add_report(self.con, tid, "progress", "这一轮做到一半")
        self.sched.recover()
        self.assertEqual(self.state(tid), "idle")
        self.assertEqual(self._recovery_inputs(tid), 1)

    # ---------- 偏差 D2：停止/暂停不能被调度器覆盖 ----------
    def test_stop_during_launch_is_not_overwritten(self):
        import subprocess
        from unittest import mock
        from ticketd import db, scheduler
        tid = self.new_ticket(request="[[fake:sleep]]")
        real_popen = subprocess.Popen
        con2 = db.connect()
        fired = []

        def racing_popen(*a, **kw):
            if not fired:
                fired.append(1)
                self.core.stop(con2, tid)  # 用户在 Popen 前一刻停止
            return real_popen(*a, **kw)

        try:
            with mock.patch.object(scheduler.subprocess, "Popen", racing_popen):
                self.sched.tick()
        finally:
            con2.close()
        self.assertEqual(self.state(tid), "stopped")
        proc = self.sched.running[tid].proc
        self.wait(lambda: tid not in self.sched.running, self.sched)
        self.assertEqual(self.state(tid), "stopped")
        self.assertIsNotNone(proc.returncode)
        self.assertNotEqual(proc.returncode, 0)
        self.assertIsNone(self.core.last_report(self.con, tid))

    def test_stop_during_reap_is_not_overwritten(self):
        from unittest import mock
        from ticketd import db, scheduler
        tid = self.new_ticket()
        self.sched.tick()
        self.assertEqual(self.state(tid), "running")
        self.sched.running[tid].proc.wait(timeout=20)
        real_ingest = self.core.ingest_spool
        con2 = db.connect()

        def racing_ingest(*a, **kw):
            self.core.stop(con2, tid)  # 用户在收割途中停止
            return real_ingest(*a, **kw)

        try:
            with mock.patch.object(scheduler.core, "ingest_spool", racing_ingest):
                self.wait(lambda: tid not in self.sched.running, self.sched)
        finally:
            con2.close()
        self.assertEqual(self.state(tid), "stopped")
        self.assertIsNone(self.core.get(self.con, tid)["pid"])

    # ---------- 偏差 D3：单个坏事件不能打断 tick ----------
    def test_odd_assistant_event_does_not_raise(self):
        from ticketd.scheduler import Running
        tid = self.new_ticket()
        r = Running(None, tid, self.core.get(self.con, tid)["workdir"], [], 0, 0, 0)
        self.sched._on_event(r, {"type": "assistant", "message": {"content": "str"}})
        self.sched._on_event(r, {"type": "assistant", "message": "str"})
        self.sched._on_event(r, {"type": "assistant", "message": {"content": ["x", 1, None]}})

    def test_event_handler_error_is_logged_and_skipped(self):
        from unittest import mock
        tid = self.new_ticket()
        real = self.sched._on_event

        def flaky(r, ev):
            if ev.get("type") == "system":
                raise RuntimeError("boom")
            return real(r, ev)

        with mock.patch.object(self.sched, "_on_event", flaky):
            self.wait(lambda: self.state(tid) == "idle", self.sched)
        self.assertEqual(self.core.last_report(self.con, tid)["status"], "ready")
        log = open(os.path.join(self.core.get(self.con, tid)["workdir"], "过程.log"), encoding="utf-8").read()
        self.assertIn("事件处理出错：RuntimeError('boom')", log)

    # ---------- 评审修复 F1：异常边界 ----------
    def test_start_failure_after_tx_marks_failed_and_releases_locks(self):
        from unittest import mock
        from ticketd import scheduler
        proj = self.tmp / "proj"
        proj.mkdir()
        tid = self.new_ticket(grant_paths=[str(proj)])
        with mock.patch.object(scheduler.config, "prompt_file", lambda: self.tmp / "missing.md"):
            self.sched.tick()
        self.assertEqual(self.state(tid), "failed")
        self.assertEqual(self.core.last_report(self.con, tid)["status"], "failed")
        self.assertIn("无法启动 worker", self.core.last_report(self.con, tid)["summary"])
        self.assertIsNone(self.con.execute("SELECT * FROM locks").fetchone())
        self.assertNotIn(tid, self.sched.running)

    # ---------- 外部评测 P1：worker 没起来时输入不能算已投递 ----------
    def _pending_texts(self, tid):
        return [r["text"] for r in self.con.execute(
            "SELECT text FROM inputs WHERE ticket_id=? AND status='pending' ORDER BY id", (tid,))]

    def test_popen_failure_keeps_followup_pending_and_halts(self):
        import subprocess
        from unittest import mock
        from ticketd import scheduler
        tid = self.new_ticket()
        self.wait(lambda: self.state(tid) == "idle" and tid not in self.sched.running, self.sched)
        self.core.send_followup(self.con, tid, "om_2", "追问原话 [[fake:ready]]")
        with mock.patch.object(scheduler.subprocess, "Popen", side_effect=OSError("注入：起不来")):
            self.sched.tick()
            self.assertEqual(self.state(tid), "failed")
            self.assertEqual(self._pending_texts(tid), ["追问原话 [[fake:ready]]"])
            self.assertEqual(self.core.get(self.con, tid)["auto_halted"], 1)
            n = len(self.con.execute("SELECT * FROM reports WHERE ticket_id=?", (tid,)).fetchall())
            for _ in range(3):  # 停止自动调度：不会每个 tick 再起一次、再报一次失败
                self.sched.tick()
            self.assertEqual(len(self.con.execute("SELECT * FROM reports WHERE ticket_id=?", (tid,)).fetchall()), n)
        self.assertIn("继续", self.core.last_report(self.con, tid)["ask"])
        self.assertEqual(len(self.argv_log(tid)), 1)
        # 用户回复「继续」：原追问和新追问一起进任务卡
        self.core.send_followup(self.con, tid, "om_3", "继续")
        self.wait(lambda: len(self.argv_log(tid)) == 2 and self.state(tid) == "idle"
                  and tid not in self.sched.running, self.sched)
        card = self.argv_log(tid)[1]["card"]
        self.assertIn("追问原话", card)
        self.assertIn("继续", card)
        self.assertEqual(self._pending_texts(tid), [])

    def test_failure_after_popen_kills_worker_and_keeps_inputs(self):
        from unittest import mock
        from ticketd import scheduler
        tid = self.new_ticket(request="[[fake:sleep]] 原话")
        real = scheduler.core.expire_pending_runs
        calls = []

        def boom(con, t):
            calls.append(1)
            raise RuntimeError("注入：进程起来之后记库失败")

        with mock.patch.object(scheduler.core, "expire_pending_runs", boom):
            self.sched.tick()
        self.assertEqual(calls, [1])
        self.assertNotIn(tid, self.sched.running)
        self.assertEqual(self.state(tid), "failed")
        self.assertEqual(self.core.get(self.con, tid)["auto_halted"], 1)
        self.assertEqual(self._pending_texts(tid), ["[[fake:sleep]] 原话"])  # 整个事务回滚，任务卡没算投递
        self.assertIsNone(self.con.execute("SELECT * FROM locks").fetchone())
        self.assertIs(scheduler.core.expire_pending_runs, real)

    def test_grant_or_restart_clears_auto_halt(self):
        tid = self.new_ticket()
        self.con.execute("UPDATE tickets SET state='failed', auto_halted=1 WHERE id=?", (tid,))
        self.sched.tick()
        self.assertNotIn(tid, self.sched.running)
        proj = self.tmp / "proj"
        proj.mkdir()
        self.core.grant(self.con, tid, str(proj))
        self.assertEqual(self.core.get(self.con, tid)["auto_halted"], 0)
        self.core.touch(self.con, tid, auto_halted=1)
        self.core.restart(self.con, tid)
        self.assertEqual(self.core.get(self.con, tid)["auto_halted"], 0)

    def test_bad_workdir_does_not_block_other_tickets(self):
        blocker = self.tmp / "afile"
        blocker.write_text("x")
        bad = self.new_ticket(message="om_a")
        self.core.touch(self.con, bad, workdir=str(blocker / "sub"))
        good = self.new_ticket(request="[[fake:sleep]]", message="om_b")
        self.sched.tick()
        self.assertEqual(self.state(good), "running")
        self.assertNotIn(bad, self.sched.running)

    def test_watch_error_does_not_skip_other_tickets_or_launch(self):
        from unittest import mock
        a = self.new_ticket(request="[[fake:sleep]]", message="om_a")
        self.sched.tick()
        self.assertIn(a, self.sched.running)
        b = self.new_ticket(request="[[fake:sleep]]", message="om_b")
        real = self.sched._watch

        def boom(tid):
            if tid == a:
                raise RuntimeError("watch boom")
            return real(tid)

        with mock.patch.object(self.sched, "_watch", boom):
            self.sched.tick()
        self.assertEqual(self.state(b), "running")

    def test_reap_error_marks_failed_and_releases_locks(self):
        from unittest import mock
        from ticketd import scheduler
        proj = self.tmp / "proj"
        proj.mkdir()
        tid = self.new_ticket(grant_paths=[str(proj)])
        self.sched.tick()
        self.sched.running[tid].proc.wait(timeout=20)

        def boom(*a, **kw):
            raise RuntimeError("ingest boom")

        with mock.patch.object(scheduler.core, "ingest_spool", boom):
            self.sched.tick()
        self.assertNotIn(tid, self.sched.running)
        self.assertEqual(self.state(tid), "failed")
        self.assertIsNone(self.con.execute("SELECT * FROM locks").fetchone())
        rep = self.core.last_report(self.con, tid)
        self.assertEqual(rep["status"], "failed")
        self.assertIn("ticketd 内部错误", rep["summary"])

    # ---------- 评审修复 F2：整组进程 ----------
    def _wait_gone(self, pid, timeout=5):
        import time
        from ticketd import procs

        def alive():
            try:
                os.kill(pid, 0)
            except ProcessLookupError:
                return False
            return not procs.is_gone(pid)

        end = time.time() + timeout
        while alive() and time.time() < end:
            time.sleep(0.1)
        return not alive()

    def test_normal_exit_cleans_up_process_group(self):
        tid = self.new_ticket(request="[[fake:ready_child]]")
        marker = self.child_marker(tid)
        self.wait(lambda: self.state(tid) == "idle", self.sched)
        self.assertEqual(self.core.last_report(self.con, tid)["summary"], "留下了后台进程")
        child = int(open(marker).read())
        self.assertTrue(self._wait_gone(child))

    def test_stop_kills_whole_process_group(self):
        import time
        from ticketd import procs
        tid = self.new_ticket(request="[[fake:sleep_child]]")
        marker = self.child_marker(tid)
        self.wait(lambda: self.state(tid) == "running" and os.path.exists(marker)
                  and open(marker).read().strip() != "", self.sched)
        child = int(open(marker).read())
        self.core.stop(self.con, tid)
        self.wait(lambda: tid not in self.sched.running, self.sched)

        def alive(pid):
            try:
                os.kill(pid, 0)
            except ProcessLookupError:
                return False
            return not procs.is_gone(pid)

        end = time.time() + 5
        while alive(child) and time.time() < end:
            time.sleep(0.1)
        self.assertFalse(alive(child))

    # ---------- 评审修复 F3：工单目录里不跟随链接、不阻塞 ----------
    def _plant(self, tid, name, kind):
        wd = self.core.get(self.con, tid)["workdir"]
        os.makedirs(wd, exist_ok=True)
        victim = self.tmp / ("victim-" + name.strip("."))
        victim.write_text("ORIGINAL", encoding="utf-8")
        if kind == "symlink":
            os.symlink(str(victim), os.path.join(wd, name))
        else:
            os.mkfifo(os.path.join(wd, name))
        return victim

    def test_symlinked_log_is_not_followed(self):
        tid = self.new_ticket()
        victim = self._plant(tid, "过程.log", "symlink")
        self.wait(lambda: self.state(tid) == "idle", self.sched)
        self.assertEqual(self.core.last_report(self.con, tid)["status"], "ready")
        self.assertEqual(victim.read_text(encoding="utf-8"), "ORIGINAL")

    def test_symlinked_stream_is_not_followed(self):
        tid = self.new_ticket()
        victim = self._plant(tid, ".stream.jsonl", "symlink")
        self.wait(lambda: self.state(tid) in ("idle", "failed") and tid not in self.sched.running, self.sched)
        self.assertEqual(victim.read_text(encoding="utf-8"), "ORIGINAL")

    def test_fifo_stderr_does_not_hang(self):
        import time
        tid = self.new_ticket()
        self._plant(tid, ".stderr.log", "fifo")
        t0 = time.time()
        self.sched.tick()
        self.assertLess(time.time() - t0, 5)
        self.assertEqual(self.state(tid), "failed")
        self.assertNotIn(tid, self.sched.running)

    # ---------- 评审修复 F4：单调时钟 ----------
    def test_running_uses_monotonic_clock(self):
        import time
        tid = self.new_ticket(request="[[fake:sleep]]")
        self.sched.tick()
        self.assertLess(abs(self.sched.running[tid].started - time.monotonic()), 5)

    # ---------- 脱离进程组的残留进程：按环境变量标记清理 ----------
    def _wait_child(self, marker):
        self.wait(lambda: os.path.exists(marker) and open(marker).read().strip() != "", self.sched)
        return int(open(marker).read())

    def test_stop_sweeps_session_escaped_orphan(self):
        tid = self.new_ticket(request="[[fake:orphan]]")
        marker = self.child_marker(tid)
        child = self._wait_child(marker)
        self.assertEqual(self.state(tid), "running")
        self.core.stop(self.con, tid)
        self.wait(lambda: tid not in self.sched.running, self.sched)
        self.assertTrue(self._wait_gone(child))
        log = open(os.path.join(self.core.get(self.con, tid)["workdir"], "过程.log"), encoding="utf-8").read()
        self.assertIn("清理残留进程", log)

    def test_normal_exit_sweeps_session_escaped_orphan(self):
        tid = self.new_ticket(request="[[fake:orphan_ready]]")
        marker = self.child_marker(tid)
        self.wait(lambda: self.state(tid) == "idle", self.sched)
        self.assertEqual(self.core.last_report(self.con, tid)["summary"], "留下了脱组进程")
        self.assertTrue(self._wait_gone(int(open(marker).read())))

    def test_recover_sweeps_session_escaped_orphan(self):
        from ticketd.scheduler import Scheduler
        tid = self.new_ticket(request="[[fake:orphan]]")
        marker = self.child_marker(tid)
        child = self._wait_child(marker)
        Scheduler(self.con).recover()  # 模拟守护进程重启：新实例不认识正在跑的 worker
        self.assertTrue(self._wait_gone(child))

    def test_sweep_matches_exact_spool_only(self):
        import subprocess
        from ticketd.scheduler import _sweep_orphans
        spool = str(self.tmp / "w" / ".reports")
        env = dict(os.environ)
        procs = []
        try:
            for val in (spool, spool + "2"):
                env["TICKETD_SPOOL"] = val
                procs.append(subprocess.Popen(SLEEPER, env=dict(env)))
            import time
            time.sleep(0.2)
            self.assertEqual(_sweep_orphans(spool, 15), 1)
            procs[0].wait(timeout=5)
            self.assertIsNone(procs[1].poll())
        finally:
            for p in procs:
                if p.poll() is None:
                    p.kill()
                    p.wait()

    def test_sweep_handles_non_ascii_spool_without_locale(self):
        import subprocess
        import time
        from ticketd.scheduler import _sweep_orphans
        spool = str(self.tmp / "工单 x" / "T0001-测试" / ".reports")
        saved = {k: os.environ.pop(k) for k in ("LANG", "LC_ALL", "LC_CTYPE") if k in os.environ}
        proc = subprocess.Popen(SLEEPER, env=dict(os.environ, TICKETD_SPOOL=spool))
        try:
            time.sleep(0.2)
            self.assertEqual(_sweep_orphans(spool, 15), 1)
            proc.wait(timeout=5)
        finally:
            os.environ.update(saved)
            if proc.poll() is None:
                proc.kill()
                proc.wait()

    # ---------- 环境变量看不到时（系统自带程序）：按目录清理被收养的进程 ----------
    def _orphan_in(self, cwd):
        """在 cwd 里起一个 /bin/sleep，父 shell 立即退出：它被 launchd（Linux：init 或 subreaper）收养、没有控制终端。"""
        import subprocess
        os.makedirs(cwd, exist_ok=True)
        out = subprocess.run(["/bin/sh", "-c", "/bin/sleep 60 >/dev/null 2>&1 </dev/null & echo $!"], cwd=cwd,
                             capture_output=True, text=True, start_new_session=True).stdout
        pid = int(out.strip())
        self.addCleanup(self._kill_quiet, pid)
        return pid

    @staticmethod
    def _kill_quiet(pid):
        try:
            os.kill(pid, 9)
        except (ProcessLookupError, PermissionError):
            pass

    def _wait_reparented(self, pid):
        import time
        from ticketd import procs
        for _ in range(100):
            if pid in procs.scan(str(self.tmp / "no-such-spool"))[1]:
                return
            time.sleep(0.05)
        self.fail("进程 %d 没有被 launchd / init 收养" % pid)

    def test_sweep_by_cwd_catches_adopted_system_binary(self):
        from ticketd.scheduler import _sweep_orphans
        wd = self.tmp / "工单 x" / "T0001-测试"
        inside = self._orphan_in(str(wd / "sub"))
        sibling = self._orphan_in(str(self.tmp / "工单 x" / "T0001-测试2"))
        self._wait_reparented(inside)
        self._wait_reparented(sibling)
        self.assertEqual(_sweep_orphans(str(wd / ".reports"), 15), 1)
        self.assertTrue(self._wait_gone(inside))
        os.kill(sibling, 0)  # 相邻目录前缀相同，也不能误杀

    def test_sweep_by_cwd_skips_process_with_live_parent(self):
        import subprocess
        from ticketd.scheduler import _sweep_orphans
        wd = self.tmp / "w"
        os.makedirs(wd)
        proc = subprocess.Popen(["/bin/sleep", "60"], cwd=str(wd), start_new_session=True)
        try:
            self.assertEqual(_sweep_orphans(str(wd / ".reports"), 15), 0)
            self.assertIsNone(proc.poll())
        finally:
            proc.kill()
            proc.wait()
