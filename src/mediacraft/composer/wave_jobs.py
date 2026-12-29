"""Single cancellable worker for visible waveform tiles. No Qt access on the worker."""
from mediacraft import telemetry
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor
import logging
from itertools import islice
from pathlib import Path
import sqlite3
from threading import Event

from PySide6.QtCore import QObject, QStandardPaths, QTimer, Signal

from mediacraft.composer import waveform
from mediacraft.composer.waveform import Audio, Cache, BINS, CHUNK, resolution


MEMORY_LIMIT = 24 * 1024**2
log = logging.getLogger(__name__)


def changed_sources(audio, failed):
    errors = {}
    for key, a in audio.items():
        if key not in failed:
            try:
                a.source.check()
            except ValueError as exc:
                errors[key] = str(exc)
    return errors


@telemetry.trace("composer.wave")
def load(cache, audio, requests, cancel):
    """Read up to 64 hits or generate one tile, then yield to the latest viewport."""
    result = {}
    db = None
    try:
        try:
            db = cache.open()
        except (OSError, sqlite3.Error):
            log.warning("Waveform cache unavailable", exc_info=True)
        for item in requests:
            if cancel.is_set():
                break
            key, tile, step = item
            a = audio[key]
            try:
                a.source.check()
                data = None
                if db:
                    try:
                        with db:
                            data = cache.read(db, key, tile, step)
                    except sqlite3.Error:
                        log.warning("Waveform read failed", exc_info=True)
                if data is None:
                    if result:
                        break
                    raw = waveform.decode(a, tile, cancel)
                    if raw is None or cancel.is_set():
                        break
                    a.source.check()
                    if db:
                        try:
                            with db:
                                cache.write(db, key, tile, raw)
                        except sqlite3.Error:
                            log.warning("Waveform write failed", exc_info=True)
                    data = waveform.reduce_peaks(raw, step)
                if len(data) not in (BINS*4 // step, BINS*8 // step):
                    raise ValueError("波形キャッシュのサイズが不正です。")
                result[item] = data
            except Exception as exc:
                log.warning("Waveform generation failed", exc_info=True)
                result[item] = exc
                break
    finally:
        if db:
            db.close()
    return result


class Waves(QObject):
    message = Signal(str)
    updated = Signal()

    def __init__(self, timeline):
        super().__init__(timeline)
        self.view = timeline
        self.enabled = False
        self.busy = lambda: False
        self.cache = Cache(Path(QStandardPaths.writableLocation(QStandardPaths.StandardLocation.CacheLocation)))
        self.pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="waveform")
        self.cancel = Event()
        self.future = None
        self.clearing = False
        self.closed = False
        self.keys = {}
        self.audio = {}
        self.failed = set()
        self.memory = OrderedDict()
        self.size = 0
        self.pending = {}
        self.checking = None
        self.timer = QTimer(self, singleShot=True)
        self.timer.timeout.connect(self.tick)
        self.debounce = QTimer(self, singleShot=True, interval=70)
        self.debounce.timeout.connect(self.request)
        self.watch = QTimer(self, interval=2000)
        self.watch.timeout.connect(self.check_sources)

    def sync(self, project, issues):
        audio, keys = {}, {}
        if self.enabled:
            for clip in project.clips:
                if clip.track.kind == "audio" and clip.source_id not in issues:
                    a = Audio(project.source(clip.source_id), clip.track)
                    key = a.key
                    audio[key] = a
                    keys[clip.clip_id] = key
        self.keys = keys
        if self.audio.keys() != audio.keys():
            self.cancel.set()
            self.pending.clear()
            self.failed.intersection_update(audio)
            self.updated.emit()
            for item in list(self.memory):
                if item[0] not in audio:
                    self.size -= len(self.memory.pop(item))
        self.audio = audio
        if audio:
            self.watch.start()
        else:
            self.watch.stop()
        self.changed()

    def check_sources(self):
        if self.checking is None and not self.closed:
            self.checking = self.pool.submit(changed_sources, self.audio, self.failed.copy())
            self.timer.start(30)

    def changed(self, *_):
        if self.audio and not self.closed:
            self.debounce.start()

    def request(self):
        v = self.view
        if not self.audio or self.closed:
            return
        if v.drag:
            self.changed()
            return
        step = resolution(v.scale)
        left, right = v.at(v.label), v.at(v.viewport().width())
        centre = v.cursor_ns if left <= v.cursor_ns < right else (left+right)//2
        targets = {}
        for i, clip in enumerate(v.project.clips):
            key = self.keys.get(clip.clip_id)
            if (not key or key in self.failed or v.y(i) >= v.viewport().height()
                    or v.y(i+1) <= v.ruler):
                continue
            first = max(0, left-clip.offset) // CHUNK
            last = (min(clip.track.duration, right-clip.offset)-1) // CHUNK
            focus = min(last, max(first, (centre-clip.offset)//CHUNK))
            for tile in range(max(first, focus-4096), min(last, focus+4096)+1):
                item = (key, tile, step)
                if item in self.memory:
                    self.memory.move_to_end(item)
                else:
                    targets[item] = min(targets.get(item, 8192), abs(tile-focus))
        self.pending = dict.fromkeys(sorted(targets, key=targets.get))
        if self.future and not self.clearing and self.current not in self.pending:
            self.cancel.set()
        self.timer.start(0)

    def tick(self):
        if self.closed:
            return
        if self.checking:
            if self.checking.done():
                for key, message in self.checking.result().items():
                    if key in self.audio:
                        self.failed.add(key)
                        self.message.emit(message)
                        self.view.viewport().update()
                        self.changed()
                self.checking = None
            else:
                self.timer.start(30)
        if self.future:
            if not self.future.done():
                self.timer.start(30)
                return
            done, self.future = self.future, None
            try:
                results = done.result()
                if self.clearing:
                    self.message.emit("波形キャッシュを削除しました。")
                elif not self.cancel.is_set():
                    for item, data in results.items():
                        self.pending.pop(item, None)
                        key = item[0]
                        if isinstance(data, Exception):
                            self.failed.add(key)
                            self.pending = {t: None for t in self.pending if t[0] != key}
                            self.message.emit(f"波形を表示できません。{data}")
                        elif key in self.audio and key not in self.failed:
                            self.memory[item] = data
                            self.size += len(data)
                            while self.size > MEMORY_LIMIT:
                                self.size -= len(self.memory.popitem(last=False)[1])
                    self.updated.emit()
                    self.view.viewport().update()
            except Exception as exc:
                self.pending.clear()
                self.message.emit(f"波形キャッシュの処理に失敗しました。{exc}")
            self.clearing = False
        if not self.pending or self.debounce.isActive():
            return
        if self.view.drag or self.busy():
            self.timer.start(200)
            return
        self.cancel = Event()
        self.current = next(iter(self.pending))
        self.future = self.pool.submit(load, self.cache, self.audio, list(islice(self.pending, 64)), self.cancel)
        self.timer.start(30)

    def clear(self):
        self.cancel.set()
        self.memory.clear()
        self.size = 0
        self.pending.clear()
        self.failed.clear()
        self.clearing = True
        self.future = self.pool.submit(self.cache.clear)
        self.timer.start(30)

    def shutdown(self):
        self.closed = True
        self.cancel.set()
        for timer in (self.timer, self.debounce, self.watch):
            timer.stop()
        self.pool.shutdown(wait=True)
