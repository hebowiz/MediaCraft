"""Project editor with asynchronous probes, direct preview and verified export."""
from dataclasses import replace
from pathlib import Path

from PySide6.QtCore import QSettings, QSignalBlocker, Qt, QUrl, Signal, Slot
from PySide6.QtGui import QDesktopServices, QKeySequence
from PySide6.QtWidgets import (
    QAbstractItemView, QCheckBox, QComboBox, QDoubleSpinBox, QFileDialog, QHBoxLayout, QHeaderView,
    QLabel, QListWidget, QMainWindow, QMessageBox, QProgressBar, QPushButton, QSplitter,
    QSlider, QSizePolicy, QTableWidget, QTableWidgetItem, QVBoxLayout, QWidget,
)

from mediacraft.chapters.model import SECOND, MS
from mediacraft.composer import mux, project
from mediacraft.composer.export import Destination, ExportResult
from mediacraft.composer.direct import Direct
from mediacraft.composer.model import Project
from mediacraft.composer.preview import PreviewPane
from mediacraft.composer.session import Jobs
from mediacraft.composer.timeline import Timeline, clock
from mediacraft.ui.chapter_panel import ChapterDialog
from mediacraft.ui.main_window import MainWindow


def line(layout, *widgets):
    row = QHBoxLayout()
    for widget in widgets:
        if widget is None:
            row.addStretch()
        else:
            row.addWidget(widget)
    layout.addLayout(row)
    return row


def button(text, fn):
    b = QPushButton(text)
    b.clicked.connect(lambda: fn())
    return b


def panel():
    w = QWidget()
    layout = QVBoxLayout(w)
    layout.setContentsMargins(2, 2, 2, 2)
    return w, layout


class Composer(QMainWindow):
    open_output = Signal(str)
    reader_command = Signal(str, object)
    managed = False
    writer = None

    def __init__(self, directory=""):
        super().__init__()
        self.directory = directory
        self.project = self.saved = Project()
        self.path = None
        self.undo = []
        self.issues = {}
        self.setAcceptDrops(True)
        self.resize(1480, 880)
        self.setMinimumSize(950, 610)
        self.setStyleSheet("""
            QTableWidget, QListWidget { background:#15191f; border:1px solid #354351; }
            QTableWidget::item:selected, QListWidget::item:selected { background:#2b5069; }
            QHeaderView::section { background:#232d39; color:#b9cde1; padding:6px; border:none; }
            QPushButton#primary { background:#146451; border:1px solid #36a489; font-weight:600; }
            QLabel#heading { font-weight:600; color:#9ed6f0; }
            QProgressBar { background:#222c39; text-align:center; }
            QProgressBar::chunk { background:#146451; }
        """)
        self.jobs = Jobs(self)
        self.jobs.done.connect(self.completed, Qt.ConnectionType.QueuedConnection)
        self.analysis = {}
        self.preview = PreviewPane()
        self.preview.settings.connect(self.settings)
        self.preview.position.connect(self.position)
        self.preview.lock_changed.connect(self.controls)
        self.editor, layout = panel()
        layout.setContentsMargins(12, 8, 12, 6)
        main, outer = panel()
        self.setCentralWidget(main)
        outer.addWidget(self.editor, 1)
        self.project_menu = self.menuBar().addMenu("プロジェクト")
        self.shortcuts = {}
        for name, key, fn in (("新規", "Ctrl+N", self.new), ("開く…", "Ctrl+O", self.open_project),
                              ("保存", "Ctrl+S", self.save), ("名前を付けて保存…", "Ctrl+Shift+S", self.save_as),
                              ("元に戻す", "Ctrl+Z", self.revert), ("閉じる", "Ctrl+W", self.close)):
            action = self.project_menu.addAction(name + "\t" + key)
            self.shortcuts[QKeySequence(key)] = action
            action.triggered.connect(fn)
        self.project_menu.addSeparator()
        self.project_menu.addAction("MKVを再編集…", self.edit_mkv)
        self.project_menu.addAction("詳細解析で素材を追加…", lambda: self.browse(detailed=True))
        self.project_menu.addAction("プレビューを閉じる", lambda: self.preview.dispose(clear=True))
        self.project_menu.addAction("波形キャッシュを削除", self.clear_waves)
        self.project_menu.addAction("MKV出力…", self.export)
        self.summary = QLabel()
        self.summary.setObjectName("heading")
        self.refresh_button = button("プレビュー更新", self.refresh)
        self.refresh_button.setObjectName("primary")
        self.export_button = button("MKV出力…", self.export)
        self.undo_button = button("元に戻す", self.revert)
        self.toolbar, tools = panel()
        layout.addWidget(self.toolbar)
        line(tools, button("＋ 素材を追加", self.browse), button("再リンク…", self.relink),
             button("素材を削除", lambda: self.remove(True)), button("プロジェクト保存…", self.save),
             self.undo_button, None, self.summary, self.refresh_button, self.export_button)
        self.save_playback = button("再生設定を保存…", self.save_metadata)
        self.save_markers = button("チャプターを保存…", lambda: self.save_metadata(chapters=True))
        self.target_label = QLabel()
        self.target_label.setTextFormat(Qt.TextFormat.PlainText)
        self.target_label.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        self.save_hint = QLabel()
        line(tools, button("MKVを再編集…", self.edit_mkv), self.target_label, self.save_hint,
             self.save_markers, self.save_playback)
        vertical = QSplitter(Qt.Orientation.Vertical)
        layout.addWidget(vertical, 1)
        upper = QSplitter()
        vertical.addWidget(upper)
        side = QSplitter(Qt.Orientation.Vertical)
        upper.addWidget(side)
        upper.addWidget(self.preview)
        left, tl = panel()
        side.addWidget(left)
        label = QLabel("トラック")
        label.setObjectName("heading")
        line(tl, label, None,
             button("素材 ↑", lambda: self.reorder(-1, True)), button("素材 ↓", lambda: self.reorder(1, True)),
             button("CH ↑", lambda: self.reorder(-1)), button("CH ↓", lambda: self.reorder(1)))
        self.table = QTableWidget(0, 8)
        self.table.setHorizontalHeaderLabels(["採用", "種別", "素材 / トラック", "CH名", "言語", "役割", "開始", "終了"])
        self.table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.table.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.table.setEditTriggers(QAbstractItemView.EditTrigger.DoubleClicked |
                                   QAbstractItemView.EditTrigger.EditKeyPressed)
        self.table.verticalHeader().setDefaultSectionSize(30)
        self.table.setShowGrid(False)
        self.table.setWordWrap(False)
        self.table.setMinimumHeight(102)
        self.table.horizontalHeader().setMinimumSectionSize(40)
        for i, width in enumerate((42, 46, 128, 112, 46, 48, 98, 98)):
            self.table.setColumnWidth(i, width)
        self.table.horizontalHeader().setSectionResizeMode(3, QHeaderView.ResizeMode.Stretch)
        tl.addWidget(self.table)
        self.table.itemChanged.connect(self.edit)
        self.table.currentCellChanged.connect(self.select)
        line(tl, button("基準映像にする", self.reference), button("既定音声にする", self.default_audio),
             None, button("CH削除", lambda: self.remove(False)))
        right, rl = panel()
        side.addWidget(right)
        label = QLabel("チャプター")
        label.setObjectName("heading")
        line(rl, label, None, button("基準から取り込む", self.import_chapters),
             button("＋ 追加", self.add_marker), button("編集", self.edit_marker), button("削除", self.remove_marker))
        self.markers = QListWidget()
        self.markers.setMinimumHeight(46)
        self.markers.itemClicked.connect(lambda _: self.seek(self.project.chapters[self.markers.currentRow()].start_ns))
        self.markers.itemDoubleClicked.connect(lambda _: self.edit_marker())
        rl.addWidget(self.markers)
        upper.setSizes([680, 770])
        side.setSizes([310, 170])
        lower, bl = panel()
        vertical.addWidget(lower)
        self.group = QCheckBox("素材単位")
        self.group.setChecked(True)
        self.offset = QDoubleSpinBox()
        self.offset.setDecimals(6)
        self.offset.setRange(-4e12, 4e12)
        self.offset.setSuffix(" ms")
        self.offset.setKeyboardTracking(False)
        self.offset.setFixedWidth(180)
        self.frame_series = None
        self.adjust_target = QLabel()
        self.adjust_target.setTextFormat(Qt.TextFormat.PlainText)
        self.adjust_target.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        self.adjust_target.setObjectName("heading")
        self.timing_info = QLabel()
        self.timing_info.setFixedWidth(self.fontMetrics().horizontalAdvance('MKV内 −000:00:00.000   →   補正後 −000:00:00.000') + 10)
        self.kind = QLabel()
        self.steps = QComboBox()
        self.steps.addItems(["1 ms", "10 ms", "100 ms", "1000 ms"])
        self.steps.setCurrentIndex(1)
        self.fine = QSlider(Qt.Orientation.Horizontal)
        self.fine.setRange(-1000, 1000)
        self.fine.setToolTip("現在値から ±1000 ms。離すとつまみが中央に戻ります。")
        self.fine.setMinimumWidth(95)
        self.fine.setPageStep(10)
        self.fine.sliderPressed.connect(self.fine_start)
        self.fine.valueChanged.connect(self.fine_move)
        self.fine.sliderReleased.connect(self.fine_end)
        self.restore_value = button("保存値に戻す", self.restore_offset)
        self.reset_button = button("リセット", self.reset)
        self.minus = button("−", lambda: self.nudge(-1))
        self.plus = button("＋", lambda: self.nudge(1))
        self.back = button("−1F", lambda: self.step(-1))
        self.forward = button("＋1F", lambda: self.step(1))
        for b in (self.back, self.forward):
            b.setToolTip("基準映像の平均FPSで換算します。VFRでは推定値です。")
        for b in (self.minus, self.plus):
            b.setAutoRepeat(True)
        self.offset.valueChanged.connect(self.adjust)
        self.timeline = Timeline()
        self.timeline.setMinimumHeight(132)
        self.timeline.waves.busy = self.wave_busy
        self.timeline.waves.message.connect(self.notice)
        self.wave_toggle = QCheckBox("波形")
        self.wave_toggle.setToolTip("元音声の波形を表示します。再生中は新しい区間の解析を休止します。")
        self.wave_size = QComboBox()
        self.wave_size.addItems(["高さ 小", "高さ 中", "高さ 大"])
        self.wave_size.setToolTip("音声レーンの高さ")
        self.wave_toggle.toggled.connect(self.wave_options)
        self.wave_size.currentIndexChanged.connect(self.wave_options)
        self.timeline.selected.connect(self.table.selectRow)
        self.timeline.moved.connect(self.move_clip)
        self.timeline.adjusting.connect(self.drag_preview)
        self.timeline.seek.connect(self.seek)
        self.group.toggled.connect(self.group_changed)
        self.time = QLabel()
        self.time.setObjectName("heading")
        info = line(bl, self.group, self.adjust_target, self.timing_info, self.time, self.wave_toggle, self.wave_size,
             button("−", lambda: self.timeline.zoom(.65)), button("＋", lambda: self.timeline.zoom(1.55)),
             button("全体", lambda: self.timeline.zoom(1, True)))
        for i in (-2, -3):
            info.itemAt(info.count()+i).widget().setFixedWidth(32)
        line(bl, self.kind, self.offset, self.minus, self.steps, self.plus, self.fine,
             self.back, self.forward, self.reset_button, self.restore_value)
        bl.addWidget(self.timeline)
        vertical.setSizes([490, 260])
        self.edit_panels = (self.toolbar, side, lower)
        self.splitters = {"vertical": vertical, "upper": upper, "side": side}
        prefs = QSettings()
        self.wave_size.setCurrentIndex(min(2, max(0, prefs.value("composer/waveSize", 1, type=int))))
        self.wave_toggle.setChecked(prefs.value("composer/waves", False, type=bool))
        self.wave_options()
        if prefs.contains("composer/geometry"):
            self.restoreGeometry(prefs.value("composer/geometry"))
        else:
            area = self.screen().availableGeometry()
            self.resize(min(self.width(), area.width()-40), min(self.height(), area.height()-70))
        for name, splitter in self.splitters.items():
            splitter.setChildrenCollapsible(False)
            if prefs.contains("composer/" + name):
                splitter.restoreState(prefs.value("composer/" + name))
        self.status = QLabel("動画・音声をここにドロップしてください。CH名と言語は表をダブルクリックして編集できます。")
        self.status.setTextFormat(Qt.TextFormat.PlainText)
        self.status.setWordWrap(True)
        self.status.setMaximumHeight(64)
        self.progress = QProgressBar()
        self.progress.setMaximumWidth(160)
        self.cancel_button = button("処理を中止", self.jobs.cancel.set)
        bar = line(outer, self.status, self.progress, self.cancel_button)
        bar.setContentsMargins(12, 0, 12, 6)
        bar.setStretch(0, 1)
        self.preview.message.connect(self.notice)
        self.jobs.progress.connect(self.progress.setValue)
        self.render(fit=True)
        self.controls()

    def wave_options(self, *_):
        enabled = self.wave_toggle.isChecked()
        self.wave_size.setEnabled(enabled)
        self.timeline.waveform_options(enabled, (70, 92, 138)[self.wave_size.currentIndex()])

    def wave_busy(self):
        p = self.preview
        return (self.writer is not None or self.jobs.busy or p.locked or p.desired is not None
                or (p.ready and not p.player.channels.backend.is_paused()))

    def clear_waves(self):
        self.wave_toggle.setChecked(False)
        self.timeline.waves.clear()

    def keyPressEvent(self, event):
        # Text edits handle their own undo before project shortcuts.
        action = self.shortcuts.get(QKeySequence(event.keyCombination()))
        if action and self.project_menu.isEnabled():
            action.trigger()
            event.accept()
            return
        super().keyPressEvent(event)

    def notice(self, text):
        self.status.setText(text)
        self.status.setToolTip(text)

    def error(self, exc):
        self.notice(str(exc))
        QMessageBox.warning(self, "メディアコンポーザー", str(exc))

    def controls(self):
        busy = self.jobs.busy or self.writer is not None
        editable = not busy and not self.preview.locked
        moving = self.preview.desired is not None
        self.project_menu.setEnabled(editable and not moving)
        for panel in self.edit_panels:
            panel.setEnabled(editable and (not moving or panel is self.edit_panels[-1]))
        self.preview.setEnabled(not busy)
        self.cancel_button.setVisible(busy and not self.writer)
        self.progress.setVisible(busy)

    def start(self, text, fn, callback):
        if self.jobs.busy:
            return
        self.notice(text)
        self.callback = callback
        self.progress.setRange(0, 100 if callback in (self.launch, self.export_done) else 0)
        self.progress.setValue(0)
        self.jobs.start(fn)
        self.controls()

    @Slot(object)
    def completed(self, result):
        self.jobs.busy = False
        if self.writer:
            self.writer.done(result)
            return
        self.controls()
        # A late click cannot undo an already published MKV.
        if isinstance(result, ExportResult):
            self.export_done(result)
        elif self.jobs.cancel.is_set() or isinstance(result, mux.Cancelled):
            if isinstance(result, mux.Preview):
                result.cleanup()
            self.notice("中止しました。")
        elif isinstance(result, Exception):
            if isinstance(result, mux.AnalysisError):
                self.analysis[result.source_id] = "詳細解析失敗"
                self.render()
            self.error(result)
        else:
            self.callback(result)

    @property
    def current(self):
        i = self.table.currentRow()
        return self.project.clips[i] if 0 <= i < len(self.project.clips) else None

    def save_metadata(self, *, chapters=False):
        from mediacraft.composer.writer import request
        request(self, chapters=chapters)

    def title(self):
        from mediacraft.composer.existing import chapters_dirty, output_reason, playback_hash

        p = self.project
        reason = output_reason(p)
        dirty = chapters_dirty(p)
        path = p.source(p.target.source_id).path if p.target else None
        self.target_label.setText(path.name if path else "複数素材の編集")
        self.target_label.setToolTip(str(path or ""))
        self.save_playback.setEnabled(not reason and not self.issues)
        self.save_markers.setEnabled(not reason and not self.issues and dirty)
        hint = "再生設定は再多重化不要"
        if not reason and playback_hash(p) != p.target.playback_hash:
            hint = "再生設定に未保存の変更あり（再多重化不要）"
        if reason:
            hint = reason + ("：MKV出力が必要" if p.target else "")
        if self.issues:
            hint = "素材と保存先を確認してください。"
        if dirty:
            hint += "　未保存のチャプターあり"
        self.save_hint.setText(hint)
        self.save_playback.setToolTip(hint)
        name = self.path.name if self.path else "新規プロジェクト"
        self.setWindowTitle(f"{name}{' *' if self.saved != self.project else ''}  —  MediaCraft コンポーザー")
        videos = sum(c.track.kind == "video" for c in self.project.active)
        self.summary.setText(f"映像 {videos}   音声 {len(self.project.active)-videos}   /   {clock(self.project.duration)}")
        self.undo_button.setEnabled(bool(self.undo))

    def render(self, key="", fit=False):
        self.title()
        self.timeline.set_project(self.project, fit, self.issues)
        with QSignalBlocker(self.table):
            self.table.setRowCount(0)
            self.table.setRowCount(len(self.project.clips))
            row = 0
            for i, c in enumerate(self.project.clips):
                if c.clip_id == key:
                    row = i
                s = self.project.source(c.source_id)
                issue = self.issues.get(s.source_id, "")
                role = "基準" if c.clip_id == self.project.main else "既定" if c.clip_id == self.project.default_audio else ""
                label = f"{self.project.sources.index(s)+1} · {s.path.name} / {c.track.index+1}"
                for j, text in enumerate(("", "映像" if c.track.kind == "video" else "音声",
                                          label, c.name, c.language, role, clock(c.offset), clock(c.end))):
                    cell = QTableWidgetItem(text)
                    if j not in (3, 4):
                        cell.setFlags(cell.flags() & ~Qt.ItemFlag.ItemIsEditable)
                    if j == 0:
                        cell.setCheckState(Qt.CheckState.Checked if c.enabled else Qt.CheckState.Unchecked)
                    if issue:
                        cell.setForeground(Qt.GlobalColor.red)
                    state = "詳細解析済み" if s.digest else "軽量解析済み（再生範囲は推定）"
                    if not s.digest:
                        state = self.analysis.get(s.source_id, state)
                    cell.setToolTip(issue or f"{s.path}\n{state}　{s.container}　{c.track.codec}   {s.warning}")
                    self.table.setItem(i, j, cell)
            if self.project.clips:
                self.table.setCurrentCell(row, 0)
        self.select()
        self.markers.clear()
        outside = set(self.project.outside)
        for item in self.project.chapters:
            self.markers.addItem(("範囲外 " if item in outside else "") + clock(item.start_ns) + "  " + item.title)
        self.position(self.timeline.cursor_ns / SECOND)
        if self.project.outside:
            self.notice("範囲外のチャプターを保持しています。時刻を編集するか、基準映像を変更してください。")

    def select(self, *_):
        self.timeline.highlight(self.table.currentRow())
        c = self.current
        p = self.project
        editing = p.editing_mkv
        allowed = bool(c and c.clip_id != p.main and not (self.group.isChecked() and p.main
                       and c.source_id == p.clip(p.main).source_id))
        for widget in (self.offset, self.fine, self.minus, self.plus, self.back, self.forward,
                       self.reset_button, self.restore_value):
            widget.setEnabled(allowed)
        self.restore_value.setVisible(editing)
        self.kind.setText("補正" if editing else "開始")
        self.reset_button.setText("補正をゼロに" if editing else "配置リセット")
        label = ""
        if c:
            label = f"{self.table.currentRow()+1} · {'映像' if c.track.kind == 'video' else '音声'}  {c.name}"
            if c.clip_id == p.main:
                label = "基準映像（固定）  " + label
            elif not allowed:
                label = "素材単位をオフにして調整  " + label
        self.adjust_target.setText(self.fontMetrics().elidedText(
            label, Qt.TextElideMode.ElideRight, max(110, self.adjust_target.width())))
        self.adjust_target.setToolTip(label)
        self.timing_info.setVisible(editing)
        if editing and c:
            self.timing_info.setText(f"MKV内 {clock(p.physical(c))}   →   補正後 {clock(c.offset)}")
            self.restore_value.setToolTip(f"保存値 {p.saved_correction(c)/MS:+.6f} ms")
        with QSignalBlocker(self.offset):
            self.offset.setValue(self.adjust_value(c)/MS if c else 0)

    def adjust_value(self, clip):
        return self.project.correction(clip) if self.project.editing_mkv else clip.offset

    def group_changed(self, checked):
        self.timeline.grouped = checked
        self.select()

    def change(self, updated, key="", fit=False, remember=True):
        if updated == self.project:
            return
        if updated.main != self.project.main or updated.default_audio != self.project.default_audio:
            fit = fit or updated.main != self.project.main
            if updated.preview and updated.default_audio != self.project.default_audio and remember:
                updated = replace(updated, preview=dict(updated.preview, audio=updated.default_audio))
        if updated.preview and remember:
            active = {c.clip_id for c in updated.active}
            preview = dict(updated.preview)
            if preview["large"] not in active:
                preview["large"] = updated.main
            if preview["audio"] not in active:
                preview["audio"] = updated.default_audio
            preview["insets"] = [i for i in preview["insets"] if i["clipId"] in active
                                 and i["clipId"] != preview["large"]]
            preview["mixer"] = {k: v for k, v in preview["mixer"].items() if k in active}
            updated = replace(updated, preview=preview)
        if not key and self.current:
            key = self.current.clip_id
        if remember:
            self.undo.append(self.project)
            self.undo = self.undo[-100:]
        self.project = updated
        if not self.preview.revise(updated):
            reopen = self.preview.ready and isinstance(self.preview.cache, Direct)
            self.preview.dispose()
            if reopen and updated.main and not self.issues:
                self.refresh()
            else:
                self.notice("「プレビュー更新」で同期を確認できます。")
        self.controls()
        self.render(key, fit)

    def attempt(self, fn):
        try:
            self.change(fn())
        except ValueError as exc:
            self.render(self.current.clip_id if self.current else "")
            self.notice(str(exc))

    def revert(self):
        if self.undo:
            self.change(self.undo.pop(), fit=True, remember=False)

    def edit(self, cell):
        i = cell.row()
        old = self.project.clips[i]
        new = replace(old, enabled=self.table.item(i, 0).checkState() == Qt.CheckState.Checked,
                      name=self.table.item(i, 3).text(), language=self.table.item(i, 4).text())
        clips = list(self.project.clips)
        clips[i] = new
        self.attempt(lambda: self.project.set_clips(clips))

    def reference(self):
        if self.current:
            shift = self.current.offset
            old = self.project.main
            self.attempt(lambda: self.project.rebase(self.current.clip_id))
            if old != self.project.main:
                ns = self.timeline.cursor_ns - shift
                self.position(ns / SECOND)
                if self.preview.locked:
                    self.preview.pending_seek = min(max(0, ns), max(0, self.project.duration - MS)) / SECOND

    def default_audio(self):
        c = self.current
        if c and c.track.kind == "audio" and c.enabled:
            self.change(replace(self.project, default_audio=c.clip_id))
        else:
            self.notice("採用する音声を選んでください。")

    def remove(self, whole):
        if self.current:
            self.attempt(lambda: self.project.remove(self.current, whole))

    def reorder(self, direction, whole=False):
        c = self.current
        if not c:
            return
        p = self.project
        rows = list(p.sources if whole else p.clips)
        i = rows.index(p.source(c.source_id) if whole else c)
        if 0 <= i + direction < len(rows):
            rows.insert(i + direction, rows.pop(i))
            if whole:
                clips = tuple(c for s in rows for c in p.clips if s.source_id == c.source_id)
                self.change(replace(p, sources=tuple(rows), clips=clips))
            else:
                self.change(replace(p, clips=tuple(rows)))

    def drag_preview(self, key, ns):
        try:
            p = self.project.move(key, ns, self.group.isChecked()) if key else self.project
            self.preview.revise(p, dragging=bool(key))
        except ValueError:
            pass

    def move_clip(self, key, ns):
        self.attempt(lambda: self.project.move(key, ns, self.group.isChecked()))
        if self.preview.desired:
            self.preview.revise(self.project)

    def adjust(self, *_):
        c = self.current
        if c:
            delta = round(self.offset.value() * MS) - self.adjust_value(c)
            if delta:
                self.move_clip(c.clip_id, c.offset + delta)

    def nudge(self, direction):
        if c := self.current:
            step = 10**self.steps.currentIndex()
            self.move_clip(c.clip_id, c.offset + direction * step * MS)

    def fine_start(self):
        self.drag_base = self.project
        self.drag_clip = self.current
        self.drag_group = self.group.isChecked()

    def fine_move(self, value):
        if self.fine.isSliderDown():
            c = self.drag_clip
            updated = self.drag_base.move(c.clip_id, c.offset + value * MS, self.drag_group)
            self.change(updated, c.clip_id, remember=False)
        elif c := self.current:
            self.move_clip(c.clip_id, c.offset + value * MS)
            self.center_slider()

    def center_slider(self):
        with QSignalBlocker(self.fine):
            self.fine.setValue(0)

    def fine_end(self):
        self.center_slider()
        if self.project != self.drag_base:
            self.undo = [*self.undo[-99:], self.drag_base]
            self.title()

    def restore_offset(self):
        if c := self.current:
            self.move_clip(c.clip_id, self.project.physical(c) + self.project.saved_correction(c))

    def step(self, count):
        p, c = self.project, self.current
        if not c or not p.main or not (fps := p.clip(p.main).track.fps):
            self.notice("基準映像のフレームレートが不明です。")
            return
        group = self.group.isChecked()
        key = p.main, c.clip_id, fps, group
        series = self.frame_series
        start, n = (series[2], series[3]) if series and series[:2] == (key, c.offset) else (c.offset, 0)
        n += count
        end = start + round(n * SECOND / fps)
        self.frame_series = key, end, start, n
        self.move_clip(c.clip_id, end)

    def reset(self):
        if self.current:
            self.attempt(lambda: self.project.reset_offset(self.current.clip_id, self.group.isChecked()))

    def position(self, seconds):
        ns = round(seconds * SECOND)
        self.timeline.set_cursor(ns)
        self.time.setText(clock(ns))

    def seek(self, ns):
        self.position(ns / SECOND)
        if 0 <= ns < self.project.duration:
            self.preview.seek(ns / SECOND)

    def import_chapters(self):
        if not self.project.main:
            return
        ref = self.project.clip(self.project.main)
        s = self.project.source(ref.source_id)
        if not s.chapters:
            self.notice(s.warning or "取り込めるチャプターがありません。")
            return
        if self.project.chapters and QMessageBox.question(self, "チャプター", "現在の一覧を基準素材のチャプターに置き換えますか？") != QMessageBox.StandardButton.Yes:
            return
        self.change(self.project.import_chapters())

    def add_marker(self):
        self.attempt(lambda: self.project.edit_chapter(self.timeline.cursor_ns))

    def edit_marker(self):
        i = self.markers.currentRow()
        if i >= 0:
            chapter = self.project.chapters[i]
            dialog = ChapterDialog(chapter, self)
            if chapter.start_ns < 0:
                dialog.time.setText("00:00:00.000")
            if dialog.exec():
                self.attempt(lambda: self.project.edit_chapter(dialog.start_ns(), i, dialog.name.text()))

    def remove_marker(self):
        i = self.markers.currentRow()
        if i >= 0:
            items = self.project.chapters
            self.change(replace(self.project, chapters=items[:i]+items[i+1:]))

    def dragEnterEvent(self, event):
        if not self.writer and not self.jobs.busy and not self.preview.locked and any(u.isLocalFile() for u in event.mimeData().urls()):
            event.acceptProposedAction()

    def dropEvent(self, event):
        paths = [u.toLocalFile() for u in event.mimeData().urls() if u.isLocalFile()]
        if paths and not self.writer and not self.jobs.busy and not self.preview.locked and self.preview.desired is None:
            event.acceptProposedAction()
            if len(paths) == 1 and Path(paths[0]).suffix.lower() == ".mcproj":
                self.read(Path(paths[0]))
            else:
                self.add(paths)

    def browse(self, *, detailed=False):
        paths, _ = QFileDialog.getOpenFileNames(self, "素材を追加", "", MainWindow.MEDIA_FILTER)
        if paths:
            self.add(paths, detailed=detailed)

    def add(self, paths, *, detailed=False):
        directory = self.directory
        def inspect(cancel):
            results = []
            for path in paths:
                results.append(mux.inspect(path, directory, cancel, light=not detailed))
            return results
        def accept(sources):
            p = self.project
            for source in sources:
                p = p.add(source)
            self.change(p, p.clips[-1].clip_id, True)
            warnings = [s.warning for s in sources if s.warning]
            if warnings:
                self.notice("  ".join(warnings))
        self.start("素材を詳細解析中…" if detailed else "素材のトラックを確認中…", inspect, accept)

    def relink(self):
        if self.current:
            path, _ = QFileDialog.getOpenFileName(self, "同じ内容の素材を指定")
            if path:
                self.link(path)

    def link(self, path):
        old = self.project.source(self.current.source_id)
        directory = self.directory
        def accept(new):
            self.issues.pop(old.source_id, None)
            self.analysis.pop(old.source_id, None)
            self.change(replace(self.project, sources=tuple(new if s == old else s for s in self.project.sources)))
            self.render()
        self.start("再リンク先の内容を照合中…",
                   lambda cancel: old.relink(mux.inspect(path, directory, cancel, light=not old.digest)), accept)

    def commit_input(self):
        # A shortcut can arrive before the active delegate commits its text.
        if self.table.state() == QAbstractItemView.State.EditingState:
            self.table.setFocus()
        if self.offset.hasFocus():
            self.offset.interpretText()
            self.adjust()

    def confirm(self):
        self.commit_input()
        if self.project == self.saved:
            return True
        b = QMessageBox.StandardButton
        prompt = "変更をプロジェクトに保存しますか？ MKVは変更しません。"
        answer = QMessageBox.question(self, "未保存のプロジェクト", prompt,
                                      b.Save | b.Discard | b.Cancel, b.Cancel)
        return answer == b.Discard or (answer == b.Save and self.save())

    def replace_project(self, data, path, issues):
        self.preview.dispose(clear=True)
        self.project = self.saved = data
        self.frame_series = None
        if data.editing_mkv:
            self.group.setChecked(False)
        self.path = path
        self.issues = issues
        self.analysis.clear()
        self.undo.clear()
        self.notice("赤い行の素材を再リンクしてください。" if issues else "「プレビュー更新」で同期を確認できます。")
        self.position(0)
        self.render(fit=True)
        self.controls()

    def new(self):
        if self.confirm():
            self.replace_project(Project(), None, {})

    def edit_mkv(self, path=None):
        from mediacraft.composer.existing import open_mkv

        if self.writer or self.jobs.busy or self.preview.locked or self.preview.desired:
            self.notice("処理の完了後にMKVを開いてください。")
            return
        if not path:
            path, _ = QFileDialog.getOpenFileName(self, "MKVを再編集", "", "Matroska (*.mkv)")
        if not path or not self.confirm():
            return
        def ready(data):
            self.replace_project(data, None, {})
            self.refresh()
        self.start("MKVのトラックと再生設定を読み込み中…",
                   lambda cancel: open_mkv(path, self.directory, cancel), ready)

    def open_project(self):
        path, _ = QFileDialog.getOpenFileName(self, "プロジェクトを開く", "", "MediaCraft (*.mcproj)")
        if path:
            self.read(Path(path))

    def read(self, path):
        if not self.confirm():
            return
        directory = self.directory
        def load(cancel):
            data = project.load(path)
            issues = {}
            for s in data.sources:
                try:
                    mux.confirm_source(s, directory, cancel)
                except (OSError, ValueError) as exc:
                    issues[s.source_id] = str(exc)
            return data, path, issues
        self.start("素材を照合中…", load, lambda result: self.replace_project(*result))

    def save_as(self):
        path, _ = QFileDialog.getSaveFileName(self, "プロジェクトを保存", str(self.path or ""), "MediaCraft (*.mcproj)")
        if not path:
            return False
        if not Path(path).suffix:
            path += ".mcproj"
        return self.write(Path(path))

    def save(self):
        return self.write(self.path) if self.path else self.save_as()

    def write(self, path):
        self.commit_input()
        try:
            project.save(self.project, path)
        except (OSError, ValueError) as exc:
            self.error(exc)
            return False
        self.path = path
        self.saved = self.project
        self.title()
        self.notice(f"プロジェクトを保存しました。MKVは変更していません。{path}")
        return True

    def accept_details(self, exact):
        changes = []
        for before, after in zip(self.project.active, exact.active):
            a, b = before.track, after.track
            if (a.start, a.end) != (b.start, b.end):
                changes.append(f"{before.name}  {clock(a.start)}～{clock(a.end)} → {clock(b.start)}～{clock(b.end)}")
        if changes:
            answer = QMessageBox.question(self, "再生範囲の確認",
                "推定範囲と実測範囲に差があります。各CHの配置時刻は維持します。"
                "実測値を採用して出力設定に進みますか？\n" + "\n".join(changes),
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.Cancel,
                QMessageBox.StandardButton.Cancel)
            if answer != QMessageBox.StandardButton.Yes:
                self.notice("出力を中止しました。")
                return
        self.analysis.clear()
        self.preview.dispose(clear=True)
        self.project = exact
        self.render()
        self.export()

    def export(self):
        if self.jobs.busy or self.preview.locked or self.preview.desired:
            return
        self.commit_input()
        if self.preview.desired:
            self.notice("位置の調整後に出力してください。")
            return
        p = self.project
        try:
            mux.validate(p)
            if any(not p.source(c.source_id).digest for c in p.active):
                directory = self.directory
                self.start("出力前の詳細解析中…", lambda cancel: mux.detailed_project(p, directory, cancel),
                           self.accept_details)
                return
            suggested = self.path.with_suffix(".mkv") if self.path else Path("出力.mkv")
            name, _ = QFileDialog.getSaveFileName(
                self, "MKV出力", str(suggested), "Matroska (*.mkv)",
                options=QFileDialog.Option.DontConfirmOverwrite)
            if not name:
                return
            path = Path(name)
            target = Destination.inspect(p, path if path.suffix else path.with_suffix(".mkv"))
            if self.preview.cache and target.path.is_relative_to(self.preview.cache.folder):
                raise ValueError("プレビュー用の一時フォルダーには保存できません。")
        except (ValueError, OSError) as exc:
            self.error(exc)
            return
        videos = [c for c in p.active if c.track.kind == "video"]
        sounds = [c for c in p.active if c.track.kind == "audio"]
        def label(clips, key):
            if not key:
                return "なし"
            clip = p.clip(key)
            return f"CH {clips.index(clip)+1}　{clip.name}"
        end = max(c.end for c in p.active)
        summary = (f"{target.path}\n\n映像 {len(videos)} CH　音声 {len(sounds)} CH\n"
                   f"基準映像　{label(videos, p.main)}\n既定音声　{label(sounds, p.default_audio)}\n"
                   f"基準映像の長さ　{clock(p.duration)}\n"
                   f"全CHの範囲（基準映像から）　{clock(-p.shift)} ～ {clock(end)}\n"
                   f"MKV全体の長さ　{clock(end+p.shift)}\n\n"
                   "採用した全CHを個別に保存し、PiPと音声ミキサーを含む再生構成を添付します。")
        confirm = QMessageBox(self)
        confirm.setWindowTitle("MKV出力の確認")
        confirm.setTextFormat(Qt.TextFormat.PlainText)
        confirm.setText(summary)
        if target.previous:
            confirm.setIcon(QMessageBox.Icon.Warning)
            confirm.setInformativeText("同名のファイルがあります。検証後に上書きしますか？")
        accept = confirm.addButton("上書きして出力" if target.previous else "出力",
                                   QMessageBox.ButtonRole.AcceptRole)
        confirm.setDefaultButton(confirm.addButton(QMessageBox.StandardButton.Cancel))
        confirm.exec()
        if confirm.clickedButton() != accept:
            return
        directory = self.directory
        self.start("MKV出力中…　素材の照合 → 多重化 → 出力の検証",
                   lambda cancel: mux.generate(p, directory, cancel, self.jobs.progress.emit,
                                               destination=target, overwrite=bool(target.previous)),
                   self.export_done)

    def export_done(self, result):
        self.notice(f"MKV出力が完了しました。{result.path}")
        box = QMessageBox(self)
        box.setWindowTitle("MKV出力完了")
        box.setTextFormat(Qt.TextFormat.PlainText)
        box.setText(f"{result.path}\n\n{len(result.mapping)} CH　{result.size:,} バイト　検証済み")
        folder = box.addButton("出力フォルダーを開く", QMessageBox.ButtonRole.ActionRole)
        play = box.addButton("通常プレイヤーで開く", QMessageBox.ButtonRole.ActionRole)
        box.addButton(QMessageBox.StandardButton.Close)
        box.exec()
        if box.clickedButton() == folder:
            if not QDesktopServices.openUrl(QUrl.fromLocalFile(str(result.path.parent))):
                self.notice("出力フォルダーを開けませんでした。")
        elif box.clickedButton() == play:
            self.open_output.emit(str(result.path))

    def refresh(self):
        if self.jobs.busy:
            return
        p = self.project
        if not p.main:
            self.notice("基準映像を指定してください。")
            return
        if self.preview.ready:
            try:
                for s in p.sources:
                    s.check()
            except ValueError as exc:
                self.preview.dispose()
                self.error(exc)
                return
            self.launch(self.preview.cache)
            return
        if self.issues:
            self.notice("変更された素材を再リンクしてください。")
            return
        try:
            for source in p.sources:
                source.check()
            self.launch(Direct(p))
        except (OSError, ValueError) as exc:
            self.error(exc)

    def launch(self, cache):
        ns = min(max(0, self.timeline.cursor_ns), max(0, self.project.duration - MS))
        self.notice("プレビュー更新済み" if self.preview.ready else "同期プレビューを読み込んでいます…")
        try:
            self.preview.open(self.project, cache, ns / SECOND)
        except (ValueError, RuntimeError) as exc:
            self.preview.fail(str(exc))

    def settings(self, state):
        self.project = replace(self.project, preview=state)
        self.title()

    def closeEvent(self, event):
        if self.writer:
            self.notice("保存と再生復元の完了後に閉じてください。")
            event.ignore()
            return
        if self.jobs.busy:
            self.jobs.cancel.set()
            self.notice("中止処理の完了後に閉じてください。")
            event.ignore()
            return
        if (self.preview.adjusting or self.preview.decoding or
                self.preview.locked and self.preview.player and self.preview.player.channels.busy):
            self.notice("再生構成の変更後に閉じてください。")
            event.ignore()
            return
        if self.preview.ready and self.preview.locked:
            self.notice("設定の反映後に閉じてください。")
            event.ignore()
            return
        if not self.confirm() or not self.preview.shutdown():
            event.ignore()
            return
        prefs = QSettings()
        self.timeline.waves.shutdown()
        prefs.setValue("composer/waves", self.wave_toggle.isChecked())
        prefs.setValue("composer/waveSize", self.wave_size.currentIndex())
        prefs.setValue("composer/geometry", self.saveGeometry())
        for name, splitter in self.splitters.items():
            prefs.setValue("composer/" + name, splitter.saveState())
        event.accept()
