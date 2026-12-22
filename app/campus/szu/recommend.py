"""在本机匹配标题和栏目。只返回本次展示需要的编号和命中理由。"""

import re
from difflib import SequenceMatcher
from unicodedata import normalize

from sqlalchemy import select

from app.db.claims import can_share
from app.db.models import SZUNoticeRow, User
from app.db.portrait import Portrait

from .inbox import NoticeInbox, SyncResult


def _text(value: str) -> str:
    return normalize("NFKC", value).casefold().strip()


def _topics(inbox: NoticeInbox):
    topics = Portrait(inbox.sessions, inbox.owner_id).notice_topics()
    with inbox.sessions() as db:
        user = db.get(User, inbox.owner_id)
        if user:
            for field, label in (
                ("research_direction", "研究方向"),
                ("major", "专业"),
                ("college", "学院"),
            ):
                value = getattr(user, field)
                if value and can_share(db, inbox.owner_id, (field,), None):
                    topics.append((label, value))
    return [(label, _text(value)) for label, value in topics if len(value.strip()) >= 2]


def _match(topic: str, title: str) -> str:
    # 英文缩写按完整单词匹配，避免 AI 命中 mail。短中文主题需要完整出现。
    if topic.isascii():
        return (
            topic if re.search(r"(?<![a-z0-9])" + re.escape(topic) + r"(?![a-z0-9])", title) else ""
        )
    if topic in title:
        return topic
    # 自述如“准备申请国家奖学金”可命中标题中的“国家奖学金”。
    match = SequenceMatcher(None, topic, title, autojunk=False).find_longest_match()
    part = topic[match.a : match.a + match.size]
    if re.fullmatch(r"[\u3400-\u9fff]{3,}", part) and (
        len(part) >= 4 or len(part) * 4 >= len(topic)
    ):
        return part
    return ""


def recommendations(
    inbox: NoticeInbox, *, new_ids: tuple[str, ...] | None = None
) -> dict[str, str]:
    if new_ids == () or not inbox.options().personalized:
        return {}
    topics = _topics(inbox)
    if not topics:
        return {}
    stmt = select(SZUNoticeRow.notice_id, SZUNoticeRow.category, SZUNoticeRow.title).where(
        SZUNoticeRow.owner_id == inbox.owner_id
    )
    if new_ids is not None:
        stmt = stmt.where(SZUNoticeRow.notice_id.in_(new_ids), SZUNoticeRow.read_at.is_(None))
    results = {}
    with inbox.sessions() as db:
        for key, category, title in db.execute(stmt):
            text = _text(f"{category} {title}")
            for label, topic in topics:
                if term := _match(topic, text):
                    results[key] = f"{label} · {term}"
                    break
    return results


def new_alerts(inbox: NoticeInbox, result: SyncResult) -> tuple[str, ...]:
    # 仅本次事务新插入的编号有资格提醒。更新、重查、改回未读和初始导入都不重复推送。
    if result.initial or not result.new_ids:
        return ()
    return tuple(recommendations(inbox, new_ids=result.new_ids))
