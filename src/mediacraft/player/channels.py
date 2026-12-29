"""Session-only track identities and conversions between mpv and reference time."""
from mediacraft import telemetry
from dataclasses import dataclass, field, replace
import re
from threading import Event

from mediacraft.media.av_loader import load_av, uses_sample_timing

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
    number: int = 0
    sample_rate: int = 0
    presentation: tuple[float, ...] = field(default=(), repr=False, compare=False)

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
            r.get("demux-channel-count", 0), r.get("demux-channels", ""), r.get("demux-rotation", 0),
            number=r.get("src-id", 0), sample_rate=r.get("demux-samplerate") or 0))
    return tuple(tracks)


@dataclass(frozen=True)
class Strip:
    enabled: bool
    gain: int = 0
    pan: int = 0
    mute: bool = False
    solo: bool = False

    def _gain(self, soloing: bool) -> float:
        if self.mute or not self.enabled or (soloing and not self.solo):
            return 0.
        return 10 ** (self.gain / 20)

    def mono_levels(self, soloing: bool) -> tuple[float, float]:
        gain = self._gain(soloing)
        p = self.pan / 100
        return gain * ((1 - p) / 2) ** .5, gain * ((1 + p) / 2) ** .5

    def stereo_matrix(self, soloing: bool) -> tuple[float, float, float, float]:
        """Return Lin and Rin coefficients for Lout, then for Rout."""
        gain = self._gain(soloing)
        p = self.pan / 100
        to_left, to_right = max(0., -p), max(0., p)
        return (gain * (1 - to_right), gain * to_left,
                gain * to_right, gain * (1 - to_left))


@dataclass(frozen=True)
class Inset:
    track: MediaTrack
    corner: str = "br"
    percent: float = 30
    # Preferred top-left fractions for "custom". Clamp only when rendering
    # so swapping back from a taller inset restores the requested position.
    x: float = 0.
    y: float = 0.
    border_enabled: bool = True
    border_color: str = "#FFFFFF"
    border_width: int = 2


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
    timing: tuple[tuple[int, int], ...] = ()
    unresolved: frozenset[int] = frozenset()

    def delay(self, track):
        if not self.timing or not track:
            return 0
        values = dict(self.timing)
        return values[track.index] - values[self.reference.index]

    def matches(self, tracks, origin):
        def signature(items):
            return [(t.kind, t.id, t.index, t.number, t.codec, t.width, t.height, t.channels, t.selectable)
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


@telemetry.trace("channels.tail")
def tail_end(container, stream, cancel, start=0):
    from mediacraft.chapters.model import parse_time

    hint = container.duration * 1000
    try:
        hint = parse_time(stream.metadata.get("DURATION", ""), xml=True)
        if stream.metadata.get("_STATISTICS_WRITING_APP", "").startswith("mkvmerge "):
            hint += start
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


def _audio_start(packet):
    if uses_sample_timing(packet.stream):
        for frame in packet.decode():
            if frame.pts is not None:
                return round(frame.pts * frame.time_base * NS)
    elif packet.size and packet.pts is not None:
        return round(packet.pts * packet.time_base * NS)
    return None


def playback_tracks(tracks, package):
    """Only defer a track if the initial configuration cannot consume it."""
    plan = Plan(tracks, 0, None, None, None)
    video, audio = plan.choices("video"), plan.choices("audio")
    ref = next((v for v in video if v.default), video[0] if video else None)
    sound = next((a for a in audio if a.default), next((a for a in audio if a.selected),
                 audio[0] if audio else None))
    required = {t.index for t in (ref,sound) if t}
    if package and package.raw:
        saved = package.restore(plan)
        if saved.timing:
            return None
        required.update(t.index for t in (saved.reference,saved.display,saved.audio,
                        saved.inset.track if saved.inset else None) if t)
        if saved.mixer:
            required.update(t.index for t in audio)
    return required


@telemetry.trace("channels.probe", path_arg=0)
def probe(path, tracks, origin, cancel: Event, *, preview=False, priority=None):
    """Check FFmpeg stream identity and presentation bounds, without decoding video."""
    deferred = frozenset()
    videos = {}
    audio_streams = {}
    starts, ends = {}, {}
    keyframes = {}
    presentation = {}
    preroll = 2.
    seen = set()
    with load_av().open(str(path)) as container:
        matroska = "matroska" in container.format.name
        measure_audio = preview or (matroska and any(t.selectable and t.kind == "video" for t in tracks))
        for t in tracks:
            if not t.selectable:
                continue
            if t.index in seen or not 0 <= t.index < len(container.streams):
                raise ValueError("トラックの対応が不明です。")
            seen.add(t.index)
            stream = container.streams[t.index]
            codec = stream.codec_context
            if (stream.type != t.kind or codec is None
                    or t.codec not in (codec.codec.name, codec.codec.canonical_name)):
                raise ValueError("コーデックの対応を確認できません。")
            if t.kind == "audio":
                # Matroska late tracks can inherit the container start. Decode
                # only up to the first usable sample for codecs with priming.
                if measure_audio:
                    audio_streams[t.index] = stream
                elif stream.start_time is not None:
                    starts[t.index] = round(stream.start_time * stream.time_base * NS)
            if t.kind == "video":
                if (stream.width, stream.height) != (t.width, t.height):
                    raise ValueError("映像サイズの対応を確認できません。")
                videos[t.index] = stream
        if videos:
            # Duration tags are only hints. Measure actual presentation bounds.
            pending = set(videos) | set(audio_streams)
            video_packets = 0
            scanned = 0
            for pkt in container.demux(*videos.values(), *audio_streams.values()):
                scanned += pkt.size
                if pending and not preview and scanned > 1024**3:
                    telemetry.event("channels.limit", bytes=scanned, pending=sorted(pending))
                    raise ValueError("1 GiB以内で開始位置を確認できないCHがあります。")
                if cancel.is_set():
                    return
                i = pkt.stream.index
                if i in audio_streams:
                    if i in pending:
                        start = _audio_start(pkt)
                        if start is not None:
                            starts[i] = start
                            telemetry.event("track.first", index=i, ns=start, video_packets=video_packets)
                            pending.remove(i)
                    continue
                if (video_packets >= 512 and pending and matroska and container.duration
                        and priority is not None and pending.isdisjoint(priority)):
                    deferred = frozenset(pending)
                    pending.clear()
                    telemetry.event("channels.deferred", indices=sorted(deferred))
                if video_packets >= 512 and not pending and container.duration:
                    telemetry.event("channels.head", bytes=scanned, video_packets=video_packets)
                    ends.clear()
                    for index, stream in videos.items():
                        if index in deferred:
                            continue
                        ends[index] = tail_end(container, stream, cancel, starts[index])
                        telemetry.event("track.end", index=index, ns=ends[index])
                        if cancel.is_set():
                            return
                    break
                # Only keep scanning past the usual window for unresolved
                # Matroska tracks. The worker checks cancellation per packet.
                if video_packets >= 20000 and not preview and not (pending and matroska):
                    raise ValueError("映像の開始時刻を確認できません。")
                video_packets += 1
                if pkt.pts is not None:
                    pending.discard(i)
                    pts = round(pkt.pts * pkt.time_base * NS)
                    if matroska and video_packets <= 512:
                        presentation.setdefault(i, set()).add(pts / NS)
                    if i not in starts:
                        telemetry.event("track.first", index=i, ns=pts, video_packets=video_packets)
                    starts[i] = min(starts.get(i, pts), pts)
                    if pkt.is_keyframe:
                        preroll = max(preroll, (pts - keyframes.get(i, pts)) / NS)
                        keyframes[i] = pts
                    if pkt.duration > 0:
                        end = round((pkt.pts + pkt.duration) * pkt.time_base * NS)
                        ends[i] = max(ends.get(i, end), end)
            if pending:
                raise ValueError("開始時刻を確認できないトラックがあります。")
        tracks = tuple(replace(t, start=starts.get(t.index, 0), end=ends.get(t.index, 0),
                               presentation=tuple(sorted(presentation.get(t.index, ()))))
                       if t.selectable else t for t in tracks)
    plan = Plan(tracks, origin, None, None, None, unresolved=deferred)
    video = plan.choices("video")
    audio = plan.choices("audio")
    reference = next((v for v in video if v.default), video[0] if video else None)
    if reference and (reference.end <= reference.start or reference.start < origin):
        raise ValueError("基準映像の範囲を確認できません。")
    selected = next((a for a in audio if a.selected), audio[0] if audio else None)
    if matroska:
        selected = next((a for a in audio if a.default), selected)
    return replace(plan, reference=reference, display=reference, preroll=min(10., preroll), audio=selected)


def canvas_aspect(ref, track):
    # Convert display aspect to pixels on the reference canvas.
    return track.width * track.par / (track.height * ref.par)


def fit(ref, track, percent):
    ratio = canvas_aspect(ref, track)
    width = min(ref.width * percent / 100, ref.height * ratio)
    return max(2, int(width / 2) * 2), max(2, int(width / ratio / 2) * 2)


def inset_rect(ref: MediaTrack, inset: Inset) -> tuple[int, int, int, int]:
    """Resolve the stored layout to the even sample grid used by overlay."""
    if (not 15 <= inset.percent <= 55 or inset.corner not in ("tl", "tr", "bl", "br", "custom")
            or not 0 <= inset.x <= 1 or not 0 <= inset.y <= 1):
        raise ValueError("小画面のサイズ・位置を確認してください。")
    w, h = fit(ref, inset.track, inset.percent)
    right, bottom = (ref.width - w) & ~1, (ref.height - h) & ~1
    if inset.corner == "custom":
        x = min(right, 2 * round(inset.x * ref.width / 2))
        y = min(bottom, 2 * round(inset.y * ref.height / 2))
    else:
        x = right if inset.corner[1] == "r" else 0
        y = bottom if inset.corner[0] == "b" else 0
    return x, y, w, h


def video_graph(plan):
    ref, view, inset = plan.reference, plan.display, plan.inset
    if not inset and view == ref:
        return ""
    if any(t.rotation for t in (ref, view, inset.track if inset else None) if t):
        raise ValueError("回転情報がある映像は合成できません。基準映像と表示映像を合わせてください。")
    if inset and inset.track == view:
        raise ValueError("小画面には表示映像と異なる映像を指定してください。")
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
        x, y, w, h = inset_rect(ref, inset)
        if inset.corner != "custom":
            x, y = "W-w" if x else "0", "H-h" if y else "0"
        border = ""
        if inset.border_enabled:
            if (not re.fullmatch(r"#[0-9A-Fa-f]{6}", inset.border_color)
                    or type(inset.border_width) is not int or not 1 <= inset.border_width <= 4):
                raise ValueError("枠線の色・太さを確認してください。")
            # Subsampled chroma would bleed across a one-pixel coloured edge.
            border = (f",format=rgb24,drawbox=x=0:y=0:w=iw:h=ih:"
                      f"color=0x{inset.border_color[1:]}:t={inset.border_width}")
            overlay += ":format=rgb"
        filters.append(f"{mini}scale={w}:{h}{border}[mini]")
        filters.append(f"{stage}[mini]overlay=x={x}:y={y}:{overlay}[vo]")
    return ";".join(filters)


def audio_graph(plan, anchor_seconds=None):
    if not plan.mixer:
        return ""
    soloing = any(s.solo and s.enabled for s in plan.mixer)
    filters, outputs = [], []
    sounds = plan.choices("audio")
    # Padding from zero on every seek is expensive on hour-long recordings.
    staggered = len({t.start for t in sounds}) > 1
    if staggered and anchor_seconds is None:
        anchor_seconds = plan.offset
    # libswresample's default threshold can swallow a 1 ms offset.
    # Keep sub-ms Matroska timestamp rounding out of hard compensation.
    precision = ":min_comp=0.0009:min_hard_comp=0.0009" if staggered else ""
    pad = ""
    for t, strip in zip(sounds, plan.mixer, strict=True):
        if anchor_seconds is not None:
            # swresample first_pts counts input samples, before conversion to 48 kHz.
            if anchor_seconds and not t.sample_rate:
                raise ValueError("音声のサンプリング周波数を確認できません。")
            pad = f":first_pts={round(anchor_seconds * t.sample_rate)}"
        mono = t.channels == 1
        if mono:
            left, right = strip.mono_levels(soloing)
            pan = f"c0={left:.8f}*c0|c1={right:.8f}*c0"
        else:
            a, b, c, d = strip.stereo_matrix(soloing)
            pan = f"c0={a:.8f}*c0+{b:.8f}*c1|c1={c:.8f}*c0+{d:.8f}*c1"
        label = f"[mix{t.id}]"
        outputs.append(label)
        filters.append(
            f"[aid{t.id}]aresample=48000:async=1{precision}{pad},"
            f"aformat=sample_fmts=fltp:channel_layouts={'mono' if mono else 'stereo'},"
            f"pan=stereo|{pan}{label}")
    filters.append("".join(outputs) + f"amix=inputs={len(outputs)}:duration=longest:normalize=0,"
                   "alimiter=limit=0.95:level=0:latency=1[ao]")
    return ";".join(filters)


def graph(plan, anchor_seconds=None):
    return ";".join(filter(None, (audio_graph(plan, anchor_seconds), video_graph(plan))))
