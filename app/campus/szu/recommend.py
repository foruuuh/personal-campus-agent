"""本机匹配与可选的新增公文语义精筛。读取推荐结果不触发网络请求。"""

import json
import re
from difflib import SequenceMatcher
from hashlib import sha256
from unicodedata import normalize

from sqlalchemy import select, update

from app.db.claims import can_share
from app.db.models import SZUNoticeRow, User
from app.db.portrait import Portrait
from app.llm import notice_filter

from .inbox import NoticeInbox, SyncResult

# 断网多日后也只处理最近的三批；其他标题继续在本机匹配。
MAX_BATCHES = 3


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


def _interests(topics):
    # 不把个人目标、专业、学院或额外对话送给模型。
    eligible = dict.fromkeys(
        (label, value)
        for label, value in topics
        if label in ("兴趣", "研究方向") and len(value) <= notice_filter.MAX_INTEREST_LENGTH
    )
    return tuple(eligible)[: notice_filter.MAX_INTERESTS]


def _key(title, interests):
    return sha256(json.dumps([title, interests], ensure_ascii=False).encode()).hexdigest()


def refine_new(inbox: NoticeInbox, result: SyncResult, *, active) -> bool:
    """只在同步完成后由后台线程调用。请求失败不覆盖本地结果，也不重试。"""
    if result.initial or not result.new_ids or not active():
        return True
    prefs = inbox.options()
    if not (prefs.personalized and prefs.llm_filter):
        return True
    interests = _interests(_topics(inbox))
    if not interests:
        return True

    def current():
        return active() and inbox.options().llm_filter and _interests(_topics(inbox)) == interests

    def check_cancelled():
        if not active():
            raise InterruptedError

    size = notice_filter.MAX_TITLES
    candidates = inbox.list_notices(
        notice_ids=result.new_ids,
        unread_only=True,
        limit=MAX_BATCHES * size,
    )
    for offset in range(0, len(candidates), size):
        if not active():
            break
        batch = candidates[offset : offset + size]
        # 重新检查未读状态，已处理过同一输入的标题不再消耗模型额度。
        with inbox.sessions() as db:
            pending = db.execute(
                select(SZUNoticeRow.notice_id, SZUNoticeRow.title, SZUNoticeRow.filter_key).where(
                    SZUNoticeRow.owner_id == inbox.owner_id,
                    SZUNoticeRow.notice_id.in_([n.notice_id for n in batch]),
                    SZUNoticeRow.read_at.is_(None),
                )
            )
            fresh = {
                key: title
                for key, title, signature in pending
                if len(title) <= notice_filter.MAX_TITLE_LENGTH
                and signature != _key(title, interests)
            }
        items = [n for n in batch if fresh.get(n.notice_id) == n.title]
        if not items or not active():
            continue
        verdict = notice_filter.select_notices(
            [n.title for n in items],
            [value for _, value in interests],
            current=current,
            check_cancelled=check_cancelled,
        )
        if verdict is None:
            return False
        if not current():
            break
        # 网络等待期间不持有数据库事务，返回后按原工作区、标题和已读状态条件更新。
        with inbox.sessions.begin() as db:
            for index, item in enumerate(items):
                db.execute(
                    update(SZUNoticeRow)
                    .where(
                        SZUNoticeRow.owner_id == inbox.owner_id,
                        SZUNoticeRow.notice_id == item.notice_id,
                        SZUNoticeRow.title == item.title,
                        SZUNoticeRow.read_at.is_(None),
                    )
                    .values(
                        filter_key=_key(item.title, interests), interest_index=verdict.get(index)
                    )
                )
    return True


def recommendations(
    inbox: NoticeInbox, *, new_ids: tuple[str, ...] | None = None
) -> dict[str, str]:
    prefs = inbox.options()
    if new_ids == () or not prefs.personalized:
        return {}
    topics = _topics(inbox)
    if not topics:
        return {}
    interests = _interests(topics) if prefs.llm_filter else ()
    local_topics = [topic for topic in topics if topic not in interests]
    stmt = select(
        SZUNoticeRow.notice_id,
        SZUNoticeRow.category,
        SZUNoticeRow.title,
        SZUNoticeRow.filter_key,
        SZUNoticeRow.interest_index,
    ).where(SZUNoticeRow.owner_id == inbox.owner_id)
    if new_ids is not None:
        stmt = stmt.where(SZUNoticeRow.notice_id.in_(new_ids), SZUNoticeRow.read_at.is_(None))
    results = {}
    with inbox.sessions() as db:
        for key, category, title, signature, index in db.execute(stmt):
            checked = bool(interests and signature and signature == _key(title, interests))
            if checked and index is not None and 0 <= index < len(interests):
                label, value = interests[index]
                results[key] = f"{label} · {value}（语义匹配）"
                continue
            text = _text(f"{category} {title}")
            # 明确无匹配只排除送审的兴趣。未共享的其他领域仍按原本机匹配处理。
            for label, topic in local_topics if checked else topics:
                if term := _match(topic, text):
                    results[key] = f"{label} · {term}"
                    break
    return results


def new_alerts(inbox: NoticeInbox, result: SyncResult) -> tuple[str, ...]:
    # 仅本次事务新插入的编号有资格提醒。更新、重查、改回未读和初始导入都不重复推送。
    if result.initial or not result.new_ids:
        return ()
    return tuple(recommendations(inbox, new_ids=result.new_ids))
