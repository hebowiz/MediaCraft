"""A virtual timeline for the editor. No media bytes are staged here."""
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory

from mediacraft.chapters.model import SECOND, MS
from mediacraft.player import configuration
from mediacraft.player.channels import Plan, identify


def segment(project, clip):
    source = project.source(clip.source_id)
    path = str(source.path)
    # EDL positions are absolute input PTS. Match the single rounding of
    # --sync in the final export, including a non-integer project shift.
    delta = clip.offset + project.shift - clip.track.start
    start = project.shift - ((delta + MS // 2) // MS) * MS
    return (f"!track_meta,title=mc{clip.clip_id};!no_chapters;"
            f"%{len(path.encode('utf8'))}%{path},{start/SECOND:.9f},{project.duration/SECOND:.9f}")


def timeline(project, keys):
    # One independent time transform per clip, even on the same input file.
    return "edl://" + ";!new_stream;".join(segment(project, project.clip(k)) for k in keys)


class Direct:
    """Stable stream order for the life of this set of active clips."""

    def __init__(self, project):
        self.project = project
        self.keys = (project.main, *(c.clip_id for c in project.active if c.clip_id != project.main))
        self.ids = dict(enumerate(self.keys))
        self.temp = TemporaryDirectory(prefix="MediaCraft-EDL-")
        self.folder = Path(self.temp.name)
        self.path = self.folder / "timeline.edl"
        self.path.write_bytes(("# mpv EDL v0\n" + timeline(project, self.keys)[6:]).encode("utf8"))

    def cleanup(self):
        self.temp.cleanup()

    def plan(self, project, rows):
        tracks = []
        for i, key in self.ids.items():
            clip = project.clip(key)
            source = project.source(clip.source_id)
            stream = clip.track
            expected = sorted(source.tracks, key=lambda t: t.index)
            group = [r for r in rows if r.get("title") == "mc"+key and r["type"] in ("audio", "video")]
            if len(group) != len(expected):
                raise ValueError(f"{clip.name} の入力トラック数が一致しません。")
            row = group[expected.index(stream)]
            track, = identify([row])
            codec = {"mp3float": "mp3"}.get(stream.codec, stream.codec)
            if (not track.selectable or track.kind != stream.kind or track.codec not in (codec, stream.codec)
                    or (getattr(stream, 'number', 0) and track.number != stream.number)):
                raise ValueError(f"{clip.name} の入力トラックの対応を確認できません。")
            tracks.append(replace(track, index=i, title=clip.name, language=clip.language,
                                  default=key in (project.main, project.default_audio),
                                  start=clip.offset, end=clip.end))
        base = Plan(tuple(tracks), 0, None, None, None, preroll=.08)
        return configuration.apply(base, self.ids, project.preview, project.main, project.default_audio)
