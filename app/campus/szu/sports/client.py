"""深大办事大厅体育场馆。查询和确认后的写操作共享同一认证会话。"""

import json
from contextlib import contextmanager
from enum import StrEnum
from time import monotonic
from urllib.parse import urlsplit

from playwright.sync_api import Error, TimeoutError

from app.campus.identity import CampusAuthError, SessionExpired
from app.campus.szu.auth import CASLogin
from app.campus.szu.browser import campus_browser
from app.campus.szu.session import restore_cookies, site_cookies

from . import parser
from .models import MODES, SportsError

BASE = "https://ehall.szu.edu.cn/qljfwapp/sys/lwSzuCgyy/"
ENTRY = BASE + "index.do?t_s=1705628616858#/sportVenue"


class Endpoint(StrEnum):
    ORDERS = "modules/myBooking/myBookingInfo.do"
    CATALOG = "sportVenue/getSportVenueData.do"
    DATES = "sportVenue/getRqList.do"
    TIMES = "sportVenue/getTimeList.do"
    COURTS = "modules/sportVenue/getOpeningRoom.do"


@contextmanager
def open_client(cancelled):
    with campus_browser(headless=True, error=CampusAuthError) as context:
        yield SportsClient(context, cancelled)


class SportsClient:
    def __init__(self, context, cancelled):
        self._context = context
        self._cancelled = cancelled
        self._directory = None
        self.account = self._name = ""
        self.session_id = object()

    def _check(self):
        if self._cancelled():
            raise CampusAuthError("已停止体育场馆查询。")

    def session_cookies(self):
        return site_cookies(self._context.cookies([ENTRY]), ENTRY)

    def restore(self, session):
        self._check()
        restore_cookies(self._context, ENTRY, session)
        self._enter(None, timeout=10)
        if not self.account or self.account != session.account:
            raise SessionExpired("场馆会话与保存的账号不符，请手动登录。")

    def login(self, *, credentials, captcha, timeout):
        return self._enter(CASLogin(credentials, captcha, self._check), timeout)

    def _enter(self, cas, timeout):
        self._check()
        try:
            page = self._context.new_page()
            page.set_default_timeout(5000)
            page.goto(ENTRY, wait_until="domcontentloaded", timeout=30_000)
            deadline = monotonic() + timeout
            while monotonic() < deadline:
                self._check()
                if page.is_closed():
                    raise CampusAuthError("场馆登录页面已关闭。")
                target = urlsplit(page.url)
                if (target.scheme, target.netloc, target.path) == (
                    "https",
                    "ehall.szu.edu.cn",
                    "/qljfwapp/sys/lwSzuCgyy/index.do",
                ):
                    # 仅在校方页面读取提交所需的身份字段。只保留在这个客户端内。
                    identity = page.evaluate("""() => {
                        if (location.origin !== 'https://ehall.szu.edu.cn' ||
                            location.pathname !== '/qljfwapp/sys/lwSzuCgyy/index.do') return null
                        const uid = typeof USERID === 'undefined' ? '' : String(USERID || '')
                        const name = typeof USER_INFO === 'undefined' ? '' : String(USER_INFO?.userName || '')
                        return uid || name ? [uid.trim(), name.trim()] : null
                    }""")
                    if identity:
                        self.account, self._name = identity
                        return cas.submitted if cas else False
                elif cas is None:
                    raise SessionExpired("场馆会话已失效，请手动登录。")
                else:
                    cas.handle(page)
                page.wait_for_timeout(350)
        except TimeoutError:
            raise CampusAuthError("连接体育场馆超时，请检查校园网后重试。") from None
        except Error:
            raise CampusAuthError("无法连接体育场馆，请检查网络并重试。") from None
        raise CampusAuthError("未能确认场馆登录状态，请在「体育场馆」重新登录。")

    def read(self, endpoint: Endpoint, **params):
        return self._post(BASE + endpoint.value, params)

    def _post(self, url, params, *, writing=False):
        self._check()
        try:
            response = self._context.request.post(
                url,
                form=params,
                max_redirects=0,
                timeout=12000,
                headers={
                    "Accept": "application/json, text/javascript, */*; q=0.01",
                    "X-Requested-With": "XMLHttpRequest",
                    "Referer": ENTRY.split("#")[0],
                    "Origin": "https://ehall.szu.edu.cn",
                },
            )
            try:
                self._check()
                if (
                    300 <= response.status < 400
                    or response.status in (401, 403)
                    or response.url != url
                ):
                    raise SessionExpired("体育场馆登录已失效，请重新登录。")
                if not response.ok:
                    raise SportsError("校方场馆服务暂时不可用，请稍后重试。")
                body = response.text().lstrip("\ufeff \r\n\t")
            finally:
                response.dispose()
        except TimeoutError:
            raise SportsError("校方场馆查询超时，请稍后重试。") from None
        except Error:
            if not self._context.pages:
                raise SessionExpired("体育场馆会话已结束。") from None
            raise SportsError("无法读取场馆数据，请检查网络后重试。") from None
        if body.startswith("<"):
            raise SessionExpired("校方返回了网页，请重新登录体育场馆。")
        try:
            data = json.loads(body)
        except ValueError:
            raise SportsError("无法解析校方场馆数据，请稍后再试。") from None
        if isinstance(data, dict):
            code = str(data.get("code", ""))
            if code in ("401", "403"):
                raise SessionExpired("体育场馆登录已失效。")
            if writing:
                return data
            if code not in ("", "0", "200") or data.get("success") is False:
                raise SportsError("校方没有完成本次场馆查询，请稍后刷新。")
        return data

    def directory(self, *, refresh=False):
        # 仅短暂复用同一会话的目录、开放日。时段和场地余量从不缓存。
        if refresh or not self._directory or monotonic() - self._directory[0] >= 60:
            activities = parser.catalog(self.read(Endpoint.CATALOG))
            dates = parser.open_dates(self.read(Endpoint.DATES))
            self._directory = (monotonic(), activities, dates)
        return self._directory[1:]

    def times(self, activity, day):
        return parser.time_slots(
            self.read(
                Endpoint.TIMES,
                XQ=activity.campus_code,
                YYRQ=day.isoformat(),
                YYLX=MODES[activity.mode],
                XMDM=activity.sport_code,
            )
        )

    def courts(self, activity, day, time):
        start, end = time.split("-")
        return parser.courts(
            self.read(
                Endpoint.COURTS,
                XMDM=activity.sport_code,
                YYRQ=day.isoformat(),
                YYLX=MODES[activity.mode],
                KSSJ=start,
                JSSJ=end,
                XQDM=activity.campus_code,
            ),
            activity,
            day,
            time,
        )

    def orders(self):
        from .reservations import parse_orders

        return parse_orders(
            lambda page, size: self.read(Endpoint.ORDERS, pageNumber=str(page), pageSize=str(size)),
            self.account,
        )

    def payment_page(self, order):
        """新建的应用内窗口只复用办事大厅本站会话，不转交 CAS、父域或支付网关的 Cookie。"""
        from .reservations import ORDERS_URL, PaymentPage

        self._check()
        cookies = tuple(
            {key: cookie[key] for key in ("name", "value", "path", "httpOnly")}
            for cookie in self._context.cookies([ORDERS_URL])
            if cookie["domain"] == "ehall.szu.edu.cn"
        )
        return PaymentPage(order, cookies)

    def place(self, proposal):
        """调用方已核对本次确认的会话、时间、价格和场地。单次提交，不调用支付接口。"""
        review, activity, court = proposal.review, proposal.activity, proposal.court
        start, end = review.time.split("-")
        params = {
            "DHID": "",
            "YYRGH": self.account,
            "YYRXM": self._name,
            "CYRS": "1" if activity.mode == "散场" else "",
            "CQBM": court.area_code,
            "CGDM": court.venue_code,
            "CDWID": court.wid,
            "XMDM": activity.sport_code,
            "XQWID": activity.campus_code,
            "KYYSJD": review.time,
            "YYRQ": review.day,
            "YYLX": MODES[activity.mode],
            "YYKS": f"{review.day} {start}",
            "YYJS": f"{review.day} {end}",
            "PC_OR_PHONE": "pc",
        }
        return self._post(BASE + "sportVenue/insertVenueBookingInfo.do", params, writing=True)

    def cancel_order(self, order, orders):
        from .cancel import submit_cancellation

        return submit_cancellation(self, order, orders)
