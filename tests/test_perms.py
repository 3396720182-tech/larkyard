from __future__ import annotations

import json
import os
from pathlib import Path
from unittest import mock

from helpers import TicketdTestCase


def on(system):
    from ticketd import host
    return mock.patch.object(host, "system", lambda: system)


class PermsTest(TicketdTestCase):
    @on("darwin")
    def test_settings_shape(self):
        from ticketd import config, perms
        work = self.tmp / "work" / "T0001-x"
        work.mkdir(parents=True)
        proj = self.tmp / "proj"
        proj.mkdir()
        s = perms.build_settings(str(work), [str(proj)])
        allow = s["permissions"]["allow"]
        self.assertIn("Edit(/%s/**)" % work, allow)
        self.assertIn("Write(/%s/**)" % proj, allow)
        self.assertTrue(allow[allow.index("Edit(/%s/**)" % work)].startswith("Edit(//"))
        self.assertIn("Bash(lark-cli im +messages-send:*)", s["permissions"]["deny"])
        sb = s["sandbox"]
        self.assertIn("Bash(lark-cli im messages forward:*)", s["permissions"]["deny"])
        self.assertTrue(sb["enabled"])
        self.assertFalse(sb["allowUnsandboxedCommands"])
        w = sb["filesystem"]["allowWrite"]
        self.assertIn(str(work), w)
        self.assertIn(str(proj), w)
        self.assertNotIn(str(config.db_dir().resolve()), w)
        self.assertIn(str(Path.home() / "Library" / "Application Support" / "lark-cli"), w)
        self.assertIn("/private/tmp", w)
        self.assertEqual(sb["network"]["allowedDomains"], ["*"])
        self.assertIn("com.apple.trustd.agent", sb["network"]["allowMachLookup"])
        self.assertTrue(sb["failIfUnavailable"])

    @on("linux")
    def test_settings_linux(self):
        from ticketd import perms
        work = self.tmp / "work" / "T0001-x"
        work.mkdir(parents=True)
        os.environ["HOME"] = str(self.tmp / "h")
        (self.tmp / "h" / ".local" / "share" / "lark-cli").mkdir(parents=True)
        os.environ.pop("LARKSUITE_CLI_DATA_DIR", None)
        s = perms.build_settings(str(work), [])
        sb = s["sandbox"]
        w = sb["filesystem"]["allowWrite"]
        self.assertIn(str(work), w)
        self.assertIn(str(Path.home() / ".local" / "share" / "lark-cli"), w)
        self.assertIn("/tmp", w)
        self.assertNotIn("/private/tmp", w)
        self.assertFalse(any("Library" in p for p in w))
        self.assertEqual(sb["network"], {"allowedDomains": ["*"]})  # mach 服务是 macOS 才有的
        self.assertTrue(sb["enabled"] and sb["failIfUnavailable"])
        self.assertFalse(sb["allowUnsandboxedCommands"])
        self.assertIn("Edit(/%s/**)" % work, s["permissions"]["allow"])

    @on("linux")
    def test_lark_cli_data_dir_linux(self):
        from ticketd import host
        os.environ["LARKSUITE_CLI_DATA_DIR"] = "/srv/lark"
        self.assertEqual(host.lark_cli_data_dir(), "/srv/lark/lark-cli")
        os.environ["LARKSUITE_CLI_DATA_DIR"] = "relative/dir"  # lark-cli 不认相对路径，退回默认
        self.assertEqual(host.lark_cli_data_dir(), str(Path.home() / ".local" / "share" / "lark-cli"))

    @on("darwin")
    def test_lark_cli_data_dir_darwin_ignores_linux_override(self):
        from ticketd import host
        os.environ["LARKSUITE_CLI_DATA_DIR"] = "/srv/lark"
        self.assertEqual(host.lark_cli_data_dir(), str(Path.home() / "Library" / "Application Support" / "lark-cli"))

    @on("linux")
    def test_linux_skips_missing_extra_paths(self):
        # bubblewrap 绑定不存在的路径会失败：附带路径不存在就不写，工单目录和授权目录照写
        from ticketd import perms
        work = self.tmp / "w"
        work.mkdir()
        os.environ["HOME"] = str(self.tmp / "nohome")
        os.environ["TMPDIR"] = str(self.tmp / "no-tmp")
        os.environ["LARKSUITE_CLI_CONFIG_DIR"] = str(self.tmp / "no-lark-cfg")
        os.environ.pop("LARKSUITE_CLI_DATA_DIR", None)
        missing_grant = str(self.tmp / "grant-not-yet")
        w = perms.build_settings(str(work), [missing_grant])["sandbox"]["filesystem"]["allowWrite"]
        self.assertEqual(w, [str(work), missing_grant, "/tmp"])
        self.assertEqual(perms.codex_writable_roots(str(work), [missing_grant]), [str(work), missing_grant])

    @on("darwin")
    def test_darwin_keeps_missing_paths(self):
        from ticketd import perms
        work = self.tmp / "w"
        work.mkdir()
        os.environ["TMPDIR"] = str(self.tmp / "no-tmp")
        w = perms.build_settings(str(work), [])["sandbox"]["filesystem"]["allowWrite"]
        self.assertIn(str(self.tmp / "no-tmp"), w)

    def test_codex_roots_follow_platform(self):
        from ticketd import perms
        work = self.tmp / "w"
        work.mkdir()
        os.environ["HOME"] = str(self.tmp / "h2")
        (self.tmp / "h2" / ".local" / "share" / "lark-cli").mkdir(parents=True)
        os.environ.pop("LARKSUITE_CLI_DATA_DIR", None)
        with on("linux"):
            self.assertIn(str(Path.home() / ".local" / "share" / "lark-cli"),
                          perms.codex_writable_roots(str(work), []))
        with on("darwin"):
            self.assertIn(str(Path.home() / "Library" / "Application Support" / "lark-cli"),
                          perms.codex_writable_roots(str(work), []))

    def test_write_settings_file(self):
        from ticketd import perms
        work = self.tmp / "w"
        work.mkdir()
        p = perms.write_settings("T0001", str(work), [])
        self.assertEqual(p.name, "T0001.json")
        self.assertTrue(json.loads(p.read_text(encoding="utf-8"))["sandbox"]["enabled"])


class SecretDirTest(TicketdTestCase):
    """spec §12「凭据不进 worker」：控制台目录（设备令牌、以后的网关令牌）worker 读不到、写不了。"""

    def console_dir(self):
        from ticketd import console
        return str(console.console_dir())

    def check(self, s, d):
        fs = s["sandbox"]["filesystem"]
        self.assertIn(d, fs["denyRead"])  # Bash 和它起的子进程
        self.assertIn(d, fs["denyWrite"])
        deny = s["permissions"]["deny"]
        for tool in ("Read", "Edit", "Write", "NotebookEdit"):  # 内置文件工具（Grep / Glob 跟 Read 规则走）
            self.assertIn("%s(/%s/**)" % (tool, d), deny)
        self.assertIn("Bash(lark-cli im +messages-send:*)", deny)  # 原有护栏还在

    def test_denied_on_both_platforms(self):
        from ticketd import perms
        work = self.tmp / "w"
        work.mkdir()
        for system in ("darwin", "linux"):
            with on(system):
                self.check(perms.build_settings(str(work), []), self.console_dir())

    def test_denied_even_when_home_is_granted(self):
        # 授权目录很宽（整个 TICKETD_HOME 的上级）也不放开控制台目录
        from ticketd import perms
        work = self.tmp / "w"
        work.mkdir()
        s = perms.build_settings(str(work), [str(self.tmp)])
        self.assertIn(str(self.tmp), s["sandbox"]["filesystem"]["allowWrite"])
        self.check(s, self.console_dir())

    def test_symlinked_home_lists_real_path_too(self):
        from ticketd import perms
        real = self.tmp / "real-home"
        real.mkdir()
        link = self.tmp / "link-home"
        link.symlink_to(real)
        os.environ["TICKETD_HOME"] = str(link)
        s = perms.build_settings(str(self.tmp), [])
        self.check(s, str(link / "console"))
        self.check(s, str(real / "console"))

    def test_write_settings_creates_private_console_dir(self):
        # Linux 的 bubblewrap 只能遮住已存在的路径：每轮写设置时先建好（空目录不算入网）
        from ticketd import console, perms
        work = self.tmp / "w"
        work.mkdir()
        self.assertFalse(console.console_dir().exists())
        perms.write_settings("T0001", str(work), [])
        d = console.console_dir()
        self.assertTrue(d.is_dir())
        self.assertEqual(d.stat().st_mode & 0o777, 0o700)
        self.assertFalse(console.present())
        self.assertFalse(console.enrolled())


class NetGrantSettingsTest(TicketdTestCase):
    """issue #20：字段名和语义在 Claude Code 2.1.316 上实测过（默认四项全 EPERM；
    allowLocalBinding 放开连本机端口和本机 bind；allowUnixSockets 放开路径下 socket 的连接和 bind）。"""

    def test_default_has_no_local_network(self):
        from ticketd import perms
        net = perms.build_settings("/w", [])["sandbox"]["network"]
        self.assertNotIn("allowLocalBinding", net)
        self.assertNotIn("allowUnixSockets", net)

    def test_grants_map_to_sandbox_fields(self):
        from ticketd import perms
        net = perms.build_settings("/w", [], {"local": True, "sockets": ["/var/run/docker.sock"]})["sandbox"]["network"]
        self.assertIs(net["allowLocalBinding"], True)
        self.assertEqual(net["allowUnixSockets"], ["/var/run/docker.sock"])
        self.assertEqual(net["allowedDomains"], ["*"])


class CallbackKeyTest(TicketdTestCase):
    """平台路线图 P0-4：bridge 的卡片回调签名密钥 worker 读不到，否则能伪造卡片按钮。"""

    @on("darwin")
    def test_callback_key_denied(self):
        from ticketd import bridge, perms
        work = self.tmp / "work" / "T0001-x"
        work.mkdir(parents=True)
        prof = bridge.lc_home() / "profiles" / "claude"
        prof.mkdir(parents=True)
        (bridge.lc_home() / "profiles" / "empty").mkdir()
        key = prof / "callback-key"
        key.write_text("k", encoding="utf-8")
        s = perms.build_settings(str(work), [str(self.tmp)])  # 授权再宽也读不到
        fs = s["sandbox"]["filesystem"]
        self.assertIn(str(key), fs["denyRead"])
        self.assertIn(str(key), fs["denyWrite"])
        self.assertIn("Read(/%s)" % key, s["permissions"]["deny"])
        self.assertNotIn(str(bridge.lc_home() / "profiles" / "empty" / "callback-key"), fs["denyRead"])

    def test_no_profiles_dir(self):
        from ticketd import perms
        self.assertEqual(perms.secret_files(), [])


class ProtectedDirTest(TicketdTestCase):
    """平台路线图 P0-5：worker 写进去就会在沙箱外执行的目录，授权目录再宽也不能写（旧版本已经授权过的单也一样）。"""

    def setUp(self):
        super().setUp()
        self.user = self.tmp / "user"
        os.environ["HOME"] = str(self.user)
        os.environ["TICKETD_WORKSPACE"] = str(self.tmp / "ws")
        self.work = self.tmp / "work" / "T0001-x"
        self.work.mkdir(parents=True)

    def denied(self, s, d):
        fs = s["sandbox"]["filesystem"]
        deny = s["permissions"]["deny"]
        tools = ["%s(/%s/**)" % (t, d) for t in ("Edit", "Write", "NotebookEdit")]
        return d in fs["denyWrite"] and all(t in deny for t in tools)

    @on("darwin")
    def test_denied_on_macos_even_if_granted(self):
        from ticketd import config, perms
        (self.tmp / "ws").mkdir()
        s = perms.build_settings(str(self.work), [str(self.user)])  # 旧版本授权过整个家目录
        for d in (config.REPO, self.user / ".claude", self.user / "Library" / "LaunchAgents",
                  self.tmp / "ws" / ".claude", config.home()):
            self.assertTrue(self.denied(s, str(d)), str(d))
        # 工作区只禁控制文件，工作区下面的项目照常可写
        fs = s["sandbox"]["filesystem"]
        for name in ("CLAUDE.md", "CLAUDE.local.md", "AGENTS.md", "AGENTS.override.md", ".mcp.json"):
            f = str(self.tmp / "ws" / name)
            self.assertIn(f, fs["denyWrite"])
            self.assertIn("Write(/%s)" % f, s["permissions"]["deny"])
        self.assertNotIn(str(self.tmp / "ws"), fs["denyWrite"])
        self.assertFalse(any(r.endswith("/ws/**)") for r in s["permissions"]["deny"]))
        # 读不受影响：只进 denyWrite，不进 denyRead
        self.assertNotIn(str(self.user / ".claude"), s["sandbox"]["filesystem"]["denyRead"])
        self.assertNotIn("Read(/%s/**)" % (self.user / ".claude"), s["permissions"]["deny"])

    def test_linux_lists_only_existing_dirs(self):
        # bubblewrap 绑定不存在的路径会让命令起不来
        from ticketd import perms
        (self.user / ".config" / "systemd").mkdir(parents=True)
        with on("linux"):
            s = perms.build_settings(str(self.work), [])
        self.assertTrue(self.denied(s, str(self.user / ".config" / "systemd")))
        self.assertFalse(self.denied(s, str(self.user / ".claude")))
        self.assertFalse(self.denied(s, str(self.user / "Library" / "LaunchAgents")))

    @on("darwin")
    def test_dirs_holding_needed_write_paths_are_not_denied(self):
        # lark-cli 的配置目录在 ~/.lark-channel 下面，要刷新令牌；整个禁写会让 worker 里的 lark-cli 不能用。
        # 这类目录只靠「不能授权」挡住
        from ticketd import bridge, perms
        cfg = bridge.lc_home() / "profiles" / "p" / "lark-cli"
        cfg.mkdir(parents=True)
        os.environ["LARKSUITE_CLI_CONFIG_DIR"] = str(cfg)
        s = perms.build_settings(str(self.work), [])
        self.assertIn(str(cfg.resolve()), s["sandbox"]["filesystem"]["allowWrite"])
        self.assertFalse(self.denied(s, str(bridge.lc_home())))
        del os.environ["LARKSUITE_CLI_CONFIG_DIR"]
        s = perms.build_settings(str(self.work), [])
        self.assertTrue(self.denied(s, str(bridge.lc_home())))

    def test_linux_lists_only_existing_workspace_control_files(self):
        from ticketd import perms
        ws = self.tmp / "ws"
        ws.mkdir()
        (ws / "CLAUDE.md").write_text("x", encoding="utf-8")
        with on("linux"):
            s = perms.build_settings(str(self.work), [])
        dw = s["sandbox"]["filesystem"]["denyWrite"]
        self.assertIn(str(ws / "CLAUDE.md"), dw)
        self.assertNotIn(str(ws / "AGENTS.md"), dw)

    def test_workspace_itself_not_listed(self):
        # 审核发现：~/Projects/ticketd 这类源码克隆放在工作区下面，原实现把整个工作区禁了，授权不了
        from ticketd import perms
        ws = self.tmp / "ws"
        (ws / "ticketd").mkdir(parents=True)
        for d in perms.protected_dirs():
            self.assertNotIn(Path(d), (ws, ws / "ticketd"), d)
