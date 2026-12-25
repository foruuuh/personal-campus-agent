"""公文通的只读数据。列表上的日期不一定是正文的发布时间。"""

from datetime import date, datetime
from enum import Enum
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, computed_field

from app.campus.identity import SessionExpired

BOARD_HOME = "https://www1.szu.edu.cn/board/"
CATEGORIES = {
    "教务教学": "教务",
    "科研动态": "科研",
    "党务行政": "行政",
    "学生工作": "学工",
    "学术讲座": "讲座",
    "校园生活": "生活",
}


def category_name(value: str) -> str:
    for name, short in CATEGORIES.items():
        if value in (name, short):
            return name
    raise ValueError("未知栏目，请选择 " + "、".join(CATEGORIES))


class BoardError(Exception):
    """可展示给用户的简短错误，不包含请求头、认证地址和页面内容。"""


class LoginRequired(BoardError, SessionExpired):
    """需要用户在学校的页面中完成认证。"""


class BoardFormatError(BoardError):
    """网页结构与已知的公文通格式不符。"""


class DetailFetch(Enum):
    """公文后台读取结果。只允许将这些固定提示交给聊天工具。"""

    READY = "已缓存正文。"
    CACHE_ONLY = "本机没有正文缓存，桌面端可联网读取。"
    LOGIN_REQUIRED = "当前没有可用的登录会话。可在公文通中登录并同步。"
    BUSY = "公文通正在处理其他请求，稍后可重试。"
    TIMEOUT = "等待公文正文超时，稍后可重试。"
    UNAVAILABLE = "暂时无法获取这篇正文，可查看原文。"


class NoticeRef(BaseModel):
    model_config = ConfigDict(frozen=True)

    notice_id: str = Field(pattern=r"^[0-9]{1,20}$")
    id_key: Literal["id", "nid", "aid"] = "id"

    @computed_field
    @property
    def url(self) -> str:
        # 始终重新构造站内详情地址，不跟随公文里的外部链接。
        return f"{BOARD_HOME}view.asp?{self.id_key}={self.notice_id}"


class NoticePreview(NoticeRef):
    title: str
    category: str
    listed_on: date | None = None
    event_time: str | None = None
    location: str | None = None


class NoticeDetail(NoticeRef):
    title: str | None = None
    publisher: str | None = None
    published_at: datetime | None = None
    updated_at: datetime | None = None
    body: str
    event_time: str | None = None
    location: str | None = None
    has_media_or_links: bool = False

    @computed_field
    @property
    def summary(self) -> str:
        return self.body[:500]
