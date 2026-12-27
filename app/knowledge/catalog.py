"""图书馆公开指南。下载和引用只使用随包清单批准的馆方页面。"""

import json
import re
from dataclasses import dataclass, field
from pathlib import Path

PUBLISHER = "深圳大学图书馆"
GUIDE_HOST = "www.lib.szu.edu.cn"
SECTION_BREAK = "\n\n"


@dataclass(frozen=True, slots=True)
class Guide:
    code: str
    path: str
    title: str
    subject: str
    updated: str | None
    summary: str
    section_subjects: dict[str, str] = field(default_factory=dict, hash=False)

    def __post_init__(self):
        if not re.fullmatch(r"(?:/[a-zA-Z0-9_-]+)+", self.path):
            raise ValueError("指南必须使用馆方站内路径")

    @property
    def url(self) -> str:
        return f"https://{GUIDE_HOST}{self.path}"

    def heading(self, section: str) -> str:
        """词项和向量共用的索引标题。主题词不作为可引用正文。"""
        title = section.partition("\n")[0]
        return f"{self.title} {self.section_subjects.get(title, self.subject)}"


CATALOG = {
    item["code"]: Guide(**item)
    for item in json.loads(Path(__file__).with_name("library.json").read_text(encoding="utf-8"))
}


@dataclass(frozen=True, slots=True)
class Document:
    code: str
    updated: str | None
    sections: tuple[str, ...]


def bundled() -> tuple[Document, ...]:
    return tuple(Document(g.code, g.updated, (g.summary,)) for g in CATALOG.values())


def source_line(codes) -> str:
    links = (f"[{CATALOG[c].title}]({CATALOG[c].url})" for c in dict.fromkeys(codes))
    return "来源 · 深大图书馆　" + "　".join(links)


def linked_guides(line: str) -> tuple[Guide, ...]:
    """历史消息与新消息只为完整匹配本机目录的来源行提供跳转。"""
    if not line.startswith("来源 · 深大图书馆　"):
        return ()
    guides = sorted((g for g in CATALOG.values() if g.url in line), key=lambda g: line.index(g.url))
    if not guides or line != source_line(g.code for g in guides):
        return ()
    return tuple(guides)


def without_footer(answer: str) -> str:
    """历史回答仍可用于指代。移除本机展示的链接，避免模型照抄为新的检索依据。"""
    body, _, tail = answer.rpartition("\n\n")
    return body if body and linked_guides(tail) else answer
