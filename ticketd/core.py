from __future__ import annotations

import json
import os
import sqlite3
import stat
import sys
import time
import uuid
from pathlib import Path
from typing import Iterable, List, Optional

from . import config, db, host, states, templates

STATUSES = ("ready", "blocked", "failed", "dropped", "waiting", "progress")


class TicketError(Exception):
    pass


def _next_id(con: sqlite3.Connection) -> str:
    row = con.execute("SELECT MAX(CAST(substr(id,2) AS INTEGER)) AS n FROM tickets").fetchone()
    return "T%04d" % ((row["n"] + 1) if row["n"] is not None else 1)


def touch(con: sqlite3.Connection, ticket_id: str, **fields) -> None:
    """改工单的其他列。改状态一律走 states.move（迁移表、状态事件），这里收到 state 直接报错。"""
    if "state" in fields:
        raise ValueError("改工单状态用 states.move，不要用 touch(state=…)")
    fields["updated_at"] = db.now()
    cols = ", ".join("%s=?" % k for k in fields)
    con.execute("UPDATE tickets SET %s WHERE id=?" % cols, list(fields.values()) + [ticket_id])


def touch_if(con: sqlite3.Connection, ticket_id: str, expected_states: Iterable[str], **fields) -> bool:
    """仅当工单当前状态在 expected_states 里时才更新其他列；返回是否更新成功。改状态用 states.move。"""
    if "state" in fields:
        raise ValueError("改工单状态用 states.move，不要用 touch_if(state=…)")
    expected = list(expected_states)
    fields["updated_at"] = db.now()
    cols = ", ".join("%s=?" % k for k in fields)
    cur = con.execute("UPDATE tickets SET %s WHERE id=? AND state IN (%s)" % (cols, ",".join("?" * len(expected))),
                      list(fields.values()) + [ticket_id] + expected)
    return cur.rowcount == 1


def get(con: sqlite3.Connection, ticket_id: str) -> sqlite3.Row:
    row = con.execute("SELECT * FROM tickets WHERE id=?", (ticket_id,)).fetchone()
    if row is None:
        raise TicketError("没有工单 %s" % ticket_id)
    return row


def grants(con: sqlite3.Connection, ticket_id: str) -> List[str]:
    rows = con.execute("SELECT path FROM grants WHERE ticket_id=? ORDER BY created_at, path", (ticket_id,))
    return [r["path"] for r in rows]


def _norm_grant(path: str) -> str:
    p = Path(path).expanduser()
    if not p.is_absolute():
        raise TicketError("授权目录必须是绝对路径：%s" % path)
    p = p.resolve()
    if not p.is_dir():
        raise TicketError("授权目录不存在：%s" % p)
    for banned in (config.workroot().resolve(), config.home().resolve()):
        n = min(len(p.parts), len(banned.parts))
        if p.parts[:n] == banned.parts[:n]:  # 相等、祖先或后代
            raise TicketError("授权目录不能覆盖工单区或 ticketd 数据目录：%s" % p)
    from . import perms
    for d in perms.protected_dirs():  # 平台路线图 P0-5：写进去会在沙箱外执行的目录
        banned = Path(d)
        n = min(len(p.parts), len(banned.parts))
        if p.parts[:n] == banned.parts[:n]:
            raise TicketError("授权目录不能覆盖 %s：worker 写进去的东西会在沙箱外执行（Claude Code 配置、开机自启服务、"
                              "bridge 和主会话工作区的配置、正在运行的 Larkyard 代码）。请授权具体的项目目录：%s" % (banned, p))
    return str(p)


def net_grants(con: sqlite3.Connection, ticket_id: str) -> dict:
    """文件系统以外的沙箱授权：{"local": bool, "sockets": [路径...]}。"""
    rows = con.execute("SELECT kind, value FROM net_grants WHERE ticket_id=? ORDER BY created_at, value",
                       (ticket_id,)).fetchall()
    return {"local": any(r["kind"] == "local" for r in rows),
            "sockets": [r["value"] for r in rows if r["kind"] == "socket"]}


def _norm_socket(path: str) -> List[str]:
    """unix socket 授权的路径：绝对路径、要存在（socket 文件或放 socket 的目录）。沙箱按解析后的路径匹配，
    所以链接（如 /var/run/docker.sock → ~/.docker/run/docker.sock）连同解析后的路径一起授权。"""
    p = Path(path).expanduser()
    if not p.is_absolute():
        raise TicketError("socket 路径必须是绝对路径：%s" % path)
    if not p.exists():
        raise TicketError("socket 路径不存在：%s" % p)
    out = [str(p)]
    real = os.path.realpath(str(p))
    if real not in out:
        out.append(real)
    return out


def grant_net(con: sqlite3.Connection, ticket_id: str, local: bool = False, socket: Optional[str] = None) -> str:
    """放开本机网络（--local-net）或一个 unix socket（--socket）。只对 Claude 单生效（Codex 的沙箱没有对应开关）。"""
    paths = _norm_socket(socket) if socket else []
    with db.tx(con):
        t = get(con, ticket_id)
        if t["state"] == "stopped":
            raise TicketError("%s 已停止" % ticket_id)
        now = db.now()
        if local:
            con.execute("INSERT OR IGNORE INTO net_grants VALUES(?,?,?,?)", (ticket_id, "local", "", now))
            what = "本机网络（可以连本机端口、在本机监听端口）"
        else:
            for p in paths:
                con.execute("INSERT OR IGNORE INTO net_grants VALUES(?,?,?,?)", (ticket_id, "socket", p, now))
            what = "unix socket：%s" % paths[0]
        add_input(con, ticket_id, "grant", "用户已授权%s。" % what)
        touch(con, ticket_id, auto_halted=0)
    return what


# 改归属带来的输入：新项目的摘要 / 移出项目的通知、改归属失败的说明。
# 它们只在 worker 本轮是「报了 progress 等下一轮」时才单独触发一轮（scheduler._launch），已做完的单留给下一次追问
PROJECT_INPUT_KINDS = ("project_brief", "project_set_failed")


def add_input(con: sqlite3.Connection, ticket_id: str, kind: str, text: str,
              source_message_id: Optional[str] = None) -> None:
    con.execute("INSERT INTO inputs(ticket_id, kind, text, source_message_id, created_at) VALUES(?,?,?,?,?)",
                (ticket_id, kind, text, source_message_id, db.now()))


def create_ticket(con: sqlite3.Connection, *, chat_id: str, message_id: str, title: str, slug: str,
                  request_text: str, ack_text: str, note: Optional[str] = None,
                  grant_paths: Iterable[str] = (), sender: Optional[str] = None,
                  executor: Optional[str] = None, cat: Optional[str] = None,
                  project: Optional[str] = None) -> str:
    if sender is not None:
        if not config.owner():
            raise TicketError("没有配置主用户：在 %s 里写 TICKETD_OWNER=<你的 open_id>" % config.config_file())
        if sender != config.owner():
            raise TicketError("v1 只为主用户派单")
    if note and len(note) > 30:
        raise TicketError("派单备注超过 30 字")
    if not slug or "/" in slug or slug.startswith("."):
        raise TicketError("短名不合法：%r" % slug)
    if not request_text.strip():
        raise TicketError("用户原话为空")
    executor = executor or config.executor()
    if executor not in ("claude", "codex"):  # 与 executors.NAMES 一致；core 不 import executors，保持轻量
        raise TicketError("未知执行器：%r（可选 claude / codex）" % executor)
    paths = [_norm_grant(p) for p in grant_paths]
    from . import usage
    # 大类：主会话给的认不出就按本机关键词判断（只存代号，用量统计用；不影响派单本身）
    cat = usage.norm_cat(cat) or usage.classify(title, request_text)
    with db.tx(con):
        if con.execute("SELECT 1 FROM bindings WHERE message_id=?", (message_id,)).fetchone():
            raise TicketError("消息 %s 已绑定工单" % message_id)
        tid = _next_id(con)
        workdir = str((config.workroot() / ("%s-%s" % (tid, slug))).resolve())
        t = db.now()
        con.execute(
            "INSERT INTO tickets(id, slug, title, chat_id, origin_message_id, request_text, router_note,"
            " ack_text, workdir, session_id, state, card_wanted, created_at, updated_at, executor, cat, project)"
            " VALUES(?,?,?,?,?,?,?,?,?,?,?,1,?,?,?,?,?)",
            (tid, slug, title, chat_id, message_id, request_text, note, ack_text, workdir,
             str(uuid.uuid4()), states.INITIAL, t, t, executor, cat, project or None))
        for p in paths:
            con.execute("INSERT INTO grants VALUES(?,?,?)", (tid, p, t))
        con.execute("INSERT INTO bindings VALUES(?,?)", (message_id, tid))
        add_input(con, tid, "assignment", request_text, message_id)
    return tid


def lookup(con: sqlite3.Connection, message_id: str) -> Optional[str]:
    row = con.execute("SELECT ticket_id FROM bindings WHERE message_id=?", (message_id,)).fetchone()
    # 系统消息（告警、授权卡、总览卡、报到卡）发出后也会记一条绑定，但它们不属于任何工单：引用它们不算追问某张单
    return row["ticket_id"] if row and row["ticket_id"] != "_ticketd" else None


def send_followup(con: sqlite3.Connection, ticket_id: str, message_id: str, text: str) -> None:
    with db.tx(con):
        t = get(con, ticket_id)
        if t["state"] == "stopped":
            raise TicketError("%s 已停止；要接着做先恢复（ticket release %s），或者开新单" % (ticket_id, ticket_id))
        bound = lookup(con, message_id)
        if bound is not None and bound != ticket_id:
            raise TicketError("消息 %s 已绑定到 %s" % (message_id, bound))
        if con.execute("SELECT 1 FROM inputs WHERE ticket_id=? AND kind='followup' AND source_message_id=?",
                       (ticket_id, message_id)).fetchone():
            return
        con.execute("INSERT OR IGNORE INTO bindings VALUES(?,?)", (message_id, ticket_id))
        add_input(con, ticket_id, "followup", text, message_id)
        # 用户说话了：马上投递（不等故障重试的时间点），故障等待重新起算，再失败会重新告诉用户
        touch(con, ticket_id, retries=0, retry_at=0, outage_since=None, auto_halted=0)


def _reply_target(con: sqlite3.Connection, ticket_id: str) -> str:
    row = con.execute(
        "SELECT source_message_id FROM inputs WHERE ticket_id=? AND kind IN ('assignment','followup')"
        " AND status='delivered' AND source_message_id IS NOT NULL ORDER BY id DESC LIMIT 1",
        (ticket_id,)).fetchone()
    if row:
        return row["source_message_id"]
    return get(con, ticket_id)["origin_message_id"]


def check_media_artifacts(workdir: str, artifacts: Iterable[str]) -> None:
    """worker 交终态汇报时检查图片/视频产物：结果卡只显示工单目录内的媒体（发件箱的安全规则，§5.3），
    目录外或不存在的当场报错，让 worker 复制进来再报（原来静默丢图，T0005 选图卡里一张图都没有）。
    这里只是提前告诉 worker，安全检查仍以发件箱为准。"""
    root = os.path.realpath(workdir)
    bad = []
    for a in artifacts:
        if templates._URL.match(a) or not a.lower().endswith(templates.IMAGE_EXTS + templates.VIDEO_EXTS):
            continue
        real = os.path.realpath(os.path.join(workdir, a))  # 绝对路径时 join 返回 a 本身
        if not real.startswith(root + os.sep):
            bad.append("%s（不在工单目录内）" % a)
        elif not os.path.isfile(real):
            bad.append("%s（文件不存在）" % a)
    if bad:
        raise TicketError("这些图片/视频不会显示在结果卡里：%s。请先复制到工单目录（如 cp <文件> %s/），"
                          "再用工单目录里的路径重新执行这条 ticket report" % ("；".join(bad), workdir))


AUTH_ERR_MAX = 2000


def _validate_report(status: str, summary: str, run: Optional[dict] = None,
                     auth_error: Optional[str] = None) -> None:
    if status not in STATUSES:
        raise TicketError("未知状态：%s" % status)
    if not summary.strip():
        raise TicketError("summary 不能为空")
    if run is not None and status != "blocked":
        raise TicketError("--run 只能和 --status blocked 一起用（要等用户批准）")
    if auth_error is not None:
        if status != "blocked":
            raise TicketError("--need-user-auth 只能和 --status blocked 一起用")
        if not auth_error.strip():
            raise TicketError("--need-user-auth 的报错原文是空的")
        if len(auth_error) > AUTH_ERR_MAX:
            raise TicketError("--need-user-auth 的报错原文超过 %d 字，只贴 lark-cli 那段报错" % AUTH_ERR_MAX)


RUN_MAX_BYTES = 8 * 1024
RUN_DEFAULT_ASK = "要我在沙箱外执行这段脚本吗？同意就回复「执行」；不同意或要改，直接说怎么改"


def read_run_script(workdir: str, path: str) -> dict:
    """worker 申请沙箱外执行时读脚本（在 worker 沙箱里由 ticket report 调用）：必须是工单目录里的普通文件、
    ≤8KB、UTF-8 文本。返回 {"path": 相对工单目录的路径, "script": 内容}，汇报时连内容一起存下来。"""
    root = os.path.realpath(workdir)
    real = os.path.realpath(os.path.join(workdir, path))
    if not real.startswith(root + os.sep):
        raise TicketError("--run 的脚本要放在工单目录里：%s" % path)
    if not os.path.isfile(real):
        raise TicketError("--run 的脚本不存在：%s" % path)
    if os.path.getsize(real) > RUN_MAX_BYTES:
        raise TicketError("--run 的脚本超过 %dKB，拆小一点，只放必须在沙箱外做的步骤" % (RUN_MAX_BYTES // 1024))
    try:
        script = Path(real).read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as e:
        raise TicketError("--run 的脚本读不了（要是 UTF-8 文本）：%s" % e)
    if not script.strip():
        raise TicketError("--run 的脚本是空的")
    return {"path": os.path.relpath(real, root), "script": script}


def write_spool(spool_dir: str, status: str, summary: str, artifacts: Iterable[str] = (),
                ask: Optional[str] = None, run: Optional[dict] = None,
                auth_error: Optional[str] = None) -> Path:
    _validate_report(status, summary, run, auth_error)
    d = Path(spool_dir)
    d.mkdir(parents=True, exist_ok=True)
    name = "%020d-%d.json" % (time.time_ns(), os.getpid())
    tmp = d / (".tmp-" + name)
    tmp.write_text(json.dumps({"status": status, "summary": summary, "artifacts": list(artifacts),
                               "ask": ask, "run": run, "auth_error": auth_error}, ensure_ascii=False),
                   encoding="utf-8")
    final = d / name
    os.replace(str(tmp), str(final))
    return final


def write_spool_project(spool_dir: str, name: str) -> Path:
    """worker 沙箱里申请改归属：只写一个 kind=project_set 的待收件文件，由 ticketd 收件时执行。"""
    if name != "none":
        from . import projects
        projects._check_name(name)
    d = Path(spool_dir)
    d.mkdir(parents=True, exist_ok=True)
    fname = "%020d-%d.json" % (time.time_ns(), os.getpid())
    tmp = d / (".tmp-" + fname)
    tmp.write_text(json.dumps({"kind": "project_set", "project": name}, ensure_ascii=False), encoding="utf-8")
    final = d / fname
    os.replace(str(tmp), str(final))
    return final


SPOOL_MAX_BYTES = 64 * 1024
SPOOL_MAX_FILES = 10
_STR_MAX = 2000


def _check_spool_schema(d) -> None:
    if not isinstance(d, dict):
        raise TypeError("not a dict")
    if d.get("kind") == "project_set":
        from . import projects
        name = d.get("project")
        if (not isinstance(name, str) or len(name) > 40
                or not (name == "none" or projects.NAME_RE.fullmatch(name))):
            raise TypeError("bad project")
        return
    status, summary, ask, arts = d.get("status"), d.get("summary"), d.get("ask"), d.get("artifacts")
    if not isinstance(status, str) or not isinstance(summary, str) or len(summary) > _STR_MAX:
        raise TypeError("bad status/summary")
    if ask is not None and (not isinstance(ask, str) or len(ask) > _STR_MAX):
        raise TypeError("bad ask")
    if arts is not None:
        if (not isinstance(arts, list) or len(arts) > 20
                or any(not isinstance(a, str) or len(a) > 1000 for a in arts)):
            raise TypeError("bad artifacts")
    run = d.get("run")
    if run is not None:
        if (not isinstance(run, dict) or not isinstance(run.get("path"), str) or len(run["path"]) > 1000
                or not isinstance(run.get("script"), str) or not run["script"].strip()
                or len(run["script"].encode("utf-8")) > RUN_MAX_BYTES):
            raise TypeError("bad run")
    auth = d.get("auth_error")
    if auth is not None and (not isinstance(auth, str) or len(auth) > AUTH_ERR_MAX):
        raise TypeError("bad auth_error")


def _read_spool_file(dfd: int, name: str) -> dict:
    fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=dfd)
    with os.fdopen(fd, "rb") as fh:
        st = os.fstat(fh.fileno())
        if not stat.S_ISREG(st.st_mode) or st.st_size > SPOOL_MAX_BYTES:
            raise ValueError("not a small regular file")
        raw = fh.read(SPOOL_MAX_BYTES + 1)
    if len(raw) > SPOOL_MAX_BYTES:
        raise ValueError("too large")
    return json.loads(raw.decode("utf-8"))


# 两次用户消息之间，worker 自己最多申请几次改归属：每次申请（改成、没改成、改到原项目）都会起一轮付费的交接轮，
# A↔B 来回改没有上限就会一直烧钱。用户追问后重新计数；用户自己（主会话）改归属不算
WORKER_REASSIGN_MAX = 2
_WORKER_SET_KINDS = ("project_set", "project_set_same", "project_set_failed")


def _worker_set_count(con: sqlite3.Connection, ticket_id: str) -> int:
    since = con.execute("SELECT COALESCE(MAX(created_at), 0) FROM inputs WHERE ticket_id=? AND kind='followup'",
                        (ticket_id,)).fetchone()[0]
    return con.execute("SELECT COUNT(*) FROM events WHERE ticket_id=? AND code='worker' AND kind IN (?,?,?)"
                       " AND created_at>=?", (ticket_id,) + _WORKER_SET_KINDS + (since,)).fetchone()[0]


def _worker_project_set(con: sqlite3.Connection, ticket_id: str, project: str) -> bool:
    """收件：worker 申请改归属（project 为 "none" = 移出项目）。返回 False = 没改成（文件标 .bad）。
    worker 申请完会报 progress 结束本轮（prompts/worker.md），所以每条路径都要给下一轮留一条输入，
    否则 scheduler 找不到交接的输入，把这一轮判成「未交汇报就退出」。每次申请恰好记一条 code=worker 的事件（计数用）。"""
    from . import metrics, projects
    target = None if project == "none" else project
    before = get(con, ticket_id)["project"] or None
    n = _worker_set_count(con, ticket_id)
    try:
        if n >= WORKER_REASSIGN_MAX:
            raise TicketError("你在用户上次说话之后已经申请过 %d 次改归属" % n)
        projects.reassign(con, ticket_id, target, by_worker=True)
    except (TicketError, OSError, sqlite3.Error) as e:
        metrics.record(con, ticket_id, "project_set_failed", str(e), code="worker")
        try:  # 下一轮告诉 worker 没改成，不然它以为已经换了项目
            with db.tx(con):
                add_input(con, ticket_id, "project_set_failed",
                          "改归属到「%s」没改成：%s。本单还按原来的归属（%s）处理；项目不存在时请用户先建项目或确认项目名，"
                          "归属拿不准就在汇报里问用户，不要再申请改归属。"
                          % (project, e, "项目「%s」" % before if before else "不属于任何项目"))
        except sqlite3.Error:
            pass
        return False
    if target == before:
        if _worker_set_count(con, ticket_id) == n:  # reassign 补写档案时自己记了 project_set，不重复计数
            metrics.record(con, ticket_id, "project_set_same", project, code="worker")
        try:
            with db.tx(con):
                add_input(con, ticket_id, "project_brief",
                          "本单本来就在项目「%s」里，不用改归属：按下面的档案摘要接着做。" % target if target else
                          "本单本来就不属于任何项目，不用改归属：接着做，不用写项目档案的三个小节。")
        except sqlite3.Error:
            pass  # 没排上通知：这一轮会被判「未交汇报就退出」（和修复前一样），不能让异常冲断同批收件
    return True


def _ingest_spool_windows(con: sqlite3.Connection, ticket_id: str, spool_dir: str, limit: int) -> int:
    """Windows 版 ingest_spool（spec §3.2）：没有 dir_fd，按路径操作。每次改名 / 读之前都确认汇报目录本身不是
    联接点、真实路径没变；读文件经 safefs 按句柄的真实路径核对在汇报目录之内。残余窗口：两次核对之间把目录换成
    联接点，能让一次改名落到别的目录里名为 *.json 的文件上（只会改成 .claimed-* / *.bad，不读不发）。"""
    from . import safefs
    spool_dir = os.path.abspath(spool_dir)
    if not os.path.isdir(spool_dir) or safefs._is_reparse(spool_dir):
        return 0
    real = os.path.normcase(os.path.realpath(spool_dir))

    def same() -> bool:
        return not safefs._is_reparse(spool_dir) and os.path.normcase(os.path.realpath(spool_dir)) == real

    def at(name: str) -> str:
        return os.path.join(spool_dir, name)

    def mark_bad(name: str, src: Optional[str] = None) -> None:
        if same():
            try:
                os.rename(at(src or name), at(name + ".bad"))
            except OSError:
                pass

    n = 0
    try:
        names = sorted(x for x in os.listdir(spool_dir) if x.endswith(".json") and not x.startswith("."))
    except OSError:
        return 0
    for name in names:
        if n >= limit:
            mark_bad(name)
            continue
        claimed = ".claimed-" + name
        if not same():
            return n
        try:
            os.rename(at(name), at(claimed))
        except OSError:
            continue
        try:
            fd = safefs.open_read_under(spool_dir, claimed)
            if fd is None:
                raise OSError("认领后不见了")
            with os.fdopen(fd, "rb") as fh:
                st = os.fstat(fh.fileno())
                if st.st_size > SPOOL_MAX_BYTES:
                    raise ValueError("too large")
                raw = fh.read(SPOOL_MAX_BYTES + 1)
            if len(raw) > SPOOL_MAX_BYTES:
                raise ValueError("too large")
            data = json.loads(raw.decode("utf-8"))
            _check_spool_schema(data)
            if data.get("kind") == "project_set":
                if not _worker_project_set(con, ticket_id, data["project"]):
                    mark_bad(name, claimed)
                    continue
            else:
                add_report(con, ticket_id, data["status"], data["summary"],
                           data.get("artifacts") or [], data.get("ask"), run=data.get("run"))
        except (OSError, ValueError, KeyError, TypeError, TicketError):
            mark_bad(name, claimed)
            continue
        if same():
            try:
                os.unlink(at(claimed))
            except OSError:
                pass
        n += 1
    return n


def ingest_spool(con: sqlite3.Connection, ticket_id: str, spool_dir: str, limit: int = SPOOL_MAX_FILES) -> int:
    # spool 目录由 worker 控制：一律当作敌对输入（不跟随符号链接、不读大文件、不按路径字符串改名/删除）。
    # 运行中每个 tick 都会调用：先把文件改名为点文件「认领」再入库；收完删掉，删不掉改名 .done-* 也不会被重复收件；
    # 库忙或整库出错时改回原名下一轮再收，汇报本身写不进的（约束冲突）标 .bad（平台路线图 P0-6）。
    if host.is_windows():
        return _ingest_spool_windows(con, ticket_id, spool_dir, limit)
    try:
        dfd = os.open(str(spool_dir), os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    except OSError:
        return 0
    n = 0
    try:
        def mark_bad(name: str, src: Optional[str] = None) -> None:
            try:
                os.rename(src or name, name + ".bad", src_dir_fd=dfd, dst_dir_fd=dfd)
            except OSError:
                pass

        # 认领了却没收完的（守护进程在中间被杀，或者改回原名失败）：改回原名重收。只有守护进程的调度线程调这里，
        # 所以此刻存在的 .claimed-* 都是孤儿（平台路线图 P0-6）
        present = set(os.listdir(dfd))
        for x in sorted(present):
            if x.startswith(".claimed-") and x.endswith(".json"):
                orig = x[len(".claimed-"):]
                if not orig.startswith(".") and orig not in present:
                    try:
                        os.rename(x, orig, src_dir_fd=dfd, dst_dir_fd=dfd)
                    except OSError:
                        pass
        names = sorted(x for x in os.listdir(dfd) if x.endswith(".json") and not x.startswith("."))
        for name in names:
            if n >= limit:
                mark_bad(name)
                continue
            claimed = ".claimed-" + name
            try:
                os.rename(name, claimed, src_dir_fd=dfd, dst_dir_fd=dfd)
            except OSError:
                continue
            try:
                data = _read_spool_file(dfd, claimed)
                _check_spool_schema(data)
                if data.get("kind") == "project_set":
                    if not _worker_project_set(con, ticket_id, data["project"]):
                        mark_bad(name, claimed)
                        continue
                    _drop_claimed(dfd, claimed, name)
                    n += 1
                    continue
                add_report(con, ticket_id, data["status"], data["summary"],
                           data.get("artifacts") or [], data.get("ask"), run=data.get("run"),
                           auth_error=data.get("auth_error"))
            except (OSError, ValueError, KeyError, TypeError, TicketError):
                mark_bad(name, claimed)
                continue
            except (sqlite3.IntegrityError, sqlite3.DataError) as e:
                # 和这份汇报的内容有关的错（约束冲突、数据不合法）：重收也不会好，留着会挡住这张单后面所有汇报（含结果）。
                # 写库在事务里已回滚；标 .bad 留证据，接着收后面的（平台路线图 P0-6）
                _spool_alert(ticket_id, name, "汇报写库失败，已标 .bad：%s" % e)
                mark_bad(name, claimed)
                continue
            except sqlite3.Error as e:
                # 库忙（SQLITE_BUSY / LOCKED），或者和这份汇报无关、换下一份也一样的库错误（磁盘满、I/O 错误、只读、
                # 缺表、库损坏）：写库在一个事务里，已经回滚。改回原名留到下一轮；后面的也先不收，免得越过它
                # （顺序有意义），也免得把这一轮的汇报一份份标坏。库忙是常态不记；其余记 alerts.log
                if not db.is_busy(e):
                    _spool_alert(ticket_id, name, "汇报写库失败，留到下一轮再收：%s" % e)
                try:
                    os.rename(claimed, name, src_dir_fd=dfd, dst_dir_fd=dfd)
                except OSError:
                    pass  # 下一次收件按孤儿找回
                break
            except Exception:  # noqa: BLE001  意料之外的错：标 .bad 留证据，不让一份汇报挡住整个调度
                mark_bad(name, claimed)
                continue
            _drop_claimed(dfd, claimed, name)
            n += 1
    finally:
        os.close(dfd)
    return n


_spool_alerted: set = set()


def _spool_alert(ticket_id: str, name: str, message: str) -> None:
    """收汇报写库出错，记 alerts.log。同一份汇报同一种错一个进程只记一次：留到下一轮的会每个 tick 再碰一次。
    不写库（库正出错），永不抛异常。"""
    key = (ticket_id, name, message.split("：", 1)[-1][:200])
    if key in _spool_alerted:
        return
    _spool_alerted.add(key)
    try:
        from . import outbox
        outbox.alert("%s 收汇报 %s：%s" % (ticket_id, name, message))
    except Exception:  # noqa: BLE001
        pass


def _drop_claimed(dfd: int, claimed: str, name: str) -> None:
    """收完了：删掉。删不掉就改名成 .done-*，和孤儿 .claimed-* 分开，下一次收件不会再收一遍。
    认领那一步已经在这个目录里改过名，这一步一般也能成功。"""
    try:
        os.unlink(claimed, dir_fd=dfd)
    except OSError:
        try:
            os.rename(claimed, ".done-" + name, src_dir_fd=dfd, dst_dir_fd=dfd)
        except OSError:
            pass


def _prior_run(con: sqlite3.Connection, ticket_id: str, run_id: int, run: dict) -> Optional[dict]:
    """和之前批准过的脚本比对。本单自己批过内容逐字节相同的，返回 kind=auto：调用方直接标成已批准，不再问用户
    （同一张单里同一段脚本反复批是用户抱怨最多的一类，T0091 一张单为同一个截图脚本批了 4 次）。
    别的单批过相同内容的仍只做提示（kind=same）：别的单批的是别的事，不替这张单做主。
    本单批过同名脚本但内容变了的，提示看完再批（kind=changed）。"""
    own = con.execute("SELECT id, approved_at FROM runs WHERE ticket_id=? AND script=? AND approved_at IS NOT NULL"
                      " AND id<>? ORDER BY approved_at DESC, id DESC LIMIT 1",
                      (ticket_id, run["script"], run_id)).fetchone()
    if own:
        return {"kind": "auto", "id": own["id"], "ticket_id": ticket_id, "approved_at": own["approved_at"]}
    same = con.execute("SELECT id, ticket_id, approved_at FROM runs WHERE script=? AND approved_at IS NOT NULL"
                       " AND id<>? ORDER BY approved_at DESC, id DESC LIMIT 1", (run["script"], run_id)).fetchone()
    if same:
        return {"kind": "same", "id": same["id"], "ticket_id": same["ticket_id"], "approved_at": same["approved_at"]}
    old = con.execute("SELECT id FROM runs WHERE ticket_id=? AND path=? AND approved_at IS NOT NULL AND id<>?"
                      " ORDER BY approved_at DESC, id DESC LIMIT 1", (ticket_id, run["path"], run_id)).fetchone()
    return {"kind": "changed", "id": old["id"]} if old else None


def add_report(con: sqlite3.Connection, ticket_id: str, status: str, summary: str,
               artifacts: Iterable[str] = (), ask: Optional[str] = None, run: Optional[dict] = None,
               auth_error: Optional[str] = None) -> None:
    _validate_report(status, summary, run, auth_error)
    arts = list(artifacts)
    if run is not None and not ask:
        ask = RUN_DEFAULT_ASK
    if auth_error is not None:
        # worker 缺飞书用户授权（T0143）：记成没授权、要求马上发链接、把这张单记进等授权的列表。
        # 不是授权类报错时按普通 blocked 处理（ask 保持 worker 自己写的）
        from . import userauth
        if userauth.mark_worker_blocked(con, ticket_id, auth_error):
            ask = userauth.worker_blocked_reason(auth_error)
    _add_report(con, ticket_id, status, summary, arts, ask, run)
    if status in ("ready", "failed", "dropped"):
        from . import projects  # 事务已结束；projects 在模块顶部导入 core，这里只能延迟导入
        try:
            projects.on_final_report(con, ticket_id, status)
        except Exception:  # noqa: BLE001  汇报已经落库：档案合并是附带的，这里抛出去收件会把同一份汇报再收一遍
            pass


def _add_report(con, ticket_id, status, summary, arts, ask, run) -> None:
    with db.tx(con):
        t = get(con, ticket_id)
        now = db.now()
        rid = con.execute("INSERT INTO reports(ticket_id, status, summary, artifacts_json, ask, created_at)"
                          " VALUES(?,?,?,?,?,?)",
                          (ticket_id, status, summary, json.dumps(arts, ensure_ascii=False), ask, now)).lastrowid
        if status != "progress":
            # 新的终态汇报取代之前还没批准的申请：用户只能批准最新这一份
            con.execute("UPDATE runs SET status='superseded' WHERE ticket_id=? AND status='pending'", (ticket_id,))
        if run is not None:
            run_id = con.execute("INSERT INTO runs(ticket_id, report_id, path, script, created_at) VALUES(?,?,?,?,?)",
                                 (ticket_id, rid, run["path"], run["script"], now)).lastrowid
            prior = _prior_run(con, ticket_id, run_id, run)
            # 本单之前批准过内容逐字节相同的脚本：直接执行，不再问一次。内容变了、或只是别的单批过的，仍待批准。
            # 工单不在 idle / failed（还在跑、暂停着）时不自动批：和 ticket approve 的状态检查一致，留着等用户。
            if prior and prior["kind"] == "auto" and t["state"] in ("idle", "failed"):
                con.execute("UPDATE runs SET status='approved', approved_at=? WHERE id=?", (now, run_id))
                con.execute("INSERT INTO events(ticket_id, kind, detail, created_at) VALUES(?,?,?,?)",
                            (ticket_id, "run_approved", "R%d 与本单 R%d 内容一致，自动批准" % (run_id, prior["id"]), now))
                touch(con, ticket_id, retry_at=0, auto_halted=0)
            run = dict(run, id=run_id, timeout=config.run_timeout(), prior=prior)
            con.execute("INSERT INTO events(ticket_id, kind, detail, created_at) VALUES(?,?,?,?)",
                        (ticket_id, "run_requested", "R%d %s" % (run_id, run["path"]), now))
        msg = templates.report_message(ticket_id, status, summary, arts, ask, run)
        if not msg:
            return
        card = None
        if status != "progress":  # 终态汇报发结果卡片；文字留作卡片发不出去时的兜底
            started = t["started_at"]
            card = templates.result_card(
                ticket_id, t["title"], t["workdir"], status, summary, arts, ask,
                phases(con, ticket_id, started or now), now - started if started else None, run=run)
            hint = _cost_hint(con, t)
            if hint and status != "dropped":
                card["body"]["elements"].insert(len(card["body"]["elements"]) - 1, templates.note(hint))
                msg += "\n" + hint
            from . import console
            templates.with_badge(card, console.badge(con, now))
        # 视频产物在发件箱发卡时处理：传云空间成功就放进卡片里，失败才另排一条视频消息（outbox.resolve_card_videos）
        enqueue_message(con, ticket_id, msg, card=card, report_id=rid)


def enqueue_message(con: sqlite3.Connection, ticket_id: str, text: str, card: Optional[dict] = None,
                    report_id: Optional[int] = None, reply_to: Optional[str] = None) -> None:
    """推一条新消息给用户，由发件箱发送。默认回复最近一条投递过的用户消息；reply_to 指定回复哪条（做完提醒回复状态卡）。"""
    con.execute("INSERT INTO outbox(ticket_id, reply_to, text, card_json, report_id, created_at)"
                " VALUES(?,?,?,?,?,?)",
                (ticket_id, reply_to or _reply_target(con, ticket_id), text,
                 json.dumps(card, ensure_ascii=False) if card else None, report_id, db.now()))


def phases(con: sqlite3.Connection, ticket_id: str, since: float) -> List[str]:
    """本轮 worker 自报过的阶段（按时间，去掉连续重复）。"""
    out: List[str] = []
    for r in con.execute("SELECT summary FROM reports WHERE ticket_id=? AND status='progress' AND created_at>=?"
                         " ORDER BY id", (ticket_id, since)):
        s = " ".join(r["summary"].split())
        if s and (not out or out[-1] != s):
            out.append(s)
    return out


def last_report(con: sqlite3.Connection, ticket_id: str) -> Optional[sqlite3.Row]:
    return con.execute("SELECT * FROM reports WHERE ticket_id=? ORDER BY id DESC LIMIT 1",
                       (ticket_id,)).fetchone()


def last_final_report(con: sqlite3.Connection, ticket_id: str, since: float = 0) -> Optional[sqlite3.Row]:
    """最近一条终态汇报（不含 progress）；since 用来只看本轮。"""
    return con.execute("SELECT * FROM reports WHERE ticket_id=? AND status<>'progress' AND created_at>=?"
                       " ORDER BY id DESC LIMIT 1", (ticket_id, since)).fetchone()


def last_progress(con: sqlite3.Connection, ticket_id: str, since: float = 0) -> Optional[sqlite3.Row]:
    return con.execute("SELECT * FROM reports WHERE ticket_id=? AND status='progress' AND created_at>=?"
                       " ORDER BY id DESC LIMIT 1", (ticket_id, since)).fetchone()


def stop(con: sqlite3.Connection, ticket_id: str) -> None:
    with db.tx(con):
        if get(con, ticket_id)["state"] == "stopped":
            raise TicketError("%s 已经停止" % ticket_id)
        states.move(con, ticket_id, "user_stop")


def hold(con: sqlite3.Connection, ticket_id: str) -> None:
    with db.tx(con):
        st = get(con, ticket_id)["state"]
        if st in ("stopped", "held"):
            raise TicketError("%s 当前状态为 %s，不能暂停" % (ticket_id, st))
        states.move(con, ticket_id, "user_hold")


RESUME_TEXT = ("用户恢复了这张已停止的工单。上一轮是被用户停掉的，进程已经结束，后台进程也被清理了。"
               "先检查工单目录、结果.md 和已有产物，确认停下时做到哪一步、有没有做了一半的外部动作，再接着做。")
FRESH_TEXT = ("这一轮换了新会话：上一个会话无法继续（例如模型接口反复报同一个错误）。你看不到之前的对话，"
              "先读工单目录里的 结果.md、过程.log 和已有产物，弄清做到哪一步，再接着做；不要重复已经完成的外部动作。")


def release(con: sqlite3.Connection, ticket_id: str) -> str:
    """放开暂停；已停止的单也可以用它恢复（同一个会话接着做，issue #18）。返回原来的状态。"""
    with db.tx(con):
        st = get(con, ticket_id)["state"]
        if st not in ("held", "stopped"):
            raise TicketError("%s 不在暂停中，也没有停止" % ticket_id)
        states.move(con, ticket_id, "user_release", retries=0, retry_at=0, outage_since=None, auto_halted=0)
        add_input(con, ticket_id, "release", "用户已放开暂停，可以继续。" if st == "held" else RESUME_TEXT)
    return st


def restart(con: sqlite3.Connection, ticket_id: str) -> None:
    """换新会话从头续做（issue #14：会话被不可恢复的错误毒化后，只能另开新单、丢掉工单目录）。
    工单号、目录、授权都不变；新会话首轮带上原话（任务卡）和历次追问。"""
    with db.tx(con):
        t = get(con, ticket_id)
        if t["state"] in ("running", "queued"):
            raise TicketError("%s 正在运行或排队，先停止或暂停再换会话" % ticket_id)
        text = _fresh_text(con, ticket_id, FRESH_TEXT, delivered_only=False)
        # 之前没投递的输入已经包含在上面的追问里，标掉，免得新会话里重复
        con.execute("UPDATE inputs SET status='delivered' WHERE ticket_id=? AND status='pending'", (ticket_id,))
        states.move(con, ticket_id, "user_restart", session_id=str(uuid.uuid4()), session_started=0,
                    retries=0, retry_at=0, outage_since=None, session_cost=0, auto_halted=0)
        add_input(con, ticket_id, "fresh", text)


def _fresh_text(con: sqlite3.Connection, ticket_id: str, head: str, delivered_only: bool) -> str:
    """换会话时给新会话的说明，附上历次追问（最多最近 10 条）。delivered_only：还没投递的追问会原样投递，不重复列。"""
    asks = con.execute("SELECT text FROM inputs WHERE ticket_id=? AND kind='followup'%s ORDER BY id"
                       % (" AND status<>'pending'" if delivered_only else ""), (ticket_id,)).fetchall()
    text = head
    if asks:
        shown = asks[-10:]
        text += "\n\n用户在之前会话里的追问（按时间顺序%s）：\n" % (
            "，只列最近 10 条" if len(asks) > 10 else "")
        text += "\n".join("%d. %s" % (i + 1, templates.short(a["text"], 500)) for i, a in enumerate(shown))
    return text


LOST_TEXT = ("这一轮换了新会话：ticketd 记下的会话在 Claude Code 里找不到了（No conversation found），已自动换新会话。"
             "你看不到之前的对话，先读工单目录里的 结果.md、过程.log 和已有产物，弄清做到哪一步，再接着做；"
             "不要重复已经完成的外部动作（沙箱外执行跑没跑过，看工单目录里的 沙箱外执行-R*.log）。"
             "用户追问里如果有「执行」「批准」，多半是想批准你之前的沙箱外执行申请，但那时已经没有待批准的申请，"
             "才转成了追问：核对脚本和现状后重新用 --run 申请。")
# 用户发起的输入（派单、追问、放开、授权、换会话、沙箱外执行结果）。ticketd 自己补的通知（重试、恢复、漏看后台任务、
# 会话丢失后换会话）不算：它们不代表新情况。auth_ok 是用户点完授权链接带来的，算用户发起（T0143）
USER_INPUT_KINDS = ("assignment", "followup", "release", "fresh", "run_result", "grant", "auth_ok")


def discard_spool(spool_dir: str) -> int:
    """被停掉的进程留在 .reports/ 里、没收的汇报改名作废（*.json → *.json.bad），免得下一轮当成自己的汇报收进来。
    目录由 worker 控制：不跟随链接，只按目录 fd 改名。"""
    try:
        dfd = os.open(str(spool_dir), os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    except OSError:
        return 0
    n = 0
    try:
        for name in os.listdir(dfd):
            if name.endswith(".json") and not name.startswith("."):
                try:
                    os.rename(name, name + ".bad", src_dir_fd=dfd, dst_dir_fd=dfd)
                    n += 1
                except OSError:
                    pass
    finally:
        os.close(dfd)
    return n


def session_lost(con: sqlite3.Connection, ticket_id: str, input_ids: Iterable[int]) -> None:
    """续做时会话找不到了（T0140）：自动换新会话，这一轮的输入改回 pending 原样投递，不让用户的消息被吞掉。"""
    with db.tx(con):
        # 旧的换会话 / 重试 / 恢复通知不再投递：新会话的说明已经替代它们
        con.executemany("UPDATE inputs SET status='pending' WHERE id=? AND ticket_id=?"
                        " AND kind NOT IN ('fresh','retry','recovery','session_lost')", [(i, ticket_id) for i in input_ids])
        con.execute("UPDATE inputs SET status='delivered' WHERE ticket_id=? AND status='pending'"
                    " AND kind IN ('retry','recovery')", (ticket_id,))
        text = _fresh_text(con, ticket_id, LOST_TEXT, delivered_only=True)
        touch(con, ticket_id, session_id=str(uuid.uuid4()), session_started=0, session_cost=0,
              retries=0, retry_at=0, outage_since=None)
        states.move(con, ticket_id, "finish", pid=None)
        add_input(con, ticket_id, "session_lost", text)


def _cost_hint(con: sqlite3.Connection, t) -> Optional[str]:
    """结果卡上的成本提示。两个量不混用：会话累计成本只增不减（反映花了多少），上下文规模才决定下一轮多贵。
    - 没开自动压缩：按会话累计成本提示（原来的行为）。
    - 开了自动压缩：只有最近一次压缩失败时提示——开着不等于成功了，失败时会话还是长的。"""
    if not config.compact_tokens():
        return templates.cost_hint(t["id"], t["session_cost"] or 0, config.cost_hint_usd())
    last = con.execute("SELECT kind FROM events WHERE ticket_id=? AND kind IN ('compact','compact_failed')"
                       " ORDER BY id DESC LIMIT 1", (t["id"],)).fetchone()
    if not last or last["kind"] != "compact_failed":
        return None
    ctx = con.execute("SELECT ctx_tokens FROM rounds WHERE ticket_id=? AND ctx_tokens>0 AND outcome NOT IN"
                      " ('compact','compact_failed') ORDER BY id DESC LIMIT 1", (t["id"],)).fetchone()
    return templates.compact_failed_hint(t["id"], ctx["ctx_tokens"] if ctx else 0)


def pending_run(con: sqlite3.Connection, ticket_id: str) -> Optional[sqlite3.Row]:
    return con.execute("SELECT * FROM runs WHERE ticket_id=? AND status='pending' ORDER BY id DESC LIMIT 1",
                       (ticket_id,)).fetchone()


def approve(con: sqlite3.Connection, ticket_id: str) -> int:
    """用户批准最新一份沙箱外执行申请；守护进程下一个 tick 开始执行。返回申请编号。"""
    with db.tx(con):
        t = get(con, ticket_id)
        run = pending_run(con, ticket_id)
        if run is None:
            raise TicketError("%s 没有待批准的沙箱外执行" % ticket_id)
        if t["state"] not in ("idle", "failed"):
            raise TicketError("%s 当前状态为 %s，不能执行（先放开或恢复）" % (ticket_id, t["state"]))
        con.execute("UPDATE runs SET status='approved', approved_at=? WHERE id=?", (db.now(), run["id"]))
        con.execute("INSERT INTO events(ticket_id, kind, detail, created_at) VALUES(?,?,?,?)",
                    (ticket_id, "run_approved", "R%d" % run["id"], db.now()))
        touch(con, ticket_id, retry_at=0, auto_halted=0)
    return run["id"]


def expire_pending_runs(con: sqlite3.Connection, ticket_id: str) -> None:
    """worker 开新一轮（用户追问、放开等）时，之前没批准的申请作废：worker 会根据新情况重新判断。"""
    con.execute("UPDATE runs SET status='expired' WHERE ticket_id=? AND status='pending'", (ticket_id,))


def grant(con: sqlite3.Connection, ticket_id: str, path: str) -> str:
    p = _norm_grant(path)
    with db.tx(con):
        if get(con, ticket_id)["state"] == "stopped":
            raise TicketError("%s 已停止" % ticket_id)
        con.execute("INSERT OR IGNORE INTO grants VALUES(?,?,?)", (ticket_id, p, db.now()))
        add_input(con, ticket_id, "grant", "用户已授权可写目录：%s" % p)
        touch(con, ticket_id, auto_halted=0)
    return p


def list_tickets(con: sqlite3.Connection) -> List[sqlite3.Row]:
    return con.execute("SELECT * FROM tickets ORDER BY id").fetchall()
