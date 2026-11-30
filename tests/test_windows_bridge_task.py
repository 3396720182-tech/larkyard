"""原生 Windows：bridge 的计划任务别被系统停掉（T0119，spec §3.2「调整（T0119）」）。

npm 装的 lark-channel-bridge 用 `schtasks /Create /SC ONLOGON` 命令行注册计划任务，带着 Windows 的默认设置：
运行超过 72 小时就停止、用电池时不启动、改用电池时停止。bridge 连续开 3 天就被系统停掉，同事看到「智能体不响应」。
ticketd.winbridge 把这三项改掉，并在任务刚被停掉（没在运行）时启动一次。

- WinBridgeTaskTest：任何系统上 mock 成 Windows 跑，命令不真的执行。
- Win32BridgeTaskTest：只在真 Windows 上跑（CI windows-latest），真用 schtasks 命令行建一个同样的任务再修。
"""
from __future__ import annotations

import hashlib
import subprocess
import sys
import unittest
from unittest import mock

from helpers import TicketdTestCase

WIN = sys.platform == "win32"


def on_windows():
    from ticketd import host
    return mock.patch.object(host, "system", lambda: "windows")


def off_windows():
    from ticketd import host
    return mock.patch.object(host, "system", lambda: "darwin")


class FakePS:
    def __init__(self, out="ok", rc=0, err=""):
        self.out, self.rc, self.err, self.calls = out, rc, err, []

    def __call__(self, argv):
        self.calls.append(list(argv))
        return subprocess.CompletedProcess(argv, self.rc, self.out, self.err)


class WinBridgeTaskTest(TicketdTestCase):
    def test_task_name_matches_the_bridge(self):
        from ticketd import winbridge
        self.assertEqual(winbridge.task_name("claude"), "LarkChannelBridge.Bot.claude")
        self.assertEqual(winbridge.task_name(" my_bot-2.x "), "LarkChannelBridge.Bot.my_bot-2.x")
        # 和 bridge 的 serviceProfileId 同一个算法：非 ASCII 名字 = 清洗后的前 24 个字符 + sha1 前 8 位
        h = hashlib.sha1("小会".encode("utf-8")).hexdigest()[:8]
        self.assertEqual(winbridge.task_name("小会"), "LarkChannelBridge.Bot.profile-%s" % h)
        h = hashlib.sha1("bot 小会".encode("utf-8")).hexdigest()[:8]
        self.assertEqual(winbridge.task_name("bot 小会"), "LarkChannelBridge.Bot.bot-%s" % h)

    def test_not_windows_does_nothing(self):
        from ticketd import winbridge
        ps = FakePS()
        with off_windows():
            self.assertEqual(winbridge.heal("claude", run=ps), "")
        self.assertEqual(ps.calls, [])

    def test_script_lifts_the_three_defaults_and_starts_a_ready_task(self):
        from ticketd import winbridge
        ps = FakePS(out="fixed-started\r\n")
        with on_windows():
            self.assertEqual(winbridge.heal("claude", run=ps), "fixed-started")
        argv = ps.calls[0]
        self.assertEqual(argv[:4], ["powershell", "-NoProfile", "-NonInteractive", "-Command"])
        script = argv[4]
        self.assertIn("'LarkChannelBridge.Bot.claude'", script)
        for want in ("ExecutionTimeLimit = 'PT0S'", "DisallowStartIfOnBatteries = $false",
                     "StopIfGoingOnBatteries = $false", "Set-ScheduledTask"):
            self.assertIn(want, script)
        # 「就绪」就启动，不管这次改没改设置：bridge 正在跑时改的设置，这一轮还按 72 小时计时，被停掉后要靠下一次检查拉起
        lines = script.splitlines()
        ready = next(l for l in lines if "-eq 'Ready'" in l)
        self.assertIn("Start-ScheduledTask", ready)
        self.assertFalse(ready.startswith(" "), ready)  # 不在 if ($fix) 块里
        self.assertIn("if ($fix -and $false -and", script)  # 守护进程默认不重启正在跑的 bridge
        # 只用 ASCII：Windows PowerShell 5.1 按本地代码页读命令行
        script.encode("ascii")

    def test_restart_only_when_asked(self):
        from ticketd import winbridge
        ps = FakePS(out="fixed-restarted")
        with on_windows():
            self.assertEqual(winbridge.heal("claude", run=ps, restart=True), "fixed-restarted")
        script = ps.calls[0][4]
        self.assertIn("if ($fix -and $true -and $t.State -eq 'Running')", script)
        self.assertIn("Stop-ScheduledTask", script)

    def test_profile_name_is_quoted_for_powershell(self):
        from ticketd import winbridge
        ps = FakePS(out="missing")
        with on_windows(), mock.patch.object(winbridge, "task_name", lambda p: "x'; Remove-Item C:\\ -Recurse; '"):
            winbridge.heal("claude", run=ps)
        self.assertIn("'x''; Remove-Item C:\\ -Recurse; '''", ps.calls[0][4])

    def test_results(self):
        from ticketd import winbridge
        with on_windows():
            for out in ("ok", "started", "missing", "fixed", "fixed-started", "fixed-restarted", "noise\nfixed\n"):
                self.assertEqual(winbridge.heal("claude", run=FakePS(out=out)), out.split()[-1])
            with self.assertRaises(winbridge.HealError) as e:
                winbridge.heal("claude", run=FakePS(out="", rc=1, err="Access is denied."))
            self.assertIn("Access is denied.", str(e.exception))
            with self.assertRaises(winbridge.HealError):
                winbridge.heal("claude", run=FakePS(out="something else"))

    def test_default_runner_hides_the_console_window_and_times_out(self):
        from ticketd import winbridge
        seen = {}

        def fake_run(argv, **kw):
            seen.update(kw)
            return subprocess.CompletedProcess(argv, 0, "ok", "")
        with on_windows(), mock.patch.object(winbridge.subprocess, "run", fake_run):
            self.assertEqual(winbridge.heal("claude"), "ok")
        self.assertEqual(seen["creationflags"] & 0x08000000, 0x08000000)  # CREATE_NO_WINDOW：守护进程在 pythonw 下
        self.assertTrue(seen["timeout"])
        with on_windows(), mock.patch.object(winbridge.subprocess, "run",
                                             side_effect=subprocess.TimeoutExpired("powershell", 60)):
            with self.assertRaises(winbridge.HealError):
                winbridge.heal("claude")


class LaneTest(TicketdTestCase):
    def make(self, results):
        from ticketd import winbridge
        self.now = 1000.0
        calls = []

        def heal(profile):
            calls.append(profile)
            r = results.pop(0)
            if isinstance(r, Exception):
                raise r
            return r
        self.logs = []
        lane = winbridge.Lane(clock=lambda: self.now, heal=heal, spawn=lambda fn: fn(), log=self.logs.append)
        return lane, calls

    def test_checks_at_start_then_every_30_minutes_on_windows(self):
        from ticketd import winbridge
        lane, calls = self.make(["ok", "fixed-started", "ok"])
        with on_windows():
            lane.tick()
            lane.tick()
            self.assertEqual(len(calls), 1)
            self.now += winbridge.CHECK_EVERY - 1
            lane.tick()
            self.assertEqual(len(calls), 1)
            self.now += 2
            lane.tick()
            self.assertEqual(len(calls), 2)
        self.assertEqual(lane.last, "fixed-started")
        self.assertEqual(len(self.logs), 1)  # 只有真改了才记一行日志
        self.assertIn("LarkChannelBridge.Bot.claude", self.logs[0])
        self.assertIn("已重新启动", self.logs[0])

    def test_started_is_logged_and_missing_only_once(self):
        from ticketd import winbridge
        lane, calls = self.make(["started", "missing", "missing", "ok"])
        with on_windows():
            for _ in range(4):
                lane.tick()
                self.now += winbridge.CHECK_EVERY
        self.assertEqual(len(calls), 4)
        self.assertEqual(len(self.logs), 2, self.logs)
        self.assertIn("已重新启动", self.logs[0])
        self.assertIn("没找到", self.logs[1])

    def test_error_is_kept_and_does_not_raise(self):
        from ticketd import winbridge
        lane, calls = self.make([winbridge.HealError("denied")])
        with on_windows():
            lane.tick()
        self.assertEqual(len(calls), 1)
        self.assertIn("denied", lane.last)
        self.assertIn("denied", self.logs[0])
        self.assertFalse(lane.running)  # 出错后下一轮还能再查

    def test_never_runs_off_windows(self):
        lane, calls = self.make(["ok"])
        with off_windows():
            lane.tick()
        self.assertEqual(calls, [])


class DaemonTest(TicketdTestCase):
    def run_daemon(self):
        from ticketd import config, daemon, winbridge
        config.db_dir().mkdir(parents=True, exist_ok=True)
        calls = {"n": 0}
        healed = []

        def tick(self_):
            calls["n"] += 1
            if calls["n"] == 3:  # 跑三轮再按停机文件退出
                daemon.stop_request_path().write_text("stop", encoding="utf-8")

        def fake_heal(profile, run=None):
            healed.append(profile)
            return "ok"

        with mock.patch.object(daemon.Scheduler, "tick", tick), \
                mock.patch.object(daemon.time, "sleep", lambda s: None), \
                mock.patch.object(daemon, "_sync_workspace", lambda: None), \
                mock.patch.object(daemon.MediaLane, "ensure", lambda self_: None), \
                mock.patch.object(daemon.console.Heartbeat, "tick", lambda self_: None), \
                mock.patch.object(winbridge, "heal", fake_heal), \
                mock.patch.object(winbridge.threading, "Thread", ImmediateThread), \
                mock.patch("sys.stdout"):
            self.assertEqual(daemon.main([]), 0)
        return healed

    def test_daemon_checks_the_bridge_task_once_at_start_on_windows(self):
        with on_windows():
            self.assertEqual(self.run_daemon(), ["claude"])  # 启动时查一次；30 分钟内不再查


class ImmediateThread:
    def __init__(self, target=None, **kw):
        self.target = target

    def start(self):
        self.target()


@unittest.skipUnless(WIN, "只在真 Windows 上跑（CI windows-latest）")
class Win32BridgeTaskTest(TicketdTestCase):
    """真用 schtasks 命令行建一个和 bridge 一样的任务（ONLOGON、LIMITED），确认默认设置确实是 72 小时、拔电即停，
    修完之后三项都改掉、动作没变。"""
    PROFILE = "t0119-selftest"

    def ps(self, script):
        return subprocess.run(["powershell", "-NoProfile", "-NonInteractive", "-Command", script],
                              capture_output=True, text=True, timeout=60)

    def settings(self, name):
        p = self.ps("$t = Get-ScheduledTask -TaskPath '\\' -TaskName '%s'; $s = $t.Settings; "
                    "'{0}|{1}|{2}|{3}' -f $s.ExecutionTimeLimit, $s.DisallowStartIfOnBatteries, "
                    "$s.StopIfGoingOnBatteries, $t.Actions[0].Execute" % name)
        self.assertEqual(p.returncode, 0, p.stderr)
        return p.stdout.strip().split("|")

    def test_heal_a_task_created_like_the_bridge_does(self):
        from ticketd import winbridge
        name = winbridge.task_name(self.PROFILE)
        p = subprocess.run(["schtasks", "/Create", "/F", "/SC", "ONLOGON", "/RL", "LIMITED", "/TN", name,
                            "/TR", "cmd.exe /c exit 0"], capture_output=True, text=True)
        self.assertEqual(p.returncode, 0, p.stderr or p.stdout)
        self.addCleanup(subprocess.run, ["schtasks", "/Delete", "/TN", name, "/F"], capture_output=True)
        before = self.settings(name)
        self.assertEqual(before[:3], ["PT72H", "True", "True"], before)  # 命令行建的任务就是这样：这是 bug 本身
        self.assertEqual(winbridge.heal(self.PROFILE), "fixed-started")  # 刚建的任务是「就绪」：改完就启动
        after = self.settings(name)
        self.assertEqual(after[:3], ["PT0S", "False", "False"], after)
        self.assertEqual(after[3], before[3])
        # cmd /c exit 0 马上就结束了：再查时设置已经对了，任务要么还在跑（ok）、要么又是「就绪」（started）
        self.assertIn(winbridge.heal(self.PROFILE), ("ok", "started"))
        self.assertEqual(winbridge.heal("t0119-no-such-profile"), "missing")


if __name__ == "__main__":
    unittest.main()
