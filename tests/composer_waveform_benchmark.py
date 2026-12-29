"""Opt-in, two long recordings with one video and one stereo track each."""
from pathlib import Path
import os
from time import perf_counter

from PySide6.QtCore import QPoint, Qt, QTimer
from PySide6.QtWidgets import QMessageBox

from mediacraft.chapters.model import SECOND
from mediacraft.composer import waveform
from test_composer_direct import editor


def test_long(editor, qtbot, tmp_path, monkeypatch):
    import psutil

    w = editor
    paths = [Path(os.environ[name]) for name in ("CAMERA_A", "CAMERA_B")]
    target = int(os.environ["TARGET_SECONDS"])
    monkeypatch.setattr(QMessageBox, "warning", lambda *_: None)
    v = w.timeline
    waves = v.waves
    waves.cache = waveform.Cache(tmp_path)
    real_decode = waveform.decode
    decoded = []

    def measure(a, tile, cancel):
        decoded.append((a.key, tile))
        return real_decode(a, tile, cancel)

    monkeypatch.setattr(waveform, "decode", measure)
    proc = psutil.Process()
    ticks = []
    timer = QTimer(v, interval=16)
    timer.timeout.connect(lambda: ticks.append(perf_counter()))
    timer.start()

    def start():
        ticks.clear()
        ticks.append(perf_counter())
        return proc.io_counters()

    def report(label, previous):
        ticks.append(perf_counter())
        now = proc.io_counters()
        print(label, "ms", round((ticks[-1]-ticks[0])*1000, 2), "max tick ms",
              round(max(b-a for a, b in zip(ticks, ticks[1:]))*1000, 2),
              "read/write", now.read_bytes-previous.read_bytes, now.write_bytes-previous.write_bytes,
              "decodes", len(decoded), "memory", waves.size, flush=True)

    def complete():
        return bool(waves.memory) and not (waves.pending or waves.future or waves.debounce.isActive())

    w.wave_toggle.setChecked(True)
    w.wave_size.setCurrentIndex(0)
    w.splitters["vertical"].setSizes([430, 325])
    prev = start()
    w.add(paths)
    qtbot.waitUntil(lambda: not w.jobs.busy, timeout=15000)
    report("add", prev)
    assert len(w.project.clips) == 4
    w.seek(target * SECOND)
    v.zoom(140/v.scale)
    v.horizontalScrollBar().setValue(round((target+1)*v.scale)-500)
    qtbot.wait(40)
    assert v.y(4) <= v.viewport().height()
    prev = start()
    qtbot.waitUntil(complete, timeout=20000)
    assert not waves.failed and len({k for k, _ in decoded}) == 2
    report("visible", prev)
    print("cache bytes", waves.cache.path.stat().st_size)
    count = len(decoded)
    w.wave_toggle.setChecked(False)
    prev = start()
    w.wave_toggle.setChecked(True)
    qtbot.waitUntil(complete, timeout=10000)
    report("disk reuse", prev)
    assert len(decoded) == count
    w.group.setChecked(False)
    at = QPoint(v.x(target*SECOND), v.y(3)+38)
    prev = start()
    qtbot.mousePress(v.viewport(), Qt.MouseButton.LeftButton, pos=at)
    for i in range(1, 101):
        qtbot.mouseMove(v.viewport(), at+QPoint(i, 0))
        qtbot.wait(5)
    qtbot.mouseRelease(v.viewport(), Qt.MouseButton.LeftButton, pos=at+QPoint(100, 0))
    qtbot.waitUntil(complete, timeout=20000)
    report("drag", prev)
    assert w.project.clips[3].offset - w.project.clips[2].offset > SECOND//2
    assert len(decoded) == count
    prev = start()
    w.refresh()
    qtbot.waitUntil(lambda: not w.preview.locked, timeout=20000)
    assert w.preview.ready
    report("preview", prev)
    backend = w.preview.player.channels.backend
    backend._player.mute = True
    backend.play()
    qtbot.waitUntil(lambda: not backend.is_paused())
    v.horizontalScrollBar().setValue(v.horizontalScrollBar().value()+round(v.scale*90))
    qtbot.wait(400)
    assert waves.pending and len(decoded) == count
    backend.pause()
    qtbot.waitUntil(complete, timeout=20000)
    assert len(decoded) > count
    w.clear_waves()
    qtbot.waitUntil(lambda: not waves.clearing)
    assert not waves.memory and not w.wave_toggle.isChecked()
    print("cleared bytes", waves.cache.path.stat().st_size)
    for source in w.project.sources:
        source.check()
    timer.stop()
