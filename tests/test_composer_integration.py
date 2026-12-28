"""Opt-in, run alone on Windows. All inputs and edits are synthetic."""
from dataclasses import replace
import hashlib
import os
from pathlib import Path
import subprocess

import pytest
from PySide6.QtCore import QSettings, Qt
from PySide6.QtGui import QImage

from mediacraft.chapters.model import MS, SECOND
from mediacraft.composer import mux, project
from mediacraft.composer.model import Project
from mediacraft.composer.preview import Adapter, PreviewBackend, PreviewWindow
from multich_media import make_movie

TOOLS = os.getenv("MEDIACRAFT_TEST_COMPOSER")
pytestmark = pytest.mark.skipif(not TOOLS or os.name != "nt", reason="Windows Composer integration opt-in")


def run(*args):
    subprocess.run(["ffmpeg", "-v", "error", *args], check=True)


def test_timing_and_repeated_source(tmp_path):
    movie = make_movie(tmp_path, origin=2)
    before = hashlib.sha256(movie.read_bytes()).hexdigest()
    source = mux.inspect(movie, TOOLS)
    for off in (-400, 360):
        p = Project().add(source)
        p = p.move(p.clips[2].clip_id, off * MS, False)
        p = p.move(p.clips[3].clip_id, (off+100) * MS, False)
        preview = mux.generate(p, TOOLS)
        try:
            expected = [t + max(0, -off) for t in (0, 0, off, off+100)]
            observed = [int(r["startNs"]) / MS for r in preview.mapping]
            print("2V2A ms", expected, observed)
            assert expected == observed
        finally:
            preview.cleanup()
    p = p.add(mux.inspect(movie, TOOLS))
    p = p.rebase(p.clips[2].clip_id)
    p = p.set_clips(tuple(reversed(p.clips)))
    preview = mux.generate(p, TOOLS)
    assert len({r["uid"] for r in preview.mapping}) == 8
    assert [r["clipId"] for r in preview.mapping] == [c.clip_id for c in p.clips]
    preview.cleanup()
    assert hashlib.sha256(movie.read_bytes()).hexdigest() == before


def test_audio_delay_and_sources(tmp_path):
    f = tmp_path / "音声 付き.mkv"
    run("-f", "lavfi", "-i", "color=blue:s=320x180:r=25:d=4",
        "-f", "lavfi", "-i", "sine=r=48000:d=4", "-af", "asetpts=PTS+0.14/TB",
        "-c:v", "libx264", "-c:a", "libopus", f)
    wave = tmp_path / "単独 音声.wav"
    run("-f", "lavfi", "-i", "sine=r=48000:d=1", wave)
    p = Project().add(mux.inspect(f, TOOLS)).add(mux.inspect(wave, TOOLS))
    p = p.move(p.clips[-1].clip_id, -250*MS, True)
    preview = mux.generate(p, TOOLS)
    print("Opus waveform ms", p.clips[1].offset/MS, preview.mapping[1]["startNs"])
    assert int(preview.mapping[1]["startNs"]) == p.clips[1].offset + 250*MS
    preview.cleanup()


def test_preview_native(tmp_path, qtbot, monkeypatch):
    if folder := os.getenv("MEDIACRAFT_TEST_MPV"):
        monkeypatch.setattr("sys._MEIPASS", folder, raising=False)
    monkeypatch.setattr("mediacraft.app.settings.QSettings",
                        lambda: QSettings(str(tmp_path / "preview.ini"), QSettings.Format.IniFormat))
    f = make_movie(tmp_path, vfr=True, origin=2)
    g = tmp_path / "撮影 2.mkv"
    run("-f", "lavfi", "-i", "color=lime:s=320x180:r=20:d=4",
        "-f", "lavfi", "-i", "sine=r=48000:d=5", "-af", "asetpts=PTS+0.12/TB",
        "-c:v", "libx264", "-g", "20", "-c:a", "flac", "-output_ts_offset", "1.5", g)
    h = tmp_path / "音声のみ.wav"
    run("-f", "lavfi", "-i", "sine=r=48000:d=2", h)
    p = Project()
    for file in (f,g,h):
        p = p.add(mux.inspect(file, TOOLS))
    p = p.move(p.clips[4].clip_id, -400*MS, True)
    p = p.move(p.clips[6].clip_id, 680*MS, True)
    p = p.edit_chapter(1400*MS)
    p = p.set_clips([replace(c, name="同名", language="ja") for c in reversed(p.clips)])
    clips = p.clips
    state = dict(large=clips[2].clip_id, audio=p.default_audio,
                 insets=[dict(clipId=clips[4].clip_id, options={"percent":30})],
                 mixer={c.clip_id:dict(enabled=True, pan=-50) for c in clips if c.track.kind == "audio"})
    p = replace(p, preview=state)
    path = tmp_path / "確認 1.mcproj"
    project.save(p, path)
    assert project.load(path) == p
    cache = mux.generate(p, TOOLS)
    folder = cache.folder
    manifest = dict(path=str(folder / "preview.mkv"), mapping=cache.mapping, preview=p.preview,
                    main=p.main, audio=p.default_audio)
    adapter = Adapter(manifest)
    window = PreviewWindow(PreviewBackend(), preview=adapter)
    qtbot.addWidget(window)
    window.show()
    ctrl = window.channels
    backend = ctrl.backend
    wait = qtbot.waitUntil

    def seek(target, expected, small, large):
        window._controller.seek_absolute(target)
        wait(lambda: abs((backend.settled_position() or -1) - expected) < .041, timeout=10000)
        actual = backend.settled_position()
        print("seek T / first PTS / measured", target, expected, actual)
        assert actual == pytest.approx(expected, abs=.002)
        image = tmp_path / "preview.png"
        backend.save_screenshot(image)
        pix = QImage(str(image))
        assert small(pix.pixelColor(580, 310)) and large(pix.pixelColor(250, 50))

    try:
        wait(lambda: ctrl.plan is not None and len(window.chapters.model.items) == 2, timeout=15000)
        plan = ctrl.plan
        print("3V4A", [(c.offset/MS, int(row["startNs"])/MS) for c,row in zip(clips, cache.mapping)])
        assert plan.duration == pytest.approx(5.96)
        assert plan.offset == .4
        assert [c.start_ns for c in window.chapters.model.items] == [0, 1400*MS]
        assert not window.chapters.snapshot
        assert len({plan.reference.id, plan.display.id, plan.inset.track.id}) == 3
        assert len(plan.mixer) == 4 and all(t.enabled for t in plan.mixer)
        assert "amix=inputs=4" in backend._player.lavfi_complex
        ctrl.open()
        assert len(ctrl.dialog.strips) == 4 and ctrl.dialog.display.count() == 3
        ctrl.dialog.hide()
        green = lambda c: c.green() > 220
        blue = lambda c: c.blue() > 220
        seek(.4, .4, green, green)
        seek(1.38, 1.40, blue, green)
        seek(2.8, 2.8, blue, green)
        seek(3.10, 3.12, blue, green)
        assert backend.is_paused()
        window._controller.set_speed(1.25)
        window._controller.set_mute(True)
        from mediacraft.ui.pip import display_rect
        rect = display_rect(ctrl.pip.area(), plan.reference, plan.inset)
        qtbot.mouseDClick(window.video_widget, Qt.MouseButton.LeftButton, pos=rect.center().toPoint())
        wait(lambda: ctrl.plan.display == plan.inset.track, timeout=10000)
        assert ctrl.plan.reference == plan.reference and ctrl.plan.mixer == plan.mixer
        state = adapter.settings(ctrl.plan)
        assert state["large"] == clips[4].clip_id
        assert state["insets"][0]["clipId"] == clips[2].clip_id
        assert backend._player.speed == 1.25
        backend.play()
        wait(lambda: backend.position() > 3.3)
        backend.pause()
        assert backend.is_paused()
    finally:
        window.close()
        qtbot.wait(100)
        cache.cleanup()
    assert not folder.exists()
