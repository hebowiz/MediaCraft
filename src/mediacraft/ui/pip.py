"""PiP hit testing and previews in logical Qt coordinates."""
from dataclasses import replace
from math import floor

from PySide6.QtCore import QEvent, QPointF, QRectF, Qt, QTimer
from PySide6.QtGui import QColor, QPainter, QPen
from PySide6.QtWidgets import QApplication, QWidget

from mediacraft.player.channels import NS, canvas_aspect, fit, inset_rect


CURSORS = {
    "move": Qt.CursorShape.SizeAllCursor,
    "l": Qt.CursorShape.SizeHorCursor, "r": Qt.CursorShape.SizeHorCursor,
    "t": Qt.CursorShape.SizeVerCursor, "b": Qt.CursorShape.SizeVerCursor,
    "tl": Qt.CursorShape.SizeFDiagCursor, "br": Qt.CursorShape.SizeFDiagCursor,
    "tr": Qt.CursorShape.SizeBDiagCursor, "bl": Qt.CursorShape.SizeBDiagCursor,
}


def viewport(width, height, ref, margins=None):
    if margins is not None:
        left, top, right, bottom = margins
        return QRectF(width * left, height * top, width * (1 - left - right),
                      height * (1 - top - bottom))
    scale = min(width / (ref.width * ref.par), height / ref.height)
    w, h = ref.width * ref.par * scale, ref.height * scale
    return QRectF((width - w) / 2, (height - h) / 2, w, h)


def display_rect(area, ref, inset):
    x, y, w, h = inset_rect(ref, inset)
    sx, sy = area.width() / ref.width, area.height() / ref.height
    return QRectF(area.x() + x * sx, area.y() + y * sy, w * sx, h * sy)


def hit_test(rect, pos):
    # Keep a usable centre on very small insets. Qt positions are already DPI-scaled.
    dx, dy = min(7., rect.width() / 4), min(7., rect.height() / 4)
    if not rect.adjusted(-dx, -dy, dx, dy).contains(pos):
        return ""
    x = "l" if abs(pos.x() - rect.left()) <= dx else "r" if abs(pos.x() - rect.right()) <= dx else ""
    y = "t" if abs(pos.y() - rect.top()) <= dy else "b" if abs(pos.y() - rect.bottom()) <= dy else ""
    return y + x or "move"


def drag_layout(ref, inset, area, handle, delta):
    """Calculate each preview from the initial rectangle, never from the previous move."""
    x, y, w, h = original = inset_rect(ref, inset)
    percent = inset.percent
    if handle == "move":
        x += delta.x() * ref.width / area.width()
        y += delta.y() * ref.height / area.height()
    else:
        # Fixed point as fractions of the inset: opposite corner or opposite edge midpoint.
        sx = int("r" in handle) - int("l" in handle)
        sy = int("b" in handle) - int("t" in handle)
        ax, ay = (1 - sx) / 2, (1 - sy) / 2
        fixed_x, fixed_y = x + ax * w, y + ay * h
        ratio = canvas_aspect(ref, inset.track)
        # Project diagonal movement onto the aspect-constrained diagonal in display space.
        vx, vy = sx * area.width() / ref.width, sy * area.height() / ref.height / ratio
        change = (delta.x() * vx + delta.y() * vy) / (vx * vx + vy * vy)
        max_w = (ref.width - fixed_x if sx > 0 else fixed_x if sx < 0
                 else 2 * min(fixed_x, ref.width - fixed_x))
        max_h = (ref.height - fixed_y if sy > 0 else fixed_y if sy < 0
                 else 2 * min(fixed_y, ref.height - fixed_y))
        limit = min(max_w, max_h * ratio, ref.width * .55)
        initial = min(ref.width * percent / 100, ref.height * ratio)
        width = min(initial + change, limit)
        if change == 0 or (change > 0 and width <= initial):
            return inset
        percent = max(15., floor(width * 10000 / ref.width + 1e-8) / 100)
        new_w, new_h = fit(ref, inset.track, percent)
        x, y = fixed_x - ax * new_w, fixed_y - ay * new_h
    proposed = replace(inset, corner="custom", percent=percent,
                       x=min(1., max(0., x / ref.width)), y=min(1., max(0., y / ref.height)))
    px, py, pw, ph = inset_rect(ref, proposed)
    if (px, py, pw, ph) == original:
        return inset
    return replace(proposed, x=px / ref.width, y=py / ref.height)


class PreviewFrame(QWidget):
    """Owned, click-through native window above mpv's child HWND."""
    def __init__(self, parent):
        flags = (Qt.WindowType.Tool | Qt.WindowType.FramelessWindowHint
                 | Qt.WindowType.WindowTransparentForInput | Qt.WindowType.WindowDoesNotAcceptFocus)
        super().__init__(parent, flags)
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating)
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        self.setObjectName("pipPreview")
        self.setStyleSheet("#pipPreview { background-color: transparent; }")

    def paintEvent(self, event):
        painter = QPainter(self)
        rect = QRectF(self.rect()).adjusted(1.5, 1.5, -1.5, -1.5)
        painter.setPen(QPen(QColor(0, 0, 0, 200), 3))
        painter.drawRect(rect)
        painter.setPen(QPen(QColor("#57EBFF"), 2, Qt.PenStyle.DashLine))
        painter.drawRect(rect)
        painter.end()


class PipInteraction:
    def __init__(self, controller):
        self.controller = controller
        self.window = controller.window
        self.video = self.window.video_widget
        self.frame = PreviewFrame(self.window)
        self.handle = ""
        self.hover = ""
        self.capture_timer = QTimer(self.frame, interval=50)
        self.capture_timer.timeout.connect(self.check_capture)
        self.native_capture = None
        if QApplication.platformName() == "windows":
            import ctypes
            self.native_capture = ctypes.WinDLL("user32").GetCapture
            self.native_capture.restype = ctypes.c_void_p

    def area(self):
        return viewport(self.video.width(), self.video.height(), self.controller.plan.reference,
                        self.controller.backend.video_margins())

    def hit(self, pos):
        plan = self.controller.plan
        if not plan or not plan.inset or self.controller.busy or self.window.chapters.session:
            return "", False
        track = plan.inset.track
        t = plan.reference.start + round(self.controller.player.position * NS)
        if track.end and not track.start <= t < track.end:
            return "", False
        area = self.area()
        if area.contains(pos):
            rect = display_rect(area, plan.reference, plan.inset)
            return hit_test(rect, pos), rect.contains(pos)
        return "", False

    def set_hover(self, handle):
        if handle:
            if not self.hover:
                self.window._set_fullscreen_cursor_hidden(False)
            bar = self.window._fullscreen_overlay
            if bar.isVisible():
                plan = self.controller.plan
                rect = display_rect(self.area(), plan.reference, plan.inset)
                if self.video.mapToGlobal(rect.bottomRight()).y() >= bar.y() - 7:
                    bar.hide()
            self.video.setCursor(CURSORS[handle])
        elif self.hover:
            self.video.unsetCursor()
        self.hover = handle

    def start(self, pos, handle, inside):
        self.handle = handle
        self.inside = inside
        self.dragging = False
        self.origin = pos
        self.original = self.controller.plan
        self.canvas = self.area()
        self.window._overlay_hide_timer.stop()
        self.video.grabMouse()
        self.capture_timer.start()

    def check_capture(self):
        # On Windows ReleaseCapture can leave Qt's mouseGrabber unchanged.
        if (QWidget.mouseGrabber() is not self.video or
                (self.native_capture and self.native_capture() != int(self.video.winId()))):
            self.cancel()

    def target(self, pos):
        delta = pos - self.origin
        if not self.dragging and delta.manhattanLength() < QApplication.startDragDistance():
            return self.original.inset
        self.dragging = True
        return drag_layout(self.original.reference, self.original.inset, self.canvas, self.handle, delta)

    def preview(self, pos):
        inset = self.target(pos)
        if not self.dragging:
            return
        rect = display_rect(self.canvas, self.original.reference, inset)
        rect.translate(self.video.mapToGlobal(QPointF()))
        self.frame.setGeometry(rect.toRect())
        if not self.frame.isVisible():
            self.frame.show()
            self.frame.raise_()

    def cancel(self):
        self.set_hover("")
        if not self.handle:
            return
        self.handle = ""
        self.capture_timer.stop()
        self.frame.hide()
        if QWidget.mouseGrabber() is self.video:
            self.video.releaseMouse()
        if self.window.isFullScreen() and self.window._playback_active:
            self.window._overlay_hide_timer.start()

    def finish(self, pos):
        inset = self.target(pos)
        plan = self.original
        self.cancel()
        if not self.dragging and not self.inside:
            # The resize hit zone extends beyond the visible image. A plain
            # click in that outer strip still belongs to the main video.
            self.video.schedule_click()
        elif plan is self.controller.plan and inset != plan.inset:
            self.controller.change(replace(plan, inset=inset), sync_dialog=True)

    def event(self, watched, event):
        kind = event.type()
        if self.handle:
            if kind in (QEvent.Type.ShortcutOverride, QEvent.Type.KeyPress) and event.key() == Qt.Key.Key_Escape:
                event.accept()
                if kind == QEvent.Type.KeyPress:
                    self.cancel()
                return True
            if ((watched is self.window and kind in (QEvent.Type.WindowDeactivate, QEvent.Type.Move,
                                                     QEvent.Type.WindowStateChange, QEvent.Type.DevicePixelRatioChange))
                    or (watched is self.video and kind in (QEvent.Type.Hide, QEvent.Type.Move,
                                                          QEvent.Type.Resize, QEvent.Type.UngrabMouse))):
                self.cancel()
        if watched is not self.video:
            return False
        if self.handle:
            if kind == QEvent.Type.MouseMove:
                self.preview(event.position())
                return True
            if kind == QEvent.Type.MouseButtonRelease:
                if event.button() == Qt.MouseButton.LeftButton:
                    self.finish(event.position())
                return True
            return kind in (QEvent.Type.MouseButtonPress, QEvent.Type.MouseButtonDblClick,
                            QEvent.Type.Wheel, QEvent.Type.ContextMenu)
        if kind == QEvent.Type.Leave:
            self.set_hover("")
        if kind not in (QEvent.Type.MouseMove, QEvent.Type.MouseButtonPress, QEvent.Type.MouseButtonDblClick):
            return False
        handle, inside = self.hit(event.position())
        self.set_hover(handle)
        if not handle:
            return False
        if kind == QEvent.Type.MouseMove:
            return True
        if event.button() != Qt.MouseButton.LeftButton:
            return False
        if kind == QEvent.Type.MouseButtonDblClick:
            if not inside:
                return False
            self.video.cancel_click()
            self.controller.exchange()
            return True
        self.video.cancel_click()
        if kind == QEvent.Type.MouseButtonPress and not self.controller.request:
            self.start(event.position(), handle, inside)
        return True
