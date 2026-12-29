"""No external tools required."""
from dataclasses import replace
from fractions import Fraction
import json
from pathlib import Path
from threading import Event

import pytest
from PySide6.QtCore import QPoint, QSettings, Qt
from PySide6.QtWidgets import QLineEdit, QMessageBox

from mediacraft.chapters.model import Chapter, MS, SECOND
from mediacraft.composer import mux, project
from mediacraft.composer.model import Project, Source, Track
from mediacraft.composer.preview import Adapter
from mediacraft.player.channels import Plan, identify, probe
from mediacraft.composer.window import Composer


def sample(path):
    if not path.exists():
        path.write_bytes(b"synthetic")
    st = path.stat()
    tracks = tuple(Track(kind, i+7, i, 2**63+i, "h264" if kind == "video" else "flac",
                         (1000+100*i)*MS, (5000+100*i)*MS, 80, str(i), "同名", fps=25.)
                   for i, kind in enumerate(("video", "audio", "video", "audio")))
    return Source(path, st.st_size, st.st_mtime_ns, "hash", tracks,
                  (Chapter(102, SECOND, "冒頭"), Chapter(103, 2*SECOND, "印")))


@pytest.fixture
def edit(tmp_path):
    path = tmp_path / "同名 動画.mkv"
    return Project().add(sample(path)).add(sample(path))


def test_offsets_reference_and_markers(edit):
    p = edit
    assert p.shift == 0 and p.duration == 4 * SECOND and len(p.chapters) == 2
    assert len(set(c.clip_id for c in p.clips)) == 8
    c = p.clips[4]
    p = p.move(c.clip_id, -120000001, True)
    assert p.shift == 120000001
    assert p.clips[5].offset == -20000001
    p = p.step(c.clip_id, 1, False)
    assert p.clips[4].offset == -80000001
    assert p.clips[5].offset == -20000001
    p = p.reset_offset(c.clip_id, False)
    assert p.clips[4].offset == 0
    with pytest.raises(ValueError):
        p.move(p.main, 10, False)
    with pytest.raises(ValueError):
        p.move(p.clips[1].clip_id, 0, True)
    q = p.rebase(p.clips[2].clip_id)
    assert q.shift == 220000001 and q.outside[0].start_ns == -200 * MS
    assert q.chapters[1].start_ns == 800 * MS
    assert q.rebase(p.main) == p
    assert q.edit_chapter(100*MS, 0, "修正").outside == ()
    with pytest.raises(ValueError, match="範囲外"):
        mux.generate(q)


def test_track_selection_and_removal(edit):
    c = edit.clips
    p = edit.set_clips([replace(c[1], enabled=False), c[0], *c[2:]])
    assert p.default_audio == c[3].clip_id and len(p.active) == 7
    assert p.remove(c[4], True).sources == edit.sources[:1]
    assert len(p.remove(c[4], False).clips) == 7
    with pytest.raises(ValueError, match="基準"):
        p.remove(c[0], True)
    assert p.rebase(c[4].clip_id).remove(c[0], True).main == c[4].clip_id
    audio_only = Project().add(replace(edit.sources[0], tracks=(c[1].track,)))
    with pytest.raises(ValueError, match="基準"):
        mux.generate(audio_only)


def test_project_portability_relink_and_protection(edit, tmp_path, monkeypatch):
    path = tmp_path / "試験.mcproj"
    project.save(edit, path)
    data = json.loads(path.read_text(encoding="utf8"))
    assert data["sources"][0]["path"] == "同名 動画.mkv"
    assert data["sources"][0]["tracks"][0]["uid"] == str(2**63)
    assert data["clips"][1]["offsetNs"] == "100000000"
    assert project.load(path) == edit
    s = edit.sources[0]
    new = tmp_path / "移動.mkv"
    s.path.rename(new)
    with pytest.raises(ValueError, match="見つかりません"):
        s.check()
    linked = s.relink(sample(new))
    linked.check()
    assert linked.source_id == s.source_id
    with pytest.raises(ValueError):
        s.relink(replace(sample(new), digest="different"))
    new.write_bytes(b"modified")
    with pytest.raises(ValueError, match="変更"):
        linked.check()
    original = path.read_bytes()
    monkeypatch.setattr(Path, "replace", lambda *_: (_ for _ in ()).throw(PermissionError()))
    with pytest.raises(PermissionError):
        project.save(Project(), path)
    assert path.read_bytes() == original and len(list(tmp_path.iterdir())) == 2
    with pytest.raises(ValueError):
        project.save(edit, new)
    assert new.read_bytes() == b"modified"


@pytest.mark.parametrize("invalid", ["future", "duplicate", "injection", "no_ref", "offset", "bad_strip"])
def test_invalid_project(edit, tmp_path, invalid):
    data = project.encode(edit, tmp_path)
    if invalid == "future":
        data["schemaVersion"] += 1
    elif invalid == "duplicate":
        data["clips"].append(data["clips"][0])
    elif invalid == "injection":
        data["sources"][0]["tracks"][0]["mux_id"] = "--output"
    elif invalid == "no_ref":
        data["main"] = "missing"
    elif invalid == "offset":
        data["clips"][0]["offsetNs"] = "1"
    else:
        data["preview"] = dict(large="", audio="", insets=[], mixer={"x": dict(enabled=True, pan=101)})
    with pytest.raises(ValueError):
        project.decode(data, tmp_path)


def test_mapping_and_duration_checks(edit):
    p = edit.move(edit.clips[-1].clip_id, -200*MS, True)
    tracks = [replace(c.track, start=c.offset + p.shift, end=c.end + p.shift, uid=900+i,
                      index=i, default=c.clip_id in (p.main, p.default_audio)) for i, c in enumerate(p.active)]
    result = mux.verify(p, tracks)
    assert [r["uid"] for r in result] == [str(900+i) for i in range(8)]
    for change in (dict(uid=901), dict(start=0), dict(signature="truncated"), dict(packets=1)):
        with pytest.raises(ValueError):
            mux.verify(p, [replace(tracks[0], **change), *tracks[1:]])


def test_preview_identity_not_session_ids(edit):
    m = [dict(clipId=c.clip_id, uid=str(i+101), index=i, kind=c.track.kind, name=c.name,
              codec=c.track.codec, startNs=str(c.offset), endNs=str(c.end)) for i,c in enumerate(edit.clips)]
    tracks = identify([{"type":r["kind"], "id":i+50, "ff-index":i, "title":r["name"], "codec":r["codec"]}
                       for i,r in enumerate(m)])
    tracks = tuple(replace(t, start=edit.clips[i].offset) for i,t in enumerate(tracks))
    initial = Plan(tracks, 0, tracks[0], tracks[0], tracks[1])
    state = dict(large=m[2]["clipId"], audio=m[3]["clipId"],
                 insets=[dict(clipId=m[4]["clipId"], options={"corner":"custom", "x":.24})],
                 mixer={r["clipId"]:dict(enabled=True,pan=-50) for r in m if r["kind"]=="audio"})
    adapter = Adapter(dict(mapping=m, main=edit.main, audio=edit.default_audio, preview=state))
    plan = adapter.restore(initial)
    assert (plan.reference.id, plan.display.id, plan.inset.track.id, plan.audio.id) == (50,52,54,53)
    assert len(plan.mixer) == 4 and plan.inset.x == .24
    assert adapter.settings(plan)["insets"][0]["clipId"] == m[4]["clipId"]
    with pytest.raises(ValueError):
        adapter.restore(replace(initial, tracks=(replace(tracks[0], title="wrong"), *tracks[1:])))
    with pytest.raises(ValueError):
        adapter.restore(replace(initial, tracks=(tracks[0], replace(tracks[1], start=0), *tracks[2:])))


def test_preview_measures_late_audio_after_video_probe_window(tmp_path):
    import av

    path = tmp_path / "late.mkv"
    with av.open(str(path), "w") as out:
        video = out.add_stream("ffv1", rate=60)
        video.width = video.height = 32
        audio = out.add_stream("pcm_s16le", rate=48000)
        audio.layout = "mono"
        image = av.VideoFrame(32, 32, "yuv420p")
        for plane in image.planes:
            plane.update(bytes(plane.buffer_size))
        for n in range(720):
            image.pts = n
            out.mux(video.encode(image))
        out.mux(video.encode())
        sound = av.AudioFrame("s16", "mono", 480)
        sound.planes[0].update(bytes(sound.planes[0].buffer_size))
        sound.sample_rate = 48000
        sound.time_base = Fraction(1, 48000)
        sound.pts = 10 * 48000
        out.mux(audio.encode(sound))
        out.mux(audio.encode())

    tracks = identify([
        {"type": "video", "id": 1, "ff-index": 0, "codec": "ffv1", "demux-w": 32, "demux-h": 32},
        {"type": "audio", "id": 1, "ff-index": 1, "codec": "pcm_s16le"},
    ])
    plan = probe(path, tracks, 0, Event(), preview=True)
    assert plan.choices("audio")[0].start == 10 * SECOND
    assert plan.duration == pytest.approx(12, abs=.002)


def test_space_and_cancel(edit, monkeypatch):
    monkeypatch.setattr(mux, "tools", lambda _: None)
    monkeypatch.setattr(mux.shutil, "disk_usage", lambda _: type("Disk", (), {"free":0}))
    with pytest.raises(ValueError, match="容量"):
        mux.generate(edit)
    cancel = Event()
    cancel.set()
    with pytest.raises(mux.Cancelled):
        mux.digest(edit.sources[0].path, cancel)


def test_editor_project_shortcuts_and_drag(edit, tmp_path, qtbot, monkeypatch):
    monkeypatch.setattr(QMessageBox, "question", lambda *args: QMessageBox.StandardButton.Discard)
    monkeypatch.setattr("mediacraft.composer.window.QSettings",
                        lambda: QSettings(str(tmp_path / "private.ini"), QSettings.Format.IniFormat))
    c = Composer()
    qtbot.addWidget(c)
    c.show()
    c.activateWindow()
    assert c.preview.player is None
    assert not c.preview.channels_button.isEnabled()
    qtbot.waitUntil(c.isActiveWindow, timeout=1500)
    qtbot.keyClick(c.table, Qt.Key.Key_F)
    assert not c.isFullScreen()
    qtbot.keyClick(c.table, Qt.Key.Key_C, Qt.KeyboardModifier.ControlModifier | Qt.KeyboardModifier.ShiftModifier)
    assert not c.project.chapters
    c.change(edit, fit=True)
    c.table.item(4,3).setText("第3映像")
    assert c.project.clips[4].name == "第3映像"
    c.table.selectRow(4)
    c.offset.setValue(-250)
    c.adjust()
    assert c.project.clips[5].offset == -150*MS
    c.group.setChecked(False)
    lane = c.timeline
    pos = QPoint(lane.x(SECOND), lane.y(4)+15)
    target = pos+QPoint(65,0)
    left = Qt.MouseButton.LeftButton
    qtbot.mousePress(lane.viewport(), left, pos=pos)
    qtbot.mouseMove(lane.viewport(), pos=target)
    assert lane.drag and c.project.clips[4].offset == -250*MS
    qtbot.mouseRelease(lane.viewport(), left, pos=target)
    assert c.project.clips[4].offset > -250*MS and c.project.clips[5].offset == -150*MS
    c.revert()
    assert c.project.clips[4].offset == -250*MS
    c.seek(2*SECOND)
    c.add_marker()
    assert len(c.project.chapters) == 3
    monkeypatch.setattr(QMessageBox, "question", lambda *args: QMessageBox.StandardButton.Cancel)
    assert not c.close()
    assert c.write(tmp_path / "保存.mcproj")
    c.activateWindow()
    c.table.setFocus()
    qtbot.waitUntil(c.table.hasFocus)
    c.table.setCurrentCell(1, 3)
    c.table.editItem(c.table.currentItem())
    field = c.table.findChild(QLineEdit)
    qtbot.waitUntil(field.hasFocus)
    field.setText("保存テスト")
    qtbot.keyClick(field, Qt.Key.Key_S, Qt.KeyboardModifier.ControlModifier)
    assert c.project.clips[1].name == "保存テスト"
    assert project.load(c.path) == c.project
    assert c.close()
    reopened = Composer()
    qtbot.addWidget(reopened)
    assert reopened.size() == c.size()

def test_verify_reports_individual_values_and_mapping(edit, caplog):
    rows = [replace(c.track, start=c.offset, end=c.end, uid=i+1,
                    default=c.clip_id in (edit.main, edit.default_audio)) for i,c in enumerate(edit.active)]
    rows[0] = replace(rows[0], codec="hevc", packets=7, signature="bad", end=rows[0].end+5*MS)
    with pytest.raises(ValueError, match="パケットSHA-256") as error:
        mux.verify(edit, rows)
    assert "期待 80、実測 7" in str(error.value) and "終了PTS" in str(error.value)
    for field in ("種類", "Codec", "CH名称", "言語", "Default Flag", "開始PTS", "終了PTS",
                  edit.main, edit.sources[0].source_id, "in(mux,index,uid)", "out(slot,mux,index,uid)"):
        assert field in caplog.text
    assert "dont_normalize_parameter_sets" not in mux.arguments(edit, edit.sources[0].path.parent)
    caplog.clear()
    with pytest.raises(ValueError, match="出力トラック数"):
        mux.verify(edit, rows[:-1])
    assert f"期待 {len(rows)}、実測 {len(rows)-1}" in caplog.text
    assert edit.active[-1].clip_id in caplog.text and "out(slot,mux,index,uid)" in caplog.text
