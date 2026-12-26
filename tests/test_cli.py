from __future__ import annotations

import os
import subprocess
import sys
import time
from pathlib import Path

from helpers import REPO, TicketdTestCase

TICKET = str(REPO / "bin" / "ticket")


class CliTest(TicketdTestCase):
    def setUp(self):
        super().setUp()
        from ticketd import config
        config.heartbeat_path().parent.mkdir(parents=True, exist_ok=True)
        config.heartbeat_path().touch()

    def run_cli(self, *args, env=None):
        e = dict(os.environ)
        e.update(env or {})
        return subprocess.run([TICKET] + list(args), capture_output=True, text=True, env=e)

    def test_lookup_does_not_load_unrelated_command_modules(self):
        # 独立进程还原 bridge 每次查单时的导入，不给机器速度设阈值。
        code = """
import sys
from ticketd import cli
rc = cli.main(['lookup', '--message', 'om_missing'])
for name in ('card', 'console', 'worker', 'migrate', 'update', 'skills'):
    if 'ticketd.' + name in sys.modules:
        print(name)
sys.exit(rc)
"""
        p = subprocess.run([sys.executable, "-B", "-c", code], cwd=REPO, capture_output=True, text=True)
        self.assertEqual((p.returncode, p.stdout, p.stderr), (1, "", ""))

    def test_new_prints_ack_and_lookup(self):
        req = self.tmp / "req.txt"
        req.write_text("帮我整理一下 X", encoding="utf-8")
        p = self.run_cli("new", "--chat", "oc_1", "--message", "om_9", "--title", "整理X", "--slug", "tidy-x",
                         "--request-file", str(req), "--ack", "开工：动 X，预期得到清单",
                         "--sender", "ou_owner")
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual(p.stdout.strip(), "🎫 已开单 T0001「整理X」，进度看下方状态卡")
        p = self.run_cli("lookup", "--message", "om_9")
        self.assertEqual((p.returncode, p.stdout.strip()), (0, "T0001"))
        p = self.run_cli("lookup", "--message", "om_nope")
        self.assertEqual((p.returncode, p.stdout.strip()), (1, ""))

    def test_reply_matches_send_and_deduplicates_the_message(self):
        from ticketd import core
        ticket = self.new_ticket()
        core.hold(self.con, ticket)
        for _ in range(2):
            p = self.run_cli("reply", "--quote", "om_1", "--message", "om_2", "--text=--补充一行")
            self.assertEqual((p.returncode, p.stdout, p.stderr),
                             (0, ticket + "\n已转给 " + ticket + "（暂停中，放开后处理）\n", ""))
        rows = self.con.execute("SELECT ticket_id, text FROM inputs WHERE kind='followup'").fetchall()
        self.assertEqual([tuple(r) for r in rows], [(ticket, "--补充一行")])

    def test_reply_distinguishes_lookup_miss_from_refused_followup(self):
        from ticketd import core
        ticket = self.new_ticket()
        core.stop(self.con, ticket)
        for quote in ("om_unknown", "om_1"):
            p = self.run_cli("reply", "--quote", quote, "--message", "om_2", "--text=追问")
            if quote == "om_unknown":
                self.assertEqual((p.returncode, p.stdout, p.stderr), (1, "", ""))
            else:
                self.assertEqual((p.returncode, p.stdout), (2, ticket + "\n"))
                self.assertIn("已停止", p.stderr)
        self.assertIsNone(core.lookup(self.con, "om_2"))

    def test_errors_exit_2(self):
        p = self.run_cli("new", "--chat", "oc_1", "--message", "om_9", "--title", "t", "--slug", "s",
                         "--request", "x", "--ack", "a", "--note", "字" * 31)
        self.assertEqual(p.returncode, 2)
        self.assertIn("错误", p.stderr)

    def test_fast_commands_skip_unrelated_parsers_and_keep_their_help(self):
        from contextlib import redirect_stdout
        from io import StringIO
        from unittest.mock import patch
        from ticketd import cli

        full = cli.build_parser()
        for command in ("new", "send", "lookup", "reply"):
            with self.subTest(command=command):
                expected = StringIO()
                with redirect_stdout(expected), self.assertRaises(SystemExit):
                    full.parse_args([command, "--help"])
                actual = StringIO()
                with patch.object(cli, "add_migrate_args", side_effect=AssertionError("加载了迁移命令")), \
                        redirect_stdout(actual), self.assertRaises(SystemExit) as done:
                    cli.main([command, "--help"])
                self.assertEqual(done.exception.code, 0)
                self.assertEqual(actual.getvalue(), expected.getvalue())

    def test_report_uses_env_ticket(self):
        self.run_cli("new", "--chat", "oc_1", "--message", "om_9", "--title", "t", "--slug", "s",
                     "--request", "x", "--ack", "a")
        p = self.run_cli("report", "--status", "ready", "--summary", "好了", env={"TICKETD_TICKET": "T0001"})
        self.assertEqual(p.returncode, 0, p.stderr)
        from ticketd import core
        self.assertEqual(core.last_report(self.con, "T0001")["summary"], "好了")

    def test_send_stop_ls_show(self):
        self.run_cli("new", "--chat", "oc_1", "--message", "om_9", "--title", "整理", "--slug", "s",
                     "--request", "x", "--ack", "a")
        p = self.run_cli("send", "T0001", "--message", "om_10", "--text", "补充一句")
        self.assertEqual(p.returncode, 0, p.stderr)
        p = self.run_cli("ls")
        self.assertIn("T0001", p.stdout)
        self.assertIn("整理", p.stdout)
        p = self.run_cli("show", "T0001")
        self.assertIn("claude --resume", p.stdout)
        p = self.run_cli("stop", "T0001")
        self.assertEqual(p.stdout.splitlines()[0], "⏹️ 已停止 T0001")
        self.assertIn("恢复 T0001", p.stdout)
        p = self.run_cli("send", "T0001", "--message", "om_11", "--text", "继续")
        self.assertEqual(p.returncode, 2)
        self.assertIn("ticket release T0001", p.stderr)
        # issue #18：已停止的单可以恢复，之后追问照常
        p = self.run_cli("release", "T0001")
        self.assertEqual(p.stdout.strip(), "▶️ 已恢复 T0001，用同一个会话接着做")
        p = self.run_cli("send", "T0001", "--message", "om_12", "--text", "继续")
        self.assertEqual(p.returncode, 0, p.stderr)

    def test_missing_request_file_exits_2(self):
        p = self.run_cli("new", "--chat", "oc_1", "--message", "om_9", "--title", "t", "--slug", "s",
                         "--request-file", str(self.tmp / "nope.txt"), "--ack", "a")
        self.assertEqual(p.returncode, 2)
        self.assertIn("错误", p.stderr)
        self.assertNotIn("Traceback", p.stderr)

    def test_db_failure_exits_2(self):
        blocker = self.tmp / "blocker"
        blocker.write_text("x", encoding="utf-8")
        p = self.run_cli("ls", env={"TICKETD_HOME": str(blocker / "home")})
        self.assertEqual(p.returncode, 2)
        self.assertIn("错误", p.stderr)
        self.assertNotIn("Traceback", p.stderr)


class CliLivenessTest(TicketdTestCase):
    run_cli = CliTest.run_cli

    NEW = ("new", "--chat", "oc_1", "--message", "om_9", "--title", "t", "--slug", "s",
           "--request", "x", "--ack", "开工")

    def test_new_without_heartbeat_warns(self):
        p = self.run_cli(*self.NEW)
        self.assertEqual(p.returncode, 0, p.stderr)
        lines = p.stdout.strip().splitlines()
        self.assertEqual(len(lines), 2)
        self.assertTrue(lines[1].startswith("⚠️"))
        self.assertIn("无心跳", lines[1])

    def test_new_with_fresh_heartbeat_has_only_ack(self):
        from ticketd import config
        config.heartbeat_path().parent.mkdir(parents=True, exist_ok=True)
        config.heartbeat_path().touch()
        p = self.run_cli(*self.NEW)
        self.assertEqual(len(p.stdout.strip().splitlines()), 1)

    def test_send_with_stale_heartbeat_warns(self):
        from ticketd import config
        hb = config.heartbeat_path()
        hb.parent.mkdir(parents=True, exist_ok=True)
        hb.touch()
        self.run_cli(*self.NEW)
        old = time.time() - 120
        os.utime(str(hb), (old, old))
        p = self.run_cli("send", "T0001", "--message", "om_10", "--text", "补充")
        self.assertEqual(p.returncode, 0, p.stderr)
        lines = p.stdout.strip().splitlines()
        self.assertEqual(lines[0], "已转给 T0001")
        self.assertTrue(lines[1].startswith("⚠️"))
        self.assertIn("心跳", lines[1])


class CliShowSendTest(TicketdTestCase):
    run_cli = CliTest.run_cli

    def setUp(self):
        super().setUp()
        from ticketd import config
        config.heartbeat_path().parent.mkdir(parents=True, exist_ok=True)
        config.heartbeat_path().touch()

    def test_show_fifo_log_does_not_hang(self):
        from ticketd import core
        self.new_ticket()
        wd = Path(core.get(self.con, "T0001")["workdir"])
        wd.mkdir(parents=True, exist_ok=True)
        os.mkfifo(str(wd / "过程.log"))
        e = dict(os.environ)
        p = subprocess.run([TICKET, "show", "T0001"], capture_output=True, text=True, env=e, timeout=10)
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertIn("（过程日志不可读）", p.stdout)

    def test_show_reads_only_tail(self):
        from ticketd import core
        self.new_ticket()
        wd = Path(core.get(self.con, "T0001")["workdir"])
        wd.mkdir(parents=True, exist_ok=True)
        (wd / "过程.log").write_text("OLD\n" + "x" * 100000 + "\nlast line\n", encoding="utf-8")
        p = self.run_cli("show", "T0001")
        self.assertIn("last line", p.stdout)
        self.assertNotIn("OLD", p.stdout)

    def test_send_to_held_ticket_says_paused(self):
        from ticketd import core
        self.new_ticket()
        core.hold(self.con, "T0001")
        p = self.run_cli("send", "T0001", "--message", "om_10", "--text", "补充")
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual(p.stdout.strip().splitlines()[0], "已转给 T0001（暂停中，放开后处理）")


class CliSpoolTest(TicketdTestCase):
    run_cli = CliTest.run_cli

    def spool_env(self):
        blocker = self.tmp / "blocker"
        blocker.write_text("x", encoding="utf-8")
        spool = self.tmp / "spool"
        return spool, {"TICKETD_SPOOL": str(spool), "TICKETD_HOME": str(blocker / "home")}

    def test_report_spool_mode_does_not_touch_db(self):
        spool, env = self.spool_env()
        p = self.run_cli("report", "--status", "ready", "--summary", "好了", env=env)
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual(len(list(spool.glob("*.json"))), 1)

    def test_report_spool_mode_bad_input_exits_2(self):
        spool, env = self.spool_env()
        p = self.run_cli("report", "--status", "ready", "--summary", "  ", env=env)
        self.assertEqual(p.returncode, 2)
        self.assertIn("错误", p.stderr)

    def test_cli_project_set_in_sandbox_writes_spool(self):
        import json
        from ticketd import projects
        projects.create("B", ["乙乙"], [])
        spool, env = self.spool_env()
        p = self.run_cli("project", "set", "B", env=env)
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertIn("已登记改归属，ticketd 收件后生效", p.stdout)
        files = list(spool.glob("*.json"))
        self.assertEqual(len(files), 1)
        self.assertEqual(json.loads(files[0].read_text(encoding="utf-8")), {"kind": "project_set", "project": "B"})

    def test_cli_project_set_in_sandbox_unknown_project_exits_2(self):
        spool, env = self.spool_env()
        p = self.run_cli("project", "set", "没有的", env=env)
        self.assertEqual(p.returncode, 2)
        self.assertIn("没有项目「没有的」：先请用户建项目", p.stderr)
        self.assertEqual(list(spool.glob("*.json")), [])
        p = self.run_cli("project", "set", "none", env=env)  # none 不查
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual(len(list(spool.glob("*.json"))), 1)

    def test_cli_project_set_in_sandbox_bad_name_exits_2(self):
        spool, env = self.spool_env()
        p = self.run_cli("project", "set", "../x", env=env)
        self.assertEqual(p.returncode, 2)
        self.assertEqual(list(spool.glob("*.json")), [])

    def test_bin_honors_ticketd_python(self):
        import sys
        marker = self.tmp / "py-used"
        wrapper = self.tmp / "py"
        wrapper.write_text('#!/bin/sh\necho used > "%s"\nexec "%s" "$@"\n' % (marker, sys.executable), encoding="utf-8")
        wrapper.chmod(0o755)
        p = self.run_cli("ls", env={"TICKETD_PYTHON": str(wrapper)})
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertTrue(marker.exists())
        p = self.run_cli("ls", env={"TICKETD_PYTHON": str(self.tmp / "missing-python")})
        self.assertNotEqual(p.returncode, 0)  # 显式指定的解释器不存在时不悄悄换成别的


class ReportMediaCheckTest(TicketdTestCase):
    def run_report(self, workdir, *args):
        import subprocess
        env = dict(os.environ, TICKETD_SPOOL=os.path.join(workdir, ".reports"), TICKETD_TICKET="T0001")
        return subprocess.run([TICKET, "report"] + list(args),
                              cwd=workdir, env=env, capture_output=True, text=True)

    def test_media_outside_workdir_rejected_with_hint(self):
        wd = self.tmp / "work" / "T0001-x"
        wd.mkdir(parents=True)
        outside = self.tmp / "elsewhere.jpg"
        outside.write_bytes(b"x")
        (wd / "in.jpg").write_bytes(b"x")
        p = self.run_report(str(wd), "--status", "ready", "--summary", "好了", "--artifact", str(outside))
        self.assertEqual(p.returncode, 2)
        self.assertIn("不在工单目录内", p.stderr)
        self.assertFalse(list((wd / ".reports").glob("*.json")) if (wd / ".reports").exists() else [])
        p = self.run_report(str(wd), "--status", "ready", "--summary", "好了", "--artifact", "missing.png")
        self.assertIn("文件不存在", p.stderr)
        # 工单目录内的图、文档、链接、progress 都照常
        p = self.run_report(str(wd), "--status", "ready", "--summary", "好了", "--artifact", "in.jpg",
                            "--artifact", "/x/结果.md", "--artifact", "https://example.com/a.png")
        self.assertEqual(p.returncode, 0, p.stderr)
        p = self.run_report(str(wd), "--status", "progress", "--summary", "出图", "--artifact", str(outside))
        self.assertEqual(p.returncode, 0, p.stderr)


class ReportNeedUserAuthTest(TicketdTestCase):
    """worker 报 blocked 时带上 lark-cli 的授权报错（T0143 块 2）：ticketd 据此发链接、授权后自动续做。"""

    AUTH_ERR = ('rc=3 {"ok": false, "identity": "user", "error": {"type": "authorization",'
                ' "subtype": "missing_scope", "code": 99991679, "message": "missing required scope(s)",'
                ' "missing_scopes": ["im:message:readonly"]}}')

    def run_report(self, workdir, *args):
        env = dict(os.environ, TICKETD_SPOOL=os.path.join(workdir, ".reports"), TICKETD_TICKET="T0001")
        return subprocess.run([TICKET, "report"] + list(args),
                              cwd=workdir, env=env, capture_output=True, text=True)

    def test_need_user_auth_lands_in_the_spool_and_triggers_need(self):
        from ticketd import core, metrics, userauth
        tid = self.new_ticket()
        wd = core.get(self.con, tid)["workdir"]
        os.makedirs(wd, exist_ok=True)
        p = self.run_report(wd, "--status", "blocked", "--summary", "读群消息要用户授权",
                            "--need-user-auth", self.AUTH_ERR)
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual(core.ingest_spool(self.con, tid, os.path.join(wd, ".reports")), 1)
        self.assertEqual(userauth.load(self.con)["state"], "scope")
        self.assertTrue(metrics.kv_get(self.con, userauth.NEED_KEY))
        self.assertEqual(userauth.waiting_tickets(self.con), [tid])
        # 提醒文案不让用户回复什么
        rep = core.last_report(self.con, tid)
        self.assertIn("缺飞书用户授权", rep["ask"])
        self.assertIn("自动接着做", rep["ask"])

    def test_need_user_auth_only_with_blocked(self):
        wd = self.tmp / "work" / "T0001-x"
        wd.mkdir(parents=True)
        p = self.run_report(str(wd), "--status", "ready", "--summary", "好了", "--need-user-auth", self.AUTH_ERR)
        self.assertEqual(p.returncode, 2)
        self.assertIn("只能和 --status blocked", p.stderr)

    def test_non_auth_error_is_kept_as_a_plain_blocked_report(self):
        from ticketd import core, metrics, userauth
        tid = self.new_ticket()
        wd = core.get(self.con, tid)["workdir"]
        os.makedirs(wd, exist_ok=True)
        p = self.run_report(wd, "--status", "blocked", "--summary", "磁盘满了", "--need-user-auth", "rc=1 磁盘满了")
        self.assertEqual(p.returncode, 0, p.stderr)
        core.ingest_spool(self.con, tid, os.path.join(wd, ".reports"))
        self.assertIsNone(metrics.kv_get(self.con, userauth.NEED_KEY))
        self.assertEqual(userauth.waiting_tickets(self.con), [])
        self.assertEqual(core.last_report(self.con, tid)["status"], "blocked")


class ReportProjectCheckTest(TicketdTestCase):
    def run_report(self, workdir, archive, *args):
        env = dict(os.environ, TICKETD_SPOOL=os.path.join(workdir, ".reports"), TICKETD_TICKET="T0001",
                   TICKETD_PROJECT_ARCHIVE=archive)
        return subprocess.run([TICKET, "report"] + list(args),
                              cwd=workdir, env=env, capture_output=True, text=True)

    def test_ready_with_stale_base_accepted_for_last_merger(self):
        from ticketd import projects
        wd = self.tmp / "work" / "T0001-x"
        wd.mkdir(parents=True)
        archive = self.tmp / "控制台.md"
        archive.write_text(projects.merge(
            projects.new_archive("控制台", ["控制台"], []), tid="T0001", title="t", outcome="ready",
            result_path="/x/结果.md", today="2026-11-29",
            sections={"decisions": [], "overturn": [], "bans": [], "lift": [], "status": "现状"}), encoding="utf-8")
        (wd / "结果.md").write_text(
            "## 本单决定\n- 无\n## 禁区\n- 无\n## 项目现状\n基于档案版本：1\n新\n", encoding="utf-8")
        ready = ("--status", "ready", "--summary", "好了")
        p = self.run_report(str(wd), str(archive), *ready)  # TICKETD_TICKET=T0001 就是最近合并的单
        self.assertEqual(p.returncode, 0, p.stderr)
        env = dict(os.environ, TICKETD_SPOOL=str(wd / ".reports"), TICKETD_TICKET="T0002",
                   TICKETD_PROJECT_ARCHIVE=str(archive))
        p = subprocess.run([TICKET, "report"] + list(ready), cwd=str(wd), env=env, capture_output=True, text=True)
        self.assertEqual(p.returncode, 2)

    def test_worker_side_ready_rejected_without_sections(self):
        from ticketd import projects
        wd = self.tmp / "work" / "T0001-x"
        wd.mkdir(parents=True)
        archive = self.tmp / "控制台.md"
        archive.write_text(projects.new_archive("控制台", ["控制台"], []), encoding="utf-8")
        (wd / "结果.md").write_text("## 本单决定\n- 无\n", encoding="utf-8")
        ready = ("--status", "ready", "--summary", "好了")
        p = self.run_report(str(wd), str(archive), *ready)
        self.assertEqual(p.returncode, 2)
        self.assertIn("缺：禁区、项目现状", p.stderr)
        self.assertFalse(list((wd / ".reports").glob("*.json")) if (wd / ".reports").exists() else [])
        p = self.run_report(str(wd), str(archive), "--status", "blocked", "--summary", "卡住")
        self.assertEqual(p.returncode, 0, p.stderr)
        (wd / "结果.md").write_text(
            "## 本单决定\n- 无\n## 禁区\n- 无\n## 项目现状\n基于档案版本：1\n已完成\n", encoding="utf-8")
        p = self.run_report(str(wd), str(archive), *ready)
        self.assertEqual(p.returncode, 0, p.stderr)
        # 没有结果.md：同样按缺小节拦
        (wd / "结果.md").unlink()
        self.assertEqual(self.run_report(str(wd), str(archive), *ready).returncode, 2)
        # 档案读不了：提示一行，照常写 spool
        p = self.run_report(str(wd), str(self.tmp / "不存在.md"), *ready)
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertIn("读不了项目档案", p.stderr)
        # 没设环境变量：不检查
        p = self.run_report(str(wd), "", *ready)
        self.assertEqual(p.returncode, 0, p.stderr)


class StopSummaryTest(TicketdTestCase):
    def test_stop_running_ticket_says_where_it_stopped(self):  # issue #17
        from ticketd import cli, core
        tid = self.new_ticket()
        t0 = time.time() - 120
        wd = core.get(self.con, tid)["workdir"]
        os.makedirs(os.path.join(wd, "出图"), exist_ok=True)
        old = os.path.join(wd, "旧.txt")
        open(old, "w").close()
        os.utime(old, (t0 - 100, t0 - 100))
        open(os.path.join(wd, "出图", "预览-1.jpg"), "w").close()
        open(os.path.join(wd, ".stream.jsonl"), "w").close()
        self.con.execute("UPDATE tickets SET state='running', started_at=?, last_step='跑全部单测', last_action_at=?"
                         " WHERE id=?", (t0, time.time() - 30, tid))
        core.add_report(self.con, tid, "progress", "写核心代码")
        import io, contextlib
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            self.assertEqual(cli.main(["stop", tid]), 0)
        text = buf.getvalue()
        self.assertTrue(text.startswith("⏹️ 已停止 %s" % tid))
        self.assertIn("停在：阶段「写核心代码」 · 最近：跑全部单测（刚刚）", text)
        self.assertIn("这一轮写了：出图/预览-1.jpg", text)
        self.assertNotIn("旧.txt", text)
        self.assertNotIn(".stream", text)
        self.assertIn("claude --resume", text)

    def test_hold_idle_ticket_is_short(self):
        from ticketd import cli
        import io, contextlib
        tid = self.new_ticket()
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            cli.main(["hold", tid])
        lines = buf.getvalue().splitlines()
        self.assertEqual(lines[0], "⏸️ 已暂停 %s" % tid)
        self.assertIn("继续 %s" % tid, lines[1])


class NetGrantCliTest(TicketdTestCase):
    def cli(self, *argv):
        import contextlib, io
        from ticketd import cli
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            rc = cli.main(list(argv))
        return rc, out.getvalue(), err.getvalue()

    def test_local_net_and_exclusive_args(self):
        tid = self.new_ticket()
        rc, out, _ = self.cli("grant", tid, "--local-net")
        self.assertEqual(rc, 0)
        self.assertIn("本机网络", out)
        rc, _, err = self.cli("grant", tid)
        self.assertEqual(rc, 2)
        self.assertIn("一次只授权一样", err)
        rc, _, err = self.cli("grant", tid, str(self.tmp), "--local-net")
        self.assertEqual(rc, 2)

    def test_codex_ticket_warns(self):
        tid = self.new_ticket(executor="codex")
        rc, out, _ = self.cli("grant", tid, "--local-net")
        self.assertEqual(rc, 0)
        self.assertIn("Codex 单", out)


class CliProjectTest(TicketdTestCase):
    def setUp(self):
        super().setUp()
        from ticketd import config
        config.heartbeat_path().parent.mkdir(parents=True, exist_ok=True)
        config.heartbeat_path().touch()

    def run_cli(self, *args):
        return subprocess.run([TICKET] + list(args), capture_output=True, text=True, env=dict(os.environ))

    def new(self, msg, title, *extra):
        return self.run_cli("new", "--chat", "oc_1", "--message", msg, "--title", title, "--slug", "s" + msg[-1],
                            "--request", "x", "--ack", "a", *extra)

    def test_new_stores_the_request_used_for_project_matching(self):
        from unittest.mock import patch
        from ticketd import cli, core, projects
        source = self.tmp / "request.txt"
        source.write_text("整理周报", encoding="utf-8")
        args = cli.build_parser().parse_args([
            "new", "--chat", "oc_1", "--message", "om_1", "--title", "整理", "--slug", "report",
            "--request-file", str(source), "--ack", "开始",
        ])

        def match(project, title, request, note, grants):
            self.assertEqual(request, "整理周报")
            source.write_text("另一份请求", encoding="utf-8")
            return "周报", []

        with patch.object(projects, "resolve", side_effect=match):
            cli.cmd_new(self.con, args)
        ticket = core.get(self.con, "T0001")
        self.assertEqual((ticket["project"], ticket["request_text"]), ("周报", "整理周报"))

    def test_new_ticket_records_project_and_ack_line(self):
        p = self.run_cli("project", "new", "控制台", "--keyword", "控制台")
        self.assertEqual(p.returncode, 0, p.stderr)
        p = self.new("om_1", "改控制台按钮")
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertIn("归入项目：控制台（不对就说「不是这个项目」或「归到 <别的项目>」）", p.stdout)
        self.assertEqual(self.con.execute("SELECT project FROM tickets WHERE id='T0001'").fetchone()[0], "控制台")
        p = self.new("om_2", "改控制台按钮", "--project", "none")
        self.assertNotIn("归入项目", p.stdout)
        self.assertIsNone(self.con.execute("SELECT project FROM tickets WHERE id='T0002'").fetchone()[0])
        p = self.new("om_3", "无关的事")
        self.assertNotIn("项目", p.stdout)
        p = self.new("om_4", "x", "--project", "没有的")
        self.assertEqual(p.returncode, 2)
        self.assertIn("没有项目「没有的」", p.stderr)

    def test_new_ticket_tie_line(self):
        self.run_cli("project", "new", "A", "--keyword", "共同词")
        self.run_cli("project", "new", "B", "--keyword", "共同词")
        p = self.new("om_1", "共同词的事")
        self.assertIn("可能属于项目 A / B，没有归入（要归入就说「归到 <名>」）", p.stdout)
        self.assertIsNone(self.con.execute("SELECT project FROM tickets").fetchone()[0])

    def test_project_set_outside_sandbox(self):
        self.run_cli("project", "new", "A", "--keyword", "甲甲")
        self.run_cli("project", "new", "B", "--keyword", "乙乙")
        self.new("om_1", "x", "--project", "A")
        p = self.run_cli("project", "set", "B")
        self.assertEqual(p.returncode, 2)
        self.assertIn("缺少 --ticket", p.stderr)
        p = self.run_cli("project", "set", "B", "--ticket", "T0001")
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertIn("已把 T0001 从「A」改到「B」", p.stdout)
        self.assertEqual(self.con.execute("SELECT project FROM tickets WHERE id='T0001'").fetchone()[0], "B")
        p = self.run_cli("project", "set", "none", "--ticket", "T0001")
        self.assertIn("已把 T0001 移出项目「B」", p.stdout)
        self.assertIsNone(self.con.execute("SELECT project FROM tickets WHERE id='T0001'").fetchone()[0])

    def test_project_show_and_import_errors(self):
        p = self.run_cli("project", "show", "../x")
        self.assertEqual(p.returncode, 2)
        self.assertIn("项目名不合法", p.stderr)
        p = self.run_cli("project", "show", "没有的")
        self.assertEqual(p.returncode, 2)
        self.assertIn("没有项目「没有的」", p.stderr)
        from ticketd import projects
        f = self.tmp / "m.md"
        f.write_text(projects.new_archive("乙", ["乙乙"], []), encoding="utf-8")
        p = self.run_cli("project", "import", "甲", str(f))
        self.assertEqual(p.returncode, 2)
        self.assertIn("不一致", p.stderr)
        self.assertFalse(projects.archive_path("甲").exists())

    def test_project_cli_roundtrip(self):
        p = self.run_cli("project", "new", "控制台", "--keyword", "控制台", "--keyword", "console")
        self.assertEqual(p.returncode, 0, p.stderr)
        p = self.run_cli("project", "ls")
        self.assertIn("控制台 版本 1 关键词 控制台、console", p.stdout)
        from ticketd import projects
        path = projects.archive_path("控制台")
        p = self.run_cli("project", "show", "控制台")
        self.assertEqual(p.stdout, path.read_text(encoding="utf-8"))
        p = self.run_cli("project", "import", "控制台", str(path))
        self.assertEqual(p.returncode, 2)
        p = self.run_cli("project", "import", "控制台", str(path), "--replace")
        self.assertEqual(p.returncode, 0, p.stderr)
        other = self.tmp / "o.md"
        other.write_text(projects.new_archive("别名", ["别名词"], []), encoding="utf-8")
        p = self.run_cli("project", "import", "控制台", str(other), "--replace")
        self.assertEqual(p.returncode, 2)
        p = self.run_cli("project", "import", "别名", str(other))
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertTrue(projects.archive_path("别名").is_file())
        bad = self.tmp / "bad.md"
        bad.write_text("乱写", encoding="utf-8")
        self.assertEqual(self.run_cli("project", "import", "坏", str(bad)).returncode, 2)
