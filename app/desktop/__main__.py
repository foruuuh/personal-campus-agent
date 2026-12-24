import argparse
import sys

from PySide6.QtCore import Qt
from PySide6.QtGui import QFont
from PySide6.QtWidgets import QApplication, QMessageBox
from sqlalchemy.exc import SQLAlchemyError

from app.db.database import open_database
from app.desktop.runtime import model_name
from app.desktop.window import Window


def main():
    parser = argparse.ArgumentParser(description="个人校园助手桌面版")
    parser.add_argument("--local", action="store_true", help="仅使用本地命令")
    args = parser.parse_args()
    # 荔园小巴使用按需加载的 Qt WebEngine，需在创建 QApplication 前启用。
    QApplication.setAttribute(Qt.ApplicationAttribute.AA_ShareOpenGLContexts)
    app = QApplication(sys.argv[:1])
    app.setApplicationName("校园助手")
    app.styleHints().setColorScheme(Qt.ColorScheme.Light)
    app.setStyle("Fusion")
    font = QFont("PingFang SC") if sys.platform == "darwin" else app.font()
    font.setPixelSize(14)
    app.setFont(font)
    try:
        with open_database() as sessions:
            window = Window(sessions, None if args.local else model_name(), local=args.local)
            app.setWindowIcon(window.windowIcon())
            # 为菜单栏、Dock 和窗口标题留出空间。
            available = window.screen().availableGeometry()
            window.resize(
                min(window.width(), available.width() - 24),
                min(window.height(), available.height() - 52),
            )
            window.show()
            code = app.exec()
            if window.worker:
                window.worker.stop()
                window.worker.wait()
            if window.notices.worker:
                window.notices.worker.stop()
                window.notices.worker.wait()
            return code
    except (SQLAlchemyError, OSError):
        QMessageBox.critical(None, "启动失败", "无法打开本机数据，请检查数据库路径及文件权限。")
        return 1


if __name__ == "__main__":
    sys.exit(main())
