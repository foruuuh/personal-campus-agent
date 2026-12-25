"""按需启动独立的校方登录环境，不落盘保存 Cookie。"""

from contextlib import ExitStack, contextmanager
from pathlib import Path
from threading import local

from playwright.sync_api import Error, sync_playwright


_runtime = local()


@contextmanager
def _chromium():
    """同一工作线程只启动一个 Playwright 驱动。切换时两个浏览器各自隔离。"""
    if not getattr(_runtime, "users", 0):
        _runtime.driver = sync_playwright().start()
        _runtime.users = 0
    _runtime.users += 1
    try:
        yield _runtime.driver.chromium
    finally:
        _runtime.users -= 1
        if not _runtime.users:
            driver = _runtime.driver
            del _runtime.driver
            driver.stop()


@contextmanager
def campus_browser(*, headless: bool, error: type[Exception]):
    with ExitStack() as stack:
        try:
            engine = stack.enter_context(_chromium())
            channel = None if Path(engine.executable_path).is_file() else "chrome"
            browser = stack.enter_context(engine.launch(channel=channel, headless=headless))
            context = stack.enter_context(browser.new_context(accept_downloads=False))
        except Error:
            raise error(
                "无法打开浏览器。可安装 Chrome，或运行 uv run --extra szu python -m playwright install chromium"
            ) from None
        yield context
