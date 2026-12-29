"""One embedded preview player per editor, independent of the normal player."""
from mediacraft import telemetry
from dataclasses import replace
import logging
from time import monotonic, sleep

from PySide6.QtCore import QEvent, QObject, Qt, QTimer, Signal
from PySide6.QtGui import QImage, QPainter
from PySide6.QtWidgets import (
    QHBoxLayout, QLabel, QPushButton, QStackedWidget, QVBoxLayout, QWidget,
)

from mediacraft.player import configuration
from mediacraft.composer.compare import Comparison
from mediacraft.composer.direct import Direct, timeline
from mediacraft.player.channels import NS, audio_graph, video_graph
from mediacraft.player.mpv_backend import MpvBackend
from mediacraft.ui.main_window import MainWindow


class Adapter(QObject):
    updated = Signal(dict)

    def __init__(self, manifest):
        super().__init__()
        self.direct = manifest if isinstance(manifest, Direct) else None
        if self.direct:
            self.ids = manifest.ids
            return
        self.data = manifest
        self.ids = {row["index"]: row["clipId"] for row in manifest["mapping"]}
        uids = {int(row["uid"]) for row in manifest["mapping"]}
        if 0 in uids or len(uids) != len(self.ids) or len(self.ids) != len(manifest["mapping"]):
            raise ValueError("プレビューのトラックIDが重複しています。")

    def restore(self, plan):
        rows = self.data["mapping"]
        by_index = {t.index: t for t in plan.tracks if t.selectable}
        tracks = {}
        for row in rows:
            t = by_index[row["index"]]
            codec = "mp3" if row["codec"] == "mp3float" else row["codec"]
            if ((t.kind, t.title) != (row["kind"], row["name"]) or t.codec not in (row["codec"], codec)
                    or abs(t.start - int(row["startNs"])) > 2_000_000):
                raise ValueError("出力UIDと再生トラックの対応を確認できません。")
            tracks[row["clipId"]] = replace(t, end=int(row["endNs"]))
        if len(tracks) != len(by_index) or len(tracks) != len(rows):
            raise ValueError("トラックを一意に識別できません。")
        verified = replace(plan, tracks=tuple(tracks[self.ids[t.index]] for t in plan.tracks if t.selectable))
        return configuration.apply(verified, self.ids, self.data["preview"], self.data["main"], self.data["audio"])

    def settings(self, plan):
        return configuration.settings(plan, self.ids)

    def applied(self, plan):
        self.updated.emit(self.settings(plan))


class PreviewBackend(MpvBackend):
    direct = None
    anchor = 0

    def load(self, path, *, autoplay=True):
        if self.direct:
            # Retain each stream's first keyframe before the first track switch.
            self._player.demuxer_seekable_cache = True
            self._player.demuxer_max_back_bytes = 8388608
            self._player.sid = "no"
        super().load(path, autoplay=autoplay)

    def _shifted_graph(self, plan, project):
        audio = audio_graph(plan, self.anchor)
        if project.editing_mkv and not plan.mixer and plan.audio and plan.audio.sample_rate:
            # Keep the original layout of a solo track. A small offset can
            # then change in place without re-opening an EDL per button click.
            sample = round(self.anchor * plan.audio.sample_rate)
            audio = (f"[aid{plan.audio.id}]aresample=async=1:min_comp=0.0009:"
                     f"min_hard_comp=0.0009:first_pts={sample}[ao]")
        filters = ";".join(filter(None, (audio, video_graph(plan))))
        shifts = self.direct.shifts(project)
        for t in plan.tracks:
            ns = shifts[t.index]
            if ns:
                if t.kind == "video":
                    label = f"[vid{t.id}]"
                    transform = f"settb=AVTB,setpts=PTS+({ns//1000}),"
                else:
                    label = f"[aid{t.id}]"
                    transform = f"asetpts=PTS+({ns/NS:.9f})/TB,"
                filters = filters.replace(label, label + transform)
        return filters

    def _channel_graph(self, plan):
        if not self.direct:
            return super()._channel_graph(plan)
        return self._shifted_graph(plan, self.direct.project)

    def _check_tracks(self, plan):
        if self.direct:
            return plan == self.direct.plan(self.direct.project, self._player.track_list)
        return super()._check_tracks(plan)

    def chapters(self):
        if self.direct:
            return [dict(time=c.start_ns / NS, title=c.title) for c in self.direct.project.chapters
                    if 0 <= c.start_ns < self.direct.project.duration]
        return super().chapters()

    def _anchor_audio(self, target):
        if (self.direct and self._plan and (self._plan.mixer or self.direct.project.editing_mkv)
                and not self.anchor <= target < self.anchor + 8):
            self.anchor = max(0, int(target) - 1)
            self._perform("音声の同期に失敗しました",
                          lambda p: setattr(p, "lavfi_complex", self._channel_graph(self._plan)))

    def seek_absolute(self, seconds):
        self._anchor_audio(seconds)
        super().seek_absolute(seconds)

    def stop(self):
        self._anchor_audio(0)
        super().stop()

    @telemetry.trace("composer.retime")
    def retime(self, project, target):
        """Worker thread only. Seek all EDL streams on one shared, paused clock."""
        p = self._player
        direct = self.direct
        for s in project.sources:
            s.check()
        plan = direct.plan(project, p.track_list)
        self.anchor = max(0, int(target) - 1)
        if (direct.can_shift(project, plan) and project.preview == direct.project.preview
                and project.default_audio == direct.project.default_audio):
            filters = self._shifted_graph(plan, project)
            if filters != (p.lavfi_complex or ""):
                p.pause = True
                p.hr_seek_demuxer_offset = max(plan.preroll, max(direct.shifts(project).values()) / NS)
                p.lavfi_complex = filters
                self._seek(target, "absolute")
                deadline = monotonic() + 8
                while monotonic() < deadline:
                    pos = self.settled_position()
                    if pos is not None:
                        if abs(pos - target) > .001 or (p.lavfi_complex or "") != filters:
                            raise ValueError("微調整後の基準映像を確認できません。")
                        break
                    sleep(.005)
                else:
                    raise TimeoutError("微調整後のシークが完了しません。")
            return plan
        direct.base = project
        plan = replace(plan, preroll=.08)
        filters = self._shifted_graph(plan, project)
        p.pause = True
        self._guard.reset()
        self._selected.clear()
        p.command("stop")
        p.start = target
        try:
            p.end = plan.duration
            p.lavfi_complex = filters
            p.hwdec = "no" if "[vo]" in filters else "auto-safe"
            p.vid = "auto" if "[vo]" in filters else plan.display.id
            p.aid = "auto" if "[ao]" in filters else (plan.audio.id if plan.audio else "no")
            p.hr_seek_demuxer_offset = plan.preroll if "[vo]" in filters else 0
            result = p.command("loadfile", timeline(project, direct.keys), "replace")
            self._requested_id = result["playlist_entry_id"]
            deadline = monotonic() + 10
            while monotonic() < deadline:
                if self.ready() and not p.seeking and p.time_pos is not None:
                    observed = direct.plan(project, p.track_list)
                    if not plan.matches(observed.tracks, 0) or (p.lavfi_complex or "") != filters:
                        raise ValueError("位置変更後のトラックを確認できません。")
                    if abs(p.time_pos - target) > .001:
                        raise ValueError(f"基準映像の位置が一致しません。要求 {target} 秒、実測 {p.time_pos} 秒")
                    self._plan = observed
                    return observed
                sleep(.005)
            raise TimeoutError("位置変更後の映像を確認できません。")
        finally:
            p.start = "none"

    def channel_info(self):
        if self.ready():
            p = self._require_player()
            return p.track_list, round(p.demuxer_start_time * NS)

    def still(self):
        # A native video surface cannot reliably be captured by QWidget.grab().
        shot = self._require_player().command("screenshot-raw", "video")
        if shot["format"] != "bgr0":
            return QImage()
        image = QImage(shot["data"], shot["w"], shot["h"], shot["stride"], QImage.Format.Format_RGB32)
        if self._plan and self._plan.reference and self._plan.reference.par != 1:
            par = self._plan.reference.par
            return image.scaled(round(image.width() * min(par, 1)), round(image.height() / max(par, 1)))
        return image.copy()


class PreviewWindow(MainWindow):
    """Use the normal playback controls and PiP handler as a child widget."""

    def __init__(self, adapter, parent):
        super().__init__(PreviewBackend(), preview=adapter)
        self.setParent(parent, Qt.WindowType.Widget)
        self.setMinimumSize(380, 230)
        self.setAcceptDrops(False)
        self.video_widget.setAcceptDrops(False)
        self.video_widget.setMinimumSize(240, 126)
        self.video_widget.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.sidebar.hide()
        self.menuBar().hide()
        self._panel_menu_action.setVisible(False)
        self._video_menu.addAction(self.frame_inspection_action)
        self._video_menu.addAction(self.screenshot_action)
        self.screenshot_action.setText("スクリーンショットを保存")
        self._video_menu.addSeparator()
        self._video_menu.addActions(self._ab_media_actions)
        self.fullscreen_action.setEnabled(False)

    def eventFilter(self, watched, event):
        if watched is self.window() and event.type() in (
                QEvent.Type.Move, QEvent.Type.WindowDeactivate, QEvent.Type.DevicePixelRatioChange):
            if self.channels.pip:
                self.channels.pip.cancel()
            if event.type() == QEvent.Type.DevicePixelRatioChange:
                QTimer.singleShot(0, self, self.video_widget.sync_native_size)
        return super().eventFilter(watched, event)

    def _restore_settings(self):
        # Geometry and splitter state belong to the editor.
        self._controller.set_volume(self._settings.volume())
        self._controller.set_mute(self._settings.muted())
        self._controller.set_speed(self._settings.speed())

    def _save_settings(self):
        self._settings.set_volume(self._controller.volume)
        self._settings.set_muted(self._controller.muted)
        self._settings.set_speed(self._controller.speed)

    def _show_error(self, message):
        self.statusBar().showMessage(message)
        logging.getLogger(__name__).error(message)


class Still(QWidget):
    def __init__(self):
        super().__init__()
        self.image = QImage()

    def paintEvent(self, event):
        painter = QPainter(self)
        painter.fillRect(self.rect(), Qt.GlobalColor.black)
        if self.image.isNull():
            painter.setPen(Qt.GlobalColor.lightGray)
            painter.drawText(self.rect(), Qt.AlignmentFlag.AlignCenter,
                             "「プレビュー更新」で映像を表示します")
        else:
            size = self.image.size().scaled(self.size(), Qt.AspectRatioMode.KeepAspectRatio)
            rect = self.rect()
            rect.setSize(size)
            rect.moveCenter(self.rect().center())
            painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform)
            painter.drawImage(rect, self.image)


class PreviewPane(QWidget):
    message = Signal(str)
    position = Signal(float)
    settings = Signal(dict)
    lock_changed = Signal()

    def __init__(self):
        super().__init__()
        self.player = None
        self.cache = None
        self.ready = self.locked = False
        self.retired = []
        self.pending_seek = None
        self.adjust_deadline = 0
        self.update_timer = QTimer(self, singleShot=True, interval=45)
        self.update_timer.timeout.connect(self.compare)
        self.commit_timer = QTimer(self, singleShot=True, interval=150)
        self.commit_timer.timeout.connect(self.adjust)
        self.comparison = Comparison()
        self.dragging = self.decoding = False
        self.desired = None
        self.adjusting = False
        self.resume = False
        layout = QVBoxLayout(self)
        layout.setContentsMargins(3, 2, 2, 2)
        header = QHBoxLayout()
        layout.addLayout(header)
        self.heading = QLabel("プレビュー")
        self.heading.setObjectName("heading")
        header.addWidget(self.heading)
        header.addStretch()
        self.channels_button = QPushButton("マルチCH…")
        self.channels_button.setEnabled(False)
        self.channels_button.clicked.connect(lambda: self.player.channels.open())
        header.addWidget(self.channels_button)
        self.stack = QStackedWidget()
        self.stack.setMinimumSize(380, 230)
        layout.addWidget(self.stack, 1)
        self.still = Still()
        self.stack.addWidget(self.still)
        self.startup = QTimer(self, singleShot=True, interval=15000)
        self.startup.timeout.connect(self.check_startup)
        self.timer = QTimer(self, interval=50)
        self.timer.timeout.connect(self.settle)
        self.cleanup_timer = QTimer(self, interval=200)
        self.cleanup_timer.timeout.connect(self.cleanup)

    def lock(self):
        self.locked = True
        self.timer.start()
        self.lock_changed.emit()

    @telemetry.trace("composer.preview")
    def open(self, project, cache, seconds):
        if self.ready:
            self.seek(seconds)
            return
        self.cache = cache
        self.pending_seek = seconds
        self.heading.setText("プレビュー  ·  読み込み中")
        self.lock()
        self.startup.start()
        direct = cache if isinstance(cache, Direct) else None
        adapter = Adapter(direct or dict(mapping=cache.mapping, main=project.main,
                                         audio=project.default_audio, preview=project.preview))
        adapter.updated.connect(self.applied)
        if not self.player:
            self.player = PreviewWindow(adapter, self.stack)
            player = self.player
            self.stack.addWidget(player)
            player.channels.changing.connect(self.lock)
            player._controller.position_changed.connect(self.moved)
            player._controller.error_occurred.connect(self.message)
        player = self.player
        player.preview = adapter
        self.stack.setCurrentWidget(player)
        player._initialize_player()
        player.setEnabled(False)
        player.channels.backend.direct = direct
        player.channels.backend.anchor = 0
        if not player._player_initialized or not player._controller.load_file(
                direct.path if direct else cache.folder / "preview.mkv", autoplay=False):
            self.fail(player.statusBar().currentMessage())
            return

    def revise(self, project, *, dragging=False):
        if not self.ready or not isinstance(self.cache, Direct):
            return False
        old = self.cache.project
        if (old.main != project.main or set(self.cache.keys) != {c.clip_id for c in project.active}
                or {s.source_id: s for s in old.sources} != {s.source_id: s for s in project.sources}):
            return False
        self.desired = project
        self.adjust_deadline = monotonic() + 12
        self.dragging = dragging
        self.commit_timer.stop()
        self.heading.setText("プレビュー  ·  位置を調整中")
        if not self.adjusting and not self.decoding and (not dragging or not self.update_timer.isActive()):
            self.update_timer.start(45 if dragging else 20)
        return True

    def compare(self):
        ctrl = self.player.channels
        if self.locked or ctrl.busy or ctrl.request or self.player._frame_controller.stepping:
            self.update_timer.start(45)
            return
        project, plan = self.desired, ctrl.plan
        pos = ctrl.backend.settled_position()
        if plan.inset and ctrl.backend.is_paused() and pos is not None:
            key = self.cache.ids[plan.inset.track.index]
            clip = project.clip(key)
            instant = round(pos * NS)
            previous = self.cache.project
            if (plan.display == plan.reference and previous.preview == project.preview
                    and previous.clip(key).offset != clip.offset and clip.offset <= instant < clip.end):
                self.decoding = True
                self.player.setEnabled(False)
                self.channels_button.setEnabled(False)
                if ctrl.dialog:
                    ctrl.dialog.hide()
                self.lock_changed.emit()
                size = (min(960, plan.inset.track.width), min(540, plan.inset.track.height))
                ctrl.worker(lambda: self.comparison.read(project, key, instant, size),
                            lambda result: self.compared(project, result, pos))
                return
        self.clear_comparison()
        if not self.dragging:
            self.adjust()

    def compared(self, project, result, pos):
        ctrl = self.player.channels
        self.decoding = False
        if project is not self.desired:
            self.update_timer.start(0)
            return
        if (result and not isinstance(result, Exception) and ctrl.backend.settled_position() == pos
                and ctrl.backend.is_paused()):
            try:
                self.comparison.show(ctrl.backend._player, ctrl.plan, result)
                self.heading.setText("プレビュー  ·  位置合わせ")
            except Exception:
                logging.getLogger(__name__).warning("PiP comparison unavailable", exc_info=True)
        else:
            self.clear_comparison()
        if not self.dragging:
            self.commit_timer.start()

    def clear_comparison(self):
        if self.comparison.buffer is not None:
            try:
                self.comparison.hide(self.player.channels.backend._player)
            except Exception:
                logging.getLogger(__name__).warning("PiP overlay removal failed", exc_info=True)

    def adjust(self):
        ctrl = self.player.channels
        if self.locked or ctrl.busy or ctrl.request or self.player._frame_controller.stepping:
            self.update_timer.start()
            return
        direct = self.cache
        project = self.desired
        old = direct.project
        player, backend = self.player._controller, ctrl.backend
        target = backend.settled_position()
        if target is None:
            if monotonic() > self.adjust_deadline:
                self.fail("基準映像の位置を確認できません。プレビューを更新してください。")
                return
            self.update_timer.start(45)
            return
        try:
            for source in project.sources:
                source.check()
            if (timeline(project, direct.keys) == timeline(old, direct.keys)
                    and project.preview == old.preview and project.default_audio == old.default_audio):
                direct.project = project
                plan = direct.plan(project, backend._player.track_list)
                self.adjusted(project, plan)
                return
        except (OSError, ValueError) as exc:
            self.fail(str(exc))
            return
        self.resume = self.resume or not backend.is_paused()
        self.adjusting = True
        self.player.setEnabled(False)
        self.channels_button.setEnabled(False)
        if ctrl.dialog:
            ctrl.dialog.hide()
        player.suspend_refresh()
        self.lock_changed.emit()
        ctrl.worker(lambda: backend.retime(project, target), lambda result: self.adjusted(project, result))

    def adjusted(self, project, result):
        self.clear_comparison()
        player, ctrl = self.player._controller, self.player.channels
        running = self.adjusting
        self.adjusting = False
        if isinstance(result, Exception):
            if running:
                player.resume_refresh()
            self.fail(f"{result}　素材を確認し、プレビューを更新してください。")
            return
        self.cache.project = project
        ctrl.plan = ctrl.backend._plan = result
        ctrl._set_interactive(result.inset is not None)
        if ctrl.dialog:
            ctrl.dialog.sync(result)
        if self.desired is not project:
            if running:
                player.resume_refresh()
            self.update_timer.start(0)
            return
        self.desired = None
        if self.resume:
            ctrl.backend.play()
            self.resume = False
        if running:
            player.resume_refresh()
        self.heading.setText("プレビュー")
        self.player.setEnabled(True)
        self.channels_button.setEnabled(True)
        self.player.chapters.reset(str(player.current_file))
        player.refresh()
        self.lock_changed.emit()
        if self.pending_seek is not None:
            seconds, self.pending_seek = self.pending_seek, None
            self.seek(seconds)

    def check_startup(self):
        # A missing FILE_LOADED event must not permanently disable the editor.
        if not self.player.channels.backend.ready():
            self.fail("プレビュー用の動画を読み込めませんでした。")

    def applied(self, state):
        if self.ready:
            if isinstance(self.cache, Direct):
                self.cache.project = replace(self.cache.project, preview=state)
                if self.desired:
                    self.desired = replace(self.desired, preview=state)
            self.settings.emit(state)

    def settle(self):
        player = self.player
        ctrl = player.channels
        if ctrl.busy or ctrl.request:
            return
        if ctrl.failed:
            self.fail(player.statusBar().currentMessage())
            return
        if not ctrl.plan:
            if not ctrl.pending:
                self.fail("プレビュー用のトラックを確認できません。")
            return
        self.startup.stop()
        self.timer.stop()
        if not self.ready:
            self.ready = True
            self.heading.setText("プレビュー")
            self.still.image = QImage()
            player.setEnabled(True)
            self.channels_button.setEnabled(True)
            player.video_widget.setFocus()
            self.message.emit("プレビュー更新済み  ·  「マルチCH…」でPiPと音声を調整できます。")
        self.locked = False
        self.lock_changed.emit()
        if self.pending_seek is not None:
            seconds, self.pending_seek = self.pending_seek, None
            self.seek(seconds)

    def moved(self, seconds, duration):
        if self.ready and self.pending_seek is None:
            self.position.emit(seconds)

    def seek(self, seconds):
        if self.locked or self.desired is not None:
            self.pending_seek = seconds
        elif self.ready:
            self.player._controller.seek_absolute(seconds)

    def fail(self, reason):
        self.dispose(clear=True)
        self.heading.setText("プレビュー  ·  読み込み失敗")
        self.message.emit((reason or "プレビューを開始できません。") + "　必要に応じて「詳細解析で素材を追加…」をお試しください。")

    def dispose(self, *, clear=False):
        self.clear_comparison()
        self.comparison = Comparison()
        self.desired = None
        self.resume = self.dragging = self.decoding = False
        self.update_timer.stop()
        self.commit_timer.stop()
        self.startup.stop()
        self.timer.stop()
        player = self.player
        if clear:
            self.still.image = QImage()
            self.heading.setText("プレビュー")
        elif self.ready:
            self.heading.setText("プレビュー  ·  未反映（更新前の静止画）")
            try:
                self.still.image = player.channels.backend.still()
            except Exception:
                logging.getLogger(__name__).warning("Preview snapshot unavailable", exc_info=True)
                self.still.image = QImage()
            if self.still.image.isNull():
                self.heading.setText("プレビュー  ·  未反映")
        self.ready = self.locked = False
        self.pending_seek = None
        self.channels_button.setEnabled(False)
        self.stack.setCurrentWidget(self.still)
        self.still.update()
        if self.cache:
            if player:
                player.channels.backend.direct = None
                player.video_widget.cancel_click()
                player._reset_media_view()
            self.retired.append(self.cache)
            self.cache = None
            self.cleanup_timer.start()
        self.lock_changed.emit()

    def cleanup(self):
        # mpv, probing and thumbnail readers may still have the MKV open.
        for cache in self.retired.copy():
            try:
                cache.cleanup()
            except OSError:
                continue
            self.retired.remove(cache)
        if not self.retired:
            self.cleanup_timer.stop()

    def shutdown(self):
        self.clear_comparison()
        self.commit_timer.stop()
        self.update_timer.stop()
        self.startup.stop()
        self.timer.stop()
        self.cleanup_timer.stop()
        if self.player and not self.player.close():
            return False
        if self.cache:
            self.retired.append(self.cache)
            self.cache = None
        self.cleanup()
        if self.retired:
            logging.getLogger(__name__).warning("Preview cache still in use at shutdown")
        return True
