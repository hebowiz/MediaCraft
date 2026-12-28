from types import SimpleNamespace

import pytest

from mediacraft.outputs.engine import Engine, interval, resolve
from mediacraft.outputs.worker import PlaybackWorker
from mediacraft.player.attachments import Package
from mediacraft.player.channels import Plan, identify


def test_same_title_uid_follows_container_number_not_local_mpv_id():
    pkg = Package((), {"99": {"kind": "video"}, "22": {"kind": "video"}},
                  {7: "22", 3: "99"}, None, 0, 0, ())
    for order in [(7, 3), (3, 7)]:
        tracks = identify([{"title": "同名", "id": i+1, "src-id": n, "ff-index": i, "type": "video"}
                           for i, n in enumerate(order)])
        plan = Plan(tracks, 0, None, None, None)
        assert resolve(pkg, plan, "video", "99").id == order.index(3)+1
        with pytest.raises(ValueError):
            resolve(pkg, plan, "audio", "99")
        with pytest.raises(ValueError):
            resolve(pkg, plan, "video", "42")


def test_container_origin_is_distinct_from_selected_start():
    assert interval(100000000, 2000000000, 400000000) == (-.3, 1.6)
    assert interval(1200000000, 2000000000, 400000000) == (.8, 1.6)
    worker = SimpleNamespace(p=SimpleNamespace(time_pos=2.3), reference=400000000, origin=100000000)
    assert Engine.position(worker) == pytest.approx(2.)


def test_ignore_delayed_results():
    worker = SimpleNamespace(serial=8, generation=3, pending=("load", 1.))
    for req, gen in [(8, 2), (7, 3), (9, 3)]:
        assert not PlaybackWorker.matches(worker, dict(requestId=req, mediaGeneration=gen))
    assert PlaybackWorker.matches(worker, dict(requestId=8, mediaGeneration=3))


def test_endpoint_removed_silences_before_reporting():
    engine = Engine.__new__(Engine)
    engine.device = "wasapi/{1234}"
    engine.kind = "audio"
    engine.active = engine.ready = True
    engine.visible = lambda _: None
    engine.p = SimpleNamespace(audio_device_list=[], mute=False, pause=False)
    with pytest.raises(RuntimeError):
        engine.check_output()
    assert engine.p.mute and engine.p.pause and not engine.active


def test_no_default_device_or_arbitrary_commands():
    engine = Engine.__new__(Engine)
    engine.kind, engine.path, engine.ready = "audio", None, True
    engine.p = SimpleNamespace(audio_device_list=[dict(name="auto", description="Default")])
    with pytest.raises(ValueError):
        engine.output("auto")
    with pytest.raises(ValueError):
        engine.execute("command", {"args": []})
