from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

from mediacraft.player.mpv_backend import MpvBackend
from mediacraft.player.seek_guard import SeekGuard
from test_channels import sample
from test_mpv_backend import CommandRecorder


def test_restart_must_follow_the_latest_marker_and_seek():
    guard = SeekGuard()
    p = CommandRecorder()
    guard.begin(p, 1)
    guard.marker(b"1")
    guard.seeking()
    guard.begin(p, 2)
    guard.restarted()
    assert not guard.accepts(2, True, None)
    guard.marker(b"2")
    guard.restarted()
    assert not guard.accepts(2, True, None)
    guard.seeking()
    assert not guard.accepts(2, True, None)
    guard.restarted()
    assert guard.accepts(2, True, None)


def test_wrong_gop_and_audio_only_time_do_not_confirm_video():
    base = sample()
    reference = replace(base.reference, presentation=(0., 1.6, 1.68, 7.2, 7.24))
    plan = replace(base, origin=0, reference=reference)
    guard = SeekGuard()
    guard.begin(CommandRecorder(), 1.6)
    guard.marker(b"1")
    guard.seeking()
    guard.restarted()
    assert not guard.accepts(7.2, True, plan)
    assert not guard.accepts(1.599986979, True, plan)
    assert guard.accepts(1.6, True, plan)
    guard.step(1.6, 1)
    assert not guard.accepts(1.627, True, plan)
    assert not guard.accepts(1.68, False, plan)
    assert not guard.accepts(7.24, True, plan)
    assert guard.accepts(1.68, True, plan)
    guard.step(1.68, -1)
    assert not guard.accepts(1.68, True, plan)
    assert guard.accepts(1.6, True, plan)


def test_cache_is_file_local_and_enabled_before_reading_mkv():
    b = MpvBackend()
    b._player = p = CommandRecorder()
    b.load(Path("multi.MKV"))
    b.load(Path("next.mp4"))
    assert p.commands == [
        ("loadfile", "multi.MKV", "replace", -1, "demuxer-seekable-cache=yes,demuxer-max-back-bytes=8388608"),
        ("loadfile", "next.mp4", "replace"),
    ]


def test_track_selection_must_settle_before_position_is_accepted():
    b = MpvBackend()
    b._requested_id = b._loaded_id = 1
    b._player = p = SimpleNamespace(aid=1, time_pos=1.6, pause=True, seeking=False)
    b._selected = {"aid": 2}
    assert b.settled_position() is None
    p.aid = 2
    p.track_list = [{"type": "audio", "id": 2, "selected": False}]
    assert b.settled_position() is None
    p.track_list[0]["selected"] = True
    assert b.settled_position() == 1.6
