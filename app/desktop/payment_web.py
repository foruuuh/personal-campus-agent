"""独立内存窗口。校方网页处理支付方式、金额、凭据和最终确认。"""

import json

from PySide6.QtCore import Qt, QTimer, QUrl, Signal
from PySide6.QtNetwork import QNetworkCookie
from PySide6.QtWebEngineCore import QWebEnginePage, QWebEngineProfile
from PySide6.QtWebEngineWidgets import QWebEngineView

from app.services.contracts import ORDERS_URL


def allowed(url):
    return (
        url.scheme() == "https"
        and url.port(443) == 443
        and not url.userInfo()
        and url.host() in {"ehall.szu.edu.cn", "authserver.szu.edu.cn", "olepay.szu.edu.cn"}
    )


def open_order_script(wid):
    # 只打开本人目标行上的“未支付”，绝不点击支付渠道、提交表单或确认扣款。
    return (
        r"""(wid => {
        if (location.origin !== 'https://ehall.szu.edu.cn' ||
            location.pathname !== '/qljfwapp/sys/lwSzuCgyy/index.do' ||
            location.hash.split('?')[0] !== '#/myBooking' || window !== window.top)
            return 'waiting';
        if (!document.body?.innerText.trim()) return 'blank';
        const rows = [...document.querySelectorAll('tr[data-key]')].filter(
            row => row.dataset.key === wid && row.getClientRects().length);
        if (!rows.length) return 'waiting';
        if (rows.length !== 1) return 'manual';
        const links = [...rows[0].querySelectorAll('a.j-row-pay[data-wid]')].filter(
            a => a.getClientRects().length && a.innerText.trim() === '未支付');
        if (links.length !== 1 || links[0].dataset.wid !== wid) return 'manual';
        const pay = links[0];
        if (pay.matches('.disabled,[aria-disabled=true],[disabled]') ||
            (pay.dataset.yyrgh && (typeof USERID === 'undefined' || String(USERID)!==pay.dataset.yyrgh)))
            return 'manual';
        if (pay.dataset.campusOpened) return 'opened';
        pay.dataset.campusOpened = '1';
        pay.click();
        return 'opened';
    })("""
        + json.dumps(wid)
        + ")"
    )


class PaymentWebPage(QWebEnginePage):
    def acceptNavigationRequest(self, url, navigation_type, is_main_frame):
        if is_main_frame:
            return allowed(url)
        return super().acceptNavigationRequest(url, navigation_type, is_main_frame)


class PaymentView(QWebEngineView):
    message = Signal(str)
    content_ready = Signal()
    failed = Signal(str)

    def __init__(self, parent):
        super().__init__(parent)
        self.setContextMenuPolicy(Qt.ContextMenuPolicy.NoContextMenu)
        self.setAccessibleName("深圳大学校方支付页面")
        self.session = QWebEngineProfile()
        self.session.downloadRequested.connect(lambda item: item.cancel())
        page = PaymentWebPage(self.session, self)
        self.session.setParent(page)
        page.permissionRequested.connect(lambda request: request.deny())
        page.newWindowRequested.connect(self.popup)
        self.setPage(page)
        self.wid = None
        self.waiting = set()
        self.started = self.busy = self.stopped = False
        self.probe = QTimer(self)
        self.probe.setInterval(300)
        self.probe.timeout.connect(self.locate)
        self.boot = QTimer(self, singleShot=True)
        self.boot.timeout.connect(self.load_orders)
        self.deadline = QTimer(self, singleShot=True)
        self.deadline.timeout.connect(self.timed_out)
        self.loadProgress.connect(self.progress)
        self.loadFinished.connect(self.ready)
        self.renderProcessTerminated.connect(self.renderer_stopped)

    def popup(self, request):
        # 校方收银台可能以新窗口打开，仍在当前内存会话中展示。
        if request.isUserInitiated() and allowed(request.requestedUrl()):
            request.openIn(self.page())
        else:
            self.message.emit("校方页面请求跳转到未支持的窗口，请在「我的预约」核对。")

    def open_order(self, data):
        self.wid = data.order.wid
        self.message.emit("正在打开对应订单，请核对校方页面中的时段与金额。")
        store = self.session.cookieStore()
        store.cookieAdded.connect(self.imported)
        self.waiting = {(item["name"], item["path"]) for item in data.cookies}
        for item in data.cookies:
            cookie = QNetworkCookie(item["name"].encode(), item["value"].encode())
            cookie.setPath(item["path"])
            cookie.setSecure(True)
            cookie.setHttpOnly(item["httpOnly"])
            # 无 Domain 的内存 Cookie 仅供下面指定的办事大厅主机使用。
            store.setCookie(cookie, QUrl(ORDERS_URL))
        self.boot.start(1500 if self.waiting else 0)

    def imported(self, cookie):
        self.waiting.discard((bytes(cookie.name()).decode("ascii", "ignore"), cookie.path()))
        if not self.waiting and not self.started:
            self.load_orders()

    def load_orders(self):
        if self.started or self.stopped:
            return
        self.boot.stop()
        self.started = True
        self.deadline.start(35000)
        self.load(QUrl(ORDERS_URL))

    def progress(self, percent):
        if not self.stopped and self.wid and percent < 100:
            self.message.emit(f"正在加载校方订单页… {percent}%")

    def ready(self, ok):
        self.probe.stop()
        if not self.wid or self.stopped:
            return
        if not ok:
            self.fail("校方订单页加载失败，请检查网络。")
        elif self.url().host() == "authserver.szu.edu.cn":
            self.fail("校方要求重新认证，已停止加载。请在账号可用后手动登录体育场馆。")
        elif self.url().host() == "ehall.szu.edu.cn":
            self.message.emit("正在核对校方页面与订单…")
            self.deadline.start(11000)
            self.probe.start()
            self.locate()
        else:
            self.fail("未能打开校方订单列表。")

    def locate(self):
        if self.busy or self.stopped or not self.wid:
            return
        self.busy = True
        self.page().runJavaScript(open_order_script(self.wid), self.located)

    def located(self, result):
        if self.stopped or not self.wid:
            return
        self.busy = False
        if result not in ("opened", "manual"):
            return
        self.probe.stop()
        self.deadline.stop()
        self.wid = None
        self.content_ready.emit()
        if result == "opened":
            self.message.emit("请在校方页面核对金额并自行支付。关闭此窗口不会取消预约。")
        else:
            self.message.emit("无法唯一匹配支付入口，请在校方列表中核对目标订单。")

    def timed_out(self):
        if self.wid and not self.stopped:
            self.fail("校方订单列表未能显示，可能有页面资源加载超时。")

    def renderer_stopped(self, status, *_):
        if (
            status != QWebEnginePage.RenderProcessTerminationStatus.NormalTerminationStatus
            and not self.stopped
        ):
            self.fail("校方页面已停止运行，请先核对订单状态。")

    def fail(self, message):
        if self.stopped:
            return
        self.stop()
        self.failed.emit(message)

    def stop(self):
        self.stopped = True
        self.wid = None
        self.deadline.stop()
        self.boot.stop()
        self.probe.stop()
        super().stop()
