from array import array
from contextlib import closing
from dataclasses import replace
import os
import subprocess
from threading import Event
import wave

import pytest
from PySide6.QtCore import QPoint, Qt

from mediacraft.chapters.model import MS, SECOND
from mediacraft.composer import mux, waveform
from mediacraft.composer.export import Destination
from mediacraft.composer.model import Project, Source, Track
from mediacraft.composer.timeline import Timeline
from mediacraft.composer.wave_jobs import load
from mediacraft.composer.waveform import Audio, Cache, BIN, BINS, COARSE, CHUNK, decode, reduce_peaks


def sample(folder, channels=2, rate=48000):
    path = folder / "pulse.wav"
    values = array("h", [0]) * (rate * channels)
    values[(rate//4+1)*channels] = 30123
    values[(rate//4+2)*channels] = -23456
    values[(rate//2+3)*channels + channels-1] = -31111
    with wave.open(str(path), "wb") as f:
        f.setparams((channels, 2, rate, 0, "NONE", ""))
        f.writeframes(values)
    stat = path.stat()
    t = Track("audio", 0, 0, 7, "pcm_s16le", 0, SECOND, 0, "", channels=channels, sample_rate=rate)
    return Audio(Source(path, stat.st_size, stat.st_mtime_ns, "", (t,)), t)


@pytest.mark.parametrize("channels,rate", [(1, 44100), (2, 48000), (6, 48000)])
def test_extrema_and_trimming(tmp_path, channels, rate):
    a = sample(tmp_path, channels, rate)
    raw = decode(a, 0, Event())
    lanes = 2 if channels == 2 else 1
    assert len(raw) == lanes * 4 * BINS
    for factor in (1, 4, COARSE, BINS):
        data = memoryview(reduce_peaks(raw, factor)).cast("h")
        left = data[:2*BINS//factor]
        assert max(left) == 30123 and min(left) == (-23456 if lanes == 2 else -31111)
        assert min(data) == -31111
        assert left[(500//factor)*2+1] == 30123
        if lanes == 2:
            assert data[len(left)+(1000//factor)*2] == -31111
    trimmed = replace(a, track=replace(a.track, start=300*MS, end=500*MS))
    assert not any(decode(trimmed, 0, Event()))
    cancel = Event()
    cancel.set()
    assert decode(a, 0, cancel) is None


def test_cache_reuse_bound_and_source_change(tmp_path, monkeypatch):
    a = sample(tmp_path)
    cache = Cache(tmp_path, 420000)
    item = (a.key, 0, 1)
    data = load(cache, {a.key: a}, [item], Event())[item]
    assert isinstance(data, bytes)
    monkeypatch.setattr(waveform, "decode", lambda *_: pytest.fail("unexpected decode"))
    for step in (1, 32, COARSE, BINS):
        key = a.key, 0, step
        assert load(cache, {a.key: a}, [key], Event())[key] == reduce_peaks(data, step)
    assert replace(a, track=replace(a.track, index=2)).key != a.key
    assert replace(a, source=replace(a.source, sample="new")).key != a.key
    a.source.path.write_bytes(b"modified")
    assert isinstance(load(cache, {a.key: a}, [item], Event())[item], ValueError)
    with closing(cache.open()) as db:
        with db:
            cache.write(db, a.key, 1, data)
        assert not cache.read(db, a.key, 0, 1)
        assert cache.read(db, a.key, 1, 1) == data
    assert cache.path.stat().st_size <= cache.limit
    cache.clear()
    with closing(cache.open()) as db:
        assert not cache.read(db, a.key, 1, 1)


def test_lane_drag_zoom_and_stale_work(qtbot, tmp_path, monkeypatch):
    a = sample(tmp_path)
    project = Project().add(a.source)
    view = Timeline()
    qtbot.addWidget(view)
    view.resize(900, 245)
    view.show()
    waves = view.waves
    waves.cache = Cache(tmp_path)
    calls = []
    def measured(*args):
        calls.append(args[1])
        return decode(*args)
    monkeypatch.setattr(waveform, "decode", measured)
    view.set_project(project, True)
    view.waveform_options(True, 92)
    view.moved.connect(lambda key, ns: view.set_project(project.move(key, ns, False)))
    try:
        qtbot.waitUntil(lambda: bool(waves.memory))
        assert view.y(1)-view.y(0) == 92
        def peak(ns):
            image = view.viewport().grab().toImage()
            return any(image.pixelColor(view.x(ns)+dx, view.y(0)+30).name() == "#97f2d5"
                       for dx in (-1, 0, 1))
        assert peak(250*MS)
        v = view.viewport()
        start = QPoint(view.x(300*MS), view.y(0)+45)
        qtbot.mousePress(v, Qt.MouseButton.LeftButton, pos=start)
        for x in range(1, 41):
            qtbot.mouseMove(v, start+QPoint(x, 0))
        assert peak(250*MS+view.drag[2]) and not peak(250*MS)
        qtbot.mouseRelease(v, Qt.MouseButton.LeftButton, pos=start+QPoint(40, 0))
        assert view.project.clips[0].offset > 0
        view.zoom(4)
        view.waveform_options(True, 138)
        qtbot.waitUntil(lambda: len(waves.memory) == 2)
        assert calls == [0] and view.y(1)-view.y(0) == 138
        a.source.path.write_bytes(b"changed")
        waves.check_sources()
        qtbot.waitUntil(lambda: a.key in waves.failed)
        view.waveform_options(False, 92)
        assert not waves.memory and view.y(1)-view.y(0) == 39
    finally:
        waves.shutdown()


TOOLS = os.getenv("MEDIACRAFT_TEST_COMPOSER")


@pytest.mark.skipif(not TOOLS, reason="requires MKVToolNix and ffmpeg")
@pytest.mark.parametrize("codec", ["aac", "libopus", "flac", "pcm_s16le"])
def test_pulse_after_seek_and_export(tmp_path, codec):
    path = tmp_path / "delayed.mkv"
    src = r"aevalsrc=0.8*eq(n\,24000)+0.8*eq(n\,816000)|-0.8*eq(n\,36000):s=48000:d=18"
    subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "color=s=96x64:r=10:d=20",
                    "-itsoffset", "0.300", "-f", "lavfi", "-i", src, "-c:v", "libx264",
                    "-g", "20", "-c:a", codec, path], check=True)
    p = Project().add(mux.inspect(path, TOOLS))
    c = p.clips[1]
    assert c.offset > 250*MS
    p = p.move(c.clip_id, c.offset+123*MS, False)
    assert p.clips[0].offset == 0
    def peaks(project):
        clip = project.clips[1]
        a = Audio(project.sources[0], clip.track)
        result = []
        for number, channel in [(0, 0), (0, 1), (1, 0)]:
            data = memoryview(decode(a, number, Event())).cast("h")
            lane = data[channel*BINS*2:(channel+1)*BINS*2]
            level = max(map(abs, lane))
            assert level > 5000
            n = next(i//2 for i, x in enumerate(lane) if abs(x) == level)
            result.append(clip.offset + number*CHUNK + n*BIN)
        return result
    before = peaks(p)
    print(codec, c.offset, before)
    for got, ms in zip(before, (923, 1173, 17423)):
        assert abs(got - ms*MS) <= MS
    dest = tmp_path / "out.mkv"
    mux.generate(p, TOOLS, destination=Destination.inspect(p, dest))
    after = peaks(Project().add(mux.inspect(dest, TOOLS)))
    print(codec, "export", after)
    assert after == before


def test_stale_tile_discarded_and_duplicate_audio_shared(qtbot, tmp_path, monkeypatch):
    a = sample(tmp_path)
    view = Timeline()
    qtbot.addWidget(view)
    view.resize(850, 340)
    view.show()
    waves = view.waves
    waves.cache = Cache(tmp_path)
    started, release = Event(), Event()
    calls = []

    def delayed(a, tile, cancel):
        calls.append(tile)
        if len(calls) == 1:
            started.set()
            release.wait(3)
            return bytes(8 * BINS)
        return decode(a, tile, cancel)

    monkeypatch.setattr(waveform, "decode", delayed)
    second = replace(a.source, source_id="second")
    p = Project().add(a.source).add(second)
    try:
        view.set_project(p, True)
        view.waveform_options(True, 92)
        qtbot.waitUntil(started.is_set)
        view.set_project(Project())
        release.set()
        qtbot.waitUntil(lambda: waves.future is None)
        assert not waves.memory and not waves.audio
        view.set_project(p, True)
        qtbot.waitUntil(lambda: bool(waves.memory))
        assert len(waves.keys) == 2 and len(waves.memory) == 1
        assert any(next(iter(waves.memory.values())))
        mix = {p.clips[0].clip_id: dict(gain=-6, pan=-30, mute=True, solo=True)}
        view.set_project(replace(p, preview={"mixer": mix}))
        qtbot.waitUntil(lambda: not waves.debounce.isActive())
        assert not waves.pending and not waves.future and calls == [0, 0]
        view.waveform_options(False, 70)
        waves.clear()
        qtbot.waitUntil(lambda: not waves.clearing)
        with closing(waves.cache.open()) as db:
            assert not db.execute("SELECT count(*) FROM peaks").fetchone()[0]
    finally:
        release.set()
        waves.shutdown()


def test_lacing_and_gaps():
    clock = waveform.SampleClock(0, 48000)
    for i in range(8):
        assert clock.position(21*i*MS, MS, 1024, 100) == round(i*1024*SECOND/48000)
    assert clock.position(300*MS, MS, 1024, 200) == 300*MS
