"""公文通只读客户端。认证在 Playwright 独立浏览器中完成。"""

import time
import warnings
from collections.abc import Callable
from contextlib import ExitStack
from datetime import date
from pathlib import Path
from urllib.parse import quote, urlsplit

from playwright.sync_api import BrowserContext, Error, TimeoutError, sync_playwright

from .auth import CaptchaPrompt, Credentials, check_challenge, official_login, submit_form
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
    """在同一个 with 块中复用浏览器会话。退出后不保存登录状态。"""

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
        try:
            engine = self._stack.enter_context(sync_playwright()).chromium
            channel = None if Path(engine.executable_path).is_file() else "chrome"
            browser = self._stack.enter_context(
                engine.launch(channel=channel, headless=self._headless)
            )
            self._context = self._stack.enter_context(browser.new_context(accept_downloads=False))
        except Error:
            self._stack.close()
            raise BoardError(
                "无法打开浏览器。可安装 Chrome，或运行 uv run --extra szu python -m playwright install chromium"
            ) from None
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

    def login(
        self,
        *,
        timeout: int = 180,
        credentials: Credentials | None = None,
        captcha: CaptchaPrompt | None = None,
    ) -> bool:
        """每次最多提交一次。仅在确认已进入公文通后返回是否使用了指定凭据。"""
        self._check_active()
        context = self._browser
        submitted = selected = False
        try:
            page = context.new_page()
            page.set_default_timeout(5000)
            page.goto(BOARD_HOME, wait_until="domcontentloaded", timeout=30_000)
            deadline = time.monotonic() + timeout
            while time.monotonic() < deadline:
                self._check_active()
                pages = context.pages
                if not pages:
                    raise LoginRequired("登录窗口已关闭。")
                # 学校门户可能在新标签页打开公文通。不轮询学校服务器。
                for tab in pages:
                    url = urlsplit(tab.url)
                    if (
                        url.scheme == "https"
                        and url.netloc == "www1.szu.edu.cn"
                        and url.path.lower().startswith("/board/")
                        and tab.locator('a[href*="view.asp" i]').count()
                    ):
                        return submitted
                    if not credentials:
                        continue
                    if tab == page and official_login(tab.url):
                        if not submitted and tab.locator("form#pwdFromId:visible").count() == 1:
                            self._check_active()
                            submit_form(tab, credentials, captcha, self._check_active)
                            submitted = True
                        elif submitted:
                            check_challenge(tab)
                    elif (
                        not selected
                        and url.scheme == "https"
                        and url.netloc in ("www1.szu.edu.cn", "www.szu.edu.cn")
                    ):
                        reader = tab.get_by_text("阅览用户", exact=True).first
                        if reader.is_visible():
                            reader.click(timeout=5000)
                            selected = True
                pages[-1].wait_for_timeout(400)
        except TimeoutError:
            raise BoardError("连接公文通超时，请检查网络或稍后重试。") from None
        except Error:
            raise BoardError("学校登录流程中断，请检查网络或重新登录。") from None
        if credentials:
            raise LoginRequired("后台登录超时，学校可能要求额外验证。请稍后手动重试。")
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
