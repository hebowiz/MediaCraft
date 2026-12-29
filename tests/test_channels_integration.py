"""Run separately from other Windows libmpv GUI tests (one window per process)."""
from pathlib import Path

import pytest

from multich_media import make_movie
from test_chapter_integration import TOOLS, player, pytestmark, run


def exercise_pip(window, qtbot, tmp_path):
    from dataclasses import replace

    from PySide6.QtCore import QPoint, Qt
    from PySide6.QtGui import QColor, QImage
    from PySide6.QtWidgets import QColorDialog
    from mediacraft.player.channels import inset_rect
    from mediacraft.ui.pip import display_rect

    ctrl, video = window.channels, window.video_widget
    backend, dialog, pip = ctrl.backend, ctrl.dialog, ctrl.pip
    native = backend._mpv._player
    left = Qt.MouseButton.LeftButton
    screenshot = tmp_path / "pip.png"

    def settled():
        qtbot.waitUntil(lambda: not ctrl.busy and ctrl.request is None, timeout=12000)
        assert "[ao]" in native.lavfi_complex and "[vo]" in native.lavfi_complex
        assert native.speed == 1.25

    def double_click_swap():
        old = ctrl.plan
        paused = backend.is_paused()
        items = tuple(window.chapters.model.items)
        frame = window._thumbnail_frame_text(2)
        pos = display_rect(pip.area(), old.reference, old.inset).center().toPoint()
        qtbot.mouseClick(video, left, pos=pos)
        qtbot.mouseDClick(video, left, pos=pos)
        qtbot.mouseRelease(video, left, pos=pos)
        settled()
        assert ctrl.plan == replace(old, display=old.inset.track, inset=replace(old.inset, track=old.display))
        assert backend.is_paused() == paused and native.mute
        assert window.isFullScreen() and not pip.frame.isVisible()
        assert items and tuple(window.chapters.model.items) == items
        assert window._thumbnail_frame_text(2) == frame and "50" in frame
        assert backend.duration() == 6
        assert not video._click_timer.isActive()

    def check_border(thickness, rgb):
        settled()
        x, y, w, h = inset_rect(ctrl.plan.reference, ctrl.plan.inset)
        backend.save_screenshot(screenshot)
        image = QImage(str(screenshot))
        assert image.width() == 640
        for i in range(thickness + 1):
            for u, v in ((x + i, y + 10), (x + w - 1 - i, y + 10),
                         (x + 10, y + i), (x + 10, y + h - 1 - i)):
                pixel = image.pixelColor(u, v).getRgb()[:3]
                matches = all(abs(a - b) <= 3 for a, b in zip(pixel, rgb))
                assert matches == (i < thickness), (u, v, pixel, rgb, thickness)

    dialog.hide()
    window.playlist_action.trigger()
    qtbot.waitUntil(lambda: not window.sidebar.isVisible())
    check_border(2, (255, 255, 255))
    with pytest.MonkeyPatch.context() as patch:
        color = QColor("#18ca64")
        patch.setattr(QColorDialog, "getColor", lambda *_: color)
        dialog.border_color.click()
    rgb = color.getRgb()[:3]
    dialog.border_width.setValue(1)
    check_border(1, rgb)
    assert backend.is_paused()
    rect = display_rect(pip.area(), ctrl.plan.reference, ctrl.plan.inset)
    start = rect.center().toPoint()
    end = start - QPoint(round(rect.width()), round(rect.height() / 2))
    backend.play()
    qtbot.waitUntil(lambda: 2.05 < ctrl.player.position < 3)
    before = native.lavfi_complex
    qtbot.mousePress(video, left, pos=start)
    qtbot.mouseMove(video, pos=end)
    qtbot.wait(250)
    assert pip.frame.isVisible() and ctrl.request is None and not ctrl.busy
    assert native.lavfi_complex == before and not backend.is_paused()
    preview = pip.frame.geometry()
    qtbot.mouseRelease(video, left, pos=end)
    settled()
    assert not backend.is_paused() and not pip.frame.isVisible()
    backend.pause()
    assert ctrl.plan.inset.corner == "custom"
    rect = display_rect(pip.area(), ctrl.plan.reference, ctrl.plan.inset)
    expected = rect.translated(video.mapToGlobal(QPoint())).toRect()
    assert (preview.center() - expected.center()).manhattanLength() <= 2
    check_border(1, rgb)
    dialog.border.setChecked(False)
    check_border(0, rgb)
    assert "drawbox" not in native.lavfi_complex
    qtbot.mousePress(video, left, pos=rect.topLeft().toPoint())
    assert pip.handle == "tl"
    end = rect.topLeft().toPoint() - QPoint(45, 32)
    qtbot.mouseMove(video, pos=end)
    qtbot.mouseRelease(video, left, pos=end)
    settled()
    assert ctrl.plan.inset.percent > 30
    ctrl.open()
    assert dialog.percent.value() == ctrl.plan.inset.percent
    assert dialog.corner.currentText() == "自由配置"
    dialog.border.setChecked(True)
    dialog.border_width.setValue(4)
    check_border(4, rgb)
    dialog.hide()
    backend.seek_absolute(2)
    qtbot.waitUntil(lambda: backend.settled_position() == 2 and abs(ctrl.player.position - 2) < .05)
    double_click_swap()
    assert backend.settled_position() == pytest.approx(2)
    check_border(4, rgb)
    backend.play()
    qtbot.waitUntil(lambda: 2.05 < ctrl.player.position < 3)
    double_click_swap()
    assert 2.05 < backend.position() < 4
    backend.pause()
    dialog.border_width.setValue(3)
    check_border(3, rgb)
    window.playlist_action.trigger()
    assert window.isFullScreen() and window.sidebar.isVisible()


def test_channels(player, qtbot, tmp_path):
    window, warnings = player
    movie = make_movie(tmp_path)
    xml = tmp_path / "marker.xml"
    xml.write_text('<?xml version="1.0"?>' "<Chapters><EditionEntry><ChapterAtom><ChapterUID>2</ChapterUID>"
                   "<ChapterTimeStart>00:00:02.000</ChapterTimeStart>"
                   "</ChapterAtom></EditionEntry></Chapters>")
    run(Path(TOOLS) / "mkvpropedit.exe", movie, "--chapters", xml)
    window._load_file(str(movie), autoplay=False)
    ctrl, chapters = window.channels, window.chapters
    backend = chapters.backend
    native = backend._mpv._player
    wait = qtbot.waitUntil
    wait(lambda: ctrl.plan is not None and bool(chapters.model.items))
    assert backend.duration() == 6
    wait(lambda: chapters.snapshot is not None or "読み取り専用" in chapters.panel.status.text())
    assert chapters.snapshot, chapters.panel.status.text()
    assert chapters.snapshot.timeline.container_ns == 7_000_000_000
    ctrl.action.trigger()
    dialog = ctrl.dialog
    dialog.display.setCurrentIndex(1)
    dialog.audio.setCurrentIndex(1)
    wait(lambda: ctrl.plan.display.id == ctrl.plan.audio.id == 2)
    assert ctrl.plan.reference.id == 1 and backend.duration() == 6
    assert chapters.jump(0) == 2
    wait(lambda: backend.settled_position() == 2)
    dialog.reference.setCurrentIndex(1)
    wait(lambda: ctrl.plan.reference.id == 2 and bool(chapters.model.items))
    assert backend.duration() == pytest.approx(3, abs=.002)
    assert chapters.jump(0) == 1
    wait(lambda: abs((backend.settled_position() or 0) - 1) < .05)
    assert native.time_pos == pytest.approx(2, abs=.05)
    preview = window._thumbnail_provider
    with qtbot.waitSignal(preview.thumbnail_ready, timeout=5000) as thumbnail:
        preview.request(2)
    _, _, timestamp, image = thumbnail.args
    assert timestamp == pytest.approx(2, abs=.07) and image.pixelColor(4, 4).blue() > 225
    backend.set_ab_loop(.5, 1.5)
    assert native.ab_loop_a == 1.5 and native.ab_loop_b == 2.5
    backend.set_ab_loop(None, None)
    dialog.display.setCurrentIndex(0)
    dialog.reference.setCurrentIndex(0)
    dialog.strips[0][0].setChecked(True)
    wait(lambda: bool(ctrl.plan.mixer))
    assert "[ao]" in native.lavfi_complex and not native.aid
    assert backend.is_paused()
    window._controller.set_speed(1.25)
    window._controller.set_mute(True)
    backend.set_ab_loop(1, 2)
    backend.seek_absolute(1.8)
    backend.play()
    wait(lambda: 1 <= backend.position() < 1.6)
    backend.pause()
    backend.set_ab_loop(None, None)
    dialog.strips[0][3].setChecked(True)
    dialog.strips[1][3].setChecked(True)
    wait(lambda: not ctrl.busy and ctrl.request is None, timeout=12000)
    assert all(strip.mute for strip in ctrl.plan.mixer), dialog.status.text()
    backend.seek_absolute(4.5)
    backend.play()
    wait(lambda: backend.position() > 4.7)
    backend.pause()
    assert native.speed == 1.25 and native.mute
    dialog.single_button.click()
    wait(lambda: not ctrl.busy and ctrl.request is None, timeout=12500)
    assert not ctrl.plan.mixer, (dialog.status.text(), native.time_pos, native.seeking, native.aid, native.vid)
    assert native.aid == 2 and not native.lavfi_complex
    assert not warnings

    from PySide6.QtGui import QImage

    def seek(t):
        backend.seek_absolute(t)
        wait(lambda: abs((backend.settled_position() or -1) - t) < .06)

    def pixel(x, y):
        image = tmp_path / "frame.png"
        backend.save_screenshot(image)
        return QImage(str(image)).pixelColor(x, y)

    seek(2)
    window.toggle_fullscreen()
    wait(window.isFullScreen)
    window.playlist_action.trigger()
    wait(window.sidebar.isVisible)
    geometry = window.video_widget.geometry()
    backend.restore_tracks({"sid": 1})
    dialog.pip.setChecked(True)
    dialog.strips[0][0].setChecked(True)
    wait(lambda: bool(ctrl.plan.inset and ctrl.plan.mixer))
    assert "[vo]" in native.lavfi_complex and "[ao]" in native.lavfi_complex
    assert native.sid == 1 and native.time_pos == pytest.approx(2, abs=.05)
    assert pixel(600, 300).blue() > 225
    pan = dialog.strips[1][2]
    assert (pan.minimum(), pan.maximum()) == (-100, 100)
    assert "片側に合成" in pan.toolTip()
    backend.play()
    wait(lambda: backend.position() > 2.1)
    pan.setValue(-50)
    wait(lambda: ctrl.plan.mixer[1].pan == -50)
    assert not backend.is_paused() and native.speed == 1.25 and native.mute
    assert "c0=1.00000000*c0+0.50000000*c1" in native.lavfi_complex
    assert "[vo]" in native.lavfi_complex and native.sid == 1
    backend.pause()
    seek(2)
    backend.frame_step(1)
    wait(lambda: backend.settled_position() == pytest.approx(2.04))
    backend.frame_step(-1)
    wait(lambda: backend.settled_position() == pytest.approx(2))
    exercise_pip(window, qtbot, tmp_path)
    seek(2)
    dialog.corner.setCurrentIndex(3)
    dialog.percent.setValue(55)
    wait(lambda: ctrl.plan.inset.percent == 55)
    assert pixel(300, 50).blue() > 225 and pixel(600, 300).red() > 225
    for time in (.4, 4.6):
        seek(time)
        assert pixel(30, 50).red() > 225
    dialog.swap.click()
    wait(lambda: ctrl.plan.display.id == 2)
    assert ctrl.plan.reference.id == 1
    assert pixel(500, 220).value() < 15
    seek(2)
    assert pixel(500, 220).blue() > 225 and pixel(40, 30).red() > 225
    assert backend.duration() == 6 and window.sidebar.isVisible()
    with qtbot.waitSignal(preview.thumbnail_ready, timeout=5000) as thumbnail:
        preview.request(2)
    assert thumbnail.args[-1].pixelColor(4, 4).red() > 225
    assert window.video_widget.geometry() == geometry
    assert native.sid == 1
    window.leave_fullscreen()
    dialog.swap.click()
    wait(lambda: ctrl.plan.display.id == 1)
    dialog.pip.setChecked(False)
    wait(lambda: ctrl.plan.inset is None)
    assert "[ao]" in native.lavfi_complex and "[vo]" not in native.lavfi_complex
    dialog.single_button.click()
    wait(lambda: not native.lavfi_complex and not ctrl.busy)
    assert native.vid == 1 and native.aid == 2

    # Also exercise the original matched-duration case.
    matched = tmp_path / "matched.mkv"
    run("ffmpeg", "-v", "error", "-i", movie, "-map", "0", "-map_chapters", "-1", "-t", "6", "-c", "copy", matched)
    window._load_file(str(matched), autoplay=False)
    wait(lambda: chapters.snapshot is not None or "読み取り専用" in chapters.panel.status.text())
    assert chapters.snapshot, (chapters.panel.status.text(), window.statusBar().currentMessage())
    ctrl.action.trigger()
    dialog = ctrl.dialog
    dialog.pip.setChecked(True)
    dialog.strips[1][0].setChecked(True)
    dialog.strips[1][2].setValue(75)
    dialog.border_width.setValue(4)
    wait(lambda: bool(ctrl.plan.inset and ctrl.plan.mixer))
    seek(3)
    chapters.add()
    assert chapters.model.dirty
    dialog.reference.setCurrentIndex(1)
    wait(lambda: "保存または破棄" in dialog.status.text())
    assert ctrl.plan.reference.id == 1 and chapters.model.dirty
    before = native.lavfi_complex
    chapters.save()
    assert chapters.session
    wait(lambda: chapters.session is None, timeout=35000)
    assert not warnings and not chapters.model.dirty
    assert native.lavfi_complex == before and backend.position() == pytest.approx(3, abs=.05)
    assert ctrl.plan.mixer[1].pan == 75 and "c1=0.75000000*c0+1.00000000*c1" in before
    assert ctrl.plan.inset.border_width == 4 and "color=0xFFFFFF:t=4" in before
    assert pixel(600, 300).blue() > 225

    simple = tmp_path / "single.mkv"
    run("ffmpeg", "-v", "error", "-i", movie, "-map", "0:v:0", "-map", "0:a:0", "-c", "copy", simple)
    window._load_file(str(simple), autoplay=False)
    wait(lambda: not ctrl.pending)
    assert not ctrl.action.isEnabled() and not native.lavfi_complex
    assert native.vid == native.aid == 1 and backend.duration() == 7

    vfr = make_movie(tmp_path, vfr=True, origin=2)
    window._load_file(str(vfr), autoplay=False)
    wait(lambda: ctrl.plan is not None)
    assert not backend.zero_origin() and backend.duration() == pytest.approx(5.96)
    ctrl.action.trigger()
    ctrl.dialog.pip.setChecked(True)
    ctrl.dialog.strips[1][0].setChecked(True)
    wait(lambda: bool(ctrl.plan.inset and ctrl.plan.mixer))
    for t, expected in [(1.38, 1.40), (2.8, 2.8), (3.1, 3.12)]:
        seek(t)
        assert backend.position() == pytest.approx(expected)
        assert pixel(600, 300).blue() > 225
    # Capture the end position before the controller loads the next file.
    from mediacraft.player.playback_state import PlaybackState
    ended = []
    controller = window._controller
    controller.state_changed.connect(
        lambda state: ended.append(backend.position()) if state is PlaybackState.ENDED else None)
    playlist = window._playlist_controller
    playlist.reorder([movie, matched, vfr, simple])
    assert playlist.current_index == 2
    seek(5.52)
    assert backend.is_paused()
    controller.toggle_play_pause()
    wait(lambda: bool(ended))
    assert ended[0] == pytest.approx(5.96, abs=.05)
    assert not warnings
    wait(lambda: controller.current_file == simple.resolve() and not ctrl.pending)
    assert not backend.is_paused() and not native.lavfi_complex
    assert native.hr_seek_demuxer_offset == 0 and backend.duration() == 7
