"""Coordinate the asynchronous write without sending a normal playlist load."""

from dataclasses import replace
from pathlib import Path
from time import monotonic

from PySide6.QtCore import QObject, QStandardPaths, QTimer

from mediacraft.chapters import service
from mediacraft.chapters.model import SECOND
from mediacraft.player.playback_state import PlaybackState


class SaveSession(QObject):
    def __init__(self, chapters, continuation):
        super().__init__(chapters)
        self.chapters = chapters
        self.window = chapters.window
        self.player = chapters.player
        self.backend = chapters.backend
        self.source = chapters.snapshot
        self.path = self.player.current_file
        self.items = chapters.model.items
        self.row = chapters.panel.listing.currentRow()
        self.continuation = continuation
        self.plan = None
        self.result = None
        self.restore_error = ""
        self.timer = QTimer(self)
        self.timer.setInterval(40)
        self.timer.timeout.connect(self._advance)

    def start(self):
        self.window.set_chapter_busy(True)
        self.player.suspend_refresh()
        self.chapters.render("保存前の確認中…")
        directory = QStandardPaths.writableLocation(QStandardPaths.StandardLocation.AppLocalDataLocation)
        if not directory:
            self.result = ValueError("復旧用フォルダーを取得できません。")
            self._finish()
            return
        self.prepare(Path(directory))

    def prepare(self, directory):
        root = directory / "chapter-recovery"
        self.chapters.worker(lambda: service.prepare(self.source, self.items, root), self._prepared)

    def validate_source(self):
        plan = self.window.channels.plan
        if (self.player.current_file != self.source.path
                or round(self.backend.duration() * SECOND) != self.source.duration):
            raise ValueError("保存対象の再生情報が一致しません。")
        if self.source.timeline:
            if not plan or self.backend.chapter_context(plan)[0] != self.source.timeline:
                raise ValueError("保存対象の基準映像が変わりました。")
        elif (plan and plan.reference) or not self.backend.zero_origin():
            raise ValueError("保存対象の再生情報が一致しません。")

    def commit(self):
        return service.commit(self.plan)

    def _prepared(self, result):
        if isinstance(result, Exception):
            self.result = result
            self._finish()
            return
        self.plan = result
        try:
            self.validate_source()
            self.tracks = self.backend.tracks()
            self.channels = self.window.channels.plan
            self.playing = not self.backend.is_paused() and not self.backend.has_ended()
            self.position = self.backend.settled_position()
            if self.position is None:
                raise ValueError("シーク完了後に保存してください。")
            if self.player.state is PlaybackState.ENDED:
                self.playing = False
        except Exception as exc:
            self.result = exc
            self._finish()
            return
        try:
            self.window.release_chapter_readers()
            self.backend.clear_media()
            self._wait("release")
        except Exception as exc:
            self._written(exc)

    def _wait(self, phase):
        self.phase = phase
        self.deadline = monotonic() + 15
        self.timer.start()

    def _advance(self):
        try:
            if monotonic() > self.deadline:
                raise TimeoutError("ファイルの解放を確認できません。" if self.phase == "release"
                                   else "再読み込みまたはシークが完了しませんでした。")
            if self.phase == "release":
                if self.backend.media_released() and self.window.chapter_readers_idle():
                    self.timer.stop()
                    self.chapters.render("MKVに書き込み・検証中…")
                    self.released()
                return
            position = self.backend.settled_position()
            if not self.backend.ready() or position is None:
                return
            if self.phase == "load" and self.channels:
                self.timer.stop()
                self.chapters.worker(lambda: self.backend.apply_channels(self.channels), self._configured)
                return
            if self.phase in ("load", "configured"):
                self.backend.restore_tracks(self.tracks)
                self.backend.set_speed(self.player.speed)
                self.backend.set_volume(self.player.volume)
                self.backend.set_mute(self.player.muted)
                repeat = self.window._ab_repeat_controller
                if repeat.enabled:
                    self.backend.set_ab_loop(repeat.point_a, repeat.point_b)
                self._wait("tracks")
                return
            if self.phase == "tracks":
                self.backend.seek_absolute(self.position)
                self._wait("seek")
                return
            if abs(position - self.position) > .001:
                raise ValueError(f"復元位置が一致しません。要求 {self.position:.6f} 秒、実測 {position:.6f} 秒")
            if self.backend.tracks() != self.tracks:
                raise ValueError("音声・字幕・映像の選択を復元できません。")
            if self.playing:
                self.backend.play()
            elif not self.backend.is_paused():
                self.backend.pause()
            self.timer.stop()
        except Exception as exc:
            self.timer.stop()
            if self.phase == "release":
                self._written(exc)
                return
            self.restore_error = str(exc)
        self._finish()

    def released(self):
        self.chapters.worker(self.commit, self._written)

    def _configured(self, error):
        if error:
            self.restore_error = str(error)
            self._finish()
        else:
            self._wait("configured")

    def record(self, result):
        ctrl = self.window.channels
        if isinstance(result, service.Saved):
            self.chapters.snapshot = result.snapshot
            self.player.package_identity = result.snapshot.identity
            self.chapters.model.saved = self.items
            if ctrl.package and ctrl.package.identity == self.source.identity:
                ctrl.package = replace(ctrl.package, identity=result.snapshot.identity)
        elif isinstance(result, service.WriteUnknown):
            self.chapters.unknown = True
            ctrl.package = None

    def _written(self, result):
        self.result = result
        self.record(result)
        self.chapters.render("再生位置を復元中…")
        try:
            self.backend.load(self.path, autoplay=False)
            self._wait("load")
        except Exception as exc:
            self.restore_error = str(exc)
            self._finish()

    def _finish(self):
        if self.plan and not self.restore_error:
            self.window.resume_chapter_readers(self.path)
        if self.restore_error and self.window.outputs:
            for worker in list(self.window.outputs.workers.values()):
                worker.fail("保存後の再生を復元できません。" + self.restore_error)
            self.window.outputs.resume()
        self.player.resume_refresh(self.restore_error)
        self.finished()
        self.deleteLater()

    def finished(self):
        self.chapters.finished(self)
