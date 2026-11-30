"""原生 Windows：从克隆装法切到受管安装（自动更新），以及退回（openspec windows-self-update D8、D9）。

三个入口调同一个 adopt()：一行安装（winsetup 的「切到自动更新」一步）、`ticket enroll` 成功之后、`ticket update adopt`。

1. 前提：不在 worker / bridge 会话里；没有运行中的工单；入网了控制台（或配了更新源）并信任了发版公钥；
   ssh-keygen 能验签；能建目录联接点。不满足就保持克隆装法、说明原因。
2. 从更新源取当前通道的签名清单和包（不走 update.check：它在序号相等时不下载、克隆比通道新时判降级，还会写
   update.pending），验签、核对大小和 SHA-256、确认这个版本支持 Windows 受管安装，交给 bootstrap.install 解包、
   拷启动器、在状态锁里切 current。
3. 备份服务环境、计划任务定义、用户 PATH、主会话约定；停旧托管进程；计划任务改跑 app\\launcher.py supervise，
   PATH 换成 current\\bin，主会话约定里的 ticket 改成 current 的路径；启动并等新心跳。
4. 重启 bridge（显式给新 PATH）：失败只告警、不退回。
第 2～3 步任何一步失败按记录倒序退回到克隆装法。记录在 ~/.ticketd/migrate/windows-adopt.json（不和 ticket migrate 的
state.json 混用）。只用标准库。
"""
from __future__ import annotations

import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import tarfile
import tempfile
import time
from pathlib import Path
from typing import Callable, List, Optional

from . import config, host, launcher, updsig, update

HEARTBEAT_WAIT = 90.0
STOP_WAIT = 90.0


class AdoptError(Exception):
    pass


def record_path() -> Path:
    return config.home() / "migrate" / "windows-adopt.json"


def read_record() -> dict:
    try:
        d = json.loads(record_path().read_text(encoding="utf-8"))
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


def write_record(rec: dict) -> None:
    p = record_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    update._atomic_copy(json.dumps(rec, ensure_ascii=False, indent=1).encode("utf-8"), p, 0o600)


def adopted() -> bool:
    """这台电脑已经是 adopt 过来的受管安装（current 在、状态里记着从哪个克隆来的，而且不是刚退回：退回后 current 会再留十几秒）。"""
    st = update.read_state()
    return host.is_link(update.current_link()) and bool(st.get("adopted_from")) and st.get("status") != "unadopted"


# ---------- 前提 ----------
def _running_tickets() -> Optional[list]:
    p = config.db_path()
    if not p.is_file():
        return []
    try:
        con = sqlite3.connect(Path(p).resolve().as_uri() + "?mode=ro", uri=True, timeout=5)
        try:
            return [r[0] for r in con.execute("SELECT id FROM tickets WHERE state='running'")]
        finally:
            con.close()
    except sqlite3.Error:
        return None


def can_junction() -> bool:
    """在 app 目录里试建一个联接点（公司策略可能禁止）。"""
    app = update.app_dir()
    app.mkdir(parents=True, exist_ok=True)
    target = Path(tempfile.mkdtemp(prefix=".probe-", dir=str(app)))
    link = app / (".probe-link-%d" % os.getpid())
    try:
        if host.is_windows():
            import _winapi
            _winapi.CreateJunction(str(target), str(link))
        else:
            os.symlink(str(target), str(link))
        return host.is_link(link)
    except OSError:
        return False
    finally:
        try:
            launcher._rmlink(str(link))
        except OSError:
            pass
        shutil.rmtree(str(target), ignore_errors=True)


def blockers() -> List[str]:
    """切不了的原因（空 = 可以切）。"""
    why = []
    if os.environ.get("TICKETD_TICKET") or os.environ.get("TICKETD_SPOOL"):
        why.append("worker 里不能切换安装方式（要由本人在终端执行）")
    if os.environ.get("LARK_CHANNEL") == "1":
        why.append("在 bridge 驱动的会话里（LARK_CHANNEL=1）：切换会重启 bridge，把这个会话自己打断")
    running = _running_tickets()
    if running is None:
        why.append("读不了数据库，确认不了有没有工单在跑")
    elif running:
        why.append("有工单在运行（%s）：等它们结束后再切" % "、".join(running[:5]))
    url = update.source()[0]
    if not url:
        why.append("还没入网控制台（也没配 TICKETD_UPDATE_URL）")
    elif not update.main_signers().is_file() or not update.backup_signers().is_file():
        why.append("还没信任发版公钥（入网时会自动信任）")
    if not updsig.verify_available():
        why.append("找不到能验签的 ssh-keygen（Git for Windows 自带的，或系统 OpenSSH ≥ 8.1）")
    if not can_junction():
        why.append("这台电脑不让建目录联接点（公司策略？）")
    return why


# ---------- 取包（D8） ----------
def _capable_package(pkg: Path, version: str) -> bool:
    """包里的启动器带 WINDOWS_MANAGED 标记（不解包）。"""
    name = "larkyard-%s/ticketd/launcher.py" % version
    try:
        with tarfile.open(str(pkg), "r:gz") as tf:
            f = tf.extractfile(tf.getmember(name))
            text = f.read().decode("utf-8") if f else ""
    except (KeyError, OSError, tarfile.TarError, UnicodeDecodeError):
        return False
    return re.search(r"^WINDOWS_MANAGED\s*=\s*[1-9]", text, re.M) is not None


def fetch_release(con, now: Optional[float] = None) -> tuple:
    """取当前通道的签名清单和包，返回 (包路径, 清单字节, 签名字节, 清单)。任何一项不对抛 AdoptError。
    和 update.check 共用换钥、暂停、验签、格式检查；序号允许等于已接受的最大序号；不写 update.pending。"""
    now = time.time() if now is None else now
    update._pinned.src = None
    update._pinned.src = update.source()
    try:
        base = update.source()[0].rstrip("/")
        try:
            update._check_rekey(con, base, now)
            update._check_pause(con, base, now)
            ch = config.update_channel()
            data = update.fetch("%s/channels/%s/manifest.json" % (base, ch))
            if data is None:
                raise AdoptError("通道 %s 现在没有发布的版本" % ch)
            sig = update.fetch("%s/channels/%s/manifest.json.sig" % (base, ch)) or b""
        except update.FetchError as e:
            raise AdoptError("取不到更新清单：%s" % e)
        if update.pause_until(con, now):
            raise AdoptError("发布者暂停了更新，暂停结束后再切")
        if not updsig.verify(data, sig, update.main_signers(), updsig.MAIN_PRINCIPAL):
            raise AdoptError("更新清单的签名验不过")
        try:
            m = update._load(data, ("release", "rollback"))
            updsig.version_tuple(m.get("version"))
        except ValueError as e:
            raise AdoptError("更新清单格式不对：%s" % e)
        if m.get("channel") != ch:
            raise AdoptError("更新清单是 %s 通道的，不是 %s" % (m.get("channel"), ch))
        if m["seq"] < update.max_seq(con):
            raise AdoptError("更新清单比本机见过的旧（序号 %d < %d）" % (m["seq"], update.max_seq(con)))
        if m["kind"] == "rollback":
            try:
                if now >= updsig.parse_iso(m.get("expires_at")):
                    raise AdoptError("通道上是一份已过期的回滚清单，等发布者发新版本")
            except ValueError:
                raise AdoptError("回滚清单的有效期格式不对")
        if m["version"] in update.blocked_versions(con):
            raise AdoptError("%s 在本机被拉黑了（以前自检不过）" % m["version"])
        if m.get("package") != "larkyard-%s.tar.gz" % m["version"] or \
                not re.match(r"^[0-9a-f]{64}$", str(m.get("sha256"))) or \
                not isinstance(m.get("size"), int) or not 0 < m["size"] <= update.PACKAGE_LIMIT:
            raise AdoptError("更新清单里的包信息不对")
        d = Path(tempfile.mkdtemp(prefix="adopt-", dir=str(_mk(update.update_dir()))))
        pkg = d / m["package"]
        try:
            update.download("%s/packages/%s" % (base, m["package"]), pkg, m["size"], m["sha256"])
        except update.FetchError as e:
            raise AdoptError("下载 %s 失败：%s" % (m["package"], e))
        except ValueError as e:
            raise AdoptError("%s 校验失败：%s" % (m["package"], e))
        if not _capable_package(pkg, m["version"]):
            # 通道上还是 Windows 自动更新之前的版本（设计 D0）：保持克隆装法，等支持的版本发出来再切
            raise AdoptError("通道上的 %s 还不支持 Windows 自动更新：等新版本发布后重跑一次安装命令" % m["version"])
        return pkg, data, sig, m
    finally:
        update._pinned.src = None


def _mk(p: Path) -> Path:
    p.mkdir(parents=True, exist_ok=True)
    return p


def install_managed(con, now: Optional[float] = None) -> List[str]:
    """D8：从更新源装好受管安装（解包、启动器、current、confirmed）。current 已经指向支持 Windows 的版本时跳过。"""
    from . import bootstrap
    cur = update.current_link()
    if host.is_link(cur) and launcher.windows_capable(str(cur.resolve())):
        return ["受管安装已在：%s" % update.current_version()]
    pkg, data, sig, m = fetch_release(con, now)
    try:
        main_key = updsig.signer_key(update.main_signers())
        backup_key = updsig.signer_key(update.backup_signers())
        if not main_key or not backup_key:
            raise AdoptError("读不了本机信任的发版公钥")
        try:
            lines = bootstrap.install(pkg, data, sig, main_key, updsig.fingerprint(main_key), backup_key,
                                      updsig.fingerprint(backup_key), update.source()[0], config.update_channel(),
                                      update_url=False)
        except (bootstrap.BootstrapError, update.UpdateError, ValueError) as e:
            raise AdoptError("装受管安装失败：%s" % e)
    finally:
        shutil.rmtree(str(pkg.parent), ignore_errors=True)
    if not host.is_link(cur):
        raise AdoptError("装完了但 %s 不在" % cur)
    return lines


# ---------- 服务、PATH、主会话约定（D9） ----------
def _task_xml_backup(label: str, run=subprocess.run) -> str:
    try:
        p = run(["schtasks", "/Query", "/TN", label, "/XML"], capture_output=True, text=True, errors="replace")
    except OSError:
        return ""
    return p.stdout if p.returncode == 0 else ""


def _ticket_roots(repo: Path) -> List[str]:
    """主会话约定里克隆的 ticket 根目录可能的写法：C:/…（安装向导用 Git Bash 渲染）和 C:\\…。"""
    return list(dict.fromkeys([repo.as_posix(), str(repo)]))


def rewrite_workspace(ws_md: Path, old_roots: List[str], new_root: str) -> Optional[str]:
    """把主会话约定里的 <旧根>/bin/ticket 换成 <新根>/bin/ticket（两种斜杠都试）。返回备份路径。"""
    for root in old_roots:
        for sep in ("/", "\\"):
            bak = update._rewrite(ws_md, "%s%sbin%sticket" % (root, sep, sep), "%s/bin/ticket" % new_root)
            if bak:
                return bak
    return None


def _heartbeat_after(since: float, wait: float, sleep=time.sleep, clock=time.monotonic) -> bool:
    end = clock() + wait
    hb = config.heartbeat_path()
    while clock() < end:
        try:
            if hb.stat().st_mtime > since:
                return True
        except OSError:
            pass
        sleep(1.0)
    return False


def _daemon_lock_free() -> bool:
    from . import winsvc
    return not winsvc._daemon_running()


REMOVE_CURRENT_DELAY = 15


def remove_current_if_unadopted() -> bool:
    """退回克隆装法之后撤掉 current（状态还是 unadopted 才撤：这期间又切回受管安装就不动）。返回是否撤了。"""
    with update.state_lock():
        cur = update.current_link()
        if update.read_state().get("status") != "unadopted" or not os.path.lexists(str(cur)):
            return False
        launcher._rmlink(str(cur))
        return True


class Ops:
    """和系统打交道的几步，测试里换成假的。"""

    def __init__(self):
        from . import winsvc, wininstall
        self.winsvc, self.wininstall = winsvc, wininstall

    def stop_service(self) -> None:
        self.winsvc.stop()

    def wait_daemon_gone(self, wait: float = STOP_WAIT, sleep=time.sleep, clock=time.monotonic) -> bool:
        end = clock() + wait
        while clock() < end:
            if _daemon_lock_free():
                return True
            sleep(1.0)
        return _daemon_lock_free()

    def install_service(self, managed: bool, repo: Path) -> None:
        lay = self.wininstall.Layout(managed=managed, repo=repo)
        rc = self.wininstall.install(guided=True, lay=lay)
        if rc != 0:
            raise AdoptError("装服务失败（退出码 %s）" % rc)

    def restore_service(self, rec: dict, repo: Path) -> None:
        """克隆装法原样放回：service.env 用备份的字节，计划任务按克隆布局重新注册，用户 PATH 用原值。"""
        lay = self.wininstall.Layout(managed=False, repo=repo)
        self.winsvc.stop()
        b = rec.get("backup") or {}
        if b.get("service_env") is not None:
            self.winsvc.service_env_path().write_text(b["service_env"], encoding="utf-8")
        how = self.wininstall.register(lay=lay)
        self.wininstall.start(how, lay=lay)
        if b.get("user_path") is not None:
            self.wininstall._user_env_set("PATH", b["user_path"])

    def remove_current_later(self, delay: float = REMOVE_CURRENT_DELAY) -> None:
        """另起一个脱离本窗口的进程，等 delay 秒（调用这条命令的 cmd 早已退出）再撤 current。代码用正在跑的这个版本目录
        （真实路径，不经 current；版本目录退回后保留）。"""
        from .winapi import CREATE_NEW_PROCESS_GROUP, CREATE_NO_WINDOW, DETACHED_PROCESS
        code = ("import sys, time; time.sleep(float(sys.argv[2])); sys.path.insert(0, sys.argv[1]); "
                "from ticketd import winadopt; winadopt.remove_current_if_unadopted()")
        root = str(Path(__file__).resolve().parent.parent)
        subprocess.Popen([self.wininstall.pythonw(), "-c", code, root, str(delay)], cwd=str(config.home()),
                         stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                         creationflags=DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP | CREATE_NO_WINDOW, close_fds=True)

    def user_path(self) -> str:
        return self.wininstall._user_env_get("PATH")

    def service_env_text(self) -> Optional[str]:
        try:
            return self.winsvc.service_env_path().read_text(encoding="utf-8")
        except OSError:
            return None

    def task_xml(self) -> str:
        return _task_xml_backup(self.wininstall.label())

    def bridge_start(self, profile: str, managed: bool = True, repo: Optional[Path] = None) -> Optional[str]:
        """用新 PATH 重启 bridge（它只在 start 时记下当前进程的 PATH；这个窗口的 PATH 还是旧的，改注册表也改不到它）。
        返回失败说明，成功 None。"""
        from . import bridge
        found, _ = self.wininstall.find_tools()
        env = dict(os.environ)
        lay = self.wininstall.Layout(managed=managed, repo=repo)
        env["PATH"] = self.wininstall.service_env(found, lay=lay)["PATH"]
        try:
            p = subprocess.run(host.argv(["lark-channel-bridge", "start", "--profile", profile], env["PATH"]),
                               env=env, capture_output=True, text=True, errors="replace", timeout=180)
        except (OSError, subprocess.SubprocessError) as e:
            return "bridge 没重启成（%r）" % (e,)
        if p.returncode != 0:
            return "bridge 没重启成（退出码 %s）：看 %s" % (p.returncode, bridge.daemon_logs(profile)[1])
        return None


def _workspace_md() -> Optional[Path]:
    from . import workspace
    ws = workspace.bridge_workspace()
    return Path(ws) / "CLAUDE.md" if ws else None


def adopt(con, repo: Optional[Path] = None, profile: str = "", ops: Optional[Ops] = None,
          heartbeat_wait: float = HEARTBEAT_WAIT, sleep=time.sleep) -> List[str]:
    """克隆装法 → 受管安装。失败抛 AdoptError（已退回克隆装法，说明里写着原因）。返回给人看的几行。"""
    if not host.is_windows():
        raise AdoptError("这是原生 Windows 的切换；macOS / Linux 用 ticket update adopt")
    repo = Path(repo or config.REPO).resolve()
    if adopted():  # 从受管安装或原来的克隆里再跑（重跑安装命令、克隆里的 ticket enroll）：都不再切
        return ["已经是受管安装（自动更新）：%s" % update.current_version()]
    why = blockers()
    if why:
        raise AdoptError("；".join(why))
    ops = ops or Ops()
    from . import bridge
    profile = profile or bridge.profile_name("")
    rec = {"status": "running", "repo": str(repo), "started_at": time.time(), "done": []}
    out: List[str] = []

    def done(step: str) -> None:
        rec["done"].append(step)
        write_record(rec)

    try:
        remove_current_if_unadopted()  # 刚退回、current 还没撤（见 undo）：先撤掉，按全新切换来（启动器、状态都要重装）
        had_current = host.is_link(update.current_link())
        out += install_managed(con)
        if not had_current:
            done("installed")
        rec["backup"] = {"service_env": ops.service_env_text(), "user_path": ops.user_path(),
                         "task_xml": ops.task_xml()}
        write_record(rec)
        ops.stop_service()
        done("stopped")
        if not ops.wait_daemon_gone():
            raise AdoptError("旧的守护进程 %d 秒内没退出" % STOP_WAIT)
        st = update.read_state()
        st.update(adopted_from=str(repo), adopted_at=time.time(), label=ops.wininstall.label())
        with update.state_lock():
            update.write_state(st)
        since = time.time()
        done("service")  # 先记再改：装到一半失败也会按备份放回
        ops.install_service(True, repo)
        ws_md = _workspace_md()
        if ws_md is not None:
            bak = rewrite_workspace(ws_md, _ticket_roots(repo), update.current_link().as_posix())
            if bak:
                rec["workspace_bak"] = bak
                done("workspace")
                st = update.read_state()
                st.update(workspace_md=str(ws_md), workspace_root=repo.as_posix())
                with update.state_lock():
                    update.write_state(st)
                out.append("主会话约定：ticket 路径改为 %s/bin/ticket（备份 %s）" % (update.current_link().as_posix(), bak))
            else:
                out.append("⚠️ 主会话约定 %s 里没有克隆的 ticket 路径，没改" % ws_md)
        if not _heartbeat_after(since, heartbeat_wait, sleep=sleep):
            raise AdoptError("新服务 %d 秒内没有心跳：看 %s" % (heartbeat_wait, config.logs_dir() / "daemon.err.log"))
    except BaseException as e:  # Ctrl-C 也要退回
        undo_lines = _rollback(rec, repo, ops)
        rec["status"] = "rolled_back"
        rec["error"] = str(e)[:300]
        try:
            write_record(rec)
        except OSError:
            pass
        if isinstance(e, AdoptError):
            raise AdoptError("%s；已退回原来的安装方式%s" % (e, "（" + "；".join(undo_lines) + "）" if undo_lines else ""))
        if isinstance(e, Exception):
            raise AdoptError("切换出错（%r）；已退回原来的安装方式" % (e,))
        raise
    rec["status"] = "done"
    rec["finished_at"] = time.time()
    write_record(rec)
    out.append("✅ 已切到自动更新：服务跑 %s（%s）" % (update.current_link(), update.current_version()))
    warn = ops.bridge_start(profile, True, repo)
    if warn:
        # bridge 起不来常和本次切换无关（npm 装的 bridge 自己的问题）：不为它退回整个切换（设计 D9 第 7 步）
        out.append("⚠️ " + warn + "；主会话约定里写的是 current 的完整路径，ticket 照样能用")
    else:
        out.append("bridge 已用新的 PATH 重启")
    out.append("克隆 %s 留着（退回要用：ticket update adopt --undo）" % repo)
    return out


def _rollback(rec: dict, repo: Path, ops: Ops) -> List[str]:
    """按记录倒序退回。每一步自己出错也接着退下一步，最后说明哪些没退成。"""
    notes = []
    done = list(rec.get("done") or [])
    if "workspace" in done and rec.get("workspace_bak"):
        try:
            shutil.copy2(rec["workspace_bak"], str(_workspace_md()))
        except (OSError, TypeError) as e:
            notes.append("主会话约定没放回（%r），备份在 %s" % (e, rec.get("workspace_bak")))
    if "service" in done or "stopped" in done:
        try:
            ops.restore_service(rec, repo)
        except Exception as e:
            notes.append("服务没放回（%r）：在克隆里执行 py -3 -m ticketd.wininstall install" % (e,))
    if "installed" in done:
        try:
            with update.state_lock():
                for p in (update.current_link(), update.app_dir() / "launcher.py"):
                    if os.path.lexists(str(p)):
                        launcher._rmlink(str(p)) if p.name == "current" else p.unlink()
                update.write_state({"status": "unadopted", "adopted_from": str(repo), "at": time.time()})
        except OSError as e:
            notes.append("current 没撤掉（%r）" % (e,))
    else:
        try:
            st = update.read_state()
            for k in ("adopted_from", "adopted_at", "label", "service_env", "workspace_md", "workspace_root"):
                st.pop(k, None)
            with update.state_lock():
                update.write_state(st)
        except OSError:
            pass
    return notes


def undo(con, ops: Optional[Ops] = None) -> List[str]:
    """`ticket update adopt --undo`（Windows）：回到克隆装法。"""
    if not host.is_windows():
        raise AdoptError("这是原生 Windows 的退回；macOS / Linux 用 ticket update adopt --undo")
    st = update.read_state()
    src = st.get("adopted_from")
    if st.get("status") == "unadopted":
        raise AdoptError("已经退回克隆装法了（%s）" % (src or "?"))
    if not src or not host.is_link(update.current_link()):
        raise AdoptError("不是从克隆切过来的受管安装，没有可退回的克隆")
    repo = Path(src)
    if not (repo / "ticketd" / "winsvc.py").is_file():
        raise AdoptError("原来的克隆 %s 不在了：先把它克隆回来（同一路径）再退回" % repo)
    running = _running_tickets()
    if running:
        raise AdoptError("有工单在运行（%s）：等它们结束后再退回" % "、".join(running[:5]))
    ops = ops or Ops()
    out = []
    try:
        cur, old = update.current_version(), update.package_version(repo)
        if updsig.cmp_version(old, cur) < 0:
            out.append("⚠️ 克隆是 %s，比正在运行的 %s 旧：退回后跑的是旧代码；要保持新版本，先在克隆里 git pull 再退回"
                       % (old, cur))
    except (ValueError, OSError):
        pass
    ops.stop_service()
    ops.wait_daemon_gone()
    ops.install_service(False, repo)
    root = st.get("workspace_root") or repo.as_posix()
    ws = st.get("workspace_md")
    if ws:
        bak = update._rewrite(Path(ws), "%s/bin/ticket" % update.current_link().as_posix(), "%s/bin/ticket" % root)
        if bak:
            out.append("主会话约定里的 ticket 路径已改回 %s/bin/ticket（改前备份 %s）" % (root, bak))
    with update.state_lock():
        lp = update.app_dir() / "launcher.py"
        if lp.exists():
            lp.unlink()
        update.write_state({"status": "unadopted", "adopted_from": str(repo), "at": time.time()})
    # current 稍后再撤：这条命令多半就是经 current\bin\ticket.cmd 跑的，cmd 在 Python 退出后还要再读一次这个文件，
    # 现在撤掉会让它报「The batch file cannot be found.」、退出码变成 1（CI 真机演练里见过）
    ops.remove_current_later()
    rec = read_record()
    rec.update(status="unadopted", unadopted_at=time.time())
    write_record(rec)
    out.append("服务已改回直接运行克隆 %s" % repo)
    from . import bridge
    warn = ops.bridge_start(bridge.profile_name(""), False, repo)
    if warn:
        out.append("⚠️ " + warn)
    out.append("版本目录留在 %s；重跑一次安装命令（或 ticket update adopt）会再切过去" % update.versions_dir())
    return out
