from bisect import bisect_left

from PySide6.QtCore import QPoint, QRectF, Qt, Signal
from PySide6.QtGui import QColor, QMouseEvent, QPaintEvent, QPainter, QPen
from PySide6.QtWidgets import QSlider, QStyle, QStyleOptionSlider

from mediacraft.chapters.model import SECOND, Chapter


class DirectSlider(QSlider):
    """A slider that jumps to the pointer and keeps dragging from there."""

    interaction_started = Signal()
    value_committed = Signal(int)
    hover_value_changed = Signal(int, QPoint)
    hover_left = Signal()

    def __init__(self, orientation: Qt.Orientation, parent=None) -> None:
        super().__init__(orientation, parent)
        self._chapters: tuple[Chapter, ...] = ()
        self._marker_geometry = None
        self._pointer_active = False
        self._ab_start: float | None = None
        self._ab_end: float | None = None
        self._ab_duration = 0.0
        self._ab_enabled = False
        self._centered_track = False
        self._zero_marker = False
        self.setMouseTracking(True)

    def set_chapters(self, chapters: tuple[Chapter, ...]) -> None:
        self._chapters = tuple(sorted(chapters, key=lambda c: c.start_ns))
        self._marker_geometry = None
        self.update()

    def hovered_chapter(self, seconds: float) -> str:
        if not self._chapters or self._ab_duration <= 0:
            return ""
        ns = round(seconds * SECOND)
        i = bisect_left(self._chapters, ns, key=lambda c: c.start_ns)
        item = min(self._chapters[max(0, i - 1):i + 1], key=lambda c: abs(c.start_ns - ns))
        if abs(item.start_ns - ns) * max(1, self.width() - 14) <= 4 * SECOND * self._ab_duration:
            return item.label()
        return ""

    def set_zero_marker(self, enabled: bool) -> None:
        self._zero_marker = enabled
        self.update()

    def set_centered_track(self, enabled: bool) -> None:
        self._centered_track = enabled
        self.setStyleSheet(
            """
            QSlider::groove:horizontal,
            QSlider::sub-page:horizontal,
            QSlider::add-page:horizontal,
            QSlider::handle:horizontal {
                background: transparent;
                border: none;
            }
            QSlider::groove:horizontal {
                height: 5px;
            }
            QSlider::handle:horizontal {
                width: 14px;
                margin: -5px 0;
            }
            """
            if enabled
            else ""
        )
        self.update()

    def set_ab_points(
        self,
        start: float | None,
        end: float | None,
        duration: float,
        enabled: bool,
    ) -> None:
        self._ab_start = start
        self._ab_end = end
        self._ab_duration = max(0.0, duration)
        self._ab_enabled = enabled
        self.update()

    def paintEvent(self, event: QPaintEvent) -> None:
        super().paintEvent(event)
        if self.orientation() != Qt.Orientation.Horizontal:
            return

        option = QStyleOptionSlider()
        self.initStyleOption(option)
        groove = self.style().subControlRect(
            QStyle.ComplexControl.CC_Slider,
            option,
            QStyle.SubControl.SC_SliderGroove,
            self,
        )
        handle = self.style().subControlRect(
            QStyle.ComplexControl.CC_Slider,
            option,
            QStyle.SubControl.SC_SliderHandle,
            self,
        )
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)

        if self._centered_track:
            track_left = self._value_x(
                self.minimum(), groove, handle.width(), option.upsideDown
            )
            track_right = self._value_x(
                self.maximum(), groove, handle.width(), option.upsideDown
            )
            position_x = self._value_x(
                self.value(), groove, handle.width(), option.upsideDown
            )
            track_y = groove.center().y()
            track_color = QColor("#3a3f49")
            progress_color = QColor("#477eae")
            handle_color = QColor("#6ca6dc")
            handle_outline_color = QColor("#f4f7fb")
            if not self.isEnabled():
                track_color.setAlpha(115)
                progress_color.setAlpha(115)
                handle_color.setAlpha(115)
                handle_outline_color.setAlpha(115)

            track_pen = QPen(track_color, max(1, groove.height()))
            track_pen.setCapStyle(Qt.PenCapStyle.FlatCap)
            painter.setPen(track_pen)
            painter.drawLine(track_left, track_y, track_right, track_y)

            progress_pen = QPen(progress_color, max(1, groove.height()))
            progress_pen.setCapStyle(Qt.PenCapStyle.FlatCap)
            painter.setPen(progress_pen)
            if option.upsideDown:
                painter.drawLine(position_x, track_y, track_right, track_y)
            else:
                painter.drawLine(track_left, track_y, position_x, track_y)
        else:
            handle_color = QColor("#6ca6dc")
            handle_outline_color = QColor("#f4f7fb")

        if self._zero_marker:
            x = self._value_x(0, groove, handle.width(), option.upsideDown)
            y = groove.center().y()
            painter.setPen(QPen(self.palette().windowText().color(), 1.5))
            painter.drawLine(x, y - 10, x, y - 6)
            painter.drawLine(x, y + 6, x, y + 10)

        start_x = (
            self._point_x(self._ab_start, groove, handle.width(), option.upsideDown)
            if self._ab_duration > 0
            else None
        )
        end_x = (
            self._point_x(self._ab_end, groove, handle.width(), option.upsideDown)
            if self._ab_duration > 0
            else None
        )
        if self._ab_enabled and start_x is not None and end_x is not None:
            fill = QColor(240, 180, 41, 210)
            painter.fillRect(start_x, groove.top(), max(1, end_x - start_x), groove.height(), fill)
        if self._centered_track and self._ab_duration and self._chapters:
            geometry = (track_left, track_right, self._ab_duration)
            if self._marker_geometry != geometry:
                self._marker_geometry = geometry
                self._markers = {
                    round(track_left + (track_right - track_left) * c.start_ns / SECOND / self._ab_duration)
                    for c in self._chapters if 0 <= c.start_ns <= self._ab_duration * SECOND
                }
            painter.setPen(QPen(QColor("#daabff"), 1))
            for x in self._markers:
                painter.drawLine(x, track_y - 5, x, track_y + 4)
        if start_x is not None:
            painter.setPen(QPen(QColor("#61d287"), 2))
            painter.drawLine(start_x, 1, start_x, self.height() - 2)
        if end_x is not None:
            painter.setPen(QPen(QColor("#f2a65a"), 2))
            painter.drawLine(end_x, 1, end_x, self.height() - 2)

        if self._centered_track or self._ab_duration > 0:
            handle_center_x = self._value_x(
                self.value(), groove, handle.width(), option.upsideDown
            )
            handle_center_y = handle.y() + handle.height() / 2
            handle_diameter = 9.0
            painter.setPen(QPen(handle_outline_color, 1.25))
            painter.setBrush(handle_color)
            painter.drawEllipse(
                QRectF(
                    handle_center_x - handle_diameter / 2,
                    handle_center_y - handle_diameter / 2,
                    handle_diameter,
                    handle_diameter,
                )
            )
        painter.end()

    def _point_x(
        self,
        point: float | None,
        groove,
        handle_width: int,
        upside_down: bool,
    ) -> int | None:
        if point is None:
            return None
        ratio = max(0.0, min(1.0, point / self._ab_duration))
        point_value = self.minimum() + int(ratio * (self.maximum() - self.minimum()))
        return self._value_x(point_value, groove, handle_width, upside_down)

    def _value_x(
        self,
        value: int,
        groove,
        handle_width: int,
        upside_down: bool,
    ) -> int:
        available = max(0, groove.width() - handle_width)
        handle_position = QStyle.sliderPositionFromValue(
            self.minimum(),
            self.maximum(),
            value,
            available,
            upside_down,
        )
        return groove.left() + handle_position + round(handle_width / 2)

    def mousePressEvent(self, event: QMouseEvent) -> None:
        if event.button() != Qt.MouseButton.LeftButton:
            super().mousePressEvent(event)
            return

        self._pointer_active = True
        self.setSliderDown(True)
        self.interaction_started.emit()
        self._set_value_from_pointer(event)
        event.accept()

    def mouseMoveEvent(self, event: QMouseEvent) -> None:
        if not self._pointer_active:
            super().mouseMoveEvent(event)
            self.hover_value_changed.emit(
                self._value_from_pointer(event),
                event.globalPosition().toPoint(),
            )
            return
        self._set_value_from_pointer(event)
        self.hover_value_changed.emit(
            self.value(),
            event.globalPosition().toPoint(),
        )
        event.accept()

    def leaveEvent(self, event) -> None:
        self.hover_left.emit()
        super().leaveEvent(event)

    def mouseReleaseEvent(self, event: QMouseEvent) -> None:
        if event.button() != Qt.MouseButton.LeftButton or not self._pointer_active:
            super().mouseReleaseEvent(event)
            return

        self._set_value_from_pointer(event)
        self._pointer_active = False
        self.setSliderDown(False)
        self.value_committed.emit(self.value())
        event.accept()

    def _set_value_from_pointer(self, event: QMouseEvent) -> None:
        self.setValue(self._value_from_pointer(event))

    def _value_from_pointer(self, event: QMouseEvent) -> int:
        option = QStyleOptionSlider()
        self.initStyleOption(option)
        style = self.style()
        groove = style.subControlRect(
            QStyle.ComplexControl.CC_Slider,
            option,
            QStyle.SubControl.SC_SliderGroove,
            self,
        )
        handle = style.subControlRect(
            QStyle.ComplexControl.CC_Slider,
            option,
            QStyle.SubControl.SC_SliderHandle,
            self,
        )

        if self.orientation() == Qt.Orientation.Horizontal:
            if self._zero_marker:
                center = self._value_x(0, groove, handle.width(), option.upsideDown)
                if abs(event.position().x() - center) <= 1:
                    return 0
            slider_min = groove.x()
            slider_max = groove.right() - handle.width() + 1
            pointer_position = round(event.position().x() - handle.width() / 2)
        else:
            slider_min = groove.y()
            slider_max = groove.bottom() - handle.height() + 1
            pointer_position = round(event.position().y() - handle.height() / 2)

        return QStyle.sliderValueFromPosition(
            self.minimum(),
            self.maximum(),
            pointer_position - slider_min,
            max(1, slider_max - slider_min),
            option.upsideDown,
        )
