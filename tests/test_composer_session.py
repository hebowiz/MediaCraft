"""Run in its own Windows pytest process. No other GUI integration modules."""
from dataclasses import replace
import os
from pathlib import Path
import subprocess
from time import monotonic, sleep

import pytest
from PySide6.QtCore import QMimeData, QPoint, QPointF, QUrl, Qt
from PySide6.QtGui import QDragEnterEvent, QDropEvent
from PySide6.QtWidgets import QApplication, QMessageBox

from mediacraft.chapters.model import Chapter, SECOND
from mediacraft.composer import mux, project
from mediacraft.composer.model import Project
from mediacraft.composer.session import Session
from multich_media import make_movie
from test_chapter_integration import player

TOOLS = os.environ.get("MEDIACRAFT_TEST_COMPOSER")
pytestmark = pytest.mark.skipif(not TOOLS or os.name != "nt", reason="Composer child process opt-in")


def test_delayed_preview_child(qtbot, tmp_path):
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
    session = Session(None)
    positions, messages = [], []
    session.position.connect(positions.append)
    session.message.connect(messages.append)
    session.cache = mux.generate(p, TOOLS)
    try:
        session.open(p, 5)
        for i, target in enumerate((5, 10.5, 12, 1)):
            if i:
                positions.clear()
                session.send(seek=target)
            qtbot.waitUntil(lambda: not session.running or
                            (len(positions) >= 2 and abs(positions[-1] - target) < .02), timeout=15000)
            assert session.running and session.ready, messages
            print("Preview seek", target, positions[-1])
    finally:
        session.dispose()
        qtbot.waitUntil(lambda: not session.running, timeout=10000)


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
