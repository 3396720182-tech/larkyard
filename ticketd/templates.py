"""发给飞书的所有文案和卡片（Card 2.0）的拼装。

- worker 可控的文字（摘要、阶段、问题、产物）一律放 plain_text，不经 Markdown 解析。
- 只用实测过的卡片能力（div / hr / button、header 的 title / subtitle / template）。
  例外：结果卡的 img（T0005）、视频块的 interactive_container（T0010）；改了要跑 validate_cards.py。飞书若拒收，发件箱会改发文字兜底。
  改卡片结构后跑 `scripts/validate_cards.py`，用飞书 cardkit 接口校验（不发消息）。
"""
from __future__ import annotations

import re
import time
from pathlib import Path
from typing import List, Optional

# 终态：(emoji, 文字, header 颜色)
FINAL = {
    "ready": ("✅", "完成", "green"),
    "blocked": ("⚠️", "需要你决定", "orange"),
    "waiting": ("⏳", "等待外部条件", "yellow"),
    "failed": ("❌", "失败", "red"),
    "dropped": ("⏭️", "无需处理", "grey"),
}
LABELS = {k: "%s %s" % (e, w) for k, (e, w, _) in FINAL.items()}
LABELS["progress"] = "❓ 有问题问你"

_URL = re.compile(r"^https?://[^\s<>\"]+$")

# 结果卡里直接显示的图片产物。占位元素带 UPLOAD_KEY，由发件箱在发送前上传换成 img_key；
# 换不成的占位换成一行灰字「（图 N 未能显示）」（路径仍在本机文件列表里），所以占位字段永远不会原样发给飞书。
IMAGE_EXTS = (".png", ".jpg", ".jpeg", ".webp", ".gif")
MAX_CARD_IMAGES = 6
UPLOAD_KEY = "ticketd_upload"

# 视频产物（T0010）：飞书卡片没有视频组件，不能内嵌播放。结果卡里放 VIDEO_KEY 占位，发件箱发卡前把视频
# 以用户身份传到云空间拿链接，换成「可点击的封面 + ▶ 播放视频按钮」（点开走飞书云空间的播放器）；
# 上传不成才退回：封面照常显示，视频在卡片之后另发一条视频消息。封面约定：与视频同目录同名的图片。
VIDEO_EXTS = (".mp4",)
COVER_EXTS = (".jpg", ".jpeg", ".png", ".webp")
MAX_VIDEOS = 2
VIDEO_KEY = "ticketd_video"
VIDEO_URL_KEY = "ticketd_video_url"  # 已经传好的云空间链接（封面瞬时失败时记在占位上，重试不再重传视频）


def short(s, n: int = 160) -> str:
    s = " ".join(str(s).split())
    return s if len(s) <= n else s[:n] + "…"


def clip(s, n: int) -> str:
    """和 short 一样截断，但保留换行（多行摘要更好读），并压掉连续空行。"""
    s = re.sub(r"\n\s*\n+", "\n", "\n".join(" ".join(x.split()) for x in str(s).strip().splitlines()))
    return s if len(s) <= n else s[:n] + "…"


def hm(ts: float) -> str:
    return time.strftime("%H:%M", time.localtime(ts))


def dur(sec: float) -> str:
    m = int(sec // 60)
    if m < 1:
        return "不到 1 分钟"
    if m < 60:
        return "%d 分钟" % m
    return "%d 小时 %d 分钟" % (m // 60, m % 60) if m % 60 else "%d 小时" % (m // 60)


def ago(sec: float) -> str:
    return "刚刚" if sec < 60 else dur(sec) + "前"


def nice_path(p: str, workdir: Optional[str] = None) -> str:
    """工单目录里的文件只显示相对路径，家目录换成 ~。"""
    p = str(p)
    if workdir and p.startswith(workdir.rstrip("/") + "/"):
        return p[len(workdir.rstrip("/")) + 1:]
    home = str(Path.home())
    if p == home or p.startswith(home + "/"):
        return "~" + p[len(home):]
    return p


def scope_text(grant_paths: List[str]) -> str:
    return "、".join(nice_path(p) for p in grant_paths) if grant_paths else "仅工单目录"


def goal_text(ack_text: str) -> str:
    """开工句去掉「开工：」前缀，作为卡片上的「目标」。"""
    return re.sub(r"^\s*开工\s*[：:]\s*", "", ack_text or "")


def trail(phases: List[str], done: bool, limit: int = 4) -> str:
    """阶段轨迹：进行中是「✓ 读代码 → ✓ 写代码 → ● 审查」，结束后是「读代码 → 写代码 → 审查」。"""
    if not phases:
        return ""
    shown = [short(p, 15) for p in phases[-limit:]]
    if not done:
        shown = ["✓ " + p for p in shown[:-1]] + ["● " + shown[-1]]
    return ("… → " if len(phases) > limit else "") + " → ".join(shown)


# ---------- 卡片元素 ----------
def text(content: str, size: Optional[str] = None, color: Optional[str] = None) -> dict:
    t = {"tag": "plain_text", "content": content}
    if size:
        t["text_size"] = size
    if color:
        t["text_color"] = color
    return {"tag": "div", "text": t}


def note(content: str, color: str = "grey") -> dict:
    return text(content, size="notation", color=color)


def hr() -> dict:
    return {"tag": "hr"}


def card(summary: str, title: str, subtitle: str, template: str, elements: list) -> dict:
    return {
        "schema": "2.0",
        "config": {"update_multi": True, "summary": {"content": short(summary, 60)}},
        "header": {
            "title": {"tag": "plain_text", "content": short(title, 40)},
            "subtitle": {"tag": "plain_text", "content": subtitle},
            "template": template,
        },
        "body": {"elements": elements},
    }


def title_of(ticket_id: str, title: str) -> str:
    return "%s · %s" % (ticket_id, title)


def video_artifacts(artifacts: List[str]) -> List[str]:
    """产物里的视频。和视频同名的图片都算封面候选：卡片只显示实际用上的那张，其余同名图不单独显示。"""
    return [a for a in artifacts if not _URL.match(a) and a.lower().endswith(VIDEO_EXTS)][:MAX_VIDEOS]


def cover_candidates(video: str) -> List[str]:
    """视频的封面候选：同目录同名、扩展名换成图片（视频-720p.mp4 → 视频-720p.jpg …）。"""
    stem = video[: -len(Path(video).suffix)] if Path(video).suffix else video
    return [stem + e for e in COVER_EXTS]


def image_artifacts(artifacts: List[str]) -> List[str]:
    """卡片里直接显示的图片；已作为视频封面显示的同名图不再重复。"""
    covers = {c.lower() for v in video_artifacts(artifacts) for c in cover_candidates(v)}  # macOS 文件名不分大小写
    return [a for a in artifacts if not _URL.match(a) and a.lower().endswith(IMAGE_EXTS)
            and a.lower() not in covers][:MAX_CARD_IMAGES]


_SENTENCE_END = re.compile(r"[。！？!?；;\n]")

# 卡片正文只放「结论 + 需要你做的那一步」（T0057）：worker 的补充说明、问题写长了或带了代码 / 命令 / 路径，
# 卡片上只露第一句，全文收进默认收起的「详情」，技术细节以结果文档为准。
DETAIL_MAX = 80        # 结论之外的补充（最多一句）直接显示的上限
ASK_MAX = 120          # 「需要你」直接显示的上限（最多两句）
_CODE = re.compile(
    r"```"                                              # 代码块
    r"|`[^`\n]+`"                                      # 行内代码
    r"|(?:^|\s)--[A-Za-z]"                              # 命令行参数
    r"|^\s*[$#>] \S"                                    # 命令提示符开头的行
    r"|(?<![0-9A-Za-z])(?=[0-9a-f]*[0-9])(?=[0-9a-f]*[a-f])[0-9a-f]{7,40}(?![0-9A-Za-z])",  # 提交号
    re.M)
_PATH = re.compile(
    r"(?:^|[\s(（：:「“\"'=])(?:~|\.{1,2})?/[^\s/]+/"                        # /Users/…、~/x/、./a/；网址的 // 不算
    r"|(?<![\w/.:])[A-Za-z0-9_.-]+/[A-Za-z0-9_./-]*\.[A-Za-z]{1,5}(?![A-Za-z])")  # src/auth/login.ts
_FENCED = re.compile(r"```.*?(?:```|$)", re.S)
_FULL_STOP = re.compile(r"[。！？!?\n]")


def technical(s: str, paths: bool = True) -> bool:
    """是不是带了代码、命令、路径这类技术细节（这些该写进结果文档，不进卡片正文）。
    paths=False 时路径不算：「需要你」里要授权的目录本身就是问题的一部分。"""
    s = str(s or "")
    return bool(_CODE.search(s) or (paths and _PATH.search(s)))


def _sentences(s: str) -> List[str]:
    return [x for x in (p.strip() for p in re.split(r"(?<=[。！？!?\n])", s)) if x]


def prose(s: str) -> str:
    """去掉代码块后的文字（代码块之外一句话都没有时为空串）。"""
    return _FENCED.sub(" ", str(s or "")).strip()


def brief(s, limit: int, max_sentences: int = 2, paths: bool = True):
    """卡片正文里显示的短版，返回 (显示的文字, 是否有内容被收起)。
    短（≤limit 字、≤max_sentences 句）且不含代码 / 命令（paths=True 时还有路径）：原样显示；
    否则只显示去掉代码块后的第一句，超长截断，全文由调用方放进收起的详情。"""
    s = clip(s, 1200)
    if len(s) <= limit and len(_sentences(s)) <= max_sentences and not technical(s, paths):
        return s, False
    first = prose(s) or "（内容是代码，见下方「详情」）"
    m = _FULL_STOP.search(first)
    if m:
        first = first[:m.end()].strip()
    shown = short(first, limit)
    return shown, shown != s


def _has_docs(artifacts: List[str]) -> bool:
    from .publish import DOC_TYPES  # publish 依赖发件箱，发件箱依赖本模块：用到时再导入
    return any(not _URL.match(a) and Path(a).suffix.lower() in DOC_TYPES for a in artifacts)


def split_summary(summary: str):
    """摘要拆成「结论」（第一句，卡片里放大显示）和「细节」（其余，正常字号）。"""
    s = clip(summary, 1200)
    m = _SENTENCE_END.search(s)
    if not m or m.start() > 120:
        return (s, "") if len(s) <= 120 else (short(s, 60), s)
    head = s[:m.start()].strip()
    rest = s[m.end():].strip()
    return (head or s, rest) if head else (s, "")


def callout(label: str, body: str, color: str) -> dict:
    """浅色底的提示块（需要你做的事）。"""
    return {"tag": "column_set", "flex_mode": "none", "columns": [{
        "tag": "column", "width": "weighted", "weight": 1, "background_style": color + "-50",
        "padding": "8px 12px 8px 12px", "vertical_spacing": "4px",
        "elements": [text(label, size="notation", color=color), text(body)]}]}


def _img(path: str, name: str, **extra) -> dict:
    return dict({"tag": "img", "img_key": "", UPLOAD_KEY: path, "alt": {"tag": "plain_text", "content": name}}, **extra)


def _badge(n: int) -> dict:
    """图下方居中的圆形编号（内容是我们自己生成的数字，不含 worker 文字，可以用 markdown）。"""
    return {"tag": "markdown", "content": "<number_tag>%d</number_tag>" % n, "text_align": "center"}


def image_grid(paths: List[str], grid: bool = False) -> list:
    """画廊：单张图做主图（不裁剪、圆角、可点开放大）；多张图两列网格，每张不裁剪、下面一个圆形编号，
    方便回复「选 2」；奇数张补空列保持等宽。grid=True（卡里已经有视频做主角）时，图片作为三列小缩略图跟在后面。"""
    if grid:
        cols = [{"tag": "column", "width": "weighted", "weight": 1,
                 "elements": [_img(pth, short(Path(pth).name, 60), scale_type="crop_center", corner_radius="6px")]}
                for pth in paths[:3]]
        while len(cols) < 3:
            cols.append({"tag": "column", "width": "weighted", "weight": 1, "elements": []})
        return [{"tag": "column_set", "flex_mode": "none", "horizontal_spacing": "8px", "columns": cols}]
    if len(paths) == 1:
        return [_img(paths[0], short(Path(paths[0]).name, 60), scale_type="fit_horizontal", corner_radius="8px")]
    rows = []
    for i in range(0, len(paths), 2):
        cols = []
        for j, pth in enumerate(paths[i:i + 2], start=i + 1):
            cols.append({"tag": "column", "width": "weighted", "weight": 1, "vertical_spacing": "4px",
                         "elements": [_img(pth, "图 %d" % j, scale_type="fit_horizontal", corner_radius="6px"),
                                      _badge(j)]})
        if len(cols) == 1:
            cols.append({"tag": "column", "width": "weighted", "weight": 1, "elements": []})
        rows.append({"tag": "column_set", "flex_mode": "none", "horizontal_spacing": "8px", "columns": cols})
    return rows


def details_panel(rest: str, files: List[str], workdir: Optional[str], ask: str = "", docs: bool = False) -> dict:
    """收起的「详情」：摘要里结论以外的话、收起的完整问题 + 本机文件路径（在飞书里点不开，只给需要时看）。
    docs=True（有稿子会变成文档按钮）时标题提示完整内容见文档。"""
    els = []
    if rest:
        els.append(text(rest))
    if ask:
        els.append(text("👉 需要你（完整说明）：\n" + ask))
    if files:
        els.append(note("📎 本机文件\n" + "\n".join(short(nice_path(a, workdir), 120) for a in files[:8])
                        + ("\n…" if len(files) > 8 else "")))
    title = ("详情 · 完整内容见文档" if docs else "详情") if rest or ask else "📎 本机文件（%d）" % len(files)
    return {"tag": "collapsible_panel", "expanded": False, "vertical_spacing": "4px",
            "header": {"title": {"tag": "plain_text", "content": title, "text_size": "notation",
                                 "text_color": "grey"}},
            "elements": els}


def with_badge(card: dict, badge: Optional[str]) -> dict:
    """入网控制台的机器：结果卡收起的详情里加一行内部版标识（console.badge）；没有收起的详情面板时，
    在页脚（最后一行）之前新建一个只有这一行的收起面板。badge 为空（没入网）时原样返回。"""
    if not badge:
        return card
    els = card["body"]["elements"]
    for e in els:
        if e.get("tag") == "collapsible_panel" and not e.get("expanded") and e.get("element_id") != RUN_PANEL_ID:
            e["elements"].append(note(badge))
            return card
    els.insert(max(len(els) - 1, 0), {
        "tag": "collapsible_panel", "expanded": False, "vertical_spacing": "4px",
        "header": {"title": {"tag": "plain_text", "content": "详情", "text_size": "notation", "text_color": "grey"}},
        "elements": [note(badge)]})
    return card


RUN_PANEL_ID = "run_script"  # 脚本面板的 element_id：和「详情」面板区分（徽标、稿子按钮都不放进它）


def run_purpose(script: str) -> str:
    """脚本要做什么：取开头第一行说明注释（跳过 #! 和编码声明，遇到命令就停）。worker 提示词要求开头写这句说明。"""
    out = []
    for line in str(script).splitlines():
        s = line.strip()
        if not s or s.startswith("#!"):
            continue
        if not s.startswith("#"):
            break
        s = s.lstrip("#").strip()
        if s and not re.match(r"-\*-|shellcheck\b", s):
            out.append(s)
            break
    return short(out[0].rstrip("。；;"), 80) if out else ""


def _repeat_run(run: Optional[dict]) -> bool:
    return bool(run and run.get("prior") and run["prior"]["kind"] in ("auto", "after_round"))


def run_prior_line(run: dict) -> str:
    """和之前批准过的脚本比对的一句提示；没有可比的返回空串。
    区分已经批准和本轮正常结束后才可批准的申请。"""
    p = run.get("prior")
    if not p:
        return ""
    if _repeat_run(run):
        timing = "已自动批准，等待执行" if p["kind"] == "auto" else "本轮正常结束后仍是最新申请才会自动批准"
        return "与本单 R%s（%s 批准）内容一致，%s；它调用的其他文件不在比对范围内" % (
            p["id"], time.strftime("%m-%d", time.localtime(p["approved_at"])), timing)
    if p.get("kind") == "same":
        return "脚本内容与 %s 的 R%s（%s 批准）完全一致；它调用的其他文件不在比对范围内" % (p["ticket_id"], p["id"],
                                                  time.strftime("%m-%d", time.localtime(p["approved_at"])))
    return "与本单 R%s 同名但内容有改动，请看完再批" % p["id"]


def run_elements(run: dict) -> list:
    """沙箱外执行申请（T0057 调整）：只露一句「要做什么」（脚本开头的注释）和批准后会发生什么；
    完整脚本（worker 写的，plain_text，原样含缩进）收进默认收起的面板，想看的人点开看。"""
    script = run["script"].rstrip()
    purpose = run_purpose(script) or "脚本开头没写说明，批准前请展开看完整脚本"
    lines = len(script.splitlines())
    head = "查看完整脚本（R%s · %s · %d 行）" % (run["id"], short(run["path"], 40), lines)
    prior = run_prior_line(run)
    intro = [text("🖥️ 沙箱外执行：" + purpose)] if _repeat_run(run) else [text("🖥️ 申请在沙箱外执行：" + purpose)]
    if prior:
        intro.append(note(prior))
    if not _repeat_run(run):
        intro.append(note("批准后由 ticketd 在工单目录里、沙箱外运行（最长 %d 分钟），输出交回 worker 接着做；"
                          "脚本调用的其他文件以批准时工单目录里的为准。"
                          % max(1, int(run.get("timeout", 1800) // 60))))
    return intro + [
            {"tag": "collapsible_panel", "element_id": RUN_PANEL_ID, "expanded": False, "vertical_spacing": "4px",
             "header": {"title": {"tag": "plain_text", "content": head, "text_size": "notation",
                                  "text_color": "grey"}},
             "elements": [text(script[:9000])]}]  # 汇报时已限制在 8KB 以内


def _ask_element(status: str, ask: str):
    """「需要你」色块（dropped 是一行灰字说明）。返回 (元素, 收起的完整文字或空串)。"""
    shown, folded = brief(ask, ASK_MAX, paths=False)
    if status == "dropped":
        return text("说明：%s。不引用直接发我即可开新单。" % shown.rstrip("。"), color="grey"), \
            (clip(ask, 1200) if folded else "")
    body = shown + ("（完整说明见下方「详情」）" if folded else "")
    return callout("👉 需要你", body, "orange" if status == "blocked" else "blue"), (clip(ask, 1200) if folded else "")


def _link_buttons(links: List[str]) -> list:
    out = []
    for u in links[:3]:
        host = re.sub(r"^https?://", "", u).split("/")[0]
        out.append({"tag": "button", "text": {"tag": "plain_text", "content": "打开 " + short(host, 30)},
                    "type": "default", "size": "small", "behaviors": [{"type": "open_url", "default_url": u}]})
    return out


def result_elements(status: str, summary: str, artifacts: List[str], ask: Optional[str],
                    workdir: Optional[str], images: bool = False, run: Optional[dict] = None) -> list:
    """结果正文，所有状态通用。worker 可控的文字一律 plain_text，不经 Markdown 解析。
    有图片/视频（images=True，只用于推送的结果卡）→ 画廊：媒体占主体在最上面 → 一行结论 → 需要你（色块）
      → 链接 → 收起的详情（其余文字 + 本机文件）。
    没有媒体 → 文档：结论（放大）→ 需要你 → 细节 → 链接 → 收起的本机文件。
    状态卡原地 PATCH 不经发件箱，不能带待上传的占位，所以 images=False 时不显示媒体。
    T0057：正文只留结论和需要你做的那一步。补充细节超过一句、过长或带代码 / 命令 / 路径时收进「详情」；
    「需要你」同理只露第一句，完整说明也收进「详情」。"""
    head, rest = split_summary(summary)
    files = [a for a in artifacts if not _URL.match(a)]
    links = [a for a in artifacts if _URL.match(a)]
    videos = video_artifacts(artifacts) if images else []
    pics = image_artifacts(artifacts) if images else []
    ask = (ask or "").strip()
    ask_el, ask_full = _ask_element(status, ask) if ask else (None, "")
    gallery = bool(videos or pics)
    if "```" in summary:  # 摘要里带代码块：结论取代码块之外的第一句，全文进「详情」
        head, rest = split_summary(prose(summary))[0] or "结果见下方「详情」", clip(summary, 1200)
    inline_rest = (rest and not gallery and len(rest) <= DETAIL_MAX and not technical(rest)
                   and not _SENTENCE_END.search(rest.rstrip("。！？!?；;")))
    folded_rest = "" if inline_rest else rest
    if gallery:
        els = [dict(note("🎬 " + short(Path(v).name, 60)), **{VIDEO_KEY: v}) for v in videos]
        if pics:
            els += image_grid(pics, grid=bool(videos))
        headline = text(head, size="heading-4")
        headline["text"]["lines"] = 2
        els.append(headline)
    else:
        els = [text(head, size="heading-4")]
    if ask_el:
        els.append(ask_el)
    if run:
        els += run_elements(run)
    if inline_rest:
        els.append(text(rest))
    els += _link_buttons(links)
    if folded_rest or ask_full or files:
        els.append(details_panel(folded_rest, files, workdir, ask=ask_full,
                                 docs=bool(folded_rest or ask_full) and _has_docs(files)))
    return els


def _tail_at(els: list) -> int:
    """稿子按钮 / 导入失败说明插在哪：收起的详情面板（不算沙箱外执行的脚本面板）之前；
    没有面板时在页脚（最后一行过程轨迹）或分割线之前。"""
    return next((i for i, e in enumerate(els) if e.get("tag") == "hr" or (
        e.get("tag") == "collapsible_panel" and e.get("element_id") != RUN_PANEL_ID)), max(len(els) - 1, 0))


def doc_buttons(links: List[tuple]) -> list:
    """稿子的云文档链接（publish.doc_links 的结果）：每份一个按钮，一键打开。"""
    return [{"tag": "button", "text": {"tag": "plain_text", "content": "📄 打开 " + short(name, 30)},
             "type": "primary_filled" if i == 0 else "default", "size": "small",
             "behaviors": [{"type": "open_url", "default_url": url}]}
            for i, (name, url) in enumerate(links)]


def with_doc_links(card: dict, links: List[tuple]) -> dict:
    """把稿子按钮插到结果卡片的链接按钮之后：收起的详情面板之前；没有面板时在页脚（最后一行过程轨迹）之前。"""
    els = card["body"]["elements"]
    at = _tail_at(els)
    els[at:at] = doc_buttons(links)
    return card


def with_doc_failures(card: dict, fails: List[tuple], workdir: Optional[str] = None) -> dict:
    """稿子没能导入云文档时，在稿子按钮的位置写一行灰字说明原因和本机路径（issue #12）。"""
    if not fails:
        return card
    lines = ["📄 %s 没能导入云文档：%s。本机文件：%s" % (short(name, 30), short(reason, 80), short(nice_path(path, workdir), 80))
             for name, path, reason in fails]
    els = card["body"]["elements"]
    at = _tail_at(els)
    els[at:at] = [note("\n".join(lines))]
    return card


def with_share_failures(card: dict, fails: List[tuple]) -> dict:
    """群聊的单：稿子没能自动共享给本群时，在稿子按钮下面写一行灰字说明原因和怎么手动共享（T0081）。"""
    if not fails:
        return card
    lines = ["👥 %s 没能自动共享给本群：%s。可以打开文档，在右上角「分享」里加上本群" % (short(name, 30), short(reason, 80))
             for name, reason in fails]
    els = card["body"]["elements"]
    at = _tail_at(els)
    els[at:at] = [note("\n".join(lines))]
    return card


def cost_hint(ticket_id: str, session_cost: float, threshold: float) -> Optional[str]:
    """会话很长时的成本提示（T0005：一张单 $88，后期每次追问 $5～8，因为每轮都按整段上下文计费）。"""
    if not threshold or session_cost < threshold:
        return None
    return ("💰 这张单的会话已累计约 $%.0f，之后每次追问都按整段上下文计费。换了目标就开新单；"
            "同一件事要接着做，可以说「换新会话重来 %s」（工单目录和历次追问会带上）" % (session_cost, ticket_id))


def compact_failed_hint(ticket_id: str, ctx_tokens: int) -> str:
    """开着自动压缩、但这张单最近一次压缩没成功：会话还是长的，下一轮仍按大上下文计费。"""
    size = "（上一轮约 %d 万 token）" % (ctx_tokens // 10000) if ctx_tokens else ""
    return ("💰 这张单的会话没能自动压缩，仍然很长%s，之后每次追问都按整段上下文计费。"
            "换了目标就开新单；同一件事要接着做，可以说「换新会话重来 %s」" % (size, ticket_id))


def result_card(ticket_id: str, title: str, workdir: Optional[str], status: str, summary: str,
                artifacts: List[str], ask: Optional[str], phases: List[str],
                elapsed: Optional[float], run: Optional[dict] = None) -> dict:
    """终态汇报的结果卡：本轮有状态卡时直接覆盖到状态卡上；没有时作为一条新消息推给用户。"""
    emoji, word, color = ("🖥️", "沙箱外执行", "blue") if _repeat_run(run) and not ask else FINAL[status]
    sub = "%s %s" % (emoji, word)
    if elapsed is not None:
        sub += " · 用时 %s" % dur(elapsed)
    els = result_elements(status, summary, artifacts, ask, workdir, images=True, run=run)
    els.append(note(("过程：%s · " % trail(phases, done=True, limit=6) if phases else "") + "引用此卡可追问"))
    c = card("%s %s %s：%s" % (emoji, ticket_id, word, short(summary, 40)),
             title_of(ticket_id, title), sub, color, els)
    c["body"].update({"padding": "12px 12px 16px 12px", "vertical_spacing": "12px"})
    return c


# ---------- 文字消息 ----------
def ack_message(ticket_id: str, title: str) -> str:
    """`ticket new` 的输出，由 bridge 原样回复。目标、可写目录都在状态卡上，这里不重复。"""
    return "🎫 已开单 %s「%s」，进度看下方状态卡" % (ticket_id, title)


def video_elements(video: str, url: Optional[str], cover_key: Optional[str]) -> list:
    """卡片里的一个视频（画廊风）。url 有值：整块可点——大封面（不裁剪、圆角）+ 通栏「▶ 播放视频」按钮，
    点封面或按钮都打开云空间播放；url 为空（上传云空间失败）：封面 + 一行说明，视频另发一条消息。"""
    name = short(Path(video).name, 60)
    cover = ({"tag": "img", "img_key": cover_key, "scale_type": "fit_horizontal", "corner_radius": "8px",
              "alt": {"tag": "plain_text", "content": name + " 封面"}} if cover_key else None)
    if not url:
        els = [cover] if cover else []
        return els + [note("🎬 %s · 视频在下一条消息，点开播放" % name)]
    open_url = [{"type": "open_url", "default_url": url}]
    inner = [dict(cover, preview=False)] if cover else []
    inner.append({"tag": "button", "text": {"tag": "plain_text", "content": "▶ 播放视频"}, "type": "primary_filled",
                  "size": "medium", "width": "fill", "behaviors": open_url})
    return [{"tag": "interactive_container", "width": "fill", "padding": "0px", "vertical_spacing": "8px",
             "behaviors": open_url, "elements": inner}]


def video_fallback(ticket_id: str, video: str, workdir: Optional[str] = None) -> str:
    """视频消息发不出去时的兜底文字。"""
    return "🎬 %s 的视频没能直接发出，文件在：%s" % (ticket_id, nice_path(video, workdir))


def report_message(ticket_id: str, status: str, summary: str,
                   artifacts: List[str], ask: Optional[str], run: Optional[dict] = None) -> Optional[str]:
    """汇报对应的文字消息；返回 None 表示不推消息。终态汇报实际发的是结果卡片，这段文字是卡片发不出去时的兜底。
    progress 只刷新状态卡，不发消息；除非带了 --ask（需要用户决策时才主动推）。"""
    if status == "progress" and not ask:
        return None
    if status == "dropped" and not ask:
        return None
    emoji, word = ("🖥️", "沙箱外执行") if _repeat_run(run) and not ask else LABELS[status].split(" ", 1)
    lines = ["%s %s %s：%s" % (emoji, ticket_id, word, summary)]
    for a in artifacts:
        lines.append("📎 " + nice_path(a))
    if ask:
        if status == "dropped":
            lines.append("说明：%s。不引用直接发我即可开新单。" % ask.rstrip("。"))
        else:
            lines.append("👉 需要你：" + ask)
    if run:
        lines.append("🖥️ 申请在沙箱外执行（R%s · %s）：\n%s" % (run["id"], run["path"], run["script"].rstrip()[:9000]))
        if run_prior_line(run):
            lines.append("ℹ️ " + run_prior_line(run))
    return "\n".join(lines)


DONE_PING_MAX = 40    # 做完提醒里结论的上限（含截断时的省略号）
DONE_PING = {"ready": "✅ %s 好了：%s", "failed": "❌ %s 没做成：%s"}


def ping_message(ticket_id: str, status: str, summary: str, ask: Optional[str],
                 done: bool = False) -> Optional[str]:
    """结果已覆盖到状态卡上（编辑不推送提醒）时另推的一行提醒，不推时返回 None。
    需要用户回答时（blocked，或带 --ask 且不是 dropped）一定推；done=True（调用方已判断开关和门槛）时，
    不带问题的 ready / failed 也推一行「做完提醒」（T0137）。waiting / dropped 不带问题时不推。"""
    ask = (ask or "").strip()
    if status == "dropped":
        return None
    if not (ask or status == "blocked"):
        if not done or status not in DONE_PING:
            return None
        # 和结果卡的结论同一句（代码块之外的第一句）；行内代码的反引号在聊天里会原样显示，去掉。
        # 截到上限少一个字，加上省略号也不超过上限
        text = prose(summary)
        head = short(split_summary(text)[0].replace("`", ""), DONE_PING_MAX - 1).strip() if text else ""
        line = DONE_PING[status] % (ticket_id, head) if head else DONE_PING[status].split("：")[0] % ticket_id
        return line + "\n点上面的卡片看结果，引用这条可追问"  # 这行回复在状态卡下面，引用就是那张卡
    emoji, word = LABELS[status].split(" ", 1)
    if status == "blocked":
        q = brief(ask or split_summary(prose(summary) or summary)[0], ASK_MAX, paths=False)[0]
        head = "%s %s 需要你决定：%s" % (emoji, ticket_id, q)
    else:
        head = "%s %s %s · 👉 需要你：%s" % (emoji, ticket_id, word, brief(ask, ASK_MAX, paths=False)[0])
    return head + "\n详情已更新在上方状态卡，引用这条回复即可"


def api_error_message(ticket_id: str, error: str, account: Optional[str], bg: Optional[str]) -> str:
    """本轮以模型接口报错结束、但后台任务还在跑（进程要等任务结束才退出）时推的提醒。"""
    lines = ["⚠️ %s 模型接口报错%s：%s" % (ticket_id, "（%s）" % account if account else "", short(error, 200))]
    later = ("来不及也没关系，这一轮结束后会定时自动重试，也可以引用回复「继续」。" if account
             else "否则这一轮会以失败结束，之后引用回复「继续」即可。")
    lines.append("后台任务还在跑%s。赶在它结束前处理好，worker 被唤醒后就能接着做；%s"
                 % ("（%s）" % short(bg, 60) if bg else "", later))
    return "\n".join(lines)


def stall_message(ticket_id: str, minutes: int, last_step: Optional[str]) -> str:
    lines = ["⏱️ %s 疑似卡住：已 %d 分钟没有新动作" % (ticket_id, minutes)]
    if last_step:
        lines.append("最近：%s" % short(last_step, 80))
    lines.append("可能只是在跑耗时命令。要停就说「停 %s」，不用管就继续等。" % ticket_id)
    return "\n".join(lines)
