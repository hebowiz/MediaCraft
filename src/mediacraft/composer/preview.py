"""One embedded preview player per editor, independent of the normal player."""
from dataclasses import asdict, replace
import logging

from PySide6.QtCore import QEvent, QObject, Qt, QTimer, Signal
from PySide6.QtGui import QImage, QPainter
from PySide6.QtWidgets import (
    QHBoxLayout, QLabel, QPushButton, QStackedWidget, QVBoxLayout, QWidget,
)

from mediacraft.composer.project import validate_preview
from mediacraft.player.channels import Inset, Strip, NS
from mediacraft.player.mpv_backend import MpvBackend
from mediacraft.ui.main_window import MainWindow


class Adapter(QObject):
    updated = Signal(dict)

    def __init__(self, manifest):
        super().__init__()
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
        state = self.data["preview"]
        validate_preview(state)
        ref = tracks[self.data["main"]]
        view = tracks.get(state.get("large"), ref)
        audio = tracks.get(state.get("audio"), tracks.get(self.data["audio"]))
        inset = None
        if state.get("insets"):
            row = state["insets"][0]
            mini = tracks.get(row["clipId"])
            if mini and mini != view and mini.kind == "video":
                inset = Inset(mini, **row["options"])
        if view.kind != "video" or (audio and audio.kind != "audio"):
            raise ValueError("プレビューのCH種別が一致しません。")
        mixer = state.get("mixer", {})
        strips = ()
        if mixer and any(key in tracks for key in mixer):
            strips = tuple(Strip(**mixer.get(self.ids[t.index], {"enabled": False}))
                           for t in plan.choices("audio"))
        return replace(plan, tracks=tuple(tracks[self.ids[t.index]] for t in plan.tracks if t.selectable),
                       reference=ref, display=view, audio=audio, inset=inset, mixer=strips)

    def settings(self, plan):
        insets = []
        if plan.inset:
            options = asdict(plan.inset)
            del options["track"]
            insets.append(dict(clipId=self.ids[plan.inset.track.index], options=options))
        mixer = {self.ids[t.index]: asdict(strip)
                 for t, strip in zip(plan.choices("audio"), plan.mixer)}
        return dict(large=self.ids[plan.display.index], insets=insets, mixer=mixer,
                    audio=self.ids[plan.audio.index] if plan.audio else "")

    def applied(self, plan):
        self.updated.emit(self.settings(plan))


class PreviewBackend(MpvBackend):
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

    def open(self, project, cache, seconds):
        if self.ready:
            self.seek(seconds)
            return
        self.cache = cache
        self.pending_seek = seconds
        self.heading.setText("プレビュー  ·  読み込み中")
        self.lock()
        self.startup.start()
        adapter = Adapter(dict(mapping=cache.mapping, main=project.main, audio=project.default_audio,
                               preview=project.preview))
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
        if not player._player_initialized or not player._controller.load_file(
                cache.folder / "preview.mkv", autoplay=False):
            self.fail(player.statusBar().currentMessage())
            return

    def check_startup(self):
        # A missing FILE_LOADED event must not permanently disable the editor.
        if not self.player.channels.backend.ready():
            self.fail("プレビュー用の動画を読み込めませんでした。")

    def applied(self, state):
        if self.ready:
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
        if self.locked:
            self.pending_seek = seconds
        elif self.ready:
            self.player._controller.seek_absolute(seconds)

    def fail(self, reason):
        self.dispose(clear=True)
        self.heading.setText("プレビュー  ·  読み込み失敗")
        self.message.emit(reason or "プレビューを開始できません。")

    def dispose(self, *, clear=False):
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
