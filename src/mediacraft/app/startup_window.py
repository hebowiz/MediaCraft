from PySide6.QtCore import QTimer, Qt, Signal
from PySide6.QtGui import QPaintEvent
from PySide6.QtWidgets import QApplication, QHBoxLayout, QLabel, QVBoxLayout, QWidget


class StartupWindow(QWidget):
    """Paint lightweight feedback before importing and constructing the main UI."""

    painted = Signal()

    def __init__(self) -> None:
        super().__init__(None, Qt.WindowType.Window | Qt.WindowType.CustomizeWindowHint
                         | Qt.WindowType.WindowTitleHint | Qt.WindowType.WindowCloseButtonHint)
        self.setWindowTitle("MediaCraft — 起動中")
        self.setFixedSize(360, 120)
        icon = QLabel()
        icon.setPixmap(QApplication.windowIcon().pixmap(48, 48))
        title = QLabel("MediaCraft")
        title.setStyleSheet("font-size: 20px; font-weight: bold;")
        message = QLabel("起動しています…")
        text = QVBoxLayout()
        text.addWidget(title)
        text.addWidget(message)
        layout = QHBoxLayout(self)
        layout.setContentsMargins(24, 20, 24, 20)
        layout.setSpacing(20)
        layout.addWidget(icon)
        layout.addLayout(text)
        self._painted = False
        self._start_timer = QTimer(self)
        self._start_timer.setSingleShot(True)
        self._start_timer.timeout.connect(self.painted)

    def paintEvent(self, event: QPaintEvent) -> None:
        super().paintEvent(event)
        if not self._painted:
            self._painted = True
            # Return from the first paint before starting synchronous imports.
            self._start_timer.start(0)
