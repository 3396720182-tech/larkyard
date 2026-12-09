"""release.py ship：签名 → 发布 stable → 裁剪更新源 → 控制台打包 → 部署 → 台账 → 核对，一条命令（spec §11.x）。
ssh-add / ssh / scp / curl 全部是假的（FakeOps），不碰真实服务器；签名用临时 Ed25519 密钥。"""
from __future__ import annotations

import io
import json
import os
import shutil
import subprocess
import sys
import tarfile
import tempfile
import unittest
from pathlib import Path

from helpers import REPO
import signing

sys.path.insert(0, str(REPO / "scripts"))
import release  # noqa: E402

from ticketd import updsig  # noqa: E402
from test_release import git  # noqa: E402

FAKE_PACKAGE_SH = r"""#!/bin/bash
# 假的控制台 package.sh：把 --feed 目录原样打进 dist/larkyard-console-<版本>.tar.gz，版本号带更新源摘要
set -euo pipefail
[[ $1 == --feed ]] || { echo "package: 要 --feed" >&2; exit 2; }
feed=$2
h=$(cd "$feed" && find . -type f | LC_ALL=C sort | xargs shasum -a 256 | shasum -a 256 | cut -c1-8)
v="0.2.0-gabc1234.f$h"
mkdir -p dist
COPYFILE_DISABLE=1 tar czf "dist/larkyard-console-$v.tar.gz" -C "$feed" .
(cd dist && shasum -a 256 "larkyard-console-$v.tar.gz" >"larkyard-console-$v.tar.gz.sha256")
echo "dist/larkyard-console-$v.tar.gz"
cat "dist/larkyard-console-$v.tar.gz.sha256"
"""


class FakeOps:
    """假的外部命令：ssh-add 列指纹，ssh / scp 打到一台假服务器，curl 读它的线上清单；其余命令（bash、git）真跑。"""

    def __init__(self, tmp: Path, agent_fps, version: str):
        self.calls = []
        self.agent_fps = list(agent_fps)
        self.version = version
        self.live = {}
        self.uploaded_packages = []
        self.incoming = tmp / "server-incoming"
        self.incoming.mkdir()
        self.healthz = "200"
        self.install_fails = False

    def sleep(self, s):
        pass

    def build_bridge(self, repo, ref, out):
        """假的 build_bridge.build：按 <ref>:bridge 的树对象号写一个最小的构建产物。"""
        from ticketd import bridge
        self.calls.append(["build_bridge", str(repo), ref, str(out)])
        tree = subprocess.run(["git", "-C", str(repo), "rev-parse", "%s:bridge" % ref], capture_output=True,
                              text=True, check=True).stdout.strip()
        shutil.rmtree(str(out), ignore_errors=True)
        (out / "bin").mkdir(parents=True)
        (out / "bin" / "lark-channel-bridge.mjs").write_text("// entry\n")
        info = {"repo": "larkyard", "source": "bridge/", "commit": tree, "version": "0.7.1",
                "tree_sha256": bridge.tree_digest(out)}
        (out / "BRIDGE.json").write_text(json.dumps(info))
        return info

    def run(self, argv, cwd=None):
        self.calls.append(list(argv))
        tool = os.path.basename(argv[0])
        if tool == "ssh-add":
            return 0, "".join("256 %s k%d (ED25519)\n" % (fp, i) for i, fp in enumerate(self.agent_fps)), ""
        if tool == "ssh":
            remote = argv[argv.index("deploy@192.0.2.10") + 1:]
            if remote[:3] == ["sudo", "larkyard-deploy", "status"]:
                return 0, "当前版本：%s\n已安装：%s\n" % (self.version, self.version), ""
            if remote[:3] == ["sudo", "larkyard-deploy", "install"]:
                if self.install_fails:
                    return 1, "", "larkyard-deploy: 安装失败"
                v = remote[3]
                pkg = self.incoming / ("larkyard-console-%s.tar.gz" % v)
                with tarfile.open(str(pkg)) as tf:
                    self.live = json.load(tf.extractfile("./channels/stable/manifest.json"))
                    self.uploaded_packages = sorted(os.path.basename(m.name) for m in tf.getmembers()
                                                    if m.name.startswith("./packages/") and m.isfile())
                self.version = v
                return 0, "larkyard-deploy: 安装 %s 成功\n" % v, ""
            if remote[:1] == ["journalctl"]:
                return 0, "", ""
            return 1, "", "unknown remote command %r" % remote
        if tool == "scp":
            for f in argv[1:-1]:
                if not f.startswith("-") and os.path.isfile(f):
                    shutil.copy(f, str(self.incoming))
            return 0, "", ""
        if tool == "curl":
            url = argv[-1]
            if url.endswith("/healthz"):
                return 0, self.healthz, ""
            if url.endswith("/api/v1/updates/channels/stable/manifest.json"):
                return 0, json.dumps(self.live), ""
            return 22, "", ""
        p = subprocess.run(argv, cwd=cwd, capture_output=True, text=True)
        return p.returncode, p.stdout, p.stderr

    def tools(self):
        return [os.path.basename(c[0]) for c in self.calls]

    def remote_cmds(self):
        return [c[c.index("deploy@192.0.2.10") + 1:] for c in self.calls if os.path.basename(c[0]) == "ssh"]


class ShipTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="ticketd-ship-")).resolve()
        self.addCleanup(shutil.rmtree, str(self.tmp), True)
        self.saved = dict(os.environ)
        self.addCleanup(lambda: (os.environ.clear(), os.environ.update(self.saved)))
        # release.py 自己起的 git（rev-parse、fetch）也不读用户的全局 / 系统配置（平台路线图 P0-11）
        os.environ.update(GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1")
        self.rh = self.tmp / "rh"
        os.environ["LARKYARD_RELEASE_HOME"] = str(self.rh)
        self.out = self.rh / "out"
        self.feed = self.rh / "feed"
        # Larkyard 仓库 + 一个裸的 origin
        self.origin = self.tmp / "origin.git"
        git(self.tmp, "init", "-q", "--bare", str(self.origin))
        self.repo = self.tmp / "repo"
        (self.repo / "ticketd").mkdir(parents=True)
        git(self.repo, "init", "-q", "-b", "main")
        self.write_version("0.3.0")
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-qm", "init")
        git(self.repo, "tag", "v0.3.0")
        git(self.repo, "remote", "add", "origin", str(self.origin))
        self.keys = self.tmp / "keys"
        self.keys.mkdir()
        self.main = signing.keygen(self.keys, "main")
        self.deploy = signing.keygen(self.keys, "deploy")
        # 上一版 0.3.0 已经发到 stable；更新源里还堆着更老的包
        self.assertEqual(self.quiet(["release", "--tag", "v0.3.0", "--key", str(self.main), "--repo", str(self.repo)]), 0)
        self.assertEqual(self.quiet(["publish", str(self.out / "signed" / "0.3.0" / "stable.json"),
                                     "--to", str(self.feed)]), 0)
        (self.feed / "keys").mkdir()
        (self.feed / "keys" / "main.pub").write_text(signing.pub(self.main) + "\n")
        (self.feed / "install.sh").write_text("#!/bin/sh\n")
        for v in ("0.2.9", "0.2.10", "0.2.2"):
            (self.feed / "packages" / ("larkyard-%s.tar.gz" % v)).write_bytes(b"old " + v.encode())
        # 新版本 0.3.1：提交、打标签、推到 origin/main
        self.write_version("0.3.1")
        self.add_new_version_files()
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-qm", "release: 0.3.1")
        git(self.repo, "tag", "v0.3.1")
        git(self.repo, "push", "-q", "origin", "main")
        # 控制台仓库（假的 package.sh）和它的本机部署配置
        self.console = self.tmp / "console"
        (self.console / "scripts").mkdir(parents=True)
        (self.console / "scripts" / "package.sh").write_text(FAKE_PACKAGE_SH)
        (self.console / "deploy.local.env").write_text(
            "ECS_PUBLIC_IP=192.0.2.10\nCONSOLE_DOMAIN=console.example.com\n")
        # 服务器台账：线上是上一个控制台包
        self.server = self.rh / "server"
        self.server.mkdir(parents=True)
        (self.server / "current.env").write_text(
            "VERSION=0.2.0-gabc1234.fold\nCOMMIT=abc1234\nPREV=\nRELEASE=Larkyard 0.3.0（stable 序号 3）\n"
            "DEPLOYED_AT=2026-11-28 03:56:55\n")
        (self.server / "history.log").write_text("2026-11-28 03:56:55 a -> 0.2.0-gabc1234.fold（0.3.0）\n")
        self.ops = FakeOps(self.tmp, [signing.fp(self.deploy)], "0.2.0-gabc1234.fold")
        self.ops.live = json.loads((self.feed / "channels" / "stable" / "manifest.json").read_text())
        self.addCleanup(setattr, release, "make_ship_ops", release.make_ship_ops)
        release.make_ship_ops = lambda: self.ops

    def add_new_version_files(self):
        pass

    @staticmethod
    def quiet(argv):
        from contextlib import redirect_stdout
        with redirect_stdout(io.StringIO()):
            return release.main(argv)

    def write_version(self, v):
        (self.repo / "ticketd" / "__init__.py").write_text('__version__ = "%s"\n' % v)

    def ship(self, *extra, tag="v0.3.1"):
        from contextlib import redirect_stdout, redirect_stderr
        o, e = io.StringIO(), io.StringIO()
        with redirect_stdout(o), redirect_stderr(e):
            code = release.main(["ship", "--tag", tag, "--key", str(self.main), "--repo", str(self.repo),
                                 "--console", str(self.console), "--deploy-key", str(self.deploy) + ".pub",
                                 "--feed", str(self.feed)] + list(extra))
        return code, o.getvalue(), e.getvalue()

    def signlog(self):
        return (self.rh / "signlog.jsonl").read_text().splitlines()

    def stable(self):
        return json.loads((self.feed / "channels" / "stable" / "manifest.json").read_text())

    # ---------- 完整一遍 ----------
    def test_full_ship(self):
        code, out, err = self.ship()
        self.assertEqual(code, 0, err + out)
        # 签了三个通道，stable 已发布且能验签
        signed = self.out / "signed" / "0.3.1" / "stable.json"
        self.assertTrue(signed.is_file())
        self.assertEqual((self.stable()["version"], self.stable()["seq"]), ("0.3.1", 6))
        signers = self.tmp / "signers"
        signers.write_text("%s %s\n" % (updsig.MAIN_PRINCIPAL, signing.pub(self.main)))
        f = self.feed / "channels" / "stable" / "manifest.json"
        self.assertTrue(updsig.verify(f.read_bytes(), Path(str(f) + ".sig").read_bytes(), signers,
                                      updsig.MAIN_PRINCIPAL))
        # 上传的控制台包只带最近 3 个 Larkyard 包（按版本号，不按字符串），原更新源一个不少
        self.assertEqual(self.ops.uploaded_packages,
                         ["larkyard-0.2.10.tar.gz", "larkyard-0.3.0.tar.gz", "larkyard-0.3.1.tar.gz"])
        self.assertEqual(len(list((self.feed / "packages").iterdir())), 5)
        # 线上清单就是刚发的
        self.assertEqual((self.ops.live["version"], self.ops.live["seq"]), ("0.3.1", 6))
        # 台账：current.env、history.log、备份包
        env = dict(l.split("=", 1) for l in (self.server / "current.env").read_text().splitlines())
        self.assertEqual(env["VERSION"], self.ops.version)
        self.assertEqual(env["PREV"], "0.2.0-gabc1234.fold")
        self.assertIn("Larkyard 0.3.1", env["RELEASE"])
        self.assertIn("序号 6", env["RELEASE"])
        hist = (self.server / "history.log").read_text().splitlines()
        self.assertEqual(len(hist), 2)
        self.assertIn("0.2.0-gabc1234.fold -> %s" % self.ops.version, hist[-1])
        self.assertTrue((self.server / "packages" / ("larkyard-console-%s.tar.gz" % self.ops.version)).is_file())
        # 顺序：先核对服务器，再上传，再安装
        cmds = [c[:3] for c in self.ops.remote_cmds()]
        self.assertEqual(cmds[0], ["sudo", "larkyard-deploy", "status"])
        self.assertLess(self.ops.tools().index("scp"),
                        self.ops.calls.index(next(c for c in self.ops.calls if "install" in c)))
        self.assertIn("console.example.com", " ".join(" ".join(c) for c in self.ops.calls if "curl" in c[0]))

    def test_keep_option(self):
        code, out, err = self.ship("--keep", "1")
        self.assertEqual(code, 0, err + out)
        self.assertEqual(self.ops.uploaded_packages, ["larkyard-0.3.1.tar.gz"])

    def test_rerun_skips_done_steps(self):
        self.assertEqual(self.ship()[0], 0)
        n_sign = len(self.signlog())
        n_hist = len((self.server / "history.log").read_text().splitlines())
        self.ops.calls.clear()
        code, out, err = self.ship()
        self.assertEqual(code, 0, err + out)
        self.assertEqual(len(self.signlog()), n_sign)  # 不重复占序号
        self.assertNotIn("scp", self.ops.tools())
        self.assertNotIn("bash", self.ops.tools())  # 已上线就不再打包
        self.assertFalse([c for c in self.ops.remote_cmds() if c[:3] == ["sudo", "larkyard-deploy", "install"]])
        self.assertEqual(len((self.server / "history.log").read_text().splitlines()), n_hist)
        self.assertIn("已签过", out)
        self.assertIn("已上线", out)

    def test_resume_after_signing(self):
        """签完、发布前中断过：重跑复用已签的清单（不再签），接着发布和部署。"""
        self.assertEqual(self.quiet(["release", "--tag", "v0.3.1", "--key", str(self.main), "--repo", str(self.repo)]), 0)
        n_sign = len(self.signlog())
        code, out, err = self.ship()
        self.assertEqual(code, 0, err + out)
        self.assertEqual(len(self.signlog()), n_sign)
        self.assertEqual(self.stable()["version"], "0.3.1")
        self.assertEqual(self.ops.live["version"], "0.3.1")

    def test_dry_run_changes_nothing(self):
        before = (self.feed / "channels" / "stable" / "manifest.json").read_bytes()
        n_sign = len(self.signlog())
        code, out, err = self.ship("--dry-run")
        self.assertEqual(code, 0, err + out)
        self.assertEqual(len(self.signlog()), n_sign)
        self.assertFalse((self.out / "signed" / "0.3.1").exists())
        self.assertEqual((self.feed / "channels" / "stable" / "manifest.json").read_bytes(), before)
        self.assertNotIn("scp", self.ops.tools())
        self.assertNotIn("bash", self.ops.tools())
        self.assertFalse([c for c in self.ops.remote_cmds() if "install" in c])
        for step in ("签名", "发布", "打包", "部署"):
            self.assertIn(step, out)

    # ---------- 预检 ----------
    def assert_refused(self, needle, *extra):
        n_sign = len(self.signlog())
        code, out, err = self.ship(*extra)
        self.assertNotEqual(code, 0, out)
        self.assertIn(needle, err)
        self.assertEqual(len(self.signlog()), n_sign)
        self.assertNotIn("scp", self.ops.tools())

    def test_dirty_tree_refused(self):
        (self.repo / "ticketd" / "__init__.py").write_text("x = 1\n")
        self.assert_refused("未提交")

    def test_tag_not_head_refused(self):
        (self.repo / "README").write_text("x\n")
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-qm", "after tag")
        git(self.repo, "push", "-q", "origin", "main")
        self.assert_refused("不是当前 HEAD")

    def test_head_not_pushed_refused(self):
        self.write_version("0.3.2")
        git(self.repo, "commit", "-qam", "release: 0.3.2")
        git(self.repo, "tag", "v0.3.2")
        n_sign = len(self.signlog())
        code, out, err = self.ship(tag="v0.3.2")
        self.assertNotEqual(code, 0)
        self.assertIn("origin/main", err)
        self.assertEqual(len(self.signlog()), n_sign)

    def test_origin_moved_on_after_release_ok(self):
        """发版之后别人又往 main 推了提交（本地还没 fetch 过）：发版提交仍在 origin/main 上，不算没推送。"""
        other = self.tmp / "other"
        git(self.tmp, "clone", "-q", "-b", "main", str(self.origin), str(other))
        (other / "NEXT").write_text("x\n")
        git(other, "add", "-A")
        git(other, "commit", "-qm", "after release")
        git(other, "push", "-q", "origin", "HEAD:main")
        code, out, err = self.ship("--dry-run")
        self.assertEqual(code, 0, err + out)

    def test_deploy_key_not_in_agent_refused(self):
        self.ops.agent_fps = []
        self.assert_refused("部署钥匙")

    def test_signing_pub_key_must_be_in_agent(self):
        n_sign = len(self.signlog())
        from contextlib import redirect_stdout, redirect_stderr
        o, e = io.StringIO(), io.StringIO()
        with redirect_stdout(o), redirect_stderr(e):
            code = release.main(["ship", "--tag", "v0.3.1", "--key", str(self.main) + ".pub", "--repo",
                                 str(self.repo), "--console", str(self.console), "--deploy-key",
                                 str(self.deploy) + ".pub", "--feed", str(self.feed)])
        self.assertNotEqual(code, 0)
        self.assertIn("签名钥匙", e.getvalue())
        self.assertEqual(len(self.signlog()), n_sign)

    def test_server_ledger_mismatch_refused(self):
        self.ops.version = "0.2.0-gzzz.fsomeone-else"
        self.assert_refused("台账")

    def test_missing_console_config_refused(self):
        (self.console / "deploy.local.env").write_text("CONSOLE_DOMAIN=console.example.com\n")
        self.assert_refused("ECS_PUBLIC_IP")

    # ---------- 部署后核对 ----------
    def test_install_failure_stops_before_ledger(self):
        self.ops.install_fails = True
        code, out, err = self.ship()
        self.assertNotEqual(code, 0)
        self.assertIn("部署失败", err)
        self.assertIn("VERSION=0.2.0-gabc1234.fold", (self.server / "current.env").read_text())

    def test_healthz_failure_reported(self):
        self.ops.healthz = "502"
        code, out, err = self.ship()
        self.assertNotEqual(code, 0)
        self.assertIn("healthz", err)

    def test_live_manifest_mismatch_reported(self):
        orig = self.ops.run

        def stale(argv, cwd=None):
            r = orig(argv, cwd)
            if os.path.basename(argv[0]) == "curl" and argv[-1].endswith("manifest.json"):
                return 0, json.dumps({"version": "0.3.0", "seq": 3}), ""
            return r
        self.ops.run = stale
        code, out, err = self.ship()
        self.assertNotEqual(code, 0)
        self.assertIn("线上", err)


class ShipBridgeTest(ShipTest):
    """tag 里带 bridge/ 源码：没给 --bridge 时 ship 自己构建（已有同一份源码的构建就复用）；给了就先核对再签名。"""

    def add_new_version_files(self):
        (self.repo / "bridge").mkdir()
        (self.repo / "bridge" / "package.json").write_text('{"name": "bridge", "version": "0.7.1"}\n')

    def tree(self):
        return subprocess.run(["git", "-C", str(self.repo), "rev-parse", "v0.3.1:bridge"], capture_output=True,
                              text=True, check=True).stdout.strip()

    def builds(self):
        return [c for c in self.ops.calls if c[0] == "build_bridge"]

    def test_builds_bridge_when_not_given(self):
        code, out, err = self.ship()
        self.assertEqual(code, 0, err + out)
        self.assertEqual(len(self.builds()), 1)
        self.assertEqual(self.builds()[0][2:], ["v0.3.1", str(self.rh / "bridge-out-0.3.1")])
        with tarfile.open(str(self.out / "packages" / "larkyard-0.3.1.tar.gz")) as tf:
            names = {m.name for m in tf.getmembers()}
        self.assertIn("larkyard-0.3.1/vendor/bridge/bin/lark-channel-bridge.mjs", names)
        self.assertFalse([n for n in names if n.startswith("larkyard-0.3.1/bridge/")])  # 源码不进包

    def test_reuses_matching_build(self):
        self.ops.build_bridge(self.repo, "v0.3.1", self.rh / "bridge-out-0.3.1")
        self.ops.calls.clear()
        code, out, err = self.ship()
        self.assertEqual(code, 0, err + out)
        self.assertEqual(self.builds(), [])
        self.assertIn("复用", out)

    def test_rebuilds_stale_build(self):
        d = self.rh / "bridge-out-0.3.1"
        self.ops.build_bridge(self.repo, "v0.3.1", d)
        info = json.loads((d / "BRIDGE.json").read_text())
        info["commit"] = "e" * 40
        (d / "BRIDGE.json").write_text(json.dumps(info))
        self.ops.calls.clear()
        code, out, err = self.ship()
        self.assertEqual(code, 0, err + out)
        self.assertEqual(len(self.builds()), 1)

    def test_given_bridge_from_other_source_refused_before_signing(self):
        d = self.tmp / "my-bridge"
        self.ops.build_bridge(self.repo, "v0.3.1", d)
        info = json.loads((d / "BRIDGE.json").read_text())
        info["commit"] = "e" * 40
        (d / "BRIDGE.json").write_text(json.dumps(info))
        self.ops.calls.clear()
        self.assert_refused("不是从这个 tag 的 bridge/ 源码构建的", "--bridge", str(d))
        self.assertEqual(self.builds(), [])

    def test_given_matching_bridge_used(self):
        d = self.tmp / "my-bridge"
        self.ops.build_bridge(self.repo, "v0.3.1", d)
        self.ops.calls.clear()
        code, out, err = self.ship("--bridge", str(d))
        self.assertEqual(code, 0, err + out)
        self.assertEqual(self.builds(), [])
        self.assertEqual(self.tree(), json.loads((d / "BRIDGE.json").read_text())["commit"])

    def test_resume_after_signing(self):
        """已经用同一份 bridge 签过：重跑复用签名，不再构建 bridge。"""
        d = self.rh / "bridge-out-0.3.1"
        self.ops.build_bridge(self.repo, "v0.3.1", d)
        self.assertEqual(self.quiet(["release", "--tag", "v0.3.1", "--key", str(self.main), "--repo", str(self.repo),
                                     "--bridge", str(d)]), 0)
        self.ops.calls.clear()
        n_sign = len(self.signlog())
        code, out, err = self.ship()
        self.assertEqual(code, 0, err + out)
        self.assertEqual(len(self.signlog()), n_sign)
        self.assertEqual(self.builds(), [])
        self.assertEqual(self.ops.live["version"], "0.3.1")

    def test_dry_run_does_not_build(self):
        code, out, err = self.ship("--dry-run")
        self.assertEqual(code, 0, err + out)
        self.assertEqual(self.builds(), [])
        self.assertIn("构建 bridge", out)


class TrimFeedTest(unittest.TestCase):
    def test_keeps_newest_by_version_plus_stable_package_and_other_files(self):
        tmp = Path(tempfile.mkdtemp(prefix="ticketd-trim-")).resolve()
        self.addCleanup(shutil.rmtree, str(tmp), True)
        feed = tmp / "feed"
        (feed / "packages").mkdir(parents=True)
        (feed / "channels" / "stable").mkdir(parents=True)
        (feed / "keys").mkdir()
        for v in ("0.3.2", "0.3.9", "0.3.10", "0.3.11", "0.2.0"):
            (feed / "packages" / ("larkyard-%s.tar.gz" % v)).write_bytes(v.encode())
        (feed / "channels" / "stable" / "manifest.json").write_text(json.dumps({"package": "larkyard-0.3.2.tar.gz"}))
        (feed / "channels" / "stable" / "manifest.json.sig").write_text("sig")
        (feed / "keys" / "main.pub").write_text("k")
        (feed / "pause.json").write_text("{}")
        (feed / "install.sh").write_text("#!/bin/sh\n")
        dest = tmp / "trimmed"
        kept = release.trim_feed(feed, dest, 2)
        self.assertEqual(kept, ["larkyard-0.3.10.tar.gz", "larkyard-0.3.11.tar.gz", "larkyard-0.3.2.tar.gz"])
        self.assertEqual(sorted(p.name for p in (dest / "packages").iterdir()), sorted(kept))
        for rel in ("channels/stable/manifest.json", "channels/stable/manifest.json.sig", "keys/main.pub",
                    "pause.json", "install.sh"):
            self.assertEqual((dest / rel).read_bytes(), (feed / rel).read_bytes(), rel)
        self.assertEqual(len(list((feed / "packages").iterdir())), 5)


if __name__ == "__main__":
    unittest.main()


class EnvFileTest(unittest.TestCase):
    """deploy.local.env 是 shell 风格：行尾 `  # 说明` 是注释，不能算进值里（0.3.14 发版时域名带上注释，healthz 连不上）。"""

    def test_trailing_comment_and_quotes_are_stripped(self):
        tmp = Path(tempfile.mkdtemp(prefix="ticketd-envfile-")).resolve()
        self.addCleanup(shutil.rmtree, str(tmp), True)
        f = tmp / "deploy.local.env"
        f.write_text("# 整行注释\n"
                     "ECS_PUBLIC_IP=203.0.113.7\n"
                     "CONSOLE_DOMAIN=console.example.com   # 整个域名，不带 https://\n"
                     "QUOTED=\"a b # 不是注释\"  # 是注释\n"
                     "SINGLE='x'\n"
                     "HASH_IN_VALUE=abc#def\n", encoding="utf-8")
        env = release._env_file(f)
        self.assertEqual(env["ECS_PUBLIC_IP"], "203.0.113.7")
        self.assertEqual(env["CONSOLE_DOMAIN"], "console.example.com")
        self.assertEqual(env["QUOTED"], "a b # 不是注释")
        self.assertEqual(env["SINGLE"], "x")
        self.assertEqual(env["HASH_IN_VALUE"], "abc#def")  # shell 里 # 前面没有空白就不是注释
