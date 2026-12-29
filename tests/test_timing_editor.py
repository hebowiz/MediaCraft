from dataclasses import replace

from mediacraft.chapters.model import MS, SECOND
from mediacraft.composer import project
from mediacraft.composer.existing import open_mkv
from test_composer_direct import cameras, editor, pytestmark, TOOLS
from test_export_integration import export


def test_existing(editor, qtbot, tmp_path):
    w = editor
    path = export(cameras(tmp_path).edit_chapter(SECOND), tmp_path / "existing.mkv").path
    p = open_mkv(path, TOOLS)
    assert p.preview["insets"] and len(p.preview["mixer"]) == 2
    w.edit_mkv(path)
    wait = lambda fn: qtbot.waitUntil(fn, timeout=22000)
    wait(lambda: not w.jobs.busy and not w.preview.locked)
    assert w.preview.ready and w.project.target and not w.group.isChecked(), w.status.text()
    w.table.selectRow(2)
    for _ in range(4):
        w.plus.click()
    assert w.current.offset == 40*MS
    w.offset.setValue(-2000.125)
    w.fine.setSliderDown(True)
    for value in range(100, 800, 100):
        w.fine.setValue(value)
    w.fine.setSliderDown(False)
    assert w.current.offset == -1300125000 and w.fine.value() == 0
    w.revert()
    assert w.current.offset == -2000125000
    w.reset()
    w.step(1)
    assert w.current.offset == 40*MS
    wait(lambda: not w.preview.desired)
    assert w.preview.ready, w.status.text()
    w.reference()
    wait(lambda: not w.preview.locked)
    assert w.project.chapters == p.chapters
    assert w.project.correction(w.project.clips[0]) == -40*MS
    dest = tmp_path / "draft.mcproj"
    project.save(w.project, dest)
    assert project.load(dest) == w.project
    w.new()


def test_save(editor, qtbot, tmp_path, monkeypatch):
    from PySide6.QtWidgets import QMessageBox
    from mediacraft.composer.existing import save_metadata, output_reason, chapters_dirty
    from mediacraft.player import attachments, configuration
    from test_configuration_integration import media
    import pytest

    path = export(cameras(tmp_path).edit_chapter(SECOND), tmp_path / "保存.mkv").path
    orig = media(path)
    p = open_mkv(path, TOOLS)
    assert not output_reason(p)
    assert output_reason(p.add(p.sources[0]))
    assert output_reason(p.set_clips(p.clips[::-1]))
    assert output_reason(p.remove(p.clips[2], False))
    assert output_reason(p.set_clips([replace(c, name="変更") for c in p.clips]))
    w = editor
    w.replace_project(p, None, {})
    w.wave_toggle.setChecked(True)
    w.table.selectRow(2)
    w.offset.setValue(400)
    w.table.selectRow(3)
    w.offset.setValue(-200)
    w.change(w.project.edit_chapter(2*SECOND))
    assert chapters_dirty(w.project)
    w.position(2)
    w.refresh()
    wait = lambda fn: qtbot.waitUntil(fn, timeout=30000)
    wait(lambda: w.preview.ready and w.preview.player.channels.backend.settled_position() == 2)
    warnings = []
    monkeypatch.setattr(QMessageBox, "warning", lambda *args: warnings.append(args[-1]))
    def accept(box):
        next(b for b in box.buttons() if b.text() == "保存").click()
    monkeypatch.setattr(QMessageBox, "exec", accept)
    monkeypatch.setattr("mediacraft.composer.writer.QStandardPaths.writableLocation", lambda _: str(tmp_path))
    for button in (w.save_playback, w.save_markers):
        assert button.isEnabled()
        button.click()
        assert w.writer
        wait(lambda: not w.writer)
        assert not warnings, warnings
        assert w.preview.ready and w.preview.player.channels.backend.settled_position() == 2
        assert chapters_dirty(w.project) == (button is w.save_playback)
        assert media(path) == orig
    q = open_mkv(path, TOOLS)
    assert [q.correction(c) for c in q.clips] == [0, 0, 400*MS, -200*MS]
    assert q.chapters == w.project.chapters
    w.new()
    result = export(q, tmp_path / "physical.mkv")
    package = attachments.inspect(result.path)
    assert not any(configuration.decode(package.raw, package.tracks, with_timing=True)[2].values())
    actual = open_mkv(result.path, TOOLS)
    assert [c.offset for c in actual.clips] == [c.offset for c in q.clips]
    assert q.chapters == actual.chapters
    with path.open("rb"), pytest.raises(OSError, match="排他"):
        save_metadata(q.move(q.clips[2].clip_id, 0, False), TOOLS, tmp_path)
    path.touch()
    with pytest.raises(ValueError):
        save_metadata(q, TOOLS, tmp_path)
