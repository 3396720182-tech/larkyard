"""原生 Windows 自动更新演练（CI 的 windows-latest 上跑，openspec windows-self-update tasks 6.1）。真注册计划任务、
真建联接点、真起守护进程：

  克隆装法装好服务 → 临时密钥签两份包（v1、v2）放进 file:// 更新源 → ticket update adopt 从更新源切到受管安装 →
  发 v2 → 守护进程下载、空闲时安装、退出 75、启动器下一轮拉起、试用期确认 → 发一个启动就崩的 v3 →
  启动器数满 3 次切回 v2、拉黑 v3 → ticket update adopt --undo 回到克隆装法。

用法（仓库根目录，PowerShell）：python scripts\\windows\\selfupdate_drill.py。会改 ~/.ticketd 和计划任务，只在 CI 或
专门的测试机上跑。只用标准库和本仓库代码。
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(REPO))
sys.path.insert(0, str(REPO / "scripts"))

import release  # noqa: E402
from ticketd import config, update, updsig  # noqa: E402

V1, V2, V3 = "9.0.1", "9.0.2", "9.0.3"


def say(msg: str) -> None:
    print("[drill] %s" % msg, flush=True)


def fail(msg: str) -> None:
    say("FAILED: " + msg)
    logs = config.logs_dir()
    for name in ("daemon.err.log", "daemon.out.log"):
        p = logs / name
        if p.is_file():
            print("== %s (tail)" % p)
            print("\n".join(p.read_text(encoding="utf-8", errors="replace").splitlines()[-60:]))
    sys.exit(1)


def run(argv, check=True, **kw) -> subprocess.CompletedProcess:
    p = subprocess.run(argv, capture_output=True, text=True, encoding="utf-8", errors="replace", **kw)
    if check and p.returncode != 0:
        fail("%s -> %s\n%s\n%s" % (argv, p.returncode, p.stdout, p.stderr))
    return p


def ticket(*args, check=True) -> str:
    """受管安装之后用 current 里的 ticket（克隆里的那份看到的「本仓库」不是受管安装，update check 会说未启用）。"""
    cur = update.current_link() / "bin" / "ticket.cmd"
    p = run([str(cur if cur.is_file() else REPO / "bin" / "ticket.cmd")] + list(args), check=check)
    out = (p.stdout or "") + (p.stderr or "")
    say("ticket %s:\n%s" % (" ".join(args), out.rstrip()))
    return out


def git(repo: Path, *args) -> str:
    env = dict(os.environ, GIT_AUTHOR_NAME="drill", GIT_AUTHOR_EMAIL="drill@example.com",
               GIT_COMMITTER_NAME="drill", GIT_COMMITTER_EMAIL="drill@example.com")
    return run(["git", "-C", str(repo)] + list(args), env=env).stdout


def wait(what: str, cond, timeout: float, every: float = 3.0):
    end = time.time() + timeout
    while time.time() < end:
        v = cond()
        if v:
            return v
        time.sleep(every)
    fail("等了 %d 秒还没有：%s（状态 %s）" % (timeout, what, json.dumps(update.read_state(), ensure_ascii=False)))


def build_packages(work: Path) -> dict:
    """从本仓库 HEAD 克隆一份，改版本号各提交一次；v3 的守护进程一启动就退出（模拟坏版本）。"""
    src = work / "src"
    run(["git", "clone", "-q", "--no-hardlinks", str(REPO), str(src)])
    git(src, "config", "core.autocrlf", "false")
    out = {}
    for v in (V1, V2, V3):
        init = src / "ticketd" / "__init__.py"
        text = init.read_text(encoding="utf-8")
        import re
        init.write_text(re.sub(r'__version__ = "[^"]+"', '__version__ = "%s"' % v, text), encoding="utf-8")
        if v == V3:
            d = src / "ticketd" / "daemon.py"
            d.write_text(d.read_text(encoding="utf-8").replace(
                "def main(", "def main(*_a, **_k):\n    raise SystemExit(3)\n\n\ndef _real_main(", 1), encoding="utf-8")
        git(src, "commit", "-qam", "drill %s" % v)
        out[v] = release.build_package(src, "HEAD", v, int(time.time()))
    return out


class Source:
    def __init__(self, root: Path, key: Path):
        self.root, self.key, self.seq = root, key, 0

    def publish(self, version: str, data: bytes) -> None:
        import hashlib
        (self.root / "packages").mkdir(parents=True, exist_ok=True)
        (self.root / "packages" / ("larkyard-%s.tar.gz" % version)).write_bytes(data)
        self.seq += 1
        doc = {"format": updsig.FORMAT, "product": updsig.PRODUCT, "kind": "release", "version": version,
               "package": "larkyard-%s.tar.gz" % version, "sha256": hashlib.sha256(data).hexdigest(),
               "size": len(data), "channel": "stable", "min_from": "0.0.0", "commit": "0" * 40,
               "signed_at": updsig.iso(time.time()), "seq": self.seq, "notes": "drill"}
        raw = updsig.canonical(doc)
        m = self.root / "channels" / "stable" / "manifest.json"
        m.parent.mkdir(parents=True, exist_ok=True)
        m.write_bytes(raw)
        Path(str(m) + ".sig").write_bytes(release.sign_bytes(raw, self.key))
        say("published %s (seq %d)" % (version, self.seq))


def task_args() -> str:
    p = run(["schtasks", "/Query", "/TN", "dev.larkyard.ticketd", "/XML"], check=False)
    return p.stdout or ""


def main() -> int:
    if sys.platform != "win32":
        print("只在原生 Windows 上跑", file=sys.stderr)
        return 2
    os.environ.setdefault("TICKETD_PYTHON", sys.executable)
    work = Path(tempfile.mkdtemp(prefix="drill-"))
    keygen = updsig.ssh_keygen()
    say("ssh-keygen: %s (verify ok: %s)" % (keygen, updsig.verify_available()))
    if not updsig.verify_available():
        fail("ssh-keygen 不能验签")
    keys = work / "keys"
    keys.mkdir()
    for n in ("main", "backup"):
        run([keygen, "-q", "-t", "ed25519", "-N", "", "-C", n, "-f", str(keys / n)])
    pkgs = build_packages(work)
    src = Source(work / "source", keys / "main")
    src.publish(V1, pkgs[V1])

    home = config.home()
    home.mkdir(parents=True, exist_ok=True)
    (home / "config.env").write_text("TICKETD_OWNER=ou_owner\nTICKETD_UPDATE_URL=%s\nTICKETD_UPDATE_PROBATION=180\n"
                                     % (work / "source").as_uri(), encoding="utf-8")
    ticket("update", "trust", "--main", str(keys / "main.pub"), "--fingerprint",
           updsig.fingerprint((keys / "main.pub").read_text()), "--backup", str(keys / "backup.pub"),
           "--backup-fingerprint", updsig.fingerprint((keys / "backup.pub").read_text()))

    say("1. 克隆装法装服务")
    run(["powershell", "-ExecutionPolicy", "Bypass", "-File", str(REPO / "scripts" / "windows" / "install.ps1")])
    wait("克隆装法的心跳", lambda: config.heartbeat_path().exists(), 60)

    say("2. 切到受管安装（从更新源装 %s）" % V1)
    out = ticket("update", "adopt")
    if "已切到自动更新" not in out:
        fail("adopt 没成功")
    cur = update.current_link()
    if not os.path.isdir(str(cur)) or os.path.basename(os.path.realpath(str(cur))) != V1:
        fail("current 没指向 %s" % V1)
    if "launcher.py" not in task_args() or "supervise" not in task_args():
        fail("计划任务没改成跑启动器：%s" % task_args())
    ticket("update", "status")

    say("3. 发 %s：下载、空闲时安装、启动器拉起、试用期确认" % V2)
    src.publish(V2, pkgs[V2])
    ticket("update", "check")
    wait("切到 %s" % V2, lambda: update.read_state().get("to") == V2 or update.read_state().get("version") == V2, 240)
    wait("%s 确认" % V2, lambda: update.read_state().get("status") == "confirmed"
         and update.read_state().get("version") == V2, 300)
    if os.path.basename(os.path.realpath(str(cur))) != V2:
        fail("current 没指向 %s" % V2)

    say("4. 发启动就崩的 %s：数满 3 次切回 %s、拉黑" % (V3, V2))
    src.publish(V3, pkgs[V3])
    ticket("update", "check")
    wait("%s 被切回" % V3, lambda: update.read_state().get("status") in ("rolled_back", "rollback_failed")
         and update.read_state().get("to") == V3, 420)
    st = update.read_state()
    if st.get("status") != "rolled_back" or os.path.basename(os.path.realpath(str(cur))) != V2:
        fail("没切回 %s：%s" % (V2, st))
    wait("%s 拉黑" % V3, lambda: V3 in ticket("update", "status", check=False), 120, every=10)

    say("5. 退回克隆装法")
    out = ticket("update", "adopt", "--undo")
    # current 由退回时另起的进程十几秒后撤（这条命令就是经 current\bin\ticket.cmd 跑的）
    wait("--undo 后撤掉 current", lambda: not os.path.lexists(str(cur)), 90)
    if "ticketd.winsvc" not in task_args():
        fail("计划任务没改回克隆：%s" % task_args())
    hb0 = config.heartbeat_path().stat().st_mtime
    wait("克隆装法的心跳", lambda: config.heartbeat_path().stat().st_mtime > hb0, 90)
    run(["powershell", "-ExecutionPolicy", "Bypass", "-File", str(REPO / "scripts" / "windows" / "uninstall.ps1")])
    shutil.rmtree(str(work), ignore_errors=True)
    say("OK")
    return 0


if __name__ == "__main__":
    sys.exit(main())
