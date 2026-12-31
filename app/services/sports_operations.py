"""校方写入前落盘。日志没有提交参数和登录凭证，只能用来比对订单。"""

from datetime import datetime
from time import time

from sqlalchemy import func, select, update
from sqlalchemy.exc import IntegrityError, SQLAlchemyError

from app.campus.szu.sports.models import CHINA, SportsError, clocks
from app.campus.szu.sports.reservations import Order, Proposal, local_key
from app.db.models import SportsOperation

PENDING = "上次操作仍在核对中，本次未重复提交。请刷新「体育场馆 → 我的预约」。"
ACTIVE = ("unverified", "pending_payment", "booked", "cancelled_order")


def _target(proposal: Proposal):
    if proposal.order:
        return "cancel", proposal.order.key
    r = proposal.review
    return "book", local_key(r.day, r.time, proposal.court.wid)


def candidates(op: SportsOperation, orders: tuple[Order, ...]) -> list[Order]:
    """取消只认原订单。预约只看本人新增的同场次订单，有校方回执时必须匹配。"""
    matches = []
    for order in orders:
        if not order.owned or (op.order_key and op.order_key != order.key):
            continue
        if op.action == "cancel":
            if order.key == op.target_key:
                matches.append(order)
            continue
        if order.key in op.previous_keys:
            continue
        if order.court_id:
            same = local_key(order.day, order.time, order.court_id) == op.target_key
        else:
            same = local_key(order.day, order.time, order.venue, order.court) == op.location_key
        if same:
            matches.append(order)
    return matches


class SportsOperations:
    def __init__(self, sessions, owner):
        self.sessions = sessions
        self.owner = owner

    def _query(self, account):
        return select(SportsOperation).where(
            SportsOperation.owner_id == self.owner,
            SportsOperation.account_key == local_key(account),
        )

    def unverified_count(self) -> int:
        """当前工作区尚未开始、提交结果待核对的预约，不含取消请求。"""
        query = select(func.count()).select_from(SportsOperation).where(
            SportsOperation.owner_id == self.owner,
            SportsOperation.action == "book",
            SportsOperation.status == "unverified",
            SportsOperation.starts > int(time()),
        )
        with self.sessions() as db:
            return db.scalar(query) or 0

    def check(self, proposal):
        action, target = _target(proposal)
        with self.sessions() as db:
            if db.scalar(
                select(SportsOperation.operation_id).where(
                    SportsOperation.owner_id == self.owner,
                    SportsOperation.account_key == proposal.account_key,
                    SportsOperation.action == action,
                    SportsOperation.target_key == target,
                    SportsOperation.status.in_(ACTIVE),
                )
            ):
                raise SportsError(PENDING)

    def reserve(self, proposal, choice, before, run_id):
        r = proposal.review
        start = datetime.fromisoformat(r.day + "T" + clocks(r.time)[0]).replace(tzinfo=CHINA)
        action, target = _target(proposal)
        op = SportsOperation(
            owner_id=self.owner,
            operation_id=proposal.operation_id,
            run_id=run_id,
            account_key=proposal.account_key,
            action=action,
            target_key=target,
            location_key=None if r.cancel else local_key(r.day, r.time, r.venue, r.court),
            order_key=target if r.cancel else None,
            previous_keys=[]
            if r.cancel
            else [o.key for o in before if not o.day or o.day == r.day],
            starts=int(start.timestamp()),
            add_task=not r.cancel and choice.add_task,
            minutes=None if r.cancel else choice.minutes,
            status="unverified",
        )
        try:
            # 预览和提交之间可能出现另一张确认卡。唯一索引在最后一刻阻止并发提交。
            with self.sessions.begin() as db:
                db.add(op)
                db.flush()
                db.expunge(op)
        except IntegrityError:
            raise SportsError(PENDING) from None
        except SQLAlchemyError:
            raise SportsError("无法保存本机操作记录，未向校方提交。") from None
        return op

    def record(self, op, status, order_key=None):
        """记录校方受理时返回的订单摘要，或核查后推进状态。过期快照不能覆盖新状态。"""
        values = dict(status=status, order_key=order_key or op.order_key)
        if status != "unverified":
            values["previous_keys"] = []
        with self.sessions.begin() as db:
            changed = db.execute(
                update(SportsOperation)
                .where(
                    SportsOperation.owner_id == self.owner,
                    SportsOperation.account_key == op.account_key,
                    SportsOperation.operation_id == op.operation_id,
                    SportsOperation.status == op.status,
                    SportsOperation.order_key.is_(None)
                    | (SportsOperation.order_key == op.order_key),
                )
                .values(**values)
            )
            if changed.rowcount and status == "cancelled_order":
                # 取消已核实，即使下次订单列表省略已取消记录，原场次也可以重新预约。
                db.execute(
                    update(SportsOperation)
                    .where(
                        SportsOperation.owner_id == self.owner,
                        SportsOperation.account_key == op.account_key,
                        SportsOperation.action == "book",
                        SportsOperation.order_key == op.target_key,
                        SportsOperation.status.in_(("pending_payment", "booked")),
                    )
                    .values(status="closed")
                )
        if changed.rowcount:
            op.order_key = order_key or op.order_key
            op.status = status

    def outstanding(self, account):
        with self.sessions() as db:
            return db.scalars(
                self._query(account).where(
                    SportsOperation.status.in_(("unverified", "pending_payment", "booked"))
                )
            ).all()
