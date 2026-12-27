from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import (
    QDialog, QDialogButtonBox, QFormLayout, QGridLayout, QLabel, QLineEdit,
    QListWidget, QListWidgetItem, QPushButton, QVBoxLayout, QWidget,
)

from mediacraft.chapters.model import Chapter, parse_time, timestamp


class ChapterDialog(QDialog):
    def __init__(self, chapter: Chapter, parent):
        super().__init__(parent)
        self.setWindowTitle("チャプターを編集")
        self.resize(390, 140)
        self.name = QLineEdit(chapter.title)
        self.time = QLineEdit(timestamp(chapter.start_ns))
        self.original = chapter
        layout = QFormLayout(self)
        layout.addRow("名前", self.name)
        layout.addRow("開始時刻", self.time)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel)
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout.addRow(buttons)
        self.name.selectAll()

    def start_ns(self):
        if self.time.text() == timestamp(self.original.start_ns):
            return self.original.start_ns
        return parse_time(self.time.text())


class ChapterPanel(QWidget):
    jump = Signal(int)

    def __init__(self):
        super().__init__()
        self.listing = QListWidget()
        self.listing.setUniformItemSizes(True)
        self.listing.setStyleSheet("""
            QListWidget::item { padding: 6px 2px; }
            QListWidget::item:selected { background: #354869; color: white; }
        """)
        self.listing.itemDoubleClicked.connect(lambda item: self.jump.emit(self.listing.row(item)))
        self.status = QLabel()
        self.status.setTextFormat(Qt.TextFormat.PlainText)
        self.status.setWordWrap(True)
        self.status.setStyleSheet("color: #bbc4d4")
        layout = QVBoxLayout(self)
        layout.setContentsMargins(6, 6, 6, 6)
        layout.addWidget(self.listing, 1)
        layout.addWidget(self.status)
        grid = QGridLayout()
        grid.setSpacing(4)
        self.add = QPushButton("現在位置に追加")
        self.edit = QPushButton("編集")
        self.retime = QPushButton("現在位置に変更")
        self.remove = QPushButton("削除")
        self.clear = QPushButton("全削除")
        self.repeat = QPushButton("区間をA-Bに")
        self.repeat.setToolTip("選択位置から次のチャプターまたは末尾まで繰り返す")
        grid.addWidget(self.repeat, 2, 1)
        self.discard = QPushButton("変更を破棄")
        self.save = QPushButton("MKVに保存")
        for i, button in enumerate((self.add, self.edit, self.retime, self.remove, self.clear)):
            grid.addWidget(button, i // 2, i % 2)
        grid.addWidget(self.discard, 3, 0)
        grid.addWidget(self.save, 3, 1)
        layout.addLayout(grid)
        self.listing.currentRowChanged.connect(self._selection_changed)
        self._editable = False
        self.save.setEnabled(False)
        self._current = -1

    def display(self, items: tuple[Chapter, ...], message: str):
        self._current = -1
        self.listing.clear()
        for i, chapter in enumerate(items, 1):
            row = QListWidgetItem(f"    {i:02}   {chapter.label()}")
            row.setToolTip(chapter.label())
            self.listing.addItem(row)
        self.status.setText(message)
        self.status.setVisible(bool(message))

    def set_actions(self, editable: bool, dirty: bool):
        self._editable = editable
        self.add.setEnabled(editable)
        self.clear.setEnabled(editable and self.listing.count() > 0)
        self.discard.setEnabled(dirty)
        self._selection_changed(self.listing.currentRow())

    def _selection_changed(self, row: int):
        for button in (self.edit, self.retime, self.remove, self.repeat):
            button.setEnabled(self._editable and row >= 0)

    def highlight(self, index: int):
        if self._current == index:
            return
        for i in (self._current, index):
            if 0 <= i < self.listing.count():
                row = self.listing.item(i)
                row.setText(("▶  " if i == index else "    ") + row.text().lstrip("▶ "))
                font = row.font()
                font.setBold(i == index)
                row.setFont(font)
        self._current = index
