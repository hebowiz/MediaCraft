"""A virtual timeline for the editor. No media bytes are staged here."""
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory

from mediacraft.chapters.model import SECOND, MS
from mediacraft.player import configuration
from mediacraft.player.channels import Plan, identify
from mediacraft.player.timing import segment as input_segment


def input_start(project, clip):
    # EDL positions are absolute input PTS. Match the single rounding of
    # --sync in the final export, including a non-integer project shift.
    ref = project.clip(project.main)
    if project.editing_mkv:
        return clip.track.start - clip.offset

    def sync(c):
        delta = c.offset + project.shift - c.track.start
        return ((delta + MS // 2) // MS) * MS

    return ref.track.start + sync(ref) - sync(clip)


def segment(project, clip):
    path = str(project.source(clip.source_id).path)
    start = input_start(project, clip)
    length = project.duration if clip.clip_id == project.main else max(clip.end, project.duration) + SECOND
    return input_segment(path, "mc"+clip.clip_id, start, length)


def timeline(project, keys):
    # One independent time transform per clip, even on the same input file.
    # With two video inputs from one MKV the last selected video stream
    # drives mpv's seek. A late camera must not advance the reference clock.
    if project.editing_mkv and sum(project.clip(k).track.kind == "video" for k in keys) > 1:
        keys = [k for k in keys if k != project.main] + [project.main]
    return "edl://" + ";!new_stream;".join(segment(project, project.clip(k)) for k in keys)


class Direct:
    """Stable stream order for the life of this set of active clips."""

    def __init__(self, project):
        self.base = self.project = project
        self.keys = (project.main, *(c.clip_id for c in project.active if c.clip_id != project.main))
        self.ids = dict(enumerate(self.keys))
        self.temp = TemporaryDirectory(prefix="MediaCraft-EDL-")
        self.folder = Path(self.temp.name)
        self.path = self.folder / "timeline.edl"
        self.path.write_bytes(("# mpv EDL v0\n" + timeline(project, self.keys)[6:]).encode("utf8"))

    def shifts(self, project):
        return {i: input_start(self.base, self.base.clip(key)) - input_start(project, project.clip(key))
                for i, key in self.ids.items()}

    def can_shift(self, project, plan):
        # EDL has already clipped anything before zero. Moving a trimmed
        # stream back to the right needs a fresh partition at that boundary.
        for i, delta in self.shifts(project).items():
            key = self.ids[i]
            clip = self.base.clip(key)
            if (abs(delta) > 250 * MS or delta > 0 and clip.offset < 0
                    or delta and not plan.mixer and plan.audio and plan.audio.index == i
                    and not (project.editing_mkv and plan.audio.sample_rate)):
                return False
        return True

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
                    or (stream.number and track.number != stream.number)):
                raise ValueError(f"{clip.name} の入力トラックの対応を確認できません。")
            tracks.append(replace(track, index=i, title=clip.name, language=clip.language,
                                  default=key in (project.main, project.default_audio),
                                  sample_rate=track.sample_rate or stream.sample_rate,
                                  start=clip.offset, end=clip.end))
        preroll = max(.08, max(self.shifts(project).values()) / SECOND)
        base = Plan(tuple(tracks), 0, None, None, None, preroll=preroll)
        return configuration.apply(base, self.ids, project.preview, project.main, project.default_audio)
