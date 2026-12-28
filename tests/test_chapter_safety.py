from contextlib import nullcontext
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest
from PySide6.QtWidgets import QMessageBox

from conftest import FakeBackend
from mediacraft.chapters import service, xml_format
from mediacraft.chapters.model import SECOND, Chapter
from mediacraft.ui.main_window import MainWindow

Button = QMessageBox.StandardButton


@pytest.mark.parametrize("origins,seconds,allowed", [
    ([0], 60, True), ([None, 0], 60, True), ([None, None], 60, False),
    ([None, 1], 60, False), ([1], 60, False), ([0], 61, False),
])
def test_origin_requires_positive_confirmation(monkeypatch, origins, seconds, allowed):
    calls = []
    def probe(path, options):
        calls.append(options)
        return nullcontext(SimpleNamespace(start_time=origins[len(calls)-1], duration=seconds*10**6))
    monkeypatch.setattr(service, "load_av", lambda: SimpleNamespace(open=probe))
    with nullcontext() if allowed else pytest.raises(ValueError):
        service._verify_timeline(Path("sample.mkv"), 60*SECOND)
    assert calls == [None, {"analyzeduration": "30000000"}][:len(origins)]


@pytest.fixture
def edited(qtbot, monkeypatch, tmp_path):
    backend = FakeBackend()
    backend.zero_origin = lambda: True
    window = MainWindow(backend)
    qtbot.addWidget(window)
    window.show()
    qtbot.waitUntil(lambda: backend.initialized)
    paths = [tmp_path / name for name in ("one.mkv", "two.mp4")]
    for path in paths:
        path.touch()
    snapshot = service.Snapshot(paths[0], (1, 2, 3), b"", (), 120 * SECOND, None)
    warnings = []
    writes = []
    monkeypatch.setattr(QMessageBox, "warning", lambda *args: warnings.append(args[2]))
    monkeypatch.setattr(QMessageBox, "question", lambda *args: Button.Cancel)
    monkeypatch.setattr(service, "inspect", lambda *args: snapshot)
    monkeypatch.setattr(service, "prepare",
                        lambda source, items, root: service.Prepared(source, items, tmp_path, b""))
    def save(plan):
        writes.append(plan)
        return service.Saved(replace(snapshot, items=plan.items))

    monkeypatch.setattr(service, "commit", save)
    window._add_paths([str(p) for p in paths], play_first=True)
    ctrl = window.chapters
    qtbot.waitUntil(lambda: ctrl.snapshot is not None)
    ctrl.add()
    assert ctrl.model.dirty and ctrl.model.items[0].start_ns == 0
    yield window, ctrl, paths, writes, warnings
    ctrl.model.items = ctrl.model.saved
    window.close()


def test_cancel_precedes_destructive_operations(edited, qtbot):
    window, ctrl, paths, writes, _ = edited
    playlist = window._playlist_controller
    original = [e.path for e in playlist.entries]
    playlist.clear()
    playlist.remove_indices([0])
    window._replace_playlist_from_drop([str(paths[1])])
    window._play_next()
    window._on_media_ended(str(paths[0]))
    ctrl.clear()
    ctrl.save()
    assert not window.close()
    assert ctrl.model.dirty and not writes and ctrl.player.current_file == paths[0]
    assert [e.path for e in playlist.entries] == original


def test_discard_switch_and_ignore_old_inspection(edited, monkeypatch):
    window, ctrl, paths, writes, _ = edited
    monkeypatch.setattr(QMessageBox, "question", lambda *args: Button.Discard)
    generation, old = ctrl.generation, ctrl.snapshot
    window._play_next()
    ctrl._complete(generation, ctrl.inspected, old)
    assert not ctrl.model.dirty and not writes and ctrl.snapshot is None
    assert ctrl.path == paths[1]


def test_save_before_auto_advance(edited, qtbot, monkeypatch):
    window, ctrl, paths, writes, warnings = edited
    choices = iter([Button.Save, Button.Yes])
    monkeypatch.setattr(QMessageBox, "question", lambda *args: next(choices))
    ctrl.backend.ended = True
    ctrl.player.refresh()
    assert ctrl.session
    window._playlist_controller.clear()
    window._on_media_ended(str(paths[0]))
    assert ctrl.path == paths[0] and not window.close()
    qtbot.waitUntil(lambda: ctrl.session is None)
    assert not warnings and len(writes) == 1
    assert ctrl.path == paths[1] and not ctrl.model.dirty


@pytest.mark.parametrize("failure", ["backup", "release", "unknown", "reload"])
def test_save_failure_stages(edited, monkeypatch, qtbot, failure):
    window, ctrl, paths, writes, warnings = edited
    monkeypatch.setattr(QMessageBox, "question", lambda *args: Button.Yes)
    if failure == "unknown":
        def fail(plan):
            writes.append(plan)
            raise service.WriteUnknown("verification failed")
        monkeypatch.setattr(service, "commit", fail)
    elif failure == "release":
        ctrl.backend.media_released = lambda: False
    elif failure == "backup":
        def denied(*args):
            raise PermissionError("backup denied")
        monkeypatch.setattr(service, "prepare", denied)
    else:
        ctrl.backend.fail_load_paths.add(paths[0])
    ctrl.save(window._play_next)
    if failure == "release":
        qtbot.waitUntil(lambda: ctrl.session.timer.isActive())
        ctrl.session.deadline = 0
    qtbot.waitUntil(lambda: ctrl.session is None)
    assert warnings and ctrl.path == paths[0]
    assert ctrl.model.dirty == (failure != "reload")
    assert len(writes) == (1 if failure in ("unknown", "reload") else 0)
    if failure == "unknown":
        ctrl.save()
        assert ctrl.unknown and ctrl.session is None and not ctrl.panel.save.isEnabled()
        assert len(writes) == 1 and str(paths[0].parent) in warnings[-1]


@pytest.mark.parametrize("code,match", [(0, True), (1, True), (2, True), (0, False)])
def test_editor_exit_and_verification(tmp_path, monkeypatch, code, match):
    item = Chapter(22, SECOND, "音楽 & 動画")
    tools = service.Tools(Path("extract.exe"), Path("edit.exe"))
    old = xml_format.serialize(b"", (item,))
    source = service.Snapshot(tmp_path / "日本 語.mkv", (1, 2, 3), old, (item,), SECOND * 2, tools)
    monkeypatch.setattr(service, "identity", lambda path: source.identity)
    monkeypatch.setattr(service, "exclusive", lambda path: None)
    xmls = iter([old, old, b"" if match else old])
    monkeypatch.setattr(service, "extract", lambda *args: next(xmls))
    plan = service.prepare(source, (), tmp_path)
    commands = []
    def editor(argv, **kwargs):
        commands.append(argv)
        return SimpleNamespace(returncode=code, communicate=lambda: (b"out", b"err"), poll=lambda: code)
    monkeypatch.setattr(service.subprocess, "Popen", editor)
    if code == 2 or not match:
        with pytest.raises(service.WriteUnknown):
            service.commit(plan)
    else:
        result = service.commit(plan)
        assert bool(result.warning) == (code == 1)
    assert commands == [[tools.edit, source.path, "--chapters", ""]]
    assert (plan.backup / "original.xml").read_bytes() == old


def test_extraction_failure_not_empty(tmp_path, monkeypatch):
    monkeypatch.setattr(service, "_structure", lambda *a: (False, False))
    tools = service.Tools(Path("extract.exe"), Path("edit.exe"))
    result = SimpleNamespace(returncode=0, stdout="", stderr="")
    monkeypatch.setattr(service, "_run", lambda *args, **kwargs: result)
    assert service.extract(tmp_path, tools, 0) == b""
    result.returncode = 1
    with pytest.raises(ValueError):
        service.extract(tmp_path, tools, 0)
    result.returncode = 0
    monkeypatch.setattr(service, "_structure", lambda *a: (False, True))
    with pytest.raises(ValueError):
        service.extract(tmp_path, tools, 0)


def test_repeat_selection_and_replace_confirmation(edited, monkeypatch):
    window, ctrl, *_ = edited
    repeat = window._ab_repeat_controller
    ctrl.player.seek_absolute(5)
    ctrl.add()
    ctrl.panel.listing.setCurrentRow(0)
    ctrl.panel.repeat.click()
    assert repeat.enabled and (repeat.point_a, repeat.point_b) == (0, 5)
    ctrl.panel.listing.setCurrentRow(1)
    ctrl.repeat()
    assert repeat.point_a == 0
    monkeypatch.setattr(QMessageBox, "question", lambda *args: Button.Yes)
    ctrl.repeat()
    assert (repeat.point_a, repeat.point_b) == (5, 120)
    ctrl.clear()
    assert not ctrl.model.dirty and not ctrl.panel.repeat.isEnabled()


def test_avoid_unsettled_positions(edited):
    window, ctrl, _, writes, _ = edited
    ctrl.player.seek_absolute(5)
    ctrl.backend.settled_position = lambda: None
    ctrl.add()
    ctrl.move()
    ctrl.save()
    assert not writes and ctrl.session is None
    assert [c.start_ns for c in ctrl.model.items] == [0]


def test_tool_not_found_and_missing_duration(monkeypatch, tmp_path):
    from io import BytesIO

    monkeypatch.setattr(service.os, "get_exec_path", lambda: [])
    monkeypatch.setattr(service.sys, "frozen", True, raising=False)
    monkeypatch.setattr(service.sys, "executable", str(tmp_path / "test.exe"))
    for key in ("ProgramFiles", "ProgramFiles(x86)"):
        monkeypatch.delenv(key, raising=False)
    with pytest.raises(ValueError, match="MKVToolNix"):
        service.detect("")
    with pytest.raises(ValueError, match="確定"):
        service._check_info(BytesIO(), 0)


def test_launch_failure_and_incomplete_backup(tmp_path, monkeypatch):
    tools = service.Tools(Path("extract.exe"), Path("edit.exe"))
    source = service.Snapshot(tmp_path / "test.mkv", (1, 2, 3), b"", (), SECOND, tools)
    monkeypatch.setattr(service, "identity", lambda path: source.identity)
    monkeypatch.setattr(service, "exclusive", lambda path: None)
    monkeypatch.setattr(service, "extract", lambda *args: b"")
    plan = service.prepare(source, (Chapter(1, 0, "test"),), tmp_path)
    attempts = []

    def fail(*args, **kwargs):
        attempts.append(args)
        raise FileNotFoundError("editor missing")

    monkeypatch.setattr(service.subprocess, "Popen", fail)
    with pytest.raises(FileNotFoundError, match="editor missing"):
        service.commit(plan)
    assert (plan.backup / "original.empty").exists()
    (plan.backup / "media.json").write_bytes(b"")
    with pytest.raises(ValueError, match="復旧"):
        service.commit(plan)
    assert len(attempts) == 1


def test_unknown_binary_chapter_element_is_read_only():
    from io import BytesIO

    with pytest.raises(ValueError, match="Edition"):
        service._check_chapter_elements(BytesIO(bytes.fromhex("92 81 01")), 0xB6, 3)


def test_save_and_exit(edited, monkeypatch, qtbot):
    window, ctrl, _, writes, warnings = edited
    choices = iter([Button.Save, Button.Yes])
    monkeypatch.setattr(QMessageBox, "question", lambda *args: next(choices))
    assert not window.close() and ctrl.session
    qtbot.waitUntil(lambda: ctrl.session is None)
    assert len(writes) == 1 and not warnings and ctrl.backend.shutdown_called


def test_editor_does_not_trigger_global_shortcuts(edited, qtbot):
    from PySide6.QtCore import QTimer, Qt
    from PySide6.QtWidgets import QApplication

    window, ctrl, *_ = edited
    ctrl.player.seek_absolute(4)

    def type_name():
        dialog = QApplication.activeModalWidget()
        dialog.name.setFocus()
        dialog.name.clear()
        qtbot.keyClicks(dialog.name, "A B S")
        qtbot.keyClick(dialog.name, Qt.Key.Key_C,
                       Qt.KeyboardModifier.ControlModifier | Qt.KeyboardModifier.ShiftModifier)
        dialog.time.setText("00:00:01.250")
        dialog.accept()

    QTimer.singleShot(0, type_name)
    ctrl.edit()
    assert len(ctrl.model.items) == 1 and ctrl.model.items[0].title == "A B S"
    assert ctrl.model.items[0].start_ns == 1_250_000_000
    assert ctrl.backend.position() == 4 and window._ab_repeat_controller.point_a is None


def test_discard_restores_first_split_and_intro_repeat(edited):
    window, ctrl, *_ = edited
    ctrl.revert()
    ctrl.player.seek_absolute(30)
    ctrl.add()
    assert ctrl.panel.listing.currentRow() == 1
    ctrl.panel.listing.setCurrentRow(0)
    ctrl.repeat()
    repeat = window._ab_repeat_controller
    assert repeat.enabled and (repeat.point_a, repeat.point_b) == (0, 30)
    ctrl.remove()
    ctrl.player.seek_absolute(45)
    ctrl.add()
    assert [item.start_ns for item in ctrl.model.items] == [30 * SECOND, 45 * SECOND]


def test_fullscreen_preserves_edits_and_cancelled_playlist_play(edited, qtbot, monkeypatch):
    window, ctrl, paths, writes, warnings = edited
    window._set_playlist_visible(True)
    window.sidebar.setCurrentWidget(ctrl.panel)
    ctrl.player.seek_absolute(10)
    ctrl.panel.add.click()
    unsaved = ctrl.model.items
    window.toggle_fullscreen()
    qtbot.waitUntil(window._fullscreen_overlay.isVisible)
    assert not window.sidebar.isVisible()
    window.playlist_action.trigger()
    assert ctrl.panel.isVisible() and ctrl.panel.listing.currentRow() == 1
    assert ctrl.model.items == unsaved and ctrl.model.dirty
    ctrl.panel.remove.click()
    assert ctrl.panel.isVisible() and len(ctrl.model.items) == 1
    ctrl.panel.add.click()
    ctrl.player.seek_absolute(15)
    ctrl.panel.retime.click()
    assert ctrl.panel.isVisible() and ctrl.model.items[1].start_ns == 15 * SECOND
    window.sidebar.setCurrentWidget(window.playlist_panel)
    window.playlist_panel.play_requested.emit(1)
    assert ctrl.path == paths[0] and ctrl.model.dirty and window.sidebar.isVisible()
    window.sidebar.setCurrentWidget(ctrl.panel)
    saved = ctrl.model.items
    window.leave_fullscreen()
    assert ctrl.model.items == saved and ctrl.model.dirty and ctrl.panel.isVisible()
    assert ctrl.backend.position() == 15 and not ctrl.backend.is_paused()
    window.toggle_fullscreen()
    window.playlist_action.trigger()
    monkeypatch.setattr(QMessageBox, "question", lambda *args: Button.Yes)
    ctrl.panel.save.click()
    assert ctrl.session and not ctrl.panel.isEnabled()
    qtbot.waitUntil(lambda: ctrl.session is None)
    assert len(writes) == 1 and not warnings
    assert ctrl.panel.isVisible() and ctrl.panel.isEnabled() and ctrl.model.items == saved
    assert not ctrl.model.dirty and window.isFullScreen()
