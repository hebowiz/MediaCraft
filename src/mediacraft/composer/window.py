"""Project editor. Media probing and preview muxing run outside the GUI thread."""
from dataclasses import replace
from pathlib import Path

from PySide6.QtCore import Qt, QSignalBlocker, Slot
from PySide6.QtGui import QKeySequence
from PySide6.QtWidgets import (
    QAbstractItemView, QCheckBox, QDoubleSpinBox, QFileDialog, QHBoxLayout, QHeaderView,
    QLabel, QListWidget, QMainWindow, QMessageBox, QProgressBar, QPushButton, QSplitter,
    QTableWidget, QTableWidgetItem, QVBoxLayout, QWidget,
)

from mediacraft.chapters.model import SECOND, MS
from mediacraft.composer import mux, project
from mediacraft.composer.model import Project
from mediacraft.composer.session import Jobs, Session
from mediacraft.composer.timeline import Timeline, clock
from mediacraft.ui.chapter_panel import ChapterDialog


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
    def __init__(self, player):
        super().__init__(player, Qt.WindowType.Window)
        self.player = player
        self.project = self.saved = Project()
        self.path = None
        self.undo = []
        self.issues = {}
        self.setAcceptDrops(True)
        self.resize(1210, 780)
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
        self.session = Session(self)
        self.session.settings.connect(self.settings)
        self.session.position.connect(self.position)
        self.session.ended.connect(self.controls)
        self.editor, layout = panel()
        layout.setContentsMargins(12, 8, 12, 6)
        main, outer = panel()
        self.setCentralWidget(main)
        outer.addWidget(self.editor, 1)
        menu = self.menuBar().addMenu("プロジェクト")
        self.shortcuts = {}
        for name, key, fn in (("新規", "Ctrl+N", self.new), ("開く…", "Ctrl+O", self.open_project),
                              ("保存", "Ctrl+S", self.save), ("名前を付けて保存…", "Ctrl+Shift+S", self.save_as),
                              ("元に戻す", "Ctrl+Z", self.revert), ("閉じる", "Ctrl+W", self.close)):
            action = menu.addAction(name + "\t" + key)
            self.shortcuts[QKeySequence(key)] = action
            action.triggered.connect(fn)
        self.summary = QLabel()
        self.summary.setObjectName("heading")
        self.refresh_button = button("プレビュー更新", self.refresh)
        self.refresh_button.setObjectName("primary")
        self.undo_button = button("元に戻す", self.revert)
        line(layout, button("＋ 素材を追加", self.browse), button("再リンク…", self.relink),
             button("素材を削除", lambda: self.remove(True)), button("保存", self.save),
             self.undo_button, None, self.summary, self.refresh_button)
        vertical = QSplitter(Qt.Orientation.Vertical)
        layout.addWidget(vertical, 1)
        upper = QSplitter()
        vertical.addWidget(upper)
        left, tl = panel()
        upper.addWidget(left)
        self.table = QTableWidget(0, 8)
        self.table.setHorizontalHeaderLabels(["採用", "種別", "素材 / トラック", "CH名", "言語", "役割", "開始", "終了"])
        self.table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.table.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.table.setEditTriggers(QAbstractItemView.EditTrigger.DoubleClicked |
                                   QAbstractItemView.EditTrigger.EditKeyPressed)
        self.table.verticalHeader().setDefaultSectionSize(30)
        self.table.setShowGrid(False)
        for i, width in enumerate((49, 55, 165, 125, 63, 66, 103, 103)):
            self.table.setColumnWidth(i, width)
        self.table.horizontalHeader().setSectionResizeMode(3, QHeaderView.ResizeMode.Stretch)
        self.table.horizontalHeader().setMinimumSectionSize(43)
        tl.addWidget(self.table)
        self.table.itemChanged.connect(self.edit)
        self.table.currentCellChanged.connect(self.select)
        line(tl, button("基準映像にする", self.reference), button("既定音声にする", self.default_audio),
             None, button("素材 ↑", lambda: self.reorder(-1, True)), button("素材 ↓", lambda: self.reorder(1, True)),
             button("CH ↑", lambda: self.reorder(-1)), button("CH ↓", lambda: self.reorder(1)),
             button("CH削除", lambda: self.remove(False)))
        right, rl = panel()
        upper.addWidget(right)
        line(rl, QLabel("チャプター"), None, button("基準から取り込む", self.import_chapters))
        self.markers = QListWidget()
        self.markers.itemClicked.connect(lambda _: self.seek(self.project.chapters[self.markers.currentRow()].start_ns))
        self.markers.itemDoubleClicked.connect(lambda _: self.edit_marker())
        rl.addWidget(self.markers)
        line(rl, button("＋ 追加", self.add_marker), button("編集", self.edit_marker), button("削除", self.remove_marker))
        upper.setSizes([900, 250])
        lower, bl = panel()
        vertical.addWidget(lower)
        self.group = QCheckBox("素材単位")
        self.group.setChecked(True)
        self.offset = QDoubleSpinBox()
        self.offset.setDecimals(3)
        self.offset.setRange(-4e12, 4e12)
        self.offset.setSuffix(" ms")
        self.offset.setKeyboardTracking(False)
        self.offset.setMinimumWidth(135)
        self.offset.editingFinished.connect(self.adjust)
        self.timeline = Timeline()
        self.timeline.selected.connect(self.table.selectRow)
        self.timeline.moved.connect(self.move_clip)
        self.timeline.seek.connect(self.seek)
        self.group.toggled.connect(self.group_changed)
        self.time = QLabel()
        self.time.setObjectName("heading")
        line(bl, self.group, QLabel("開始"), self.offset,
             button("−1F（推定）", lambda: self.step(-1)), button("＋1F（推定）", lambda: self.step(1)),
             button("リセット", self.reset), None, self.time,
             button("−", lambda: self.timeline.zoom(.65)), button("＋", lambda: self.timeline.zoom(1.55)),
             button("全体", lambda: self.timeline.zoom(1, True)))
        bl.addWidget(self.timeline)
        vertical.setSizes([340, 300])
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
        self.session.message.connect(self.notice)
        self.jobs.progress.connect(self.progress.setValue)
        self.render(fit=True)
        self.controls()

    def keyPressEvent(self, event):
        # Text editors handle their own keys first. Player-wide shortcuts are
        # suppressed for this window in MainWindow.eventFilter.
        action = self.shortcuts.get(QKeySequence(event.keyCombination()))
        if action and not self.jobs.busy:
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
        busy = self.jobs.busy
        self.menuBar().setEnabled(not busy)
        self.editor.setEnabled(not busy)
        self.cancel_button.setVisible(busy)
        self.progress.setVisible(busy)
        self.refresh_button.setEnabled(not (self.session.running and self.session.stale))

    def start(self, text, fn, callback):
        if self.jobs.busy:
            return
        self.notice(text)
        self.callback = callback
        self.progress.setRange(0, 100 if callback == self.launch else 0)
        self.progress.setValue(0)
        self.jobs.start(fn)
        self.controls()

    @Slot(object)
    def completed(self, result):
        self.jobs.busy = False
        self.controls()
        if self.jobs.cancel.is_set() or isinstance(result, mux.Cancelled):
            if isinstance(result, mux.Preview):
                result.cleanup()
            self.notice("中止しました。")
        elif isinstance(result, Exception):
            self.error(result)
        else:
            self.callback(result)

    @property
    def current(self):
        i = self.table.currentRow()
        return self.project.clips[i] if 0 <= i < len(self.project.clips) else None

    def title(self):
        name = self.path.name if self.path else "新規プロジェクト"
        self.setWindowTitle(f"{name}{' *' if self.saved != self.project else ''}  —  MediaCraft コンポーザー")
        videos = sum(c.track.kind == "video" for c in self.project.active)
        self.summary.setText(f"映像 {videos}   音声 {len(self.project.active)-videos}   /   {clock(self.project.duration)}")
        self.undo_button.setEnabled(bool(self.undo))

    def render(self, key="", fit=False):
        self.title()
        self.timeline.set_project(self.project, fit)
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
                    cell.setToolTip(issue or f"{s.path}\n{c.track.codec}   {s.warning}")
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
        self.offset.setEnabled(bool(c and c.clip_id != self.project.main))
        self.offset.setValue(c.offset / MS if c else 0)

    def group_changed(self, checked):
        self.timeline.grouped = checked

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
        self.session.dispose()
        self.controls()
        self.notice("未反映の変更があります。「プレビュー更新」で同期を確認してください。")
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
                self.position((self.timeline.cursor_ns - shift) / SECOND)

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

    def move_clip(self, key, ns):
        self.attempt(lambda: self.project.move(key, ns, self.group.isChecked()))

    def adjust(self):
        c = self.current
        if c and self.offset.value() != round(c.offset / MS, 3):
            self.move_clip(c.clip_id, round(self.offset.value() * MS))

    def step(self, count):
        if self.current:
            self.attempt(lambda: self.project.step(self.current.clip_id, count, self.group.isChecked()))

    def reset(self):
        if self.current:
            self.attempt(lambda: self.project.reset_offset(self.current.clip_id, self.group.isChecked()))

    def position(self, seconds):
        ns = round(seconds * SECOND)
        self.timeline.set_cursor(ns)
        self.time.setText(clock(ns))

    def seek(self, ns):
        self.position(ns / SECOND)
        if self.session.running and not self.session.stale and 0 <= ns < self.project.duration:
            self.session.send(seek=ns / SECOND)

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
        if not self.jobs.busy and any(u.isLocalFile() for u in event.mimeData().urls()):
            event.acceptProposedAction()

    def dropEvent(self, event):
        paths = [u.toLocalFile() for u in event.mimeData().urls() if u.isLocalFile()]
        if paths and not self.jobs.busy:
            event.acceptProposedAction()
            if len(paths) == 1 and Path(paths[0]).suffix.lower() == ".mcproj":
                self.read(Path(paths[0]))
            else:
                self.add(paths)

    def browse(self):
        paths, _ = QFileDialog.getOpenFileNames(self, "素材を追加", "", self.player.MEDIA_FILTER)
        if paths:
            self.add(paths)

    def add(self, paths):
        directory = self.player._settings.mkvtoolnix_directory()
        def inspect(cancel):
            results = []
            for path in paths:
                results.append(mux.inspect(path, directory, cancel))
            return results
        def accept(sources):
            p = self.project
            for source in sources:
                p = p.add(source)
            self.change(p, p.clips[-1].clip_id, True)
            warnings = [s.warning for s in sources if s.warning]
            if warnings:
                self.notice("  ".join(warnings))
        self.start("素材のPTSとトラックを確認中…", inspect, accept)

    def relink(self):
        if self.current:
            path, _ = QFileDialog.getOpenFileName(self, "同じ内容の素材を指定")
            if path:
                self.link(path)

    def link(self, path):
        old = self.project.source(self.current.source_id)
        directory = self.player._settings.mkvtoolnix_directory()
        def accept(new):
            self.issues.pop(old.source_id, None)
            self.change(replace(self.project, sources=tuple(new if s == old else s for s in self.project.sources)))
            self.render()
        self.start("再リンク先の内容を照合中…",
                   lambda cancel: old.relink(mux.inspect(path, directory, cancel)), accept)

    def confirm(self):
        if self.project == self.saved:
            return True
        b = QMessageBox.StandardButton
        answer = QMessageBox.question(self, "未保存のプロジェクト", "変更を保存しますか？",
                                      b.Save | b.Discard | b.Cancel, b.Cancel)
        return answer == b.Discard or (answer == b.Save and self.save())

    def replace_project(self, data, path, issues):
        self.session.dispose()
        self.project = self.saved = data
        self.path = path
        self.issues = issues
        self.undo.clear()
        self.notice("赤い行の素材を再リンクしてください。" if issues else "「プレビュー更新」で同期を確認できます。")
        self.position(0)
        self.render(fit=True)
        self.controls()

    def new(self):
        if self.confirm():
            self.replace_project(Project(), None, {})

    def open_project(self):
        path, _ = QFileDialog.getOpenFileName(self, "プロジェクトを開く", "", "MediaCraft (*.mcproj)")
        if path:
            self.read(Path(path))

    def read(self, path):
        if not self.confirm():
            return
        def load(cancel):
            data = project.load(path)
            issues = {}
            for s in data.sources:
                try:
                    s.check()
                    if mux.digest(s.path, cancel) != s.digest:
                        raise ValueError("素材の内容が変わりました。")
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
        try:
            project.save(self.project, path)
        except (OSError, ValueError) as exc:
            self.error(exc)
            return False
        self.path = path
        self.saved = self.project
        self.title()
        self.notice(f"保存しました。{path}")
        return True

    def refresh(self):
        if self.jobs.busy:
            return
        p = self.project
        directory = self.player._settings.mkvtoolnix_directory()
        if not p.main:
            self.notice("基準映像を指定してください。")
            return
        if self.session.cache:
            try:
                for s in p.sources:
                    s.check()
            except ValueError as exc:
                self.session.dispose()
                self.error(exc)
                return
            self.launch(self.session.cache)
            return
        self.start("一時MKVを作成・検証中…", lambda cancel: mux.generate(
            p, directory, cancel, self.jobs.progress.emit), self.launch)

    def launch(self, cache):
        self.session.cache = cache
        ns = min(max(0, self.timeline.cursor_ns), max(0, self.project.duration - MS))
        self.notice("同じ編集内容のプレビューを再表示しました。" if self.session.running
                    else "同期プレビューを開いています…")
        self.session.open(self.project, ns / SECOND)

    def settings(self, state):
        if not self.session.ready and not self.project.preview:
            return
        self.project = replace(self.project, preview=state)
        self.title()

    def closeEvent(self, event):
        if self.jobs.busy:
            self.jobs.cancel.set()
            self.notice("中止処理の完了後に閉じてください。")
            event.ignore()
            return
        if not self.confirm():
            event.ignore()
            return
        self.session.dispose()
        if self.session.running and not self.session.child.waitForFinished(4000):
            self.notice("プレビューの終了を待っています。プレビューを閉じてから再度お試しください。")
            event.ignore()
            return
        self.player.composer = None
        self.deleteLater()
        event.accept()
