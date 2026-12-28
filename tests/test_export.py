"""Export safeguards, without a media toolchain."""
from contextlib import ExitStack
from dataclasses import replace
import json
from threading import Event

import pytest
from PySide6.QtCore import QSettings, QTimer
from PySide6.QtWidgets import QFileDialog, QMessageBox

from mediacraft.chapters.model import MS
from mediacraft.composer import mux
from mediacraft.composer.export import Destination, ExportResult
from mediacraft.composer.session import ComposerProcess
from mediacraft.composer.window import Composer
from mediacraft.ui.main_window import MainWindow
from conftest import FakeBackend
from test_composer import edit


def test_destination_rejects_aliases_and_wrong_extensions(edit, tmp_path):
    source = edit.sources[0].path
    alias = tmp_path / "alias.mkv"
    alias.hardlink_to(source)
    for path in (source, alias, tmp_path / "out", tmp_path / "film.mp4", tmp_path / "a:b.mkv"):
        with pytest.raises(ValueError):
            Destination.inspect(edit, path)
    assert source.read_bytes() == b"synthetic"


def test_destination_races_and_overwrite(edit, tmp_path):
    path = tmp_path / "new.MKV"
    target = Destination.inspect(edit, path)
    path.write_bytes(b"appeared")
    with pytest.raises(ValueError, match="変わり"):
        target.check(edit, False)
    stage = tmp_path / "staged"
    stage.write_bytes(b"new")
    with pytest.raises(OSError):
        target.publish(stage)
    assert path.read_bytes() == b"appeared"
    existing = Destination.inspect(edit, path)
    with pytest.raises(ValueError, match="上書き"):
        existing.check(edit, False)
    path.write_bytes(b"updated since confirmation")
    with pytest.raises(ValueError, match="変わり"):
        existing.check(edit, True)
    assert path.read_bytes() == b"updated since confirmation"


def test_export_low_space_and_cancellation(edit, tmp_path, monkeypatch):
    target = Destination.inspect(edit, tmp_path / "out.mkv")
    monkeypatch.setattr(mux, "tools", lambda _: None)
    monkeypatch.setattr(mux.shutil, "disk_usage", lambda _: type("Disk", (), {"free":0}))
    with pytest.raises(ValueError, match="空き容量"):
        mux.generate(edit, destination=target)
    flag = Event()
    flag.set()
    with pytest.raises(mux.Cancelled):
        mux.generate(edit, destination=target, cancel=flag)
    assert not target.path.exists() and not list(tmp_path.glob("MediaCraft-Composer-*"))


@pytest.mark.parametrize("field", ["pts", "dts"])
def test_packet_clock_rejects_interior_change(edit, tmp_path, field):
    clip = edit.clips[0]
    with ExitStack() as stack:
        clock = mux.PacketTimes(tmp_path, stack, clip, 250*MS)
        for i in range(3):
            clock.record(clip.track.start + i*40*MS, clip.track.start + (i-1)*40*MS)
        clock.file.seek(0)
        clock.compare(250*MS, 210*MS)
        with pytest.raises(ValueError, match=field.upper()):
            clock.compare((300 if field == "pts" else 290)*MS, (260 if field == "dts" else 250)*MS)


def test_metadata_validation(edit):
    p = edit.set_clips([replace(c,language="ja") for c in edit.clips])
    rows = [replace(c.track, uid=i+1, index=i, start=c.offset, end=c.end,
                    language="jpn", default=c.clip_id in (p.main,p.default_audio))
            for i,c in enumerate(p.active)]
    aliases = {"jpn":"ja"}
    assert len(mux.verify(p, rows, aliases)) == len(p.clips)
    for change in (dict(language="en"),dict(default=False),dict(title="wrong"),dict(uid=0)):
        with pytest.raises(ValueError):
            mux.verify(p, [replace(rows[0], **change), *rows[1:]], aliases)
    with pytest.raises(ValueError):
        mux.validate(replace(p, default_audio=""))


def test_export_confirmation_and_open(edit, qtbot, monkeypatch, tmp_path):
    monkeypatch.setattr("mediacraft.composer.window.QSettings",
                        lambda: QSettings(str(tmp_path / "prefs.ini"), QSettings.Format.IniFormat))
    e = Composer()
    qtbot.addWidget(e)
    e.replace_project(edit, None, {})
    path = tmp_path / "上書き.mkv"
    path.write_bytes(b"original")
    monkeypatch.setattr(QFileDialog, "getSaveFileName", lambda *a, **kw: (str(path), ""))
    output = []
    e.open_output.connect(output.append)
    decisions = ["キャンセル", "上書きして出力", "通常プレイヤーで開く"]
    calls = []
    def choose(box):
        if "確認" in box.windowTitle():
            assert "映像 4 CH" in box.text() and "音声 4 CH" in box.text()
            assert box.defaultButton() == box.button(QMessageBox.StandardButton.Cancel)
        label = decisions.pop(0)
        btn = (box.button(QMessageBox.StandardButton.Cancel) if label == "キャンセル"
               else next(b for b in box.buttons() if b.text() == label))
        QTimer.singleShot(0, btn.click)
        return execute(box)
    execute = QMessageBox.exec
    monkeypatch.setattr(QMessageBox, "exec", choose)
    def generate(p, directory, flag, progress, *, destination, overwrite):
        calls.append((p, destination.path, overwrite))
        flag.set()  # A click after publication must still show success.
        return ExportResult(path, [], 123, 0, 0)
    monkeypatch.setattr(mux, "generate", generate)
    e.export_button.click()
    assert not calls and path.read_bytes() == b"original"
    e.export_button.click()
    qtbot.waitUntil(lambda: bool(output))
    assert calls == [(edit, path, True)] and output == [str(path)] and not decisions


def test_open_output_checks_unsaved_chapters(qtbot, monkeypatch, tmp_path, edit):
    monkeypatch.setattr("mediacraft.app.settings.QSettings",
                        lambda: QSettings(str(tmp_path / "user.ini"), QSettings.Format.IniFormat))
    window = MainWindow(FakeBackend())
    qtbot.addWidget(window)
    window.show()
    qtbot.waitUntil(lambda: window._player_initialized)
    window._load_file(str(edit.sources[0].path))
    window.chapters.model.items = edit.chapters
    child = ComposerProcess(window)
    path = tmp_path / "正式 動画.mkv"
    path.touch()
    lines = []
    monkeypatch.setattr(child, "canReadLine", lambda: bool(lines))
    monkeypatch.setattr(child, "readLine", lambda: lines.pop())
    message = b"open " + json.dumps(str(path)).encode()
    buttons = QMessageBox.StandardButton
    answers = iter([buttons.Cancel, buttons.Discard])
    monkeypatch.setattr(QMessageBox, "question", lambda *args: next(answers))
    lines.append(message)
    child.receive()
    assert window.chapters.model.dirty and window._controller.current_file == edit.sources[0].path
    lines.append(message)
    child.receive()
    assert window._controller.current_file == path
