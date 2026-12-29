from bisect import bisect_right
from math import ceil, floor, log10

from PySide6.QtCore import Qt, Signal, QRect, QLine
from PySide6.QtGui import QColor, QImage, QPainter
from PySide6.QtWidgets import QAbstractScrollArea

from mediacraft.chapters.model import timestamp, SECOND
from mediacraft.composer.model import Project
from mediacraft.composer.wave_jobs import Waves
from mediacraft.composer.waveform import BIN, BINS, CHUNK, resolution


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
        self.audio_height = 92
        self.edges = [0]
        self.issues = ()
        self.strips = {}
        self.waves = Waves(self)
        self.waves.updated.connect(self.strips.clear)
        self.horizontalScrollBar().valueChanged.connect(self.waves.changed)
        self.verticalScrollBar().valueChanged.connect(self.waves.changed)
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.setToolTip("目盛をクリックして移動。バーを左右にドラッグして調整。Ctrl＋ホイールで拡大・縮小。")

    def waveform_options(self, enabled, height):
        self.waves.enabled = enabled
        self.audio_height = height
        self.set_project(self.project, issues=self.issues)
        self.highlight(self.row)

    def set_project(self, project, fit=False, issues=()):
        self.project = project
        self.issues = issues
        self.waves.sync(project, issues)
        self.edges = [0]
        for clip in project.clips:
            audio = self.waves.enabled and clip.track.kind == "audio"
            self.edges.append(self.edges[-1] + (self.audio_height if audio else self.lane))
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
        self.verticalScrollBar().setRange(0, max(0, self.edges[-1] - height))
        self.verticalScrollBar().setPageStep(height)
        self.verticalScrollBar().setSingleStep(self.lane)
        self.waves.changed()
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
        return self.ruler + self.edges[i] - self.verticalScrollBar().value()

    def highlight(self, i):
        self.row = i
        if 0 <= i < len(self.project.clips):
            bar = self.verticalScrollBar()
            if self.y(i) < self.ruler:
                bar.setValue(self.edges[i])
            elif self.y(i+1) > self.viewport().height():
                bar.setValue(self.edges[i+1] - bar.pageStep())
        self.viewport().update()

    def set_cursor(self, ns):
        if self.waves.pending and ns // CHUNK != self.cursor_ns // CHUNK:
            self.waves.changed()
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
            height = self.y(i+1) - y
            if y + height <= self.ruler or y >= h:
                continue
            p.setClipRect(0, self.ruler, w, h)
            if i == self.row:
                p.fillRect(0, y, w, height, QColor("#26394c"))
            color = "#39404c" if not clip.enabled else (
                "#256394" if clip.track.kind == "video" else "#17675b")
            p.setPen(QColor("#eff6ff" if clip.enabled else "#8896a6"))
            label = ("◆ " if clip.clip_id == project.main else "") + f"{i+1}  {clip.name}"
            p.drawText(10, y + 24, p.fontMetrics().elidedText(label, Qt.TextElideMode.ElideRight, self.label-18))
            p.setClipRect(self.label, self.ruler, w-self.label, h)
            x = self.x(clip.offset)
            end = self.x(clip.end)
            if end < self.label or x >= w:
                continue
            start = max(x, self.label)
            p.fillRect(start, y + 4, max(2, min(w, end)-start), height-8, QColor(color))
            if self.waves.enabled and clip.track.kind == "audio":
                self.draw_wave(p, clip, y, height, start, min(w, end))
                continue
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

    def draw_wave(self, p, clip, y, height, left, right):
        key = self.waves.keys.get(clip.clip_id)
        failed = not key or key in self.waves.failed
        step = resolution(self.scale)
        origin = self.x(clip.offset)
        start = left-origin
        stop = right-origin
        width = self.viewport().width()
        cached = self.strips.get(clip.clip_id)
        signature = (key, self.scale, height, clip.enabled)
        if right <= left:
            return
        if failed:
            p.drawText(left+6, y+20, "波形を表示できません")
            return
        if not cached or cached[0] != signature or start < cached[1] or stop > cached[2]:
            # Keep a small margin so dragging usually only translates the image.
            x0 = max(0, start-256)
            x1 = x0 + width+512
            image, labels, missing = self.wave_image(clip, key, x0, x1, height, step)
            cached = (signature, x0, x1, image, labels, missing)
            if sum(s[3].sizeInBytes() for s in self.strips.values()) + image.sizeInBytes() > 16*1024**2:
                self.strips.clear()
            self.strips[clip.clip_id] = cached
        _, x0, _, image, labels, missing = cached
        text = f"{clock(clip.offset)}   –   {clock(clip.end)}"
        if any(a < stop and b > start for a, b in missing):
            text += "    波形を準備中"
        p.drawText(QRect(left+6, y+4, max(0, right-left-8), 21), Qt.AlignmentFlag.AlignVCenter, text)
        p.drawImage(left, y, image, start-x0, 0, right-left, height)
        p.setClipRect(0, self.ruler, self.label, self.viewport().height())
        for label, center, color in labels:
            p.setPen(color)
            p.drawText(22, y+center+5, label)

    def wave_image(self, clip, key, x0, x1, height, step):
        count = BINS // step
        dx = step * BIN * self.scale / SECOND
        chunk_width = count * dx
        first = floor(x0/chunk_width)
        last = min((clip.track.duration-1)//CHUNK, floor(x1/chunk_width))
        tiles, missing = [], []
        for index in range(first, last+1):
            data = self.waves.memory.get((key, index, step))
            if data:
                tiles.append((index, memoryview(data).cast("h")))
            else:
                missing.append((index*chunk_width, (index+1)*chunk_width))
        lanes = len(tiles[0][1]) // (count*2) if tiles else (2 if clip.track.channels == 2 else 1)
        names = ("L", "R") if lanes == 2 else ("全ch" if clip.track.channels > 2 else "MONO",)
        band = (height-32) // lanes
        image = QImage(x1-x0, height, QImage.Format.Format_ARGB32_Premultiplied)
        image.fill(Qt.GlobalColor.transparent)
        painter = QPainter(image)
        labels = []
        for channel, name in enumerate(names):
            center = 26 + channel*band + band//2
            color = QColor(("#97f2d5" if channel == 0 else "#9edaff") if clip.enabled else "#8a969e")
            labels.append((name, center, color))
            lines = []
            gain = (band//2-2)/32768
            for index, values in tiles:
                offset = index*chunk_width-x0
                start = max(0, floor(-offset/dx))
                stop = min(count, ceil((x1-x0-offset)/dx))
                for n in range(start, stop):
                    k = (channel*count+n)*2
                    x = round(offset+n*dx)
                    lines.append(QLine(x, center-round(values[k+1]*gain),
                                       x, center-round(values[k]*gain)))
            painter.setPen(color)
            if lines:
                painter.drawLines(lines)
        painter.end()
        return image, labels, missing

    def mousePressEvent(self, e):
        if e.button() != Qt.MouseButton.LeftButton:
            return
        self.setFocus()
        x, y = e.position().toPoint().toTuple()
        i = bisect_right(self.edges, y - self.ruler + self.verticalScrollBar().value()) - 1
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
