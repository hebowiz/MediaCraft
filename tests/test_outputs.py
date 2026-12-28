from types import SimpleNamespace

import pytest

from mediacraft.outputs.engine import Engine, interval, resolve
from mediacraft.outputs.worker import PlaybackWorker
from mediacraft.player.attachments import Package
from mediacraft.player.channels import Plan, identify


def test_same_title_uid_follows_container_number_not_local_mpv_id():
    pkg = Package((), {"99": {"kind": "video"}, "22": {"kind": "video"}},
                  {7: "22", 3: "99"}, None, 0, 0, ())
    for order in [(7, 3), (3, 7)]:
        tracks = identify([{"title": "同名", "id": i+1, "src-id": n, "ff-index": i, "type": "video"}
                           for i, n in enumerate(order)])
        plan = Plan(tracks, 0, None, None, None)
        assert resolve(pkg, plan, "video", "99").id == order.index(3)+1
        with pytest.raises(ValueError):
            resolve(pkg, plan, "audio", "99")
        with pytest.raises(ValueError):
            resolve(pkg, plan, "video", "42")


def test_container_origin_is_distinct_from_selected_start():
    assert interval(100000000, 2000000000, 400000000) == (-.3, 1.6)
    assert interval(1200000000, 2000000000, 400000000) == (.8, 1.6)
    worker = SimpleNamespace(p=SimpleNamespace(time_pos=2.3), reference=400000000, origin=100000000)
    assert Engine.position(worker) == pytest.approx(2.)


def test_ignore_delayed_results():
    worker = SimpleNamespace(serial=8, generation=3, pending=("load", 1.))
    for req, gen in [(8, 2), (7, 3), (9, 3)]:
        assert not PlaybackWorker.matches(worker, dict(requestId=req, mediaGeneration=gen))
    assert PlaybackWorker.matches(worker, dict(requestId=8, mediaGeneration=3))


def test_endpoint_removed_silences_before_reporting():
    engine = Engine.__new__(Engine)
    engine.device = "wasapi/{1234}"
    engine.kind = "audio"
    engine.active = engine.ready = True
    engine.visible = lambda _: None
    engine.p = SimpleNamespace(audio_device_list=[], mute=False, pause=False)
    with pytest.raises(RuntimeError):
        engine.check_output()
    assert engine.p.mute and engine.p.pause and not engine.active


def test_no_default_device_or_arbitrary_commands():
    engine = Engine.__new__(Engine)
    engine.kind, engine.path, engine.ready = "audio", None, True
    engine.p = SimpleNamespace(audio_device_list=[dict(name="auto", description="Default")])
    with pytest.raises(ValueError):
        engine.output("auto")
    with pytest.raises(ValueError):
        engine.execute("command", {"args": []})


def test_video_seek_rejects_unrelated_frame_and_follows_vfr():
    from mediacraft.outputs.engine import verify_video_position
    t = SimpleNamespace(presentation=(0, 1.6, 1.68, 1.8, 7.2), fps=25)
    verify_video_position(t, 1.64, 1.68)
    verify_video_position(t, 1.64, 1.6)
    for value in (1.627, 7.2, 1.68):
        with pytest.raises(ValueError):
            verify_video_position(t, 1.6, value)
    with pytest.raises(ValueError):
        verify_video_position(t, 20, 25)


def test_window_placement_keeps_title_and_scales_to_desktop():
    from PySide6.QtCore import QRect
    from mediacraft.outputs.window import initial_rect
    area = QRect(-1920, -240, 1920, 1040)
    assert initial_rect(area, 16/9, 0).size().toTuple() == (480, 270)
    for aspect in [16/9, 4/3, .3, 2.8]:
        frames = [initial_rect(area, aspect, slot) for slot in range(40)]
        assert all(area.contains(rect) and abs(rect.width() - aspect * rect.height()) < 2 for rect in frames)
        assert len({r.getRect() for r in frames}) == len(frames)


def test_independent_display_controls(qtbot):
    from PySide6.QtCore import Qt
    from mediacraft.outputs.window import VideoWindow
    w = VideoWindow()
    qtbot.addWidget(w)
    w.configure_window(dict(uid="43", slot=1, screen="", aspect=4/3, title="MediaCraft — Video CH 2 — PC"))
    qtbot.waitExposed(w)
    w.visibility.emit(True)
    native = int(w.surface.winId())
    qtbot.mouseDClick(w.surface, Qt.MouseButton.LeftButton)
    qtbot.waitUntil(w.isFullScreen)
    w.pin.trigger()
    assert w.isFullScreen() and w.windowFlags() & Qt.WindowType.WindowStaysOnTopHint
    w.visibility.emit(False)
    assert w.isVisible() and w.surface.isHidden()
    qtbot.keyClick(w, Qt.Key.Key_Escape)
    qtbot.waitUntil(lambda: not w.isFullScreen())
    w.pin.trigger()
    w.showMinimized()
    qtbot.waitUntil(w.isMinimized)
    w.showMaximized()
    qtbot.waitUntil(w.isMaximized)
    w.full.trigger()
    assert w.isFullScreen()
    w.full.trigger()
    assert w.isMaximized()
    assert int(w.surface.winId()) == native
    with qtbot.waitSignal(w.user_close):
        w.close()


def test_output_settings_require_local_identified_multichannel_mkv(tmp_path):
    from dataclasses import replace
    from mediacraft.player.channel_controller import ChannelController
    from test_channels import sample

    plan = sample()
    fake = SimpleNamespace(
        player=SimpleNamespace(current_file=tmp_path / "local.mkv"),
        window=SimpleNamespace(preview=None), plan=plan,
        package=SimpleNamespace(ids=lambda plan: {2: "111", 0: "333"}))
    assert set(ChannelController.output_tracks(fake)) == {"111"}
    fake.window.preview = object()
    assert ChannelController.output_tracks(fake) == {}
    fake.window.preview = None
    for name in ("amv4.avi", "unsupported.mp4"):
        fake.player.current_file = tmp_path / name
        assert ChannelController.output_tracks(fake) == {}
    fake.player.current_file = tmp_path / "single.mkv"
    fake.plan = replace(plan, tracks=(plan.reference, plan.audio))
    assert ChannelController.output_tracks(fake) == {}
    fake.plan = plan
    fake.package = None
    assert ChannelController.output_tracks(fake) == {}
