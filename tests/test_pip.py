from dataclasses import replace

import pytest
from PySide6.QtCore import QEvent, QPoint, QPointF, QRectF, QSettings, Qt
from PySide6.QtWidgets import QApplication, QWidget

from conftest import FakeBackend
from mediacraft.player.channels import Inset, Plan, graph, identify, inset_rect
from mediacraft.player.player_backend import BackendError
from mediacraft.ui.main_window import MainWindow
from mediacraft.ui.pip import CURSORS, display_rect, drag_layout, hit_test, viewport

LEFT = Qt.MouseButton.LeftButton


def layout():
    ref, sub = identify([
        {"type": "video", "id": 1, "demux-w": 1920, "demux-h": 1080},
        {"type": "video", "id": 2, "demux-w": 640, "demux-h": 480},
    ])
    inset = Inset(sub, "custom", 30, .35, .3)
    return Plan((ref, sub), 0, ref, ref, None, inset=inset)


def test_letterbox_pillarbox_and_par():
    plan = layout()
    assert viewport(800, 600, plan.reference) == QRectF(0, 75, 800, 450)
    assert viewport(1440, 540, plan.reference) == QRectF(240, 0, 960, 540)
    assert viewport(800, 600, plan.reference, (.1, .2, .1, .2)).width() == pytest.approx(640)
    assert viewport(960, 540, replace(plan.reference, par=.5)) == QRectF(240, 0, 480, 540)


@pytest.mark.parametrize("scale", [1., 1.25, 1.5, 2.])
@pytest.mark.parametrize("handle", sorted(CURSORS))
def test_drag_and_hits(handle, scale):
    plan = layout()
    ref = replace(plan.reference, par=1.25)
    inset = replace(plan.inset, track=replace(plan.inset.track, par=1.5))
    area = viewport(1920 / scale, 1200 / scale, ref)
    old = display_rect(area, ref, inset)

    def at(rect, h):
        return QPointF(rect.left() if "l" in h else rect.right() if "r" in h else rect.center().x(),
                       rect.top() if "t" in h else rect.bottom() if "b" in h else rect.center().y())

    assert hit_test(old, at(old, handle)) == handle
    assert hit_test(old, old.topLeft() + QPointF(6, 6)) == "tl"
    assert hit_test(old, old.topLeft() - QPointF(8, 0)) == ""
    start = at(old, handle)
    delta = (start - old.center()) * .4 if handle != "move" else QPointF(-55, 60)
    result = drag_layout(ref, inset, area, handle, delta)
    after = display_rect(area, ref, result)
    assert area.contains(after) and result.corner == "custom"
    assert after.width() / after.height() == pytest.approx(2, abs=.02)
    if handle == "move":
        assert after.size() == old.size()
        assert (after.center() - old.center() - delta).manhattanLength() <= 2
    else:
        opposite = handle.translate(str.maketrans("lrtb", "rlbt"))
        assert (at(old, opposite) - at(after, opposite)).manhattanLength() <= 1.1
        assert result.percent == pytest.approx(36, abs=.2)
        small = drag_layout(ref, inset, area, handle, delta * -40)
        assert small.percent == 15
        big = drag_layout(ref, inset, area, handle, delta * 40)
        assert big.percent <= 55
        bounded = display_rect(area, ref, big)
        assert area.adjusted(-.001, -.001, .001, .001).contains(bounded)
        assert (at(old, opposite) - at(bounded, opposite)).manhattanLength() <= 1.1


def test_limits_and_graph():
    plan = layout()
    ref, inset = plan.reference, plan.inset
    area = viewport(1920, 1080, ref)
    for delta, corner in [(QPointF(-3000, -3000), "tl"), (QPointF(3000, 3000), "br")]:
        result = drag_layout(ref, inset, area, "move", delta)
        assert inset_rect(ref, result) == inset_rect(ref, replace(inset, corner=corner))
    assert drag_layout(ref, inset, area, "r", QPointF(3000, 0)).percent == 55
    edge = replace(inset, corner="tl")
    assert drag_layout(ref, edge, area, "r", QPointF(1000, 0)) == edge
    assert drag_layout(ref, edge, area, "b", QPointF(0, 1000)) == edge
    filters = graph(plan)
    assert filters.index("scale=") < filters.index("drawbox=") < filters.index("overlay=")
    assert "color=0xFFFFFF:t=2" in filters and "x=672:y=324" in filters
    assert "drawbox=" not in graph(replace(plan, inset=replace(inset, border_enabled=False)))
    for invalid in [dict(border_color="#abc123;extra"), dict(border_width=0),
                    dict(border_width=5), dict(x=-.01), dict(y=1.01), dict(percent=56)]:
        with pytest.raises(ValueError):
            graph(replace(plan, inset=replace(inset, **invalid)))


@pytest.fixture
def pip_window(qtbot, tmp_path, monkeypatch):
    monkeypatch.setattr("mediacraft.app.settings.QSettings",
                        lambda: QSettings(str(tmp_path / "pip.ini"), QSettings.Format.IniFormat))
    backend = FakeBackend()
    calls = []
    backend.apply_channels = calls.append
    w = MainWindow(backend)
    qtbot.addWidget(w)
    w.show()
    qtbot.waitUntil(lambda: backend.initialized)
    movie = tmp_path / "test.mp4"
    movie.touch()
    w._load_file(str(movie))
    w._controller.refresh()
    w.channels.finished(layout())
    yield w, backend, calls
    w.close()


def center(w):
    ctrl = w.channels
    return display_rect(ctrl.pip.area(), ctrl.plan.reference, ctrl.plan.inset).center().toPoint()


def test_commit_and_presets(pip_window, qtbot):
    w, backend, calls = pip_window
    ctrl, video = w.channels, w.video_widget
    pip = ctrl.pip
    start = center(w)
    target = start + QPoint(-51, 23)
    qtbot.mousePress(video, LEFT, pos=start)
    for i in range(5):
        qtbot.mouseMove(video, pos=target + QPoint(i, 0))
    qtbot.wait(240)
    assert pip.frame.isVisible() and not calls and not backend.paused
    qtbot.mouseRelease(video, LEFT, pos=target)
    assert not pip.frame.isVisible() and QWidget.mouseGrabber() is not video
    qtbot.waitUntil(lambda: not ctrl.busy and ctrl.request is None)
    assert calls == [ctrl.plan] and ctrl.plan.inset.corner == "custom"
    assert (center(w) - target).manhattanLength() <= 2
    ctrl.open()
    dialog = ctrl.dialog
    assert dialog.corner.currentText() == "自由配置"
    dialog.corner.setCurrentIndex(3)
    dialog.percent.setValue(42)
    qtbot.waitUntil(lambda: ctrl.plan.inset.corner == "tl")
    assert ctrl.plan.inset.percent == 42
    assert inset_rect(ctrl.plan.reference, ctrl.plan.inset)[:2] == (0, 0)
    assert len(calls) == 2


def test_eight_handles_and_cursors(pip_window, qtbot):
    w, backend, calls = pip_window
    video, pip = w.video_widget, w.channels.pip
    plan = w.channels.plan
    rect = display_rect(pip.area(), plan.reference, plan.inset)
    for handle, cursor in CURSORS.items():
        pos = QPointF(rect.left() if "l" in handle else rect.right() if "r" in handle else rect.center().x(),
                      rect.top() if "t" in handle else rect.bottom() if "b" in handle else rect.center().y()).toPoint()
        qtbot.mousePress(video, LEFT, pos=pos)
        assert pip.handle == handle and video.cursor().shape() == cursor
        end = pos + QPoint(12, 20)
        qtbot.mouseMove(video, pos=end)
        assert pip.frame.isVisible() and pip.target(end.toPointF()) != plan.inset
        qtbot.keyClick(video, Qt.Key.Key_Escape)
        qtbot.mouseRelease(video, LEFT, pos=end)
        assert not pip.handle and not pip.frame.isVisible()
        assert not calls and w.channels.request is None and not backend.paused


def test_cancel_and_click_suppression(pip_window, qtbot):
    w, backend, calls = pip_window
    w.toggle_fullscreen()
    qtbot.waitUntil(w._fullscreen_overlay.isVisible)
    video, pip = w.video_widget, w.channels.pip
    start = center(w)
    qtbot.mouseClick(video, LEFT, pos=start)
    for reason in ("esc", "ungrab", "lost"):
        qtbot.mousePress(video, LEFT, pos=start)
        qtbot.mouseMove(video, pos=start + QPoint(40, 50))
        assert pip.frame.isVisible()
        w._hide_fullscreen_overlay()
        assert video.cursor().shape() == CURSORS["move"]
        if reason == "esc":
            qtbot.keyClick(w, Qt.Key.Key_Escape)
        elif reason == "ungrab":
            QApplication.sendEvent(video, QEvent(QEvent.Type.UngrabMouse))
        else:
            video.releaseMouse()
            qtbot.waitUntil(lambda: not pip.handle)
        qtbot.mouseRelease(video, LEFT, pos=start)
        assert not pip.handle and not pip.frame.isVisible()
    qtbot.wait(QApplication.doubleClickInterval() + 100)
    assert w.isFullScreen() and not backend.paused and not calls
    assert not w.channels.request and not video._click_timer.isActive()


@pytest.mark.parametrize("fullscreen", [False, True])
def test_double_click_swaps_only_the_video_tracks(pip_window, qtbot, fullscreen):
    w, backend, calls = pip_window
    ctrl, video = w.channels, w.video_widget
    if fullscreen:
        w.toggle_fullscreen()
        qtbot.waitUntil(w._fullscreen_overlay.isVisible)
    else:
        ctrl.open()
        ctrl.dialog.hide()
    initial = ctrl.plan
    for i in range(4):
        old = ctrl.plan
        pos = center(w)
        qtbot.mousePress(video, LEFT, pos=pos)
        qtbot.mouseMove(video, pos=pos + QPoint(2, 1))
        assert not ctrl.pip.frame.isVisible()
        qtbot.mouseRelease(video, LEFT, pos=pos + QPoint(2, 1))
        assert ctrl.request is None
        qtbot.mouseDClick(video, LEFT, pos=pos)
        qtbot.mouseRelease(video, LEFT, pos=pos)
        assert not ctrl.pip.handle and not ctrl.pip.frame.isVisible()
        assert not video._click_timer.isActive()
        qtbot.waitUntil(lambda: ctrl.request is None and not ctrl.busy)
        expected = replace(old, display=old.inset.track, inset=replace(old.inset, track=old.display))
        assert ctrl.plan == expected and len(calls) == i + 1
        assert not backend.paused and w.isFullScreen() == fullscreen
        if ctrl.dialog:
            assert ctrl.dialog.display.currentData() == expected.display.id
            assert ctrl.dialog.sub.currentData() == expected.inset.track.id
    assert ctrl.plan == initial


def test_exchange_recomputes_height_without_losing_preferred_position(pip_window, qtbot):
    w, _, calls = pip_window
    ctrl = w.channels
    ref, sub = ctrl.plan.tracks
    inset = Inset(ref, "custom", 30, .6, .7, False, "#12AB34", 4)
    initial = replace(ctrl.plan, display=sub, inset=inset)
    ctrl.finished(initial)
    assert inset_rect(ref, inset) == (1152, 756, 576, 324)
    qtbot.mouseDClick(w.video_widget, LEFT, pos=center(w))
    qtbot.waitUntil(lambda: ctrl.plan.display == ref)
    assert inset_rect(ref, ctrl.plan.inset) == (1152, 648, 576, 432)
    assert ctrl.plan.inset == replace(inset, track=sub)
    ctrl.open()
    ctrl.dialog.swap.click()
    qtbot.waitUntil(lambda: ctrl.plan == initial)
    assert len(calls) == 2 and not ctrl.dialog.border.isChecked()
    ctrl.dialog.percent.setValue(42)
    ctrl.dialog.swap.click()
    qtbot.waitUntil(lambda: ctrl.plan.display == ref)
    assert len(calls) == 3 and ctrl.plan.inset.percent == 42


@pytest.mark.parametrize("offset", [3, 25])
def test_clicks_outside_inset_keep_normal_actions(pip_window, qtbot, offset):
    w, backend, calls = pip_window
    ctrl, video = w.channels, w.video_widget
    rect = display_rect(ctrl.pip.area(), ctrl.plan.reference, ctrl.plan.inset)
    pos = QPoint(round(rect.left()) - offset, round(rect.center().y()))
    qtbot.mouseClick(video, LEFT, pos=pos)
    qtbot.waitUntil(lambda: backend.paused)
    qtbot.mouseClick(video, LEFT, pos=pos)
    qtbot.mouseDClick(video, LEFT, pos=pos)
    qtbot.waitUntil(w.isFullScreen)
    qtbot.wait(video._click_timer.interval() + 30)
    assert backend.paused and not calls and not ctrl.pip.handle


def test_outside_release_and_rollback(pip_window, qtbot):
    w, backend, calls = pip_window
    original = w.channels.plan

    def fail(plan):
        calls.append(plan)
        raise BackendError("failed")

    backend.apply_channels = fail
    w.channels.open()
    dialog = w.channels.dialog
    dialog.hide()
    video = w.video_widget
    qtbot.mousePress(video, LEFT, pos=center(w))
    qtbot.mouseRelease(video, LEFT, pos=QPoint(-50, -50))
    qtbot.waitUntil(lambda: bool(calls) and not w.channels.busy)
    assert len(calls) == 1 and calls[0].inset.x == calls[0].inset.y == 0
    assert not w.channels.pip.handle and w.channels.plan == original
    assert dialog.plan == original and dialog.status.text().endswith("failed")
    assert not backend.paused


def test_disable_or_reset_during_drag(pip_window, qtbot):
    w, _, calls = pip_window
    ctrl = w.channels
    for disable in (True, False):
        pip = ctrl.pip
        qtbot.mousePress(w.video_widget, LEFT, pos=center(w))
        qtbot.mouseMove(w.video_widget, pos=center(w) + QPoint(15, 15))
        assert pip.frame.isVisible()
        if disable:
            ctrl.change(replace(ctrl.plan, inset=None))
            assert not pip.frame.isVisible()
            qtbot.waitUntil(lambda: ctrl.pip is None)
            ctrl.finished(layout())
        else:
            ctrl.reset()
            assert ctrl.pip is None and not pip.frame.isVisible()
    assert len(calls) == 1 and calls[0].inset is None
