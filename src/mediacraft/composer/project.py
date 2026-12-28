"""Versioned project format and crash-safe replacement of project files only."""
from dataclasses import asdict
import json
import math
import os
from pathlib import Path
import re
import tempfile

from mediacraft.chapters.model import Chapter
from mediacraft.composer.model import Clip, Project, Source, Track
from mediacraft.player.channels import Inset, Strip


def relative(path, folder):
    try:
        return os.path.relpath(path, folder)
    except ValueError:
        return str(path)


def encode(project, folder):
    sources = []
    for s in project.sources:
        tracks = [dict(asdict(t), start=str(t.start), end=str(t.end), uid=str(t.uid)) for t in s.tracks]
        sources.append(dict(sourceId=s.source_id, path=relative(s.path, folder), size=s.size,
                            modifiedNs=str(s.modified), digest=s.digest, tracks=tracks,
                            chapters=markers(s.chapters), warning=s.warning))
    clips = [dict(clipId=c.clip_id, sourceId=c.source_id, muxId=c.track.mux_id,
                  offsetNs=str(c.offset), name=c.name, language=c.language, enabled=c.enabled)
             for c in project.clips]
    return dict(schemaVersion=1, sources=sources, clips=clips, main=project.main,
                defaultAudio=project.default_audio, chapters=markers(project.chapters),
                preview=project.preview)


def markers(items):
    return [dict(uid=str(c.uid), startNs=str(c.start_ns), title=c.title) for c in items]


def require(ok):
    if not ok:
        raise ValueError("プロジェクトの値またはトラックの対応が不正です。")


def integer(value):
    require(isinstance(value, str) and re.fullmatch(r"-?\d{1,20}", value))
    return int(value)


def read_markers(rows):
    items = tuple(Chapter(integer(m["uid"]), integer(m["startNs"]), m["title"]) for m in rows)
    require(len({c.uid for c in items}) == len(items))
    require(all(0 < c.uid < 2**64 and abs(c.start_ns) < 2**63 and isinstance(c.title, str) for c in items))
    return items


def validate_preview(data):
    require(isinstance(data, dict))
    if not data:
        return
    for key in ("large", "audio"):
        require(isinstance(data[key], str))
    require(isinstance(data["insets"], list) and len(data["insets"]) <= 1)
    for row in data["insets"]:
        require(isinstance(row["clipId"], str))
        options = row["options"]
        item = Inset(None, **options)
        require(item.corner in ("tl", "tr", "bl", "br", "custom")
                and 0 <= item.x <= 1 and 0 <= item.y <= 1 and 15 <= item.percent <= 55
                and type(item.border_enabled) is bool and type(item.border_width) is int
                and 1 <= item.border_width <= 4 and re.fullmatch("#[0-9a-fA-F]{6}", item.border_color))
    require(isinstance(data["mixer"], dict))
    for value in data["mixer"].values():
        strip = Strip(**value)
        require(all(type(v) is bool for v in (strip.enabled, strip.mute, strip.solo))
                and type(strip.gain) is int and -60 <= strip.gain <= 12
                and type(strip.pan) is int and -100 <= strip.pan <= 100)


def decode(data, folder):
    if data["schemaVersion"] != 1:
        raise ValueError("対応していないプロジェクトのバージョンです。")
    sources, clips = {}, {}
    for row in data["sources"]:
        key = row["sourceId"]
        require(key not in sources and re.fullmatch("[0-9a-f]{32}", key))
        tracks = tuple(Track(**dict(t, start=integer(t["start"]), end=integer(t["end"]),
                                    uid=integer(t["uid"]))) for t in row["tracks"])
        require(tracks and len({t.mux_id for t in tracks}) == len(tracks))
        for t in tracks:
            require(t.kind in ("video", "audio") and 0 < t.duration < 2**63 and math.isfinite(t.fps)
                    and t.fps >= 0 and type(t.mux_id) is int and t.mux_id >= 0)
        sources[key] = Source((folder / row["path"]).resolve(), row["size"], integer(row["modifiedNs"]),
                              row["digest"], tracks, read_markers(row["chapters"]), row["warning"], key)
    used = set()
    for row in data["clips"]:
        key = row["clipId"]
        require(key not in clips and re.fullmatch("[0-9a-f]{32}", key))
        source = sources[row["sourceId"]]
        track = next(t for t in source.tracks if t.mux_id == row["muxId"])
        pair = (source.source_id, track.mux_id)
        require(pair not in used and isinstance(row["language"], str) and isinstance(row["name"], str)
                and type(row["enabled"]) is bool and abs(integer(row["offsetNs"])) < 2**62)
        used.add(pair)
        clips[key] = Clip(source.source_id, track, integer(row["offsetNs"]), row["name"],
                          row["language"], row["enabled"], key)
    project = Project(tuple(sources.values()), tuple(clips.values()), data["main"], data["defaultAudio"],
                      read_markers(data["chapters"]), data["preview"])
    for key, kind in [(project.main, "video"), (project.default_audio, "audio")]:
        choices = [c.clip_id for c in project.active if c.track.kind == kind]
        require(key in choices if choices else key == "")
    require(not project.main or project.clip(project.main).offset == 0)
    validate_preview(project.preview)
    return project


def load(path):
    try:
        if path.stat().st_size > 32 * 1024**2:
            raise ValueError("プロジェクトが32 MiBを超えています。")
        return decode(json.loads(path.read_text(encoding="utf-8-sig")), path.parent)
    except (KeyError, TypeError, AttributeError, OverflowError, RecursionError, StopIteration) as exc:
        raise ValueError("プロジェクトを読み込めません。形式を確認してください。") from exc


def save(project, path):
    path = Path(path).absolute()
    if (path.suffix.lower() != ".mcproj" or path.is_symlink()
            or any(s.path == path.resolve() or (path.exists() and s.path.exists()
                   and path.samefile(s.path)) for s in project.sources)):
        raise ValueError("素材とは別の .mcproj ファイルを指定してください。")
    if path.exists():
        load(path)  # Never replace an unrelated file.
    raw = json.dumps(encode(project, path.parent), ensure_ascii=False, allow_nan=False, indent=2)
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as out:
        temp = Path(out.name)
    try:
        with temp.open("w", encoding="utf8") as file:
            file.write(raw)
            file.flush()
            os.fsync(file.fileno())
        if load(temp) != project:
            raise ValueError("保存内容の再検査に失敗しました。")
        temp.replace(path)
    finally:
        temp.unlink(missing_ok=True)
