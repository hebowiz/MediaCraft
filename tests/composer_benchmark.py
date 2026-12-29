"""Run explicitly in its own process. The recording paths are never printed."""
from dataclasses import replace
import json
import os
from pathlib import Path
from statistics import mean, median
from time import perf_counter

from PySide6.QtCore import QTimer
from PySide6.QtWidgets import QMessageBox

from mediacraft.chapters.model import MS, SECOND
from test_composer_direct import editor


def test_profile(editor, qtbot, tmp_path, monkeypatch):
    import psutil

    w = editor
    monkeypatch.setattr(QMessageBox, "warning", lambda *args: None)
    paths = [Path(os.environ[k]).resolve(strict=True) for k in ("CAMERA_A", "CAMERA_B")]
    count = int(os.getenv("REPEATS", "100"))
    target = float(os.environ["TARGET_SECONDS"])
    proc = psutil.Process()
    print("PID", proc.pid, flush=True)
    ticks = []
    heartbeat = QTimer(w, interval=16)
    heartbeat.timeout.connect(lambda: ticks.append(perf_counter()))
    heartbeat.start()

    def wait(predicate):
        deadline = perf_counter() + 30
        while not predicate():
            assert perf_counter() < deadline, w.status.text()
            qtbot.wait(5)

    def sample():
        io, cpu = proc.io_counters(), proc.cpu_times()
        return perf_counter(), io.read_bytes, io.write_bytes, cpu.user + cpu.system

    def report(stage, start, samples=None):
        dt, read, written, cpu = [x-y for x, y in zip(sample(), start)]
        row = dict(stage=stage, ms=dt*1000, read=read, written=written, cpu=cpu/dt*100,
                   rss_mib=proc.memory_info().rss/2**20,
                   max_tick_ms=max([0]+[1000*(b-a) for a, b in zip(ticks, ticks[1:])]))
        if samples:
            row.update(count=len(samples), mean=mean(samples), median=median(samples),
                       p95=sorted(samples)[(95*len(samples)-1)//100], maximum=max(samples))
        print(json.dumps(row), flush=True)
        ticks.clear()

    start = sample()
    w.add(paths)
    wait(lambda: not w.jobs.busy)
    report("add", start)
    p = w.project
    assert len(p.active) == 4 and p.clips[2].track.kind == "video"
    key = p.clips[2].clip_id
    state = dict(large=p.main, audio=p.default_audio,
                 insets=[dict(clipId=key, options={"corner": "tl"})],
                 mixer={c.clip_id: dict(enabled=True) for c in p.active if c.track.kind == "audio"})
    w.change(replace(p, preview=state))
    assert w.write(tmp_path / "edit.mcproj")
    start = sample()
    w.read(tmp_path / "edit.mcproj")
    wait(lambda: not w.jobs.busy)
    assert not w.issues
    report("open", start)
    p, pane = w.project, w.preview
    w.seek(round(target * SECOND))
    start = sample()
    w.refresh()
    wait(lambda: not pane.locked)
    assert pane.ready, w.status.text()
    backend = pane.player.channels.backend
    backend._player.mute = True
    wait(lambda: backend.settled_position() == target)
    print("temp", sum(x.stat().st_size for x in pane.cache.folder.iterdir()))
    report("preview", start)
    for seconds in (target+1, target):
        start = sample()
        w.seek(round(seconds * SECOND))
        wait(lambda: backend.settled_position() == seconds)
        report("seek", start)
    for step in (1, -1):
        last = backend.position()
        start = sample()
        backend.frame_step(step)
        wait(lambda: backend.settled_position() is not None and (backend.position()-last)*step > 0)
        report("frame", start)

    for rapid in (True, False):
        times = []
        start = sample()
        for i in range(count):
            at = perf_counter()
            w.change(p.move(key, (-1)**i * (1+i%20) * MS, True))
            if rapid:
                wait(lambda: not pane.decoding and not pane.update_timer.isActive()
                     and pane.comparison.pts is not None)
            else:
                wait(lambda: pane.desired is None)
                assert pane.ready and pane.cache.project == w.project, w.status.text()
            assert backend.settled_position() == target
            times.append((perf_counter()-at)*1000)
        report("rapid" if rapid else "adjust", start, times)
        wait(lambda: pane.desired is None)
        assert pane.ready and pane.cache.project == w.project
    for i in range(20):
        w.drag_preview(key, i*MS)
        qtbot.wait(12)
    start = sample()
    w.move_clip(key, 123*MS)
    wait(lambda: pane.desired is None)
    assert pane.ready and pane.cache.project.clip(key).offset == 123*MS
    report("release", start)
    w.new()
    heartbeat.stop()
