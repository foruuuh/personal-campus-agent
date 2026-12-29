"""随包的深大知识来源。业务规则、办事入口和历史资料分开管理。"""

import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import unquote, urlsplit

LIBRARY = "www.lib.szu.edu.cn"
SECTION_BREAK = "\n\n"
BASE = Path(__file__).parent


@dataclass(frozen=True, slots=True)
class Guide:
    code: str
    path: str
    title: str
    subject: str
    updated: str | None
    summary: str
    section_subjects: dict[str, str] = field(default_factory=dict, hash=False)
    publisher: str = "深圳大学图书馆"
    host: str = LIBRARY
    topic: str = "01.1"
    scope: str = ""
    kind: str = "guide"
    parser: str = "library"
    page_title: str = ""

    def __post_init__(self):
        parts = urlsplit(self.url)
        school = re.fullmatch(r"(?:[a-z0-9-]+\.)+szu\.edu\.cn", self.host)
        external = self.host == "jobszu.jysd.com" and self.kind == "entry"
        raw_path = unquote(parts.path)
        if not school and not external:
            raise ValueError("清单只接受学校站点及学校指定的就业导航入口")
        if self.host == "www1.szu.edu.cn" and not raw_path.startswith(("/nc/", "/v.asp")):
            raise ValueError("公共知识库不访问内网业务系统")
        if (
            not re.fullmatch(r"S\d{3}[A-Z]?", self.code)
            or self.kind not in {"entry", "guide", "archive"}
            or self.parser not in {"library", "public", "pdf", "reviewed", "none"}
            or (self.kind == "guide") != (self.parser != "none")
            or not self.title
            or any(c in self.title for c in "[]\r\n")
            or not self.path.startswith("/")
            or self.path.startswith("//")
            or parts.netloc != self.host
            or parts.fragment
            or any(c in unquote(self.path) for c in '\r\n\t\\<>\x00"#')
            or any(p in {".", ".."} for p in raw_path.split("/"))
            or self.host == LIBRARY
            and not re.fullmatch(r"(?:/[a-zA-Z0-9_-]+)+", self.path)
        ):
            raise ValueError(f"无效的公开指南来源 {self.code}")

    @property
    def url(self) -> str:
        return f"https://{self.host}{self.path}"

    def heading(self, section: str) -> str:
        """主题和机构只用于检索，不拼入可引用正文。"""
        subject = self.section_subjects.get(section.partition("\n")[0], self.subject)
        if self.parser == "library":
            return f"{self.title} {subject}"
        return " ".join(dict.fromkeys((self.title, subject, self.publisher, self.scope))).strip()


def _load():
    data = json.loads((BASE / "campus.json").read_text(encoding="utf-8"))
    sources = {}
    for item in json.loads((BASE / "library.json").read_text(encoding="utf-8")):
        guide = Guide(**item)
        if guide.code in sources:
            raise ValueError(f"重复的指南编号 {guide.code}")
        sources[guide.code] = guide
    for item in data["sources"]:
        parts = urlsplit(item.pop("url"))
        if parts.scheme != "https" or parts.fragment or parts.username or parts.port:
            raise ValueError("清单仅允许公开的 HTTPS 来源")
        path = parts.path or "/"
        if parts.query:
            path += "?" + parts.query
        if item["kind"] != "guide":
            item["parser"] = "none"
            item["summary"] = f"仅供导航 · {item['publisher']}《{item['title']}》"
        if item["kind"] == "guide" and not item.get("summary", "").strip():
            raise ValueError(f"{item['code']} 缺少内置摘要")
        item.setdefault("subject", "")
        guide = Guide(host=parts.netloc, path=path, **item)
        if guide.code in sources:
            raise ValueError(f"重复的指南编号 {guide.code}")
        sources[guide.code] = guide
    if len({g.url for g in sources.values()}) != len(sources):
        raise ValueError("知识清单中存在重复网址")
    if {g.topic for g in sources.values()} != data["topics"].keys():
        raise ValueError("知识来源与专题不一致")
    return data["topics"], sources


TOPICS, INVENTORY = _load()
CATALOG = {c: g for c, g in INVENTORY.items() if g.kind != "archive"}
GUIDE_HOSTS = frozenset(g.host for g in CATALOG.values())
_BY_URL = {g.url: g for g in CATALOG.values()}


@dataclass(frozen=True, slots=True)
class Document:
    code: str
    updated: str | None
    sections: tuple[str, ...]


def bundled() -> tuple[Document, ...]:
    return tuple(Document(g.code, g.updated, (g.summary,)) for g in CATALOG.values())


def source_line(codes) -> str:
    selected = [CATALOG[c] for c in dict.fromkeys(codes)]
    label = "深大图书馆" if all(g.host == LIBRARY for g in selected) else "深大办事指南"
    links = "　".join(f"[{g.title}]({g.url})" for g in selected)
    return f"来源 · {label}　{links}"


def linked_guides(line: str) -> tuple[Guide, ...]:
    """完整复核标题和原始 URL，避免把相同前缀的网址误当成同一页。"""
    if not line.startswith("来源 · "):
        return ()
    guides = tuple(
        _BY_URL[url] for url in re.findall(r"\]\((https://[^)]+)\)", line) if url in _BY_URL
    )
    return guides if guides and line == source_line(g.code for g in guides) else ()


def without_footer(answer: str) -> str:
    body, _, tail = answer.rpartition("\n\n")
    return body if body and linked_guides(tail) else answer
