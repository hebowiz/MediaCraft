"""Run in its own Windows pytest process. No other GUI integration modules."""
from dataclasses import replace
import os
from pathlib import Path
from time import monotonic, sleep

import pytest
from PySide6.QtCore import QMimeData, QPoint, QPointF, QUrl, Qt
from PySide6.QtGui import QDragEnterEvent, QDropEvent
from PySide6.QtWidgets import QApplication, QMessageBox

from mediacraft.chapters.model import Chapter, SECOND
from mediacraft.composer import project
from multich_media import make_movie
from test_chapter_integration import player

TOOLS = os.environ.get("MEDIACRAFT_TEST_COMPOSER")
pytestmark = pytest.mark.skipif(not TOOLS or os.name != "nt", reason="Composer child process opt-in")


def test_editor_lifecycle(player, qtbot, tmp_path, monkeypatch):
    window, warnings = player
    window._settings.set_mkvtoolnix_directory(TOOLS)
    movie = make_movie(tmp_path)
    window._load_file(str(movie), autoplay=False)
    qtbot.waitUntil(lambda: window.channels.plan is not None and not window.chapters.pending)
    window.chapters.model.items = (Chapter(45, SECOND, "未保存"),)
    entries = window._playlist_controller.entries
    window.open_composer()
    editor = window.composer
    session = editor.session

    def wait(predicate):
        start = monotonic()
        while not predicate():
            QApplication.processEvents()
            sleep(.01)
            assert not warnings and monotonic()-start < 20, (warnings, editor.status.text())

    try:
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
        wait(lambda: session.ready and session.running)
        assert editor.project.preview["insets"][0]["options"]["border_width"] == 2
        assert len(editor.project.preview["mixer"]) == 4
        assert editor.write(tmp_path / "edit.mcproj")
        assert project.load(editor.path) == editor.project
        work = session.cache.folder
        editor.seek(3*SECOND)
        wait(lambda: abs(editor.timeline.cursor_ns - 3*SECOND) < 1000000)
        session.send(close=True)
        wait(lambda: not session.running)
        editor.refresh()
        wait(lambda: session.ready and session.running)
        assert work == session.cache.folder
        editor.group.setChecked(False)
        editor.table.selectRow(4)
        editor.step(1)
        wait(lambda: not session.running)
        assert not work.exists() and session.cache is None
        assert window.chapters.model.dirty and window._playlist_controller.entries == entries
        assert window._controller.backend.is_paused()
        assert not warnings
    finally:
        monkeypatch.setattr(QMessageBox, "question", lambda *args: QMessageBox.StandardButton.Discard)
        editor.close()
