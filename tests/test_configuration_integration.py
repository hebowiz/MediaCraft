"""Run on synthetic media only with the same Windows opt-in as chapter tests."""
from dataclasses import asdict, replace
import json
from pathlib import Path

import pytest

from mediacraft.chapters import service
from mediacraft.chapters.model import MS, SECOND
from mediacraft.composer import mux
from mediacraft.composer.model import Project
from mediacraft.player import attachments
from mediacraft.player.channels import Strip
from test_chapter_integration import TOOLS, packets, player, pytestmark, run, synthesize
from test_export_integration import create, export


def attach(path, target, name):
    run(Path(TOOLS) / "mkvpropedit.exe", path, "--attachment-name", name,
        "--attachment-mime-type", "application/json", "--add-attachment", target)


def media(path):
    info = packets(path)
    return [s for s in info["streams"] if s["codec_type"] != "attachment"], info["packets"]


def test_duplicate_and_abnormal_exit(tmp_path, monkeypatch):
    path = export(Project().add(create(tmp_path / "base.mkv")), tmp_path / "test.mkv").path
    pkg = attachments.inspect(path)
    job = attachments.prepare(path, pkg, None, True, TOOLS, tmp_path)
    calls = []
    class Aborted:
        returncode = 2
        def __init__(self, *args, **kwargs):
            calls.append(args)
        def communicate(self):
            return b"aborted", None
        def poll(self):
            return 2
    with monkeypatch.context() as m:
        m.setattr(attachments.subprocess, "Popen", Aborted)
        with pytest.raises(service.WriteUnknown):
            attachments.commit(job)
    assert len(calls) == 1 and (job.backup / "original.json").read_bytes() == pkg.raw
    attach(path, job.backup / "original.json", attachments.NAME)
    with pytest.raises(ValueError, match="重複"):
        attachments.inspect(path)
    with pytest.raises(ValueError):
        attachments.commit(job)


def test_configuration(player, qtbot, tmp_path, monkeypatch):
    window, warnings = player
    ctrl, chapters = window.channels, window.chapters
    b = ctrl.backend
    window._controller.set_volume(0)
    original = attachments.prepare
    monkeypatch.setattr(attachments, "prepare", lambda *args: original(*args[:-1], tmp_path / "recovery"))
    started = []
    play = b.play
    def start():
        started.append((ctrl.plan, b._mpv._player.lavfi_complex))
        play()
    monkeypatch.setattr(b, "play", start)
    def wait(condition):
        qtbot.waitUntil(condition, timeout=16000)
    def settled():
        wait(lambda: not ctrl.busy and not ctrl.reading and ctrl.request is None and not ctrl.pending)
        assert not warnings and not ctrl.failed, (warnings, window.statusBar().currentMessage())
    def save(delete=False):
        ctrl.update_commands()
        ctrl.commands[3 if delete else 0].trigger()
        assert chapters.session
        assert not ctrl.available()
        wait(lambda: chapters.session is None)
        assert not warnings, warnings
        assert ctrl.package.raw == attachments.inspect(window._controller.current_file).raw

    base = create(tmp_path / "base.mkv", length=9)
    p = Project()
    for _ in range(4):
        p = p.add(mux.inspect(base.path, TOOLS))
    p = p.set_clips([replace(c, name="同名") for i,c in enumerate(p.clips) if i != 6])
    p = p.move(p.clips[2].clip_id, -400*MS, False)
    p = p.edit_chapter(2*SECOND)
    settings = (Strip(True, -12, -50, True), Strip(True, 2, 80, solo=True),
                Strip(False, 3, -90), Strip(True, -60, 100, True, True))
    sounds = [c.clip_id for c in p.active if c.track.kind == "audio"]
    p = replace(p, preview=dict(large=p.clips[2].clip_id, audio=sounds[1],
                insets=[dict(clipId=p.main, options=dict(corner="custom", x=.23, y=.25, percent=33,
                                                       border_width=4, border_color="#33AA77"))],
                mixer=dict(zip(sounds, map(asdict, settings)))))
    path = export(p, tmp_path / "out.mkv").path
    base.path.unlink()
    path = path.rename(tmp_path / "移動と改名.mkv")
    other = tmp_path / "other.json"
    other.write_bytes(b'{"keep":true}')
    attach(path, other, other.name)
    initial = attachments.inspect(path, writing=True)
    compressed = media(path)
    window._load_file(str(path))
    settled()
    wait(lambda: b.position() > .05 and not chapters.pending)
    assert len(started) == 1 and started[0][0] == ctrl.plan and "[ao]" in started[0][1]
    b.pause()
    plan = ctrl.plan
    assert plan.offset == .4 and plan.reference != plan.display
    assert plan.inset.track == plan.reference and plan.inset.border_color == "#33AA77"
    assert plan.inset.x == .23 and plan.inset.border_width == 4 and plan.mixer == settings
    assert plan.audio == plan.choices("audio")[1]
    b.seek_absolute(1.6)
    wait(lambda: b.settled_position() == pytest.approx(1.6, abs=.001))
    ctrl.initialize()
    settled()
    assert not ctrl.plan.inset and not ctrl.plan.mixer and ctrl.plan.audio.default
    ctrl.restore()
    settled()
    assert ctrl.plan == plan and b.settled_position() == pytest.approx(1.6, abs=.001)
    ctrl.open()
    ctrl.dialog.strips[0][1].setValue(-25)
    ctrl.dialog.strips[0][2].setValue(71)
    ctrl.dialog.hide()
    settled()
    updated = ctrl.plan
    assert updated.mixer == (replace(settings[0], gain=-25, pan=71), *settings[1:])
    assert updated.inset == plan.inset
    save()
    assert ctrl.package.raw != initial.raw
    ctrl.update_commands()
    ctrl.commands[2].trigger()
    settled()
    ctrl.update_commands()
    ctrl.commands[1].trigger()
    settled()
    assert ctrl.plan == updated
    assert [label.text() for label in ctrl.dialog.readouts[0]] == ["-25 dB", "+71"]
    assert b.is_paused() and b.settled_position() == pytest.approx(1.6, abs=.001)
    assert media(path) == compressed and attachments.inspect(path, writing=True).protected == initial.protected
    save(True)
    assert not ctrl.package.raw and ctrl.plan == updated
    assert media(path) == compressed and attachments.inspect(path, writing=True).protected == initial.protected
    save()
    assert ctrl.package.restore(plan) == updated
    assert media(path) == compressed and attachments.inspect(path, writing=True).protected == initial.protected
    assert any(f.read_bytes() == initial.raw for f in tmp_path.glob("recovery/*/original.json"))

    source = synthesize(tmp_path)
    window._load_file(str(source), autoplay=False)
    settled()
    wait(lambda: chapters.snapshot is not None and not chapters.pool.activeThreadCount())
    b.seek_absolute(1.6)
    wait(lambda: b.settled_position() == pytest.approx(1.6, abs=.001))
    chapters.add()
    dirty = chapters.model.items
    assert chapters.model.dirty
    save()
    assert chapters.model.dirty and chapters.model.items == dirty
    embedded = ctrl.package.raw
    chapters.save()
    assert chapters.session
    wait(lambda: chapters.session is None)
    assert not warnings and not chapters.model.dirty and attachments.inspect(source).raw == embedded
    save(True)
    assert chapters.model.items == dirty and not chapters.model.dirty
    other.write_bytes(json.dumps({"schemaVersion": 2}).encode())
    copy = tmp_path / 'invalid.mkv'
    copy.write_bytes(source.read_bytes())
    source = copy
    attach(source, other, attachments.NAME)
    window._load_file(str(source))
    settled()
    ctrl.update_commands()
    assert not ctrl.package and not ctrl.commands[0].isEnabled()
    wait(lambda: not b.is_paused())
