"""校方订单先预览后提交。等待用户时不占用浏览器线程，写操作不会自动重发。"""

from concurrent.futures import TimeoutError
from dataclasses import replace
from threading import Lock
from time import monotonic, sleep
from weakref import WeakValueDictionary

from sqlalchemy.exc import SQLAlchemyError

from app.campus.identity import CampusAuthError, CampusSystem, SessionExpired
from app.services.access import request_access
from app.campus.szu.sports.cancel import CancellationResult
from app.campus.szu.sports.models import SportsError, SportsQuery
from app.campus.szu.sports.reservations import (
    CANCELLED,
    FINISHED,
    PAID,
    UNPAID,
    Decision,
    ExistingBooking,
    Receipt,
    booking_proposal,
    cancellation_proposal,
    local_key,
)
from app.services.records import storage
from app.services.sports_operations import candidates
from app.services.sports_plans import SportsPlans

RECHECK_DELAYS = (0, 0.35, 0.9)
UNCERTAIN = "校方结果尚未核实，请先查看「我的预约」，不要重复提交。"


def _selection(client, query, venue, court, *, orders, start_time=None):
    from app.services.sports import query_schedule

    if not all((query.campus, query.sport, query.day, query.time_range or start_time)):
        raise SportsError("请选择校区、项目、日期及开始时间或完整时段。")
    result = query_schedule(client, query, refresh=True, start_time=start_time)
    if result.message:
        raise SportsError(result.report)
    query = result.query
    entries = [a for a in result.catalog if a.matches(result.query)]
    matches = [
        c
        for s in result.slots
        if s.time == query.time_range
        for c in s.courts or ()
        if c.available
        and (court is None or c.name == court)
        and (venue is None or c.venue == venue)
    ]
    if len(matches) > 1:
        raise SportsError("有多个可用场地，请查询该时段的余量并指定场馆及场地名称。")
    if len(entries) != 1 or len(matches) != 1:
        raise SportsError("该时段或场地已不可选，或未能唯一定位，请重新查询。")
    return booking_proposal(
        client, entries[0], query.day, query.time_range, matches[0], orders=orders
    )


def _same_slot(order, proposal):
    r = proposal.review
    return (
        order.day == r.day
        and order.time == r.time
        and (
            order.court_id == proposal.court.wid
            if order.court_id
            else (order.venue, order.court) == (r.venue, r.court)
        )
    )


def _existing(order):
    if not order.owned:
        raise SportsError("存在同场次记录，暂时无法核实归属，未重复下单。")
    hint = ""
    if order.payable:
        hint = "可在「体育场馆 → 我的预约」点「去支付」。"
    elif order.status == UNPAID:
        hint = "请在「体育场馆 → 我的预约」核对支付状态。"
    raise ExistingBooking(
        f"{order.day} {order.time} · {order.venue} {order.court} 已有订单，状态为「{order.status}」。"
        f"未重复下单。{hint}"
    )


def _reject_duplicate(orders, proposal):
    for order in orders:
        if order.status not in (CANCELLED, FINISHED, "已失效") and _same_slot(order, proposal):
            _existing(order)


def _verify_change(client, proposal, operation, accepted, cancellation=None):
    """写请求已结束。只重查订单列表，等待校方同步，不重发写请求。"""
    review = proposal.review
    reason = "暂未查到匹配的订单"
    deadline = monotonic() + 5
    for delay in RECHECK_DELAYS:
        if delay:
            if monotonic() + delay >= deadline:
                break
            sleep(delay)
        try:
            orders = client.orders()
        except CampusAuthError:
            reason = "登录状态已变化，无法回查订单"
            break
        except Exception:
            reason = "校方订单列表暂时无法读取"
            continue
        if not client.account or local_key(client.account) != operation.account_key:
            reason = "登录身份已变化，无法回查订单"
            break
        matching = candidates(operation, orders)
        if review.cancel:
            if len(matching) == 1 and matching[0].status == CANCELLED:
                return matching[0]
            if cancellation == CancellationResult.REJECTED:
                return Receipt(
                    f"{review.summary}\n校方未接受本次取消申请。请在校方「我的预约」核对可取消时间和订单状态。",
                    "failed",
                )
            reason = (
                f"原订单仍显示「{matching[0].status}」"
                if len(matching) == 1
                else "订单列表中未能核对原订单"
            )
            continue
        if len(matching) == 1:
            order = matching[0]
            if order.status in (PAID, UNPAID):
                return order
            reason = f"已找到对应订单，校方状态为「{order.status}」"
        elif len(matching) > 1:
            reason = "同一场次有多笔新记录，无法唯一确认"
        elif operation.order_key and any(o.key == operation.order_key for o in orders):
            reason = "校方回执与订单的场地、时段或归属无法核对"
        else:
            reason = "订单列表尚未找到匹配的新记录"
    if review.cancel:
        prefix = {
            CancellationResult.ACCEPTED: "校方已受理取消请求，",
            CancellationResult.REJECTED: "校方未接受取消申请，",
        }.get(cancellation, "未收到明确的取消回执，")
    else:
        prefix = "校方已返回预约受理回执，" if accepted else ""
    return Receipt(
        f"{review.summary}\n{prefix}{reason}。请先查看「体育场馆 → 我的预约」，不要重复提交。",
        "unverified",
    )


class BookingService:
    def __init__(self, session, sessions, owner):
        self.session = session
        self.plans = SportsPlans(sessions, owner)
        self._tickets = WeakValueDictionary()
        self._lock = Lock()
        self._next_poll = 0
        self._closed = False

    def retire(self):
        with self._lock:
            self._closed = True
            self._tickets.clear()

    def _read(self, fn):
        if self._closed:
            return None
        return self.session.request(fn, read_only=True)

    @storage
    def unverified_count(self) -> int:
        """概览只读本机操作日志，不唤起校园会话。"""
        return self.plans.operations.unverified_count()

    def history(self):
        def fetch(client):
            orders = client.orders()
            self.plans.sync(client.account, orders)
            return orders

        return self._read(fetch)

    def payment(self, reference, *, open_page=False):
        """每次打开或刷新都按当前身份查原订单。不创建支付交易。"""

        def fetch(client):
            orders = client.orders()
            matches = [o for o in orders if o.owned and o.ref == reference]
            if len(matches) != 1:
                raise SportsError("当前账号无法核实这笔订单，请在「我的预约」中刷新。")
            order = matches[0]
            try:
                self.plans.sync(client.account, orders)
            except SQLAlchemyError:
                pass  # 同步本机待办失败不影响校方订单状态。
            if open_page and order.payable:
                return client.payment_page(order)
            return order

        return self._read(fetch)

    def _issue(self, proposal, operation_id):
        if operation_id:
            proposal = replace(proposal, operation_id=operation_id)
        self.plans.operations.check(proposal)
        with self._lock:
            self._tickets[id(proposal)] = proposal
        return proposal

    def book(self, query, venue, court, *, start_time=None, operation_id=None):
        def prepare(client):
            orders = client.orders()
            self.plans.sync(client.account, orders)
            # 已约场地可能已不在余量中，不能用“不可选”覆盖已有订单状态。
            existing = [
                order
                for order in orders
                if order.status in (PAID, UNPAID)
                and order.day == str(query.day)
                and order.time
                and (start_time or query.time_range)
                and (not start_time or order.time[:5] == start_time.zfill(5))
                and (not query.time_range or order.time == query.time_range)
                and order.campus.removesuffix("校区") == query.campus
                and order.sport == query.sport
                and (venue is None or order.venue == venue)
                and (court is None or order.court == court)
            ]
            if len(existing) == 1:
                _existing(existing[0])
            if existing:
                raise SportsError("这个项目在同一时段已有多笔订单，请核对「我的预约」并指定场地。")
            proposal = _selection(client, query, venue, court, orders=orders, start_time=start_time)
            _reject_duplicate(orders, proposal)
            return self._issue(proposal, operation_id)

        return self._read(prepare)

    def cancel(self, reference, *, operation_id=None):
        def prepare(client):
            orders = client.orders()
            self.plans.sync(client.account, orders)
            return self._issue(cancellation_proposal(client, orders, reference), operation_id)

        return self._read(prepare)

    def decide(self, proposal, choice, *, run_id=None):
        if proposal is None:
            raise SportsError("没有可确认的场馆操作。")
        with self._lock:
            if self._tickets.pop(id(proposal), None) is not proposal:
                raise SportsError("确认卡片已失效，请重新查询。")
        if not isinstance(choice, Decision):
            raise SportsError("没有有效的本人确认，未提交。")
        return self.session.request(
            lambda c: self._commit(c, proposal, choice, run_id), read_only=False
        )

    def _commit(self, client, proposal, choice, run_id=None):
        if (
            client.session_id is not proposal.session
            or not client.account
            or local_key(client.account) != proposal.account_key
        ):
            raise SportsError("登录会话已变化，请重新核对订单。")
        r = proposal.review
        before = client.orders()
        if r.cancel:
            fresh = cancellation_proposal(client, before, proposal.order.ref)
        else:
            _reject_duplicate(before, proposal)
            q = SportsQuery(
                campus=r.campus, sport=r.sport, mode=r.mode, day=r.day, time_range=r.time
            )
            fresh = _selection(client, q, r.venue, r.court, orders=before)
        if (
            fresh.review != proposal.review
            or fresh.account_key != proposal.account_key
            or fresh.order != proposal.order
            or fresh.court != proposal.court
            or (
                not r.cancel
                and (
                    fresh.activity.campus_code != proposal.activity.campus_code
                    or fresh.activity.sport_code != proposal.activity.sport_code
                )
            )
        ):
            raise SportsError("场地、报价或订单状态发生变化，未提交，请刷新后重新选择。")
        operation = self.plans.operations.reserve(proposal, choice, before, run_id)
        self._next_poll = 0
        receipt = self._submit_once(client, proposal, operation, before)
        return replace(receipt, operation_id=operation.operation_id)

    def _submit_once(self, client, proposal, operation, before):
        r = proposal.review
        receipt_id = None
        accepted = False
        cancellation = None
        rejected = False
        try:
            if r.cancel:
                cancellation = client.cancel_order(proposal.order, before)
            else:
                response = client.place(proposal)
                if isinstance(response, dict):
                    code = response.get("code")
                    # 乱码或缺失的回执不能当作拒绝，否则会提前放开重复提交。
                    if type(code) in (str, int) and str(code).strip():
                        rejected = str(code).strip() != "0" or response.get("success") is False
                        accepted = not rejected
                    inner = response.get("data")
                    receipt_id = (
                        inner.get("WID") if isinstance(inner, dict) else None
                    ) or response.get("WID")
        except Exception:
            # 无法确定异常发生在校方处理前还是处理后。只回查订单，不重发。
            pass
        if rejected:
            self.plans.operations.record(operation, "failed")
            return Receipt("校方未接受本次预约，请检查预约规则和场地状态。", "failed")
        if receipt_id and client.account and local_key(client.account) == operation.account_key:
            key = local_key(client.account, str(receipt_id))
            try:
                self.plans.operations.record(operation, "unverified", key)
            except SQLAlchemyError:
                # 本机临时写入失败也要按已知校方回执核查。
                operation.order_key = key
        order = _verify_change(client, proposal, operation, accepted, cancellation)
        if isinstance(order, Receipt):
            if order.status == "failed":
                self.plans.operations.record(operation, "failed")
            return order
        if r.cancel:
            text, status = "校方已确认取消预约。退款情况以校方记录为准。", "cancelled_order"
        elif order.status == UNPAID:
            text, status = (
                "已生成预约订单，状态为「待支付」。请在校方窗口完成支付，也可以从「体育场馆 → 我的预约」继续。"
                if order.payable
                else "已生成订单，校方支付状态待核对，请查看「我的预约」。",
                "pending_payment",
            )
        else:
            text, status = "校方已确认预约生效。", "booked"
        try:
            note = self.plans.settle(client.account, operation, order)
        except Exception:
            note = "本机待办或提醒未能同步，请手动核对。"
        price = (
            order.price or r.price or ("金额以校方支付页面为准" if order.payable else "校方未列出")
        )
        return Receipt(
            f"{text}\n{r.summary} · {price}\n{note}".strip(),
            status,
            payment_ref=order.ref if not r.cancel and order.payable else None,
        )

    def poll(self):
        """桌面运行时检查待支付订单和临近开场的提醒，不对空账号进行登录。"""
        if (
            self._closed
            or self.session.busy
            or self.session.paused
            or monotonic() < self._next_poll
        ):
            return None
        self._next_poll = monotonic() + 30
        try:
            if not self.plans.needs_refresh() or not self.session.automatic:
                return None
        except SQLAlchemyError:
            return None

        def check(client):
            if not self.plans.needs_refresh(client.account):
                return ()
            return self.plans.alerts(client.account, client.orders())

        return self._read(check)

    @staticmethod
    def wait(future, check, *, writing=False):
        if future is None:
            raise SportsError("场馆正在处理其他请求，本次未提交，请稍后再试。")
        while True:
            if not writing:
                check()
            try:
                return future.result(0.2)
            except TimeoutError:
                if not future.done():
                    continue
                raise SportsError(UNCERTAIN if writing else "查询超时。") from None
            except SessionExpired:
                request_access(CampusSystem.SPORTS)
                raise SportsError("请连接校园账号后在「体育场馆」核对订单。") from None
            except CampusAuthError:
                raise SportsError(UNCERTAIN if writing else "暂时无法连接体育场馆。") from None
            except SportsError:
                raise
            except Exception:
                raise SportsError(
                    UNCERTAIN if writing else "无法读取场馆记录，请稍后再试。"
                ) from None
