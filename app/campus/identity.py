"""校园身份与业务会话分别建模。只有使用同一认证系统的服务才可复用已保存的账号。"""

from dataclasses import dataclass, field
from enum import StrEnum


class Realm(StrEnum):
    CAS = "cas"
    LIBRARY = "library"


class CampusSystem(StrEnum):
    NOTICES = "notices"
    SPORTS = "sports"
    LIBRARY = "library"
    COMMUNITY = "community"

    @property
    def realm(self) -> Realm:
        return {
            CampusSystem.NOTICES: Realm.CAS,
            CampusSystem.SPORTS: Realm.CAS,
            CampusSystem.COMMUNITY: Realm.CAS,
            CampusSystem.LIBRARY: Realm.LIBRARY,
        }[self]


@dataclass(frozen=True, slots=True)
class Credentials:
    account: str = field(repr=False)
    password: str = field(repr=False)
    remember: bool = False
    keep_session: bool | None = None

    @property
    def persistent(self) -> bool:
        return self.remember if self.keep_session is None else self.keep_session


class AuthState(StrEnum):
    GUEST = "guest"
    SAVED = "saved"
    RESTORING = "restoring"
    SIGNING_IN = "signing_in"
    VERIFYING = "verifying"
    CONNECTED = "connected"
    EXPIRED = "expired"
    OFFLINE = "offline"
    SIGNING_OUT = "signing_out"


class SavedLogin(StrEnum):
    """仅由用户明确点击「使用已保存账号登录」产生。"""

    USE = "use_saved"


@dataclass(frozen=True, slots=True, repr=False)
class SiteSession:
    account: str
    cookies: tuple[dict, ...]


class CampusAuthError(Exception):
    """可展示的认证错误，禁止包含账号、浏览器异常和凭据。"""


class SiteOffline(CampusAuthError):
    """用站点票据恢复时未收到网络响应，不包含登录、验证或 HTTP 拒绝。"""


class ConnectionLost(CampusAuthError):
    """站点浏览器已关闭。凭据可能仍然有效。"""


class SessionExpired(CampusAuthError):
    """站点或统一认证明确要求重新验证身份。"""
