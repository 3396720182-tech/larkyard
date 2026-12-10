"""平台枚举（openspec platform-enum，平台路线图 P2-2）：system() 只有三个值、未知平台拒；
平台分支都点名，Windows 上没实现的抛 UnsupportedPlatform，不悄悄走 macOS / Linux 的路；POSIX 调用只在 host.py。"""
from __future__ import annotations

import json
import os
import re
import signal
import subprocess
import sys
import tempfile
import time
import tokenize
import io
from pathlib import Path
from unittest import mock

from helpers import REPO, TicketdTestCase

from ticketd import host

WIN = mock.patch.object(host, "system", lambda: host.WINDOWS)


class SystemTest(TicketdTestCase):
    def test_three_values(self):
        for plat, want in (("darwin", "darwin"), ("linux", "linux"), ("linux2", "linux"), ("win32", "windows"),
                           ("cygwin", "windows")):
            with mock.patch.object(host.sys, "platform", plat):
                self.assertEqual(host.system(), want, plat)
        self.assertEqual((host.DARWIN, host.LINUX, host.WINDOWS), ("darwin", "linux", "windows"))

    def test_unknown_platform_is_refused(self):
        for plat in ("freebsd14", "sunos5", "aix"):
            with mock.patch.object(host.sys, "platform", plat):
                with self.assertRaises(host.UnsupportedPlatform):
                    host.system()

    def test_real_is_darwin_ignores_mocked_system(self):
        with mock.patch.object(host, "system", lambda: host.DARWIN):
            self.assertEqual(host.real_is_darwin(), sys.platform == "darwin")
        with mock.patch.object(host, "system", lambda: host.LINUX):
            self.assertEqual(host.real_is_darwin(), sys.platform == "darwin")

    def test_predicates(self):
        for name, d, l, w in (("darwin", 1, 0, 0), ("linux", 0, 1, 0), ("windows", 0, 0, 1)):
            with mock.patch.object(host, "system", lambda n=name: n):
                self.assertEqual((host.is_darwin(), host.is_linux(), host.is_windows()), (bool(d), bool(l), bool(w)))


class WindowsNotImplementedTest(TicketdTestCase):
    """Windows 上不走 POSIX 那套的地方：要么有自己的实现，要么抛错，绝不返回 macOS / Linux 的结果。
    （bridge 服务、进程扫描、进程组在 Windows 上分别由计划任务 winbridge / winsvc 和作业对象 procs.spawn 负责。）"""

    def test_host_paths(self):
        with WIN:
            self.assertEqual(host.shared_tmp(), "")         # Windows 没有共享的 /tmp
            self.assertNotIn("Library", host.lark_cli_data_dir())  # 凭据在注册表里，不是 macOS 的目录

    def test_bridge_service_files(self):
        from ticketd import bridge
        with WIN:
            for fn, args in ((bridge.bridge_label, ("p1",)), (bridge.bridge_service_file, ("p1",)),
                             (bridge.restart_service_file, ("lbl",))):
                with self.assertRaises(host.UnsupportedPlatform, msg=fn.__name__):
                    fn(*args)

    def test_update_service_file(self):
        from ticketd import update
        with WIN, self.assertRaises(host.UnsupportedPlatform):
            update.service_file("dev.larkyard.ticketd")

    def test_process_table(self):
        from ticketd import procs
        from unittest import mock as _m
        with WIN, _m.patch.object(procs.subprocess, "run", side_effect=AssertionError("Windows 不该跑 ps")):
            procs.command_line(os.getpid())  # winapi 的实现；不在真 Windows 上时返回空串
            self.assertEqual(procs.tree(os.getpid()), [])  # tree 约定永不抛异常：拿不到进程表就是空
            with self.assertRaises(host.UnsupportedPlatform):
                procs.scan(str(self.tmp))
            with self.assertRaises(host.UnsupportedPlatform):
                procs.cwd_within([os.getpid()], str(self.tmp))

    def test_file_lock_follows_the_real_host(self):
        """锁用哪套系统接口看本机真实环境：在 macOS / Linux 上模拟 Windows 的测试照样能拿锁（不去 import msvcrt）。"""
        with WIN, open(self.tmp / "lk", "w") as f:
            self.assertTrue(host.file_lock(f, blocking=False))
            host.file_unlock(f)

    def test_posix_helpers(self):
        with WIN:
            with self.assertRaises(host.UnsupportedPlatform):
                host.kill_group(os.getpid(), 0)
            with self.assertRaises(host.UnsupportedPlatform):
                host.spawn_group_kwargs()

    def test_sandbox_settings_do_not_get_mac_rules(self):
        from ticketd import perms
        wd = str(self.tmp / "work")
        os.makedirs(wd)
        with WIN:
            s = perms.build_settings(wd, [])
        self.assertNotIn("allowMachLookup", json.dumps(s))  # macOS 专有的规则不出现在 Windows 的设置里


class PosixHelpersTest(TicketdTestCase):
    """本机（macOS / Linux）上的真实行为：就是原来那几行代码。"""

    def test_file_lock(self):
        p = self.tmp / "lk"
        with open(p, "w") as a, open(p, "w") as b:
            self.assertTrue(host.file_lock(a, blocking=False))
            self.assertFalse(host.file_lock(b, blocking=False))
            host.file_unlock(a)
            self.assertTrue(host.file_lock(b, blocking=False))

    def test_fd_path(self):
        p = (self.tmp / "x.txt").resolve()
        p.write_text("x")
        fd = os.open(str(p), os.O_RDONLY)
        try:
            self.assertEqual(os.path.realpath(host.fd_path(fd)), str(p))
        finally:
            os.close(fd)

    def test_spawn_and_kill_group(self):
        child = subprocess.Popen([sys.executable, "-c", "import subprocess,sys,time;"
                                  "subprocess.Popen([sys.executable,'-c','import time;time.sleep(60)']);time.sleep(60)"],
                                 **host.spawn_group_kwargs())
        try:
            self.assertEqual(os.getpgid(child.pid), child.pid)
            host.kill_group(child.pid, signal.SIGKILL)
            child.wait(10)
        finally:
            if child.poll() is None:
                child.kill()
        end = time.time() + 5
        while time.time() < end:
            try:
                os.killpg(child.pid, 0)
            except ProcessLookupError:
                return
            time.sleep(0.05)
        self.fail("进程组里还有进程")


def _code_only(text):
    """去掉注释和字符串字面量，静态守卫只看代码。"""
    out = list(text)
    offs = [0]
    for line in text.splitlines(True):
        offs.append(offs[-1] + len(line))
    for tok in tokenize.generate_tokens(io.StringIO(text).readline):
        if tok.type in (tokenize.STRING, tokenize.COMMENT):
            for i in range(offs[tok.start[0] - 1] + tok.start[1], offs[tok.end[0] - 1] + tok.end[1]):
                if out[i] != "\n":
                    out[i] = " "
    return "".join(out)


class StaticGuardTest(TicketdTestCase):
    """平台判断和 POSIX 专有调用只在 host.py（launcher.py 按设计不导入 ticketd，例外）。"""
    ALLOWED = {"host.py", "launcher.py"}
    RULES = (
        (r"\bsys\.platform\b", "sys.platform（用 host.system()）"),
        (r"^\s*import fcntl\b|^\s*from fcntl import", "import fcntl（用 host.file_lock / fd_path）"),
        (r"\bos\.killpg\(", "os.killpg（用 host.kill_group）"),
        (r"\bos\.fork\(", "os.fork"),
        (r"\bstart_new_session\s*=\s*True", "start_new_session=True（用 host.spawn_group_kwargs()）"),
    )

    def test_no_platform_code_outside_host(self):
        bad = []
        for p in sorted((REPO / "ticketd").glob("*.py")):
            if p.name in self.ALLOWED:
                continue
            code = _code_only(p.read_text(encoding="utf-8"))
            for rx, why in self.RULES:
                for m in re.finditer(rx, code, re.M):
                    bad.append("%s:%d %s" % (p.name, code.count("\n", 0, m.start()) + 1, why))
        self.assertEqual(bad, [])

    def test_no_either_or(self):
        bad = []
        for p in sorted((REPO / "ticketd").glob("*.py")):
            code = _code_only(p.read_text(encoding="utf-8"))
            # 「不是 Linux 就当 Mac」不行；「不是 Linux 就报错」（紧接着的一行是 raise）可以
            for m in re.finditer(r"\bnot\s+(?:host\.)?is_linux\(\):[ \t]*\n([ \t]*\S+)", code):
                if not m.group(1).strip().startswith("raise"):
                    bad.append("%s:%d" % (p.name, code.count("\n", 0, m.start()) + 1))
            for m in re.finditer(r"\bnot\s+(?:host\.)?is_linux\(\)(?!:[ \t]*\n)", code):
                bad.append("%s:%d" % (p.name, code.count("\n", 0, m.start()) + 1))
            for m in re.finditer(r"\bsystem\(\)\s*[=!]=\s*\"([a-z0-9]+)\"", p.read_text(encoding="utf-8")):
                if m.group(1) not in ("darwin", "linux", "windows"):
                    bad.append("%s: system() == %r" % (p.name, m.group(1)))
        self.assertEqual(bad, [])
