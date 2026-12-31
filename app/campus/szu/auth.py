"""只在校方认证页提交一次密码，额外验证由本人在原页面完成。"""

from __future__ import annotations

import logging
from collections.abc import Callable
from dataclasses import dataclass, field
from time import monotonic
from typing import TYPE_CHECKING
from urllib.parse import urljoin, urlsplit

from app.campus.identity import CampusAuthError, Credentials
from app.campus.verification import LoginPrompts

if TYPE_CHECKING:
    from playwright.sync_api import Page

from .schemas import LoginRequired
from .verification import AUTH_HOST, EXTRA_STEP, VerificationPage, during_navigation, trusted

AUTH_PATH = "/authserver/login"
AUTH_URL = f"https://{AUTH_HOST}{AUTH_PATH}"
_log = logging.getLogger(__name__)
CaptchaPrompt = Callable[[bytes], str | None]
# 页面跳转和用户手工填写验证码分开计时。不要用验证码的等待时长轮询空白页。
REDIRECT_SECONDS = 20


class ExtraVerification(LoginRequired):
    """校方正在等待本人操作，不能据此推断凭据或票据失效。"""


def official_login(url: str) -> bool:
    target = urlsplit(url)
    return target.scheme == "https" and target.netloc == AUTH_HOST and target.path == AUTH_PATH


def non_login_redirect(response, url: str) -> bool:
    """仅查看跳转地址，不跟随只读请求去访问未知页面。"""
    if not 300 <= response.status < 400:
        return False
    location = getattr(response, "headers", {}).get("location")
    return bool(
        isinstance(location, str) and location and not official_login(urljoin(url, location))
    )


def check_sso(page: Page, status: int | None = None, *, interactive=False) -> None:
    """等待校方自行跳转。只有明确出现登录表单或挑战时才要求用户重新验证。"""
    if not trusted(page.url):
        return
    try:
        check_challenge(page, before_submit=True)
    except ExtraVerification:
        if interactive:
            raise
        raise CampusAuthError("校方需要本人验证，请在校园账号中手动连接。") from None
    except LoginRequired as exc:
        # 跳转中出现限流提示时暂停，不能将它当作会话失效再试另一张票据。
        raise CampusAuthError(str(exc)) from None
    prompt = "form#pwdFromId:visible, input[type=password]:visible, #captcha:visible"
    if status == 401 or page.locator(prompt).count():
        raise LoginRequired("校方需要重新验证，请在校园账号中登录。")


@dataclass(slots=True)
class CASLogin:
    """单次校方认证。目标系统自行判断是否已成功进入，表单最多提交一次。"""

    credentials: Credentials | None = field(repr=False)
    captcha: CaptchaPrompt | None = field(repr=False)
    check_active: Callable[[], None] = field(repr=False)
    submitted: bool = field(default=False, init=False)
    _attempted: bool = field(default=False, init=False, repr=False)
    _deadline: float | None = field(default=None, init=False, repr=False)
    _hints: frozenset[int] = field(default_factory=frozenset, init=False, repr=False)
    _manual: VerificationPage | None = field(default=None, init=False, repr=False)
    _had_challenge: bool = field(default=False, init=False, repr=False)
    _returned_at: float | None = field(default=None, init=False, repr=False)

    @property
    def verifying(self):
        return self._manual is not None

    def close(self):
        if self._manual is not None:
            manual, self._manual = self._manual, None
            manual.close()
            self._deadline = None

    def follow(self, page: Page) -> bool:
        """已提交或在恢复会话。只向本人开放原认证页，最终仍由业务站核对身份。"""
        from playwright.sync_api import Error

        try:
            return self._poll(page)
        except Error as exc:
            if not during_navigation(exc) and not page.is_closed():
                raise
            self.close()
            return True

    def _poll(self, page: Page) -> bool:
        if not trusted(page.url):
            self.close()
            return False
        try:
            if self.credentials is None and not self._had_challenge:
                check_sso(page, interactive=isinstance(self.captcha, LoginPrompts))
            else:
                self._hints = check_challenge(page, previous=self._hints)
        except ExtraVerification:
            self._returned_at = None
            if not isinstance(self.captcha, LoginPrompts):
                if self.credentials is None:
                    raise CampusAuthError("校方需要本人验证，请在校园账号中手动连接。") from None
                raise
            if self._manual is None:
                self._manual = VerificationPage(page, self.captcha)
                self._had_challenge = True
            self._manual.update()
            return True
        except LoginRequired:
            if self._had_challenge:
                raise CampusAuthError("未通过校方额外验证，未重新提交密码。") from None
            raise
        self.close()
        # 验证控件可能早于校方跳转消失。立即停用交互，但不把旧表单当作新登录。
        if (
            self._had_challenge
            and official_login(page.url)
            and page.locator("form#pwdFromId:visible input#password:visible").count()
        ):
            if self._returned_at is None:
                self._returned_at = monotonic()
            elif monotonic() - self._returned_at >= 2:
                raise CampusAuthError("校方验证后返回了登录页，未重新提交密码。")
        else:
            self._returned_at = None
        return True

    def waiting(self, timeout: int) -> bool:
        if self._manual is not None:
            self._manual.check()
            return True
        if self._deadline is None:
            self._deadline = monotonic() + min(timeout, REDIRECT_SECONDS)
        return monotonic() < self._deadline

    def timeout_error(self, page: Page, missing: str) -> CampusAuthError:
        if not self.submitted:
            return CampusAuthError("未等到校方登录表单，未提交密码。")
        if urlsplit(page.url).hostname == AUTH_HOST:
            return CampusAuthError("仍停留在学校认证页，未收到验证结果。请勿连续登录。")
        return CampusAuthError(f"提交后未能确认{missing}。请勿连续登录。")

    def handle(self, page: Page) -> bool:
        """仅接管校方统一认证页，其他页面仍由业务客户端处理。"""
        if self.submitted or self.credentials is None:
            return self.follow(page)
        if (
            not self._attempted
            and isinstance(self.captcha, LoginPrompts)
            and trusted(page.url)
            and page.locator(EXTRA_STEP).count()
        ):
            # 先出现独立挑战页时还没有锁定表单。等用户操作后，由下一轮检查原标签页。
            _precheck(page, self.captcha, self.check_active)
            self._deadline = None
            return True
        if not official_login(page.url):
            return False
        if self._attempted:
            raise CampusAuthError("本次验证已结束，未重复提交。")
        if page.locator("form#pwdFromId:visible").count() == 1:
            self.check_active()
            # 点击后网络也可能中断。先消耗本次机会，不能因没有收到回执再次点击。
            self._attempted = True
            from playwright.sync_api import Error

            try:
                self._hints = submit_form(page, self.credentials, self.captcha, self.check_active)
            except Error:
                raise CampusAuthError("认证页面已刷新或连接中断，未自动重试。") from None
            self.submitted = True
            self._deadline = None
        else:
            check_challenge(page, before_submit=True)
        return True


def _precheck(page: Page, captcha: CaptchaPrompt | None, check_active: Callable[[], None]):
    """暂停正在进行的表单步骤，等待本人验证。此处不执行填表、导航或提交。"""
    check_active()
    try:
        return check_challenge(page, before_submit=True)
    except ExtraVerification:
        if not isinstance(captcha, LoginPrompts):
            raise
    manual = VerificationPage(page, captcha)
    try:
        while True:
            check_active()
            manual.check()
            if page.is_closed() or not trusted(page.url):
                raise CampusAuthError("校方验证页面已离开，未提交密码。")
            try:
                return check_challenge(page)
            except ExtraVerification:
                manual.update()
                page.wait_for_timeout(25)
            except LoginRequired as exc:
                raise CampusAuthError(str(exc)) from None
    finally:
        manual.close()


def submit_form(
    page: Page, login: Credentials, captcha: CaptchaPrompt | None, check_active: Callable[[], None]
) -> frozenset[int]:
    # 锁定最初可见的表单节点。页面重载或替换后，不能在新表单继续填密码。
    form = page.locator("form#pwdFromId:visible").element_handle(timeout=5000)

    def check_form():
        check_active()
        if (
            not official_login(page.url)
            or form is None
            or not form.evaluate(
                """f => {
                const url = new URL(f.action)
                return f.isConnected && location.origin === 'https://authserver.szu.edu.cn'
                    && f.method === "post" && url.origin === location.origin
                    && url.pathname === location.pathname && window === window.top
            }"""
            )
        ):
            raise LoginRequired("学校认证地址或表单已变化，已停止登录。")

    def verify():
        check_form()
        hints = _precheck(page, captcha, check_active)
        # 校方可能在交互中重绘表单。原节点和账号须保持不变，不能重走填写流程。
        if isinstance(captcha, LoginPrompts):
            check_form()
            if username is not None and not form.evaluate(
                """(f, [el, expected]) =>
                    f.querySelector('#username') === el && el.value === expected""",
                [username, login.account],
            ):
                raise CampusAuthError("校方验证后账号已变化，未提交密码。")
        return hints

    def field(selector):
        element = form.query_selector(selector)
        if element is None:
            raise CampusAuthError("认证页面尚未就绪，未提交登录。")
        return element

    username = None
    verify()
    _log.info("CAS 表单已就绪")
    username = field("#username")
    username.fill(login.account)
    username.evaluate("input => input.blur()")
    # 账号框失焦后认证页会更新验证码区域。
    page.wait_for_timeout(600)
    verify()
    code = form.query_selector("#captcha")
    if code and code.is_visible():
        _log.info("等待本人完成验证码")
        if not captcha:
            raise LoginRequired("学校要求验证码，请在应用里手动登录。")
        image = field("#captchaImg")
        answer = captcha(image.screenshot(timeout=5000))
        if not answer:
            raise LoginRequired("已取消验证，未提交登录。")
        verify()
        code.fill(answer)
    verify()
    field("#password").fill(login.password)
    hints = verify()
    _log.info("请求提交本次校方验证")
    field("#login_submit").click(timeout=10_000)
    return hints


def check_challenge(
    page: Page, *, before_submit: bool = False, previous: frozenset[int] = frozenset()
) -> frozenset[int]:
    """只判断页面状态，不把可能包含个人信息的网页报错带入日志。"""
    errors = page.locator("form#pwdFromId:visible .item-error-tip:visible, #formErrorTip:visible")
    messages = [t.strip().lower() for t in errors.all_text_contents() if t.strip()]
    # 校方复用这些节点展示必填项提示。提交前只拦截明确的账号保护或限流提示。
    blocked = ("冻结", "锁定", "禁用", "限制", "频繁", "次数过多", "locked", "too many")
    if any(marker in text for text in messages for marker in blocked):
        raise LoginRequired("校方提示账号或登录受限，已停止，请稍后再试。")
    if page.locator(EXTRA_STEP).count():
        raise ExtraVerification("学校要求额外身份验证，请在校园账号中手动登录。")
    # 异步跳转时旧表单可能还留着必填提示。只在本次尝试中对比变化，不保留页面原文。
    hints = frozenset(hash(text) for text in messages)
    if hints - previous and not before_submit:
        raise LoginRequired("学校未通过登录验证，请核对账号、密码或验证码后重新登录。")
    return hints
