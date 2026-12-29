"""The player edits only the physical interval covered by the reference video."""
from contextlib import nullcontext
from dataclasses import replace
from types import SimpleNamespace

import pytest

from mediacraft.chapters import service, xml_format
from mediacraft.chapters.model import Chapter, ChapterModel, ChapterTimeline, MS, SECOND


TIMELINE = ChapterTimeline(SECOND, 8*SECOND, 3*SECOND, 4*SECOND, 0)
MARKS = (Chapter(7, SECOND//2, "before origin"), Chapter(12, 3*SECOND, "first"),
         Chapter(13, 4*SECOND+123456789, "second"), Chapter(19, 7*SECOND, "at end"))


def test_projection_rebase_and_uid_reservation(monkeypatch):
    items, outside = TIMELINE.split(MARKS)
    assert outside == (MARKS[0], MARKS[3])
    assert items[0].start_ns == 0 and items[1].start_ns == 1123456789
    assert TIMELINE.combine(items, outside) == MARKS
    other = replace(TIMELINE, reference_ns=SECOND, duration_ns=7*SECOND, reference_index=1)
    visible, hidden = other.split(MARKS)
    assert visible[0].start_ns == 2*SECOND and visible[-1].start_ns == 6*SECOND
    assert other.combine(visible, hidden) == MARKS
    ids = iter([7, 19, 555, 7, 555, 556])
    monkeypatch.setattr("mediacraft.chapters.model.secrets.randbits", lambda _: next(ids))
    model = ChapterModel(reserved=(c.uid for c in outside))
    model.put(SECOND, TIMELINE.duration_ns)
    assert [c.uid for c in model.items] == [555, 556]
    with pytest.raises(ValueError, match="UID"):
        TIMELINE.combine((Chapter(19, 0, "collision"),), outside)


def test_full_comparison_and_clear_only_visible(monkeypatch, tmp_path):
    xml = xml_format.serialize(b"", MARKS)
    stamp = (1, 2, 3)
    monkeypatch.setattr(service, "identity", lambda _: stamp)
    monkeypatch.setattr(service, "detect", lambda _: service.Tools(tmp_path/"x", tmp_path/"y"))
    monkeypatch.setattr(service, "extract", lambda *_: xml)
    container = SimpleNamespace(start_time=10**6, duration=8*10**6,
                                streams=[SimpleNamespace(type="video")])
    monkeypatch.setattr(service, "load_av", lambda: SimpleNamespace(open=lambda *_a, **_k: nullcontext(container)))
    path = tmp_path/"test.mkv"
    starts = tuple(c.start_ns for c in MARKS)
    snapshot = service.inspect(path, "", starts, 4*SECOND, TIMELINE)
    prepared = service.prepare(snapshot, (), tmp_path)
    assert xml_format.parse(prepared.xml) == snapshot.outside
    assert (prepared.backup/"original.xml").read_bytes() == xml
    assert (prepared.backup/"edited.xml").read_bytes() == prepared.xml
    with pytest.raises(ValueError, match="基準映像内外"):
        service.prepare(replace(snapshot, outside=()), (), tmp_path)
    with pytest.raises(ValueError, match="保存用"):
        service.commit(replace(prepared, xml=b""))
    for broken in (starts[1:], (starts[0]+1001, *starts[1:])):
        with pytest.raises(ValueError, match="チャプター数または時刻"):
            service.inspect(path, "", broken, 4*SECOND, TIMELINE)
    with pytest.raises(ValueError):
        service.prepare(snapshot, (Chapter(99, 4*SECOND, "outside"),), tmp_path)
    for timeline in (replace(TIMELINE, origin_ns=0), replace(TIMELINE, duration_ns=5*SECOND),
                     replace(TIMELINE, container_ns=8*SECOND+101*MS),
                     replace(TIMELINE, reference_ns=6*SECOND), replace(TIMELINE, reference_index=1)):
        with pytest.raises(ValueError):
            service.inspect(path, "", starts, 4*SECOND, timeline)
