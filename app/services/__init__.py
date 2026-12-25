"""无 Qt 依赖的校园助手公共服务入口。"""

from app.services.application import CampusService, open_service
from app.services.chat import ChatRun, model_name
from app.services.contracts import Event, Kind, Result, StorageError
from app.services.records import SessionService

__all__ = [
    "CampusService",
    "open_service",
    "ChatRun",
    "model_name",
    "Event",
    "Kind",
    "Result",
    "StorageError",
    "SessionService",
]
