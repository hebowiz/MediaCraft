from dataclasses import replace
import json

import pytest

from mediacraft.player import configuration
from mediacraft.player.attachments import Package
from mediacraft.player.channels import Inset, Strip
from test_channels import sample


def example():
    tracks = tuple(replace(t, number=10+i) for i,t in enumerate(sample().tracks))
    v, a, w, b = tracks
    plan = replace(sample(), tracks=tracks, reference=v, display=w, audio=b, inset=Inset(v, "custom"),
                   mixer=(Strip(False, -60, -100), Strip(True, 12, 100, True, True)))
    numbers = {t.number:str(2**64-1-i) for i,t in enumerate(tracks)}
    desc = {numbers[t.number]:dict(kind=t.kind, codec="V_TEST" if t.kind=="video" else "A_TEST")
            for t in tracks}
    pkg = Package((), desc, numbers, None, 0, 0, ())
    return plan, replace(pkg, raw=pkg.encode(plan))


def test_uid_remap_and_codec():
    plan, pkg = example()
    assert pkg.restore(plan) == plan
    changed = replace(plan, tracks=tuple(replace(t, id=t.id+1, index=20-i)
                                         for i,t in enumerate(reversed(plan.tracks))))
    result = pkg.restore(changed)
    assert result.reference.number == plan.reference.number and result.display.number == plan.display.number
    assert result.mixer == plan.mixer[::-1] and result.inset.track == result.reference
    assert result.audio.number == plan.audio.number
    assert pkg.encode(result) == pkg.raw
    with pytest.raises(ValueError):
        pkg.restore(replace(plan, tracks=plan.tracks[:-1]))
    pkg.tracks[pkg.numbers[10]]["codec"] = "V_OTHER"
    with pytest.raises(ValueError):
        pkg.restore(plan)


@pytest.mark.parametrize("path,value", [
    ("schemaVersion", 2), ("schemaVersion", True), ("format","wrong"),
    ("layout.large","123"), ("referenceVideoUid", 42), ("audio.mixerEnabled", 1),
    ("layout.insets.0.options.x", float("inf")), ("layout.insets.0.options.y", float("nan")),
    ("layout.insets.0.options.percent", 14), ("layout.insets.0.options.x", True),
    ("layout.insets.0.options.border_width", 5), ("layout.insets.0.options.border_color", "red;t=2"),
    ("layout.insets.0.options.corner", "unknown"), ("layout.insets.0.options.filter","bad"),
    ("audio.strips.first.gain", 13), ("audio.strips.first.pan", -101),
    ("audio.strips.first.enabled", "true"), ("audio.strips.first.command", "ignored"),
    ("audio.selectedTrackUid", str(2**64-1)), ("layout.large", str(2**64-2)),
])
def test_untrusted(path, value):
    plan, pkg = example()
    data = json.loads(pkg.raw)
    cursor = data
    *parts, key = path.split(".")
    for part in parts:
        cursor = cursor[0 if part == "0" else next(iter(cursor)) if part == "first" else part]
    cursor[key] = value
    with pytest.raises(ValueError):
        replace(pkg, raw=json.dumps(data).encode()).restore(plan)


def test_unreadable():
    plan, pkg = example()
    for raw in (b"", b"\xff", b"[]", b"["*2000, b" "*configuration.LIMIT + pkg.raw,
                b'{"schemaVersion":1,' + pkg.raw[1:]):
        with pytest.raises(ValueError):
            replace(pkg, raw=raw).restore(plan)


def test_timing_schema():
    plan, pkg = example()
    assert json.loads(pkg.raw)["schemaVersion"] == 1
    timing = tuple((t.index, (0, -1, 200000000, 1)[i]) for i,t in enumerate(plan.tracks))
    plan = replace(plan, timing=timing)
    raw = pkg.encode(plan)
    data = json.loads(raw)
    assert data["schemaVersion"] == 2
    values = data["timing"]["offsetNsByTrackUid"]
    uid = pkg.numbers[11]
    assert values[uid] == "-1"
    loaded = replace(pkg, raw=raw)
    assert loaded.restore(plan) == plan
    new = replace(plan, reference=plan.display)
    assert new.delay(plan.reference) == -200000000
    assert new.delay(plan.display) == 0
    assert replace(loaded, raw=loaded.encode(new)).restore(plan).delay(plan.audio) == -199999999
    for bad in (-1, True, "01", "-0", "+4", "1.0", "9223372036854775808", "-9223372036854775809"):
        values[uid] = bad
        with pytest.raises(ValueError):
            configuration.decode(json.dumps(data).encode(), pkg.tracks)
    del values[uid]
    with pytest.raises(ValueError):
        configuration.decode(json.dumps(data).encode(), pkg.tracks)
    values[uid] = "0"
    values[data["referenceVideoUid"]] = "1"
    with pytest.raises(ValueError):
        configuration.decode(json.dumps(data).encode(), pkg.tracks)
