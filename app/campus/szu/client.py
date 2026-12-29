"""公文通只读客户端。认证在 Playwright 独立浏览器中完成。"""

import time
import warnings
from collections.abc import Callable
from contextlib import ExitStack
from datetime import date
from urllib.parse import quote, urlsplit

from playwright.sync_api import BrowserContext, Error, TimeoutError

from app.campus.identity import SiteSession

from .auth import AUTH_URL, CASLogin, CaptchaPrompt, Credentials, check_sso, non_login_redirect
from .browser import campus_browser
from .session import restore_cookies, site_cookies
from .parser import decode_html, parse_detail, parse_list
from .schemas import (
    BOARD_HOME,
    CATEGORIES,
    BoardError,
    LoginRequired,
    NoticeDetail,
    NoticePreview,
    NoticeRef,
    category_name,
)


def _latest(items: list[NoticePreview], limit: int) -> list[NoticePreview]:
    if limit < 1:
        raise ValueError("条数必须为正数。")
    by_id = {}
    for item in items:
        by_id.setdefault(item.notice_id, item)
    return sorted(by_id.values(), key=lambda item: item.listed_on or date.min, reverse=True)[:limit]


class SZUNoticeClient:
    """浏览器仅在当前工作线程存活，认证服务负责会话的保存和恢复。"""

    def __init__(self, *, cancelled: Callable[[], bool] | None = None, headless: bool = False):
        self._cancelled = cancelled
        self._headless = headless
        self._context: BrowserContext | None = None
        self._stack = ExitStack()

    def _check_active(self):
        if self._cancelled and self._cancelled():
            # 与认证失效相同，立即停止整个批次，不能当成单个栏目失败。
            raise LoginRequired("已取消公文通请求。")

    def __enter__(self):
        if self._context is not None:
            raise BoardError("客户端已打开。")
        self._context = self._stack.enter_context(
            campus_browser(headless=self._headless, error=BoardError)
        )
        return self

    def __exit__(self, *_):
        self._context = None
        self._stack.close()

    @property
    def window_open(self) -> bool:
        return bool(self._context and self._context.pages)

    @property
    def _browser(self) -> BrowserContext:
        if self._context is None:
            raise BoardError("请在 with SZUNoticeClient() as client 中使用。")
        return self._context

    def session_cookies(self):
        return site_cookies(self._browser.cookies([BOARD_HOME]), BOARD_HOME)

    def sso_cookies(self) -> tuple[dict, ...]:
        return site_cookies(self._browser.cookies([AUTH_URL]), AUTH_URL)

    def restore_sso(self, session: SiteSession, *, verification=None) -> None:
        """只访问业务入口，让官方页面使用已有 CAS 会话，不填表、不提交密码。"""
        self._check_active()
        restore_cookies(self._browser, AUTH_URL, session)
        self._enter(None, timeout=10, verification=verification)

    def restore(self, session, *, verification=None):
        self._check_active()
        restore_cookies(self._browser, BOARD_HOME, session)
        # 不跟随登录跳转，直接校验首页是否为可用的公文列表。
        parse_list(self._get(BOARD_HOME))
        self._browser.new_page()

    def login(
        self,
        *,
        timeout: int = 180,
        credentials: Credentials | None = None,
        captcha: CaptchaPrompt | None = None,
    ) -> bool:
        """每次最多提交一次。仅在确认已进入公文通后返回是否使用了指定凭据。"""
        return self._enter(CASLogin(credentials, captcha, self._check_active), timeout=timeout)

    def _enter(self, cas: CASLogin | None, *, timeout: int, verification=None) -> bool:
        self._check_active()
        context = self._browser
        flow = cas or CASLogin(None, verification, self._check_active)
        selected = False
        try:
            page = context.new_page()
            page.set_default_timeout(5000)
            response = page.goto(BOARD_HOME, wait_until="domcontentloaded", timeout=30_000)
            if response and response.ok is False:
                if cas is None:
                    # 站点拒绝访问不表示整个校园账号已过期。
                    check_sso(page, response.status)
                elif response.status == 401:
                    raise LoginRequired("公文通需要重新验证，请在校园账号中登录。")
                raise BoardError("公文通暂时无法访问，请稍后重试。")
            deadline = time.monotonic() + timeout
            automated = cas is None or cas.credentials is not None
            while flow.waiting(timeout) if automated else time.monotonic() < deadline:
                self._check_active()
                pages = context.pages
                if not pages:
                    raise BoardError("登录窗口已关闭。")
                if page not in pages:
                    flow.close()
                # 学校门户可能在新标签页打开公文通。不轮询学校服务器。
                for tab in pages:
                    url = urlsplit(tab.url)
                    if (
                        url.scheme == "https"
                        and url.netloc == "www1.szu.edu.cn"
                        and url.path.lower().startswith("/board/")
                        and tab.locator('a[href*="view.asp" i]').count()
                    ):
                        return bool(cas and cas.submitted)
                    if cas is None and tab != page:
                        check_sso(tab)
                    elif not automated:
                        continue
                    elif tab == page and flow.handle(tab):
                        continue
                    if (
                        not selected
                        and url.scheme == "https"
                        and url.netloc in ("www1.szu.edu.cn", "www.szu.edu.cn")
                    ):
                        reader = tab.get_by_text("阅览用户", exact=True).first
                        if reader.is_visible():
                            reader.click(timeout=5000)
                            selected = True
                pages[-1].wait_for_timeout(25 if flow.verifying else 400)
        except TimeoutError:
            raise BoardError("连接公文通超时，请检查网络或稍后重试。") from None
        except Error:
            raise BoardError("学校登录流程中断，请检查网络或重新登录。") from None
        finally:
            flow.close()
        if cas is None:
            raise BoardError("暂时无法确认公文通状态，请稍后重试。")
        if cas.credentials:
            raise cas.timeout_error(page, "公文通列表")
        raise LoginRequired("等待登录超时，请登录后选择「阅览用户」并进入公文通列表。")

    def _get(self, url: str) -> str:
        """用浏览器的同一会话请求页面，禁止自动跟随抓取请求的跳转。"""
        for attempt in range(2):
            self._check_active()
            try:
                response = self._browser.request.get(url, max_redirects=0, timeout=15_000)
                try:
                    self._check_active()
                    status = response.status
                    if status == 200:
                        return decode_html(response.body())
                    if url == BOARD_HOME and non_login_redirect(response, url):
                        raise BoardError("公文通暂时未返回列表，请稍后重试。")
                finally:
                    response.dispose()
            except Error:
                if attempt:
                    raise BoardError("公文通连接失败，请检查网络或浏览器窗口。") from None
            else:
                if 300 <= status < 400 or status in (401, 403):
                    if url == BOARD_HOME:
                        raise LoginRequired("无法访问公文通首页，请重新登录并确认阅览权限。")
                    # 单条失效不等于整个会话过期。仅在异常时回查首页。
                    parse_list(self._get(BOARD_HOME))
                    raise BoardError("本条公文或栏目无法访问，请在公文通核对原文或权限。")
                if status < 500 or attempt:
                    raise BoardError(f"公文通返回 HTTP {status}，请稍后重试。")
            time.sleep(0.5)

    def _section(self, category: str) -> list[NoticePreview]:
        name = category_name(category)
        param = quote(CATEGORIES[name], encoding="gbk")
        html = self._get(f"{BOARD_HOME}infolist.asp?infotype={param}")
        return parse_list(html, name)

    def get_notices(self, category: str, *, limit: int = 30) -> list[NoticePreview]:
        """读取一个栏目列表页，支持「讲座」和「学术讲座」两种写法。"""
        return _latest(self._section(category), limit)

    def get_latest(
        self, *, limit: int = 10, include_categories: bool = False
    ) -> list[NoticePreview]:
        """默认仅读取首页。可合并六个栏目各自的第一页，不自动下载正文。"""
        items = parse_list(self._get(BOARD_HOME))
        if include_categories:
            for name in CATEGORIES:
                try:
                    items.extend(self._section(name)[:30])
                except LoginRequired:
                    raise
                except BoardError as exc:
                    warnings.warn(f"{name}未能同步，结果可能不完整。{exc}", stacklevel=2)
        return _latest(items, limit)

    def get_detail(self, notice_id: str | int | NoticePreview) -> NoticeDetail:
        """只接受公文编号或列表返回的条目。每次重新获取，保留同一 ID 的最新内容。"""
        if isinstance(notice_id, NoticePreview):
            ref = notice_id
        else:
            ref = NoticeRef(notice_id=str(notice_id))
        return parse_detail(self._get(ref.url), ref)
