"""无 Qt 依赖的校园助手公共服务入口。"""

from app.campus.identity import CampusSystem, Credentials, SavedLogin
from app.services.auth import CampusAuthService, AuthStatus
from app.services.application import CampusService, open_service
from app.services.chat import ChatRun, model_name
from app.services.contracts import Event, Kind, Receipt, Result, RunStatus, StorageError
from app.services.records import SessionService

__all__ = [
    "CampusService",
    "CampusAuthService",
    "AuthStatus",
    "CampusSystem",
    "Credentials",
    "SavedLogin",
    "open_service",
    "ChatRun",
    "model_name",
    "Event",
    "Kind",
    "Result",
    "RunStatus",
    "Receipt",
    "StorageError",
    "SessionService",
]
