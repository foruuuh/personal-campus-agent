"""按需启动独立的校方登录环境，不落盘保存 Cookie。"""

import os
from contextlib import ExitStack, contextmanager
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
            # executable_path 指向完整版，即使独立的 Headless Shell 已安装也可能不存在。
            # 让 Playwright 按运行模式选择匹配版本。只在缺少程序时兼容仅安装 Chrome 的电脑。
            try:
                instance = engine.launch(headless=headless)
            except Error as exc:
                if (
                    os.environ.get("CAMPUS_PLAYWRIGHT_ONLY") == "1"
                    or "Executable doesn't exist" not in exc.message
                ):
                    raise
                instance = engine.launch(channel="chrome", headless=headless)
            browser = stack.enter_context(instance)
            context = stack.enter_context(browser.new_context(accept_downloads=False))
        except Error:
            raise error(
                "无法打开浏览器。可安装 Chrome，或运行 uv run --extra szu python -m playwright install chromium"
            ) from None
        yield context
