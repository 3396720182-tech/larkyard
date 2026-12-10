"""「我手上的单」总览卡和报到卡（T0139）：用户叫出来时回一张快照卡，不常驻、不自动刷新。

总览卡分三组：等你拍板（需要用户回答的）在最前，其次在跑，最后做完。状态判断和状态卡同一口径（card.view）。
报到卡写清能做什么，下面放几个例句按钮：点一下由 bridge 替点击人把这句话发给主会话，和亲手发出效果一样。
"""
from __future__ import annotations

import json
import time
from typing import Dict, List, Optional

from . import card, core, db, metrics, skills, templates
from .templates import brief, prose, short, split_summary

GROUP_LIMIT = 8      # 每组最多几行（--all 时 ALL_LIMIT）
ALL_LIMIT = 30
LINE_MAX = 40        # 每行里问题 / 结论的上限
WAITING, RUNNING, DONE = "waiting", "running", "done"

# 报到卡的例句：(编号, 按钮上的话 = 点了以后替你发出的话, 需要装了哪个技能才显示)。
# bridge 点击时按编号执行 `ticket example <编号>` 取原话，按钮里不带句子本身：伪造的按钮也只能触发这几句。
EXAMPLES = [
    ("research", "调研飞书版豆包能做什么，整理成一份对比报告", None),
    ("doc", "写一份新人入职第一周的清单", None),
    ("poster", "出 4 张春节活动海报，暖色调", "gen-image"),
    ("footage", "找几段日落海边的空镜", "asset-search"),
]
SAY_CMD = "larkyard.say"


def example(key: str) -> Optional[str]:
    return next((s for k, s, _ in EXAMPLES if k == key), None)


def _first(s: str) -> str:
    """问题 / 结论的第一句短版（代码、路径去掉，和卡片同一规则）。"""
    head = split_summary(prose(s) or s or "")[0]
    # 行内代码的反引号在卡片里会原样显示，去掉（和做完提醒同一处理）
    return brief(head.replace("`", ""), LINE_MAX, max_sentences=1)[0]


def classify(con, t, now: float) -> tuple:
    """(组, 这一行的说明, 排序键)。"""
    v = card.view(con, t, now)
    f = v["final"]
    state = t["state"]
    if state in ("running", "queued", "held") or (v["active"] and state != "stopped"):
        if state == "held":
            info = "已暂停"
        elif v["stalled"] or v["bg_wait"] or v["label"].startswith(("🕒", "🔁", "📮")):
            info = v["label"]
        else:
            info = v["phase"] or "刚开始"
        if v["elapsed"] is not None and state == "running":
            info += " · " + templates.dur(v["elapsed"])
        return RUNNING, info, t["started_at"] or t["created_at"]
    if f is not None and state not in ("stopped", "failed") and f["status"] != "dropped" and (
            f["status"] == "blocked" or (f["ask"] or "").strip()):
        return WAITING, _first(f["ask"] or f["summary"]), f["created_at"]
    if state == "stopped":
        info = "⏹️ 已停止"
    elif state == "failed" or (f is not None and f["status"] == "failed"):
        info = "❌ " + (_first(f["summary"]) if f is not None else "没做成")
    elif f is not None:
        info = ("⏳ " if f["status"] == "waiting" else "⏭️ " if f["status"] == "dropped" else "") + _first(f["summary"])
    else:
        info = "还没有结果"
    return DONE, info, -(t["updated_at"] or 0)


def collect(con, chat: Optional[str] = None, now: Optional[float] = None) -> Dict[str, List[dict]]:
    """各组的行（已排序、未截断）。chat 给了就只看这个会话里派的单（群聊用）。"""
    now = db.now() if now is None else now
    rows = [t for t in core.list_tickets(con) if chat is None or t["chat_id"] == chat]
    out = {WAITING: [], RUNNING: [], DONE: []}
    for t in rows:
        g, info, key = classify(con, t, now)
        out[g].append({"id": t["id"], "title": t["title"], "info": info, "key": key, "at": t["updated_at"]})
    for g in out:
        out[g].sort(key=lambda r: r["key"])
    return out


HEADS = {WAITING: ("👉 等你拍板", "orange"), RUNNING: ("🔄 在跑", "blue"), DONE: ("✅ 做完", "green")}


def board_card(groups: Dict[str, List[dict]], now: float, all_rows: bool = False) -> dict:
    """总览卡（Card 2.0）。工单标题、问题、结论都来自 worker 和主会话，一律 plain_text。"""
    limit = ALL_LIMIT if all_rows else GROUP_LIMIT
    els = []
    for g in (WAITING, RUNNING, DONE):
        rows = groups[g]
        if not rows:
            continue
        label, color = HEADS[g]
        if els:
            els.append(templates.hr())
        els.append(templates.text("%s（%d）" % (label, len(rows)), size="heading-4", color=color))
        for r in rows[:limit]:
            date = (time.strftime("%m-%d ", time.localtime(r["at"]))
                    if g == DONE and r["at"] else "")
            els.append(templates.text("%s %s　%s%s" % (r["id"], short(r["title"], 15), date, r["info"])))
        if len(rows) > limit:
            els.append(templates.note("还有 %d 单，说「我所有的单」看完整列表" % (len(rows) - limit)))
    els.append(templates.hr())
    els.append(templates.note("说「停 T0001」「T0001 执行」直接处理；详情在各单自己的卡片上"))
    n = len(groups[WAITING])
    title = "我手上的单 · 截至 %s" % templates.hm(now)
    summary = "%d 单等你拍板" % n if n else "我手上的单"
    return templates.card(summary, title, "%d 单等你 · %d 单在跑" % (n, len(groups[RUNNING])),
                          "orange" if n else "blue", els)


def board_text(groups: Dict[str, List[dict]], all_rows: bool = False) -> str:
    """卡片发不出去时的文字兜底。"""
    limit = ALL_LIMIT if all_rows else GROUP_LIMIT
    lines = []
    for g in (WAITING, RUNNING, DONE):
        rows = groups[g]
        if rows:
            lines.append("%s（%d）" % (HEADS[g][0], len(rows)))
            lines += ["%s %s　%s" % (r["id"], short(r["title"], 15), r["info"]) for r in rows[:limit]]
    return "\n".join(lines)


def hello_card(installed: List[str]) -> dict:
    """报到卡：能做什么、怎么用、点一下就开单的例句（按本机装了的技能挑）。"""
    els = [templates.text("在飞书里一句话派活，我在你的电脑上做完，好了再叫你。"),
           templates.text("我能做什么", size="heading-4"),
           templates.text("· 写文档、查资料、做表格、写代码，做完把结果文档发给你")]
    if "gen-image" in installed:
        els.append(templates.text("· 出图、出视频、改图"))
    if "asset-search" in installed:
        els.append(templates.text("· 在素材库里找片子、照片"))
    els += [templates.text("怎么用", size="heading-4"),
            templates.text("· 直接说要做什么，我会开一张单，进度看那张卡片\n"
                           "· 引用卡片回复，就是对这张单追问\n"
                           "· 说「停 T0001」「T0001 继续」控制单子；说「我手上的单」看全部"),
            templates.text("点一下就开单", size="heading-4")]
    for key, say, need in EXAMPLES:
        if need and need not in installed:
            continue
        els.append({"tag": "button", "text": {"tag": "plain_text", "content": say}, "type": "default",
                    "width": "fill", "behaviors": [{"type": "callback", "value": {"cmd": SAY_CMD, "arg": key}}]})
    els.append(templates.note("点了就替你发出这句话、马上开工。想改说法就自己打字发。"))
    return templates.card("我是 Larkyard", "我是 Larkyard", "一句话派活，做完再叫你", "blue", els)


def hello_text(installed: List[str]) -> str:
    says = [s for _, s, need in EXAMPLES if not need or need in installed]
    return ("我是 Larkyard：在飞书里一句话派活，我在你的电脑上做完，好了再叫你。\n"
            "直接说要做什么就开单；引用卡片回复是追问；说「我手上的单」看全部。\n可以这样说：\n"
            + "\n".join("· " + s for s in says))


def _enqueue(con, reply_to: str, text: str, card_json: dict) -> int:
    """不属于任何工单的卡片消息（系统消息那一路：工单号 _ticketd，不绑定、不刷新）。"""
    with db.tx(con):
        return con.execute("INSERT INTO outbox(ticket_id, reply_to, text, card_json, created_at) VALUES(?,?,?,?,?)",
                           (metrics.SYSTEM_TICKET, reply_to, text, json.dumps(card_json, ensure_ascii=False),
                            db.now())).lastrowid


def send_board(con, message_id: str, chat: Optional[str] = None, all_rows: bool = False,
               now: Optional[float] = None) -> str:
    """回复这条消息发总览卡。返回要给用户的文字：一单都没有时是「手上没有单」，发了卡时为空。"""
    now = db.now() if now is None else now
    groups = collect(con, chat, now)
    if not any(groups.values()):
        return "手上没有单"
    _enqueue(con, message_id, board_text(groups, all_rows), board_card(groups, now, all_rows))
    return ""


def send_hello(con, message_id: Optional[str] = None) -> str:
    """回复这条消息发报到卡；不给消息时私信主人（装好时）。"""
    installed = skills.installed()
    _enqueue(con, message_id or metrics.OWNER, hello_text(installed), hello_card(installed))
    return ""
