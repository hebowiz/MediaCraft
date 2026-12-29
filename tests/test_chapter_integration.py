"""Opt in with MEDIACRAFT_TEST_MKVTOOLNIX. Only synthetic files under tmp_path."""

import json
import os
from pathlib import Path
import subprocess
from time import monotonic

import pytest
from PySide6.QtCore import QSettings, QTimer, Qt
from PySide6.QtWidgets import QMessageBox

from mediacraft.chapters import service
from mediacraft.chapters.model import SECOND, Chapter
from mediacraft.ui.main_window import MainWindow

TOOLS = os.environ.get("MEDIACRAFT_TEST_MKVTOOLNIX")
pytestmark = pytest.mark.skipif(not TOOLS or os.name != "nt", reason="Windows MKV integration opt-in")


def run(*args):
    return subprocess.run(args, capture_output=True, check=True).stdout


def synthesize(tmp_path, vfr=False, duration=8):
    movie = tmp_path / "検証 長い名前 & 音声.mkv"
    subs = tmp_path / "test.srt"
    subs.write_text("1\n00:00:00,100 --> 00:00:03,000\nテスト\n", encoding="utf8")
    run("ffmpeg", "-v", "error", "-f", "lavfi", "-i", "testsrc2=size=256x144:rate=25",
        "-f", "lavfi", "-i", "anullsrc=r=48000:cl=mono", "-i", subs,
        "-t", str(duration), "-map", "0:v", "-map", "1:a", "-map", "1:a", "-map", "2:s",
        "-c:v", "libx264", "-g", "180", "-c:a", "flac", "-c:s", "srt",
        *(["-vf", r"select=not(mod(n\,2))+not(mod(n\,5))", "-fps_mode", "vfr"] if vfr else []),
        movie)
    return movie


def packets(path):
    return json.loads(run("ffprobe", "-v", "error", "-show_packets", "-show_streams",
                          "-show_data_hash", "sha256", "-show_entries",
                          "packet=stream_index,pts,dts,duration,data_hash:stream=index,codec_name,codec_type,time_base",
                          "-of", "json", path))


def test_real_round_trip(tmp_path):
    movie = synthesize(tmp_path)
    before = packets(movie)
    assert len(before["streams"]) == 4 and before["packets"][0]["data_hash"]
    snap = service.inspect(movie, TOOLS, (), 8 * SECOND)
    a = Chapter(100, 123456789, "日本語 & <>")
    b = Chapter(110, 4 * SECOND, "B")
    for items in [(a,), (a, b), (Chapter(a.uid, a.start_ns, "次"),), ()]:
        plan = service.prepare(snap, items, tmp_path / "recovery")
        start = monotonic()
        saved = service.commit(plan)
        print("commit and verify", round(monotonic() - start, 3))
        assert not saved.warning
        snap = service.inspect(movie, TOOLS, tuple(i.start_ns for i in items), 8 * SECOND)
        assert snap.items == items
        assert packets(movie) == before
    plan = service.prepare(snap, (a,), tmp_path / "recovery")
    with movie.open("rb"), pytest.raises(OSError, match="排他"):
        service.commit(plan)
    movie.touch()
    with pytest.raises(ValueError, match="変更"):
        service.commit(plan)


@pytest.fixture
def player(qtbot, tmp_path, monkeypatch):
    if folder := os.environ.get("MEDIACRAFT_TEST_MPV"):
        monkeypatch.setattr("sys._MEIPASS", folder, raising=False)
    warnings = []
    monkeypatch.setattr(QMessageBox, "warning", lambda *args: warnings.append(args[2]))
    monkeypatch.setattr(QMessageBox, "question", lambda *args: QMessageBox.StandardButton.Yes)
    prepare = service.prepare
    monkeypatch.setattr(service, "prepare", lambda snap, items, _: prepare(snap, items, tmp_path / "backup"))
    monkeypatch.setattr("mediacraft.app.settings.QSettings",
                        lambda: QSettings(str(tmp_path / "player.ini"), QSettings.Format.IniFormat))
    window = MainWindow()
    qtbot.addWidget(window)
    window._settings.set_mkvtoolnix_directory(TOOLS)
    window.show()
    qtbot.waitUntil(lambda: window._player_initialized)
    yield window, warnings
    window.chapters.model.items = window.chapters.model.saved
    window.close()


def test_real_player(player, qtbot, tmp_path, monkeypatch):
    # MediaCraft uses one window and one mpv instance across file changes.
    for mode in ("cfr", "vfr"):
        folder = tmp_path / mode
        folder.mkdir()
        exercise_playback(player, qtbot, folder, mode == "vfr")
    exercise_read_only(player, qtbot, tmp_path)
    exercise_hour(player, qtbot, tmp_path, monkeypatch)


def exercise_playback(player, qtbot, tmp_path, vfr):
    window, warnings = player
    path = synthesize(tmp_path, vfr)
    window._load_file(str(path), autoplay=False)
    ctrl = window.chapters
    backend = ctrl.backend
    qtbot.waitUntil(lambda: ctrl.snapshot is not None or "読み取り専用" in ctrl.panel.status.text())
    assert ctrl.snapshot, ctrl.panel.status.text()
    print(backend._mpv._player.mpv_version)
    window._frame_controller.set_inspection_mode(True)
    window._controller.set_speed(1.25)
    window._controller.set_volume(35)
    window._controller.set_mute(True)
    backend.restore_tracks({"aid": 2, "sid": 1})
    window._controller.seek_absolute(1.6)
    qtbot.waitUntil(lambda: (backend.settled_position() or 0) >= 1.59)
    window._request_frame_step(1)
    qtbot.waitUntil(lambda: not window._frame_controller.stepping and (backend.settled_position() or 0) > 1.6)
    window.toggle_fullscreen()
    qtbot.waitUntil(window._fullscreen_overlay.isVisible)
    video = window.video_widget
    geometry = video.geometry(), video.winId()
    qtbot.keyClick(window, Qt.Key.Key_L, Qt.KeyboardModifier.ControlModifier)
    window.sidebar.setCurrentWidget(ctrl.panel)
    qtbot.waitUntil(ctrl.panel.isVisible)
    assert geometry == (video.geometry(), video.winId())
    qtbot.keyClick(window, Qt.Key.Key_C, Qt.KeyboardModifier.ControlModifier | Qt.KeyboardModifier.ShiftModifier)
    assert ctrl.model.dirty
    saved = ctrl.model.items
    assert [item.title for item in saved] == ["Chapter 01", "Chapter 02"]
    assert saved[0].start_ns == 0 and ctrl.panel.listing.currentRow() == 1
    frames = sorted(p["pts"] for p in packets(path)["packets"] if p["stream_index"] == 0)
    expected = next(t for t in frames if t > 1600)
    print("frame error ms", saved[1].start_ns / 1e6 - expected)
    assert abs(saved[1].start_ns / 1e6 - expected) <= 1
    ticks = []
    heartbeat = QTimer(window)
    heartbeat.timeout.connect(lambda: ticks.append(monotonic()))
    heartbeat.start(20)
    entries = window._playlist_controller.entries
    index = window._playlist_controller.current_index
    start = monotonic()
    ctrl.save()
    assert ctrl.session
    assert not window.close()
    qtbot.waitUntil(lambda: ctrl.session is None, timeout=35000)
    heartbeat.stop()
    print("save + reload", round(monotonic() - start, 3), "ticks", len(ticks))
    assert not warnings and not ctrl.model.dirty
    assert window.isFullScreen() and window._frame_controller.inspection_mode
    assert ctrl.panel.isVisible() and ctrl.panel.listing.currentRow() == 1
    assert backend.is_paused() and backend.tracks()["aid"] == 2 and backend.tracks()["sid"] == 1
    native = backend._mpv._player
    assert native.speed == 1.25 and native.volume == 35 and native.mute
    assert abs(backend.position() - expected / 1000) < 0.05
    assert window._playlist_controller.entries == entries
    assert window._playlist_controller.current_index == index
    assert [c["title"] for c in backend.chapters()] == [item.title for item in saved]
    ctrl.panel.jump.emit(0)
    qtbot.waitUntil(lambda: not window.sidebar.isVisible())
    assert backend.is_paused() and backend.position() < 0.05 and window.isFullScreen()
    window.toggle_fullscreen()
    window._load_file(str(path))
    qtbot.waitUntil(lambda: ctrl.snapshot is not None)
    assert ctrl.model.items == saved
    qtbot.waitUntil(lambda: backend.position() > 0.1)
    ctrl.panel.listing.setCurrentRow(0)
    ctrl.remove()
    ctrl.add()
    assert len(ctrl.model.items) == 2 and ctrl.model.items[0].start_ns > 0
    assert ctrl.model.dirty and not backend.is_paused()
    repeat = window._ab_repeat_controller
    assert repeat.repeat_interval(0, 6)
    qtbot.waitUntil(lambda: backend.settled_position() is not None)
    ctrl.save()
    assert ctrl.session
    qtbot.waitUntil(lambda: ctrl.session is None, timeout=35000)
    assert not warnings and not ctrl.model.dirty and not backend.is_paused()
    assert len(backend.chapters()) == 2 and backend.chapters()[0]["time"] > 0
    assert repeat.enabled and backend._mpv._player.ab_loop_b == 6
    assert repeat.set_enabled(False)


def exercise_read_only(player, qtbot, tmp_path):
    window, _ = player
    ctrl = window.chapters
    meta = tmp_path / "marks.txt"
    meta.write_text(";FFMETADATA1\n[CHAPTER]\nTIMEBASE=1/1000\nSTART=0\nEND=1000\ntitle=Intro\n"
                    "[CHAPTER]\nTIMEBASE=1/1000\nSTART=1000\nEND=3000\ntitle=MP4\n")
    mp4 = tmp_path / "test.mp4"
    run("ffmpeg", "-v", "error", "-f", "lavfi", "-i", "color=size=160x90:rate=25",
        "-f", "ffmetadata", "-i", meta, "-map_chapters", "1", "-t", "4", mp4)
    window._load_file(str(mp4), autoplay=False)
    qtbot.waitUntil(lambda: bool(ctrl.model.items))
    assert not ctrl.panel.add.isEnabled()
    assert ctrl.model.items[1].start_ns == SECOND
    ctrl.jump(1)
    qtbot.waitUntil(lambda: (ctrl.backend.settled_position() or 0) >= 0.99)
    assert ctrl.backend.is_paused()
    for mode in ("nested", "editions", "tags", "readonly"):
        folder = tmp_path / mode
        folder.mkdir()
        movie = synthesize(folder)
        atom = ("<ChapterAtom><ChapterUID>111</ChapterUID>"
                "<ChapterTimeStart>00:00:01.000</ChapterTimeStart></ChapterAtom>")
        extra = atom.replace("111", "222").replace("01.000", "02.000")
        if mode == "nested":
            atom = atom.replace("</ChapterAtom>", extra + "</ChapterAtom>")
        edition = "<EditionEntry>" + atom + "</EditionEntry>"
        if mode == "editions":
            edition += "<EditionEntry>" + extra + "</EditionEntry>"
        xml = folder / "chapters.xml"
        xml.write_text('<?xml version="1.0"?><Chapters>' + edition + '</Chapters>')
        editor = Path(TOOLS) / "mkvpropedit.exe"
        run(editor, movie, "--chapters", xml)
        if mode == "tags":
            xml.write_text('<?xml version="1.0"?><Tags><Tag><Targets><ChapterUID>111</ChapterUID>'
                           '</Targets><Simple><Name>TITLE</Name><String>sample</String></Simple></Tag></Tags>')
            run(editor, movie, "--tags", "all:" + str(xml))
        if mode == "readonly":
            movie.chmod(0o444)
        try:
            before = movie.read_bytes()
            window._load_file(str(movie), autoplay=False)
            qtbot.waitUntil(lambda: "読み取り専用" in ctrl.panel.status.text())
            print(mode, ctrl.panel.status.text())
            assert ctrl.model.items and not ctrl.snapshot and not ctrl.panel.add.isEnabled()
            assert movie.read_bytes() == before
        finally:
            if mode == "readonly":
                movie.chmod(0o666)


def exercise_hour(player, qtbot, tmp_path, monkeypatch):
    window, warnings = player
    ctrl = window.chapters
    movie = tmp_path / "hour.mkv"
    run("ffmpeg", "-v", "error", "-f", "lavfi", "-i", "color=black:size=160x90:rate=1",
        "-f", "lavfi", "-i", "anullsrc=r=8000:cl=mono", "-t", "3600", "-c:v", "libx264",
        "-preset", "ultrafast", "-g", "15", "-c:a", "flac", movie)
    window._load_file(str(movie), autoplay=False)
    qtbot.waitUntil(lambda: ctrl.snapshot is not None)
    ctrl.player.seek_absolute(1800)
    qtbot.waitUntil(lambda: ctrl.backend.settled_position() == 1800)
    ctrl.add()
    assert [c.start_ns for c in ctrl.model.items] == [0, 1800 * SECOND]
    times = []
    commit = service.commit

    def timed_commit(plan):
        times.append(monotonic())
        result = commit(plan)
        times.append(monotonic())
        return result

    monkeypatch.setattr(service, "commit", timed_commit)
    heartbeat = QTimer(window)
    ticks = [monotonic()]
    heartbeat.timeout.connect(lambda: ticks.append(monotonic()))
    heartbeat.start(20)
    ctrl.save()
    assert ctrl.session
    qtbot.waitUntil(lambda: ctrl.session is None, timeout=35000)
    ticks.append(monotonic())
    heartbeat.stop()
    assert not warnings and not ctrl.model.dirty and ctrl.backend.is_paused()
    assert ctrl.backend.position() == 1800
    print("hour bytes", movie.stat().st_size, "total/commit/reload/max gap ms",
          *(round(delta * 1000) for delta in (ticks[-1] - ticks[0], times[1] - times[0],
            ticks[-1] - times[1], max(b - a for a, b in zip(ticks, ticks[1:])))))


def test_restart_after_save_and_clear(tmp_path):
    import sys

    movie = synthesize(tmp_path)
    # Each run creates the application's main window and its own libmpv instance.
    script = """
import os, sys
from pathlib import Path
from time import monotonic
from PySide6.QtCore import QSettings
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QMessageBox
if folder := os.environ.get('MEDIACRAFT_TEST_MPV'):
    sys._MEIPASS = folder
from mediacraft.app import settings
from mediacraft.ui.main_window import MainWindow
from mediacraft.chapters import service
path, action = sys.argv[1:]
tmp = Path(path).parent
settings.QSettings = lambda: QSettings(str(tmp / 'settings.ini'), QSettings.Format.IniFormat)
prepare = service.prepare
service.prepare = lambda snap, items, _: prepare(snap, items, tmp / 'backup')
warnings = []
QMessageBox.warning = lambda *args: warnings.append(args[2])
QMessageBox.question = lambda *args: QMessageBox.StandardButton.Yes
app = QApplication([])
window = MainWindow()
window._settings.set_mkvtoolnix_directory(os.environ['MEDIACRAFT_TEST_MKVTOOLNIX'])
window.show()
ctrl = window.chapters
def wait(predicate):
    limit = monotonic() + 30
    while not predicate():
        assert monotonic() < limit, (ctrl.panel.status.text(), warnings)
        QTest.qWait(10)
try:
    wait(lambda: window._player_initialized)
    window._load_file(path, autoplay=False)
    wait(lambda: ctrl.snapshot is not None)
    if action == 'clear':
        assert len(ctrl.model.items) == 1 and ctrl.model.items[0].title == 'Chapter 01'
        ctrl.clear()
    else:
        assert not ctrl.model.items
        if action == 'add':
            ctrl.add()
    if action != 'check':
        ctrl.save()
        assert ctrl.session
        wait(lambda: ctrl.session is None)
        assert not warnings and not ctrl.model.dirty, warnings
    window._controller.toggle_play_pause()
    wait(lambda: ctrl.backend.position() > 0.1)
finally:
    ctrl.model.items = ctrl.model.saved
    window.close()
"""
    for action in ("add", "clear", "check"):
        subprocess.run([sys.executable, "-c", script, str(movie), action], check=True,
                       env={**os.environ, "PYTHONPATH": str(Path(__file__).resolve().parents[1] / "src")})

def test_nonzero_origin_and_reference(player, qtbot, tmp_path):
    from dataclasses import replace
    from mediacraft.chapters import xml_format
    from mediacraft.chapters.model import MS
    from mediacraft.ui.chapter_panel import ChapterDialog

    path = tmp_path / "原点と基準映像.mkv"
    run("ffmpeg", "-v", "error", "-f", "lavfi", "-i", "color=red:s=160x90:r=25:d=4",
        "-f", "lavfi", "-i", "color=blue:s=160x90:r=25:d=7", "-map", "0:v", "-map", "1:v",
        "-filter:v:0", "setpts=PTS+3/TB", "-filter:v:1", "setpts=PTS+1/TB",
        "-fps_mode", "passthrough", "-c:v", "libx264", "-g", "25",
        "-disposition:v:0", "default", "-disposition:v:1", "0", path)
    xml = tmp_path/"chapters.xml"
    marks = tuple(Chapter(i+1, ns, f"区間{i}") for i, ns in enumerate(
        (500*MS, 2*SECOND, 3*SECOND, 4123456789, 5*SECOND, 7*SECOND, 7500*MS)))
    xml.write_bytes(xml_format.serialize(b"", marks))
    run(Path(TOOLS)/"mkvpropedit.exe", path, "--chapters", xml)
    before = packets(path)
    w, warnings = player
    ch, ctrl = w.chapters, w.channels

    def ready():
        qtbot.waitUntil(lambda: ch.snapshot is not None or "読み取り専用" in ch.panel.status.text(), timeout=15000)
        assert ch.snapshot, ch.panel.status.text()
        qtbot.waitUntil(lambda: ctrl.available() and ch.backend.settled_position() is not None)

    def save():
        ch.save()
        assert ch.session
        qtbot.waitUntil(lambda: ch.session is None, timeout=35000)
        assert not warnings and not ch.model.dirty, warnings
        assert packets(path) == before

    w._load_file(str(path), autoplay=False)
    ready()
    timeline = ch.snapshot.timeline
    assert (timeline.origin_ns, timeline.container_ns, timeline.reference_ns, timeline.duration_ns) == (
        SECOND, 8*SECOND, 3*SECOND, 4*SECOND)
    assert ch.snapshot.outside == marks[:2]+marks[-2:]
    assert [c.start_ns for c in ch.model.items] == [0, 1123456789, 2*SECOND]
    dialog = ChapterDialog(ch.model.items[1], w)
    dialog.name.setText("名前を変更")
    assert ch._put(1, dialog) and ch.model.items[1].start_ns == 1123456789
    ch.panel.listing.setCurrentRow(2)
    ch.remove()
    w._controller.seek_absolute(1.6)
    qtbot.waitUntil(lambda: (ch.backend.settled_position() or 0) > 0)
    actual = ch.backend.settled_position()
    print("reference seek (s)", repr(actual), ch.backend._mpv._player.time_pos)
    assert round(actual*SECOND) == 1600*MS
    ch.panel.listing.setCurrentRow(0)
    ch.move()
    assert ch.model.items[-1].uid == marks[2].uid
    save()
    expected = marks[:2]+(replace(marks[3], title="名前を変更"), replace(marks[2], start_ns=4600*MS))+marks[-2:]
    assert xml_format.parse(ch.snapshot.xml) == expected
    assert ch.backend.settled_position() == pytest.approx(1.6, abs=.001)
    # Switching the physical reference must not shift the stored chapter times.
    old = ctrl.plan
    other = old.choices("video")[1]
    ctrl.change(replace(old, reference=other, display=other))
    qtbot.waitUntil(lambda: ctrl.plan.reference == other)
    ready()
    assert ch.snapshot.outside == marks[:1]
    assert [c.start_ns for c in ch.model.items] == [c.start_ns-SECOND for c in expected[1:]]
    assert xml_format.parse(ch.snapshot.xml) == expected
    ctrl.change(old)
    qtbot.waitUntil(lambda: ctrl.plan == old)
    ready()
    ch.clear()
    assert not ch.model.items
    save()
    assert xml_format.parse(ch.snapshot.xml) == marks[:2]+marks[-2:]
    w._load_file(str(path), autoplay=False)
    ready()
    assert not ch.model.items and ch.snapshot.outside == marks[:2]+marks[-2:]
