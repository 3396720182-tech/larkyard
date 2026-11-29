"""工作范式库：随仓库发版的短文档（prompts/paradigms/*.md）+ 本机追加（$TICKETD_HOME/paradigms/*.md，同名覆盖）。

每份文档开头是 frontmatter（name、when 两行）。系统提示里只放索引，正文由 worker 自己 Read。
"""
from __future__ import annotations

import re
import unicodedata
from pathlib import Path
from typing import Dict, List, NamedTuple, Optional

from . import config

INDEX_HEADER = "## 工作范式（索引；需要时用 Read 读正文，任务卡点名的先读）"


class Paradigm(NamedTuple):
    name: str
    when: str
    path: Path


def _parse(path: Path) -> Optional[Paradigm]:
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except (OSError, UnicodeDecodeError):
        return None
    if not lines or lines[0].strip() != "---":
        return None
    meta: Dict[str, str] = {}
    for line in lines[1:]:
        if line.strip() == "---":
            break
        key, sep, val = line.partition(":")
        if sep:
            meta[key.strip()] = val.strip()
    else:
        return None  # frontmatter 没有闭合
    name, when = meta.get("name", ""), meta.get("when", "")
    if not name or not when:
        return None
    return Paradigm(name, when, path)


def load() -> List[Paradigm]:
    found: Dict[str, Paradigm] = {}
    for root in (config.REPO / "prompts" / "paradigms", config.home() / "paradigms"):  # 后者覆盖前者
        if not root.is_dir():
            continue
        for f in sorted(root.glob("*.md")):
            p = _parse(f)
            if p:
                found[p.name] = p
    return [found[k] for k in sorted(found)]


def index_text() -> str:
    """系统提示里的索引。随仓库发的范式只写一次目录、条目只写名字（正文是 <目录>/<名字>.md），
    索引大小不随安装路径变长；本机追加的（少见）照写完整路径。"""
    shipped = config.REPO / "prompts" / "paradigms"
    lines = [INDEX_HEADER, "正文在 %s/<名字>.md" % shipped]
    for p in load():
        where = "" if p.path.parent == shipped else "（%s）" % p.path
        lines.append("- %s：%s%s" % (p.name, p.when, where))
    return "\n".join(lines)


def path_of(name: str) -> Optional[Path]:
    for p in load():
        if p.name == name:
            return p.path
    return None


SECTION_TITLE = "## 本单建议先读的工作范式"

_CODE_ALWAYS = ["change-grading", "tdd", "review", "honest-delivery"]
# 只在 cat == "code" 时生效；文本是标题加原话，NFKC + 小写后做子串匹配
_RULES = [
    ("root-cause", ("bug", "报错", "修复", "崩溃", "不工作", "修一下")),
    ("frontend-components", ("前端", "页面", "网页", "组件", "界面", "ui", "react", "vue", "html", "css")),
    ("fullstack-split", ("小软件", "小工具", "网站", "应用", "app", "系统", "平台", "后台", "小程序")),
    ("privacy", ("github", "开源", "公开", "推送", "push", "pr")),
    ("spec-first", ("设计文档", "spec", "规格", "改行为")),
]


def has_keyword(text: str, kw: str) -> bool:
    """text 和 kw 都已 NFKC + 小写。纯 ASCII 的关键词按单词边界匹配，其余做子串匹配；项目关键词也用这一条。"""
    if kw.isascii():  # 短英文词只按单词边界匹配，免得 ui 命中 build、pr 命中 project
        return re.search(r"(?<![a-z0-9])" + re.escape(kw) + r"(?![a-z0-9])", text) is not None
    return kw in text


def pick(cat: Optional[str], title: str, request: str) -> List[str]:
    if cat != "code":
        return []
    text = unicodedata.normalize("NFKC", "%s\n%s" % (title or "", request or "")).lower()
    names = list(_CODE_ALWAYS)
    for name, words in _RULES:
        if any(has_keyword(text, w) for w in words):
            names.append(name)
    return names


def card_section(names: List[str]) -> str:
    paths = {p.name: p.path for p in load()}
    lines = ["- %s：%s" % (n, paths[n]) for n in names if n in paths]
    if not lines:
        return ""
    return "\n".join([SECTION_TITLE] + lines)
