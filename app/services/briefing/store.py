"""每日简报的本机领取记录。模型请求在领取事务提交之后进行。"""

from dataclasses import asdict, dataclass
from datetime import date

from sqlalchemy import or_, select, update
from sqlalchemy.dialects.sqlite import insert

from app.db.models import DailyBriefing as Row
from app.services.records import storage


@dataclass(frozen=True, slots=True)
class Options:
    enabled: bool = True
    hour: int = 8
    minute: int = 30
    use_model: bool = False
    desktop_alerts: bool = False

    def __post_init__(self):
        if any(type(v) is not bool for v in (self.enabled, self.use_model, self.desktop_alerts)):
            raise ValueError("每日简报开关无效。")
        if type(self.hour) is not int or not 0 <= self.hour <= 23:
            raise ValueError("请选择 0 到 23 点之间的小时。")
        if type(self.minute) is not int or not 0 <= self.minute <= 59:
            raise ValueError("请选择 0 到 59 之间的分钟。")


class Store:
    def __init__(self, sessions, owner: int):
        self._sessions = sessions
        self._owner = owner

    @storage
    def options(self) -> Options:
        with self._sessions() as db:
            row = db.execute(
                select(Row.enabled, Row.hour, Row.minute, Row.use_model, Row.desktop_alerts).where(
                    Row.owner_id == self._owner
                )
            ).first()
            return Options(*row) if row else Options()

    @storage
    def configure(self, options: Options) -> Options:
        if not isinstance(options, Options):
            raise ValueError("每日简报设置无效。")
        values = asdict(options)
        if not options.use_model:
            # 关掉再打开也不能接收正在路上的旧回复，且保留当天已请求的事实。
            values.update(model_pending=False, signature=None, plan_json=None)
        statement = insert(Row).values(owner_id=self._owner, **values)
        with self._sessions.begin() as db:
            db.execute(statement.on_conflict_do_update(index_elements=["owner_id"], set_=values))
        return options

    @storage
    def delivered(self, day: date) -> bool:
        with self._sessions() as db:
            previous = db.scalar(select(Row.delivered_day).where(Row.owner_id == self._owner))
            return previous is not None and previous >= day

    @storage
    def claim_delivery(self, day: date) -> bool:
        """首次按默认偏好投递。已有记录必须仍开启且日期向前，避免时钟回拨重复提醒。"""
        statement = insert(Row).values(owner_id=self._owner, delivered_day=day, **asdict(Options()))
        statement = statement.on_conflict_do_update(
            index_elements=["owner_id"],
            set_={"delivered_day": day},
            where=Row.enabled & or_(Row.delivered_day.is_(None), Row.delivered_day < day),
        )
        with self._sessions.begin() as db:
            if db.execute(statement).rowcount != 1:
                return False
            # 今天没有模型输入时，也清除昨日建议并阻止昨日请求跨日回填。
            db.execute(
                update(Row)
                .where(Row.owner_id == self._owner, Row.model_day < day)
                .values(model_pending=False, signature=None, plan_json=None)
            )
            return True

    @storage
    def claim_model(self, day: date) -> bool:
        """只有明确开启模型的账号才有资格领取。即使请求超时，今天也不再领取。"""
        statement = (
            update(Row)
            .where(
                Row.owner_id == self._owner,
                Row.use_model,
                or_(Row.delivered_day.is_(None), Row.delivered_day <= day),
                or_(Row.model_day.is_(None), Row.model_day < day),
            )
            .values(model_day=day, model_pending=True, signature=None, plan_json=None)
        )
        with self._sessions.begin() as db:
            return db.execute(statement).rowcount == 1

    @storage
    def save_plan(self, day: date, signature: str, plan_json: str) -> None:
        """只有当天尚未撤销的唯一领取可回填一次。"""
        with self._sessions.begin() as db:
            db.execute(
                update(Row)
                .where(
                    Row.owner_id == self._owner,
                    Row.use_model,
                    Row.model_day == day,
                    Row.model_pending,
                )
                .values(model_pending=False, signature=signature, plan_json=plan_json)
            )

    @storage
    def load_plan(self, day: date, signature: str) -> str | None:
        with self._sessions() as db:
            return db.scalar(
                select(Row.plan_json).where(
                    Row.owner_id == self._owner,
                    Row.use_model,
                    Row.model_day == day,
                    Row.signature == signature,
                )
            )
