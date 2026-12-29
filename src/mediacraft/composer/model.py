"""The edit timeline contains no mpv session IDs. All times are integer ns."""
from dataclasses import dataclass, field, replace
from pathlib import Path
from uuid import uuid4

from mediacraft.chapters.model import Chapter, ChapterModel, SECOND


def file_key(stat):
    return f"{stat.st_dev}:{stat.st_ino}"


def new_id():
    return uuid4().hex


@dataclass(frozen=True)
class Track:
    kind: str
    mux_id: int
    index: int
    uid: int
    codec: str
    start: int
    end: int
    packets: int
    signature: str
    title: str = ""
    language: str = "und"
    fps: float = 0.
    default: bool = False
    number: int = field(default=0, compare=False)
    width: int = field(default=0, compare=False)
    height: int = field(default=0, compare=False)
    channels: int = field(default=0, compare=False)
    sample_rate: int = field(default=0, compare=False)

    def matches_stream(self, other):
        fixed = ("kind", "index", "mux_id", "uid", "codec", "title", "language", "default")
        details = ("number", "width", "height", "channels", "sample_rate")
        return (all(getattr(self, k) == getattr(other, k) for k in fixed)
                and all(not getattr(self, k) or getattr(self, k) == getattr(other, k) for k in details))

    @property
    def duration(self):
        return self.end - self.start


@dataclass(frozen=True)
class Source:
    path: Path
    size: int
    modified: int
    digest: str
    tracks: tuple[Track, ...]
    chapters: tuple[Chapter, ...] = ()
    warning: str = ""
    source_id: str = field(default_factory=new_id)
    file_id: str = ""
    sample: str = ""
    container: str = ""

    def matches_streams(self, tracks):
        return len(self.tracks) == len(tracks) and all(
            t.matches_stream(u) for t, u in zip(self.tracks, tracks))

    def check(self):
        try:
            stat = self.path.stat()
        except OSError as exc:
            raise ValueError(f"素材が見つかりません。再リンクしてください。{self.path}") from exc
        if ((stat.st_size, stat.st_mtime_ns) != (self.size, self.modified)
                or self.file_id and self.file_id != file_key(stat)):
            raise ValueError(f"素材が変更されています。再リンクしてください。{self.path}")

    def relink(self, candidate):
        if (self.size != candidate.size or not self.matches_streams(candidate.tracks)
                or self.digest != candidate.digest or self.tracks != candidate.tracks
                or not self.digest and (not self.sample or self.sample != candidate.sample)):
            raise ValueError("内容またはトラック構成が元の素材と異なります。別の素材として追加してください。")
        return replace(candidate, source_id=self.source_id)


@dataclass(frozen=True)
class Clip:
    source_id: str
    track: Track
    offset: int
    name: str
    language: str
    enabled: bool = True
    clip_id: str = field(default_factory=new_id)

    @property
    def end(self):
        return self.offset + self.track.duration


@dataclass(frozen=True)
class EditTarget:
    source_id: str
    identity: tuple
    attachment_hash: str
    saved_ns: dict
    playback_hash: str = ""


@dataclass(frozen=True)
class Project:
    sources: tuple[Source, ...] = ()
    clips: tuple[Clip, ...] = ()
    main: str = ""
    default_audio: str = ""
    chapters: tuple[Chapter, ...] = ()
    preview: dict = field(default_factory=dict)
    target: EditTarget | None = None

    def physical(self, clip):
        return clip.track.start - self.clip(self.main).track.start

    def correction(self, clip):
        return clip.offset - self.physical(clip)

    def saved_correction(self, clip):
        values = self.target.saved_ns
        return values[str(clip.track.uid)] - values[str(self.clip(self.main).track.uid)]

    @property
    def editing_mkv(self):
        return bool(self.target and self.main and len(self.sources) == 1
                    and self.sources[0].source_id == self.target.source_id)

    def clip(self, key):
        return next(c for c in self.clips if c.clip_id == key)

    def source(self, key):
        return next(s for s in self.sources if s.source_id == key)

    @property
    def duration(self):
        return self.clip(self.main).end if self.main else 0

    @property
    def active(self):
        return tuple(c for c in self.clips if c.enabled)

    @property
    def shift(self):
        return -min([0] + [c.offset for c in self.active])

    @property
    def outside(self):
        return tuple(c for c in self.chapters if not 0 <= c.start_ns < self.duration)

    def add(self, source):
        start = min(t.start for t in source.tracks)
        added = tuple(Clip(source.source_id, t, t.start - start,
                           t.title or f"{source.path.stem} · {t.index + 1}", t.language)
                      for t in source.tracks)
        project = replace(self, sources=self.sources + (source,), clips=self.clips + added)
        for kind, key in (("video", "main"), ("audio", "default_audio")):
            choices = [c for c in added if c.track.kind == kind]
            if choices and not getattr(project, key):
                first = next((c for c in choices if c.track.default), choices[0])
                if kind == "video":
                    project = project.rebase(first.clip_id)
                    if not project.chapters:
                        project = project.import_chapters()
                else:
                    project = replace(project, default_audio=first.clip_id)
        return project

    def import_chapters(self):
        ref = self.clip(self.main)
        return replace(self, chapters=tuple(replace(c, start_ns=c.start_ns - ref.track.start)
                                            for c in self.source(ref.source_id).chapters))

    def rebase(self, key):
        ref = self.clip(key)
        if not ref.enabled or ref.track.kind != "video":
            raise ValueError("採用する映像を選んでください。")
        shift = self.physical(ref) if self.editing_mkv else ref.offset
        return replace(self, main=key,
                       clips=tuple(replace(c, offset=c.offset - ref.offset) for c in self.clips),
                       chapters=tuple(replace(c, start_ns=c.start_ns - shift) for c in self.chapters))

    def move(self, key, offset, grouped):
        clip = self.clip(key)
        delta = offset - clip.offset
        if not delta:
            return self
        def selected(c):
            return c.source_id == clip.source_id if grouped else c.clip_id == key
        if self.main and selected(self.clip(self.main)):
            raise ValueError("基準映像は動かせません。同じ素材の別CHは「素材単位」をオフにしてください。")
        return replace(self, clips=tuple(replace(c, offset=c.offset + delta) if selected(c) else c
                                         for c in self.clips))

    def reset_offset(self, key, grouped):
        clip = self.clip(key)
        tracks = self.source(clip.source_id).tracks
        origin = min(t.start for t in tracks)
        if self.main and self.clip(self.main).source_id == clip.source_id:
            origin = self.clip(self.main).track.start
        return self.move(key, clip.track.start - origin, grouped)

    def edit_chapter(self, ns, index=None, title=None):
        # Allow each out-of-range marker to be repaired without discarding the
        # others. Validate the visible subset using the player's normal rules.
        if index is not None:
            old = self.chapters[index]
            items = self.chapters[:index] + self.chapters[index+1:]
            revised = replace(old, start_ns=ns, title=old.title if title is None else title)
            visible = [c for c in items if 0 <= c.start_ns < self.duration]
            ChapterModel.validate(sorted([*visible, revised], key=lambda c: c.start_ns), self.duration)
            items = (*items, revised)
        else:
            model = ChapterModel(tuple(c for c in self.chapters if 0 <= c.start_ns < self.duration))
            model.put(ns, self.duration)
            items = (*model.items, *self.outside)
        return replace(self, chapters=tuple(sorted(items, key=lambda c: c.start_ns)))

    def set_clips(self, clips):
        # Do not silently shift the time origin when deleting the reference.
        active = {c.clip_id for c in clips if c.enabled}
        if self.main and self.main not in active:
            if any(c.enabled and c.track.kind == "video" for c in clips) or self.chapters:
                raise ValueError("先に別の基準映像を指定するか、ほかの映像とチャプターを外してください。")
        audio = self.default_audio if self.default_audio in active else next(
            (c.clip_id for c in clips if c.enabled and c.track.kind == "audio"), "")
        main = self.main if self.main in active else ""
        project = replace(self, clips=tuple(clips), main=main, default_audio=audio)
        if not main:
            first = next((c for c in clips if c.enabled and c.track.kind == "video"), None)
            if first:
                project = project.rebase(first.clip_id)
        return project

    def remove(self, clip, whole):
        keep = tuple(c for c in self.clips if c != clip and (not whole or c.source_id != clip.source_id))
        project = self.set_clips(keep)
        sources = tuple(s for s in self.sources if any(c.source_id == s.source_id for c in keep))
        target = self.target
        if target and not any(s.source_id == target.source_id for s in sources):
            target = None
        return replace(project, sources=sources, target=target)

    def step(self, key, direction, grouped):
        fps = self.clip(self.main).track.fps if self.main else 0
        if not fps:
            raise ValueError("基準映像のフレームレートが不明です。")
        return self.move(key, self.clip(key).offset + direction * round(SECOND / fps), grouped)
