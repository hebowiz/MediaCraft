"""Phase 7 only. Attach explicitly to a player with a verified MKV package."""
from dataclasses import dataclass
from time import monotonic

from PySide6.QtCore import QObject, QTimer, Signal

from mediacraft.player.playback_state import PlaybackState
from .worker import PlaybackWorker


@dataclass
class Route:
    kind: str
    uid: str
    device: str | None = None
    volume: int = 100
    mute: bool = True
    mix: tuple[str, ...] = ()


class PlaybackCoordinator(QObject):
    drained = Signal()

    def __init__(self, window):
        super().__init__(window)
        self.channels = window.channels
        self.player = player = window._controller
        self.workers = {}
        self.suspended = self.closing = False
        self.previous = None
        self.timer = QTimer(self, interval=30)
        self.timer.timeout.connect(self.tick)
        player.file_changed.connect(self.file_changed)
        player.seek_started.connect(self.invalidate)
        player.playback_changed.connect(self.invalidate)
        player.state_changed.connect(self.state_changed)
        self.timer.start()

    def add(self, key, route):
        if key in self.workers or self.closing or self.suspended:
            raise ValueError("Cannot add output")
        w = PlaybackWorker(self, key, route.kind)
        self.workers[key] = w
        w.route = route
        w.source = w.last = None
        w.poll_at = 0
        w.ended.connect(lambda: self.remove(w))
        return w

    def remove(self, w):
        self.workers.pop(w.worker_id, None)
        w.deleteLater()
        if not self.workers:
            self.drained.emit()

    def file_changed(self, *_):
        self.previous = None
        for w in self.workers.values():
            w.release()
            w.source = w.last = None

    def invalidate(self, *_):
        for w in self.workers.values():
            w.last = None

    def state_changed(self, state):
        if state in (PlaybackState.NO_MEDIA, PlaybackState.ERROR):
            self.file_changed()
        elif state in (PlaybackState.STOPPED, PlaybackState.ENDED):
            for w in self.workers.values():
                if w.snapshot.get("ready"):
                    w.submit("stop")
                w.last = None

    def release(self):
        self.suspended = True
        self.file_changed()

    def released(self):
        return all(not w.closing and not w.pending and not w.queue and w.snapshot.get("released")
                   for w in self.workers.values())

    def resume(self):
        self.suspended = False

    def shutdown(self):
        self.closing = True
        self.timer.stop()
        for w in list(self.workers.values()):
            w.shutdown()

    def tick(self):
        c, player = self.channels, self.player
        if not self.workers or self.suspended or self.closing or not c.available():
            return
        plan = c.plan
        if (not c.package or not plan or not plan.reference or not player.current_file
                or player.state in (PlaybackState.NO_MEDIA, PlaybackState.ERROR)):
            return
        pos = player.backend.settled_position()
        if pos is None:
            return
        # Includes native A-B wraps that don't issue a PlayerController seek.
        if self.previous is not None and pos < self.previous - .001:
            self.invalidate()
        self.previous = pos
        playing = not player.backend.is_paused()
        reference = c.package.numbers[plan.reference.number]
        for w in list(self.workers.values()):
            if not w.snapshot or w.closing or w.queue or w.pending:
                continue
            route = w.route
            if w.source != (player.current_file, reference, route.device):
                if not w.snapshot["released"]:
                    w.release()
                    continue
                if route.uid not in c.package.tracks:
                    continue  # Never silently substitute a track on file change.
                w.source = player.current_file, reference, route.device
                if route.kind == "audio":
                    w.submit("set_output_device", device=route.device)
                    w.submit("set_volume", volume=route.volume)
                    w.submit("set_mute", mute=route.mute)
                w.submit("load", path=str(player.current_file), identity=c.package.identity,
                         referenceUid=reference, trackUid=route.uid, mix=route.mix)
                w.last = None
                w.mix = route.mix
                continue
            if not w.snapshot["ready"]:
                continue
            if route.uid != w.snapshot["trackUid"] or w.mix != route.mix:
                w.submit("select_track", trackUid=route.uid, mix=route.mix)
                w.mix = route.mix
                w.last = None
                continue
            if player.speed != w.snapshot["speed"]:
                w.submit("set_speed", speed=player.speed)
            start, end = w.snapshot["bounds"]
            inside = start <= pos < end and player.state != PlaybackState.ENDED
            target = inside, playing, None if playing else pos
            if target != w.last:
                if inside:
                    if not playing:
                        w.submit("pause")
                    w.submit("seek", position=pos)
                    if playing:
                        w.submit("play")
                else:
                    w.submit("stop")
                w.last = target
            elif monotonic() >= w.poll_at:
                w.poll_at = monotonic() + .2
                w.submit("get_state")


class OutputSession:
    """Opt-in MainWindow mixin. Join the existing reader barrier for both saves."""

    def release_chapter_readers(self):
        self.outputs.release()
        super().release_chapter_readers()

    def chapter_readers_idle(self):
        return self.outputs.released() and super().chapter_readers_idle()

    def resume_chapter_readers(self, path):
        super().resume_chapter_readers(path)
        self.outputs.resume()

    def closeEvent(self, event):
        if self.outputs.workers and not self.chapters.session:
            event.ignore()
            if not self.outputs.closing:
                self.outputs.drained.connect(self.close)
                self.outputs.shutdown()
            return
        super().closeEvent(event)
