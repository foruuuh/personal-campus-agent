"""在原校方页面上继续本人验证。所有 Playwright 对象仅在认证线程使用。"""

from contextlib import ExitStack
from time import monotonic
from urllib.parse import urlsplit

from app.campus.identity import CampusAuthError
from app.campus.verification import LoginPrompts

AUTH_HOST = "authserver.szu.edu.cn"
EXTRA_STEP = "#sliderCaptchaDiv:visible, #dynamicCode:visible"
MANUAL_SECONDS = 150
# 后续验证页可能复用密码页的表单 ID，也可能把验证弹层放在原表单上方。
# 只看控件结构，不读取账号、密码或验证码。截图时隐藏凭据输入框，不改变布局。
_PASSWORD = (
    "input#password, input[name=password], input[autocomplete=current-password], "
    "input[type=password]:not(#dynamicCode, #dynamicCode *, [autocomplete=one-time-code])"
)
_PRIVATE = f"input#username, input[name=username], input[autocomplete=username], {_PASSWORD}"
_REDACT = f"{_PRIVATE}, form:has({_PASSWORD}) #login_submit {{visibility:hidden !important}}"
_CHECK = """({password, sensitive, action, point}) => {
    if (window !== window.top || location.origin !== 'https://authserver.szu.edu.cn')
        return 'away'
    const visible = el => el.getClientRects().length && getComputedStyle(el).visibility !== 'hidden'
    const controls = [...document.querySelectorAll('#sliderCaptchaDiv, #dynamicCode')].filter(visible)
    if (!controls.length) return 'away'
    const mixed = [...document.querySelectorAll(password)].some(visible)
    const scopes = controls.map(el => {
        if (el.id === 'sliderCaptchaDiv') return el
        const panel = el.closest('dialog, [role=dialog], [aria-modal=true], form')
        if (panel && !panel.querySelector(password)) return panel
        // 自定义弹层没有 role 时，取与密码表单分开的容器。
        let box = el.parentElement
        if (box && box !== document.body && !box.querySelector(password)) return box
    }).filter(Boolean)
    if (mixed && !scopes.length) return 'ambiguous'
    if (!action) return 'verify'
    const hit = point ? document.elementFromPoint(...point) : document.activeElement
    if (!hit || hit.matches(sensitive)) return 'blocked'
    const form = hit.form || hit.closest('form')
    if (form?.querySelector(password) &&
        (hit.closest('button, #login_submit, [type=submit]') || action === 'enter'))
        return 'blocked'
    if (mixed && (action === 'tab' || !scopes.some(root => root.contains(hit)))) return 'blocked'
    return 'verify'
}"""
_KEYS = {
    "Backspace",
    "Delete",
    "ArrowLeft",
    "ArrowRight",
    "Home",
    "End",
    "Tab",
    "Shift+Tab",
    "Enter",
}


def trusted(url):
    target = urlsplit(url)
    return target.scheme == "https" and target.netloc == AUTH_HOST


def during_navigation(error):
    """只忽略读取旧 DOM 时遇到的页面切换；绝不重放表单、点击或按键。"""
    return "Execution context was destroyed" in str(error)


class VerificationPage:
    """只开放发起验证的那个标签页，不重开链接、不复制 Cookie、不自动完成挑战。"""

    def __init__(self, page, prompts: LoginPrompts):
        self.page = page
        self._epoch = 0
        self._last_frame = self._last_action = 0.0
        self._pressed = False
        self._until = monotonic() + MANUAL_SECONDS
        with ExitStack() as setup:
            self.view = setup.enter_context(prompts.interactive())
            page.on("framenavigated", self._navigated)
            setup.callback(page.remove_listener, "framenavigated", self._navigated)
            self._stack = setup.pop_all()

    def _navigated(self, frame):
        if frame == self.page.main_frame:
            self._epoch += 1
            self._pressed = False
            self._last_frame = 0
            self.view.publish(None)

    def close(self):
        self._stack.close()

    def check(self):
        if self.view.cancelled:
            raise CampusAuthError("已取消校方验证，未重复提交密码。")
        if monotonic() >= self._until:
            raise CampusAuthError("校方验证已超时，未重复提交密码。")

    def _current(self, epoch, action=None, point=None):
        self.check()
        page = self.page
        if page.is_closed() or epoch != self._epoch or not trusted(page.url):
            return False
        state = page.evaluate(
            _CHECK,
            {
                "password": _PASSWORD,
                "sensitive": _PRIVATE,
                "action": action,
                "point": point,
            },
        )
        if state == "ambiguous":
            self.view.publish(None)
            raise CampusAuthError("无法区分校方验证区域与登录表单，已停止操作，未重复提交密码。")
        return epoch == self._epoch and state == "verify"

    def _forward(self, kind, args, epoch):
        page = self.page
        if kind in ("move", "down", "up", "wheel"):
            if not self._current(epoch, kind, args[:2]):
                return
            page.mouse.move(*args[:2])
            if kind == "move" or not self._current(epoch, kind, args[:2]):
                return
            if kind == "down" and not self._pressed:
                self._pressed = True
                page.mouse.down()
            elif kind == "up" and self._pressed:
                self._pressed = False
                page.mouse.up()
            elif kind == "wheel":
                page.mouse.wheel(*args[2:])
        elif kind == "key" and args[0] in _KEYS:
            action = "tab" if args[0].endswith("Tab") else args[0].lower()
            if self._current(epoch, action):
                page.keyboard.press(args[0])
        elif kind == "text" and args[0].isascii() and args[0].isprintable():
            if self._current(epoch, kind):
                page.keyboard.insert_text(args[0])

    def update(self):
        from playwright.sync_api import Error

        self.check()
        epoch = self._epoch
        try:
            actions = self.view.take_actions()
            for kind, args in actions:
                if epoch != self._epoch:
                    return
                self._forward(kind, args, epoch)
            now = monotonic()
            if actions:
                self._last_action = now
            # 交互中优先处理输入，空闲时只需跟进倒计时等页面变化。
            interval = 0.05 if now - self._last_action < 0.5 else 0.25
            if now - self._last_frame < interval:
                return
            if self._current(epoch):
                image = self.page.screenshot(type="png", scale="css", timeout=3000, style=_REDACT)
                if self._current(epoch):
                    self.view.publish(image)
                    self._last_frame = now
                    return
            self.view.publish(None)
        except Error as exc:
            self.view.publish(None)
            if during_navigation(exc):
                return
            if epoch == self._epoch and not self.page.is_closed() and trusted(self.page.url):
                raise CampusAuthError("校方验证页面已中断，未重新提交密码。") from None
