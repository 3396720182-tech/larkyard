"""项目档案：每个长期项目一份 md，是唯一的数据源（设计 §5.2、§8.1）。

按行解析、按小节就地改写：认识的行（条目、来源标记、相关工单行）按规则改，不认识的行原样留在所在小节，
缺少的规范小节在渲染时补回。本模块这一层全是纯函数，不读写文件、不碰数据库。
"""
from __future__ import annotations

import os
import re
import tempfile
import time
import unicodedata
from collections import OrderedDict
from pathlib import Path
from typing import Callable, Dict, List, Optional, Tuple

from . import config, host, paradigms
from .core import TicketError

BRIEF_MAX = 2048          # 任务卡里档案摘要的上限（字节）
STATUS_MAX_LINES = 40     # 「现状」最多几行
HISTORY_KEEP = 5          # 「现状历史」留几版
TIDY_DECISIONS = 40       # 有效决定超过这么多条时提示整理
TIDY_BYTES = 32 * 1024    # 档案超过这么大时提示整理
BRIEF_BANS = 600          # 摘要里各部分的上限（字节）：禁区最多这么多
BRIEF_STATUS = 900        # 现状最多这么多（整行截断）；剩下的全给决定
BRIEF_DECISIONS_MIN = 3   # 决定至少放最新的这么多条
BRIEF_DECISION_LINE = 120 # 每条决定在摘要里最多这么多字节

MAGIC = "<!-- larkyard-project 1 -->"
SECTIONS = ("现状", "禁区", "已定的决定", "待办", "相关工单", "现状历史")
_KIND_SECTION = {"D": "已定的决定", "X": "禁区"}
CUT = "…（全文见档案）"

# 结果.md 里三个固定小节的写法：worker 提示和 ready 检查共用这一份（任务卡的档案摘要只指向 worker 提示）
RESULT_FORMAT = """## 本单决定
- <决定> —— <为什么>
- 推翻 D7：<原因>
- 无

## 禁区
- <新的禁区>
- 解除 X3：<原因>
- 无

## 项目现状
基于档案版本：<n>
<不超过 40 行，整段替换档案里的现状>"""

_TITLE_RE = re.compile(r"^# 项目档案：(?P<name>.+)$")
_HEAD_RE = re.compile(r"^- (?P<key>关键词|目录|版本|已用编号|最近合并)：(?P<val>.*)$")
_SECTION_RE = re.compile(r"^## (?P<title>.+)$")
_ENTRY_RE = re.compile(r"^- (?P<id>[DX]\d+) (?P<body>.*)$")
_SRC_RE = re.compile(r"（(?P<src>T\d{4,})\s(?P<date>\d{4}-\d{2}-\d{2})(?:；(?P<retired>.*))?）$")
_RETIRED_RE = re.compile(r"^已被 (?P<by>T\d{4,}) (?:推翻|解除)(?:：|$)")
_MARK_RE = re.compile(r"^<!-- 来源 (?P<src>\S+)(?: (?P<date>\d{4}-\d{2}-\d{2}))? -->$")
_TICKET_RE = re.compile(r"^- (?P<tid>T\d{4,}) ")


# ---------- 解析和渲染 ----------

def _split_list(val: str) -> List[str]:
    items = [x.strip() for x in re.split(r"[、,，]", val)]
    items = [x for x in items if x]
    return [] if items == ["无"] else items


def _strip_blank(lines: List[str]) -> List[str]:
    lo, hi = 0, len(lines)
    while lo < hi and not lines[lo].strip():
        lo += 1
    while hi > lo and not lines[hi - 1].strip():
        hi -= 1
    return lines[lo:hi]


def parse(text: str) -> dict:
    """档案文本 → {name, keywords, dirs, version, used, sections, head_extra}。不是档案时抛 ValueError。

    used 是各类编号的最高水位（{"D": n, "X": m}），只增不减，保证编号不复用；
    没有「- 已用编号」行的手写档案按已有条目的最大编号推出来。
    """
    lines = text.splitlines()
    first = next((i for i, l in enumerate(lines) if l.strip()), None)
    m = _TITLE_RE.match(lines[first].strip()) if first is not None else None
    if not m:
        raise ValueError("不是项目档案：第一行应是「# 项目档案：<名>」")
    a: dict = {"name": m.group("name").strip(), "keywords": [], "dirs": [], "version": None,
               "used": {"D": 0, "X": 0}, "sections": OrderedDict(), "head_extra": [], "last_merge": None}
    i = first + 1
    while i < len(lines) and not _SECTION_RE.match(lines[i]):
        line = lines[i]
        h = _HEAD_RE.match(line)
        if h and h.group("key") == "版本":
            try:
                a["version"] = int(h.group("val").strip())
            except ValueError:
                raise ValueError("项目档案的版本号不是整数") from None
        elif h and h.group("key") == "最近合并":
            a["last_merge"] = h.group("val").strip() or None
        elif h and h.group("key") == "已用编号":
            for kind, n in re.findall(r"([DX])(\d+)", h.group("val")):
                a["used"][kind] = int(n)
        elif h:
            a["keywords" if h.group("key") == "关键词" else "dirs"] = _split_list(h.group("val"))
        elif line.strip() and line.strip() != MAGIC:
            a["head_extra"].append(line)
        i += 1
    if a["version"] is None:
        raise ValueError("项目档案缺少「- 版本：<n>」")
    title: Optional[str] = None
    body: List[str] = []
    for line in lines[i:]:
        s = _SECTION_RE.match(line)
        if s and s.group("title").strip():
            if title is not None:
                a["sections"].setdefault(title, []).extend(_strip_blank(body))
            title, body = s.group("title").strip(), []
        else:
            body.append(line)
    if title is not None:
        a["sections"].setdefault(title, []).extend(_strip_blank(body))
    for kind in a["used"]:
        a["used"][kind] = max([a["used"][kind]] + [int(e["id"][1:]) for e in entries(a, kind)])
    return a


def _ordered_sections(sections: Dict[str, List[str]]) -> "OrderedDict[str, List[str]]":
    """保留已有小节（含手写的）的顺序；缺少的规范小节插到下一个在场的规范小节前面，没有就放末尾。"""
    out = OrderedDict((k, list(v)) for k, v in sections.items())
    for idx, name in enumerate(SECTIONS):
        if name in out:
            continue
        after = next((n for n in SECTIONS[idx + 1:] if n in out), None)
        items = list(out.items())
        pos = [k for k, _ in items].index(after) if after else len(items)
        items.insert(pos, (name, []))
        out = OrderedDict(items)
    return out


def render(a: dict) -> str:
    head = ["# 项目档案：%s" % a["name"], MAGIC,
            "- 关键词：%s" % ("、".join(a["keywords"]) or "无"),
            "- 目录：%s" % ("、".join(a["dirs"]) or "无"),
            "- 版本：%d" % a["version"]]
    used = a.get("used") or {}
    head += ["- 已用编号：D%d X%d" % (used.get("D", 0), used.get("X", 0))]
    if a.get("last_merge"):
        head.append("- 最近合并：%s" % a["last_merge"])  # 最近一次 ready 合并的工单：它自己的追问轮不算「被别的单改过」
    head += list(a.get("head_extra") or [])
    blocks = ["\n".join(head)]
    for title, lines in _ordered_sections(a["sections"]).items():
        blocks.append("\n".join(["## " + title] + lines))
    return "\n\n".join(blocks) + "\n"


def new_archive(name: str, keywords: List[str], dirs: List[str]) -> str:
    return render({"name": name, "keywords": list(keywords), "dirs": list(dirs), "version": 1,
                   "used": {"D": 0, "X": 0}, "sections": OrderedDict((s, []) for s in SECTIONS)})


# ---------- 条目 ----------

def _parse_entry(line: str) -> Optional[dict]:
    m = _ENTRY_RE.match(line)
    if not m:
        return None
    body = m.group("body")
    src = date = retired = by = None
    text = body
    # 取最靠右、能匹配到行尾的「（Txxxx 日期…）」：正文和原因里都可能有括号
    for pos in range(len(body) - 1, -1, -1):
        if body[pos] != "（":
            continue
        s = _SRC_RE.fullmatch(body, pos)
        if s:
            src, date, retired = s.group("src"), s.group("date"), s.group("retired")
            text = body[:pos]
            break
    text = text.strip()
    if retired is not None:
        r = _RETIRED_RE.match(retired)
        by = r.group("by") if r else None
        if len(text) >= 4 and text.startswith("~~") and text.endswith("~~"):
            text = text[2:-2].strip()
    return {"id": m.group("id"), "text": text, "src": src, "date": date,
            "retired": retired, "retired_by": by}


def _format_entry(e: dict) -> str:
    text = "~~%s~~" % e["text"] if e["retired"] else e["text"]
    tail = "；" + e["retired"] if e["retired"] else ""
    return "- %s %s（%s %s%s）" % (e["id"], text, e["src"], e["date"], tail)


def entries(a: dict, kind: str) -> List[dict]:
    """「已定的决定」（kind="D"）或「禁区」（kind="X"）里的条目，按出现顺序。"""
    out = []
    for line in a["sections"].get(_KIND_SECTION[kind], []):
        e = _parse_entry(line)
        if e and e["id"][0] == kind:
            out.append(e)
    return out


def _one_line(s: str) -> str:
    return " ".join(str(s).split())


def _append_entries(a: dict, kind: str, texts: List[str], tid: str, today: str) -> None:
    lines = a["sections"].setdefault(_KIND_SECTION[kind], [])
    have = entries(a, kind)
    seen = {e["text"] for e in have if e["src"] == tid}
    n = max([a["used"][kind]] + [int(e["id"][1:]) for e in have])
    for t in texts:
        t = _one_line(t)
        if not t or t in seen:
            continue
        n += 1
        seen.add(t)
        lines.append(_format_entry({"id": "%s%d" % (kind, n), "text": t, "src": tid,
                                    "date": today, "retired": None}))
    a["used"][kind] = n


def _retire(a: dict, kind: str, targets: List[Tuple[str, str]], tid: str, verb: str) -> None:
    """给条目加删除线；编号不存在、已经失效、或者没有来源的条目跳过（编号是否存在由 ready 检查把关）。"""
    lines = a["sections"].get(_KIND_SECTION[kind], [])
    for ident, reason in targets:
        ident = str(ident).strip().upper()
        for i, line in enumerate(lines):
            e = _parse_entry(line)
            if not e or e["id"] != ident or e["retired"] or not e["src"]:
                continue
            reason = _one_line(reason)
            e["retired"] = "已被 %s %s%s" % (tid, verb, "：" + reason if reason else "")
            lines[i] = _format_entry(e)
            break


# ---------- 现状和历史 ----------

def _blocks(lines: List[str]) -> Tuple[List[str], List[Tuple[Optional[str], List[str]]]]:
    """按来源标记切块：返回（第一个标记之前的手写行，[(来源, 含标记的块)]）。"""
    pre: List[str] = []
    blocks: List[Tuple[Optional[str], List[str]]] = []
    for line in lines:
        m = _MARK_RE.match(line)
        if m:
            blocks.append((m.group("src"), [line]))
        elif blocks:
            blocks[-1][1].append(line)
        else:
            pre.append(line)
    return pre, [(src, _strip_blank(b)) for src, b in blocks]


def _join_blocks(pre: List[str], blocks: List[List[str]]) -> List[str]:
    out = list(pre)
    for b in blocks:
        if out:
            out.append("")
        out.extend(b)
    return out


def _clean_status(status: Optional[str]) -> Optional[List[str]]:
    if status is None:
        return None
    lines = _strip_blank(str(status).splitlines())
    if not lines or [l.strip() for l in lines] in (["无"], ["- 无"]):
        return None
    # 现状正文里不能出现会被当成小节标题或来源标记的行
    lines = [" " + l if _SECTION_RE.match(l) or _MARK_RE.match(l) else l for l in lines]
    return lines[:STATUS_MAX_LINES]


def _set_status(a: dict, tid: str, today: str, body: List[str]) -> None:
    secs = a["sections"]
    cur = _strip_blank(secs.get("现状", []))
    new = ["<!-- 来源 %s %s -->" % (tid, today)] + body
    m = _MARK_RE.match(cur[0]) if cur else None
    if m and m.group("src") == tid:  # 同一张单再合并一次：就地替换，不进历史
        secs["现状"] = new
        return
    pre, blocks = _blocks(secs.get("现状历史", []))
    # 旧单重新合并时：历史里它自己的旧版和即将压进去的那一版的旧副本都去掉，免得重复
    drop = {tid, m.group("src") if m else None} - {None}
    blocks = [(src, b) for src, b in blocks if src not in drop]
    if cur:
        if not m:  # 手写、没有来源标记的现状进历史时补一个标记，免得和前后的块粘在一起
            cur = ["<!-- 来源 手写 -->"] + cur
        blocks.insert(0, (None, cur))
    secs["现状历史"] = _join_blocks(pre, [b for _, b in blocks[:HISTORY_KEEP]])
    secs["现状"] = new


# ---------- 合并和撤回 ----------

def _set_ticket_line(a: dict, tid: str, line: Optional[str]) -> None:
    lines = a["sections"].setdefault("相关工单", [])
    out, done = [], False
    for l in lines:
        m = _TICKET_RE.match(l)
        if m and m.group("tid") == tid:
            if line is not None and not done:
                out.append(line)
                done = True
            continue
        out.append(l)
    if line is not None and not done:
        out.append(line)
    a["sections"]["相关工单"] = out


def _has_ticket_line(a: dict, tid: str) -> bool:
    return any((m := _TICKET_RE.match(l)) and m.group("tid") == tid for l in a["sections"].get("相关工单", []))


def merge(text: str, *, tid: str, title: str, outcome: str, result_path: str,
          sections: dict, today: str, mark_last: bool = True) -> str:
    """把一张单的结果并进档案。sections 的形状见 parse_result：decisions / overturn / bans / lift / status。
    mark_last=False：不把这张单记成「最近合并」（改归属时并入的结果.md 是对着原项目写的，不能借此跳过版本检查）。"""
    a = parse(text)
    line = "- %s %s：%s（%s）" % (tid, _one_line(title), outcome, _one_line(result_path))
    if outcome != "ready":
        # 失败 / 放弃只在这张单还没有相关工单行时补一行（不覆盖之前的 ready 行），不动版本：否则会让项目里所有在跑的单白白过期
        if not _has_ticket_line(a, tid):
            _set_ticket_line(a, tid, line)
        return render(a)
    _set_ticket_line(a, tid, line)
    a["version"] += 1
    if mark_last:
        a["last_merge"] = tid
    decisions = ["%s —— %s" % (_one_line(d), _one_line(w)) if _one_line(w) else _one_line(d)
                 for d, w in sections.get("decisions") or []]
    _append_entries(a, "D", decisions, tid, today)
    _retire(a, "D", sections.get("overturn") or [], tid, "推翻")
    _append_entries(a, "X", list(sections.get("bans") or []), tid, today)
    _retire(a, "X", sections.get("lift") or [], tid, "解除")
    body = _clean_status(sections.get("status"))
    if body:
        _set_status(a, tid, today, body)
    return render(a)


def revert(text: str, tid: str) -> str:
    """撤掉一张单写进档案的一切：它的条目、它做的推翻 / 解除、它写的现状、它的相关工单行。"""
    a = parse(text)
    a["version"] += 1
    secs = a["sections"]
    for kind, name in _KIND_SECTION.items():
        out = []
        for line in secs.get(name, []):
            e = _parse_entry(line)
            if e and e["id"][0] == kind and e["src"] == tid:
                continue
            if e and e["id"][0] == kind and e["retired_by"] == tid:
                e["retired"] = None
                line = _format_entry(e)
            out.append(line)
        secs[name] = out
    pre, blocks = _blocks(secs.get("现状历史", []))
    blocks = [(src, b) for src, b in blocks if src != tid]
    cur = _strip_blank(secs.get("现状", []))
    m = _MARK_RE.match(cur[0]) if cur else None
    if m and m.group("src") == tid:
        secs["现状"] = blocks.pop(0)[1] if blocks else []
    secs["现状历史"] = _join_blocks(pre, [b for _, b in blocks])
    _set_ticket_line(a, tid, None)
    if a.get("last_merge") == tid:
        a["last_merge"] = None
    return render(a)


# ---------- 结果.md 的三个小节和 ready 检查 ----------

RESULT_SECTIONS = ("本单决定", "禁区", "项目现状")
_VERSION_LINE_RE = re.compile(r"^基于档案版本\s*[：:]\s*(?P<n>\d+)\s*$")
_ACT_RE = re.compile(r"^(?P<verb>推翻|解除)\s*(?P<id>[DXdx]\d+)\s*(?:[：:]\s*(?P<why>.*))?$")


def _bullets(lines: List[str]) -> List[str]:
    out = []
    for l in lines:
        l = l.strip()
        if l.startswith("- ") and l[2:].strip() and l[2:].strip() != "无":
            out.append(l[2:].strip())
    return out


def parse_result(text: str) -> dict:
    """结果.md 里的「本单决定」「禁区」「项目现状」→ merge 要的 sections 字典，外加 base_version 和 missing。

    「- 无」和只有标题没有条目都算在场且为空；只有找不到标题才算缺。
    """
    found: Dict[str, List[str]] = {}
    cur: Optional[str] = None
    for line in text.splitlines():
        s = _SECTION_RE.match(line)
        if s:
            title = s.group("title").strip()
            cur = title if title in RESULT_SECTIONS else None
            if cur:
                found.setdefault(cur, [])
        elif cur:
            found[cur].append(line)
    r: dict = {"decisions": [], "overturn": [], "bans": [], "lift": [], "status": None, "bad_acts": [],
               "base_version": None, "missing": [n for n in RESULT_SECTIONS if n not in found]}

    def act(b: str) -> bool:
        """「推翻 D<n>」「解除 X<n>」写在哪个小节都认，按编号前缀分流；动词和前缀对不上的记进 bad_acts（ready 检查报错，合并时丢掉）。"""
        m = _ACT_RE.match(b)
        if not m:
            return False
        ident, verb = m.group("id").upper(), m.group("verb")
        if (verb, ident[0]) == ("推翻", "D"):
            r["overturn"].append((ident, (m.group("why") or "").strip()))
        elif (verb, ident[0]) == ("解除", "X"):
            r["lift"].append((ident, (m.group("why") or "").strip()))
        else:
            r["bad_acts"].append("%s %s" % (verb, ident))
        return True

    for b in _bullets(found.get("本单决定", [])):
        if not act(b):
            what, sep, why = b.partition(" —— ")
            r["decisions"].append((what.strip(), why.strip() if sep else ""))
    for b in _bullets(found.get("禁区", [])):
        if not act(b):
            r["bans"].append(b)
    body: List[str] = []
    for l in found.get("项目现状", []):
        v = _VERSION_LINE_RE.match(l.strip())
        if v and r["base_version"] is None:
            r["base_version"] = int(v.group("n"))
        else:
            body.append(l)
    body = _strip_blank(body)
    r["_status_lines"] = len(body)
    if body and [l.strip() for l in body] not in (["无"], ["- 无"]):
        r["status"] = "\n".join(body)
    return r


def check_result(result_path: Path, archive_path: Path, ticket_id: Optional[str] = None) -> None:
    """worker 报 ready 前的检查：三个小节齐全、基于最新档案版本、现状不超长、推翻 / 解除的动词和编号对得上、编号存在且不是手写条目。"""
    a = parse(Path(archive_path).read_text(encoding="utf-8"))
    try:
        text = Path(result_path).read_text(encoding="utf-8")
    except FileNotFoundError:
        text = ""
    r = parse_result(text)
    if r["missing"]:
        raise TicketError("属于项目「%s」的工单报 ready 前，结果.md 要有「本单决定」「禁区」「项目现状」三个小节"
                          "（没有内容就写「- 无」）。缺：%s。写法见 worker 提示里的「项目档案」。"
                          % (a["name"], "、".join(r["missing"])))
    n, m = a["version"], r["base_version"]
    if m is None:
        raise TicketError("「项目现状」第一行要写「基于档案版本：<n>」（当前档案版本 %d）。" % n)
    if m != n and not (ticket_id and a.get("last_merge") == ticket_id):  # 版本是被自己上一次 ready 抬高的：不算过期
        raise TicketError("项目档案在你开工后已更新到版本 %d（你基于版本 %d）：重新读 %s，按新现状重写「项目现状」，"
                          "第一行改成「基于档案版本：%d」，然后再报 ready。" % (n, m, archive_path, n))
    if r["_status_lines"] > STATUS_MAX_LINES:
        raise TicketError("「项目现状」超过 %d 行，精简后再报。" % STATUS_MAX_LINES)
    for ba in r["bad_acts"]:
        verb, ident = ba.split(" ", 1)
        right = "解除 %s" % ident if verb == "推翻" else "推翻 %s" % ident
        raise TicketError("「%s」写错了：推翻只用于决定（D 编号），解除只用于禁区（X 编号）；%s 要写成「%s：<原因>」。"
                          % (ba, ident, right))
    have = {k: {e["id"]: e for e in entries(a, k)} for k in ("D", "X")}
    targets = [i for i, _ in r["overturn"]] + [i for i, _ in r["lift"]]
    bad = [i for i in targets if i not in have[i[0]]]
    if bad:
        raise TicketError("「推翻 <id>」/「解除 <id>」的编号在档案里不存在：%s。" % "、".join(bad))
    for i in targets:
        if not have[i[0]][i]["src"]:  # 手写条目没有出处，合并时没法标注，也没法撤回
            raise TicketError("%s 是手写条目，不能用编号推翻/解除；请用户直接改档案" % i)


# ---------- 任务卡摘要 ----------

def brief(text: str, archive_path: str) -> str:
    """任务卡里的「项目档案」一节：有效禁区（≤BRIEF_BANS）> 现状（≤BRIEF_STATUS）> 最近的有效决定（剩下的，至少 3 条），总长不超过 BRIEF_MAX 字节。"""
    a = parse(text)
    v = a["version"]
    head = "## 项目档案：%s（背景，不是需求；和用户原话冲突时以原话为准）\n版本：%d\n" % (a["name"], v)
    n_tickets = sum(1 for l in a["sections"].get("相关工单", []) if _TICKET_RE.match(l))
    # 三个小节的写法（RESULT_FORMAT）在 worker 系统提示的「项目档案」一节里，这里只指过去，省下的字节给现状
    foot = ("\n档案全文：%s（相关工单 %d 张；细节自己读，档案由 ticketd 合并，不要直接改）\n"
            "报 ready 前在结果.md 写「本单决定」「禁区」「项目现状」三个小节（写法见系统提示里的「项目档案」），"
            "「项目现状」第一行写「基于档案版本：%d」"
            % (archive_path, n_tickets, v))

    def short(e: dict) -> str:  # 摘要里只带出处工单号，日期留在全文里
        return "- %s %s（%s）" % (e["id"], e["text"], e["src"]) if e["src"] else "- %s %s" % (e["id"], e["text"])

    bans = []  # 有效禁区；手写、没有编号的「- 」行也算（只是不能按编号解除）
    for line in a["sections"].get("禁区", []):
        e = _parse_entry(line)
        if e and e["id"][0] == "X":
            if not e["retired"]:
                bans.append(short(e))
        elif line.startswith("- ") and line[2:].strip():
            bans.append(line.strip())
    cur = _strip_blank(a["sections"].get("现状", []))
    m = _MARK_RE.match(cur[0]) if cur else None
    status = cur[1:] if m else cur
    status_title = "### 现状"
    if m:
        status_title += "（来源 %s）" % " ".join(x for x in (m.group("src"), m.group("date")) if x)
    decs = [e for e in entries(a, "D") if not e["retired"]]
    decs.sort(key=lambda e: int(e["id"][1:]), reverse=True)
    dec_title = "### 最近的决定（新的在前）"
    dec_lines = [_clip(short(e), BRIEF_DECISION_LINE) for e in decs]

    avail = BRIEF_MAX - _nbytes(head + foot)
    ban_part = _fit("### 禁区（不要做）", bans, min(BRIEF_BANS, avail))
    keep = dec_lines[:BRIEF_DECISIONS_MIN]
    reserve = _cost([dec_title] + keep + ([CUT] if len(dec_lines) > len(keep) else [])) if dec_lines else 0
    status_part = _fit(status_title, status, max(0, min(BRIEF_STATUS, avail - _cost(ban_part) - reserve)))
    dec_part = _fit(dec_title, dec_lines, avail - _cost(ban_part) - _cost(status_part),
                    keep=BRIEF_DECISIONS_MIN)
    body = ban_part + status_part + dec_part
    return head + "".join(l + "\n" for l in body) + foot


def _nbytes(s: str) -> int:
    return len(s.encode("utf-8"))


def _cost(lines: List[str]) -> int:
    return sum(_nbytes(l) + 1 for l in lines)


def _clip(line: str, limit: int) -> str:
    if _nbytes(line) <= limit:
        return line
    while line and _nbytes(line + "…") > limit:
        line = line[:-1]
    return line + "…"


def _fit(title: str, lines: List[str], budget: int, keep: int = 0) -> List[str]:
    """小节标题 + 整行，总字节不超过 budget；放不下时截断并以 CUT 结尾。前 keep 行无论如何都放。"""
    if not lines:
        return []
    if _cost([title] + lines) <= budget:
        return [title] + lines
    out = [title] + lines[:keep]
    room = budget - _cost(out) - _cost([CUT])
    for line in lines[keep:]:
        if _cost([line]) > room:
            break
        out.append(line)
        room -= _cost([line])
    if len(out) == 1 and room < 0:  # 连一行加截断标记都放不下：整节不放
        return []
    return out + [CUT]


# ---------- 登记、匹配、文件读写 ----------

NAME_RE = re.compile(r"[^\s/\\.][^/\\\x00-\x1f]{0,39}")  # 用 fullmatch
ARCHIVE_FILE = "档案.md"


def archive_path(name: str) -> Path:
    if not isinstance(name, str) or not NAME_RE.fullmatch(name):
        raise TicketError("项目名不合法：%r" % (name,))
    bad = host.filename_problem(name)
    if bad:
        raise TicketError("项目名不合法：%r（%s）" % (name, bad))
    return config.projects_dir() / name / ARCHIVE_FILE


def _info(path: Path, a: dict) -> dict:
    return {"name": a["name"], "keywords": a["keywords"], "dirs": a["dirs"], "version": a["version"],
            "path": path}


def all_projects() -> List[dict]:
    """projects_dir()/*/档案.md 里能解析的项目，按名字排序；解析不了的跳过。"""
    root = config.projects_dir()
    out = []
    try:
        files = sorted(root.glob("*/" + ARCHIVE_FILE))
    except OSError:
        return []
    for f in files:
        try:
            a = parse(f.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, ValueError):
            continue
        if a["name"] != f.parent.name:  # 目录名和标题名对不上：按目录名找不到档案，不登记
            continue
        out.append(_info(f, a))
    return sorted(out, key=lambda p: p["name"])


def _write_atomic(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".档案-", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(text)
        host.replace(tmp, str(path))  # Windows 上目标正被打开时稍等重试
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def _check_name(name: str) -> None:
    if not isinstance(name, str) or not NAME_RE.fullmatch(name) or name == "none":
        raise TicketError("项目名不合法：%r（不能为空、不能以 . 或空白开头、不能含 / \\、最多 40 个字符）" % name)
    bad = host.filename_problem(name)
    if bad:
        raise TicketError("项目名不合法：%r（%s）" % (name, bad))


def create(name: str, keywords: List[str], dirs: List[str]) -> Path:
    _check_name(name)
    kws = [k.strip() for k in keywords]
    if not kws:
        raise TicketError("至少要一个关键词：--keyword K")
    for k in kws:
        if len(k) < 2:
            raise TicketError("关键词太短（至少 2 个字符）：%r" % k)
    resolved = []
    for d in dirs:
        p = Path(d).expanduser()
        if not p.is_absolute():
            raise TicketError("项目目录必须是绝对路径：%s" % d)
        if not p.is_dir():
            raise TicketError("项目目录不存在：%s" % p)
        resolved.append(str(p.resolve()))
    path = archive_path(name)
    if path.exists():
        raise TicketError("项目「%s」已存在" % name)
    _write_atomic(path, new_archive(name, kws, resolved))
    return path


def write_archive(con, name: str, fn: Callable[[str], str]) -> str:
    """调用方不能已经在 db.tx 里（BEGIN IMMEDIATE 不嵌套）。在数据库事务里读出、改写、原子替换档案，返回新文本；守护进程和 CLI 靠这个串行。"""
    from . import db
    path = archive_path(name)
    with db.tx(con):
        try:
            text = path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            raise TicketError("没有项目「%s」：先 ticket project new %s --keyword …" % (name, name))
        new = fn(text)
        _write_atomic(path, new)
    return new


def import_archive(con, name: str, src: str, replace: bool = False) -> Path:
    """从文件导入档案：标题里的名字必须和 <名> 一致；已有项目要 replace。"""
    _check_name(name)
    try:
        text = Path(src).read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as e:
        raise TicketError("读不了 %s：%s" % (src, e))
    try:
        a = parse(text)
    except ValueError as e:
        raise TicketError("档案不合格：%s" % e)
    if a["name"] != name:
        raise TicketError("档案标题里的名字是「%s」，和 %s 不一致" % (a["name"], name))
    path = archive_path(name)
    from . import db
    with db.tx(con):
        if path.exists() and not replace:
            raise TicketError("项目「%s」已存在；要覆盖加 --replace" % name)
        try:
            old = parse(path.read_text(encoding="utf-8")) if path.exists() else None
        except (OSError, UnicodeDecodeError, ValueError):
            old = None  # 旧档案读不了或已损坏：照草稿写
        if old is not None:
            # 覆盖时版本和已用编号只增不减：在跑的单不会误以为没过期，新条目也不会拿到旧号
            a["version"] = max(old["version"], a["version"]) + 1
            a["used"] = {k: max(old["used"].get(k, 0), a["used"].get(k, 0)) for k in ("D", "X")}
            text = render(a)
        _write_atomic(path, text)
    return path


def _norm(s: str) -> str:
    return unicodedata.normalize("NFKC", s).lower()


def _under(p: str, d: str) -> bool:
    try:
        pp, dp = Path(p).expanduser().resolve().parts, Path(d).expanduser().resolve().parts
    except (OSError, RuntimeError):
        return False
    return len(pp) >= len(dp) and pp[:len(dp)] == dp


def resolve(arg: Optional[str], title: str, request: str, note: Optional[str],
            grants: List[str]) -> Tuple[Optional[str], List[str]]:
    """（归入的项目，平局时的候选）。得分 = 命中关键词数 + 10 × 落在项目目录里的授权数。"""
    if arg == "none":
        return None, []
    if arg:
        if not NAME_RE.fullmatch(arg) or not archive_path(arg).is_file():
            raise TicketError("没有项目「%s」：先 ticket project new %s --keyword …" % (arg, arg))
        return arg, []
    text = _norm(" ".join(x for x in (title, request, note) if x))
    scores = []
    for p in all_projects():
        s = sum(1 for k in p["keywords"] if paradigms.has_keyword(text, _norm(k)))
        s += 10 * sum(1 for g in grants if any(_under(g, d) for d in p["dirs"]))
        if s > 0:
            scores.append((s, p["name"]))
    if not scores:
        return None, []
    top = max(s for s, _ in scores)
    best = sorted(n for s, n in scores if s == top)
    return (best[0], []) if len(best) == 1 else (None, best)


# ---------- 收尾时自动合并 ----------

RESULT_READ_MAX = 256 * 1024


def _read_result(workdir: str) -> Optional[str]:
    """读工单目录下的结果.md：不跟随链接、最多 256KB；不存在返回 None，超大或读不了抛异常。"""
    from . import safefs
    fd = safefs.open_read_under(workdir, "结果.md")
    if fd is None:
        return None
    try:
        data = safefs.read_at(fd, 0, RESULT_READ_MAX + 1)
    finally:
        os.close(fd)
    if len(data) > RESULT_READ_MAX:
        raise ValueError("结果.md 超过 %dKB" % (RESULT_READ_MAX // 1024))
    return data.decode("utf-8")


def _status_blocked(con, ticket_id: str, text: str, base: Optional[int]) -> Optional[str]:
    """ready 合并时能不能整段替换现状：结果.md 基于当前版本、或者当前版本是本单上一次 ready 抬高的，才能替换。
    改归属后新项目的摘要还没送到 worker（结果.md 是对着旧项目写的）一律不替换——两个档案的版本号可能碰巧相同。
    能替换返回 None，否则返回原因（记进 project_status_skipped）。"""
    from . import core
    if con.execute("SELECT 1 FROM inputs WHERE ticket_id=? AND status='pending' AND kind='project_brief' LIMIT 1",
                   (ticket_id,)).fetchone():
        return "改归属后还没拿到新项目的摘要，结果.md 是对着原来的项目写的"
    a = parse(text)
    if base == a["version"] or a.get("last_merge") == ticket_id:
        return None
    return "基于版本 %s，档案当前版本 %d" % (base if base is not None else "无", a["version"])


def on_final_report(con, ticket_id: str, status: str) -> None:
    """终态汇报之后（事务外）把结果.md 并进所属项目的档案。不抛异常：失败只记 project_merge_failed 事件。
    现状只在 _status_blocked 放行时替换；不放行时决定、禁区、相关工单照常合并，记 project_status_skipped。"""
    from . import core, metrics
    try:
        if status not in ("ready", "failed", "dropped"):
            return
        t = core.get(con, ticket_id)
        name = t["project"] if "project" in t.keys() else None
        if not name:
            return
        parsed: dict = {}
        try:
            text = _read_result(t["workdir"])
            if text is not None:
                parsed = parse_result(text)
        except Exception as e:  # 链接、超大、读不了：照空小节合并，至少更新相关工单行
            metrics.record(con, ticket_id, "project_merge_failed", "读不了结果.md：%s" % e)
        if status == "ready" and (not parsed or parsed.get("missing")):
            metrics.record(con, ticket_id, "project_sections_missing",
                           "、".join(parsed.get("missing") or list(RESULT_SECTIONS)))
        sections = {k: parsed.get(k) for k in ("decisions", "overturn", "bans", "lift", "status")}
        result_path = str(Path(t["workdir"]) / "结果.md")
        today = time.strftime("%Y-%m-%d")
        skipped: List[str] = []

        def fn(text: str) -> str:
            sec = sections
            if status == "ready" and _clean_status(sections.get("status")):
                why = _status_blocked(con, ticket_id, text, parsed.get("base_version"))
                if why:
                    skipped.append(why)
                    sec = dict(sections, status=None)
            return merge(text, tid=ticket_id, title=t["title"], outcome=status,
                         result_path=result_path, sections=sec, today=today)
        write_archive(con, name, fn)
        metrics.record(con, ticket_id, "project_merge", "%s %s" % (name, status))
        for why in skipped:
            metrics.record(con, ticket_id, "project_status_skipped", why)
    except Exception as e:
        metrics.record(con, ticket_id, "project_merge_failed", str(e))


# ---------- 改归属 ----------

def _merge_ready(con, t, name: str) -> None:
    """把一张已报过 ready 的单按它现在的结果.md 并进 name 的档案（结果.md 读不了就按空小节合并）。
    现状从不替换：那是对着原来的项目写的（记 project_status_skipped）；worker 下一次 ready 时对着新档案重写。"""
    from . import metrics
    parsed: dict = {}
    try:
        text = _read_result(t["workdir"])
        if text is not None:
            parsed = parse_result(text)
    except Exception as e:
        metrics.record(con, t["id"], "project_merge_failed", "读不了结果.md：%s" % e)
    sections = {k: parsed.get(k) for k in ("decisions", "overturn", "bans", "lift")}
    today = time.strftime("%Y-%m-%d")
    write_archive(con, name, lambda text: merge(text, tid=t["id"], title=t["title"], outcome="ready",
                                                result_path=str(Path(t["workdir"]) / "结果.md"),
                                                sections=dict(sections, status=None), today=today,
                                                mark_last=False))
    if _clean_status(parsed.get("status")):
        metrics.record(con, t["id"], "project_status_skipped", "改归属合并不写现状：结果.md 是对着原来的项目写的")


def _has_ready(con, ticket_id: str) -> bool:
    return bool(con.execute("SELECT 1 FROM reports WHERE ticket_id=? AND status='ready' LIMIT 1",
                            (ticket_id,)).fetchone())


def _listed_in(name: str, ticket_id: str) -> bool:
    try:
        a = parse(archive_path(name).read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, ValueError, TicketError):
        return False
    return _has_ticket_line(a, ticket_id)


def reassign(con, ticket_id: str, name: Optional[str], by_worker: bool = False) -> str:
    """把一张单改到别的项目（name 为 None = 移出项目）：先从旧档案撤回，再改 tickets.project，已报过 ready 的再并进新档案。
    三步各自一个事务（write_archive 自带 db.tx，不能嵌套）。UPDATE 之后新档案没写成不抛异常：记 project_merge_failed 并在返回文案里说明；
    再执行一次同样的命令，发现已报 ready 的单在新档案里没有相关工单行，就补写。
    by_worker：worker 在沙箱里申请的（core.ingest_spool），事件记 code=worker，用来给 worker 自己改归属的次数封顶。"""
    from . import core, db, metrics
    code = "worker" if by_worker else ""
    t = core.get(con, ticket_id)
    old = t["project"] if "project" in t.keys() else None
    if name is not None:
        _check_name(name)
        if not archive_path(name).is_file():
            raise TicketError("没有项目「%s」：先 ticket project new %s --keyword …" % (name, name))
    if (old or None) == name:
        if not name:
            return "%s 本来就不属于任何项目" % ticket_id
        if _has_ready(con, ticket_id) and not _listed_in(name, ticket_id):
            try:
                _merge_ready(con, t, name)
            except Exception as e:
                metrics.record(con, ticket_id, "project_merge_failed", str(e))
                return "补写失败（%s）；再执行一次同样的命令会重试" % e
            metrics.record(con, ticket_id, "project_set", "补写 %s" % name, code=code)
            return "已补写进项目「%s」的档案" % name
        return "%s 已经在项目「%s」里" % (ticket_id, name)
    if old:
        try:
            write_archive(con, old, lambda text: revert(text, ticket_id))
        except TicketError:
            pass  # 旧档案已经没了：没有可撤的东西
    with db.tx(con):
        con.execute("UPDATE tickets SET project=? WHERE id=?", (name, ticket_id))
        # 下一轮的任务卡带上新项目的摘要（worker.compose_card 渲染时现读档案）；移出项目时只说一声
        core.add_input(con, ticket_id, "project_brief",
                       "本单已从「%s」改到项目「%s」。下面是新项目的档案摘要：之后按它做，报 ready 前的三个小节对着新档案写。"
                       % (old or "无", name) if name else
                       "本单已移出项目「%s」，不再属于任何项目：之后不用写项目档案的三个小节。" % old)
    metrics.record(con, ticket_id, "project_set", "%s → %s" % (old or "无", name or "无"), code=code)
    if name and _has_ready(con, ticket_id):
        try:
            _merge_ready(con, t, name)
        except Exception as e:
            metrics.record(con, ticket_id, "project_merge_failed", str(e))
            return "已把 %s 改到「%s」，但档案没写进去（%s）；再执行一次同样的命令会补上" % (ticket_id, name, e)
    if name:
        return "已把 %s 从「%s」改到「%s」" % (ticket_id, old or "无", name)
    return "已把 %s 移出项目「%s」" % (ticket_id, old)
