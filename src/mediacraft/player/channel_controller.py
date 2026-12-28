from dataclasses import replace
from threading import Event
from time import monotonic

from PySide6.QtCore import QObject, QThreadPool, QTimer, Qt, Signal, Slot
from PySide6.QtGui import QAction


class ChannelController(QObject):
    completed = Signal(int, object, object)
    changing = Signal()

    def __init__(self, window):
        super().__init__(window)
        self.window = window
        self.player = window._controller
        self.backend = self.player.backend
        self.action = QAction("マルチCH…", window)
        self.action.triggered.connect(self.open)
        self.dialog = None
        self.pip = None
        self.generation = 0
        self.cancel = Event()
        self.pool = QThreadPool(self)
        self.pool.setMaxThreadCount(1)
        self.timer = QTimer(self, singleShot=True, interval=180)
        self.timer.timeout.connect(self.apply)
        self.completed.connect(self._complete, Qt.ConnectionType.QueuedConnection)
        self.player.file_changed.connect(self.reset)
        self.player.position_changed.connect(self.detect)
        self.reset()

    def reset(self, path=""):
        self._set_interactive(False)
        self.generation += 1
        self.timer.stop()
        self.cancel.set()
        self.pool.clear()
        self.cancel = Event()
        self.action.setEnabled(False)
        self.check = self.pending = bool(path)
        self.failed = self.busy = self.close_requested = False
        self.plan = self.request = self.applying = None
        if self.dialog:
            self.dialog.close()
            self.dialog.deleteLater()
            self.dialog = None

    def worker(self, fn, callback):
        generation = self.generation

        def run():
            try:
                result = fn()
            except Exception as exc:
                result = exc
            self.completed.emit(generation, callback, result)

        self.pool.start(run)

    @Slot(int, object, object)
    def _complete(self, generation, callback, result):
        if generation == self.generation:
            callback(result)

    def detect(self, *_):
        if not self.check or not self.backend.ready():
            return
        self.check = False
        try:
            info = self.backend.channel_info()
            if not info:
                self.pending = False
                return
            from mediacraft.player.channels import identify, probe
            tracks = identify(info[0])
            # channel_info also requests a reference check for a lone video
            # shorter than its MKV. Exclude apparent duplicates from cover art.
            media = [t for t in tracks if t.kind in ("audio", "video")]
            if (not self.window.preview and any(not t.selectable for t in media)
                    and not any(sum(t.selectable and t.kind == k for t in media) > 1
                                for k in ("audio", "video"))):
                self.pending = False
                return
            path, cancel = self.player.current_file, self.cancel
            self.window.statusBar().showMessage("基準CHを確認中（時間は推定値）…")
            adapter = self.window.preview
            def analyze():
                plan = probe(path, tracks, info[1], cancel, preview=adapter is not None)
                return adapter.restore(plan) if adapter and plan else plan
            self.worker(analyze, self.probed)
        except Exception as exc:
            self.finished(exc)

    def probed(self, result):
        if result is None and self.window.preview:
            result = ValueError("プレビュー用のトラックを確認できません。")
        if isinstance(result, Exception):
            self.finished(result)
            return
        self.request = result
        self.requested_at = monotonic()
        self.apply()

    def _set_interactive(self, enabled):
        if enabled and self.pip is None:
            from mediacraft.ui.pip import PipInteraction
            self.pip = PipInteraction(self)
        elif not enabled and self.pip:
            self.pip.cancel()
            self.pip.frame.deleteLater()
            self.pip = None

    def exchange(self):
        # Include edits still waiting for the debounce timer or the worker.
        plan = self.request or self.applying or self.plan
        if not plan or not plan.inset or not plan.display:
            return
        inset = replace(plan.inset, track=plan.display)
        self.change(replace(plan, display=plan.inset.track, inset=inset), sync_dialog=True)

    def change(self, plan, *, sync_dialog=False):
        if self.pip:
            self.pip.cancel()
        if sync_dialog and self.dialog:
            self.dialog.sync(plan)
            self.dialog.status.setText("変更を反映中…")
        self.request = plan
        self.changing.emit()
        self.requested_at = monotonic()
        self.timer.start()

    def apply(self):
        if self.busy or self.request is None:
            return
        chapters = self.window.chapters
        if (chapters.session or chapters.prompting or self.window._frame_controller.stepping
                or chapters.slider.isSliderDown()):
            self.timer.start()
            return
        # Pausing exactly at an A-B wrap can leave mpv seeking until another
        # seek is issued. The reconfiguration already performs an exact seek.
        elapsed = monotonic() - self.requested_at
        if elapsed > 5 and not self.backend.ready():
            self.request = None
            self.finished(ValueError("読み込みが完了しません。"))
            return
        if not self.backend.ready() or (self.backend.settled_position() is None and elapsed < .6):
            self.timer.start()
            return
        plan, self.request = self.request, None
        if self.plan == plan:
            if self.dialog:
                self.dialog.sync(plan)
            return
        if self.plan and self.plan.reference != plan.reference and chapters.model.dirty:
            self.finished(ValueError("基準CHを変える前にチャプターを保存または破棄してください。"))
            return
        self.busy = True
        self.applying = plan
        self.player.suspend_refresh()
        self.window.set_channel_busy(True)
        self.worker(lambda: self.backend.apply_channels(plan),
                    lambda error: self.finished(error or plan))

    def finished(self, result):
        self.applying = None
        old = self.plan
        self.pending = False
        if self.busy:
            self.busy = False
            self.window.set_channel_busy(False)
            self.player.resume_refresh()
            if self.close_requested:
                self.close_requested = False
                QTimer.singleShot(0, self.window, self.window.close)
        if isinstance(result, Exception):
            self.failed = old is None
            message = f"マルチCH：{result}"
            self.window.statusBar().showMessage(message, 8000)
            if self.request:
                self.timer.start()
                return
            if self.dialog:
                self.dialog.sync(old)
                self.dialog.status.setText(message)
            self.request = None
            return
        self.plan = result
        if self.window.preview:
            self.window.preview.applied(result)
        self._set_interactive(result.inset is not None)
        self.action.setEnabled(True)
        if result.reference and (not old or old.reference != result.reference):
            if old or result.offset:
                self.window._ab_repeat_controller.clear()
            if old:
                self.window.chapters.reset(str(self.player.current_file))
            self.window.use_reference(result.reference)
        if self.request:
            self.timer.start()
        elif self.dialog:
            self.dialog.sync(result)

    def open(self):
        if not self.plan or self.window.chapters.session:
            return
        if not self.dialog:
            from mediacraft.ui.channel_dialog import ChannelDialog
            self.dialog = ChannelDialog(self)
        self.window._set_fullscreen_cursor_hidden(False)
        self.dialog.show()
        self.dialog.raise_()
        self.dialog.activateWindow()
