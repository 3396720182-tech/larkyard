"""工作范式库：随仓库发版的短文档（prompts/paradigms/*.md）+ 本机追加（$TICKETD_HOME/paradigms/*.md，同名覆盖）。

每份文档开头是 frontmatter（name、when 两行）。系统提示里只放索引，正文由 worker 自己 Read。
"""
from __future__ import annotations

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
    lines = [INDEX_HEADER]
    lines += ["- %s：%s（%s）" % (p.name, p.when, p.path) for p in load()]
    return "\n".join(lines)


def path_of(name: str) -> Optional[Path]:
    for p in load():
        if p.name == name:
            return p.path
    return None
