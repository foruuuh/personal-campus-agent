"""深大办事大厅体育场馆。查询和确认后的写操作共享同一认证会话。"""

import json
from collections.abc import Callable
from contextlib import contextmanager
from datetime import datetime
from enum import StrEnum
from time import monotonic
from urllib.parse import urlsplit

from bs4 import BeautifulSoup
from playwright.sync_api import Error, TimeoutError

from app.campus.identity import (
    CampusAuthError,
    ConnectionLost,
    SessionExpired,
    SiteOffline,
    SiteSession,
)
from app.campus.szu.auth import AUTH_URL, CASLogin, check_sso, non_login_redirect
from app.campus.szu.browser import campus_browser
from app.campus.szu.session import restore_cookies, site_cookies
from app.campus.szu.verification import during_navigation

from . import parser
from .models import CHINA, MODES, SportsError

BASE = "https://ehall.szu.edu.cn/qljfwapp/sys/lwSzuCgyy/"
ENTRY = BASE + "index.do?t_s=1705628616858#/sportVenue"


def _is_entry(url: str) -> bool:
    # 核对协议、主机和路径，忽略查询参数与前端路由。
    return urlsplit(url)[:3] == urlsplit(ENTRY)[:3]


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
    # 仅在账号服务处理登录、恢复的调用期间有效。单独使用时仍要求同号。
    portal_check: Callable[[str, str, bool], None] | None = None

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

    def sso_cookies(self) -> tuple[dict, ...]:
        return site_cookies(self._context.cookies([AUTH_URL]), AUTH_URL)

    def restore_sso(self, session: SiteSession, *, verification=None) -> None:
        """让办事大厅自行发起官方 SSO 跳转，恢复后仍核对办事大厅身份。"""
        self._check()
        restore_cookies(self._context, AUTH_URL, session)
        self._enter(CASLogin(None, verification, self._check), expected=session.account, timeout=10)

    def restore(self, session: SiteSession, *, verification=None) -> None:
        self._check()
        restore_cookies(self._context, ENTRY, session)
        self._enter(
            CASLogin(None, verification, self._check),
            expected=session.account,
            timeout=10,
            site_only=True,
        )

    def login(self, *, credentials, captcha, timeout):
        cas = CASLogin(credentials, captcha, self._check)
        return self._enter(cas, expected=credentials.account, timeout=timeout)

    @staticmethod
    def _identity(tab):
        if not _is_entry(tab.url):
            return None
        # 脚本执行时再次校验页面，避免跨越一次导航读错身份。
        try:
            return tab.evaluate("""() => {
                if (location.origin !== 'https://ehall.szu.edu.cn' ||
                    location.pathname !== '/qljfwapp/sys/lwSzuCgyy/index.do' ||
                    document.readyState === 'loading') return null
                const raw = typeof USERID === 'undefined' ? null : USERID
                if (typeof raw !== 'string' && !Number.isSafeInteger(raw)) return null
                const uid = String(raw).trim()
                const name = typeof USER_INFO === 'undefined' ? null : USER_INFO?.userName
                if (!uid || ['null', 'undefined', 'loading'].includes(uid.toLowerCase())) return null
                return [uid, typeof name === 'string' ? name.trim() : '']
            }""")
        except Error as exc:
            if during_navigation(exc):
                return None
            raise

    def _stable_identity(self, tab, expected, *, submitted):
        identity = self._identity(tab)
        if not identity or not identity[0] or identity[0] == expected:
            return identity
        if submitted:
            # 只等待同一页的脚本完成初始化。不能换标签找一个碰巧匹配的账号。
            for _ in range(5):
                self._check()
                tab.wait_for_timeout(400)
                previous, current = identity, self._identity(tab)
                if current and current[0] == expected:
                    return current
                identity = current
            if not identity or identity != previous:
                raise CampusAuthError("办事大厅身份仍在变化，未保存本次会话。")
        return identity

    def _enter(self, cas: CASLogin, *, expected: str, timeout: int, site_only=False):
        self._check()
        # 只看本次导航新开的页，已有页不能证明本次登录成功。
        opened = []

        def remember_page(tab):
            opened.append(tab)

        listening = False
        try:
            page = self._context.new_page()
            self._context.on("page", remember_page)
            listening = True
            page.set_default_timeout(5000)
            try:
                response = page.goto(ENTRY, wait_until="domcontentloaded", timeout=30_000)
            except Error:
                if site_only:
                    raise SiteOffline("未能连接体育场馆，已保留会话。") from None
                raise
            if response and response.ok is False:
                if cas.credentials is None:
                    check_sso(page, response.status)
                    # 场馆入口的 401 只能判定本站票据失效，不足以撤销共享票据。
                    if site_only and response.status == 401 and _is_entry(page.url):
                        raise SessionExpired("体育场馆会话已失效。")
                elif response.status == 401:
                    raise SessionExpired("场馆需要重新验证，请在校园账号中登录。")
                raise CampusAuthError("体育场馆暂时无法访问，请稍后重试。")
            while cas.waiting(timeout):
                self._check()
                tabs = [tab for tab in (page, *opened) if not tab.is_closed()]
                if not tabs:
                    raise CampusAuthError("场馆登录页面已关闭。")
                matched = source = None
                for tab in tabs:
                    identity = self._stable_identity(tab, expected, submitted=cas.submitted)
                    if identity and identity[0]:
                        if matched and matched[0] != identity[0]:
                            raise CampusAuthError("校方页面返回多个不同身份，已停止登录。")
                        matched, source = identity, tab
                if matched:
                    cas.close()
                    uid, name = matched
                    if self.portal_check:
                        self.portal_check(uid, name, cas.submitted)
                    elif uid != expected:
                        raise SessionExpired("办事大厅身份与校园账号不一致，未保存本次会话。")
                    self._check()
                    # 人工核对期间页面可能跳转。重新读取原页和同一次导航的新页，不发网络请求。
                    if source.is_closed() or self._identity(source) != matched:
                        raise CampusAuthError("核对期间校方身份发生变化，未保存本次会话。")
                    for other in (page, *opened):
                        if other is source or other.is_closed():
                            continue
                        current = self._identity(other)
                        if current and current[0] != uid:
                            raise CampusAuthError("校方页面返回多个不同身份，已停止登录。")
                    self.account, self._name = matched
                    return cas.submitted
                # 附加页仅用于核对身份，密码表单只在初始页处理。
                if page in tabs:
                    submitted = cas.submitted
                    cas.handle(page)
                    if not submitted and cas.submitted:
                        continue  # 点击后可能已打开新页并关闭原页。
                else:
                    cas.close()
                waiting = tabs[-1]
                try:
                    waiting.wait_for_timeout(25 if cas.verifying else 350)
                except Error:
                    # 校方脚本可能在这段等待中打开新标签并关闭原页。
                    if not waiting.is_closed():
                        raise
        except TimeoutError:
            raise CampusAuthError("连接体育场馆超时，请检查校园网后重试。") from None
        except Error:
            raise CampusAuthError("无法连接体育场馆，请检查网络并重试。") from None
        finally:
            if listening:
                self._context.remove_listener("page", remember_page)
            cas.close()
        if cas.credentials is not None:
            raise cas.timeout_error(page, "办事大厅返回的身份编号")
        raise CampusAuthError("暂时无法确认场馆状态，请稍后重试。")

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
                if 300 <= response.status < 400:
                    if non_login_redirect(response, url):
                        raise SportsError("校方场馆服务暂时未返回数据，请稍后重试。")
                    raise SessionExpired("体育场馆登录已失效，请重新登录。")
                if response.status == 403:
                    raise SportsError("校方拒绝本次访问，请核对场馆使用权限。")
                if response.status == 401 or response.url != url:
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
                if writing:
                    raise CampusAuthError("体育场馆连接已关闭，请先核对预约结果。") from None
                raise ConnectionLost("体育场馆连接已关闭，请重新连接。") from None
            raise SportsError("无法读取场馆数据，请检查网络后重试。") from None
        if body.startswith("<"):
            doc = BeautifulSoup(body, "html.parser")
            if (
                doc.select_one('form#pwdFromId, input[type="password"]')
                or doc.get_text(strip=True).casefold() == "login"
                or (doc.title and "统一身份认证" in doc.title.get_text())
            ):
                raise SessionExpired("校方要求重新验证，请在校园账号中登录。")
            raise SportsError("场馆暂时未返回有效数据，请稍后重试。")
        try:
            data = json.loads(body)
        except ValueError:
            raise SportsError("无法解析校方场馆数据，请稍后再试。") from None
        if isinstance(data, dict):
            code = str(data.get("code", ""))
            if code == "403":
                raise SportsError("校方拒绝本次访问，请核对场馆使用权限。")
            if code == "401":
                raise SessionExpired("体育场馆登录已失效。")
            if writing:
                return data
            if code not in ("", "0", "200") or data.get("success") is False:
                raise SportsError("校方没有完成本次场馆查询，请稍后刷新。")
        return data

    def directory(self, *, refresh=False):
        # 仅短暂复用同一会话的目录、开放日。时段和场地余量从不缓存。
        today = datetime.now(CHINA).date()
        if (
            refresh
            or not self._directory
            or today != self._directory[0]
            or monotonic() - self._directory[1] >= 60
        ):
            activities = parser.catalog(self.read(Endpoint.CATALOG))
            dates = parser.open_dates(self.read(Endpoint.DATES))
            self._directory = (today, monotonic(), activities, dates)
        return self._directory[2:]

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
