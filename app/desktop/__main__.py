import argparse
import sys

from PySide6.QtCore import QLibraryInfo, Qt, QTranslator
from PySide6.QtGui import QFont
from PySide6.QtWidgets import QApplication, QMessageBox

from app.desktop.theme import CampusStyle
from app.desktop.window import Window
from app.services import StorageError, model_name, open_service


def main():
    parser = argparse.ArgumentParser(description="个人校园助手桌面版")
    parser.add_argument("--local", action="store_true", help="仅使用本地命令")
    args = parser.parse_args()
    # 荔园小巴使用按需加载的 Qt WebEngine，需在创建 QApplication 前启用。
    QApplication.setAttribute(Qt.ApplicationAttribute.AA_ShareOpenGLContexts)
    app = QApplication(sys.argv[:1])
    app.setApplicationName("校园助手")
    # 滚动条等 Qt 内置菜单也随桌面端使用中文。
    translation = QTranslator(app)
    if translation.load(
        "qtbase_zh_CN", QLibraryInfo.path(QLibraryInfo.LibraryPath.TranslationsPath)
    ):
        app.installTranslator(translation)
    app.setStyle(CampusStyle("Fusion"))
    font = app.font()
    if sys.platform == "darwin":
        font = QFont("PingFang SC")
    elif sys.platform == "win32":
        font.setFamilies(["Microsoft YaHei UI", "Microsoft YaHei", "Segoe UI"])
    font.setPixelSize(14)
    app.setFont(font)
    try:
        with open_service() as service:
            window = Window(service, None if args.local else model_name(), local=args.local)
            app.campus_window = window
            if not args.local:
                service.mcp.start()
            app.setWindowIcon(window.windowIcon())
            # 为菜单栏、Dock 和窗口标题留出空间。
            available = window.screen().availableGeometry()
            window.resize(
                min(window.width(), available.width() - 24),
                min(window.height(), available.height() - 52),
            )
            window.show()
            code = app.exec()
            window = app.campus_window
            if window.worker:
                window.worker.stop()
                window.worker.wait()
            window.organizer.close()
            return code
    except (StorageError, OSError):
        QMessageBox.critical(None, "启动失败", "无法打开本机数据，请检查数据库路径及文件权限。")
        return 1


if __name__ == "__main__":
    sys.exit(main())
