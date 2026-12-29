from pathlib import Path
from threading import Event
from mediacraft import telemetry

from PySide6.QtCore import QObject, QThreadPool, Signal, Slot, Qt
from PySide6.QtWidgets import QDialog, QMessageBox

from mediacraft.chapters import service
from mediacraft.chapters.model import MS, SECOND, Chapter, ChapterModel
from mediacraft.player.player_backend import BackendError
from mediacraft.ui.chapter_panel import ChapterDialog


class ChapterController(QObject):
    completed = Signal(int, object, object)

    def __init__(self, window):
        super().__init__(window)
        self.window = window
        self.panel = window.chapter_panel
        self.player = window._controller
        self.backend = self.player.backend
        self.slider = window.control_bar.seek_slider
        self.generation = 0
        self.session = None
        self.prompting = False
        self.panel.save.clicked.connect(lambda: self.save())
        self.pool = QThreadPool(self)
        self.scan = Event()
        self.pool.setMaxThreadCount(2)
        self.completed.connect(self._complete, Qt.ConnectionType.QueuedConnection)
        self.panel.add.clicked.connect(self.add)
        self.panel.retime.clicked.connect(self.move)
        self.panel.edit.clicked.connect(self.edit)
        self.panel.repeat.clicked.connect(self.repeat)
        self.panel.remove.clicked.connect(self.remove)
        self.panel.clear.clicked.connect(self.clear)
        self.panel.discard.clicked.connect(self.discard)
        self.player.file_changed.connect(self.reset)
        self.player.position_changed.connect(self.update_position)
        self.reset()

    def reset(self, path: str = ""):
        self.scan.set()
        self.scan = Event()
        self.pool.clear()
        self.generation += 1
        self.unknown = False
        self.snapshot = None
        self.path = Path(path) if path else None
        self.pending = bool(path)
        self.model = ChapterModel()
        self.render("読み込み中…" if path else "ファイルを開いてください。")

    def worker(self, operation, callback):
        generation = self.generation

        def run():
            try:
                result = operation()
            except Exception as exc:
                result = exc
            self.completed.emit(generation, callback, result)

        self.pool.start(run)

    @Slot(int, object, object)
    def _complete(self, generation, callback, result):
        if generation == self.generation:
            callback(result)

    def render(self, message: str = "", row: int = -1):
        if not message and self.snapshot and self.snapshot.outside:
            message = f"基準映像の範囲外の{len(self.snapshot.outside)}件は保存時も保持します。"
        self.panel.display(self.model.items, message or ("" if self.model.items else "チャプターなし"))
        editable = self.snapshot is not None and not self.unknown and not self.session
        self.panel.set_actions(editable, self.model.dirty)
        self.panel.save.setEnabled(editable and self.model.dirty)
        self.window.sidebar.setTabText(1, "チャプター" + (" *" if self.model.dirty else ""))
        if row >= 0:
            self.panel.listing.setCurrentRow(row)
        if self.model.items:
            self.panel.highlight(self.current(round(self.player.position * SECOND)))
        self.slider.set_chapters(self.model.items)

    def update_position(self, seconds: float, duration: float):
        if self.pending:
            if self.window.channels.pending:
                return
            try:
                # An immediate seek can emit the cached container duration before
                # the first refresh with the newly applied reference clock.
                plan = self.window.channels.plan
                if plan and plan.reference:
                    current = self.backend.duration()
                    if current != duration:
                        telemetry.event("chapters.clock", cached=duration, current=current)
                    duration = current
                rows = self.backend.chapters()
                if rows is None:
                    return
                items = tuple(
                    Chapter(i, round(row["time"] * SECOND), row.get("title") or f"Chapter {i:02}")
                    for i, row in enumerate(rows, 1)
                )
            except (BackendError, KeyError, TypeError, ValueError, OverflowError):
                self.pending = False
                self.render("チャプターを読み込めませんでした。")
                return
            self.pending = False
            telemetry.event("chapters.list", count=len(items))
            self.model = ChapterModel(items)
            path = self.path
            if self.window.preview:
                self.render("読み取り専用：コンポーザーで編集してください。")
            elif path.suffix.lower() != ".mkv":
                self.render("読み取り専用" if items else "チャプターなし")
            elif self.window.channels.failed or duration <= 0:
                self.render("読み取り専用：時刻原点または総時間が未確定です。")
            else:
                timeline = None
                if plan and plan.reference:
                    try:
                        timeline, starts = self.backend.chapter_context(plan)
                    except BackendError as exc:
                        self.render(f"読み取り専用：{exc}")
                        return
                elif self.backend.zero_origin():
                    starts = tuple(c.start_ns for c in items)
                else:
                    self.render("読み取り専用：時刻原点または総時間が未確定です。")
                    return
                self.render("MKVを確認中…")
                directory = self.window._settings.mkvtoolnix_directory()
                scan = self.scan
                self.worker(lambda: service.inspect(path, directory, starts, round(duration * SECOND), timeline, cancel=scan),
                            self.inspected)
        if self.model.items:
            self.panel.highlight(self.current(round(seconds * SECOND)))

    def inspected(self, result):
        telemetry.event("chapters.checked", writable=not isinstance(result, Exception))
        if isinstance(result, Exception):
            self.render(f"読み取り専用：{str(result)[:160]}")
            return
        if result.timeline:
            package = self.window.channels.package
            identity = package.identity if package else getattr(self.player, "package_identity", None)
            if identity is not None and result.identity != identity:
                self.render("読み取り専用：再生開始後にファイルが変化しました。")
                return
        self.snapshot = result
        row = self.panel.listing.currentRow()
        self.model = ChapterModel(result.items, reserved=(c.uid for c in result.outside))
        self.render(row=row)

    def current(self, ns: int) -> int:
        if self.snapshot:
            return self.model.current(ns)
        index = self.backend.current_chapter()
        if isinstance(index, int) and -1 <= index < len(self.model.items):
            return index
        return self.model.current(ns)

    def _put(self, row=None, dialog=None):
        if not self.snapshot or self.session or self.unknown:
            self.window._show_toast("現在はチャプターを編集できません。")
            return False
        try:
            if dialog:
                ns = dialog.start_ns()
            else:
                pos = self.backend.settled_position()
                if (pos is None or self.window._frame_controller.stepping
                        or self.slider.isSliderDown()):
                    raise ValueError("シーク完了後に操作してください。")
                ns = round(pos * 1000) * MS
            count = len(self.model.items)
            index = self.model.put(ns, self.snapshot.duration, row=row,
                                   title=dialog.name.text() if dialog else None)
        except ValueError as exc:
            if dialog:
                QMessageBox.warning(self.window, "チャプター", str(exc))
            else:
                self.window._show_toast(str(exc))
            return False
        self.render(row=index)
        if row is None:
            verb = "追加" if len(self.model.items) > count else "選択"
            self.window._show_toast(f"{verb}　{self.model.items[index].label()}")
        return True

    def add(self):
        self._put()

    def move(self):
        if (row := self.panel.listing.currentRow()) >= 0:
            self._put(row)

    def edit(self):
        row = self.panel.listing.currentRow()
        if row < 0 or not self.snapshot:
            return
        generation = self.generation
        dialog = ChapterDialog(self.model.items[row], self.window)
        while dialog.exec() == QDialog.DialogCode.Accepted:
            if self.generation != generation or self._put(row, dialog):
                break

    def remove(self):
        row = self.panel.listing.currentRow()
        if row >= 0 and self.snapshot and not self.session and not self.unknown:
            items = self.model.items
            self.model.items = items[:row] + items[row + 1:]
            self.render(row=min(row, len(items) - 2))

    def confirm(self, text: str, title="チャプター"):
        return QMessageBox.question(
            self.window, title, text,
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        ) == QMessageBox.StandardButton.Yes

    def repeat(self):
        index = self.panel.listing.currentRow()
        items = self.model.items
        if index < 0 or not self.snapshot or self.unknown or self.session:
            return
        repeat = self.window._ab_repeat_controller
        if repeat.point_a is not None or repeat.point_b is not None:
            if not self.confirm("現在のA-B設定を選択したチャプターの区間に置き換えますか？"):
                return
        end = items[index + 1].start_ns / SECOND if index + 1 < len(items) else self.player.duration
        repeat.repeat_interval(items[index].start_ns / SECOND, end)

    def clear(self):
        if (self.snapshot and not self.session and not self.unknown
                and self.confirm("基準映像内のチャプターをすべて削除しますか？" if self.snapshot.outside
                                 else "チャプターをすべて削除しますか？")):
            self.model.items = ()
            self.render()

    def discard(self):
        if self.model.dirty and self.confirm("未保存のチャプター変更を破棄しますか？"):
            self.revert()

    def jump(self, index: int) -> float | None:
        if not self.session and 0 <= index < len(self.model.items):
            target = self.model.items[index].start_ns / SECOND
            if self.player.seek_absolute(target):
                return target
        return None

    def navigate(self, forward: bool):
        if self.model.items:
            ns = round(self.backend.position() * SECOND)
            item = self.model.adjacent(ns, forward, self.current(ns))
            if item:
                self.player.seek_absolute(item.start_ns / SECOND)

    def revert(self):
        self.model = ChapterModel(self.model.saved, reserved=self.model.reserved)
        if self.unknown:
            self.render("再読み込み中…")
            self.window._load_file(str(self.path), autoplay=False)
        else:
            self.render()

    def allow_change(self, action) -> bool:
        if self.session or self.prompting or self.window.channels.busy:
            return False
        if not self.model.dirty:
            return True
        self.prompting = True
        buttons = QMessageBox.StandardButton
        try:
            choices = buttons.Discard | buttons.Cancel
            if not self.unknown:
                choices |= buttons.Save
            choice = QMessageBox.question(
                self.window, "未保存のチャプター",
                "チャプターの変更を保存しますか？" if not self.unknown
                else "保存結果が不明です。未保存の編集を破棄して続行しますか？",
                choices, buttons.Cancel,
            )
        finally:
            self.prompting = False
        if choice == buttons.Save:
            self.save(action)
        elif choice == buttons.Discard:
            self.model = ChapterModel(self.model.saved, reserved=self.model.reserved)
            self.render()
            return True
        return False

    def save(self, continuation=None):
        from mediacraft.chapters.save_session import SaveSession

        if not self.window.channels.available() or self.unknown or not self.snapshot or not self.model.dirty:
            return
        if (self.window._frame_controller.stepping or self.slider.isSliderDown()
                or self.backend.settled_position() is None):
            self.window._show_toast("シーク完了後に保存してください。")
            return
        self.prompting = True
        try:
            if not self.confirm(
                f"{self.path}\n\n元のMKVを直接変更します。"
                "処理が中断すると破損するおそれがあります。"
                "復旧用XMLには映像・音声は含まれません。\n録画が終了したことを確認し、保存しますか？"
            ):
                return
        finally:
            self.prompting = False
        self.session = SaveSession(self, continuation)
        self.session.start()

    def finished(self, session):
        result = session.result
        recovery = f"\n復旧用データ：{session.plan.backup}" if session.plan else ""
        success = isinstance(result, service.Saved)
        warnings = []
        if not success:
            warnings.append(("元ファイルが一部変更された可能性があります。再保存せず内容を確認してください。"
                             if self.unknown else "書き込み前に中止しました。") + f"\n{result}")
        elif result.warning:
            warnings.append(f"チャプターは検証済みですが、ツールから警告があります。\n{result.warning}")
        if session.restore_error:
            warnings.append(("保存は完了しました。" if success else "")
                            + f"再生の復元に失敗しました。\n{session.restore_error}")
        if warnings:
            QMessageBox.warning(self.window, "チャプターの保存", "\n".join(warnings) + recovery)
        else:
            self.window._show_toast("チャプターを保存しました。")
        self.window.set_chapter_busy(False)
        self.session = None
        self.render("保存結果が不明です。復旧用データを確認してください。" if self.unknown else "", session.row)
        if success and not session.restore_error and session.continuation:
            session.continuation()
