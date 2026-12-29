"""Load, cancellation and deliberately late audio on a real libmpv instance."""
from threading import Event

from mediacraft import telemetry
from mediacraft.diagnostics import Session
from mediacraft.player import attachments
from test_chapter_integration import player, pytestmark, run


def test_cancel_timeout_and_delayed_audio(player, tmp_path, qtbot, monkeypatch):
    w, warnings = player
    c, p = w.channels, w._controller
    p.set_mute(True)
    movie = tmp_path/"late.mkv"
    run("ffmpeg","-v","error","-f","lavfi","-i","color=s=128x72:r=25:d=900",
        "-f","lavfi","-i","anullsrc=d=10","-itsoffset","850","-f","lavfi","-i","anullsrc=d=5",
        "-map","0","-map","1","-map","2","-c:v","libx264","-preset","ultrafast",
        "-g","25","-c:a","flac","-disposition:a:0","default",movie)
    fast = attachments.inspect(movie, playback=True)
    assert attachments.inspect(movie) == fast
    tr = Session(w)
    tr.start()
    wait = lambda check: qtbot.waitUntil(check, timeout=15000)
    gate = Event()
    try:
        with monkeypatch.context() as patch:
            patch.setattr(attachments,"inspect",lambda *a, **k: (gate.wait(8),fast)[1])
            w._load_file(str(movie))
            assert p.start_pending and c.pending
            p.stop()
            assert not p.start_pending and not c.pending and not w.chapters.pending
            p.toggle_play_pause()
            assert p.start_pending
            c.deadline = 0
            c.monitor()
            assert not c.pending and not c.reading and c.failed and not w.chapters.pending
            gate.set()
        p.toggle_play_pause()
        wait(lambda: c.plan is not None and not c.plan.unresolved and not c.busy)
        # Simulate the cached container duration in a seek notification.
        w.chapters.reset(str(movie))
        w.chapters.update_position(0., 902.)
        wait(lambda: w.chapters.snapshot is not None)
        assert w.chapters.snapshot.duration == 900_000_000_000
        assert c.plan.choices("audio")[1].start==850_000_000_000
        assert c.plan.reference.end==900_000_000_000 and not warnings and not c.failed
        wait(lambda: p.position > .1)
        assert any(e["event"]=="channels.deferred" for e in tr.trace.snapshot()["events"])
        assert not any(e["event"]=="sampler.error" for e in tr.trace.snapshot()["events"])
    finally:
        gate.set()
        tr.stop()
    assert telemetry.active is None
