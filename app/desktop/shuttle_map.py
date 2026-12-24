"""延迟创建学校的官方页面。只允许在本页浏览荔园小巴，不接入任何本机指令。"""

from PySide6.QtCore import QUrl, Qt
from PySide6.QtWebEngineCore import QWebEnginePage, QWebEngineProfile, QWebEngineSettings
from PySide6.QtWebEngineWidgets import QWebEngineView

from app.campus.szu.shuttle.service import HOME


class SchoolPage(QWebEnginePage):
    def acceptNavigationRequest(self, url, navigation_type, is_main_frame):
        if not is_main_frame:
            return super().acceptNavigationRequest(url, navigation_type, is_main_frame)
        return (
            url.scheme() == "https"
            and url.host() == "kpeak.szu.edu.cn"
            and url.port() == 8443
            and not url.userInfo()
            and (url.path() == "/" or url.path().startswith("/preview/"))
        )

    def createWindow(self, _):
        return None


class ShuttleMap(QWebEngineView):
    def __init__(self, parent):
        super().__init__(parent)
        self.setContextMenuPolicy(Qt.ContextMenuPolicy.NoContextMenu)
        self.setAccessibleName("深圳大学荔园小巴实时地图")
        # 无名 profile 在内存中运行，不继承系统浏览器、公文通或其他页面的登录状态。
        self.session = QWebEngineProfile()
        self.session.downloadRequested.connect(lambda item: item.cancel())
        page = SchoolPage(self.session, self)
        # 页面析构需要用到 profile，让它随页面的子对象一起释放。
        self.session.setParent(page)
        page.permissionRequested.connect(lambda request: request.deny())
        page.settings().setAttribute(
            QWebEngineSettings.WebAttribute.JavascriptCanOpenWindows, False
        )
        page.settings().setAttribute(QWebEngineSettings.WebAttribute.DnsPrefetchEnabled, False)
        self.setPage(page)

    def refresh(self):
        self.load(QUrl(HOME))

    def resizeEvent(self, event):
        super().resizeEvent(event)
        # 保留学校页面的双栏布局。窄窗采用原站移动版，避免中间宽度下导航折行。
        width = event.size().width()
        zoom = min(1.0, width / 1180) if width >= 920 else max(1.0, width / 748)
        if abs(self.zoomFactor() - zoom) > 0.005:
            self.setZoomFactor(zoom)

    def pause(self):
        self.page().setVisible(False)
        self.page().setLifecycleState(QWebEnginePage.LifecycleState.Frozen)

    def resume(self):
        self.page().setLifecycleState(QWebEnginePage.LifecycleState.Active)
        self.page().setVisible(True)
