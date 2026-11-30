#!/usr/bin/env python3
"""Larkyard 的发版工具（openspec add-signed-self-update，格式见 docs/spec.md §11）。只在发布者自己的电脑上跑。

  release.py release  --tag v0.3.0 --key <主私钥> --bridge <build_bridge.py 的输出目录> [--min-from 0.2.0] [--notes ...]
        从 tag 打出可复现的版本包（tag 里有 bridge/ 源码时必须给 --bridge，放进包的 vendor/bridge/；源码本身不进包），
        一次签齐 canary / early / stable 三份清单
  release.py rollback --version 0.2.1 --channel stable --key <主私钥> [--hours 72]
        给已发布过的旧版本签一份回滚清单（有效期默认 72 小时，最长 7 天），不重新打包
  release.py pause    --key <主私钥> [--weeks 12] [--start 2026-12-01T00:00:00Z]
        按 7 天窗口预签一批首尾相接的暂停标记
  release.py rekey    --backup-key <离线备份私钥> --old-main <旧主公钥> --new-main <新主公钥>
        用离线备份私钥签换钥清单
  release.py publish  <签好的 .json> --to <更新源目录>
        把一份预签文件放到更新源的对应位置（不需要私钥）：通道清单、暂停标记、换钥清单
  release.py unpublish-pause --to <更新源目录>
  release.py publish-installer --url https://<发布地址> --main <主公钥.pub> --backup <备份公钥.pub> --to <更新源目录>
        把一行安装脚本（填好默认发布地址）和两把公钥放到更新源根目录：install.sh、keys/main.pub、keys/backup.pub
  release.py bundle   --feed <更新源目录> --out <目录> [--channel stable] [--readme <说明文件>]...
        从更新源里取一个通道的当前版本，做成离线升级包 larkyard-<版本>-upgrade/（feed/ + upgrade.sh + 说明）和同名 .zip：
        发布地址打不开时，把 zip 拷到旧机器上，sh upgrade.sh [--dry-run] 升级已经在跑的旧安装（放在任何路径都行）

  release.py ship     --tag v0.3.0 --key <主公钥.pub> --console <控制台仓库> [--bridge <目录>] [--keep 3] [--dry-run]
        日常发版一条命令：预检 → 构建 bridge（没给 --bridge 时；同一份源码已构建过就复用）→ 签名（已签过就复用）→ 发布 stable → 裁剪更新源并用控制台的 package.sh 打包
        → 部署 → 台账 → 核对 healthz 和线上清单；做过的步骤重跑时跳过（spec §11「一条命令发版上线」）

签名用 `ssh-keygen -Y sign -n larkyard-release`，只接受 Ed25519（含硬件密钥 ed25519-sk）；--key 给 .pub 时用 ssh-agent 里的私钥。
本工具不读、不复制、不记录私钥内容，也没有在服务器上签名的模式。
序号：$LARKYARD_RELEASE_HOME（默认 ~/.larkyard-release）下的 seq 计数器 + signlog.jsonl 签名日志，每签一份加一；
计数器比日志里用过的最大序号小（被回拨）时拒绝签名。产物默认写到 $LARKYARD_RELEASE_HOME/out。
所有清单共用这一个序号：发版后签过回滚清单，再推进预签的通道清单时它的序号更小，客户端会按旧清单拒绝；
publish 发现目标位置已有序号更大的清单就拒绝，这时用 release 重新签一份。
"""
from __future__ import annotations

import argparse
import gzip
import hashlib
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tarfile
import time
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))
from ticketd import bridge as _bridge  # noqa: E402
from ticketd import pkgfmt, updsig  # noqa: E402

DEFAULT_HOURS = 72
MAX_HOURS = 7 * 24
WINDOW = 7 * 86400


class ReleaseError(Exception):
    pass


def state_home() -> Path:
    return Path(os.environ.get("LARKYARD_RELEASE_HOME") or Path.home() / ".larkyard-release").expanduser()


def _git(repo: Path, *args, binary=False) -> "str | bytes":
    p = subprocess.run(["git", "-C", str(repo)] + list(args), capture_output=True)
    if p.returncode != 0:
        raise ReleaseError("git %s 失败：%s" % (" ".join(args), p.stderr.decode("utf-8", "replace").strip()))
    return p.stdout if binary else p.stdout.decode("utf-8")


# ---------- 打包 ----------
def tag_version(repo: Path, tag: str) -> tuple:
    """返回 (版本号, 提交号, 提交时间)。tag 不存在、__version__ 和 tag 不一致都拒绝。"""
    if not re.fullmatch(r"v\d+(\.\d+){1,3}", tag):
        raise ReleaseError("tag 要写成 v<版本号>，如 v0.3.0")
    try:
        commit = _git(repo, "rev-parse", "--verify", "%s^{commit}" % tag).strip()
    except ReleaseError:
        raise ReleaseError("tag %s 不存在" % tag)
    init = _git(repo, "show", "%s:ticketd/__init__.py" % commit)
    m = re.search(r'^__version__\s*=\s*"([^"]+)"', init, re.M)
    have = m.group(1) if m else ""
    if have != tag[1:]:
        raise ReleaseError("版本号与 tag 不一致：tag %s，ticketd/__init__.py 里是 %r" % (tag, have))
    when = int(_git(repo, "show", "-s", "--format=%ct", commit).strip())
    return have, commit, when


def check_clean(repo: Path) -> None:
    if _git(repo, "status", "--porcelain", "--untracked-files=no").strip():
        raise ReleaseError("工作树有未提交的改动，先提交或还原")


BRIDGE_SOURCE = "bridge/"   # 仓库里的 bridge 源码（T0112 起）：发版包只带 build_bridge.py 构建出的 vendor/bridge/


def _bridge_want(repo: Path, commit: str) -> "str | None":
    """这个 tag 要求的 bridge 标识（BRIDGE.json 的 commit）：有 bridge/ 源码时是它的 git 树对象号；
    更早的 tag 用 vendor/bridge.lock.json 里 fork 的提交号；都没有返回 None（不打包 bridge）。"""
    try:
        tree = _git(repo, "rev-parse", "--verify", "--quiet", "%s:bridge" % commit).strip()
        if _git(repo, "cat-file", "-t", tree).strip() == "tree":
            return tree
    except ReleaseError:
        pass
    try:
        raw = _git(repo, "show", "%s:vendor/bridge.lock.json" % commit)
    except ReleaseError:
        return None
    try:
        lock = json.loads(raw)
    except ValueError as e:
        raise ReleaseError("vendor/bridge.lock.json 不是合法的 JSON：%s" % e)
    return str((lock or {}).get("commit") or "")


def bridge_files(repo: Path, commit: str, bridge_dir) -> list:
    """tag 带 bridge 时：核对 --bridge 目录（BRIDGE.json 的 commit = 这个 tag 的 bridge/ 树对象号（老 tag 是锁文件里的提交）、
    tree_sha256 = 实际内容），返回 [(包内相对路径, 权限, 内容)]，放到 vendor/bridge/ 下。tag 不带 bridge 时不能给 --bridge。"""
    want = _bridge_want(repo, commit)
    if want is None:
        if bridge_dir:
            raise ReleaseError("这个 tag 里没有 bridge/ 源码，不能打包 bridge")
        return []
    if not bridge_dir:
        raise ReleaseError("这个 tag 要打包 bridge：先 scripts/build_bridge.py --ref <tag> --out <目录>，再加 --bridge <目录>")
    d = Path(bridge_dir)
    info = _bridge.bridge_info(d)
    if not info:
        raise ReleaseError("%s 里没有有效的 BRIDGE.json" % d)
    if info.get("commit") != want:
        raise ReleaseError("bridge 目录是从 %s 构建的，这个 tag 的 bridge 源码是 %s（用 build_bridge.py --ref <tag> 重新构建）"
                           % (info.get("commit"), want))
    try:
        actual = _bridge.tree_digest(d)
    except _bridge.BridgeError as e:
        raise ReleaseError(str(e))
    if actual != info.get("tree_sha256"):
        raise ReleaseError("bridge 目录的内容和 BRIDGE.json 记的不一致（构建之后被改过？）")
    if not (d / _bridge.BRIDGE_ENTRY).is_file():
        raise ReleaseError("bridge 目录里缺 %s" % _bridge.BRIDGE_ENTRY)
    out = []
    for dirpath, dirnames, filenames in os.walk(str(d)):
        for name in filenames:
            p = Path(dirpath) / name
            rel = p.relative_to(d).as_posix()
            mode = "100755" if os.stat(str(p)).st_mode & 0o111 else "100644"
            out.append(("vendor/bridge/" + rel, mode, p))
    return out


def build_package(repo: Path, commit: str, version: str, mtime: int, extra=()) -> bytes:
    """只含该提交里被跟踪的文件（bridge/ 源码除外；加上 extra：构建好的 bridge）；固定 mtime（提交时间）、属主、权限和排序，
    gzip 头不带时间：同一 tag、同一 bridge 两次打包字节相同。"""
    prefix = "larkyard-%s" % version
    entries = []
    for line in _git(repo, "ls-tree", "-r", "-z", "--full-tree", commit).split("\0"):
        if not line:
            continue
        meta, path = line.split("\t", 1)
        if path.startswith(BRIDGE_SOURCE):
            continue  # 源码不进包：客户端只用构建好的 vendor/bridge/
        mode, typ, obj = meta.split()
        if typ != "blob" or mode not in ("100644", "100755"):
            raise ReleaseError("不支持打包链接或子模块：%s" % path)
        entries.append((path, mode, obj))
    tracked = {e[0] for e in entries}
    for path, mode, src in extra:
        if path in tracked:
            raise ReleaseError("仓库里已有 %s，和打包的 bridge 冲突" % path)
        entries.append((path, mode, src))
    # 一个包给所有平台（openspec windows-self-update D7）：仓库自己的文件出现 Windows 上建不出来的路径就不发；
    # vendor/（第三方依赖，Windows 第一批解包时跳过）只告警，免得一个依赖的文件名挡住全平台发版
    for path, why in pkgfmt.windows_problems(sorted(e[0] for e in entries)):
        if path.startswith("vendor/"):
            print("release: ⚠️ %s：%s（Windows 上解包会跳过 vendor/）" % (path, why), file=sys.stderr)
        else:
            raise ReleaseError("%s：%s，Windows 上建不出来。改名后再发版" % (path, why))
    raw = io.BytesIO()
    with tarfile.open(fileobj=raw, mode="w", format=tarfile.PAX_FORMAT) as tf:
        dirs = set()
        for path, mode, obj in sorted(entries):
            parts = path.split("/")
            for i in range(1, len(parts)):
                d = "/".join(parts[:i])
                if d not in dirs:
                    dirs.add(d)
                    ti = tarfile.TarInfo("%s/%s" % (prefix, d))
                    ti.type, ti.mode, ti.mtime = tarfile.DIRTYPE, 0o755, mtime
                    tf.addfile(ti)
            data = obj.read_bytes() if isinstance(obj, Path) else \
                pkgfmt.for_package(path, _git(repo, "cat-file", "blob", obj, binary=True))
            ti = tarfile.TarInfo("%s/%s" % (prefix, path))
            ti.size, ti.mtime = len(data), mtime
            ti.mode = 0o755 if mode == "100755" else 0o644
            ti.uid = ti.gid = 0
            ti.uname = ti.gname = ""
            tf.addfile(ti, io.BytesIO(data))
    out = io.BytesIO()
    with gzip.GzipFile(filename="", mode="wb", fileobj=out, mtime=0, compresslevel=9) as gz:
        gz.write(raw.getvalue())
    return out.getvalue()


DESTRUCTIVE = re.compile(r"\b(DROP|RENAME)\b", re.I)


def migration_warnings(repo: Path, tag: str) -> list:
    """db.py 相对上一个 tag 新增的行里有 DROP / RENAME：回滚到旧版本时旧代码可能读不了新库。"""
    try:
        prev = _git(repo, "describe", "--tags", "--abbrev=0", "%s^" % tag).strip()
    except ReleaseError:
        return []
    diff = _git(repo, "diff", prev, tag, "--", "ticketd/db.py")
    hits = [l[1:].strip() for l in diff.splitlines() if l.startswith("+") and not l.startswith("+++")
            and DESTRUCTIVE.search(l)]
    return ["ticketd/db.py 相对 %s 新增了可能破坏兼容的迁移（DROP / RENAME），自动回滚后旧版本可能读不了新库：%s"
            % (prev, h[:120]) for h in hits]


# ---------- 签名 ----------
def key_type(key: Path) -> str:
    p = subprocess.run([updsig.ssh_keygen(), "-l", "-f", str(key)], capture_output=True, text=True,
                       stdin=subprocess.DEVNULL, timeout=30)
    m = re.search(r"\(([A-Z0-9-]+)\)\s*$", p.stdout.strip())
    if p.returncode != 0 or not m:
        raise ReleaseError("读不了密钥 %s 的类型" % key)
    return m.group(1)


def check_key(key: Path) -> None:
    if not key.exists():
        raise ReleaseError("密钥不存在：%s" % key)
    t = key_type(key)
    if t not in ("ED25519", "ED25519-SK"):
        raise ReleaseError("只接受 Ed25519 密钥，%s 是 %s" % (key, t))


def _log_path() -> Path:
    return state_home() / "signlog.jsonl"


def _log_max() -> int:
    best = 0
    try:
        for line in _log_path().read_text(encoding="utf-8").splitlines():
            try:
                best = max(best, int(json.loads(line)["seq"]))
            except (ValueError, KeyError, TypeError):
                raise ReleaseError("签名日志 %s 有损坏的行，先人工核对" % _log_path())
    except FileNotFoundError:
        pass
    return best


def next_seq() -> int:
    """计数器 + 1；计数器比签名日志里用过的最大序号小（被回拨）就拒绝。"""
    counter = state_home() / "seq"
    try:
        cur = int(counter.read_text(encoding="utf-8").strip() or 0)
    except FileNotFoundError:
        cur = 0
    except ValueError:
        raise ReleaseError("序号计数器 %s 不是整数" % counter)
    used = _log_max()
    if cur < used:
        raise ReleaseError("序号回退：计数器是 %d，签名日志里已用到 %d。不签名；核对后把计数器改回 %d" % (cur, used, used))
    return cur + 1


def _commit_seq(seq: int, record: dict) -> None:
    home = state_home()
    home.mkdir(parents=True, exist_ok=True)
    with open(str(_log_path()), "a", encoding="utf-8") as f:
        f.write(json.dumps(dict(record, seq=seq), ensure_ascii=False, sort_keys=True) + "\n")
        f.flush()
        os.fsync(f.fileno())
    tmp = home / ("seq.tmp-%d" % os.getpid())
    tmp.write_text("%d\n" % seq, encoding="utf-8")
    os.replace(str(tmp), str(home / "seq"))


def sign_bytes(data: bytes, key: Path) -> bytes:
    import tempfile
    with tempfile.TemporaryDirectory(prefix="larkyard-sign-") as d:
        f = Path(d) / "manifest.json"
        f.write_bytes(data)
        p = subprocess.run([updsig.ssh_keygen(), "-Y", "sign", "-f", str(key), "-n", updsig.NAMESPACE, str(f)],
                           capture_output=True, text=True, timeout=120)
        sig = Path(str(f) + ".sig")
        if p.returncode != 0 or not sig.is_file():
            raise ReleaseError("签名失败：%s" % p.stderr.strip()[:300])
        return sig.read_bytes()


def sign_doc(doc: dict, key: Path, dest: Path, now: float) -> dict:
    """分配序号、签名、写出 .json 和 .sig，再记进签名日志。"""
    seq = next_seq()
    doc = dict(doc, format=updsig.FORMAT, product=updsig.PRODUCT, seq=seq, signed_at=updsig.iso(now))
    data = updsig.canonical(doc)
    sig = sign_bytes(data, key)
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_bytes(data)
    Path(str(dest) + ".sig").write_bytes(sig)
    _commit_seq(seq, {"kind": doc["kind"], "version": doc.get("version"), "channel": doc.get("channel"),
                      "sha256": hashlib.sha256(data).hexdigest(), "file": str(dest), "at": doc["signed_at"],
                      "key_fingerprint": _fp(key)})
    return doc


def _fp(key: Path) -> str:
    p = subprocess.run([updsig.ssh_keygen(), "-l", "-f", str(key)], capture_output=True, text=True,
                       stdin=subprocess.DEVNULL, timeout=30)
    parts = p.stdout.split()
    return parts[1] if len(parts) > 1 else ""


# ---------- 命令 ----------
def cmd_release(a) -> list:
    repo = Path(a.repo).resolve()
    out = Path(a.out)
    key = Path(a.key).expanduser()
    check_key(key)
    check_clean(repo)
    version, commit, when = tag_version(repo, a.tag)
    updsig.version_tuple(a.min_from)
    lines = ["⚠️ " + w for w in migration_warnings(repo, a.tag)]
    extra = bridge_files(repo, commit, a.bridge)
    if extra:
        info = _bridge.bridge_info(Path(a.bridge))
        lines.append("bridge：%s（%s），%d 个文件" % (info.get("version"), info.get("commit"), len(extra)))
    pkg = build_package(repo, commit, version, when, extra)
    name = "larkyard-%s.tar.gz" % version
    pdir = out / "packages"
    pdir.mkdir(parents=True, exist_ok=True)
    pp = pdir / name
    if pp.exists() and pp.read_bytes() != pkg:
        raise ReleaseError("%s 已存在且内容不同（同一个 tag 打出了不同的包？）" % pp)
    pp.write_bytes(pkg)
    sha = hashlib.sha256(pkg).hexdigest()
    lines.append("包：%s  sha256 %s  %d 字节" % (pp, sha, len(pkg)))
    now = time.time()
    for ch in updsig.CHANNELS:
        doc = sign_doc({"kind": "release", "version": version, "package": name, "sha256": sha, "size": len(pkg),
                        "channel": ch, "min_from": a.min_from, "commit": commit, "notes": a.notes},
                       key, out / "signed" / version / ("%s.json" % ch), now)
        lines.append("清单：%s  序号 %d" % (out / "signed" / version / ("%s.json" % ch), doc["seq"]))
    lines.append("推进到某个通道：release.py publish %s --to <更新源目录>" % (out / "signed" / version / "canary.json"))
    return lines


def _release_doc(out: Path, version: str) -> dict:
    for ch in updsig.CHANNELS:
        p = out / "signed" / version / ("%s.json" % ch)
        if p.is_file():
            return json.loads(p.read_text(encoding="utf-8"))
    raise ReleaseError("没找到 %s 的发版清单（%s）：只能为发过的版本签回滚清单" % (version, out / "signed" / version))


def cmd_rollback(a) -> list:
    out = Path(a.out)
    key = Path(a.key).expanduser()
    if a.hours <= 0 or a.hours > MAX_HOURS:
        raise ReleaseError("回滚清单的有效期最长 7 天（%d 小时）" % MAX_HOURS)
    if a.channel not in updsig.CHANNELS:
        raise ReleaseError("通道只能是 %s" % " / ".join(updsig.CHANNELS))
    check_key(key)
    base = _release_doc(out, a.version)
    pkg = out / "packages" / base["package"]
    if not pkg.is_file() or hashlib.sha256(pkg.read_bytes()).hexdigest() != base["sha256"]:
        raise ReleaseError("旧版本的包 %s 不在或和发版清单不一致" % pkg)
    now = time.time()
    doc = {k: base[k] for k in ("version", "package", "sha256", "size", "min_from", "commit")}
    doc.update(kind="rollback", channel=a.channel, notes=a.notes or "回滚到 %s" % a.version,
               expires_at=updsig.iso(now + a.hours * 3600))
    dest = out / "signed" / a.version / ("rollback-%s-%d.json" % (a.channel, next_seq()))
    doc = sign_doc(doc, key, dest, now)
    return ["回滚清单：%s  序号 %d  到期 %s" % (dest, doc["seq"], doc["expires_at"])]


def cmd_pause(a) -> list:
    key = Path(a.key).expanduser()
    check_key(key)
    if not 1 <= a.weeks <= 52:
        raise ReleaseError("--weeks 在 1～52 之间")
    now = time.time()
    start = updsig.parse_iso(a.start) if a.start else float(int(now // 86400) * 86400)
    lines = []
    for i in range(a.weeks):
        nb, na = start + i * WINDOW, start + (i + 1) * WINDOW
        dest = Path(a.out) / "signed" / "pause" / ("%s.json" % updsig.iso(nb)[:10])
        doc = sign_doc({"kind": "pause", "not_before": updsig.iso(nb), "not_after": updsig.iso(na)}, key, dest, now)
        lines.append("暂停标记：%s  %s ～ %s  序号 %d" % (dest, doc["not_before"], doc["not_after"], doc["seq"]))
    return lines


def cmd_rekey(a) -> list:
    key = Path(a.backup_key).expanduser()
    check_key(key)
    new_main = updsig.parse_pubkey(updsig.read_pubkey_arg(a.new_main))
    old_main = updsig.parse_pubkey(updsig.read_pubkey_arg(a.old_main))
    if _fp(key) in (updsig.fingerprint(new_main), updsig.fingerprint(old_main)):
        raise ReleaseError("新、旧主公钥都不能和备份密钥是同一把")
    if new_main == old_main:
        raise ReleaseError("新主公钥和旧主公钥是同一把")
    now = time.time()
    dest = Path(a.out) / "signed" / ("rekey-%d.json" % next_seq())
    doc = sign_doc({"kind": "rekey", "new_main_key": new_main, "old_main_key": old_main}, key, dest, now)
    return ["换钥清单：%s  序号 %d  新主公钥 %s" % (dest, doc["seq"], updsig.fingerprint(new_main))]


def _copy_pair(src: Path, dst: Path) -> None:
    dst.parent.mkdir(parents=True, exist_ok=True)
    sig = Path(str(src) + ".sig")
    if not sig.is_file():
        raise ReleaseError("缺签名文件 %s" % sig)
    # 先放签名、再原子替换清单，客户端读到的总是一对
    shutil.copyfile(str(sig), str(dst) + ".sig.tmp")
    shutil.copyfile(str(src), str(dst) + ".tmp")
    os.replace(str(dst) + ".sig.tmp", str(dst) + ".sig")
    os.replace(str(dst) + ".tmp", str(dst))


def cmd_publish(a) -> list:
    src = Path(a.file)
    doc = json.loads(src.read_text(encoding="utf-8"))
    to = Path(a.to)
    kind = doc.get("kind")
    if kind in ("release", "rollback"):
        pkg = Path(a.packages or (src.parent.parent.parent / "packages")) / doc["package"]
        if not pkg.is_file():
            raise ReleaseError("找不到包 %s（用 --packages 指定目录）" % pkg)
        dst_pkg = to / "packages" / doc["package"]
        if not dst_pkg.exists() or dst_pkg.read_bytes() != pkg.read_bytes():
            dst_pkg.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(str(pkg), str(dst_pkg) + ".tmp")
            os.replace(str(dst_pkg) + ".tmp", str(dst_pkg))
        dst = to / "channels" / doc["channel"] / "manifest.json"
    elif kind == "pause":
        dst = to / "pause.json"
    elif kind == "rekey":
        dst = to / "rekey.json"
    else:
        raise ReleaseError("不认识的类型：%r" % (kind,))
    try:
        live = json.loads(dst.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        live = {}
    if kind != "pause" and isinstance(live, dict) and isinstance(live.get("seq"), int) \
            and live["seq"] > doc.get("seq", 0):  # 暂停标记按时间窗口生效，客户端不比序号
        # 客户端只认更大的序号：比如推进前这个通道发过回滚清单，预签的清单放上去也会被当成重放拒绝
        hint = "用 release.py release 为这个版本重新签" if kind == "release" else "重新签一份"
        raise ReleaseError("%s 上现在是序号 %d 的%s清单，这份是 %d：客户端会按旧清单拒绝。%s" % (
            dst, live["seq"], live.get("kind", ""), doc.get("seq", 0), hint))
    _copy_pair(src, dst)
    return ["已发布：%s → %s" % (src, dst)]


def cmd_publish_installer(a) -> list:
    """一行安装脚本 + 两把公钥。脚本里的指纹必须就是这两把公钥的：不一致说明仓库里的 install.sh 没跟上换钥。"""
    url = a.url.rstrip("/")
    # 会被填进 install.sh 的双引号里：$ ` " \\ 会被 shell 解释（比如 Azure 的 $web），一律拒绝
    if not re.fullmatch(r"https://[A-Za-z0-9._~:/?#\[\]@!&'()*+,;=%-]+", url):
        raise ReleaseError("发布地址要 https://，且不能含 $ ` \" \\ 和空白")
    repo = Path(a.repo)
    check_clean(repo)
    # 发布的是提交里的 install.sh（和仓库里的可以逐字节比对），不是工作树里的
    text = _git(repo, "show", "HEAD:install.sh")
    if '"@RELEASE_URL@"' not in text:
        raise ReleaseError("install.sh 里没有 @RELEASE_URL@ 占位")
    keys = {}
    for label, arg, var in (("主公钥", a.main, "RELEASE_KEY_FP"), ("备份公钥", a.backup, "BACKUP_KEY_FP")):
        k = updsig.parse_pubkey(updsig.read_pubkey_arg(arg))
        m = re.search(r'^%s="(SHA256:[^"]+)"' % var, text, re.M)
        if not m or m.group(1) != updsig.fingerprint(k):
            raise ReleaseError("install.sh 里的 %s 指纹（%s）和给的%s（%s）不一致：先改仓库里的 install.sh" % (
                var, m.group(1) if m else "无", label, updsig.fingerprint(k)))
        keys[var] = k
    to = Path(a.to)
    (to / "keys").mkdir(parents=True, exist_ok=True)
    for name, k in (("main.pub", keys["RELEASE_KEY_FP"]), ("backup.pub", keys["BACKUP_KEY_FP"])):
        (to / "keys" / (name + ".tmp")).write_text(k + "\n", encoding="utf-8")
        os.replace(str(to / "keys" / (name + ".tmp")), str(to / "keys" / name))
    (to / "install.sh.tmp").write_text(text.replace('"@RELEASE_URL@"', '"%s"' % url, 1), encoding="utf-8")
    os.chmod(str(to / "install.sh.tmp"), 0o755)
    os.replace(str(to / "install.sh.tmp"), str(to / "install.sh"))
    return ["已发布：%s/install.sh、keys/main.pub、keys/backup.pub" % to,
            "员工执行：curl -fsSL %s/install.sh | sh" % url]


OFFLINE_ENTRY = Path(__file__).resolve().parent / "upgrade-offline.sh"


def cmd_bundle(a) -> list:
    """离线升级包：更新源里一个通道当前的发版清单、签名、包，加上 install.sh、两把公钥、feed/CHANNEL 和入口 upgrade.sh。
    打包前核对：清单用 feed 里的主公钥验签、包的大小和摘要对得上清单、install.sh 内置的指纹就是这两把公钥的、
    install.sh 填好了发布地址。只打发版清单（回滚清单有有效期，离线包放几天就过期）。
    升级包里的 install.sh 本身也在 zip 里，所以 zip 的完整性要靠传递渠道（自己 AirDrop、核对打印出来的 zip 摘要）。"""
    import tempfile
    import zipfile
    feed, ch = Path(a.feed), a.channel
    m, sig = feed / "channels" / ch / "manifest.json", feed / "channels" / ch / "manifest.json.sig"
    try:
        data, sigb = m.read_bytes(), sig.read_bytes()
        doc = json.loads(data.decode("utf-8"))
        text = (feed / "install.sh").read_text(encoding="utf-8")
        keys = {n: updsig.parse_pubkey((feed / "keys" / ("%s.pub" % n)).read_text(encoding="utf-8")) for n in ("main", "backup")}
    except (OSError, ValueError) as e:
        raise ReleaseError("更新源 %s 不完整（要有 install.sh、keys/main.pub、keys/backup.pub、channels/%s/manifest.json(.sig)）：%s"
                           % (feed, ch, e))
    if doc.get("kind") != "release" or doc.get("channel") != ch:
        raise ReleaseError("%s 不是 %s 通道的发版清单（kind=%s）" % (m, ch, doc.get("kind")))
    with tempfile.TemporaryDirectory() as d:
        signers = Path(d) / "allowed_signers"
        updsig.write_signers(signers, updsig.MAIN_PRINCIPAL, keys["main"])
        if not updsig.verify(data, sigb, signers, updsig.MAIN_PRINCIPAL):
            raise ReleaseError("%s 的签名和 keys/main.pub 对不上" % m)
    for var, n in (("RELEASE_KEY_FP", "main"), ("BACKUP_KEY_FP", "backup")):
        mm = re.search(r'^%s="(SHA256:[^"]+)"' % var, text, re.M)
        if not mm or mm.group(1) != updsig.fingerprint(keys[n]):
            raise ReleaseError("install.sh 里的 %s 和 keys/%s.pub 不一致" % (var, n))
    if '"@RELEASE_URL@"' in text:
        raise ReleaseError("%s/install.sh 还没填发布地址（用 publish-installer 发布的那份）：升级后机器会没有自动更新源" % feed)
    version, package = str(doc["version"]), str(doc["package"])
    if not re.fullmatch(r"\d+(\.\d+){1,3}", version) or package != "larkyard-%s.tar.gz" % version:
        raise ReleaseError("清单里的版本或包名不对：%s / %s" % (version, package))
    pkg = feed / "packages" / package
    blob = pkg.read_bytes() if pkg.is_file() else b""
    if len(blob) != doc.get("size") or hashlib.sha256(blob).hexdigest() != doc.get("sha256"):
        raise ReleaseError("%s 的大小或摘要和清单不一致" % pkg)
    name = "larkyard-%s-upgrade" % version
    out = Path(a.bundle_out)
    dest, zpath = out / name, out / (name + ".zip")
    for x in (dest, zpath):
        if x.exists():
            raise ReleaseError("%s 已经存在：先挪走" % x)
    # 放进去的就是上面核对过的这几份字节（不再从更新源重读：同时有 publish 也不会混进别的版本）
    files = {"feed/install.sh": (text.encode("utf-8"), 0o755),
             "feed/keys/main.pub": ((feed / "keys/main.pub").read_bytes(), 0o644),
             "feed/keys/backup.pub": ((feed / "keys/backup.pub").read_bytes(), 0o644),
             "feed/channels/%s/manifest.json" % ch: (data, 0o644), "feed/channels/%s/manifest.json.sig" % ch: (sigb, 0o644),
             "feed/packages/%s" % package: (blob, 0o644), "feed/CHANNEL": (("%s\n" % ch).encode(), 0o644),
             "upgrade.sh": (OFFLINE_ENTRY.read_bytes(), 0o755)}
    for k in ("main", "backup"):
        if updsig.parse_pubkey(files["feed/keys/%s.pub" % k][0].decode("utf-8")) != keys[k]:
            raise ReleaseError("keys/%s.pub 在核对之后变了" % k)
    for r in a.readme or []:
        rn = Path(r).name
        if rn in files or rn == "feed":
            raise ReleaseError("说明文件不能叫 %s" % rn)
        files[rn] = (Path(r).read_bytes(), 0o644)
    tmp, zt = out / (".%s.tmp" % name), out / (".%s.zip.tmp" % name)
    try:
        shutil.rmtree(str(tmp), ignore_errors=True)
        for rel, (content, mode) in files.items():
            d = tmp / rel
            d.parent.mkdir(parents=True, exist_ok=True)
            d.write_bytes(content)
            os.chmod(str(d), mode)
        with zipfile.ZipFile(str(zt), "w", zipfile.ZIP_DEFLATED) as z:
            for f in sorted(tmp.rglob("*")):
                arc = (Path(name) / f.relative_to(tmp)).as_posix() + ("/" if f.is_dir() else "")
                zi = zipfile.ZipInfo(arc, date_time=(2026, 1, 1, 0, 0, 0))
                zi.create_system = 3  # unix：解压后保留可执行位
                zi.external_attr = ((0o40755 if f.is_dir() else 0o100000 | (f.stat().st_mode & 0o777)) << 16) | (
                    0x10 if f.is_dir() else 0)
                zi.compress_type = zipfile.ZIP_DEFLATED
                z.writestr(zi, b"" if f.is_dir() else f.read_bytes())
        os.replace(str(tmp), str(dest))
        os.replace(str(zt), str(zpath))
    finally:
        shutil.rmtree(str(tmp), ignore_errors=True)
        if zt.exists():
            zt.unlink()
    zsha = hashlib.sha256(zpath.read_bytes()).hexdigest()
    return ["离线升级包：%s（%s %s 通道，包 sha256 %s）" % (dest, version, ch, doc["sha256"]),
            "zip：%s  sha256 %s（升级包里的 install.sh 也在 zip 里：拷到别的机器后可以核对这个摘要）" % (zpath, zsha),
            "旧机器上：解压后 sh %s/upgrade.sh --dry-run，再 sh %s/upgrade.sh" % (name, name)]


def cmd_unpublish_pause(a) -> list:
    to = Path(a.to)
    for p in (to / "pause.json", to / "pause.json.sig"):
        try:
            p.unlink()
        except FileNotFoundError:
            pass
    return ["已撤下暂停标记"]


# ---------- ship：发版 + 部署一条命令（spec §11.x） ----------
class ShipOps:
    """ship 用到的外部命令（ssh-add / ssh / scp / curl / bash）。单测换成假的，不碰真实服务器。"""

    def run(self, argv, cwd=None) -> tuple:
        try:
            p = subprocess.run([str(x) for x in argv], cwd=None if cwd is None else str(cwd), capture_output=True,
                               text=True, stdin=subprocess.DEVNULL, timeout=900)
        except (OSError, subprocess.TimeoutExpired) as e:
            return 127, "", str(e)
        return p.returncode, p.stdout, p.stderr

    def sleep(self, seconds: float) -> None:
        time.sleep(seconds)

    def build_bridge(self, repo: Path, ref: str, out: Path) -> dict:
        """等同 scripts/build_bridge.py --ref <ref> --out <out>，只是取 --repo 指定的仓库（要 git、Node、pnpm）。"""
        sys.path.insert(0, str(Path(__file__).resolve().parent))
        import build_bridge
        try:
            return build_bridge.build(out, state_home() / "bridge-build", ref, repo=repo)
        except build_bridge.BuildError as e:
            raise ReleaseError("构建 bridge 失败：%s" % e)


def make_ship_ops() -> ShipOps:
    return ShipOps()


def _pkg_version(name: str):
    m = re.fullmatch(r"larkyard-(\d+(?:\.\d+)*)\.tar\.gz", name)
    return tuple(int(x) for x in m.group(1).split(".")) if m else None


def trim_feed(feed: Path, dest: Path, keep: int) -> list:
    """把更新源拷一份到 dest，packages/ 里只留按版本号最新的 keep 个包，再加上任何通道清单正指向的包
    （控制台包有 50MB 上限，全量更新源放不下）。原更新源不动。返回留下的包名（排好序）。"""
    dest.mkdir(parents=True)
    for entry in feed.iterdir():
        if entry.name == "packages":
            continue
        if entry.is_dir():
            shutil.copytree(str(entry), str(dest / entry.name), copy_function=shutil.copyfile)
        else:
            shutil.copyfile(str(entry), str(dest / entry.name))
    names = [p.name for p in (feed / "packages").iterdir() if p.is_file() and _pkg_version(p.name)] \
        if (feed / "packages").is_dir() else []
    kept = set(sorted(names, key=_pkg_version)[-keep:] if keep > 0 else [])
    for m in feed.glob("channels/*/manifest.json"):
        try:
            pkg = json.loads(m.read_text(encoding="utf-8")).get("package")
        except (OSError, ValueError):
            continue
        if pkg in names:
            kept.add(pkg)
    (dest / "packages").mkdir()
    for n in sorted(kept):
        shutil.copyfile(str(feed / "packages" / n), str(dest / "packages" / n))  # 不带扩展属性
    return sorted(kept)


def _env_file(path: Path) -> dict:
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return {}
    out = {}
    for line in text.splitlines():
        if "=" in line and not line.lstrip().startswith("#"):
            k, v = line.split("=", 1)
            out[k.strip()] = _env_value(v)
    return out


def _env_value(v: str) -> str:
    """shell 风格的值：引号里原样；不在引号里时，前面有空白的 # 起是行尾注释（abc#def 里的 # 不是）。"""
    v = v.strip()
    if v[:1] in ("'", '"'):
        end = v.find(v[0], 1)
        if end > 0:
            return v[1:end]
    m = re.search(r"\s#", v)
    return (v[:m.start()] if m else v).strip()


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(str(path), "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


class _Server:
    """经部署通道（deploy 用户 + sudo larkyard-deploy，控制台仓库 deploy/README.md）操作控制台服务器。"""

    SSH_OPTS = ["-o", "BatchMode=yes", "-o", "ConnectTimeout=20"]

    def __init__(self, ops, ip: str, url: str):
        self.ops, self.target, self.url = ops, "deploy@" + ip, url

    def ssh(self, *remote) -> tuple:
        return self.ops.run(["ssh"] + self.SSH_OPTS + [self.target] + list(remote))

    def status(self) -> str:
        code, out, err = self.ssh("sudo", "larkyard-deploy", "status")
        m = re.search(r"^当前版本：(\S+)", out, re.M)
        if code != 0 or not m:
            raise ReleaseError("读不到服务器上的控制台版本（部署钥匙、出口 IP 或服务器有问题）：%s" % (err or out).strip()[:300])
        return m.group(1)

    def journal_errors(self) -> list:
        code, out, _ = self.ssh("journalctl", "--no-pager", "-u", "larkyard-console", "--since", "-3min")
        return [l for l in out.splitlines() if re.search(r"error|traceback|exception", l, re.I)][-20:]

    def upload(self, *files: Path) -> None:
        code, out, err = self.ops.run(["scp"] + self.SSH_OPTS + [str(f) for f in files] + [self.target + ":incoming/"])
        if code != 0:
            raise ReleaseError("上传控制台包失败：%s" % (err or out).strip()[:300])

    def install(self, version: str) -> None:
        code, out, err = self.ssh("sudo", "larkyard-deploy", "install", version)
        if code != 0:
            raise ReleaseError("部署失败：%s\n%s" % ((err or out).strip()[:300], "\n".join(self.journal_errors())))

    def healthz(self) -> str:
        code, out, _ = self.ops.run(["curl", "-s", "-o", "/dev/null", "-w", "%{http_code}", "--max-time", "15",
                                     self.url + "/healthz"])
        return out.strip() if code == 0 else "连不上"

    def live_stable(self) -> dict:
        code, out, _ = self.ops.run(["curl", "-s", "--max-time", "15",
                                     self.url + "/api/v1/updates/channels/stable/manifest.json"])
        try:
            doc = json.loads(out) if code == 0 else {}
        except ValueError:
            doc = {}
        return doc if isinstance(doc, dict) else {}


def _ship_preflight(a, ops) -> dict:
    """只读核对，任何一项不过都不签名、不动更新源和服务器。"""
    repo = Path(a.repo).resolve()
    key = Path(a.key).expanduser()
    check_key(key)
    check_clean(repo)
    version, commit, _ = tag_version(repo, a.tag)
    head = _git(repo, "rev-parse", "HEAD").strip()
    if commit != head:
        raise ReleaseError("标签 %s（%s）不是当前 HEAD（%s）：在发版提交上运行" % (a.tag, commit[:7], head[:7]))
    remote = _git(repo, "ls-remote", "origin", "refs/heads/main").split()
    if not remote:
        raise ReleaseError("读不到 origin/main")
    if remote[0] != head:
        def on_remote():
            return subprocess.run(["git", "-C", str(repo), "merge-base", "--is-ancestor", head, remote[0]],
                                  capture_output=True).returncode == 0
        # 发版之后别人又推过：远端的提交本地还没有，判断不了祖先关系，先 fetch 一次（只更新 origin/main）
        if not on_remote() and subprocess.run(["git", "-C", str(repo), "cat-file", "-e", remote[0] + "^{commit}"],
                                              capture_output=True).returncode != 0:
            subprocess.run(["git", "-C", str(repo), "fetch", "-q", "origin", "main"], capture_output=True)
        if not on_remote():
            raise ReleaseError("发版提交 %s 还没推到 origin/main（远端是 %s）：先推送（标签一起推）" % (head[:7], remote[0][:7]))
    code, out, _ = ops.run(["ssh-add", "-l", "-E", "sha256"])
    agent = {parts[1] for parts in (l.split() for l in out.splitlines()) if len(parts) > 1}
    if key.suffix == ".pub" and _fp(key) not in agent:
        raise ReleaseError("签名钥匙 %s 不在 ssh-agent 里：先 ssh-add 主私钥" % key)
    dkey = Path(a.deploy_key).expanduser()
    try:
        dfp = updsig.fingerprint(updsig.parse_pubkey(dkey.read_text(encoding="utf-8")))
    except (OSError, ValueError) as e:
        raise ReleaseError("读不了部署钥匙的公钥 %s：%s" % (dkey, e))
    if dfp not in agent:
        raise ReleaseError("部署钥匙（%s）不在 ssh-agent 里：先 ssh-add -t 3600 %s" % (dfp, str(dkey)[:-4] if
                                                                                 str(dkey).endswith(".pub") else dkey))
    console = Path(a.console).expanduser().resolve()
    if not (console / "scripts" / "package.sh").is_file():
        raise ReleaseError("%s 不是控制台仓库（没有 scripts/package.sh）" % console)
    env = _env_file(console / "deploy.local.env")
    ip = env.get("ECS_PUBLIC_IP", "")
    if not re.fullmatch(r"[0-9]{1,3}(\.[0-9]{1,3}){3}", ip):
        raise ReleaseError("%s 里读不到 ECS_PUBLIC_IP" % (console / "deploy.local.env"))
    url = (a.url or ("https://" + env["CONSOLE_DOMAIN"] if env.get("CONSOLE_DOMAIN") else "")).rstrip("/")
    if not url.startswith("https://"):
        raise ReleaseError("不知道控制台地址：在 deploy.local.env 里写 CONSOLE_DOMAIN，或者加 --url https://<域名>")
    server_dir = state_home() / "server"
    ledger = _env_file(server_dir / "current.env")
    if not ledger.get("VERSION"):
        raise ReleaseError("没有部署台账 %s：第一次部署按控制台仓库 deploy/README.md 手工做" % (server_dir / "current.env"))
    bridge_want = _bridge_want(repo, commit)
    if a.bridge:
        info = _bridge.bridge_info(Path(a.bridge).expanduser()) or {}
        if bridge_want is None:
            raise ReleaseError("这个 tag 里没有 bridge/ 源码，不能给 --bridge")
        if info.get("commit") != bridge_want:
            raise ReleaseError("--bridge %s 不是从这个 tag 的 bridge/ 源码构建的（它的 BRIDGE.json 记 %s，tag 里是 %s）："
                               "去掉 --bridge 让 ship 自己构建，或者 build_bridge.py --ref %s 重新构建"
                               % (a.bridge, info.get("commit") or "无", bridge_want, a.tag))
    srv = _Server(ops, ip, url)
    cur = srv.status()
    if cur != ledger["VERSION"]:
        raise ReleaseError("服务器上是 %s，台账记的是 %s：有人绕过台账部署过，先核对再发" % (cur, ledger["VERSION"]))
    return {"repo": repo, "key": key, "version": version, "commit": commit, "console": console, "srv": srv,
            "server_dir": server_dir, "ledger": ledger, "current": cur, "bridge_want": bridge_want}


def _ship_bridge_dir(a, s) -> "tuple":
    """签名要用的 bridge 构建目录：(目录或 None, 是否已经就绪)。给了 --bridge 用它（预检核对过）；
    没给就用 $LARKYARD_RELEASE_HOME/bridge-out-<版本>，里面已经是这份源码的构建才算就绪。"""
    if s["bridge_want"] is None:
        return None, True
    if a.bridge:
        return Path(a.bridge).expanduser(), True
    d = state_home() / ("bridge-out-%s" % s["version"])
    return d, (_bridge.bridge_info(d) or {}).get("commit") == s["bridge_want"]


def _signed_stable(out: Path, version: str, commit: str):
    p = out / "signed" / version / "stable.json"
    if not p.is_file():
        return None
    doc = json.loads(p.read_text(encoding="utf-8"))
    if doc.get("commit") != commit:
        raise ReleaseError("%s 是提交 %s 签的，标签现在指向 %s：标签被移动过，先核对" % (p, str(doc.get("commit"))[:7],
                                                                           commit[:7]))
    return doc


def _seq_of(path: Path):
    try:
        return json.loads(path.read_text(encoding="utf-8")).get("seq")
    except (OSError, ValueError):
        return None


def cmd_ship(a) -> list:
    ops = make_ship_ops()
    out, feed = Path(a.out), Path(a.feed).expanduser()

    def say(s):
        print(s, flush=True)

    s = _ship_preflight(a, ops)
    version, srv = s["version"], s["srv"]
    say("预检通过：Larkyard %s（提交 %s），服务器 %s 和台账一致" % (version, s["commit"][:7], s["current"]))
    doc = _signed_stable(out, version, s["commit"])
    feed_seq = _seq_of(feed / "channels" / "stable" / "manifest.json")
    live = srv.live_stable()
    is_live = bool(doc) and (live.get("version"), live.get("seq")) == (version, doc["seq"])

    bdir, bready = _ship_bridge_dir(a, s)
    if a.dry_run:
        if not doc and bdir is not None:
            say("0 bridge：" + ("复用 %s" % bdir if bready else "将从 %s 的 bridge/ 源码构建 bridge 到 %s" % (a.tag, bdir)))
        say("1 签名：" + ("已签过（stable 序号 %d），复用" % doc["seq"] if doc else "将签 canary / early / stable 三份清单"))
        say("2 发布 stable：" + ("已发布" if doc and feed_seq == doc["seq"] else "将发布到 %s" % feed))
        if is_live:
            say("3～5 打包、部署、台账：线上 stable 已经是 %s（序号 %d），已上线，会跳过" % (version, doc["seq"]))
        else:
            say("3 裁剪更新源（最近 %d 个包）并用控制台仓库 package.sh 打包" % a.keep)
            say("4 部署：上传控制台包、sudo larkyard-deploy install")
            say("5 台账：current.env、history.log、备份控制台包")
        say("6 核对：healthz、线上 stable 清单")
        say("（--dry-run：什么都没改）")
        return []

    if doc:
        say("1 签名：已签过（stable 序号 %d），复用" % doc["seq"])
    else:
        if bdir is not None and bready:
            say("0 bridge：复用 %s" % bdir)
        elif bdir is not None:
            info = ops.build_bridge(s["repo"], a.tag, bdir)
            say("0 bridge：已从 %s 的 bridge/ 源码构建（%s）→ %s" % (a.tag, info.get("version"), bdir))
        for line in cmd_release(argparse.Namespace(repo=str(s["repo"]), out=str(out), key=str(s["key"]), tag=a.tag,
                                                   min_from=a.min_from, notes=a.notes,
                                                   bridge=None if bdir is None else str(bdir))):
            say("  " + line)
        doc = _signed_stable(out, version, s["commit"])
        say("1 签名：完成（stable 序号 %d）" % doc["seq"])
    signed = out / "signed" / version / "stable.json"
    if feed_seq == doc["seq"]:
        say("2 发布 stable：已发布")
    else:
        cmd_publish(argparse.Namespace(file=str(signed), to=str(feed), packages=None))
        say("2 发布 stable：完成（%s）" % feed)

    if is_live:
        say("3～5 打包、部署、台账：线上 stable 已经是 %s（序号 %d），已上线，跳过" % (version, doc["seq"]))
    else:
        import tempfile
        with tempfile.TemporaryDirectory(prefix="larkyard-ship-") as tmp:
            kept = trim_feed(feed, Path(tmp) / "feed", a.keep)
            code, pout, perr = ops.run(["bash", str(s["console"] / "scripts" / "package.sh"), "--feed",
                                        str(Path(tmp) / "feed")], cwd=s["console"])
        if code != 0:
            raise ReleaseError("控制台打包失败：%s" % (perr or pout).strip()[-500:])
        rel = pout.strip().splitlines()[0].strip()
        pkg = s["console"] / rel
        m = re.fullmatch(r"larkyard-console-(.+)\.tar\.gz", pkg.name)
        if not m or not pkg.is_file():
            raise ReleaseError("没看懂 package.sh 的输出：%s" % pout.strip()[:300])
        target = m.group(1)
        shaf = Path(str(pkg) + ".sha256")
        if not shaf.is_file() or shaf.read_text(encoding="utf-8").split()[0] != _sha256_file(pkg):
            raise ReleaseError("控制台包 %s 和它的 .sha256 对不上" % pkg)
        say("3 打包：%s（带 %s）" % (pkg.name, "、".join(kept)))
        backup = s["server_dir"] / "packages"
        backup.mkdir(parents=True, exist_ok=True)
        for f in (pkg, shaf):
            if not (backup / f.name).is_file():
                shutil.copy2(str(f), str(backup / f.name))
        if srv.status() != target:
            srv.upload(pkg, shaf)
            srv.install(target)
            say("4 部署：%s 已安装" % target)
        else:
            say("4 部署：服务器已经是 %s" % target)
        ledger = _env_file(s["server_dir"] / "current.env")
        if ledger.get("VERSION") != target:
            now = time.strftime("%Y-%m-%d %H:%M:%S")
            gm = re.search(r"-g([0-9a-f]{7})\.", target)
            release_note = "Larkyard %s（stable 序号 %d）" % (version, doc["seq"])
            env = "VERSION=%s\nCOMMIT=%s\nPREV=%s\nRELEASE=%s\nDEPLOYED_AT=%s\n" % (
                target, gm.group(1) if gm else "", ledger.get("VERSION", ""), release_note, now)
            tmpf = s["server_dir"] / "current.env.tmp"
            tmpf.write_text(env, encoding="utf-8")
            os.replace(str(tmpf), str(s["server_dir"] / "current.env"))
            note = "Larkyard %s 序号 %d%s" % (version, doc["seq"], "；" + a.note if a.note else "")
            with open(str(s["server_dir"] / "history.log"), "a", encoding="utf-8") as f:
                f.write("%s %s -> %s（%s）\n" % (now, ledger.get("VERSION", ""), target, note))
            say("5 台账：已记 %s -> %s" % (ledger.get("VERSION", ""), target))
        ops.sleep(a.settle)

    say("6 核对：服务器 %s" % srv.status())
    for line in srv.journal_errors():
        say("  日志：" + line)
    h = srv.healthz()
    if h != "200":
        raise ReleaseError("部署后 healthz 是 %s（上一版可用 sudo larkyard-deploy 回滚，见控制台仓库 deploy/README.md）" % h)
    live = srv.live_stable()
    if (live.get("version"), live.get("seq")) != (version, doc["seq"]):
        raise ReleaseError("线上 stable 是 %s / 序号 %s，不是刚发的 %s / %d" % (live.get("version"), live.get("seq"),
                                                                   version, doc["seq"]))
    say("✅ 已上线：线上 stable = %s（序号 %d），healthz 200" % (version, doc["seq"]))
    return []


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="release.py", description="Larkyard 发版工具（只在发布者本机运行）")
    p.add_argument("--out", default=None, help="产物目录（默认 $LARKYARD_RELEASE_HOME/out）")
    sub = p.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("release")
    r.add_argument("--tag", required=True)
    r.add_argument("--key", required=True, help="Ed25519 主私钥（或 .pub，私钥在 ssh-agent 里）")
    r.add_argument("--min-from", default="0.0.0", help="最低可升级起点版本")
    r.add_argument("--notes", default="")
    r.add_argument("--repo", default=str(REPO))
    r.add_argument("--bridge", help="scripts/build_bridge.py --ref <tag> 的输出目录（tag 里有 bridge/ 源码时必须给）")
    rb = sub.add_parser("rollback")
    rb.add_argument("--version", required=True)
    rb.add_argument("--channel", required=True)
    rb.add_argument("--key", required=True)
    rb.add_argument("--hours", type=float, default=DEFAULT_HOURS)
    rb.add_argument("--notes", default="")
    pa = sub.add_parser("pause")
    pa.add_argument("--key", required=True)
    pa.add_argument("--weeks", type=int, default=12)
    pa.add_argument("--start", help="第一个窗口的开始时间（UTC，如 2026-12-01T00:00:00Z）；默认今天 0 点（UTC）")
    rk = sub.add_parser("rekey")
    rk.add_argument("--backup-key", required=True)
    rk.add_argument("--new-main", required=True, help="新主公钥（文件或内容）")
    rk.add_argument("--old-main", required=True, help="要被替换的旧主公钥（文件或内容）：客户端只在信任的正是它时才换")
    pu = sub.add_parser("publish")
    pu.add_argument("file")
    pu.add_argument("--to", required=True)
    pu.add_argument("--packages")
    up = sub.add_parser("unpublish-pause")
    up.add_argument("--to", required=True)
    pi = sub.add_parser("publish-installer")
    pi.add_argument("--url", required=True, help="发布地址（https://，员工 curl 的就是 <地址>/install.sh）")
    pi.add_argument("--main", required=True, help="主公钥（.pub 文件或内容）")
    pi.add_argument("--backup", required=True, help="备份公钥（.pub 文件或内容）")
    pi.add_argument("--to", required=True, help="更新源目录（静态文件根）")
    pi.add_argument("--repo", default=str(REPO))
    bu = sub.add_parser("bundle")
    bu.add_argument("--feed", required=True, help="更新源目录（publish / publish-installer 的 --to）")
    bu.add_argument("--out", dest="bundle_out", required=True, help="升级包放到这个目录下")
    bu.add_argument("--channel", default="stable", choices=("stable", "early", "canary"))
    bu.add_argument("--readme", action="append", help="一起放进升级包根目录的说明文件（可多个）")
    sh = sub.add_parser("ship", help="签名 → 发布 stable → 裁剪更新源 → 控制台打包 → 部署 → 台账 → 核对")
    sh.add_argument("--tag", required=True)
    sh.add_argument("--key", required=True, help="Ed25519 主私钥（或 .pub，私钥在 ssh-agent 里）")
    sh.add_argument("--bridge", help="已经构建好的 bridge 目录（不给就从 tag 的 bridge/ 源码自己构建，"
                                     "放在 $LARKYARD_RELEASE_HOME/bridge-out-<版本>）")
    sh.add_argument("--console", required=True, help="控制台仓库（用它的 scripts/package.sh 和 deploy.local.env）")
    sh.add_argument("--deploy-key", default=str(Path.home() / ".ssh" / "larkyard_deploy.pub"),
                    help="部署钥匙的公钥（私钥要临时加载在 ssh-agent 里）")
    sh.add_argument("--feed", default=None, help="更新源目录（默认 $LARKYARD_RELEASE_HOME/feed）")
    sh.add_argument("--keep", type=int, default=3, help="控制台包里带最近几个 Larkyard 包（默认 3，控制台包上限 50MB）")
    sh.add_argument("--url", help="控制台地址（默认 https://<deploy.local.env 的 CONSOLE_DOMAIN>）")
    sh.add_argument("--note", default="", help="写进部署历史的一句说明")
    sh.add_argument("--min-from", default="0.0.0")
    sh.add_argument("--notes", default="")
    sh.add_argument("--settle", type=float, default=20, help=argparse.SUPPRESS)
    sh.add_argument("--dry-run", action="store_true", help="只做预检，打印会执行的步骤")
    sh.add_argument("--repo", default=str(REPO))
    return p


COMMANDS = {"release": cmd_release, "rollback": cmd_rollback, "pause": cmd_pause, "rekey": cmd_rekey,
            "publish": cmd_publish, "unpublish-pause": cmd_unpublish_pause, "publish-installer": cmd_publish_installer,
            "bundle": cmd_bundle, "ship": cmd_ship}


def main(argv=None) -> int:
    a = build_parser().parse_args(argv)
    if a.out is None:
        a.out = str(state_home() / "out")
    if getattr(a, "feed", "unset") is None:
        a.feed = str(state_home() / "feed")
    try:
        lines = COMMANDS[a.cmd](a)
    except (ReleaseError, ValueError, OSError) as e:
        print("release: %s" % e, file=sys.stderr)
        return 1
    if lines:
        print("\n".join(lines))
    return 0


if __name__ == "__main__":
    sys.exit(main())
