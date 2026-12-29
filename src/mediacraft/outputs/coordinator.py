"""Coordinate independent outputs on the settled main-video timeline."""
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
    changed = Signal()
    failed = Signal(str, str)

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
        player.playback_changed.connect(self.playback)
        player.state_changed.connect(self.state_changed)
        self.seek_count = 0

    def add(self, key, route):
        if key in self.workers or self.closing or self.suspended:
            raise ValueError("Cannot add output")
        w = PlaybackWorker(self, key, route.kind)
        self.workers[key] = w
        used = {x.slot for x in self.workers.values() if x is not w and x.kind == route.kind}
        w.slot = next(i for i in range(len(used)+1) if i not in used)
        w.route = route
        w.file = self.player.current_file
        w.closing_changed.connect(self.changed)
        if not self.timer.isActive():
            self.timer.start()
        w.source = w.last = None
        w.poll_at = 0
        w.ended.connect(lambda: self.remove(w))
        self.changed.emit()
        return w

    def remove(self, w):
        self.workers.pop(w.worker_id, None)
        if w.failure and w.file == self.player.current_file and w.kind == "video":
            self.failed.emit(w.route.uid, w.failure)
        self.changed.emit()
        w.deleteLater()
        if not self.workers:
            self.timer.stop()
            self.drained.emit()

    def file_changed(self, *_):
        self.previous = None
        self.suspended = False
        self.close_all()

    def close_all(self):
        for w in list(self.workers.values()):
            w.shutdown()

    def invalidate(self, *_):
        for w in self.workers.values():
            w.last = None

    def playback(self, playing):
        # A paused output has already decoded the requested frame. Starting it
        # directly avoids repeating a potentially expensive 4K seek.
        for w in self.workers.values():
            if (playing and w.kind == "video" and w.last and w.last[:2] == (True, False)
                    and w.snapshot.get("playbackState") == "paused" and not w.queue
                    and (not w.pending or w.pending[0] == "get_state")
                    and self.player.backend.seek_count == self.seek_count):
                w.last = True, True, None
                w.submit("play")
            else:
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
        self.previous = None
        for w in self.workers.values():
            w.release()
            w.source = w.last = None

    def released(self):
        return all(not w.closing and not w.pending and not w.queue and w.snapshot.get("released")
                   for w in self.workers.values())

    def resume(self):
        self.suspended = False

    def shutdown(self):
        self.closing = True
        self.timer.stop()
        self.close_all()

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
        # A short native loop may wrap even if consecutive samples increase.
        if player.backend.seek_count != self.seek_count or (
                self.previous is not None and pos < self.previous - .001):
            self.seek_count = player.backend.seek_count
            self.invalidate()
        self.previous = pos
        playing = not player.backend.is_paused()
        reference = c.package.numbers[plan.reference.number]
        for w in list(self.workers.values()):
            if not w.snapshot or w.closing or w.queue or w.pending:
                continue
            route = w.route
            delay = plan.delay(c.video_uids.get(route.uid)) if route.kind == "video" else 0
            source = player.current_file, reference, route.device, delay
            if w.source != source:
                if not w.snapshot["released"]:
                    w.release()
                    continue
                if not route.uid:
                    continue  # The audio probe enumerates endpoints before choosing a track.
                if route.uid not in c.package.tracks:
                    w.fail("出力先のトラックが見つかりません。")
                    continue
                w.source = source
                if route.kind == "audio":
                    w.submit("set_output_device", device=route.device)
                    w.submit("set_volume", volume=route.volume)
                    w.submit("set_mute", mute=route.mute)
                w.submit("load", path=str(player.current_file), identity=c.package.identity,
                         referenceUid=reference, delayNs=delay, trackUid=route.uid, mix=route.mix,
                         slot=w.slot, screen=c.window.screen().name())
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
