"""单轮公开指南的证据账本。记录段落身份，不复制用户问题或其他工具的数据。"""

import json
from collections import defaultdict, deque
from collections.abc import Iterable
from dataclasses import replace
from hashlib import sha256
from typing import NamedTuple

from app.knowledge.catalog import SECTION_BREAK
from app.tools.result import Execution, Source


class EvidenceKey(NamedTuple):
    code: str
    digest: str


def paragraph_key(code: str, text: str) -> EvidenceKey:
    # 同一来源的不同条款、不同来源的相同条款，都必须能分别交付。
    return EvidenceKey(code, sha256(text.encode()).hexdigest())


def _keys(sources: Iterable[Source]):
    for source in sources:
        for text in source.body.split(SECTION_BREAK):
            if text.strip():
                yield paragraph_key(source.code, text)


def _view(record: Execution, sent: str | None) -> Execution:
    """只接受工具自身提供的版本，同时收窄后续可压缩版本和可引用正文。"""
    result = record.result
    if sent != result.content and sent not in result.compact:
        limited = replace(result, content='{"passages":[]}', references=(), compact=())
    else:
        passages = json.loads(sent).get("passages", [])
        present = {(row["code"], row["text"]) for row in passages}
        refs = tuple(s for s in result.references if (s.code, s.body) in present)
        remaining = result.compact
        if sent != result.content:
            remaining = remaining[remaining.index(sent) + 1 :]
        limited = replace(
            result, content=sent, references=refs, compact=remaining, item_count=len(refs)
        )
    return replace(record, result=limited)


def _focus_view(record: Execution, keys: set[EvidenceKey]) -> Execution:
    """修订时只带入已定位引文所在的整组段落，保留同组限定条件与原始来源。"""
    result = record.result
    keep = tuple(s for s in result.references if any(k in keys for k in _keys([s])))
    identities = {(s.code, s.body) for s in keep}
    rows = [
        row
        for row in json.loads(result.content)["passages"]
        if (row["code"], row["text"]) in identities
    ]
    content = json.dumps({"passages": rows}, ensure_ascii=False, separators=(",", ":"))
    return replace(
        record,
        result=replace(result, content=content, references=keep, compact=(), item_count=len(keep)),
    )


class EvidenceStore:
    """主模型与审阅模型各有独立预算。每次请求用最新实际上下文替换可见集合。"""

    def __init__(self):
        self.clear()

    def clear(self):
        # 上下文只提供前轮已核对的页码，必须从当前知识库重新取证。
        self.previous_codes: tuple[str, ...] = ()
        self.brief_requested = False
        self.staged: set[EvidenceKey] = set()
        self.retrieved: set[EvidenceKey] = set()
        self.selected: set[EvidenceKey] = set()
        self.delivered: set[EvidenceKey] = set()
        self.review_delivered: set[EvidenceKey] = set()
        self.cited: set[EvidenceKey] = set()
        self.verified: set[EvidenceKey] = set()
        self._main: dict[int, Execution] = {}
        self._focus: set[EvidenceKey] = set()
        self._review: dict[int, str] = {}
        self._has_review = False

    @property
    def retained(self):
        """复核器也有可能裁掉关键证据。补查时允许这些段落重新靠前。"""
        if self._has_review:
            return self.delivered & self.review_delivered
        return self.delivered.copy()

    @property
    def pending(self):
        return self.selected - self.retained

    def focus_revision(self):
        # 只对无补查的事实纠偏生效，未核对的编号与审阅器生成的文字不能扩大证据范围。
        self._focus = self.cited & self.retained
        # 首个结果通常给出这份指南的总则，后续补读才是具体条件。仅以争议点的
        # 引文筛选会丢掉整页共用的前提，因此为涉及的每份来源保留首组可见原文。
        missing = {key.code for key in self._focus}
        for view in self._main.values():
            for source in view.result.references:
                if source.code in missing:
                    kept = set(_keys([source]))
                    if kept and kept <= self.retained:
                        self._focus.update(kept)
                        missing.remove(source.code)

    def deliver(self, records: Iterable[Execution], messages: list[dict]) -> list[dict]:
        """预算裁剪后才确认主模型可见范围。不同批次可能复用 call_id。"""
        self.staged.clear()
        self._main.clear()
        self._review.clear()
        self._has_review = False
        self.delivered.clear()
        self.review_delivered.clear()
        self.cited.clear()
        self.verified.clear()
        sent = defaultdict(deque)
        out = list(messages)
        for i, msg in enumerate(messages):
            if msg["role"] == "tool":
                sent[msg["tool_call_id"]].append(i)
        for record in records:
            versions = sent[record.call_id]
            if not versions:
                continue
            i = versions.popleft()
            if record.name == "search_campus_guides" and record.result.references:
                view = _view(record, messages[i]["content"])
                if self._focus:
                    view = _focus_view(view, self._focus)
                    out[i] = {**messages[i], "content": view.result.content}
                self._main[id(record)] = view
                self.delivered.update(_keys(view.result.references))
        self._focus.clear()
        return out

    def visible(self, records: Iterable[Execution]) -> list[Execution]:
        """保留调用序号，未交付的段落不能出现在复核、联系信息校验或引文中。"""
        return [
            (self._main.get(id(record)) or _view(record, None))
            if record.name == "search_campus_guides" and record.result.references
            else record
            for record in records
        ]

    def reviewed(self, messages: list[dict]):
        """接收审阅请求经过二次压缩后的公开片段，包括复核时重读的上轮出处。"""
        payload = json.loads(messages[1]["content"])
        self.review_delivered.clear()
        self.cited.clear()
        self.verified.clear()
        self._review = {
            i: row["data"]
            for i, row in enumerate(payload.get("results", []))
            if row.get("tool") in {"search_campus_guides", "cached_campus_guides"}
        }

    def cite(self, records: list[Execution], citations) -> list[Execution]:
        from app.knowledge.evidence import resolve

        self.cited.clear()
        self.verified.clear()
        scoped = []
        for i, record in enumerate(records):
            if (
                record.name in {"search_campus_guides", "cached_campus_guides"}
                and record.result.references
            ):
                record = _view(record, self._review.get(i))
                keys = set(_keys(record.result.references))
                if record.name == "search_campus_guides" and not keys <= self.delivered:
                    # 复核不能扩大主模型可见范围，二次裁剪可以继续缩小范围。
                    record = _view(record, None)
                else:
                    self.review_delivered.update(keys)
            scoped.append(record)
        self._review.clear()
        self._has_review = True
        for cite in citations:
            if source := resolve(scoped, cite.ref, cite.quote):
                for text in source.body.split(SECTION_BREAK):
                    if any(part and part in text for part in cite.quote.split(SECTION_BREAK)):
                        self.cited.add(paragraph_key(source.code, text))
        self.cited.intersection_update(self.review_delivered)
        return scoped

    def include(self, sources: Iterable[Source], answer: str = ""):
        """本地联系方式校验只可从审阅请求中已交付的出处补引。"""
        from app.knowledge.evidence import contact_values

        values = contact_values(answer)
        for source in sources:
            for text in source.body.split(SECTION_BREAK):
                key = paragraph_key(source.code, text)
                if key in self.review_delivered and (not answer or values & contact_values(text)):
                    self.cited.add(key)

    def verify(self, codes: Iterable[str]):
        """回答通过全部检查后才标记引用通过。仅说明出处已核对。"""
        accepted = set(codes)
        self.verified = {key for key in self.cited if key.code in accepted}
