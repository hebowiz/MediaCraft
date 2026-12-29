from dataclasses import replace

import pytest

from mediacraft.player.channels import Inset, NS, Plan, Strip, fit, graph, identify
from mediacraft.player.mpv_backend import MpvBackend


def sample():
    v, a, w, b = identify([
        {"type": "video", "id": 1, "ff-index": 2, "demux-w": 640, "demux-h": 360},
        {"type": "audio", "id": 1, "ff-index": 1, "demux-channel-count": 1},
        {"type": "video", "id": 4, "ff-index": 0, "demux-w": 320, "demux-h": 240},
        {"type": "audio", "id": 7, "ff-index": 3, "demux-channel-count": 6},
    ])
    v = replace(v, start=3 * NS, end=9 * NS)
    return Plan((v, a, w, b), 2 * NS, v, v, a)


def test_distinct_ids_and_exclusions():
    plan = sample()
    assert plan.matches(plan.tracks, plan.origin)
    assert not plan.matches(plan.tracks[::-1], plan.origin)
    assert plan.reference.index == 2
    assert plan.choices("video")[1].label.startswith("CH 4")
    excluded = identify([{"type": "video", "id": 2, key: True}
                         for key in ("albumart", "image", "external", "dependent")]
                        + [{"type": "sub", "id": 1}])
    assert not any(t.selectable for t in excluded)


def test_reference_range_and_display():
    a = sample()
    b = replace(a, display=a.tracks[2])
    assert a.duration == b.duration == 6
    assert b.relative(2.25) == 1.25
    assert b.absolute(1.25) == 2.25
    assert b.absolute(-10) == 1 and b.absolute(10) == 7
    assert not graph(a)
    assert "drawbox" in graph(b)


@pytest.mark.parametrize("pan,expected", [
    (-100, (1, 1, 0, 0)),
    (-75, (1, .75, 0, .25)),
    (-50, (1, .5, 0, .5)),
    (-25, (1, .25, 0, .75)),
    (0, (1, 0, 0, 1)),
    (25, (.75, 0, .25, 1)),
    (50, (.5, 0, .5, 1)),
    (75, (.25, 0, .75, 1)),
    (100, (0, 0, 1, 1)),
])
def test_linear_pan(pan, expected):
    strip = Strip(True, pan=pan)
    assert strip.stereo_matrix(False) == expected
    for db in (-60, -6, 6, 12):
        active = replace(strip, gain=db, solo=True)
        assert active.stereo_matrix(True) == pytest.approx([x * 10 ** (db / 20) for x in expected])
    left, right = strip.mono_levels(False)
    assert left ** 2 + right ** 2 == pytest.approx(1)
    assert right ** 2 == pytest.approx((100 + pan) / 200)


@pytest.mark.parametrize("strip,soloing", [
    (Strip(False, pan=-100), False),
    (Strip(False, solo=True, pan=100), True),
    (Strip(True, mute=True, pan=75), False),
    (Strip(True, mute=True, solo=True, pan=-50), True),
    (Strip(True, pan=50), True),
])
def test_silent_strip(strip, soloing):
    assert strip.stereo_matrix(soloing) == (0, 0, 0, 0)
    assert strip.mono_levels(soloing) == (0, 0)


def test_pan_after_stereo_downmix_before_limiter():
    plan = replace(sample(), mixer=(Strip(True, pan=-100), Strip(True, pan=-50)))
    filters = graph(plan)
    assert "channel_layouts=mono,pan=stereo|c0=1.00000000*c0|c1=0.00000000*c0" in filters
    assert ("channel_layouts=stereo,pan=stereo|c0=1.00000000*c0+0.50000000*c1|"
            "c1=0.00000000*c0+0.50000000*c1") in filters
    assert "<" not in filters
    assert filters.rindex("pan=") < filters.index("amix=") < filters.index("alimiter=")


@pytest.mark.parametrize("corner,location", [
    ("tr", "x=W-w:y=0"), ("tl", "x=0:y=0"), ("bl", "x=0:y=H-h"), ("br", "x=W-w:y=H-h"),
])
def test_combined_graph(corner, location):
    a = sample()
    sub = a.tracks[2]
    config = replace(a, mixer=(Strip(True), Strip(True)), inset=Inset(sub, corner))
    filters = graph(config)
    assert location in filters and "scale=192:144" in filters and "repeatlast=0" in filters
    assert "[aid7]" in filters and "normalize=0" in filters and "alimiter" in filters
    assert filters.count("[ao]") == filters.count("[vo]") == 1
    swapped = replace(config, display=sub, inset=Inset(a.reference))
    assert graph(swapped).count("[vid1]") == 1 and "split" in graph(swapped)
    assert fit(a.reference, replace(sub, par=2), 30) == (192, 72)
    assert fit(a.reference, replace(sub, height=1280), 55) == (90, 360)
    with pytest.raises(ValueError):
        graph(replace(a, inset=Inset(a.display)))
    with pytest.raises(ValueError):
        graph(replace(a, inset=Inset(replace(sub, rotation=90))))


def test_rollback_keeps_previous_plan_and_pause():
    plan = sample()

    class Reject:
        end = 7
        hwdec = "auto-safe"
        aid, sid, vid = 1, 3, 1
        time_pos, pause, seeking = 2., False, False
        track_list = [dict(type=t.kind, id=t.id, selected=True) for t in plan.tracks[:2]]

        @property
        def lavfi_complex(self):
            return ""

        @lavfi_complex.setter
        def lavfi_complex(self, value):
            raise ValueError("graph rejected")

        def command(self, *args):
            assert args == ("seek", 2, "absolute", "exact")

    backend = MpvBackend()
    backend._player = Reject()
    backend._plan = plan
    from mediacraft.player.player_backend import BackendError
    with pytest.raises(BackendError, match="取り消し"):
        backend.apply_channels(replace(plan, inset=Inset(plan.tracks[2])))
    assert backend._plan == plan and not backend.is_paused()
    assert backend.tracks() == {"aid": 1, "vid": 1, "sid": 3}
    assert backend._player.hwdec == "auto-safe"


def test_disconnect_keeps_preroll_until_position_verified():
    target = sample()
    composite = replace(target, inset=Inset(target.tracks[2]))
    observed = []

    class Player:
        aid, sid, vid = 1, False, False
        pause, seeking, time_pos = True, False, 2.
        lavfi_complex = graph(composite)
        track_list = [dict(type=t.kind, id=t.id, selected=True) for t in target.tracks[:2]]

        def command(self, *args):
            observed.append((self.hr_seek_demuxer_offset, args))

    backend = MpvBackend()
    backend._player = Player()
    backend._plan = composite
    backend.apply_channels(target)
    assert observed == [(target.preroll, ("seek", 2., "absolute", "exact"))]
    assert backend._player.hr_seek_demuxer_offset == 0

def test_seek_anchor_uses_each_input_sample_rate():
    from mediacraft.player.channels import audio_graph

    plan = sample()
    v, a, w, b = plan.tracks
    plan = replace(plan, tracks=(v, replace(a, sample_rate=44100), w, replace(b, sample_rate=48000)),
                   mixer=(Strip(True), Strip(True)))
    filters = audio_graph(plan, anchor_seconds=5519)
    assert f"[aid1]aresample=48000:async=1:first_pts={5519 * 44100}," in filters
    assert f"[aid7]aresample=48000:async=1:first_pts={5519 * 48000}," in filters
    assert "first_pts" not in graph(plan)
