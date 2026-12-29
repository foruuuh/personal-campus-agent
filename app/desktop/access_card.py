"""仅当前轮有效的校园服务入口。卡片本身不保存登录信息。"""

from PySide6.QtCore import Qt
from PySide6.QtWidgets import QFrame, QHBoxLayout, QPushButton, QVBoxLayout

from app.desktop.theme import ACCENT, MUTED, glyph, label
from app.services import CampusSystem


class AccessCard(QFrame):
    def __init__(self, window, result):
        super().__init__(objectName="taskCard")
        page = window.page
        service = window.service
        question = page.last_question
        guest = not service.auth.account_status().label
        system = result.access[0]
        available = service.auth.status(system).recoverable
        names = {CampusSystem.NOTICES: "公文通", CampusSystem.SPORTS: "体育场馆"}
        row = QHBoxLayout(self)
        row.setContentsMargins(16, 12, 16, 12)
        row.setSpacing(12)
        row.addWidget(glyph("graduation-cap", ACCENT, 20))
        info = QVBoxLayout()
        info.addWidget(label(" · ".join(names[s] for s in result.access), 14, bold=True))
        note = "登录后只继续本次查询，其他对话保留在原工作区。"
        if not result.resume_query:
            note = "连接后将原问题放回输入框，请核对后发送。"
        elif not guest:
            note = "恢复当前账号后继续本次查询。"
        detail = label(note, 12, MUTED)
        detail.setWordWrap(True)
        info.addWidget(detail)
        row.addLayout(info, 1)
        dismiss = QPushButton("暂不", objectName="todoCancel")
        dismiss.clicked.connect(self.hide)
        caption = "连接" if available else "登录"
        self.action = QPushButton(
            caption + ("并继续查询" if result.resume_query else "并编辑"), objectName="primary"
        )
        for button in (dismiss, self.action):
            button.setCursor(Qt.CursorShape.PointingHandCursor)
            row.addWidget(button)

        def resume(active):
            if self.isHidden():
                return
            self.hide()
            if active is not window and not guest:
                active.campus_account.notify("已切换账号，原问题已留在原工作区。")
                return
            if active is window and (active.page is not page or page.last_question != question):
                return
            if active.worker:
                return
            active.focus_chat()
            if active.editor.toPlainText().strip():
                active.new_chat()
            active.editor.setPlainText(question)
            if result.resume_query:
                active.submit(read_only=True)

        def start():
            if window.worker or window.page is not page or window.closing:
                return
            if window.editor.toPlainText().strip():
                window.campus_account.notify("请先处理输入框中的草稿。")
                return
            window.campus_account.connect_service(system, resume)

        self.action.clicked.connect(start)
