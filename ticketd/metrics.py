"""运营指标：把这次运行复盘里手工翻库、翻日志才看得到的东西变成系统自己的例行动作。

- 成本落库：worker 每轮结束时由调度器写入（tickets.cost_usd、rounds 表）。
- 关键事件落库（events 表）：疑似卡住、中断、中止、故障等待、模型接口报错、沙箱外执行、结果没送达……
- 紧急事件即时私信主用户（结果没送达、媒体任务卡住），同一类一小时最多一条；原来只写本机 alerts.log，没人看。
- `ticket stats`：最近 N 天的运行概况；守护进程按 TICKETD_DIGEST（默认每周一 10:00）私信一份。
"""
from __future__ import annotations

import json
import os
import statistics
import time
from datetime import datetime
from pathlib import Path
from typing import List, Optional

from . import config, db, templates

SYSTEM_TICKET = "_ticketd"  # 不属于任何工单的系统消息（告警、周报）在发件箱里用的工单号
OWNER = "@owner"  # 系统消息的收件人占位：发送时由守护进程按它自己的配置解析（outbox._resolve_owner）
URGENT = {"delivery_dead": "结果没送达", "media_stuck": "媒体任务卡住"}
PUSH_EVERY = 3600.0
EVENT_LABELS = {
    "stall_flag": "疑似卡住", "stall_interrupt": "卡住后中断命令", "stall_abort": "卡住后中止一轮",
    "outage_start": "进入故障等待", "api_error": "模型接口报错", "run_requested": "申请沙箱外执行",
    "run_approved": "批准沙箱外执行", "delivery_dead": "结果没送达", "media_stuck": "媒体任务卡住",
    "card_giveup": "状态卡放弃", "compact": "压缩会话", "compact_failed": "压缩会话失败",
    "project_merge_failed": "档案合并失败", "project_set": "改工单归属", "project_set_failed": "改工单归属失败",
    "project_set_same": "改归属到原项目", "project_status_skipped": "档案现状未替换", "project_brief_failed": "任务卡读不了档案",
    "bg_missed": "漏看后台任务结果、补一轮",
    "session_lost": "会话找不到了、自动换新会话",
}
PROJECT_LINE_KINDS = ("project_merge", "project_sections_missing")  # 已在「项目档案」一行里统计，事件行不再列

# 只为细分统计记的事件（模型接口错误归类、飞书错误码、投递方式、媒体上传）：数量多，不进 ticket stats 的「事件」一行
# update（自动更新的事件）也在这里：它有自己的 `ticket update status`，匿名统计不读它（统计字段不变）
# console（控制台接入的事件）同理：入网与否不改变匿名统计的内容
# outage_end（故障等待结束，T0109）只给控制台的出错记录划出「一次故障」的边界，匿名统计不读它
DETAIL_KINDS = ("model_error", "lark_error", "delivery", "media", "update", "console", "outage_end")


# ---------- 落库 ----------
def record(con, ticket_id: str, kind: str, detail: str = "", code: str = "",
           seconds: Optional[float] = None, size: Optional[int] = None) -> None:
    """记一条事件。永不抛异常：指标不能挡住正事。
    code 只放代码里写死的枚举值（错误归类、投递方式、媒体类型），匿名统计只读它；detail 是给人看的原文，不外传。"""
    if con is None:
        return
    try:
        con.execute("INSERT INTO events(ticket_id, kind, detail, created_at, code, seconds, size) VALUES(?,?,?,?,?,?,?)",
                    (ticket_id, kind, templates.short(detail, 300), db.now(), code or "", seconds, size))
    except Exception:
        pass


# ---------- 故障等待的起止（T0109） ----------
# 一次故障等待 = 这张单的 outage_start 到下一条 outage_end。outage_end 的 code：recovered（又交上汇报了，模型接口恢复）、
# expired（到时限还没恢复，记失败）。用户中途追问「继续」会清掉 tickets.outage_since，所以起止按事件算，不看那一列。
OUTAGE_END_CODES = ("recovered", "expired")


def open_outage_since(con, ticket_id: str) -> Optional[float]:
    """这张单还没结束的那次故障等待从什么时候开始（中途追问后再次进入的不重新起算）；没有在等的返回 None。"""
    end = con.execute("SELECT COALESCE(MAX(id), 0) FROM events WHERE ticket_id=? AND kind='outage_end'",
                      (ticket_id,)).fetchone()[0]
    row = con.execute("SELECT MIN(created_at) FROM events WHERE ticket_id=? AND kind='outage_start' AND id>?",
                      (ticket_id, end)).fetchone()
    return row[0] if row and row[0] is not None else None


def end_outage(con, ticket_id: str, code: str) -> Optional[float]:
    """故障等待结束时调用：记一条 outage_end（seconds = 持续多久），返回秒数；没有在等的什么也不做，返回 None。永不抛异常。"""
    try:
        since = open_outage_since(con, ticket_id)
    except Exception:
        return None
    if since is None:
        return None
    took = max(0.0, db.now() - since)
    record(con, ticket_id, "outage_end", "故障等待结束（%s），持续 %d 分钟" % (code, int(took // 60)), code=code,
           seconds=took)
    return took


def kv_get(con, key: str) -> Optional[str]:
    row = con.execute("SELECT value FROM kv WHERE key=?", (key,)).fetchone()
    return row["value"] if row else None


def kv_set(con, key: str, value: str) -> None:
    con.execute("INSERT OR REPLACE INTO kv VALUES(?,?)", (key, value))


def send_owner(con, text: str) -> int:
    """私信主用户（不进任何群），返回发件箱行号。收件人不在这里定：记成占位 @owner，由守护进程发送时按它自己读到的
    TICKETD_OWNER 解析——ticket 命令在 Claude Code 会话里跑时读的是环境变量，守护进程只读 config.env，两边可能不一样
    （2026-11-09：从会话里塞的测试私信用了环境变量里的值，没测到守护进程自己的路径）。"""
    return con.execute("INSERT INTO outbox(ticket_id, reply_to, text, created_at) VALUES(?,?,?,?)",
                       (SYSTEM_TICKET, OWNER, text, db.now())).lastrowid


def notify(con, ticket_id: str, kind: str, text: str) -> None:
    """紧急事件：落库，并私信主用户（同一类一小时最多一条，其余只落库）。永不抛异常。"""
    record(con, ticket_id, kind, text)
    try:
        key = "push:" + kind
        last = float(kv_get(con, key) or 0)
        if db.now() - last < PUSH_EVERY:
            return
        if config.owner().startswith("ou_"):  # 在守护进程里调用：看的就是守护进程自己的配置
            send_owner(con, "🚨 %s：%s" % (URGENT.get(kind, kind), text))
            kv_set(con, key, str(db.now()))
    except Exception:
        pass


# ---------- 成本 ----------
def round_outcome(con, t) -> str:
    """一轮结束时的结果：本轮最后一份终态汇报的状态；没有汇报时用工单状态（停止、暂停、失败、重试）。"""
    rep = con.execute("SELECT status FROM reports WHERE ticket_id=? AND status<>'progress' AND created_at>=?"
                      " ORDER BY id DESC LIMIT 1", (t["id"], t["started_at"] or 0)).fetchone()
    if rep:
        return rep["status"]
    if t["state"] == "idle" and t["retry_at"]:
        return "retry"
    return t["state"]


def add_round(con, t, cost: float, outcome: str, ctx_tokens: int = 0, started: Optional[float] = None) -> None:
    """started：这一轮自己的开始时刻（压缩轮不改 tickets.started_at，不能拿它当开始时间）。"""
    con.execute("INSERT INTO rounds(ticket_id, started_at, ended_at, cost_usd, outcome, ctx_tokens) VALUES(?,?,?,?,?,?)",
                (t["id"], started or t["started_at"] or db.now(), db.now(), cost, outcome, ctx_tokens))


COMPACT_OUTCOMES = ("compact", "compact_failed")


def context_summary(con, since: float) -> Optional[str]:
    """上下文成本：每轮平均 / 最大、自动压缩次数和失败、压缩花了多少、压缩前后下一轮的上下文。没有数据返回 None。"""
    work = con.execute("SELECT ticket_id, ctx_tokens FROM rounds WHERE ended_at>=? AND ctx_tokens>0"
                       " AND outcome NOT IN ('compact','compact_failed','backfill')", (since,)).fetchall()
    comp = con.execute("SELECT id, ticket_id, outcome, cost_usd FROM rounds WHERE ended_at>=? AND outcome IN"
                       " ('compact','compact_failed') ORDER BY id", (since,)).fetchall()
    if not work and not comp:
        return None
    parts = []
    if work:
        top = max(work, key=lambda x: x["ctx_tokens"])
        parts.append("每轮平均 %.0f 万 token（最大 %s %.0f 万）" % (
            sum(w["ctx_tokens"] for w in work) / len(work) / 1e4, top["ticket_id"], top["ctx_tokens"] / 1e4))
    if comp:
        ok = [c for c in comp if c["outcome"] == "compact"]
        before, after = [], []
        for c in ok:
            b = con.execute("SELECT ctx_tokens FROM rounds WHERE ticket_id=? AND id<? AND outcome NOT IN"
                            " ('compact','compact_failed') ORDER BY id DESC LIMIT 1", (c["ticket_id"], c["id"])).fetchone()
            a = con.execute("SELECT ctx_tokens FROM rounds WHERE ticket_id=? AND id>? AND outcome NOT IN"
                            " ('compact','compact_failed') AND ctx_tokens>0 ORDER BY id LIMIT 1",
                            (c["ticket_id"], c["id"])).fetchone()
            if b and a and b["ctx_tokens"]:
                before.append(b["ctx_tokens"])
                after.append(a["ctx_tokens"])
        text = "自动压缩 %d 次（失败 %d 次，花 %s）" % (len(comp), len(comp) - len(ok), _usd(sum(c["cost_usd"] for c in comp)))
        if before:
            text += "，压缩前一轮平均 %.0f 万 → 压缩后一轮平均 %.0f 万 token" % (
                sum(before) / len(before) / 1e4, sum(after) / len(after) / 1e4)
        parts.append(text)
    return "上下文：" + "；".join(parts)


def stream_costs(path: Path) -> Optional[tuple]:
    """从 .stream.jsonl 重算成本：返回 ([每个 result 事件新增的成本], 最后的会话累计值)；没有文件返回 None。
    total_cost_usd 是会话累计值，按 session_id 分开累计（result 事件自己带，没有就用最近一个 init 的）：
    原来只靠「比上次小」识别换会话，新会话首轮就比旧会话累计值大时（旧 $2、新 $5）会少算成 $3（外部评测）。
    完全没有 session_id 的老记录退回原来的规则。"""
    if not path.is_file():
        return None
    prev, rows = 0.0, []
    seen = {}            # session_id → 该会话已记的累计值
    sid = None           # 当前会话（最近一个带 session_id 的 init / result）
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            for line in f:
                if '"result"' not in line and '"session_id"' not in line:
                    continue
                try:
                    ev = json.loads(line)
                except ValueError:
                    continue
                if not isinstance(ev, dict):
                    continue
                s = ev.get("session_id")
                if isinstance(s, str) and s and (ev.get("type") == "result"
                                                 or (ev.get("type") == "system" and ev.get("subtype") == "init")):
                    sid = s
                c = ev.get("total_cost_usd") if ev.get("type") == "result" else None
                if not isinstance(c, (int, float)) or isinstance(c, bool):
                    continue
                last = seen.get(sid, 0.0) if sid is not None else prev
                rows.append(c - last if c >= last else c)
                if sid is not None:
                    seen[sid] = c
                prev = c
    except OSError:
        return None
    return rows, prev


def reconcile_costs(con, tolerance: float = 0.01) -> tuple:
    """对账：每张不在运行中的单，库里的累计成本和从原始 stream 重算的是否一致。返回 (核对了几张, [(工单号, 库里, 重算)])。
    重启、异常退出、换会话、重复读事件，任何一处记账出错都会在这里露出来。"""
    checked, bad = 0, []
    for t in con.execute("SELECT id, workdir, cost_usd FROM tickets WHERE state<>'running'").fetchall():
        got = stream_costs(Path(t["workdir"]) / ".stream.jsonl")
        if got is None:
            continue
        checked += 1
        total = sum(got[0])
        if abs(total - (t["cost_usd"] or 0)) > tolerance:
            bad.append((t["id"], t["cost_usd"] or 0, total))
    return checked, bad


def backfill_costs(con) -> int:
    """老工单（成本落库之前跑的）从 .stream.jsonl 补成本：每个 result 事件算一轮，按会话累计值换算成本轮成本。
    只补还没有任何轮次记录的工单，可以重复执行。返回补了几张单。"""
    n = 0
    for t in con.execute("SELECT * FROM tickets WHERE id NOT IN (SELECT DISTINCT ticket_id FROM rounds)").fetchall():
        got = stream_costs(Path(t["workdir"]) / ".stream.jsonl")
        if not got or not got[0]:
            continue
        rows, prev = got
        total = sum(rows)
        with db.tx(con):
            for d in rows:
                con.execute("INSERT INTO rounds(ticket_id, started_at, ended_at, cost_usd, outcome)"
                            " VALUES(?,?,?,?,?)", (t["id"], t["created_at"], t["updated_at"], d, "backfill"))
            con.execute("UPDATE tickets SET cost_usd=?, session_cost=? WHERE id=?", (total, prev, t["id"]))
        n += 1
    return n


# ---------- 统计 ----------
def _usd(x: float) -> str:
    return "$%.2f" % x if x < 10 else "$%.0f" % x


def _alerts_since(since: float) -> int:
    p = config.logs_dir() / "alerts.log"
    try:
        lines = p.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return 0
    stamp = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(since))
    return sum(1 for line in lines if line[:19] >= stamp)


def stats(con, days: float = 7, now: Optional[float] = None) -> str:
    """最近 days 天的运行概况（纯文字，私信和终端里都能看）。"""
    now = db.now() if now is None else now
    since = now - days * 86400
    q = lambda sql, *a: con.execute(sql, a).fetchall()  # noqa: E731
    head = "📊 Larkyard 运行概况（%s ～ %s）" % (time.strftime("%m-%d", time.localtime(since)),
                                            time.strftime("%m-%d", time.localtime(now)))
    lines = [head]
    new = q("SELECT COUNT(*) n FROM tickets WHERE created_at>=?", since)[0]["n"]
    r = q("SELECT COUNT(*) n, COALESCE(SUM(cost_usd),0) c, SUM(outcome='backfill') b FROM rounds WHERE ended_at>=?",
          since)[0]
    lines.append("工单：新开 %d 张，跑了 %d 轮，worker 成本约 %s%s" % (
        new, r["n"], _usd(r["c"]), "（其中 %d 轮是从老工单补算的，没有结果记录）" % r["b"] if r["b"] else ""))
    by_exec = q("SELECT t.executor e, COUNT(*) n, COALESCE(SUM(r.cost_usd),0) c FROM rounds r JOIN tickets t"
                " ON t.id=r.ticket_id WHERE r.ended_at>=? GROUP BY t.executor ORDER BY c DESC", since)
    if len(by_exec) > 1:  # 两种执行器都有时分开列：Codex 不报成本、也不自动压缩，直接比会不公平
        lines.append("按执行器：" + "，".join(
            "%s %d 轮 %s%s" % ("Claude" if x["e"] == "claude" else "Codex", x["n"], _usd(x["c"]),
                             "（不报成本、不自动压缩）" if x["e"] == "codex" else "") for x in by_exec))
    ctx = context_summary(con, since)
    if ctx:
        lines.append(ctx)
    outs = q("SELECT outcome, COUNT(*) n FROM rounds WHERE ended_at>=? AND outcome<>'backfill'"
             " GROUP BY outcome ORDER BY n DESC", since)
    if outs:
        names = dict(templates.LABELS, retry="🔁 临时故障重试", stopped="⏹️ 被停止", held="⏸️ 被暂停",
                     idle="空闲", running="运行中", compact="🗜️ 压缩会话", compact_failed="压缩会话失败",
                     handoff="🔀 改归属交接")
        lines.append("每轮结果：" + "，".join("%s %d" % (names.get(o["outcome"], o["outcome"]), o["n"]) for o in outs))
    top = q("SELECT r.ticket_id, SUM(r.cost_usd) c, t.title FROM rounds r JOIN tickets t ON t.id=r.ticket_id"
            " WHERE r.ended_at>=? GROUP BY r.ticket_id ORDER BY c DESC LIMIT 3", since)
    if top and top[0]["c"] > 0:
        lines.append("最花钱：" + "，".join("%s「%s」%s" % (x["ticket_id"], templates.short(x["title"], 12), _usd(x["c"]))
                                         for x in top if x["c"] > 0))
    hint = config.cost_hint_usd()
    long_sessions = q("SELECT id, session_cost FROM tickets WHERE session_cost>=? AND updated_at>=?"
                      " ORDER BY session_cost DESC LIMIT 3", hint, since) if hint else []
    if long_sessions:
        lines.append("会话已很长（每次追问都按整段上下文计费）：" + "，".join(
            "%s 累计 %s" % (x["id"], _usd(x["session_cost"])) for x in long_sessions) + "；可以换新会话或开新单")
    lines.extend(_project_lines(con, since))
    blocked = q("SELECT COUNT(*) n FROM reports WHERE status IN ('blocked','waiting') AND created_at>=?", since)[0]["n"]
    runs = q("SELECT COUNT(*) n, SUM(status IN ('approved','running','done','interrupted')) a FROM runs"
             " WHERE created_at>=?", since)[0]
    grants = q("SELECT COUNT(*) n FROM inputs WHERE kind='grant' AND created_at>=?", since)[0]["n"]
    lines.append("需要你：%d 次（其中申请沙箱外执行 %d 次、批准 %d 次；授权 %d 次）" % (
        blocked, runs["n"] or 0, runs["a"] or 0, grants))
    lat = _response_minutes(con, since)
    if lat:
        lines.append("你的回复：中位 %.0f 分钟，最慢 %.0f 分钟" % (statistics.median(lat), max(lat)))
    fails = q("SELECT ticket_id, summary FROM reports WHERE status='failed' AND created_at>=? ORDER BY id DESC", since)
    if fails:
        lines.append("失败 %d 次，最近：%s" % (len(fails), "；".join(
            "%s %s" % (f["ticket_id"], templates.short(f["summary"], 40)) for f in fails[:3])))
    ev = q("SELECT kind, COUNT(*) n FROM events WHERE created_at>=? GROUP BY kind ORDER BY n DESC, kind", since)
    # state：每轮两条的状态变化（states.move），留给时间线和诊断，统计里列出来只会刷屏（P1-7）
    ev = [e for e in ev if e["kind"] not in ("run_requested", "run_approved", "state") + DETAIL_KINDS + PROJECT_LINE_KINDS]
    if ev:
        lines.append("事件：" + "，".join("%s %d" % (EVENT_LABELS.get(e["kind"], e["kind"]), e["n"]) for e in ev))
    bridge = bridge_costs(since)
    if bridge:
        line = "主会话当前累计：" + "，".join("%s %s" % (label, _usd(c)) for label, c in bridge)
        if hint and any(c >= hint for _, c in bridge):
            line += "。主会话每条消息都按整段历史计费，在那个聊天里发 /new 重开就好（工单不受影响）"
        lines.append(line)
    fast, main = fast_path_counts(since)
    if fast or main:
        lines.append("快速通道：%d 条直接交给 ticketd，主会话收到 %d 条（快速通道占 %.0f%%）" % (
            fast, main, 100.0 * fast / (fast + main)))
    dead = q("SELECT COUNT(*) n FROM outbox WHERE status='dead' AND created_at>=?", since)[0]["n"]
    alerts = _alerts_since(since)
    lines.append("投递：%s；本机告警 %d 条%s" % ("全部送达" if not dead else "%d 条没送达" % dead, alerts,
                                         "（详见 ~/.ticketd/logs/alerts.log）" if alerts else ""))
    return "\n".join(lines)


def _project_lines(con, since: float) -> List[str]:
    """「项目档案」「写代码单」两行：没有项目 / 窗口里没有写代码单时各自不显示。"""
    from . import projects
    out = []
    projs = projects.all_projects()
    if projs:
        n = {k: v for k, v in con.execute("SELECT kind, COUNT(*) FROM events WHERE created_at>=? AND kind IN (?,?)"
                                          " GROUP BY kind", (since,) + PROJECT_LINE_KINDS)}
        tidy = []
        for p in projs:
            try:
                text = Path(p["path"]).read_text(encoding="utf-8")
                live = sum(1 for e in projects.entries(projects.parse(text), "D") if not e["retired"])
                big = len(text.encode("utf-8")) > projects.TIDY_BYTES
            except (OSError, UnicodeDecodeError, ValueError):
                continue
            if live > projects.TIDY_DECISIONS or big:
                tidy.append("%s（有效决定 %d 条）" % (p["name"], live))
        out.append("项目档案：%d 个项目；本期合并 %d 次，%d 次缺小节%s" % (
            len(projs), n.get("project_merge", 0), n.get("project_sections_missing", 0),
            "；档案该整理了：" + "、".join(tidy) if tidy else ""))
    c = con.execute("SELECT COUNT(*) n, COALESCE(SUM(cost_usd),0) c FROM tickets WHERE cat='code' AND created_at>=?",
                    (since,)).fetchone()
    if c["n"]:
        out.append("写代码单：%d 张，平均每张 %s" % (c["n"], _usd(c["c"] / c["n"])))
    return out


def _bridge_logs(since: float) -> List[Path]:
    """bridge 当前 profile 从 since 那天起的日志文件（bridge-YYYYMMDD.jsonl）；读不到配置就返回空。"""
    try:
        home = os.environ.get("LARK_CHANNEL_HOME") or os.path.expanduser("~/.lark-channel")
        cfg = json.loads(Path(home, "config.json").read_text(encoding="utf-8"))
        logs = Path(home, "profiles", cfg["activeProfile"], "logs")
        day = time.strftime("%Y%m%d", time.localtime(since))
        return sorted(p for p in logs.glob("bridge-*.jsonl") if p.stem.split("-")[-1] >= day)
    except Exception:
        return []


def fast_path_counts(since: float) -> tuple:
    """工单快速通道（spec §13.x）的效果：(交给 ticketd 的消息数, 进主会话的消息数)，按消息 id 去重。
    bridge 每条消息先记 intake/enter，快速通道接住的再记 larkyard-fast-path，交给主会话的记 queued；斜杠命令两边都不算。"""
    fast, main = set(), set()
    for p in _bridge_logs(since):
        try:
            lines = p.read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError:
            continue
        for line in lines:
            if '"larkyard-fast-path"' not in line and '"queued"' not in line:
                continue
            try:
                d = json.loads(line)
            except ValueError:
                continue
            if not isinstance(d, dict) or d.get("phase") != "intake":
                continue
            try:
                if datetime.fromisoformat(str(d.get("ts"))).timestamp() < since:
                    continue
            except ValueError:
                pass  # 没有能读的时间：按日志文件的日期算
            # 顶层 msgId 来自 bridge 的 trace 上下文；调用处自己传的那份撞了保留键，被改名成 _msgId（contracts/bridge-log.json）
            mid = d.get("msgId") or d.get("_msgId") or line
            if d.get("event") == "larkyard-fast-path":
                fast.add(mid)
            elif d.get("event") == "queued":
                main.add(mid)
    return len(fast), len(main - fast)


def bridge_costs(since: float) -> List[tuple]:
    """主会话（bridge 里做判断和派单的会话）当前的累计成本：[(私聊 / 群聊 N, 美元)]，按 bridge 日志里每轮的 usage 事件
    （costUsd 是会话累计值，取每个聊天最近一次）。日志是上游的格式：只读，读不到或读不懂就返回空，不影响别的统计。"""
    files = _bridge_logs(since)
    kinds, last = {}, {}
    for p in files:
        try:
            lines = p.read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError:
            continue
        for line in lines:
            if '"usage"' not in line and '"enter"' not in line:
                continue
            try:
                d = json.loads(line)
            except ValueError:
                continue
            chat = d.get("chatId")
            if not chat:
                continue
            key = (d.get("phase"), d.get("event"))  # 只认契约里的两种（comment/enter 是文档评论，不是聊天）
            if key == ("intake", "enter"):
                kinds[chat] = d.get("chatType")
            elif key == ("agent", "usage") and isinstance(d.get("costUsd"), (int, float)):
                last[chat] = float(d["costUsd"])
    out, groups = [], 0
    for chat, cost in sorted(last.items(), key=lambda x: -x[1]):
        if kinds.get(chat) == "p2p":
            label = "私聊"
        else:
            groups += 1
            label = "群聊 %d" % groups
        out.append((label, cost))
    return out


def _response_minutes(con, since: float, until: float = float("inf")) -> List[float]:
    """blocked / waiting 汇报之后，用户多久回应（追问、授权、放开、恢复，或批准沙箱外执行）。"""
    out = []
    for rep in con.execute("SELECT ticket_id, created_at FROM reports WHERE status IN ('blocked','waiting')"
                           " AND created_at>=? AND created_at<?", (since, until)).fetchall():
        a = con.execute("SELECT MIN(created_at) m FROM inputs WHERE ticket_id=? AND created_at>?"
                        " AND kind IN ('followup','grant','release','fresh')",
                        (rep["ticket_id"], rep["created_at"])).fetchone()["m"]
        b = con.execute("SELECT MIN(approved_at) m FROM runs WHERE ticket_id=? AND approved_at>?",
                        (rep["ticket_id"], rep["created_at"])).fetchone()["m"]
        first = min(x for x in (a, b, float("inf")) if x is not None)
        if first != float("inf"):
            out.append((first - rep["created_at"]) / 60)
    return out


# ---------- 周报 ----------
WEEKDAYS = {"mon": 0, "tue": 1, "wed": 2, "thu": 3, "fri": 4, "sat": 5, "sun": 6}


def _last_slot(spec: str, now: float) -> Optional[float]:
    """TICKETD_DIGEST（如 "mon 10:00"）最近一个已经到点的时刻；格式不对返回 None。"""
    try:
        day, hm = spec.lower().split()
        wd = WEEKDAYS[day[:3]]
        h, m = (int(x) for x in hm.split(":"))
    except (ValueError, KeyError):
        return None
    lt = time.localtime(now)
    base = time.mktime((lt.tm_year, lt.tm_mon, lt.tm_mday, h, m, 0, 0, 0, -1))
    slot = base - ((lt.tm_wday - wd) % 7) * 86400
    if slot > now:
        slot -= 7 * 86400
    return slot


def maybe_digest(con, now: Optional[float] = None) -> bool:
    """到点了就私信一份最近 7 天的概况（每个时刻只发一次，跨重启也不重发）。第一次运行只记下时刻，不补发。"""
    spec = config.digest()
    if not spec:
        return False
    now = db.now() if now is None else now
    slot = _last_slot(spec, now)
    if slot is None:
        return False
    last = kv_get(con, "digest_last")
    if last is None:
        kv_set(con, "digest_last", str(slot))
        return False
    if float(last) >= slot:
        return False
    kv_set(con, "digest_last", str(slot))
    if not config.owner().startswith("ou_"):
        return False
    send_owner(con, stats(con, 7, now))
    return True
