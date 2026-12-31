"""预约域对象。模型只使用短引用，校方主键、身份和提交字段留在本机。"""

from dataclasses import dataclass, field
from datetime import date, datetime
from hashlib import sha256
from uuid import uuid4

from .models import CHINA, MODES, Activity, Court, SportsError, clocks
from .parser import _val, price

RULE_SOURCE = "https://www1.szu.edu.cn/v.asp?id=185"
ORDERS_URL = "https://ehall.szu.edu.cn/qljfwapp/sys/lwSzuCgyy/index.do?t_s=1705628616858#/myBooking"
RULE_SECTIONS = (
    ("开放时间", "线上项目通常在前一天 12:30 开放。"),
    ("线下售票", "高尔夫练习场、元平附馆、北区篮球场和保龄球馆在线下售票。"),
    ("场次费用", "具体日期、时段及费用请查实时场地。"),
    ("取消退款", "取消资格、截止时间和退款金额以校方订单页为准。"),
    ("支付方式", "助手只提交预约，不代付。待支付订单需在校方「我的预约」完成支付。"),
)
RULES = "学校公开预订说明：" + "".join(text for _, text in RULE_SECTIONS)

PAID = "已生效"
UNPAID = "待支付"
CANCELLED = "已取消"
FINISHED = "已结束"
UNKNOWN = "待核实"


class ExistingBooking(SportsError):
    """校方已有同一场地的订单，无需再次提议或提交。"""


def booking_state(row):
    status, verify, paid = (_val(row, k) for k in ("YYZT", "VERIFY_TYPE", "SFZF"))
    if status == "CG_QX" or verify == "QX_WZF":
        return CANCELLED
    if status == "CG_WY":
        return "已失效"
    if status == "CG_WC":
        return FINISHED
    if paid == "1" and verify == "YY_CG":
        return PAID
    if paid == "0" and verify == "YY_WZF":
        return UNPAID
    return UNKNOWN


def local_key(*parts):
    return sha256("\0".join(parts).encode()).hexdigest()


@dataclass(frozen=True)
class ReferencePrice:
    day: str
    amount: str


def _paid_rate_key(row, account, status, time, amount):
    """只比较本人已付的同一票种。零交易、同行票和多人散场均不能推算单人票价。"""
    mode = _val(row, "YYLX").removesuffix(".0")
    if (
        status not in (PAID, FINISHED)
        or _val(row, "SFZF") != "1"
        or _val(row, "YYSF") != "预约人"
        or mode not in ("1", "2")
        or (mode == "2" and _val(row, "CYRS") not in ("", "1", "1.0"))
        or not amount
        or amount == "免费"
        or price({"TRANAMT": row.get("TRANAMT")}) != amount
    ):
        return None
    codes = tuple(_val(row, k) for k in ("XQWID", "XMDM", "CGDM", "CDWID"))
    if not all(codes) or not time:
        return None
    return local_key(account, *codes, mode, time)


@dataclass(frozen=True)
class Order:
    key: str = field(repr=False)
    wid: str = field(repr=False)
    court_id: str = field(repr=False)
    campus: str
    sport: str
    venue: str
    court: str
    day: str
    time: str
    price: str | None
    status: str
    owned: bool
    cancellation_allowed: bool = True
    paid_rate_key: str | None = field(default=None, repr=False)

    @property
    def ref(self):
        return self.key[:16]

    @property
    def start(self):
        try:
            return datetime.fromisoformat(self.day + "T" + clocks(self.time)[0]).replace(
                tzinfo=CHINA
            )
        except ValueError:
            return None

    @property
    def payable(self):
        return (
            self.owned
            and self.status == UNPAID
            and self.price != "免费"
            and bool(self.start and self.start > datetime.now(CHINA))
        )

    @property
    def cancellable(self):
        return bool(
            self.owned
            and self.cancellation_allowed
            and self.status in (PAID, UNPAID)
            and self.start
            and self.start > datetime.now(CHINA)
            and self.venue
            and self.court
        )

    def public(self):
        return dict(
            reference=self.ref,
            campus=self.campus,
            sport=self.sport,
            venue=self.venue,
            court=self.court,
            day=self.day,
            time=self.time,
            price=self.price,
            status=self.status,
            can_request_cancel=self.cancellable,
            can_pay=self.payable,
        )


def _order_slot(row) -> tuple[str, str]:
    """统一校方订单的日期和时段。新列表把起止日期都放在 YYSJD，不单独返回 YYRQ。"""
    days, intervals = set(), set()
    if day := _val(row, "YYRQ")[:10]:
        try:
            days.add(date.fromisoformat(day).isoformat())
        except ValueError:
            return "", ""
    for field_name in ("KYYSJD", "YYSJD", "YYSJ"):
        raw = _val(row, field_name).replace("～", "~")
        if not raw:
            continue
        left, sep, right = raw.partition("~")
        if sep and len(left.strip()) > 10:
            try:
                start = datetime.fromisoformat(left.strip())
                end = datetime.fromisoformat(right.strip())
                if (
                    start.tzinfo
                    or end.tzinfo
                    or start.second
                    or end.second
                    or start.microsecond
                    or end.microsecond
                ):
                    return "", ""
                days.add(start.date().isoformat())
                if start.date() == end.date():
                    finish = end.strftime("%H:%M")
                elif (end.date() - start.date()).days == 1 and end.hour == end.minute == 0:
                    finish = "24:00"
                else:
                    return "", ""
                raw = f"{start:%H:%M}-{finish}"
            except ValueError:
                return "", ""
        try:
            intervals.add("-".join(clocks(raw.replace("~", "-"))))
        except ValueError:
            continue
    # 多个有效字段互相矛盾时不据此核销或取消预约。
    if len(days) != 1 or len(intervals) > 1:
        return "", ""
    return days.pop(), intervals.pop() if intervals else ""


def parse_orders(fetch, account):
    if not account:
        raise SportsError("未能核对当前场馆账号，请重新登录。")
    orders = []
    seen = set()
    number, size = 1, 50
    expected = None
    invalid = "预约记录分页不完整，请刷新后再试。"
    while True:
        data = fetch(number, size)
        if not isinstance(data, dict):
            raise SportsError(invalid)
        tables = data.get("datas")
        block = tables.get("myBookingInfo", data) if isinstance(tables, dict) else data
        if not isinstance(block, dict) or not isinstance(block.get("rows"), list):
            raise SportsError(invalid)
        rows = block["rows"]
        count = _val(block, "totalSize", "total", "totalCount")
        if count:
            if not count.isdecimal() or (expected is not None and int(count) != expected):
                raise SportsError(invalid)
            expected = int(count)
        for row in rows:
            if not isinstance(row, dict) or not (wid := _val(row, "WID")) or wid in seen:
                raise SportsError(invalid)
            seen.add(wid)
            uid = _val(row, "YYRGH")
            if uid and uid != account:
                continue
            day, interval = _order_slot(row)
            status = booking_state(row) if uid else UNKNOWN
            # 与「我的预约」的操作列一致。同行人不可取消，已支付订单需校方明确允许。
            allowed = _val(row, "YYSF") != "同行人" and (
                status == UNPAID or _val(row, "KYQX").upper() == "Y"
            )
            amount = price(row)
            orders.append(
                Order(
                    local_key(account, wid),
                    wid,
                    _val(row, "CDWID"),
                    _val(row, "XQWID_DISPLAY", "XQDM_DISPLAY", "XQMC"),
                    _val(row, "XMDM_DISPLAY", "XMMC") or "体育场馆",
                    _val(row, "CGDM_DISPLAY", "CGMC", "CGBM_DISPLAY"),
                    _val(row, "CDMC", "CDWID_DISPLAY"),
                    day,
                    interval,
                    amount,
                    status,
                    bool(uid),
                    allowed,
                    _paid_rate_key(row, account, status, interval, amount),
                )
            )
        if expected is not None:
            if len(seen) > expected or (not rows and len(seen) < expected):
                raise SportsError(invalid)
            if len(seen) == expected:
                break
        elif len(rows) < size:
            break
        number += 1
    return tuple(orders)


@dataclass(frozen=True)
class Review:
    cancel: bool
    campus: str
    sport: str
    venue: str
    court: str
    day: str
    time: str
    mode: str
    price: str | None
    status: str = ""
    # 历史票价仅供展示。确认时仍单独比较本场实时报价。
    reference_price: ReferencePrice | None = field(default=None, repr=False, compare=False)

    @property
    def location(self):
        # 散场项目的场地名、项目名可能已经包含在场馆全名里。
        fields = [self.campus]
        if self.sport not in self.venue:
            fields.append(self.sport)
        fields.append(self.venue)
        if self.court not in self.venue:
            fields.append(self.court)
        return " · ".join(dict.fromkeys(filter(None, fields)))

    @property
    def summary(self):
        return f"{self.day} {self.time} · {self.location}"


@dataclass(frozen=True)
class Decision:
    add_task: bool = True
    minutes: int | None = 30

    def __post_init__(self):
        if type(self.add_task) is not bool or (
            self.minutes is not None
            and (type(self.minutes) is not int or not 0 <= self.minutes <= 1440)
        ):
            raise ValueError("提醒时间无效。")


@dataclass(frozen=True)
class Proposal:
    session: object = field(repr=False)
    review: Review
    activity: Activity | None = None
    court: Court | None = None
    order: Order | None = None
    operation_id: str = field(default_factory=lambda: uuid4().hex, repr=False, compare=False)
    account_key: str = field(default="", repr=False)


@dataclass(frozen=True)
class Receipt:
    text: str
    status: str
    payment_ref: str | None = field(default=None, repr=False)
    operation_id: str | None = field(default=None, repr=False)


@dataclass(frozen=True)
class PaymentPage:
    """仅用于应用内校方页面的单次交接，不进聊天、存储或事件。"""

    order: Order
    cookies: tuple[dict, ...] = field(default=(), repr=False)


def _reference_price(account, orders, activity, day, time, court):
    """仅在本机确认卡中展示最近一次可比票价，不参与实际计费。"""
    key = local_key(
        account,
        activity.campus_code,
        activity.sport_code,
        court.venue_code,
        court.wid,
        MODES[activity.mode].removesuffix(".0"),
        time,
    )
    matches = [
        o
        for o in orders
        if o.paid_rate_key == key and o.price and o.day and o.day < day.isoformat()
    ]
    if not matches:
        return None
    latest = max(matches, key=lambda o: o.day)
    if any(o.day == latest.day and o.price != latest.price for o in matches):
        return None
    return ReferencePrice(latest.day, latest.price)


def booking_proposal(client, activity: Activity, day: date, time: str, court: Court, *, orders=()):
    if not client.account or not court.wid or not court.venue_code or not court.available:
        raise SportsError("场地不可用或缺少校方预约标识，请刷新场地信息。")
    if datetime.fromisoformat(f"{day}T{clocks(time)[0]}").replace(tzinfo=CHINA) <= datetime.now(
        CHINA
    ):
        raise SportsError("这个时段已经开始或结束，请重新选择。")
    return Proposal(
        client.session_id,
        Review(
            False,
            activity.campus,
            activity.sport,
            court.venue,
            court.name,
            day.isoformat(),
            time,
            activity.mode,
            court.price,
            reference_price=(
                _reference_price(client.account, orders, activity, day, time, court)
                if court.price is None
                else None
            ),
        ),
        activity,
        court,
        account_key=local_key(client.account),
    )


def cancellation_proposal(client, orders, reference):
    found = [o for o in orders if o.ref == reference]
    if (
        not client.account
        or len(found) != 1
        or not found[0].cancellable
        or found[0].key != local_key(client.account, found[0].wid)
    ):
        raise SportsError("未找到这条可申请取消的本人订单，请重新查询我的预约。")
    o = found[0]
    return Proposal(
        client.session_id,
        Review(True, o.campus, o.sport, o.venue, o.court, o.day, o.time, "", o.price, o.status),
        order=o,
        account_key=local_key(client.account),
    )
