"""Exercise the managed Composer pipe and real independent output worker."""
import sys

from PySide6.QtCore import QProcess

from mediacraft.composer.session import ComposerProcess
from mediacraft.player import attachments
from test_outputs_integration import main_player, wait, TOOLS, pytestmark
from test_composer_direct import cameras
from test_export_integration import export


def test_handshake(main_player, qtbot, tmp_path):
    w = main_player
    ctrl, b = w.channels, w.channels.backend
    path = export(cameras(tmp_path).edit_chapter(1000000000), tmp_path/"simultaneous.mkv").path
    w._load_file(str(path), autoplay=False)
    until = lambda fn: qtbot.waitUntil(fn, timeout=30000)
    until(lambda: ctrl.available() and bool(w.chapters.snapshot))
    w._controller.seek_absolute(2)
    w._controller.set_speed(1.25)
    uid = ctrl.package.numbers[ctrl.plan.inset.track.number]
    ctrl.show_output(uid, True)
    worker = w.outputs.workers[uid]
    wait(qtbot, [worker], lambda s: s["position"] == 2)
    child = w.composer = ComposerProcess(w)
    script = """
import json, sys
from pathlib import Path
from mediacraft.composer.existing import open_mkv, save_metadata
p = open_mkv(sys.argv[1], sys.argv[2])
p = p.move(p.clips[2].clip_id, 400000000, False)
print("release", json.dumps(p.target.identity), flush=True)
line = sys.stdin.readline()
assert line.startswith("released ") and not json.loads(line[9:]), line
p = save_metadata(p, sys.argv[2], Path(sys.argv[1]).parent)
print("return", json.dumps(p.target.identity), flush=True)
"""
    child.start(sys.executable, ["-P", "-c", script, str(path), TOOLS])
    until(lambda: child.state() == QProcess.ProcessState.NotRunning and not w.chapters.session)
    assert child.exitCode() == 0 and ctrl.package, w.statusBar().currentMessage()
    assert ctrl.plan.delay(ctrl.plan.inset.track) == 400000000
    assert b.is_paused() and b.settled_position() == 2 and w._controller.speed == 1.25
    wait(qtbot, [worker], lambda s: s["referenceNs"] == -400000000 and s["position"] == 2)
    until(lambda: bool(w.chapters.snapshot and not w.chapters.pool.activeThreadCount()))
    ctrl.exchange()
    until(ctrl.available)
    assert ctrl.plan.display.id == 2
    ctrl.save()
    assert w.chapters.session
    until(lambda: not w.chapters.session)
    assert attachments.inspect(path).restore(ctrl.plan).delay(ctrl.plan.display) == 400000000
    w.chapters.add()
    assert w.chapters.model.dirty
    w.chapters.save()
    assert w.chapters.session
    until(lambda: not w.chapters.session)
    assert not w.chapters.model.dirty
    assert b.settled_position() == 2
