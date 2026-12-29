"""Opt-in direct preview comparisons. Run in an isolated pytest process on Windows."""
from dataclasses import replace
import os
import subprocess
from threading import Event

import pytest
from PySide6.QtCore import QSettings
from PySide6.QtWidgets import QMessageBox

from mediacraft.chapters.model import MS, SECOND
from mediacraft.composer import mux, project
from mediacraft.composer.export import Destination
from mediacraft.composer.model import Project
from mediacraft.composer.window import Composer

TOOLS = os.getenv("MEDIACRAFT_TEST_COMPOSER")
pytestmark = pytest.mark.skipif(not TOOLS, reason="requires Windows, mkvmerge, FFmpeg and libmpv")


def cameras(folder, vfr=False):
    p = Project()
    for i, rate in enumerate((25, 20)):
        path = folder / f"カメラ, {i};.mkv"
        # Lossless time code: luminance increases by one per frame.
        src = f"nullsrc=s=320x180:r={rate}:d=6,geq=lum=20+N:cb=128:cr=128"
        if vfr and i:
            src += r",select=not(mod(n\,2))+not(mod(n\,5))"
        subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", src,
                        "-f", "lavfi", "-i", f"sine=f={440*(1+i)}:r=48000:d=6",
                        "-c:v", "libx264", "-qp", "0", "-g", "25", "-fps_mode", "vfr",
                        "-c:a", "flac", path], check=True)
        p = p.add(mux.inspect(path, TOOLS))
    state = dict(large=p.main, audio=p.default_audio,
                 insets=[dict(clipId=p.clips[2].clip_id, options={"corner":"tl"})],
                 mixer={c.clip_id: dict(enabled=True) for c in p.active if c.track.kind == "audio"})
    return replace(p, preview=state)


@pytest.fixture(scope="module")
def editor(qapp, tmp_path_factory):
    path = tmp_path_factory.mktemp("settings") / "direct.ini"
    def settings():
        return QSettings(str(path), QSettings.Format.IniFormat)
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr("mediacraft.app.settings.QSettings", settings)
        patch.setattr("mediacraft.composer.window.QSettings", settings)
        patch.setattr(QMessageBox, "question", lambda *args: QMessageBox.StandardButton.Discard)
        w = Composer(TOOLS)
        w.show()
        yield w
        assert w.close()


def test_light_and_identity(tmp_path, monkeypatch):
    p = cameras(tmp_path)
    old = project.encode(p, tmp_path)
    old["schemaVersion"] = 1
    for row in old["sources"]:
        for k in ("sample", "fileId", "container"):
            del row[k]
        for t in row["tracks"]:
            for k in ("number", "width", "height", "channels", "sample_rate"):
                del t[k]
    legacy = project.decode(old, tmp_path)
    with monkeypatch.context() as patch:
        patch.setattr(mux, "digest", lambda *args: pytest.fail("unexpected full hash"))
        s = mux.inspect(p.sources[0].path, TOOLS, light=True)
        mux.confirm_source(legacy.sources[0], TOOLS, Event())
        light = Project().add(s)
        assert not s.digest and not s.tracks[0].packets and s.tracks[0].width == 320
        path = tmp_path / "light.mcproj"
        project.save(light, path)
        assert project.load(path) == light
    detailed = mux.detailed_project(light, TOOLS, Event())
    assert detailed.sources[0].digest == p.sources[0].digest and detailed.main == light.main
    assert detailed.clips[0].track.signature == p.clips[0].track.signature
    data = bytearray(s.path.read_bytes())
    data[-1] ^= 1
    s.path.write_bytes(data)
    os.utime(s.path, ns=(s.modified, s.modified))
    with pytest.raises(ValueError):
        mux.confirm_source(s, TOOLS, Event())
    with pytest.raises(ValueError):
        mux.generate(legacy, TOOLS)


@pytest.mark.parametrize("vfr", [False, True])
def test_frames_and_export(editor, qtbot, tmp_path, vfr):
    w = editor
    p = cameras(tmp_path, vfr)
    w.replace_project(p, None, {})
    w.seek(2 * SECOND)
    w.refresh()
    pane = w.preview
    def wait(fn):
        qtbot.waitUntil(fn, timeout=15000)
    wait(lambda: not pane.locked)
    assert pane.ready, w.status.text()
    backend = pane.player.channels.backend
    wait(lambda: backend.settled_position() == 2)
    backend._player.mute = True

    def pixels():
        image = backend.still()
        return [image.pixelColor(x, 30).red() for x in (30, 220)]

    key = p.clips[2].clip_id
    before = pixels()
    for ms in (200, -200, 1, 400):
        w.change(p.move(key, ms * MS, True))
        wait(lambda: pane.desired is None)
        assert pane.ready, w.status.text()
        assert backend.settled_position() == 2 and backend.is_paused()
        observed = pixels()
        print("vfr / offset / pixels", vfr, ms, observed)
        assert before[1] == observed[1]
        if ms == 200:
            assert "setpts=" in backend._player.lavfi_complex
        if ms in (200, -200, 400):
            assert abs(observed[0] - round((20 + (2-ms/1000)*20 - 16)*255/219)) <= 2
    # Dragging compares the moving camera only. Esc restores the saved offset.
    serial = backend._requested_id
    w.drag_preview(key, 300*MS)
    wait(lambda: not pane.decoding and pane.comparison.pts is not None)
    assert pane.comparison.pts == 1700*MS and backend._requested_id == serial
    w.drag_preview("", 0)
    wait(lambda: pane.desired is None)
    assert pane.comparison.pts is None and w.project.clip(key).offset == 400*MS
    w.revert()
    wait(lambda: pane.desired is None)
    assert w.project.clip(key).offset == MS
    for ms in range(40):
        w.change(p.move(key, (200 + ms) * MS, False))
    wait(lambda: pane.desired is None)
    current = w.project
    assert pane.cache.project == current and current.clip(key).offset == 239*MS
    assert current.clips[3].offset == 0
    direct = pixels()
    serial = backend._requested_id
    renamed = current.set_clips([replace(c, name="同名", language="ja") for c in reversed(current.clips)])
    w.change(renamed.edit_chapter(SECOND))
    wait(lambda: pane.desired is None)
    assert backend._requested_id == serial and pixels() == direct
    assert backend.chapters()[1]["time"] == 1
    pane.dispose(clear=True)
    dest = tmp_path / "export.mkv"
    result = mux.generate(current, TOOLS, destination=Destination.inspect(current, dest))
    pane.open(current, Published(result), 2)
    wait(lambda: not pane.locked)
    assert pane.ready, w.status.text()
    wait(lambda: backend.settled_position() == 2)
    assert pixels() == direct
    w.new()


class Published:
    def __init__(self, result):
        self.mapping = result.mapping
        self.folder = result.path.parent
        result.path.rename(self.folder / "preview.mkv")

    def cleanup(self):
        pass

def test_audio_timing(tmp_path, monkeypatch):
    """Compare placement and frequency components before/after remux."""
    from mediacraft.composer.direct import Direct, timeline
    from mediacraft.composer.preview import PreviewBackend
    from test_channels_pcm import measure
    from time import monotonic, sleep

    monkeypatch.setenv("PATH", os.environ["MEDIACRAFT_TEST_MPV"] + os.pathsep + os.environ["PATH"])
    import mpv
    p = cameras(tmp_path)
    # Separate left/right channels make it possible to detect a missing delay.
    sound = [c for c in p.active if c.track.kind == "audio"]
    p.preview["mixer"][sound[0].clip_id]["pan"] = -100
    p.preview["mixer"][sound[1].clip_id]["pan"] = 100
    direct = Direct(p)
    backend = PreviewBackend()
    backend.direct = direct
    output = tmp_path / "mix.wav"
    engine = mpv.MPV(vo="null", ao="pcm", ao_pcm_file=str(output), audio_format="s16",
                     keep_open=True, pause=True, untimed=True)
    def record(path, filters):
        engine.lavfi_complex = filters
        with engine.prepare_and_wait_for_event("file-loaded", timeout=10):
            engine.command("loadfile", str(path))
        engine.pause = False
        deadline = monotonic() + 15
        while not engine.eof_reached:
            assert monotonic() < deadline
            sleep(.01)
        engine.command("stop")
        while not engine.idle_active:
            assert monotonic() < deadline
            sleep(.01)
        engine.pause = True
        raw = subprocess.check_output(["ffmpeg", "-v", "error", "-i", output, "-ar", "48000",
                                       "-ac", "2", "-f", "s16le", "-"])
        return [measure(raw, t) for t in (.05, .3, 1.5, 5.85)]
    try:
        with engine.prepare_and_wait_for_event("file-loaded", timeout=10):
            engine.command("loadfile", str(direct.path))
        plan = direct.plan(p, engine.track_list)
        engine.command("stop")
        for offset in (200, -200):
            q = p.move(sound[1].clip_id, offset * MS, False)
            # Test the live graph against both the new EDL and the published MKV.
            q = replace(q, preview=dict(q.preview, insets=[]))
            timed = replace(plan, inset=None)
            filters = backend._shifted_graph(timed, q)
            shifted = record(direct.path, filters)
            fresh = record(timeline(q, direct.keys), backend._shifted_graph(timed, p))
            dest = tmp_path / f"{offset}.mkv"
            mux.generate(q, TOOLS, destination=Destination.inspect(q, dest))
            # mpv starts the PCM output at the reference video (container time K).
            graph = backend._shifted_graph(timed, p).replace("[aid2]", "[aid1]").replace("[aid4]", "[aid2]")
            published = record(dest, graph)
            print("PCM", offset, shifted, fresh, published)
            for observed in (shifted, fresh, published):
                assert observed[0][3] < 5 if offset > 0 else observed[-1][3] < 5
                for row in observed[1:3]:
                    assert row[0] > 4000 and row[3] > 4000 and max(row[1:3]) < 5
            for a, b, c in zip(shifted, fresh, published):
                assert a == pytest.approx(b, abs=2)
                assert a == pytest.approx(c, abs=2)
    finally:
        engine.terminate()
        direct.cleanup()

def test_live_and_switch(editor, qtbot, tmp_path, monkeypatch):
    w = editor
    p = cameras(tmp_path)
    w.replace_project(p, None, {})
    monkeypatch.setattr(mux, "generate", lambda *a, **kw: pytest.fail("unexpected remux"))
    monkeypatch.setattr(mux, "digest", lambda *a: pytest.fail("unexpected full hash"))
    w.refresh()
    pane = w.preview
    def wait(fn):
        qtbot.waitUntil(fn, timeout=15000)
    wait(lambda: not pane.locked)
    assert pane.ready, w.status.text()
    ctrl = pane.player.channels
    backend = ctrl.backend
    backend._player.mute = True
    w.seek(2*SECOND)
    wait(lambda: backend.settled_position() == 2)
    player = pane.player._controller
    player.toggle_play_pause()
    wait(lambda: backend.position() > 2.1)
    w.table.selectRow(2)
    serial = backend._requested_id
    w.offset.stepUp()
    assert w.project.clips[2].offset == w.project.clips[3].offset == MS
    wait(lambda: pane.desired is None)
    assert pane.ready and not backend.is_paused(), w.status.text()
    assert backend._requested_id == serial
    player.toggle_play_pause()
    wait(backend.is_paused)
    w.reset()
    wait(lambda: pane.desired is None)
    assert w.project.clips[2].offset == 0 and pane.ready
    w.reference()
    wait(lambda: not pane.locked)
    assert pane.ready and w.project.main == p.clips[2].clip_id, w.status.text()
    assert pane.cache.ids[ctrl.plan.reference.index] == w.project.main
    w.new()
    wait(lambda: not pane.retired and backend.media_released())
