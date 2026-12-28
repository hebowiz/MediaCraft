"""Session-only track identities and conversions between mpv and reference time."""
from dataclasses import dataclass, replace
from threading import Event

from mediacraft.media.av_loader import load_av

NS = 1_000_000_000


@dataclass(frozen=True)
class MediaTrack:
    kind: str
    id: int
    index: int
    title: str
    codec: str
    language: str
    default: bool
    forced: bool
    selected: bool
    selectable: bool
    width: int = 0
    height: int = 0
    par: float = 1
    fps: float = 0
    channels: int = 0
    layout: str = ""
    rotation: int = 0
    start: int = 0
    end: int = 0

    @property
    def label(self):
        detail = self.layout
        if self.kind == "video":
            detail = f"{self.width}×{self.height} / {self.fps:g} fps"
        elif not detail or detail.startswith("unknown"):
            detail = f"{self.channels} ch"
        return " · ".join(filter(None, [f"CH {self.id}", self.title, self.language, self.codec,
                                         detail, "既定" if self.default else ""]))


def identify(rows):
    tracks = []
    for r in rows:
        kind = r["type"]
        allowed = (kind in ("video", "audio") and not any(r.get(k) for k in
                   ("image", "albumart", "external", "dependent")))
        tracks.append(MediaTrack(
            kind, r["id"], r.get("ff-index", -1), r.get("title", ""), r.get("codec", ""),
            r.get("lang", ""), bool(r.get("default")), bool(r.get("forced")),
            bool(r.get("selected")), allowed, r.get("demux-w", 0), r.get("demux-h", 0),
            r.get("demux-par") or 1, r.get("demux-fps") or 0,
            r.get("demux-channel-count", 0), r.get("demux-channels", ""), r.get("demux-rotation", 0)))
    return tuple(tracks)


@dataclass(frozen=True)
class Strip:
    enabled: bool
    gain: int = 0
    pan: int = 0
    mute: bool = False
    solo: bool = False

    def levels(self, mono, soloing):
        if self.mute or not self.enabled or (soloing and not self.solo):
            return 0., 0.
        volume = 10 ** (self.gain / 20)
        balance = self.pan / 100
        if mono:
            return volume * ((1 - balance) / 2) ** .5, volume * ((1 + balance) / 2) ** .5
        return volume * min(1, 1 - balance), volume * min(1, 1 + balance)


@dataclass(frozen=True)
class Inset:
    track: MediaTrack
    corner: str = "br"
    percent: int = 30


@dataclass(frozen=True)
class Plan:
    tracks: tuple[MediaTrack, ...]
    origin: int
    reference: MediaTrack | None
    display: MediaTrack | None
    audio: MediaTrack | None
    mixer: tuple[Strip, ...] = ()
    inset: Inset | None = None
    preroll: float = 2.

    def matches(self, tracks, origin):
        def signature(items):
            return [(t.kind, t.id, t.index, t.codec, t.width, t.height, t.channels, t.selectable)
                    for t in items if t.kind in ("audio", "video")]

        return self.origin == origin and signature(self.tracks) == signature(tracks)

    @property
    def offset(self):
        return (self.reference.start - self.origin) / NS if self.reference else 0

    @property
    def duration(self):
        return (self.reference.end - self.reference.start) / NS if self.reference else None

    def relative(self, seconds):
        t = max(0., seconds - self.offset)
        return min(t, self.duration) if self.reference else t

    def absolute(self, seconds):
        return self.offset + self.relative(seconds + self.offset)

    def choices(self, kind):
        return [t for t in self.tracks if t.selectable and t.kind == kind]


def tail_end(container, stream, cancel):
    from mediacraft.chapters.model import parse_time

    hint = container.duration * 1000
    try:
        hint = parse_time(stream.metadata.get("DURATION", ""), xml=True)
    except ValueError:
        if stream.duration:
            hint = round(((stream.start_time or 0) + stream.duration) * stream.time_base * NS)
    container.seek(max(0, int((hint - 5 * NS) / NS / stream.time_base)), stream=stream)
    end = 0
    for n, pkt in enumerate(container.demux(stream)):
        if cancel.is_set() or n >= 20000:
            return 0
        if pkt.pts is not None and pkt.duration > 0:
            end = max(end, round((pkt.pts + pkt.duration) * pkt.time_base * NS))
    return end


def probe(path, tracks, origin, cancel: Event):
    """Check FFmpeg stream identity and presentation bounds, without decoding video."""
    videos = {}
    starts, ends = {}, {}
    keyframes = {}
    preroll = 2.
    seen = set()
    with load_av().open(str(path)) as container:
        for t in tracks:
            if not t.selectable:
                continue
            if t.index in seen or not 0 <= t.index < len(container.streams):
                raise ValueError("トラックの対応が不明です。")
            seen.add(t.index)
            stream = container.streams[t.index]
            codec = stream.codec_context
            if stream.type != t.kind or codec is None or codec.codec.name != t.codec:
                raise ValueError("コーデックの対応を確認できません。")
            if t.kind == "audio" and stream.start_time is not None:
                starts[t.index] = round(stream.start_time * stream.time_base * NS)
            if t.kind == "video":
                if (stream.width, stream.height) != (t.width, t.height):
                    raise ValueError("映像サイズの対応を確認できません。")
                videos[t.index] = stream
        if videos:
            # Duration tags are only hints. Measure actual presentation bounds.
            for n, pkt in enumerate(container.demux(*videos.values())):
                if cancel.is_set():
                    return
                if n >= 512 and all(i in starts for i in videos) and container.duration:
                    ends.clear()
                    for index, stream in videos.items():
                        ends[index] = tail_end(container, stream, cancel)
                        if cancel.is_set():
                            return
                    break
                if n >= 20000:
                    raise ValueError("映像の開始時刻を確認できません。")
                if pkt.pts is not None:
                    i = pkt.stream.index
                    pts = round(pkt.pts * pkt.time_base * NS)
                    starts[i] = min(starts.get(i, pts), pts)
                    if pkt.is_keyframe:
                        preroll = max(preroll, (pts - keyframes.get(i, pts)) / NS)
                        keyframes[i] = pts
                    if pkt.duration > 0:
                        end = round((pkt.pts + pkt.duration) * pkt.time_base * NS)
                        ends[i] = max(ends.get(i, end), end)
        tracks = tuple(replace(t, start=starts.get(t.index, 0), end=ends.get(t.index, 0))
                       if t.selectable else t for t in tracks)
    plan = Plan(tracks, origin, None, None, None)
    video = plan.choices("video")
    audio = plan.choices("audio")
    reference = next((v for v in video if v.default), video[0] if video else None)
    if reference and (reference.end <= reference.start or reference.start < origin):
        raise ValueError("基準映像の範囲を確認できません。")
    return replace(plan, reference=reference, display=reference, preroll=min(10., preroll),
                   audio=next((a for a in audio if a.selected), audio[0] if audio else None))


def fit(ref, track, percent):
    # Convert display aspect to pixels on the reference canvas.
    ratio = track.width * track.par / (track.height * ref.par)
    width = min(ref.width * percent / 100, ref.height * ratio)
    return max(2, int(width / 2) * 2), max(2, int(width / ratio / 2) * 2)


def video_graph(plan):
    ref, view, inset = plan.reference, plan.display, plan.inset
    if not inset and view == ref:
        return ""
    if any(t.rotation for t in (ref, view, inset.track if inset else None) if t):
        raise ValueError("回転情報がある映像は合成できません。基準映像と表示映像を合わせてください。")
    if inset and (inset.track == view or not 15 <= inset.percent <= 55
                  or inset.corner not in ("tl", "tr", "bl", "br")):
        raise ValueError("小画面の映像・サイズ・位置を確認してください。")
    filters = []
    stage = f"[vid{ref.id}]"
    mini = f"[vid{inset.track.id}]" if inset else None
    overlay = "eof_action=pass:repeatlast=0"
    if view != ref:
        # Keep the reference PTS even during gaps in the displayed stream.
        if inset and inset.track == ref:
            filters.append(f"{stage}split[base][copy]")
            stage, mini = "[base]", "[copy]"
        w, h = fit(ref, view, 100)
        filters.append(f"{stage}drawbox=color=black:t=fill[clock]")
        filters.append(f"[vid{view.id}]scale={w}:{h}[view]")
        output = "[stage]" if inset else "[vo]"
        filters.append(f"[clock][view]overlay=x=(W-w)/2:y=(H-h)/2:{overlay}{output}")
        stage = output
    if inset:
        w, h = fit(ref, inset.track, inset.percent)
        x = "W-w" if inset.corner[1] == "r" else "0"
        y = "H-h" if inset.corner[0] == "b" else "0"
        filters.append(f"{mini}scale={w}:{h}[mini]")
        filters.append(f"{stage}[mini]overlay=x={x}:y={y}:{overlay}[vo]")
    return ";".join(filters)


def audio_graph(plan):
    if not plan.mixer:
        return ""
    soloing = any(s.solo and s.enabled for s in plan.mixer)
    filters, outputs = [], []
    sounds = plan.choices("audio")
    # Padding from zero on every seek is expensive on hour-long recordings.
    pad = ":first_pts=0" if len({t.start for t in sounds}) > 1 else ""
    for t, strip in zip(sounds, plan.mixer, strict=True):
        mono = t.channels == 1
        left, right = strip.levels(mono, soloing)
        label = f"[mix{t.id}]"
        outputs.append(label)
        filters.append(
            f"[aid{t.id}]aresample=48000:async=1{pad},"
            f"aformat=sample_fmts=fltp:channel_layouts={'mono' if mono else 'stereo'},"
            f"pan=stereo|c0={left:.8f}*c0|c1={right:.8f}*c{0 if mono else 1}{label}")
    filters.append("".join(outputs) + f"amix=inputs={len(outputs)}:duration=longest:normalize=0,"
                   "alimiter=limit=0.95:level=0:latency=1[ao]")
    return ";".join(filters)


def graph(plan):
    return ";".join(filter(None, (audio_graph(plan), video_graph(plan))))
