from math import ceil, floor, log10

from PySide6.QtCore import Qt, Signal, QRect
from PySide6.QtGui import QColor, QPainter
from PySide6.QtWidgets import QAbstractScrollArea

from mediacraft.chapters.model import timestamp, SECOND
from mediacraft.composer.model import Project


def clock(ns):
    return ("−" if ns < 0 else "") + timestamp(abs(ns))


class Timeline(QAbstractScrollArea):
    selected = Signal(int)
    moved = Signal(str, object)
    adjusting = Signal(str, object)
    seek = Signal(object)
    label = 166
    ruler = 34
    lane = 39

    def __init__(self):
        super().__init__()
        self.setMinimumHeight(168)
        self.project = Project()
        self.cursor_ns = 0
        self.scale = 65.
        self.first = -SECOND
        self.row = -1
        self.drag = None
        self.grouped = True
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.setToolTip("目盛をクリックして移動。バーを左右にドラッグして調整。Ctrl＋ホイールで拡大・縮小。")

    def set_project(self, project, fit=False):
        self.project = project
        self.drag = None
        self.first = min([0] + [c.offset for c in project.clips] + [m.start_ns for m in project.chapters]) - SECOND
        last = max([SECOND] + [c.end for c in project.clips] + [m.start_ns for m in project.chapters])
        self.span = (last - self.first) / SECOND + 1
        self.zoom(1, fit)

    def zoom(self, factor, fit=False):
        width = max(1, self.viewport().width() - self.label)
        bar = self.horizontalScrollBar()
        middle = (bar.value() + width / 2) / self.scale
        self.scale = width / self.span if fit else min(2000, max(.001, self.scale * factor))
        self.scale = min(self.scale, 2_000_000_000 / self.span)
        bar.setRange(0, max(0, ceil(self.span * self.scale) - width))
        bar.setPageStep(width)
        bar.setValue(0 if fit else round(middle * self.scale - width / 2))
        height = max(1, self.viewport().height() - self.ruler)
        self.verticalScrollBar().setRange(0, max(0, len(self.project.clips) * self.lane - height))
        self.verticalScrollBar().setPageStep(height)
        self.verticalScrollBar().setSingleStep(self.lane)
        self.viewport().update()

    def resizeEvent(self, event):
        super().resizeEvent(event)
        if hasattr(self, "span"):
            self.zoom(1)

    def x(self, ns):
        return self.label + round((ns - self.first) / SECOND * self.scale) - self.horizontalScrollBar().value()

    def at(self, x):
        return self.first + round((x - self.label + self.horizontalScrollBar().value()) / self.scale * SECOND)

    def y(self, i):
        return self.ruler + i * self.lane - self.verticalScrollBar().value()

    def highlight(self, i):
        self.row = i
        if i >= 0:
            bar = self.verticalScrollBar()
            if self.y(i) < self.ruler:
                bar.setValue(i * self.lane)
            elif self.y(i) + self.lane > self.viewport().height():
                bar.setValue((i + 1) * self.lane - bar.pageStep())
        self.viewport().update()

    def set_cursor(self, ns):
        self.cursor_ns = ns
        self.viewport().update()

    def paintEvent(self, _):
        p = QPainter(self.viewport())
        w, h = self.viewport().width(), self.viewport().height()
        p.fillRect(self.viewport().rect(), QColor("#12151c"))
        p.fillRect(0, 0, w, self.ruler, QColor("#242b36"))
        p.setPen(QColor("#a8bdd3"))
        p.drawText(10, 22, "CH  /  基準相対時刻")
        project = self.project
        if self.drag:
            try:
                project = project.move(self.drag[0], self.drag[2], self.grouped)
            except ValueError:
                pass
        for i, clip in enumerate(project.clips):
            y = self.y(i)
            if y + self.lane <= self.ruler or y >= h:
                continue
            p.setClipRect(0, self.ruler, w, h)
            if i == self.row:
                p.fillRect(0, y, w, self.lane, QColor("#26394c"))
            color = "#39404c" if not clip.enabled else (
                "#256394" if clip.track.kind == "video" else "#17675b")
            p.setPen(QColor("#eff6ff" if clip.enabled else "#8896a6"))
            label = ("◆ " if clip.clip_id == project.main else "") + f"{i+1}  {clip.name}"
            p.drawText(10, y + 24, p.fontMetrics().elidedText(label, Qt.TextElideMode.ElideRight, self.label-18))
            p.setClipRect(self.label, self.ruler, w-self.label, h)
            x = self.x(clip.offset)
            end = self.x(clip.end)
            p.fillRect(x, y + 4, max(2, end-x), self.lane-8, QColor(color))
            if end - x > 30:
                p.drawText(QRect(max(self.label, x)+6, y, max(0, end-max(self.label, x)-8), self.lane),
                           Qt.AlignmentFlag.AlignVCenter, f"{clock(clip.offset)}   –   {clock(clip.end)}")
        p.setClipRect(self.label, 0, w-self.label, h)
        every = 10 ** floor(log10(115 / self.scale))
        step = next(v * every for v in (1, 2, 5, 10) if v * every * self.scale >= 114)
        left = self.at(self.label) / SECOND
        for n in range(ceil(left / step), ceil(self.at(w) / SECOND / step)):
            ns = round(n * step * SECOND)
            x = self.x(ns)
            p.setPen(QColor("#a8bdd3"))
            p.drawText(x+4, 19, clock(ns))
            p.setPen(QColor("#40556a" if not ns else "#303f5040"))
            p.drawLine(x, 22, x, h)
        p.setPen(QColor("#f9c74f"))
        for item in project.chapters:
            x = self.x(item.start_ns)
            p.drawText(x-5, 33, "▼")
            p.drawLine(x, self.ruler, x, h)
        p.setPen(QColor("#ff796e"))
        p.drawLine(self.x(self.cursor_ns), 0, self.x(self.cursor_ns), h)
        p.end()

    def mousePressEvent(self, e):
        if e.button() != Qt.MouseButton.LeftButton:
            return
        self.setFocus()
        x, y = e.position().toPoint().toTuple()
        i = (y - self.ruler + self.verticalScrollBar().value()) // self.lane
        if y >= self.ruler and 0 <= i < len(self.project.clips):
            clip = self.project.clips[i]
            self.selected.emit(i)
            if x < self.label:
                return
            if clip.clip_id != self.project.main and self.x(clip.offset) <= x <= self.x(clip.end):
                self.drag = (clip.clip_id, self.at(x) - clip.offset, clip.offset)
                return
        if x >= self.label:
            target = self.at(x)
            for item in self.project.chapters:
                if abs(self.x(item.start_ns) - x) <= 6:
                    target = item.start_ns
                    break
            self.seek.emit(target)

    def mouseMoveEvent(self, e):
        if self.drag:
            key, anchor, _ = self.drag
            self.drag = key, anchor, self.at(e.position().x()) - anchor
            self.adjusting.emit(key, self.drag[2])
            self.viewport().update()

    def mouseReleaseEvent(self, e):
        if self.drag and e.button() == Qt.MouseButton.LeftButton:
            key, anchor, _ = self.drag
            self.drag = None
            self.moved.emit(key, self.at(e.position().x()) - anchor)
            self.viewport().update()

    def keyPressEvent(self, event):
        if self.drag and event.key() == Qt.Key.Key_Escape:
            self.drag = None
            self.adjusting.emit("", 0)
            self.viewport().update()
        else:
            super().keyPressEvent(event)

    def wheelEvent(self, event):
        if event.modifiers() & Qt.KeyboardModifier.ControlModifier:
            self.zoom(1.4 if event.angleDelta().y() > 0 else 1/1.4)
        else:
            super().wheelEvent(event)
