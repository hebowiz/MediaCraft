"""Run in its own Windows pytest process. No other GUI integration modules."""
from dataclasses import replace
import os
import subprocess

import pytest
from PySide6.QtCore import QMimeData, QPoint, QPointF, QProcess, QSettings, QUrl, Qt
from PySide6.QtGui import QDragEnterEvent, QDropEvent
from PySide6.QtWidgets import QApplication, QMessageBox

from mediacraft.chapters.model import Chapter, SECOND
from mediacraft.composer import mux, project
from mediacraft.composer.model import Project
from mediacraft.composer.window import Composer
from mediacraft.ui.main_window import MainWindow
from mediacraft.ui.pip import display_rect
from conftest import FakeBackend
from multich_media import make_movie

TOOLS = os.environ.get("MEDIACRAFT_TEST_COMPOSER")
pytestmark = pytest.mark.skipif(not TOOLS or os.name != "nt", reason="Composer child process opt-in")


def test_editor_process_keeps_player_independent(qtbot, tmp_path, monkeypatch):
    monkeypatch.setattr("mediacraft.app.settings.QSettings",
                        lambda: QSettings(str(tmp_path / "player.ini"), QSettings.Format.IniFormat))
    window = MainWindow(FakeBackend())
    qtbot.addWidget(window)
    window.show()
    qtbot.waitUntil(lambda: window._player_initialized)
    media = tmp_path / "playing.mkv"
    media.touch()
    window._load_file(str(media))
    window._controller.seek_absolute(3)
    qtbot.waitUntil(lambda: window._playlist_controller.entries[0].duration is not None)
    window.chapters.model.items = (Chapter(45, SECOND, "未保存"),)
    entries = window._playlist_controller.entries
    window.open_composer()
    child = window.composer
    try:
        qtbot.waitUntil(lambda: child.ready, timeout=15000)
        pid = child.processId()
        assert pid and pid != os.getpid()
        window.open_composer()
        assert child.processId() == pid
        child.write(b"close\n")
        qtbot.waitUntil(lambda: child.state() == QProcess.ProcessState.NotRunning, timeout=10000)
        assert child.exitCode() == 0 and not child.ready
        assert window.chapters.model.dirty and window._playlist_controller.entries == entries
        assert window._controller.position == 3 and not window._controller.backend.is_paused()
        window.chapters.model.items = ()
        window.open_composer()
        qtbot.waitUntil(lambda: child.ready, timeout=15000)
        assert not window.close()
        qtbot.waitUntil(lambda: not window.isVisible(), timeout=10000)
    finally:
        window.chapters.model.items = ()
        if child.state() != QProcess.ProcessState.NotRunning:
            child.request_close()
            child.waitForFinished(5000)
        window.close()


@pytest.fixture(scope="module")
def editor(qapp, tmp_path_factory):
    # Exercise multiple loads with a single libmpv instance, as in production.
    path = tmp_path_factory.mktemp("prefs") / "composer.ini"
    def settings():
        return QSettings(str(path), QSettings.Format.IniFormat)
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr("mediacraft.app.settings.QSettings", settings)
        patch.setattr("mediacraft.composer.window.QSettings", settings)
        patch.setattr(QMessageBox, "question", lambda *args: QMessageBox.StandardButton.Discard)
        if folder := os.getenv("MEDIACRAFT_TEST_MPV"):
            patch.setattr("sys._MEIPASS", folder, raising=False)
        editor = Composer(TOOLS)
        editor.show()
        yield editor
        assert editor.close()


def test_delayed_preview_child(editor, qtbot, tmp_path):
    # More than 512 video packets before the delayed camera, then an even
    # later audio-only track. Check replies from the player, not the UI cursor.
    p = Project()
    for name, duration, rate in (("base", 15, 60), ("late", 4, 25)):
        movie = tmp_path / f"{name}.mkv"
        subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i",
                        f"color=blue:s=320x180:r={rate}:d={duration}",
                        "-f", "lavfi", "-i", f"anullsrc=r=48000:cl=mono:d={duration}",
                        "-c:v", "libx264", "-g", str(rate), "-c:a", "flac", movie], check=True)
        p = p.add(mux.inspect(movie, TOOLS))
    audio = tmp_path / "late.mka"
    subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "anullsrc=r=48000:cl=mono:d=2",
                    "-c:a", "libopus", audio], check=True)
    p = p.add(mux.inspect(audio, TOOLS))
    p = p.move(p.clips[2].clip_id, 10 * SECOND, True)
    p = p.move(p.clips[4].clip_id, 11 * SECOND, True)
    editor.replace_project(p, None, {})
    editor.seek(5 * SECOND)
    editor.refresh_button.click()
    pane = editor.preview
    qtbot.waitUntil(lambda: not editor.jobs.busy and not pane.locked, timeout=15000)
    assert pane.ready, editor.status.text()
    backend = pane.player.channels.backend
    for i, target in enumerate((5, 10.5, 12, 1)):
        if i:
            editor.seek(round(target * SECOND))
        qtbot.waitUntil(lambda: abs((backend.settled_position() or -1) - target) < .02, timeout=10000)
        assert pane.ready and backend.is_paused()
        assert abs(editor.timeline.cursor_ns / SECOND - target) < .02
    editor.new()
    qtbot.waitUntil(lambda: not pane.retired)


def test_preview_error_allows_retry(editor, qtbot, tmp_path):
    p = Project().add(mux.inspect(make_movie(tmp_path), TOOLS))
    editor.replace_project(p, None, {})
    cache = mux.generate(p, TOOLS)
    cache.mapping[1]["name"] = "unexpected"
    editor.launch(cache)
    pane = editor.preview
    qtbot.waitUntil(lambda: not pane.locked, timeout=15000)
    assert not pane.ready and "出力UID" in editor.status.text()
    assert editor.isVisible() and editor.project == p and editor.refresh_button.isEnabled()
    editor.refresh_button.click()
    qtbot.waitUntil(lambda: not editor.jobs.busy and not pane.locked, timeout=15000)
    assert pane.ready and editor.project == p
    editor.new()
    qtbot.waitUntil(lambda: not pane.retired)


def test_editor_lifecycle(editor, qtbot, tmp_path):
    editor.new()
    movie = make_movie(tmp_path)
    pane = editor.preview
    def wait(predicate):
        qtbot.waitUntil(predicate, timeout=20000)

    mime = QMimeData()
    mime.setUrls([QUrl.fromLocalFile(str(movie))] * 2)
    args = Qt.DropAction.CopyAction, mime, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier
    for event in (QDragEnterEvent(QPoint(20,20), *args), QDropEvent(QPointF(20,20), *args)):
        QApplication.sendEvent(editor, event)
        assert event.isAccepted()
    wait(lambda: not editor.jobs.busy)
    assert editor.table.rowCount() == 8
    p = editor.project
    state = dict(large=p.clips[4].clip_id, audio=p.default_audio,
                 insets=[dict(clipId=p.clips[2].clip_id, options={"corner": "tl"})],
                 mixer={c.clip_id: dict(enabled=True,pan=25) for c in p.clips if c.track.kind=="audio"})
    editor.change(replace(p, preview=state))
    editor.seek(2*SECOND)
    editor.refresh()
    wait(lambda: not editor.jobs.busy and not pane.locked)
    assert pane.ready, editor.status.text()
    window = pane.player
    ctrl = window.channels
    video = window.video_widget
    assert video.window() is editor
    assert not window.control_bar.fullscreen_button.isVisible()
    assert not window.sidebar.isVisible()
    wait(lambda: abs((ctrl.backend.settled_position() or -1) - 2) < .01)
    work = pane.cache.folder
    editor.refresh_button.click()
    assert work == pane.cache.folder
    editor.activateWindow()
    video.setFocus()
    wait(video.hasFocus)
    qtbot.keyClick(video, Qt.Key.Key_F)
    qtbot.mouseDClick(video, Qt.MouseButton.LeftButton, pos=video.rect().center())
    assert not editor.isFullScreen() and not window.isFullScreen()
    left = Qt.MouseButton.LeftButton

    def rect():
        return display_rect(ctrl.pip.area(), ctrl.plan.reference, ctrl.plan.inset).toRect()

    def drag(start, delta):
        before = ctrl.plan
        qtbot.mousePress(video, left, pos=start)
        qtbot.mouseMove(video, pos=start + delta)
        assert ctrl.pip.frame.isVisible() and ctrl.plan == before
        qtbot.mouseRelease(video, left, pos=start + delta)
        wait(lambda: not pane.locked)
        assert not ctrl.pip.frame.isVisible() and ctrl.plan != before
        assert ctrl.backend.is_paused()

    drag(rect().center(), QPoint(100, 55))
    drag(rect().bottomRight(), QPoint(35, 20))
    assert ctrl.plan.inset.corner == "custom" and ctrl.plan.inset.percent > 30
    before = ctrl.plan
    qtbot.mouseDClick(video, left, pos=rect().center())
    wait(lambda: not pane.locked)
    assert ctrl.plan.display == before.inset.track
    assert ctrl.plan.reference == before.reference and not editor.isFullScreen()
    pane.channels_button.click()
    dialog = ctrl.dialog
    assert dialog.isVisible() and not dialog.reference.isEnabled()
    dialog.border_width.setValue(4)
    gain, pan = dialog.strips[0][1:3]
    qtbot.mouseClick(pan, left, pos=pan.rect().center())
    assert pan.value() == 0
    qtbot.keyClick(gain, Qt.Key.Key_Left)
    assert dialog.readouts[0][0].text() == "-1 dB"
    pan.setValue(-35)
    wait(lambda: not pane.locked)
    dialog.hide()
    assert editor.project.preview["insets"][0]["options"]["border_width"] == 4
    assert len(editor.project.preview["mixer"]) == 4
    assert editor.project.preview["mixer"][p.clips[1].clip_id]["pan"] == -35
    assert editor.project.preview["mixer"][p.clips[1].clip_id]["gain"] == -1
    editor.path = tmp_path / "edit.mcproj"
    editor.activateWindow()
    video.setFocus()
    wait(video.hasFocus)
    qtbot.keyClick(video, Qt.Key.Key_S, Qt.KeyboardModifier.ControlModifier)
    assert project.load(editor.path) == editor.project
    saved = editor.project
    editor.seek(3 * SECOND)
    wait(lambda: abs((ctrl.backend.settled_position() or -1) - 3) < .05)
    window._controller.seek_absolute(2)
    wait(lambda: abs(editor.timeline.cursor_ns - 2 * SECOND) < 1000000)
    editor.group.setChecked(False)
    editor.table.selectRow(4)
    editor.step(1)
    wait(lambda: pane.desired is None and not pane.adjusting)
    assert pane.ready and pane.cache.folder == work, editor.status.text()
    assert ctrl.plan.display.id == before.inset.track.id
    assert ctrl.backend.settled_position() == pytest.approx(2, abs=.001)
    assert pane.cache.project == editor.project
    assert not (work / "preview.mkv").exists()
    editor.read(editor.path)
    wait(lambda: not editor.jobs.busy)
    wait(lambda: not work.exists())
    assert pane.still.image.isNull() and editor.project == saved
    editor.seek(2 * SECOND)
    editor.refresh_button.click()
    wait(lambda: not editor.jobs.busy and not pane.locked)
    assert pane.ready and pane.player is window
    assert ctrl.plan.inset.border_width == 4 and ctrl.plan.mixer[0].pan == -35
    assert editor.project == editor.saved
    editor.new()
    wait(lambda: not pane.retired)
