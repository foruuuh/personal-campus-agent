"""只在学校统一认证页操作可见的密码表单。验证图片由本人填写。"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from typing import TYPE_CHECKING
from urllib.parse import urlsplit

from app.campus.identity import Credentials

if TYPE_CHECKING:
    from playwright.sync_api import Page

from .schemas import LoginRequired

AUTH_HOST = "authserver.szu.edu.cn"
AUTH_PATH = "/authserver/login"
CaptchaPrompt = Callable[[bytes], str | None]


def official_login(url: str) -> bool:
    target = urlsplit(url)
    return target.scheme == "https" and target.netloc == AUTH_HOST and target.path == AUTH_PATH


@dataclass(slots=True)
class CASLogin:
    """单次校方认证。目标系统自行判断是否已成功进入，表单最多提交一次。"""

    credentials: Credentials | None = field(repr=False)
    captcha: CaptchaPrompt | None = field(repr=False)
    check_active: Callable[[], None] = field(repr=False)
    submitted: bool = field(default=False, init=False)

    def handle(self, page: Page) -> bool:
        """仅接管校方统一认证页，其他页面仍由业务客户端处理。"""
        if self.credentials is None or not official_login(page.url):
            return False
        if self.submitted:
            check_challenge(page)
        elif page.locator("form#pwdFromId:visible").count() == 1:
            self.check_active()
            submit_form(page, self.credentials, self.captcha, self.check_active)
            self.submitted = True
        return True


def submit_form(
    page: Page, login: Credentials, captcha: CaptchaPrompt | None, check_active: Callable[[], None]
) -> None:
    # 页面含两个同名表单。只在顶层学校页面操作当前可见的那一个。
    form = page.locator("form#pwdFromId:visible")

    def verify():
        check_active()
        if not official_login(page.url) or not form.evaluate(
            """f => {
                const url = new URL(f.action)
                return location.origin === 'https://authserver.szu.edu.cn'
                    && f.method === "post" && url.origin === location.origin
                    && url.pathname === location.pathname && window === window.top
            }"""
        ):
            raise LoginRequired("学校认证地址不匹配，已停止登录。")

    verify()
    form.locator("#username").fill(login.account)
    form.locator("#username").blur()
    # 账号框失焦后认证页会更新验证码区域。
    page.wait_for_timeout(600)
    verify()
    code = form.locator("#captcha")
    if code.is_visible():
        if not captcha:
            raise LoginRequired("学校要求验证码，请在应用里手动登录。")
        image = form.locator("#captchaImg")
        answer = captcha(image.screenshot(timeout=5000))
        if not answer:
            raise LoginRequired("已取消验证，未提交登录。")
        verify()
        code.fill(answer)
    verify()
    form.locator("#password").fill(login.password)
    verify()
    form.locator("#login_submit").click(timeout=10_000)


def check_challenge(page: Page) -> None:
    """只判断页面状态，不把可能包含个人信息的网页报错带入日志。"""
    if page.locator("#sliderCaptchaDiv:visible, #dynamicCode:visible").count():
        raise LoginRequired("学校要求额外身份验证，后台同步已暂停，未尝试跳过验证。")
    errors = page.locator("form#pwdFromId:visible .item-error-tip:visible, #formErrorTip:visible")
    if any(t.strip() for t in errors.all_text_contents()):
        raise LoginRequired("学校未通过登录验证，请核对账号、密码或验证码后重新登录。")
