"""Opt-in libmpv tests on synthetic time-coded Matroska video."""
from dataclasses import replace

import pytest

from mediacraft.chapters.model import MS, SECOND
from test_chapter_integration import player, pytestmark
from test_composer_direct import cameras
from test_export_integration import export


def test_timed_input(player, qtbot, tmp_path):
    window, warnings = player
    ctrl = window.channels
    b = ctrl.backend
    wait = lambda fn: qtbot.waitUntil(fn, timeout=18000)
    project = cameras(tmp_path).edit_chapter(SECOND)
    path = export(project, tmp_path / "timed.mkv").path
    window._load_file(str(path), autoplay=False)
    wait(lambda: bool(window.chapters.snapshot and ctrl.available()))
    orig = ctrl.plan
    ctx = b.chapter_context(orig)
    def pixels(target):
        b.seek_absolute(target)
        wait(lambda: b.settled_position() == pytest.approx(target, abs=.000001))
        image = b._mpv._player.command("screenshot-raw", "video")
        return [image["data"][30*image["stride"]+4*x] for x in (30, 220)]

    baseline = {n: pixels(n/10) for n in (6, 10, 14, 16, 20, 24, 36, 40, 44)}
    assert len({x for x, y in baseline.values()}) == len(baseline)
    for ms in (400, -400):
        plan = replace(orig, timing=tuple((t.index, (0 if t.id == 1 else ms)*MS)
                                        for t in orig.tracks if t.selectable))
        ctrl.change(plan)
        wait(lambda: ctrl.available())
        assert ctrl.plan == plan, window.statusBar().currentMessage()
        assert b.chapter_context(plan) == ctx
        assert plan.inset and plan.mixer
        for target in (2, 4, 1):
            values = pixels(target)
            print("offset / target / luma", ms, target, values)
            assert values == [baseline[target*10-ms//100][0], baseline[target*10][1]]
        b.frame_step(1)
        wait(lambda: b.settled_position() == pytest.approx(1.04))
        b.frame_step(-1)
        wait(lambda: b.settled_position() == pytest.approx(1))
    plan = replace(orig, timing=tuple((t.index, 10*MS if t.id == 2 else 0)
                                     for t in orig.tracks if t.selectable))
    ctrl.change(plan)
    wait(ctrl.available)
    revised = replace(plan, reference=plan.inset.track)
    ctrl.change(revised)
    wait(ctrl.available)
    assert ctrl.plan == revised, window.statusBar().currentMessage()
    assert b.settled_position() == pytest.approx(.95)
    assert revised.delay(plan.reference) == -10*MS
    ctrl.change(orig)
    wait(lambda: ctrl.available())
    assert ctrl.plan == orig and not warnings
    wait(lambda: not window.chapters.pending and not window.chapters.pool.activeThreadCount())


def test_single_automatic(player, qtbot, tmp_path):
    from mediacraft.composer.existing import open_mkv, save_metadata
    from test_export_integration import create
    from test_chapter_integration import TOOLS
    from test_configuration_integration import media

    w, warnings = player
    ctrl, b = w.channels, w.channels.backend
    src = create(tmp_path / "one.mkv")
    p = open_mkv(src.path, TOOLS)
    before = media(src.path)
    assert not p.preview
    q = save_metadata(p.move(p.default_audio, 200*MS, False), TOOLS, tmp_path)
    assert q.saved_correction(q.clips[1]) == 200*MS
    assert media(src.path) == before
    renamed = src.path.rename(tmp_path / "new.mkv")
    w._load_file(str(renamed), autoplay=False)
    qtbot.waitUntil(ctrl.available, timeout=20000)
    assert ctrl.plan.delay(ctrl.plan.audio) == 200*MS
    assert b._mpv._timed and b._mpv._player.aid == 2
    assert w._controller.current_file == renamed
    b.seek_absolute(3)
    qtbot.waitUntil(lambda: b.settled_position() == 3)
    assert not warnings
    qtbot.waitUntil(lambda: not w.chapters.pending and not w.chapters.pool.activeThreadCount(), timeout=10000)
    w._reset_media_view()
    qtbot.waitUntil(b.media_released)
