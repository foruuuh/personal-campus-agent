"""深圳大学校园公文通。请使用 uv 的 szu 可选依赖运行。"""

from typing import TYPE_CHECKING

from .inbox import InboxItem, NoticeInbox, SyncResult
from .schemas import BoardError, BoardFormatError, LoginRequired, NoticeDetail, NoticePreview

__all__ = [
    "BoardError",
    "BoardFormatError",
    "InboxItem",
    "LoginRequired",
    "NoticeDetail",
    "NoticeInbox",
    "NoticePreview",
    "SZUNoticeClient",
    "SyncResult",
]

if TYPE_CHECKING:
    from .client import SZUNoticeClient


def __getattr__(name):
    # 命令行 Agent 查询本地收件箱无需安装浏览器依赖。
    if name == "SZUNoticeClient":
        from .client import SZUNoticeClient

        return SZUNoticeClient
    raise AttributeError(name)
