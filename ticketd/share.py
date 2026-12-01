"""群聊里的工单：把导入的云文档、传到云空间的视频默认共享给这个群（T0081）。

用户要求「群聊内做的任务，产生的文件，要默认群友可读可编写」。原来稿子以用户身份导入到用户自己的云空间、
不设权限，群里别人点「打开」只能去申请权限。

- 只对群聊（chat_mode 为 group / topic）的工单做，私聊不共享。群类型用 bot 身份查一次（`im chats get`），记在 kv。
- 以文档所有者（用户身份）把群加为协作者：`drive +member-add --member-type openchat --perm edit`，不发通知。
  权限由 `TICKETD_GROUP_DOC_PERM` 决定：edit（默认）/ view / off。
- 每份云文档对每个群记一行 `doc_shares`：ok 之后不再调；fail 的下次汇报这份稿子时再试。
- 和导入一样在媒体通道里做，主循环不调 lark-cli；共享失败不挡结果送达，卡上在稿子按钮下面写一行原因和下一步。
- 授权类失败（这台电脑的用户授权里没有共享权限）按 userauth 的规矩记下，由守护进程私信授权链接。
"""
from __future__ import annotations

import re
import sqlite3
import subprocess
from typing import List, Optional, Tuple

from . import config, db, metrics, outbox

GROUP_MODES = ("group", "topic")
MODE_KEY = "chat_mode.%s"
TIMEOUT = 30

SCHEMA = """CREATE TABLE IF NOT EXISTS doc_shares(
  url TEXT NOT NULL, chat_id TEXT NOT NULL, status TEXT NOT NULL, reason TEXT, created_at REAL NOT NULL,
  PRIMARY KEY(url, chat_id)
)"""


def _chat(con, ticket_id: str) -> Optional[str]:
    row = con.execute("SELECT chat_id FROM tickets WHERE id=?", (ticket_id,)).fetchone()
    chat = (row["chat_id"] if row else "") or ""
    return chat if chat.startswith("oc_") else None


def _row(con, url: str, chat: str):
    try:
        return con.execute("SELECT status, reason FROM doc_shares WHERE url=? AND chat_id=?", (url, chat)).fetchone()
    except sqlite3.OperationalError as e:
        if "no such table" in str(e):  # 从没共享过：只读的地方不建表
            return None
        raise


def _run(args: List[str]) -> Tuple[bool, Optional[dict], str]:
    """跑 lark-cli，返回 (成功, data, 失败信息)。失败信息同 publish 的格式（rc=N + error），userauth.classify 认得。"""
    try:
        p = subprocess.run([config.lark_bin()] + args, capture_output=True, text=True, errors="replace",
                           timeout=TIMEOUT, stdin=subprocess.DEVNULL)
    except (OSError, subprocess.TimeoutExpired) as e:
        return False, None, "调用 lark-cli 失败：%s" % e
    data = outbox._parse_json(p.stdout) or outbox._parse_json(p.stderr) or {}
    if p.returncode == 0 and data.get("ok"):
        return True, data.get("data") if isinstance(data.get("data"), dict) else {}, ""
    from . import publish  # publish 导入本模块
    return False, None, "rc=%s %s" % (p.returncode, publish._error_text(data, p.stderr or p.stdout))


def chat_mode(con, chat: str, lookup: bool = True) -> Optional[str]:
    """会话类型（group / topic / p2p）。查到的记在 kv（不会变）；查不到返回 None、不记，下次再查。"""
    mode = metrics.kv_get(con, MODE_KEY % chat)
    if mode or not lookup:
        return mode
    ok, data, err = _run(["im", "chats", "get", "--as", "bot", "--chat-id", chat])
    mode = (data or {}).get("chat_mode")
    if not ok or not isinstance(mode, str) or not mode:
        outbox.alert("查不到会话 %s 是不是群聊，这次不共享稿子：%s" % (chat, err or "返回里没有 chat_mode"))
        return None
    metrics.kv_set(con, MODE_KEY % chat, mode)
    return mode


def pending(con, ticket_id: str, url: str) -> bool:
    """这份云文档还要不要共享给群（不联网：发件箱据此决定要不要把结果交给媒体通道）。群类型还没查过的算要。"""
    if config.group_doc_perm() == "off":
        return False
    chat = _chat(con, ticket_id)
    if chat is None:
        return False
    mode = chat_mode(con, chat, lookup=False)
    if mode is not None and mode not in GROUP_MODES:
        return False
    row = _row(con, url, chat)
    return row is None or row["status"] != "ok"


def ensure(con, ticket_id: str, url: str) -> None:
    """群聊的工单：把这份云文档 / 云空间文件共享给本群（共享过的不再调）。
    失败只记原因、写告警，不抛——共享是附带的，不能挡住结果送达；库的错误照常抛给发件箱分类。"""
    try:
        _ensure(con, ticket_id, url)
    except sqlite3.Error:
        raise
    except Exception as e:  # noqa: BLE001
        outbox.alert("%s 共享给群时出现异常（%s）：%r" % (ticket_id, url, e))


def _ensure(con, ticket_id: str, url: str) -> None:
    perm = config.group_doc_perm()
    if perm == "off":
        return
    chat = _chat(con, ticket_id)
    if chat is None or chat_mode(con, chat) not in GROUP_MODES:
        return
    con.execute(SCHEMA)
    row = _row(con, url, chat)
    if row is not None and row["status"] == "ok":
        return
    ok, _, err = _run(["drive", "+member-add", "--as", "user", "--token", url, "--member-type", "openchat",
                       "--member-id", chat, "--perm", perm, "--yes"])
    if ok:
        con.execute("INSERT OR REPLACE INTO doc_shares VALUES(?,?,?,?,?)", (url, chat, "ok", None, db.now()))
        return
    con.execute("INSERT OR REPLACE INTO doc_shares VALUES(?,?,?,?,?)", (url, chat, "fail", reason_text(err), db.now()))
    outbox.alert("%s 稿子没能共享给群 %s（%s）：%s" % (ticket_id, chat, url, err))
    from . import userauth
    userauth.mark_failure(con, err)  # 缺共享权限：守护进程私信授权链接


def reason_text(err: str) -> str:
    """给用户看的失败原因（结果卡、文字兜底）。"""
    from . import userauth
    cls = userauth.classify(err)
    if cls == "auth":
        return "这台电脑的飞书授权里还没有共享文档的权限，机器人已私信授权链接，同意后之后的稿子会自动共享"
    if cls == "app":
        return "飞书应用没开通共享文档的权限，请管理员在飞书开放平台开通"
    if cls == "network":
        return "网络不通或超时，下次汇报这份稿子时会自动重试"
    msg = str(userauth._error_of(err).get("message") or "")
    if not msg:
        m = re.search(r'"message":\s*"((?:[^"\\]|\\.)*)"', err or "")
        msg = m.group(1) if m else "未知原因"
    return "飞书拒绝了（%s）" % msg[:60]


def failures(con, ticket_id: str, links: List[Tuple[str, str]]) -> List[Tuple[str, str]]:
    """这份结果里有链接、但没能共享给本群的稿子：[(文件名, 原因)]。只读、不联网。"""
    if not links or config.group_doc_perm() == "off":
        return []
    chat = _chat(con, ticket_id)
    if chat is None:
        return []
    out = []
    for name, url in links:
        row = _row(con, url, chat)
        if row is not None and row["status"] == "fail":
            out.append((name, row["reason"] or ""))
    return out
