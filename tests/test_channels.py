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


def test_mute_solo_and_levels():
    assert Strip(True).levels(True, False) == pytest.approx((.7071, .7071), abs=.0001)
    assert Strip(True, pan=-100).levels(True, False) == (1., 0.)
    assert Strip(True, pan=50).levels(False, False) == (0.5, 1.)
    assert Strip(True, solo=True, mute=True).levels(False, True) == (0., 0.)
    assert Strip(True).levels(False, True) == (0., 0.)
    assert Strip(True, gain=6).levels(False, False)[1] == pytest.approx(1.99526, abs=.0001)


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
