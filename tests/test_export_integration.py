"""Run alone with MEDIACRAFT_TEST_MKVTOOLNIX, MEDIACRAFT_TEST_MPV and FFmpeg."""
from dataclasses import replace
from threading import Event

import pytest

from mediacraft.chapters.model import MS, SECOND
from mediacraft.composer import mux
from mediacraft.composer.export import Destination
from mediacraft.composer.model import Project
from mediacraft.player.channels import Inset, Strip, identify, probe
from multich_media import make_movie
from test_chapter_integration import TOOLS, player, pytestmark, run


def create(path, codec="flac", length=5, fps=25):
    run("ffmpeg", "-v", "error", "-f", "lavfi", "-i", f"color=green:s=160x90:r={fps}:d={length}",
        "-f", "lavfi", "-i", f"anullsrc=r=48000:cl=mono:d={length+1}",
        "-c:v", "libx264", "-preset", "ultrafast", "-g", str(fps), "-c:a", codec, path)
    return mux.inspect(path, TOOLS)


def export(p, path, **kwargs):
    return mux.generate(p, TOOLS, destination=Destination.inspect(p, path), **kwargs)


def test_repeated_vfr_export_and_failure(tmp_path, monkeypatch):
    source = make_movie(tmp_path, vfr=True, origin=2)
    p = Project().add(mux.inspect(source, TOOLS)).add(mux.inspect(source, TOOLS))
    p = p.move(p.clips[4].clip_id, -400*MS, True)
    p = p.set_clips([replace(c, name="同名", language="jpn", enabled=i != 3)
                     for i,c in enumerate(reversed(p.clips))])
    path = tmp_path / "正式 テスト.mkv"
    path.write_bytes(b"previous")
    preview = mux.generate(p, TOOLS)
    try:
        target = Destination.inspect(p, path)
        with pytest.raises(ValueError, match="上書き"):
            mux.generate(p, TOOLS, destination=target)
        for phase in (20, 80, 95):
            stop = Event()
            with pytest.raises(mux.Cancelled):
                export(p, path, overwrite=True, cancel=stop,
                       progress=lambda n: stop.set() if n == phase else None)
            assert path.read_bytes() == b"previous"
        with monkeypatch.context() as patch:
            original = mux.run
            def fail(args, *params):
                if len(args) == 2 and str(args[1]).startswith("@"):
                    return original([args[0], "--invalid-option-test"], *params)
                return original(args, *params)
            patch.setattr(mux, "run", fail)
            with pytest.raises(ValueError, match="終了コード"):
                export(p, path, overwrite=True)
        assert path.read_bytes() == b"previous"
        result = export(p, path, overwrite=True)
        assert result.timestamps == sum(c.track.packets for c in p.active)
        assert [m["clipId"] for m in result.mapping] == [c.clip_id for c in p.active]
        assert len({m["uid"] for m in result.mapping}) == 7
        assert (preview.folder / "preview.mkv").is_file()
        assert not list(tmp_path.glob("MediaCraft-Composer-*"))
        assert mux.inspect(path, TOOLS).chapters == ()
    finally:
        preview.cleanup()


def test_late_tracks_after_20000(tmp_path):
    base = create(tmp_path / "base.mkv", length=342, fps=60)
    late = create(tmp_path / "late.mkv")
    p = Project().add(base).add(late)
    p = p.move(p.clips[2].clip_id, 335*SECOND, True)
    out = tmp_path / "long.mkv"
    export(p, out)
    tracks = identify([{"type":c.track.kind, "codec":c.track.codec, "ff-index":i, "id":i//2+1,
                        "demux-w":160, "demux-h":90} for i,c in enumerate(p.active)])
    cancel = Event()
    plan = probe(out, tracks, 0, cancel)
    # Matroska milliseconds can round the last 1/60 s frame down to 16 ms.
    assert plan.duration == pytest.approx(342, abs=.002)
    assert plan.tracks[2].start == plan.tracks[3].start == 335*SECOND
    cancel.set()
    assert probe(out, tracks, 0, cancel) is None


def test_source_changed_during_export(tmp_path):
    source = create(tmp_path / "changed.mkv")
    p = Project().add(source)
    path = tmp_path / "previous.mkv"
    path.write_bytes(b"previous")
    def alter(n):
        if n == 95:
            with source.path.open("r+b") as stream:
                stream.write(b"modified")
            import os
            os.utime(source.path, ns=(source.modified, source.modified))
    with pytest.raises(ValueError, match="素材"):
        export(p, path, progress=alter, overwrite=True)
    assert path.read_bytes() == b"previous"
    assert not list(tmp_path.glob("MediaCraft-Composer-*"))


def test_standalone_player(player, qtbot, tmp_path):
    w, warnings = player
    w._controller.set_mute(True)
    ctrl, chapters = w.channels, w.chapters
    b = ctrl.backend
    def wait(fn):
        qtbot.waitUntil(fn, timeout=12000)
    def load(path):
        w._load_file(str(path), autoplay=False)
        wait(lambda: not ctrl.pending and not chapters.pending)
        assert ctrl.plan and not ctrl.failed, (w.statusBar().currentMessage(), warnings)
    def at(t):
        wait(lambda: abs((b.settled_position() or -1)-t) < .01)

    base = create(tmp_path / "base.mkv", length=16)
    single = Project().add(base)
    single = single.move(single.default_audio, -2*SECOND, False)
    first = export(single, tmp_path / "single.mkv").path
    load(first)
    assert ctrl.plan.offset == 2 and b.duration() == 16
    p = Project().add(base)
    for codec in ("aac", "libopus", "libmp3lame"):
        p = p.add(create(tmp_path / (codec+".mkv"), codec, fps=20))
        p = p.move(p.clips[-2].clip_id, 10*SECOND, True)
    p = p.move(p.clips[2].clip_id, -400*MS, False)
    p = p.set_clips([c for i,c in enumerate(p.clips) if i != 6])
    p = p.edit_chapter(2*SECOND)
    p = replace(p, preview={"mixer":{p.default_audio:{"enabled":True, "mute":True}}, "large":p.clips[2].clip_id})
    out = export(p, tmp_path / "独立 再生.mkv").path
    for s in p.sources:
        s.path.unlink()
    load(out)
    native = b._mpv._player
    plan = ctrl.plan
    assert plan.reference.default and plan.audio.default and plan.reference != plan.display
    assert plan.mixer[0].mute
    assert plan.offset == .4 and b.duration() == 16
    assert [t.start for t in plan.choices("audio")] == [400*MS] + [10400*MS]*3
    assert [t.start for t in plan.choices("video")] == [400*MS, 0, 10400*MS]
    assert [c.start_ns for c in chapters.model.items] == [0, 2*SECOND]
    wait(lambda: chapters.snapshot is not None or "読み取り専用" in chapters.panel.status.text())
    assert chapters.snapshot, chapters.panel.status.text()
    assert chapters.snapshot.timeline.reference_ns == 400*MS
    assert chapters.jump(1) == 2
    at(2)
    assert native.time_pos == pytest.approx(2.4, abs=.01)
    b.frame_step(1)
    at(2.04)
    b.frame_step(-1)
    at(2)
    b.set_ab_loop(1,2)
    b.seek_absolute(1.8)
    b.play()
    wait(lambda: 1 <= b.position() < 1.5)
    b.pause()
    b.set_ab_loop(None, None)
    b.seek_absolute(11)
    at(11)
    videos = plan.choices("video")
    ctrl.change(replace(plan, display=videos[2], inset=Inset(videos[0]),
                        mixer=tuple(Strip(True, pan=-50) for _ in plan.choices("audio"))))
    wait(lambda: not ctrl.busy and ctrl.request is None)
    assert ctrl.plan.inset and ctrl.plan.reference == plan.reference
    assert "[vo]" in native.lavfi_complex and "[ao]" in native.lavfi_complex
    assert "0.50000000" in native.lavfi_complex
    graph = native.lavfi_complex
    chapters.add()
    assert chapters.model.dirty and chapters.model.items[-1].start_ns == 11*SECOND
    chapters.save()
    assert chapters.session
    qtbot.waitUntil(lambda: chapters.session is None, timeout=35000)
    assert not warnings and not chapters.model.dirty, warnings
    assert ctrl.plan.reference == plan.reference and native.lavfi_complex == graph
    at(11)
    assert [row["time"] for row in native.chapter_list] == pytest.approx([.4, 2.4, 11.4])
    assert [c.start_ns for c in chapters.snapshot.items] == [0, 2*SECOND, 11*SECOND]
    w.toggle_fullscreen()
    wait(w.isFullScreen)
    w.leave_fullscreen()
    ctrl.change(plan)
    wait(lambda: not ctrl.busy and ctrl.request is None)
    assert ctrl.plan == plan
    next_path = tmp_path / "next.mkv"
    next_path.write_bytes(first.read_bytes())
    w._playlist_controller.add_files([str(next_path)])
    b.seek_absolute(15.6)
    at(15.6)
    w._controller.toggle_play_pause()
    wait(lambda: w._controller.current_file == next_path)
    wait(lambda: not ctrl.pending)
    assert not warnings

def test_hevc_keyframes_preserved(tmp_path):
    # Global HEVC headers without repeating VPS/SPS/PPS on each IDR.
    path = tmp_path / "camera.mkv"
    run("ffmpeg", "-v", "error", "-f", "lavfi", "-i", "testsrc2=s=160x90:r=25:d=2",
        "-c:v", "libx265", "-preset", "ultrafast", "-x265-params",
        "repeat-headers=0:keyint=10:bframes=0:log-level=error", path)
    p = Project().add(mux.inspect(path, TOOLS))
    assert "dont_normalize_parameter_sets" in mux.arguments(p, tmp_path)
    dest = tmp_path / "verified.mkv"
    export(p, dest)
    before, after = p.clips[0].track, mux.inspect(dest, TOOLS).tracks[0]
    assert before.packets == after.packets == 50
    assert before.signature == after.signature
