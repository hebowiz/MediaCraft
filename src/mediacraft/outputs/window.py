"""Independent, silent video display. The native rendering surface stays alive."""
from dataclasses import asdict, dataclass
from math import isfinite

from PySide6.QtCore import QEvent, QRect, Qt, QTimer, Signal
from PySide6.QtGui import QGuiApplication, QKeySequence, QShortcut
from PySide6.QtWidgets import QMenu, QWidget


@dataclass
class VideoWindowState:
    track_uid: str
    window_id: int
    geometry: tuple[int, int, int, int]
    fullscreen: bool
    topmost: bool
    kind: str = "video"


def initial_rect(area, aspect, slot):
    # Leave space for the non-client frame and cascade in logical coordinates.
    if not isfinite(aspect) or aspect <= 0:
        aspect = 16 / 9
    width = min(480, area.width() - 40, (area.height() - 80) * aspect)
    height = max(1, round(width / aspect))
    width = max(1, round(width))
    dx = (36 * slot) % max(1, area.width() - width - 40)
    dy = (36 * slot) % max(1, area.height() - height - 80)
    return QRect(area.x() + 16 + dx, area.y() + 48 + dy, width, height)


class VideoWindow(QWidget):
    configure = Signal(dict)
    visibility = Signal(bool)
    changed = Signal(dict)
    user_close = Signal()

    def __init__(self):
        super().__init__()
        self.uid = None
        self.closing = False
        self.setStyleSheet("background-color: black;")
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating)
        self.surface = QWidget(self)
        self.surface.setAttribute(Qt.WidgetAttribute.WA_NativeWindow)
        self.surface.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.surface.hide()
        self.surface.installEventFilter(self)
        self.menu = QMenu(self)
        self.menu.setStyleSheet("QMenu { background: palette(window); color: palette(window-text); }"
                                " QMenu::item:selected { background: palette(highlight); color: palette(highlighted-text); }")
        self.full = self.menu.addAction("フルスクリーン")
        self.full.setCheckable(True)
        self.full.triggered.connect(self.toggle_fullscreen)
        self.pin = self.menu.addAction("最前面に表示")
        self.pin.setCheckable(True)
        self.pin.triggered.connect(self.set_topmost)
        self.menu.addSeparator()
        self.menu.addAction("閉じる", self.close)
        self.escape = QShortcut(QKeySequence("Esc"), self)
        self.escape.activated.connect(self.leave_fullscreen)
        self.configure.connect(self.configure_window)
        self.visibility.connect(self.surface.setVisible)
        self.report = QTimer(self, singleShot=True, interval=60)
        self.report.timeout.connect(self.publish)

    def configure_window(self, info):
        self.setWindowTitle(info["title"])
        if self.uid is None:
            screen = next((s for s in QGuiApplication.screens() if s.name() == info["screen"]),
                          QGuiApplication.primaryScreen())
            self.setScreen(screen)
            self.setGeometry(initial_rect(screen.availableGeometry(), info["aspect"], info["slot"]))
            self.show()
        self.uid = info["uid"]
        self.report.start()

    def publish(self):
        if self.uid and not self.closing:
            rect = self.normalGeometry() if self.isFullScreen() or self.isMaximized() else self.geometry()
            state = VideoWindowState(self.uid, int(self.winId()), rect.getRect(),
                                     self.isFullScreen(), self.pin.isChecked())
            self.changed.emit(asdict(state))

    def set_topmost(self, enabled):
        state = self.windowState()
        self.setWindowFlag(Qt.WindowType.WindowStaysOnTopHint, enabled)
        self.setWindowState(state)
        self.show()
        self.report.start()

    def toggle_fullscreen(self):
        if self.isFullScreen():
            self.leave_fullscreen()
        else:
            self.was_maximized = self.isMaximized()
            self.showFullScreen()

    def leave_fullscreen(self):
        if self.isFullScreen():
            if getattr(self, "was_maximized", False):
                self.showMaximized()
            else:
                self.showNormal()

    def changeEvent(self, event):
        super().changeEvent(event)
        if event.type() == QEvent.Type.WindowStateChange:
            self.full.setChecked(self.isFullScreen())
            self.report.start()

    def eventFilter(self, watched, event):
        if watched is self.surface:
            if event.type() == QEvent.Type.MouseButtonDblClick and event.button() == Qt.MouseButton.LeftButton:
                self.toggle_fullscreen()
                return True
            if event.type() == QEvent.Type.ContextMenu:
                self.menu.popup(event.globalPos())
                return True
        return super().eventFilter(watched, event)

    def contextMenuEvent(self, event):
        self.menu.popup(event.globalPos())

    def mouseDoubleClickEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton:
            self.toggle_fullscreen()

    def resizeEvent(self, event):
        self.surface.setGeometry(self.rect())
        self.report.start()
        super().resizeEvent(event)

    def moveEvent(self, event):
        self.report.start()
        super().moveEvent(event)

    def closeEvent(self, event):
        if not self.closing:
            self.closing = True
            self.user_close.emit()
        event.accept()
