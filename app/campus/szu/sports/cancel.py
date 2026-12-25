"""校方「我的预约」的取消请求。只使用经本人确认并回查过的校方订单标识。"""

from enum import StrEnum

from .models import SportsError
from .reservations import local_key


class CancellationResult(StrEnum):
    ACCEPTED = "accepted"
    REJECTED = "rejected"
    UNKNOWN = "unknown"


def submit_cancellation(client, order, orders) -> CancellationResult:
    from .client import BASE

    # 同时段可能有多笔订单。确认卡的短引用、时间、场地都不能代替校方 WID。
    if (
        not client.account
        or not order.wid
        or order.key != local_key(client.account, order.wid)
        or not order.cancellable
        or [o for o in orders if o.wid == order.wid] != [order]
    ):
        raise SportsError("取消前无法核对本人订单或取消资格，未提交。请刷新「我的预约」。")

    # 与校方 myBooking 的确认操作一致。写入不重试，不再通过网页重复点击。
    try:
        data = client._post(
            BASE + "sportVenue/cancelSelectBookingInfo.do", {"WID": order.wid}, writing=True
        )
    except (SportsError, TimeoutError):
        # 连接超时或响应无法解析时，校方可能已处理。交由服务层只读回查。
        return CancellationResult.UNKNOWN
    if not isinstance(data, dict):
        return CancellationResult.UNKNOWN
    code = data.get("code")
    if data.get("success") is False:
        return CancellationResult.REJECTED
    if isinstance(code, bool) or not isinstance(code, (int, str)) or not str(code).strip():
        return CancellationResult.UNKNOWN
    return CancellationResult.ACCEPTED if str(code) == "0" else CancellationResult.REJECTED
