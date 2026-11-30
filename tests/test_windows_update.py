"""原生 Windows 的自动更新（openspec windows-self-update）：在任何系统上走 Windows 分支的纯逻辑。

- 启动器：联接点三步切换和中途打断的补救、只切到支持 Windows 的版本、外层新起的第一轮当作重启、写状态遇占用重试、
  看门狗（不计睡眠的时钟、带标记的停机请求、不覆盖用户的停机请求）、每一轮按真实版本目录起守护进程、常驻外层的
  退出码约定和退回上一份启动器。测试里联接点用相对符号链接代替（_mklink 打补丁）。
- update / bootstrap：门槛、解包跳过 vendor/、清理时被占用的目录跳过、上一份启动器、确认时不碰 bridge、提示语。
- 包格式：CRLF、Windows 建不出来的路径；验签工具只在固定位置找。
- 切换（winadopt）：取包（序号可以相等、不写待安装、不支持 Windows 的版本不切）、成功、失败倒序退回、bridge 起不来只告警。
真调系统接口的（联接点、GetTickCount64、计划任务）在 CI 的 windows-latest 上跑（tests/test_windows.py 的 Win32Test
和 .github/workflows 里的自动更新演练）。
"""
from __future__ import annotations

import io
import json
import os
import shutil
import subprocess
import sys
import tarfile
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from helpers import REPO, TicketdTestCase
import signing

from ticketd import config, host, launcher, metrics, pkgfmt, update, updsig

WIN = sys.platform == "win32"
LAUNCHER = (REPO / "ticketd" / "launcher.py").read_text(encoding="utf-8")
OLD_LAUNCHER = LAUNCHER.replace("WINDOWS_MANAGED = 1", "")


MOCKED = unittest.skipIf(WIN, "mock 出来的 Windows 分支（联接点用符号链接代替、POSIX 路径）；真 Windows 上跑 "
                                "Win32SelfUpdateTest 和 CI 的自动更新演练")


def on_windows(ssh=False):
    """ssh=True：验签照样用本机的 ssh-keygen（Windows 的固定候选在这里不存在）。"""
    p = mock.patch.object(host, "system", lambda: "windows")
    if not ssh:
        return p
    import contextlib
    stack = contextlib.ExitStack()
    stack.enter_context(p)
    stack.enter_context(mock.patch.object(updsig, "ssh_keygen", lambda: "/usr/bin/ssh-keygen"))
    return stack


def _symlink(app, version, path):
    os.symlink(os.path.join("versions", version), path)


def win_launcher():
    """启动器走 Windows 分支；联接点换成相对符号链接（三步改名的逻辑一样）。"""
    return mock.patch.multiple(launcher, WINDOWS=True, _mklink=_symlink)


def make_version(app: Path, version: str, capable: bool = True) -> Path:
    vd = app / "versions" / version
    (vd / "bin").mkdir(parents=True, exist_ok=True)
    (vd / "ticketd").mkdir(parents=True, exist_ok=True)
    (vd / "bin" / "ticketd").write_text("#!/bin/sh\necho %s\n" % version)
    (vd / "ticketd" / "__init__.py").write_text('__version__ = "%s"\n' % version)
    (vd / "ticketd" / "daemon.py").write_text("")
    (vd / "ticketd" / "launcher.py").write_text(LAUNCHER if capable else OLD_LAUNCHER)
    return vd


class WinBase(TicketdTestCase):
    def setUp(self):
        super().setUp()
        self.app = update.app_dir()
        self.app.mkdir(parents=True)
        (self.app / "launcher.py").write_text(LAUNCHER)
        make_version(self.app, "0.3.0")
        with win_launcher():
            launcher.switch(str(self.app), "0.3.0")
        update.write_state({"status": "confirmed", "version": "0.3.0"})

    def target(self, name="current"):
        return os.path.basename(os.path.realpath(str(self.app / name)))

    def leftovers(self):
        return sorted(n for n in os.listdir(str(self.app)) if n.startswith("current."))


# ---------- 启动器：切换和补救 ----------
@MOCKED
class JunctionSwitchTest(WinBase):
    def test_three_step_switch_leaves_nothing_behind(self):
        make_version(self.app, "0.3.1")
        with win_launcher():
            launcher.switch(str(self.app), "0.3.1")
        self.assertEqual(self.target(), "0.3.1")
        self.assertEqual(self.leftovers(), [])
        self.assertTrue((self.app / "versions" / "0.3.0" / "bin" / "ticketd").is_file())  # 只删了链接本身

    def test_refuses_version_without_windows_support(self):
        make_version(self.app, "0.3.1", capable=False)
        with win_launcher(), self.assertRaises(ValueError):
            launcher.switch(str(self.app), "0.3.1")
        self.assertEqual(self.target(), "0.3.0")

    def test_failed_last_rename_puts_current_back(self):
        """第 3 步（new 改名为 current）失败（比如杀毒软件占着）：把旧的改回 current，不留 current 不在的空窗。"""
        make_version(self.app, "0.3.1")
        real, calls = os.rename, []

        def flaky(src, dst):
            calls.append((src, dst))
            if os.path.basename(str(src)).startswith("current.new-"):
                raise PermissionError(13, "in use")
            return real(src, dst)
        with win_launcher(), mock.patch.object(os, "rename", flaky), self.assertRaises(PermissionError):
            launcher.switch(str(self.app), "0.3.1")
        self.assertEqual(self.target(), "0.3.0")
        self.assertEqual(self.leftovers(), [])

    def test_rejects_backslash_version(self):
        with win_launcher(), self.assertRaises(ValueError):
            launcher.switch(str(self.app), "..\\x")

    def interrupted(self, new="0.3.1", old="0.3.0"):
        """模拟第 2 步之后被打断：current 已改名为 current.old-*，current.new-* 还没改成 current。"""
        make_version(self.app, new)
        os.rename(str(self.app / "current"), str(self.app / "current.old-7"))
        os.symlink(os.path.join("versions", new), str(self.app / "current.new-7"))

    def test_heal_prefers_link_matching_probation_target(self):
        self.interrupted()
        update.write_state({"status": "probation", "from": "0.3.0", "to": "0.3.1", "token": "t", "starts": 0,
                            "deadline": time.time() + 400})
        with win_launcher():
            self.assertTrue(launcher.heal_current(str(self.app)))
        self.assertEqual(self.target(), "0.3.1")
        self.assertEqual(self.leftovers(), [])

    def test_heal_prefers_link_matching_confirmed_version(self):
        """手工切回在锁里先切后记：被打断时状态还是原来的版本，补救按状态选旧链接。"""
        self.interrupted()
        with win_launcher():
            launcher.heal_current(str(self.app))
        self.assertEqual(self.target(), "0.3.0")
        self.assertEqual(self.leftovers(), [])

    def test_heal_with_only_old_link_restores_it(self):
        os.rename(str(self.app / "current"), str(self.app / "current.old-9"))
        with win_launcher():
            launcher.heal_current(str(self.app))
        self.assertEqual(self.target(), "0.3.0")

    def test_heal_removes_stray_links_when_current_exists(self):
        make_version(self.app, "0.3.1")
        os.symlink(os.path.join("versions", "0.3.1"), str(self.app / "current.new-3"))
        with win_launcher():
            launcher.heal_current(str(self.app))
        self.assertEqual(self.target(), "0.3.0")
        self.assertEqual(self.leftovers(), [])

    def test_decide_heals_before_counting(self):
        self.interrupted()
        update.write_state({"status": "probation", "from": "0.3.0", "to": "0.3.1", "token": "t", "starts": 0,
                            "deadline": time.time() + 400, "window": 400})
        with win_launcher():
            st = launcher.decide(str(self.app))
        self.assertEqual(st["starts"], 1)
        self.assertEqual(self.target(), "0.3.1")

    def test_posix_decide_does_not_heal(self):
        self.interrupted()
        launcher.decide(str(self.app))
        self.assertFalse(os.path.lexists(str(self.app / "current")))


@MOCKED
class DecideWindowsTest(WinBase):
    def probation(self, **kw):
        make_version(self.app, "0.3.1")
        st = {"status": "probation", "from": "0.3.0", "to": "0.3.1", "token": "t", "starts": 0,
              "deadline": time.time() - 10, "window": 400, "boot": launcher.boot_time()}
        st.update(kw)
        update.write_state(st)
        with win_launcher():
            launcher.switch(str(self.app), "0.3.1")

    def test_fresh_round_counts_as_reboot(self):
        """快速启动的「关机」认不出开机时刻变化：外层这次登录新起的第一轮当作重启过，过了 deadline 再给一次试用期。"""
        self.probation()
        with win_launcher():
            st = launcher.decide(str(self.app), fresh=True)
        self.assertEqual(st["status"], "probation")
        self.assertTrue(st["extended"])
        self.assertEqual(self.target(), "0.3.1")

    def test_not_fresh_times_out_and_rolls_back(self):
        self.probation()
        with win_launcher():
            st = launcher.decide(str(self.app))
        self.assertEqual((st["status"], st["reason"]), ("rolled_back", "timeout"))
        self.assertEqual(self.target(), "0.3.0")

    def test_fresh_only_extends_once(self):
        self.probation(extended=True)
        with win_launcher():
            st = launcher.decide(str(self.app), fresh=True)
        self.assertEqual(st["status"], "rolled_back")

    def test_rollback_to_pre_windows_version_fails_safe(self):
        """from 是不支持 Windows 的旧版本：不切过去（那里的启动器跑不起来），按切不回处理、接着跑新版本。"""
        shutil.rmtree(str(self.app / "versions" / "0.3.0"))
        make_version(self.app, "0.3.0", capable=False)
        self.probation(starts=2)
        with win_launcher():
            st = launcher.decide(str(self.app))
        self.assertEqual(st["status"], "rollback_failed")
        self.assertEqual(self.target(), "0.3.1")

    def test_write_state_retries_while_file_is_open(self):
        real, calls = os.replace, []

        def flaky(a, b):
            calls.append(1)
            if len(calls) < 3:
                raise PermissionError("in use")
            real(a, b)
        with win_launcher(), mock.patch.object(launcher.os, "replace", flaky), \
                mock.patch.object(launcher.time, "sleep", lambda s: None):
            launcher.write_state(str(self.app), {"status": "confirmed", "version": "0.3.9"})
        self.assertEqual(update.read_state()["version"], "0.3.9")
        self.assertEqual(len(calls), 3)

    def test_unbiased_clock_falls_back(self):
        self.assertIsInstance(launcher.unbiased_clock(), float)


# ---------- 启动器：看门狗、一轮、常驻外层 ----------
@MOCKED
class WatchdogWindowsTest(WinBase):
    def setUp(self):
        super().setUp()
        self.home = config.home()
        (self.home / "db").mkdir(parents=True, exist_ok=True)
        make_version(self.app, "0.3.1")
        update.write_state({"status": "probation", "from": "0.3.0", "to": "0.3.1", "token": "t1", "starts": 1,
                            "deadline": 100.0})

    def test_writes_marked_stop_request_then_kills(self):
        now, alive, killed = [0.0], {"v": True}, []
        did = launcher.watch(str(self.app), 1, "t1", 0.0, clock=lambda: now[0],
                             sleep=lambda s: now.__setitem__(0, now[0] + s), alive=lambda: alive["v"],
                             stop=lambda: launcher.request_stop(str(self.home)), force=lambda: killed.append(1),
                             kill=lambda *a: self.fail("Windows 上不能 os.kill"))
        self.assertTrue(did)
        self.assertEqual((self.home / "db" / "daemon.stop").read_text().strip(), launcher.WATCHDOG_MARK)
        self.assertEqual(killed, [1])
        self.assertTrue(update.read_state()["timed_out"])

    def test_user_stop_request_is_not_overwritten(self):
        (self.home / "db" / "daemon.stop").write_text("stop\n")
        self.assertFalse(launcher.request_stop(str(self.home)))
        self.assertEqual((self.home / "db" / "daemon.stop").read_text(), "stop\n")

    def test_once_runs_real_version_dir_and_starts_watchdog(self):
        with win_launcher():
            launcher.switch(str(self.app), "0.3.1")
        update.write_state({"status": "probation", "from": "0.3.0", "to": "0.3.1", "token": "t1", "starts": 0,
                            "deadline": time.time() + 400, "window": 400})
        seen = {}

        class P:
            pid = 4242

            def __init__(self, argv, **kw):
                seen["argv"], seen["kw"] = argv, kw

            def poll(self):
                return 0

            def wait(self):
                return 75

            def kill(self):
                pass
        started = []
        real_thread = __import__("threading").Thread

        def thread(*a, **kw):
            started.append(kw.get("name"))
            return real_thread(target=lambda: None)
        with win_launcher(), mock.patch("threading.Thread", thread):
            code = launcher.once(str(self.app), str(self.home), popen=P)
        self.assertEqual(code, 75)
        self.assertEqual(seen["argv"][-1], os.path.realpath(str(self.app / "versions" / "0.3.1")))
        self.assertEqual(seen["kw"]["cwd"], str(self.home))
        self.assertEqual(started, ["launcher-watchdog"])
        self.assertEqual(update.read_state()["starts"], 1)

    def test_once_without_current_fails(self):
        os.unlink(str(self.app / "current"))
        update.write_state({"status": "confirmed", "version": "0.3.0"})
        with mock.patch.object(launcher, "WINDOWS", True), \
                mock.patch.object(launcher, "heal_current", lambda app, st=None: False):
            self.assertEqual(launcher.once(str(self.app), str(self.home), popen=lambda *a, **k: self.fail()), 1)


@MOCKED
class SuperviseTest(WinBase):
    def setUp(self):
        super().setUp()
        self.home = config.home()
        (self.home / "service.env").write_text("# x\nFOO=bar\n", encoding="utf-8")

    def run_sup(self, codes, on_round=None, max_rounds=0):
        """codes：每一轮的退出码；on_round(i) 在第 i 轮结束前调用（写停机请求之类）。"""
        calls, sleeps = [], []
        it = iter(codes)

        class P:
            def __init__(s, argv, **kw):
                calls.append((argv, kw))

            def wait(s):
                i = len(calls)
                if on_round:
                    on_round(i)
                return next(it)
        now = [0.0]
        rc = launcher.supervise(str(self.app), str(self.home), popen=P, sleep=sleeps.append,
                                clock=lambda: now[0], max_rounds=max_rounds)
        return rc, calls, sleeps

    def stop(self, text):
        (self.home / "db" / "daemon.stop").write_text(text, encoding="utf-8")

    def test_round_codes_and_user_stop(self):
        rc, calls, sleeps = self.run_sup([75, 1, 0], on_round=lambda i: i == 3 and self.stop("stop\n"))
        self.assertEqual(rc, 0)
        self.assertEqual(len(calls), 3)
        self.assertEqual(sleeps, [launcher.RESTART_DELAY])  # 75 立即下一轮；1 等 10 秒；用户停机就退出
        self.assertIn("--fresh", calls[0][0])
        self.assertNotIn("--fresh", calls[1][0])
        argv, kw = calls[0]
        self.assertEqual(argv[1:5], [str(self.app / "launcher.py"), "once", "--home", str(self.home)])
        self.assertEqual(kw["cwd"], str(self.app))
        self.assertEqual(kw["env"]["FOO"], "bar")
        self.assertEqual(kw["env"]["TICKETD_SUPERVISOR_PID"], str(os.getpid()))
        self.assertFalse((self.home / "db" / "winsvc.pid").exists())
        self.assertFalse((self.home / "db" / "daemon.stop").exists())

    def test_watchdog_stop_runs_next_round_immediately(self):
        rc, calls, sleeps = self.run_sup([0, 0], on_round=lambda i: self.stop("watchdog\n" if i == 1 else "stop\n"))
        self.assertEqual((rc, len(calls), sleeps), (0, 2, []))

    def test_stale_stop_request_is_cleared_at_start(self):
        (self.home / "db").mkdir(parents=True, exist_ok=True)
        self.stop("stop\n")
        rc, calls, _ = self.run_sup([1], max_rounds=1)
        self.assertEqual(len(calls), 1)

    def test_falls_back_to_previous_launcher_after_quick_failures(self):
        (self.app / "launcher.prev.py").write_text(LAUNCHER)
        rc, calls, _ = self.run_sup([1, 1, 1, 1], max_rounds=4)
        scripts = [c[0][1] for c in calls]
        self.assertEqual(scripts[:3], [str(self.app / "launcher.py")] * 3)
        self.assertEqual(scripts[3], str(self.app / "launcher.prev.py"))

    def test_second_supervisor_exits(self):
        (self.home / "db").mkdir(parents=True, exist_ok=True)
        f = open(str(self.home / "db" / "winsvc.lock"), "a+")
        try:
            launcher._lock_nb(f.fileno())
            sleeps = []
            child = subprocess.run([sys.executable, "-c", (
                "import sys; sys.path.insert(0, %r); from ticketd import launcher; "
                "sys.exit(launcher.supervise(%r, %r, sleep=lambda s: None, popen=None))") % (
                str(REPO), str(self.app), str(self.home))], capture_output=True, text=True, timeout=30)
            self.assertEqual(child.returncode, 1, child.stderr)
        finally:
            f.close()

    def test_win_main_parses_home(self):
        got = {}
        with mock.patch.object(launcher, "WINDOWS", True), \
                mock.patch.object(launcher, "supervise", lambda app, home: got.setdefault("s", home) and 0), \
                mock.patch.object(launcher, "once", lambda app, home, fresh=False: got.setdefault("o", (home, fresh))
                                  and 0):
            launcher.main(["supervise", "--home", "/h"])
            launcher.main(["once", "--home", "/h2", "--fresh"])
        self.assertEqual(got, {"s": "/h", "o": ("/h2", True)})


# ---------- update / bootstrap 的 Windows 分支 ----------
@MOCKED
class UpdateWindowsTest(WinBase):
    def tgz(self, version, launcher_text=LAUNCHER, extra=None):
        files = {"ticketd/launcher.py": launcher_text, "ticketd/daemon.py": ""}
        files.update(extra or {})
        p = self.tmp / ("larkyard-%s.tar.gz" % version)
        p.write_bytes(signing.package(version, files))
        return p

    def test_unpack_skips_vendor_and_refuses_pre_windows_package(self):
        with on_windows():
            vd = update.unpack(self.tgz("0.3.1", extra={"vendor/bridge/x:y.js": "1"}), "0.3.1")
            self.assertFalse((vd / "vendor").exists())
            with self.assertRaises(update.UpdateError):
                update.unpack(self.tgz("0.3.2", OLD_LAUNCHER), "0.3.2")
        self.assertFalse((self.app / "versions" / "0.3.2").exists())

    def test_posix_unpack_keeps_vendor(self):
        vd = update.unpack(self.tgz("0.3.1", extra={"vendor/a.txt": "1"}), "0.3.1")
        self.assertTrue((vd / "vendor" / "a.txt").is_file())

    def test_rollback_target_skips_pre_windows_versions(self):
        make_version(self.app, "0.2.9")
        make_version(self.app, "0.2.8", capable=False)
        make_version(self.app, "0.3.1")
        with win_launcher():
            launcher.switch(str(self.app), "0.3.1")
        update.write_state({"status": "confirmed", "version": "0.3.1", "previous": "0.3.0"})
        shutil.rmtree(str(self.app / "versions" / "0.3.0"))
        make_version(self.app, "0.3.0", capable=False)
        with on_windows():
            self.assertEqual(update.rollback_target(), "0.2.9")
        self.assertEqual(update.rollback_target(), "0.3.0")

    def test_prune_skips_busy_dirs_on_windows(self):
        for v in ("0.1.0", "0.2.0", "0.2.5", "0.2.9"):
            make_version(self.app, v)
            os.utime(str(self.app / "versions" / v), (1, 1))
        real = os.replace

        def busy(a, b):
            if a.endswith("0.1.0"):
                raise PermissionError("in use")
            real(a, b)
        with on_windows(), mock.patch.object(update.os, "replace", busy):
            removed = update.prune(keep=2)
        self.assertNotIn("0.1.0", removed)
        self.assertTrue((self.app / "versions" / "0.1.0" / "bin" / "ticketd").is_file())  # 整个留着，不是删了一半
        self.assertFalse(any(".trash-" in n for n in os.listdir(str(self.app / "versions"))))

    def test_install_launcher_keeps_previous_on_windows(self):
        vd = make_version(self.app, "0.3.1")
        (vd / "ticketd" / "launcher.py").write_text(LAUNCHER + "\n# new\n")
        with on_windows():
            self.assertTrue(update.install_launcher(vd))
        self.assertEqual((self.app / "launcher.prev.py").read_text(), LAUNCHER)
        self.assertTrue((self.app / "launcher.py").read_text().endswith("# new\n"))

    def test_install_launcher_posix_has_no_prev(self):
        vd = make_version(self.app, "0.3.1")
        (vd / "ticketd" / "launcher.py").write_text(LAUNCHER + "\n# new\n")
        self.assertTrue(update.install_launcher(vd))
        self.assertFalse((self.app / "launcher.prev.py").exists())

    def test_confirm_does_not_touch_bridge_on_windows(self):
        make_version(self.app, "0.3.1")
        update.write_state({"status": "probation", "from": "0.3.0", "to": "0.3.1", "token": "t", "starts": 1,
                            "deadline": time.time() + 100})
        from ticketd import bridge
        with on_windows(), mock.patch.object(bridge, "note_pending", lambda con: self.fail("Windows 不换 bridge")):
            self.assertTrue(update.confirm(self.con, version="0.3.1"))

    def test_disabled_reason_says_rerun_install_on_windows(self):
        os.environ["TICKETD_UPDATE_URL"] = "file:///nowhere"
        with on_windows():
            why = update.disabled_reasons(repo=REPO, probe=False)
        self.assertTrue(any("重跑一次安装那一行" in w for w in why), why)
        self.assertTrue(any("ticket update adopt" in w for w in update.disabled_reasons(repo=REPO, probe=False)))

    def test_is_link_and_managed_with_symlink(self):
        self.assertTrue(host.is_link(self.app / "current"))
        self.assertFalse(host.is_link(self.app / "versions"))
        self.assertTrue(update.is_managed(self.app / "versions" / "0.3.0"))

    def test_manual_rollback_switches_under_lock(self):
        make_version(self.app, "0.2.9")
        held = []
        real_switch = launcher.switch

        def switch(app, v):
            p = os.path.join(app, launcher.STATE + ".lock")
            fd = os.open(p, os.O_RDWR)
            try:
                import fcntl
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    held.append(False)
                    fcntl.flock(fd, fcntl.LOCK_UN)
                except OSError:
                    held.append(True)
            finally:
                os.close(fd)
            real_switch(app, v)
        if not hasattr(os, "fork"):
            self.skipTest("flock")
        metrics.kv_set(self.con, "update.rollback_request", "0.2.9")
        u = update.Updater(self.con)
        with mock.patch.object(launcher, "switch", switch):
            self.assertTrue(u._manual_rollback("0.2.9", None))
        self.assertEqual(held, [True])
        self.assertEqual(update.read_state()["version"], "0.2.9")


# ---------- 包格式 ----------
class PkgFmtTest(unittest.TestCase):
    def test_crlf_only_for_cmd_and_ps1(self):
        self.assertEqual(pkgfmt.for_package("bin/ticket.cmd", b"a\nb\r\n"), b"a\r\nb\r\n")
        self.assertEqual(pkgfmt.for_package("scripts/windows/x.ps1", b"a\n"), b"a\r\n")
        self.assertEqual(pkgfmt.for_package("bin/ticket", b"a\n"), b"a\n")

    def test_globs_match_gitattributes(self):
        attrs = (REPO / ".gitattributes").read_text(encoding="utf-8")
        crlf = sorted(l.split()[0] for l in attrs.splitlines() if "eol=crlf" in l)
        self.assertEqual(crlf, sorted(pkgfmt.CRLF_GLOBS))

    def test_windows_problems(self):
        bad = dict(pkgfmt.windows_problems([
            "ok/a.txt", "x/aux.js", "x/b:c", "x/d.", "x/e ", "Docs/a", "docs/b", "f/G.txt", "f/g.txt",
            "l/" + "a" * 200]))
        self.assertNotIn("ok/a.txt", bad)
        for p in ("x/aux.js", "x/b:c", "x/d.", "x/e ", "docs/b", "f/g.txt", "l/" + "a" * 200):
            self.assertIn(p, bad)

    def test_repo_has_no_windows_problems(self):
        out = subprocess.run(["git", "-C", str(REPO), "ls-files", "-z"], capture_output=True)
        if out.returncode != 0:
            self.skipTest("不是 git 克隆")
        paths = [p for p in out.stdout.decode("utf-8").split("\0") if p and not p.startswith("bridge/")]
        self.assertEqual(pkgfmt.windows_problems(paths), [])


def _git(repo, *args):
    env = dict(os.environ, GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@example.com", GIT_COMMITTER_NAME="t",
               GIT_COMMITTER_EMAIL="t@example.com")
    return subprocess.run(["git", "-C", str(repo)] + list(args), check=True, capture_output=True, env=env).stdout


class OnePackageTest(unittest.TestCase):
    """同一个包给所有平台：.cmd / .ps1 在包里是 CRLF；仓库文件名 Windows 建不出来就不发，vendor/ 只告警。"""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp()).resolve()
        self.addCleanup(shutil.rmtree, str(self.tmp), True)
        self.repo = self.tmp / "repo"
        (self.repo / "bin").mkdir(parents=True)
        _git(self.repo, "init", "-q")
        _git(self.repo, "config", "core.autocrlf", "false")
        (self.repo / "bin" / "ticket.cmd").write_bytes(b"@echo off\nrem x\n")
        (self.repo / "bin" / "ticket").write_bytes(b"#!/bin/sh\necho\n")
        _git(self.repo, "add", "-A")
        _git(self.repo, "commit", "-qm", "x")
        sys.path.insert(0, str(REPO / "scripts"))
        import release
        self.release = release

    def members(self, data: bytes) -> dict:
        with tarfile.open(fileobj=io.BytesIO(data), mode="r:gz") as tf:
            return {m.name: tf.extractfile(m).read() for m in tf.getmembers() if m.isreg()}

    def test_cmd_files_are_crlf_and_deterministic(self):
        a = self.release.build_package(self.repo, "HEAD", "0.3.16", 0)
        b = self.release.build_package(self.repo, "HEAD", "0.3.16", 0)
        self.assertEqual(a, b)
        m = self.members(a)
        self.assertEqual(m["larkyard-0.3.16/bin/ticket.cmd"], b"@echo off\r\nrem x\r\n")
        self.assertEqual(m["larkyard-0.3.16/bin/ticket"], b"#!/bin/sh\necho\n")

    @unittest.skipIf(WIN, "Windows 上本来就建不出 aux.txt（git add 失败），这条只在别的系统上验发版会挡住")
    def test_windows_illegal_repo_path_blocks_release(self):
        (self.repo / "aux.txt").write_text("x")
        _git(self.repo, "add", "-A")
        _git(self.repo, "commit", "-qm", "y")
        with self.assertRaises(self.release.ReleaseError) as e:
            self.release.build_package(self.repo, "HEAD", "0.3.16", 0)
        self.assertIn("aux.txt", str(e.exception))

    def test_vendor_problem_only_warns(self):
        f = self.tmp / "x.js"
        f.write_text("1")
        err = io.StringIO()
        with mock.patch.object(sys, "stderr", err):
            data = self.release.build_package(self.repo, "HEAD", "0.3.16", 0,
                                              extra=[("vendor/bridge/node_modules/a:b.js", "100644", f)])
        self.assertIn("larkyard-0.3.16/vendor/bridge/node_modules/a:b.js", self.members(data))
        self.assertIn("vendor/bridge/node_modules/a:b.js", err.getvalue())

    def test_copy_tracked_matches_package(self):
        dest = self.tmp / "vd"
        update.copy_tracked(self.repo, dest)
        self.assertEqual((dest / "bin" / "ticket.cmd").read_bytes(), b"@echo off\r\nrem x\r\n")
        self.assertEqual((dest / "bin" / "ticket").read_bytes(), b"#!/bin/sh\necho\n")


@MOCKED
class SshKeygenWindowsTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.env = dict(os.environ)
        updsig._probe_cache.clear()

    def tearDown(self):
        os.environ.clear()
        os.environ.update(self.env)
        updsig._probe_cache.clear()
        shutil.rmtree(str(self.tmp), ignore_errors=True)

    def fake(self, d: Path) -> str:
        d.mkdir(parents=True, exist_ok=True)
        p = d / "ssh-keygen.exe"
        p.write_text("")
        return str(p)

    def test_ignores_path_and_uses_fixed_candidates(self):
        on_path = self.fake(self.tmp / "evil")
        self.fake(self.tmp / "evil2")
        os.environ["PATH"] = str(self.tmp / "evil")
        os.environ["ProgramW6432"] = os.environ["ProgramFiles"] = str(self.tmp / "pf")
        os.environ["SystemRoot"] = str(self.tmp / "win")
        git = self.fake(self.tmp / "pf" / "Git" / "usr" / "bin")
        sysssh = self.fake(self.tmp / "win" / "System32" / "OpenSSH")
        with on_windows(), mock.patch.object(updsig, "_probe", lambda exe: exe == sysssh):
            self.assertEqual(updsig.ssh_keygen(), sysssh)  # Git 的那个验不过探测签名：用系统 OpenSSH
        with on_windows(), mock.patch.object(updsig, "_probe", lambda exe: True):
            self.assertEqual(updsig.ssh_keygen(), git)
        self.assertNotIn(on_path, updsig._windows_ssh_keygen_candidates())

    def test_none_found(self):
        os.environ["ProgramW6432"] = os.environ["ProgramFiles"] = str(self.tmp / "pf")
        os.environ["SystemRoot"] = str(self.tmp / "win")
        with on_windows(), mock.patch.object(updsig, "_windows_ssh_keygen_candidates",
                                             lambda: [str(self.tmp / "none.exe")]):
            exe = updsig.ssh_keygen()
            self.assertEqual(exe, str(self.tmp / "none.exe"))  # 最后一个固定候选（系统 OpenSSH），不按 PATH 找
            self.assertFalse(updsig.verify_available())
            with self.assertRaises(ValueError):
                updsig.fingerprint(updsig.PROBE_KEY)  # 找不到 ssh-keygen：如实报错，不是崩


# ---------- 服务布局 ----------
@MOCKED
class LayoutTest(TicketdTestCase):
    def test_managed_task_runs_launcher_from_app_dir(self):
        from ticketd import wininstall
        with on_windows():
            lay = wininstall.Layout(managed=True, repo=Path("/c/clone"))
            xml = wininstall.task_xml("PC\\me", lay)
        self.assertIn('launcher.py" supervise --home "', xml)
        self.assertIn("<WorkingDirectory>%s</WorkingDirectory>" % update.app_dir(), xml)
        clone = wininstall.task_xml("PC\\me", wininstall.Layout(repo=Path("/c/clone")))
        self.assertIn("-m ticketd.winsvc run --home", clone)
        self.assertIn("<WorkingDirectory>/c/clone</WorkingDirectory>", clone)

    def test_managed_path_drops_clone_bin(self):
        from ticketd import wininstall
        lay = wininstall.Layout(managed=True, repo=Path("/c/clone"))
        env = wininstall.service_env({}, {"PATH": os.pathsep.join(["/c/clone/bin", "/usr/bin"])}, lay)
        parts = env["PATH"].split(os.pathsep)
        self.assertEqual(parts[0], str(update.current_link() / "bin"))
        self.assertNotIn("/c/clone/bin", parts)
        back = wininstall.service_env({}, {"PATH": env["PATH"]}, wininstall.Layout(repo=Path("/c/clone")))
        self.assertNotIn(str(update.current_link() / "bin"), back["PATH"].split(os.pathsep))


# ---------- 切换（winadopt） ----------
class FakeOps:
    def __init__(self, fail=None, bridge=None):
        self.calls, self.fail, self.bridge = [], fail, bridge
        self.wininstall = SimpleNamespace(label=lambda: "dev.larkyard.ticketd")

    def _do(self, name, *a):
        self.calls.append((name,) + a)
        if self.fail == name:
            raise RuntimeError("boom")

    def stop_service(self):
        self._do("stop")

    def wait_daemon_gone(self):
        return True

    def install_service(self, managed, repo):
        self._do("install", managed)
        if managed:
            config.heartbeat_path().parent.mkdir(parents=True, exist_ok=True)
            config.heartbeat_path().write_text("")
            os.utime(str(config.heartbeat_path()), (time.time() + 5, time.time() + 5))

    def restore_service(self, rec, repo):
        self.calls.append(("restore", rec["backup"]["service_env"]))

    def user_path(self):
        return "C:\\clone\\bin;C:\\x"

    def service_env_text(self):
        return "PATH=old\n"

    def task_xml(self):
        return "<Task/>"

    def bridge_start(self, profile, managed=True, repo=None):
        self.calls.append(("bridge", managed))
        return self.bridge


@MOCKED
class AdoptTest(TicketdTestCase):
    def setUp(self):
        super().setUp()
        self.k = SimpleNamespace(**{n: signing.keygen(self.tmp, n) for n in ("main", "backup")})
        self.src = signing.Source(self.tmp / "source", self.k.main)
        os.environ["TICKETD_UPDATE_URL"] = self.src.url
        os.environ["TICKETD_UPDATE_CHANNEL"] = "stable"
        update.trust(self.con, signing.pub(self.k.main), signing.fp(self.k.main), signing.pub(self.k.backup),
                     signing.fp(self.k.backup))
        self.repo = self.tmp / "clone"
        (self.repo / "ticketd").mkdir(parents=True)
        (self.repo / "ticketd" / "winsvc.py").write_text("")
        (self.repo / "ticketd" / "__init__.py").write_text('__version__ = "0.3.15"\n')
        self.ws = self.tmp / "ws"
        self.ws.mkdir()
        (self.ws / "CLAUDE.md").write_text("命令：`%s/bin/ticket`\n" % self.repo.as_posix(), encoding="utf-8")
        os.environ["TICKETD_WORKSPACE"] = str(self.ws)

    def publish(self, version="0.3.16", seq=5, launcher_text=LAUNCHER):
        self.src.add_package(version, signing.package(version, {"ticketd/launcher.py": launcher_text,
                                                                "ticketd/daemon.py": "",
                                                                "vendor/bridge/a.js": "x"}))
        return self.src.manifest(version, seq)

    def adopt(self, ops):
        from ticketd import winadopt
        with on_windows(ssh=True), mock.patch.object(winadopt, "can_junction", lambda: True):
            return winadopt.adopt(self.con, repo=self.repo, ops=ops, heartbeat_wait=3, sleep=lambda s: None)

    def test_fetch_allows_equal_seq_and_writes_no_pending(self):
        from ticketd import winadopt
        self.publish(seq=5)
        metrics.kv_set(self.con, "update.max_seq", "5")
        with on_windows(ssh=True):
            pkg, data, sig, m = winadopt.fetch_release(self.con)
        self.assertEqual(m["version"], "0.3.16")
        self.assertTrue(pkg.is_file())
        self.assertIsNone(update.kv_json(self.con, "update.pending"))

    def test_fetch_refuses_pre_windows_version(self):
        from ticketd import winadopt
        self.publish(launcher_text=OLD_LAUNCHER)
        with on_windows(ssh=True), self.assertRaises(winadopt.AdoptError) as e:
            winadopt.fetch_release(self.con)
        self.assertIn("还不支持 Windows 自动更新", str(e.exception))

    def test_fetch_refuses_bad_signature(self):
        from ticketd import winadopt
        self.publish()
        (self.src.root / "channels" / "stable" / "manifest.json.sig").write_bytes(b"x")
        with on_windows(ssh=True), self.assertRaises(winadopt.AdoptError):
            winadopt.fetch_release(self.con)

    def test_adopt_success(self):
        from ticketd import winadopt
        self.publish()
        ops = FakeOps()
        out = self.adopt(ops)
        self.assertTrue(any(l.startswith("✅ 已切到自动更新") for l in out), out)
        self.assertEqual(update.current_version(), "0.3.16")
        self.assertFalse((update.app_dir() / "versions" / "0.3.16" / "vendor").exists())
        st = update.read_state()
        self.assertEqual((st["status"], st["adopted_from"]), ("confirmed", str(self.repo)))
        self.assertIn("%s/bin/ticket" % update.current_link().as_posix(), (self.ws / "CLAUDE.md").read_text())
        self.assertEqual([c[0] for c in ops.calls], ["stop", "install", "bridge"])
        self.assertEqual(winadopt.read_record()["status"], "done")
        with on_windows(ssh=True):
            self.assertTrue(winadopt.adopted())
            # 再跑一次（重跑安装命令）：不再切
            again = winadopt.adopt(self.con, repo=update.current_link().resolve(), ops=FakeOps())
        self.assertTrue(again[0].startswith("已经是受管安装"))
        # 从原来的克隆里再跑（克隆里的 ticket update adopt / ticket enroll）：也不再切，不动受管安装
        ops2 = FakeOps(fail="heartbeat")
        with on_windows(ssh=True):
            again = winadopt.adopt(self.con, repo=self.repo, ops=ops2)
        self.assertTrue(again[0].startswith("已经是受管安装"), again)
        self.assertEqual(ops2.calls, [])
        self.assertEqual(update.read_state().get("adopted_from"), str(self.repo))

    def test_failure_rolls_back_everything(self):
        from ticketd import winadopt
        self.publish()
        before = (self.ws / "CLAUDE.md").read_text()
        ops = FakeOps(fail="install")
        with self.assertRaises(winadopt.AdoptError) as e:
            self.adopt(ops)
        self.assertIn("已退回原来的安装方式", str(e.exception))
        self.assertIn(("restore", "PATH=old\n"), ops.calls)
        self.assertFalse(os.path.lexists(str(update.current_link())))
        self.assertFalse((update.app_dir() / "launcher.py").exists())
        self.assertEqual((self.ws / "CLAUDE.md").read_text(), before)
        self.assertEqual(update.read_state()["status"], "unadopted")
        self.assertEqual(winadopt.read_record()["status"], "rolled_back")
        self.assertNotIn("bridge", [c[0] for c in ops.calls])

    def test_no_heartbeat_rolls_back_and_restores_workspace(self):
        from ticketd import winadopt
        self.publish()
        before = (self.ws / "CLAUDE.md").read_text()
        ops = FakeOps()
        ops.install_service = lambda managed, repo: ops.calls.append(("install", managed))
        with self.assertRaises(winadopt.AdoptError) as e:
            self.adopt(ops)
        self.assertIn("没有心跳", str(e.exception))
        self.assertEqual((self.ws / "CLAUDE.md").read_text(), before)
        self.assertIn("restore", [c[0] for c in ops.calls])

    def test_bridge_failure_only_warns(self):
        self.publish()
        out = self.adopt(FakeOps(bridge="bridge 没重启成（退出码 1）"))
        self.assertTrue(any(l.startswith("⚠️ bridge 没重启成") for l in out), out)
        self.assertEqual(update.current_version(), "0.3.16")

    def test_blockers(self):
        from ticketd import winadopt
        self.publish()
        os.environ["LARK_CHANNEL"] = "1"
        t = self.new_ticket()
        self.con.execute("UPDATE tickets SET state='running' WHERE id=?", (t["id"] if isinstance(t, dict) else t,))
        self.con.commit()
        with self.assertRaises(winadopt.AdoptError) as e:
            self.adopt(FakeOps())
        self.assertIn("LARK_CHANNEL", str(e.exception))
        self.assertIn("有工单在运行", str(e.exception))
        self.assertFalse(os.path.lexists(str(update.current_link())))

    def test_undo(self):
        from ticketd import winadopt
        self.publish()
        self.adopt(FakeOps())
        ops = FakeOps()
        with on_windows(ssh=True):
            out = winadopt.undo(self.con, ops=ops)
        self.assertFalse(os.path.lexists(str(update.current_link())))
        self.assertEqual(update.read_state()["status"], "unadopted")
        self.assertIn("%s/bin/ticket" % self.repo.as_posix(), (self.ws / "CLAUDE.md").read_text())
        self.assertIn(("install", False), ops.calls)
        self.assertIn(("bridge", False), ops.calls)
        self.assertTrue(any("服务已改回" in l for l in out))
        # 退回后再切：不会因为序号相等或版本被拉黑而切不了
        out = self.adopt(FakeOps())
        self.assertTrue(any(l.startswith("✅") for l in out), out)


@unittest.skipUnless(WIN, "真调 Windows 接口：只在原生 Windows（CI 的 windows-latest）上跑")
class Win32SelfUpdateTest(TicketdTestCase):
    def setUp(self):
        super().setUp()
        self.app = update.app_dir()
        self.app.mkdir(parents=True)
        for v in ("0.3.0", "0.3.1"):
            make_version(self.app, v)

    def test_junction_switch_heal_and_remove(self):
        launcher.switch(str(self.app), "0.3.0")
        cur = self.app / "current"
        self.assertTrue(host.is_link(cur))
        self.assertFalse(os.path.islink(str(cur)))  # 联接点，不是符号链接（普通用户建不了符号链接）
        self.assertTrue((cur / "bin" / "ticketd").is_file())
        launcher.switch(str(self.app), "0.3.1")
        self.assertEqual(os.path.basename(os.path.realpath(str(cur))), "0.3.1")
        self.assertEqual([n for n in os.listdir(str(self.app)) if n.startswith("current.")], [])
        update.write_state({"status": "confirmed", "version": "0.3.1"})
        self.assertTrue(update.is_managed(self.app / "versions" / "0.3.1"))
        os.rename(str(cur), str(self.app / "current.old-1"))
        self.assertTrue(launcher.heal_current(str(self.app)))
        self.assertEqual(os.path.basename(os.path.realpath(str(cur))), "0.3.1")
        launcher._rmlink(str(cur))
        self.assertFalse(os.path.lexists(str(cur)))
        self.assertTrue((self.app / "versions" / "0.3.1" / "bin" / "ticketd").is_file())  # 目标没被删

    def test_clocks(self):
        bt = launcher.boot_time()
        self.assertIsNotNone(bt)
        self.assertLess(bt, time.time())
        a = launcher.unbiased_clock()
        time.sleep(0.05)
        self.assertGreater(launcher.unbiased_clock(), a)

    def test_ticket_cmd_pins_real_version_dir(self):
        """bin\\ticket.cmd 经过联接点运行时，sys.path 里放的是真实的版本目录。"""
        launcher.switch(str(self.app), "0.3.0")
        cmd = (REPO / "bin" / "ticket.cmd").read_text(encoding="ascii")
        code = cmd.split('-c "', 1)[1].split('"', 1)[0].replace("from ticketd.cli import main; sys.exit(main())",
                                                                  "print(sys.path[0])")
        out = subprocess.run([sys.executable, "-c", code, str(self.app / "current" / "bin" / "..")],
                             capture_output=True, text=True)
        self.assertEqual(os.path.normcase(out.stdout.strip()),
                         os.path.normcase(os.path.realpath(str(self.app / "versions" / "0.3.0"))))

    def test_ticket_cmd_survives_its_own_removal(self):
        """`ticket update adopt --undo` 会撤掉 current，正在跑的 bin\\ticket.cmd 随之消失：退出码照样是 Python 的，
        不能变成 cmd 再读下一行时的「The system cannot find the path specified」和 1。"""
        root = self.tmp / "gone"
        (root / "bin").mkdir(parents=True)
        (root / "ticketd").mkdir()
        shutil.copy2(str(REPO / "bin" / "ticket.cmd"), str(root / "bin" / "ticket.cmd"))
        (root / "ticketd" / "__init__.py").write_text("")
        (root / "ticketd" / "cli.py").write_text(
            "import os, sys\n"
            "def main():\n"
            "    os.remove(os.path.join(os.path.dirname(__file__), '..', 'bin', 'ticket.cmd'))\n"
            "    return 3\n", encoding="utf-8")
        env = dict(os.environ, TICKETD_PYTHON=sys.executable)
        p = subprocess.run([str(root / "bin" / "ticket.cmd"), "x"], capture_output=True, text=True, env=env)
        self.assertFalse((root / "bin" / "ticket.cmd").exists())
        self.assertEqual(p.returncode, 3, p.stderr)
        self.assertNotIn("cannot find", p.stderr + p.stdout)


@MOCKED
class CliWindowsTest(TicketdTestCase):
    def test_cmd_entries_run_and_exit_on_one_line(self):
        """bin\\*.cmd 起 Python 和退出写在同一行（真机上的行为见 Win32SelfUpdateTest）。"""
        for name in ("ticket.cmd", "ticketd.cmd"):
            lines = (REPO / "bin" / name).read_bytes().decode("ascii").split("\r\n")
            runs = [l for l in lines if " -c " in l]
            self.assertEqual(len(runs), 2, name)
            self.assertTrue(all(l.endswith(" %* & exit /b") for l in runs), runs)
            self.assertFalse(any(l.startswith("exit /b") for l in lines), name)

    def test_update_status_allowed_on_windows(self):
        from ticketd import cli
        os.environ["TICKETD_UPDATE_URL"] = "file:///nowhere"
        with on_windows(), mock.patch("sys.stdout", new_callable=io.StringIO) as out:
            self.assertEqual(cli.main(["update", "status"]), 0)
        self.assertIn("重跑一次安装那一行", out.getvalue())

    def test_enroll_then_adopt_on_windows(self):
        from ticketd import cli, winadopt
        with on_windows(), mock.patch.object(winadopt, "adopt", lambda con: ["✅ 已切到自动更新"]):
            self.assertEqual(cli._windows_adopt_after_enroll(self.con, ["✅ 已接入控制台"])[-1], "✅ 已切到自动更新")
            self.assertEqual(cli._windows_adopt_after_enroll(self.con, ["没有同意"]), [])
            os.environ["LARKYARD_NO_ADOPT"] = "1"
            self.assertEqual(cli._windows_adopt_after_enroll(self.con, ["✅ 已接入控制台"]), [])
        self.assertEqual(cli._windows_adopt_after_enroll(self.con, ["✅ 已接入控制台"]), [])

    def test_enroll_adopt_failure_is_a_warning(self):
        from ticketd import cli, winadopt

        def boom(con):
            raise winadopt.AdoptError("通道上的 0.3.15 还不支持 Windows 自动更新")
        with on_windows(), mock.patch.object(winadopt, "adopt", boom):
            out = cli._windows_adopt_after_enroll(self.con, ["✅ 已接入控制台"])
        self.assertTrue(out[-1].startswith("⚠️ 还没切到自动更新"))

    def test_workspace_hint_is_powershell_runnable_on_windows(self):
        from ticketd import cli
        with on_windows(), mock.patch.object(host, "git_bash", lambda: r"C:\Git\bin\bash.exe"):
            cmd = cli._sync_workspace_cmd(Path("/c/ws"))
        self.assertTrue(cmd.startswith(r"& 'C:\Git\bin\bash.exe' '"), cmd)
        self.assertIn("/scripts/setup-workspace.sh' '/c/ws' --force", cmd)
        self.assertEqual(cli._sync_workspace_cmd(Path("/w")), "scripts/setup-workspace.sh /w --force")


if __name__ == "__main__":
    unittest.main()
