"""预约生效后才联动本机待办。轮询只跟踪用户同意联动的订单。"""

from time import time

from sqlalchemy import select, update

from app.campus.szu.sports.reservations import CANCELLED, FINISHED, PAID, UNPAID, local_key
from app.db.history import MAIN
from app.db.models import SportsPlan
from app.db.tasks import TaskBoard, TaskConflict, TaskDraft


class SportsPlans:
    def __init__(self, sessions, owner):
        self.sessions = sessions
        self.owner = owner
        self.board = TaskBoard(sessions, owner, MAIN)

    def track(self, account, order, decision):
        if not (decision.add_task or decision.minutes is not None):
            return ""
        if not order.start or order.status not in (PAID, UNPAID):
            return "暂未联动待办和提醒。"
        starts = int(order.start.timestamp())
        with self.sessions.begin() as db:
            if not db.get(SportsPlan, (self.owner, order.key)):
                db.add(
                    SportsPlan(
                        owner_id=self.owner,
                        order_key=order.key,
                        account_key=local_key(account),
                        pending=True,
                        starts=starts,
                        add_task=decision.add_task,
                        remind_at=starts - 60 * decision.minutes
                        if decision.minutes is not None
                        else None,
                    )
                )
        if order.status == UNPAID:
            return "核实支付并生效后再联动所选待办和提醒。"
        return self.sync_one(order)

    def sync_one(self, order):
        key = (self.owner, order.key)
        with self.sessions() as db:
            plan = db.get(SportsPlan, key)
        if not plan or not order.owned:
            return ""
        if order.status in (CANCELLED, "已失效", FINISHED):
            message = ""
            if plan.task_id and order.status != FINISHED:
                task = next((t for t in self.board.tasks() if t.id == plan.task_id), None)
                if task and task.version == 1:
                    self.board.cancel_tasks((task,))
                    message = "已移除关联待办。"
                elif task:
                    message = "已保留你修改过的待办。"
            with self.sessions.begin() as db:
                db.delete(plan)
            return message + ("已关闭到场提醒。" if plan.remind_at else "")
        if not plan.pending or order.status != PAID or not order.start:
            return ""
        if int(order.start.timestamp()) != plan.starts:
            return "订单时间已变化，未联动。"
        message = ""
        if plan.add_task:
            draft = TaskDraft(
                title=f"{order.sport} · {order.venue} {order.court} {order.day} {order.time}"[:100],
                due=f"{order.day} {order.time[:5]}",
                progress="场馆预约已生效",
            )
            try:
                task = self.board.save(draft, interaction_id="sports-" + order.key)
                plan.task_id = task.id
                message = "已加入「正在做」。"
            except TaskConflict:
                message = "已有同名待办，未重复添加。"
        plan.pending = False
        with self.sessions.begin() as db:
            db.merge(plan)
        if plan.remind_at:
            message += f"已设置提前 {(plan.starts - plan.remind_at) // 60} 分钟提醒。"
        return message

    def sync(self, account, orders):
        with self.sessions() as db:
            keys = set(
                db.scalars(
                    select(SportsPlan.order_key).where(
                        SportsPlan.owner_id == self.owner,
                        SportsPlan.account_key == local_key(account),
                    )
                )
            )
        for order in orders:
            if order.key in keys:
                self.sync_one(order)

    def needs_refresh(self, account=None):
        now = int(time())
        query = select(SportsPlan.order_key).where(
            SportsPlan.owner_id == self.owner,
            SportsPlan.starts >= now - 60,
            (SportsPlan.pending | (SportsPlan.remind_at <= now)),
        )
        if account is not None:
            query = query.where(SportsPlan.account_key == local_key(account))
        with self.sessions() as db:
            return db.scalar(query.limit(1)) is not None

    def alerts(self, account, orders):
        self.sync(account, orders)
        now = int(time())
        messages = []
        with self.sessions.begin() as db:
            for order in orders:
                if order.status != PAID or not order.owned or not order.start:
                    continue
                claimed = db.execute(
                    update(SportsPlan)
                    .where(
                        SportsPlan.owner_id == self.owner,
                        SportsPlan.account_key == local_key(account),
                        SportsPlan.order_key == order.key,
                        SportsPlan.pending.is_(False),
                        SportsPlan.remind_at <= now,
                        SportsPlan.starts >= now - 60,
                        SportsPlan.starts == int(order.start.timestamp()),
                    )
                    .values(remind_at=None)
                )
                if claimed.rowcount:
                    messages.append(f"{order.time} · {order.venue} {order.court} · {order.sport}")
        return tuple(messages)
