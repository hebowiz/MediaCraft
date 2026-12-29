from dataclasses import replace
from mediacraft import telemetry
from pathlib import Path
from threading import Event
from time import monotonic

from PySide6.QtCore import QObject, QThreadPool, QTimer, Qt, Signal, Slot
from PySide6.QtGui import QAction


class ChannelController(QObject):
    completed = Signal(int, object, object)
    changing = Signal()
    outputs_changed = Signal()

    def __init__(self, window):
        super().__init__(window)
        self.window = window
        self.player = window._controller
        self.backend = self.player.backend
        self.action = QAction("マルチCH…", window)
        self.action.triggered.connect(self.open)
        self.output_action = QAction("独立映像出力…", window)
        self.output_action.triggered.connect(lambda: self.open(outputs=True))
        self.output_errors = {}
        self.player.check_packages = not window.preview and hasattr(self.backend, "package_info")
        self.commands = []
        if not window.preview:
            for label, handler in (("再生構成を保存", self.save),
                                   ("保存済みの再生構成を復元", self.restore),
                                   ("再生構成を初期化", self.initialize),
                                   ("保存済みの再生構成を削除", lambda: self.save(delete=True))):
                action = QAction(label, window)
                action.triggered.connect(handler)
                action.setEnabled(False)
                self.commands.append(action)
        self.dialog = None
        self.pip = None
        self.generation = 0
        self.cancel = Event()
        self.pool = QThreadPool(self)
        self.pool.setMaxThreadCount(2)
        self.watch = QTimer(self, interval=250)
        self.watch.timeout.connect(self.monitor)
        self.player.loading_stopped.connect(lambda: self.abort_loading("読み込みを中止しました。", stopped=True))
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
        telemetry.event("channels.reset", generation_id=self.generation)
        self.cancel.set()
        self.pool.clear()
        self.cancel = Event()
        self.action.setEnabled(False)
        self.output_action.setEnabled(False)
        self.video_uids = {}
        self.output_errors.clear()
        self.check = self.pending = bool(path)
        self.watch.stop()
        if path:
            self.deadline = monotonic()+45
            self.watch.start()
        self.failed = self.busy = self.close_requested = False
        self.details = None
        self.plan = self.request = self.applying = None
        self.package = self.default = self.single = None
        self.reading = bool(path and self.player.check_packages and Path(path).suffix.lower() == ".mkv")
        if self.reading:
            from mediacraft.player import attachments
            cancel = self.cancel
            self.worker(lambda: attachments.inspect(Path(path), cancel=cancel, playback=True), self.inspected)
        if self.dialog:
            self.dialog.close()
            self.dialog.deleteLater()
            self.dialog = None

    def monitor(self):
        if not self.pending:
            self.watch.stop()
            return
        if self.busy:
            # apply_channels has its own deadlines and rollback. Never race its writes.
            return
        backend = getattr(self.backend, "_active", self.backend)
        reason = getattr(backend, "load_error", lambda: None)()
        if reason:
            self.abort_loading(reason)
        elif monotonic() >= self.deadline:
            stage = "再生構成の読み込み" if self.reading else "動画の読み込み" if self.check else "基準CHの確認"
            self.abort_loading(f"{stage}がタイムアウトしました。")

    def abort_loading(self, message, *, stopped=False):
        telemetry.event("load.cancel" if stopped else "load.error", reading=self.reading, check=self.check)
        self.generation += 1
        self.cancel.set()
        self.pool.clear()
        self.watch.stop()
        self.timer.stop()
        self.request = None
        self.pending = self.reading = self.check = False
        self.failed = True
        self.player.release_start(safe=False)
        self.player.retry_load = True
        chapters = self.window.chapters
        chapters.pending = False
        chapters.render(message)
        self.window.statusBar().showMessage(message, 10000)

    def worker(self, fn, callback):
        generation = self.generation

        def run():
            telemetry.event("channels.worker", stage=callback.__name__, generation_id=generation)
            try:
                result = fn()
            except Exception as exc:
                result = exc
            telemetry.event("channels.result", stage=callback.__name__, generation_id=generation,
                            status=type(result).__name__)
            self.completed.emit(generation, callback, result)

        self.pool.start(run)

    @Slot(int, object, object)
    def _complete(self, generation, callback, result):
        if generation == self.generation:
            callback(result)

    def inspected(self, result):
        self.reading = False
        if not isinstance(result, Exception) and result.identity != self.player.package_identity:
            self.abort_loading("読み込み中にファイルが変わりました。")
            return
        if isinstance(result, OSError):
            self.abort_loading(f"再生構成を読み込めません。{result}")
            return
        if isinstance(result, Exception):
            self.window.statusBar().showMessage(f"再生構成を使用できません。{result}", 7000)
        else:
            self.package = result
        self.detect()

    def detect(self, *_):
        if self.reading or not self.check or not self.backend.ready():
            return
        self.check = False
        try:
            from mediacraft.player.channels import Plan, identify, probe, playback_tracks
            saved = self.package and self.package.raw
            info = self.backend.package_info() if saved else self.backend.channel_info()
            if not info:
                if saved:
                    self.abort_loading("保存済みのCHと再生トラックを照合できません。")
                    return
                self.pending = False
                self.player.release_start()
                if self.package and not saved and (simple := self.backend.package_info()):
                    tracks = identify(simple[0])
                    selected = {t.kind: t for t in tracks if t.selectable and t.selected}
                    if video := selected.get("video"):
                        self.single = Plan(tracks, simple[1], video, video, selected.get("audio"))
                return
            if self.window.preview and getattr(self.window.preview, "direct", None):
                direct = self.window.preview.direct
                self.probed(direct.plan(direct.project, info[0]))
                return
            tracks = identify(info[0])
            # channel_info also requests a reference check for a lone video
            # shorter than its MKV. Exclude apparent duplicates from cover art.
            media = [t for t in tracks if t.kind in ("audio", "video")]
            if (not saved and not self.window.preview and any(not t.selectable for t in media)
                    and not any(sum(t.selectable and t.kind == k for t in media) > 1
                                for k in ("audio", "video"))):
                self.pending = False
                self.player.release_start()
                return
            path, cancel = self.player.current_file, self.cancel
            self.window.statusBar().showMessage("基準CHを確認中（時間は推定値）…")
            adapter = self.window.preview
            package = self.package
            prioritize = self.player.start_pending and not adapter
            def analyze():
                priority = playback_tracks(tracks, package) if prioritize else None
                plan = probe(path, tracks, info[1], cancel, preview=adapter is not None, priority=priority)
                return adapter.restore(plan) if adapter and plan else plan
            self.details = lambda: probe(path, tracks, info[1], cancel)
            self.worker(analyze, self.probed)
        except Exception as exc:
            self.finished(exc)

    def probed(self, result):
        if result is None and self.window.preview:
            result = ValueError("プレビュー用のトラックを確認できません。")
        if isinstance(result, Exception):
            self.finished(result)
            return
        self.default = result
        if self.package and self.package.raw:
            try:
                result = self.package.restore(result)
            except Exception as exc:
                self.abort_loading(f"保存済みのCHを確認できません。{exc}")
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
                or chapters.slider.isSliderDown()
                or (self.dialog and self.dialog.isVisible() and self.dialog.dragging())):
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
            self.player.release_start(safe=False)
            self.failed = old is None
            if self.failed and self.package and self.package.raw:
                self.player.retry_load = True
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
        self.player.release_start()
        if self.window.preview:
            self.window.preview.applied(result)
        if result.unresolved:
            self.window.statusBar().showMessage("再生中。未使用CHの開始時刻を確認しています…")
            self.worker(self.details, self.detailed)
        else:
            self.enable_controls()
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

    def detailed(self, result):
        try:
            if isinstance(result, Exception):
                raise result
            if result is None or not self.plan:
                return
            if self.package:
                from mediacraft.player.attachments import stamp
                if stamp(self.player.current_file) != self.package.identity:
                    raise ValueError("ファイルが変化しました。")
            full = self.package.restore(result) if self.package and self.package.raw else result
            if (full.reference, full.display, full.audio, full.inset) != (
                    self.plan.reference, self.plan.display, self.plan.audio, self.plan.inset):
                raise ValueError("使用中のCHと解析結果が一致しません。")
        except Exception as exc:
            self.window.statusBar().showMessage(f"未使用CHを確認できません。{exc}", 10000)
            return
        self.default, self.plan = result, full
        self.enable_controls()
        self.window.statusBar().showMessage("全CHの確認が完了しました。", 3000)

    def enable_controls(self):
        self._set_interactive(self.plan.inset is not None)
        self.action.setEnabled(True)
        self.video_uids = self.output_tracks()
        self.output_action.setEnabled(bool(self.video_uids))

    def available(self):
        chapters = self.window.chapters
        return not ((self.plan and self.plan.unresolved) or self.pending or self.busy or self.request or self.failed or self.reading
                    or chapters.session or chapters.prompting or self.window._frame_controller.stepping
                    or chapters.slider.isSliderDown() or (self.pip and self.pip.handle))

    def output_tracks(self):
        path = self.player.current_file
        if (self.window.preview or not path or path.suffix.lower() != ".mkv"
                or not self.package or not self.plan or not self.plan.reference
                or not path.is_absolute() or path.drive.startswith("\\")
                or max(len(self.plan.choices(k)) for k in ("video", "audio")) < 2):
            return {}
        if path.drive:
            import ctypes
            if ctypes.windll.kernel32.GetDriveTypeW(path.anchor) == 4:  # DRIVE_REMOTE
                return {}
        try:
            ids = self.package.ids(self.plan)
        except ValueError:
            return {}
        return {ids[t.index]: t for t in self.plan.choices("video")
                if t.width and t.height and t.end > t.start}

    def show_output(self, uid, enabled):
        if (uid not in self.video_uids or self.window.chapters.session
                or not self.package):
            self.outputs_changed.emit()
            return
        outputs = self.window.outputs
        if enabled:
            from mediacraft.outputs.coordinator import PlaybackCoordinator, Route
            if outputs is None:
                self.window.outputs = outputs = PlaybackCoordinator(self.window)
                outputs.changed.connect(self.outputs_changed)
                outputs.failed.connect(self.output_error)
            if uid not in outputs.workers and not outputs.closing and not outputs.suspended:
                self.output_errors.pop(uid, None)
                outputs.add(uid, Route("video", uid))
        elif outputs and uid in outputs.workers:
            outputs.workers[uid].shutdown()
        self.outputs_changed.emit()

    def output_error(self, uid, reason):
        if uid in self.video_uids:
            track = self.video_uids[uid]
            message = f"映像CH {track.id} の独立出力を停止しました。{reason}"
            self.output_errors[uid] = message
            self.window.statusBar().showMessage(message, 12000)
            self.window._show_toast(message)
            self.outputs_changed.emit()

    def update_commands(self):
        ready = self.available()
        self.output_action.setEnabled(bool(self.video_uids and self.package and ready))
        writable = ready and self.package and not self.window.chapters.unknown
        saved = writable and self.package.raw
        for action, enabled in zip(self.commands, (writable and (self.plan or self.single),
                                                   saved, ready and self.plan, saved)):
            action.setEnabled(bool(enabled))

    def initialize(self):
        if self.available() and self.plan:
            self.change(replace(self.plan, display=self.plan.reference, audio=self.default.audio,
                                inset=None, mixer=()), sync_dialog=True)

    def restore(self):
        if not self.available() or not self.package:
            return
        from mediacraft.player import attachments

        path, cancel = self.player.current_file, self.cancel
        def received(result):
            self.reading = False
            if (isinstance(result, Exception) or not self.package or result.identity != self.package.identity
                    or not result.raw or not self.available()):
                self.window.statusBar().showMessage("再生構成を確認できません。ファイルを開き直してください。", 8000)
                return
            self.package = result
            if self.plan:
                try:
                    self.change(result.restore(self.plan), sync_dialog=True)
                except ValueError as exc:
                    self.window.statusBar().showMessage(str(exc), 8000)
            else:
                self.pending = self.check = True
                self.deadline = monotonic()+45
                self.watch.start()
                self.detect()

        self.reading = True
        self.worker(lambda: attachments.inspect(path, cancel=cancel, playback=True), received)

    def save(self, *, delete=False):
        from mediacraft.player.config_session import ConfigurationSession

        chapters = self.window.chapters
        if not self.available() or not self.package or chapters.unknown:
            return
        if (chapters.pending or chapters.pool.activeThreadCount() or self.backend.settled_position() is None):
            self.window._show_toast("読み込みとシークの完了後に操作してください。")
            return
        action = "削除（CH別の時間補正も削除）" if delete else "保存"
        chapters.prompting = True
        try:
            if not chapters.confirm(
                f"{self.player.current_file}\n\n録画が終了したMKVを直接変更します。中断すると破損するおそれがあります。"
                f"復旧用JSONに映像・音声は含まれません。\n再生構成を{action}しますか？", "再生構成"
            ):
                return
        finally:
            chapters.prompting = False
        if self.available():
            chapters.session = ConfigurationSession(chapters, delete)
            chapters.session.start()

    def open(self, *, outputs=False):
        if not self.plan or self.window.chapters.session:
            return
        if not self.dialog:
            from mediacraft.ui.channel_dialog import ChannelDialog
            self.dialog = ChannelDialog(self)
        self.window._set_fullscreen_cursor_hidden(False)
        if self.dialog.tabs:
            self.dialog.tabs.setCurrentIndex(1 if outputs else 0)
        self.dialog.show()
        self.dialog.raise_()
        self.dialog.activateWindow()
