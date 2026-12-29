"""Verified previews and exports. Only private paths are passed to mkvmerge."""
from contextlib import ExitStack
from dataclasses import dataclass, replace
import hashlib
import json
import logging
from pathlib import Path
import re
import shutil
from struct import Struct
import subprocess
import tempfile
from threading import Event
from time import monotonic

from mediacraft.chapters import service, xml_format
from mediacraft.chapters.model import Chapter, ChapterModel, MS, SECOND, new_uid
from mediacraft.composer.model import Source, Track, file_key
from mediacraft.composer.export import ExportResult, identity
from mediacraft.media.av_loader import load_av, uses_sample_timing
from mediacraft.media.avi_info import is_amv4


class Cancelled(Exception):
    pass


def check(cancel):
    if cancel.is_set():
        raise Cancelled("中止しました。")


def tools(directory):
    folder = service.detect(directory).extract.parent
    exe = folder / "mkvmerge.exe"
    if not exe.exists() or not service._version(exe, exe.stat().st_mtime_ns).startswith("mkvmerge v99.0 "):
        raise ValueError("MKVToolNix 99.0 の mkvmerge.exe が必要です。scripts/setup_mkvtoolnix.py を実行してください。")
    return exe


def run(args, cancel, progress=None):
    check(cancel)
    with tempfile.TemporaryFile() as output:
        with subprocess.Popen(args, stdout=output, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
                              creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)) as proc:
            try:
                while proc.poll() is None:
                    if cancel.wait(.08):
                        raise Cancelled("中止しました。")
                    if progress:
                        progress()
            finally:
                if proc.poll() is None:
                    proc.kill()
                    proc.wait()
        check(cancel)
        output.seek(0)
        text = output.read(16 * 1024**2).decode("utf-8-sig", "replace")
    if proc.returncode:
        raise ValueError(f"{Path(args[0]).name} 終了コード {proc.returncode}\n{text[-1500:]}")
    return text


def digest(path, cancel):
    h = hashlib.sha256()
    with path.open("rb") as data:
        while block := data.read(1024**2):
            check(cancel)
            h.update(block)
    return h.hexdigest()


def read_chapters(path, exe, cancel, raw):
    if path.suffix.lower() in (".mkv", ".mka", ".webm"):
        with tempfile.TemporaryDirectory() as temp:
            xml = Path(temp) / "chapters.xml"
            run([exe.with_name("mkvextract.exe"), path, "chapters", xml], cancel)
            if not xml.exists():
                return ()
            if xml.stat().st_size > 16 * 1024**2:
                raise ValueError("チャプターXMLが大きすぎます。")
            return xml_format.parse(xml.read_bytes())
    items = []
    for row in raw:
        uid = new_uid({c.uid for c in items})
        items.append(Chapter(uid, round(row["start"] * row["time_base"] * SECOND),
                             row["metadata"].get("title", "")))
    return tuple(items)


class PacketTimes:
    """Spool timestamps on the target volume, with bounded memory per track."""
    pair = Struct("<qq")
    missing = -(1 << 63)

    def __init__(self, folder, stack, clip, shift):
        self.file = stack.enter_context(tempfile.TemporaryFile(dir=folder))
        self.delta = shift + clip.offset - clip.track.start
        self.name = clip.name
        self.count = 0

    def record(self, pts, dts):
        self.file.write(self.pair.pack(pts, dts))

    def compare(self, pts, dts):
        row = self.file.read(self.pair.size)
        if len(row) != self.pair.size:
            raise ValueError(f"{self.name} の出力パケットが多すぎます。")
        before = self.pair.unpack(row)
        self.count += 1
        for label, src, dest in zip(("PTS", "DTS"), before, (pts, dts)):
            # Matroska may omit DTS for initial reordered frames.
            if self.missing in (src, dest):
                continue
            if abs(dest - src - self.delta) > 2 * MS:
                raise ValueError(f"{self.name} の {self.count} 番目の{label}が一致しません。"
                                 f"差 {(dest-src-self.delta)/MS:+.3f} ms")


def scan(path, exe, cancel, *, timing=None, light=False, resolve_starts=False):
    info = json.loads(run([exe, "-J", path], cancel))
    rows = [r for r in info["tracks"] if r["type"] in ("audio", "video")]
    if any("AMV4" in r.get("codec", "").upper() for r in rows):
        raise ValueError("AMV4は専用デコーダーが必要なため、Composerでは使用できません。")
    if not rows or len({r["id"] for r in rows}) != len(rows):
        raise ValueError("映像・音声のトラックを識別できません。")
    with load_av().open(str(path)) as media:
        streams = [s for s in media.streams if s.type in ("audio", "video")]
        if len(streams) != len(rows):
            raise ValueError("ストリーム数が一致しません。添付画像などの構成を確認してください。")
        # Matroska stream order follows TrackEntry order. MP4 uses explicit track numbers.
        if "mov" in media.format.name:
            by_number = {s.id: s for s in streams}
            streams = [by_number.get(r["properties"].get("number")) for r in rows]
        if None in streams or len({s.index for s in streams}) != len(rows):
            raise ValueError("入力トラックの対応が曖昧です。")
        if any(s.codec_context is None for s in streams):
            raise ValueError("デコーダーを確認できないトラックがあります。")
        stats = {s.index: [None, None, 0, hashlib.sha256()] for s in streams}
        callbacks = {s.index: fn for s, fn in zip(streams, timing or ()) if fn}
        # Container packet durations can include encoder delay or omit final
        # padding. For these codecs use the actual decoded sample boundaries.
        samples = {s.index: [None, None] for s in streams if uses_sample_timing(s)}
        pending = set(stats)
        consumed = 0
        complete = True
        for n, packet in enumerate(media.demux(*streams)):
            check(cancel)
            if light and ((not pending and n >= 64)
                          or not resolve_starts and (n >= 2048 or consumed >= 8 * 1024**2)):
                # PyAV can report the container start for late MKV tracks.
                complete = False
                break
            consumed += packet.size
            if packet.stream.index in samples:
                limits = samples[packet.stream.index]
                for frame in packet.decode():
                    if frame.pts is None:
                        continue
                    ns = round(frame.pts * frame.time_base * SECOND)
                    if limits[0] is None:
                        limits[0] = ns
                    limits[1] = ns + round(frame.samples * SECOND / frame.sample_rate)
            if not packet.size:
                continue
            if packet.pts is None or packet.is_corrupt:
                raise ValueError("破損またはPTS未確定のパケットがあります。")
            entry = stats[packet.stream.index]
            start = round(packet.pts * packet.time_base * SECOND)
            if callback := callbacks.get(packet.stream.index):
                callback(start, PacketTimes.missing if packet.dts is None else
                         round(packet.dts * packet.time_base * SECOND))
            end = round((packet.pts + (packet.duration or 0)) * packet.time_base * SECOND)
            entry[0] = min(entry[0], start) if entry[0] is not None else start
            entry[1] = max(entry[1], end) if entry[1] is not None else end
            entry[2] += 1
            if not light:
                entry[3].update(packet)
            if packet.stream.index not in samples or samples[packet.stream.index][0] is not None:
                pending.discard(packet.stream.index)
        tracks = []
        for s, r in zip(streams, rows, strict=True):
            p = r["properties"]
            start, end, count, sha = stats[s.index]
            if s.index in samples and samples[s.index][0] is not None:
                start, end = samples[s.index]
            if light and not complete:
                if start is None:
                    start = p.get("minimum_timestamp")
                    if start is None and s.start_time is not None:
                        start = round(s.start_time * s.time_base * SECOND)
                    if start is None:
                        raise ValueError("開始位置が不明です。詳細解析で素材を追加してください。")
                end = estimate_end(media, s, start, end)
            elif not count or (s.index in samples and samples[s.index][0] is None):
                raise ValueError("有効なパケットがありません。")
            if start >= end or s.type != r["type"] or not s.codec_context:
                raise ValueError("トラックの形式または再生範囲を確認できません。")
            if s.type == "video":
                if p.get("pixel_dimensions", f"{s.width}x{s.height}") != f"{s.width}x{s.height}":
                    raise ValueError("映像サイズが一致しません。")
            elif p.get("audio_channels", s.channels) != s.channels:
                raise ValueError("音声チャンネル数が一致しません。")
            if "minimum_timestamp" in p and abs(start - p["minimum_timestamp"]) > 2 * MS:
                raise ValueError("開始PTSとトラックの表示開始時刻が一致しません。")
            tracks.append(Track(s.type, r["id"], s.index, p.get("uid", 0), s.codec_context.name,
                                start, end, 0 if light else count, "" if light else sha.hexdigest(),
                                p.get("track_name", ""),
                                p.get("language_ietf") or p.get("language") or "und",
                                float(s.average_rate or 0) if s.type == "video" else 0.,
                                p.get("default_track", False), p.get("number", 0),
                                s.width if s.type == "video" else 0, s.height if s.type == "video" else 0,
                                s.channels if s.type == "audio" else 0, s.sample_rate if s.type == "audio" else 0))
        return tuple(tracks), media.chapters(), info


def estimate_end(media, stream, start, observed):
    from mediacraft.chapters.model import parse_time

    if stream.duration is not None:
        hint = start + round(stream.duration * stream.time_base * SECOND)
    else:
        try:
            hint = parse_time(stream.metadata.get("DURATION", ""), xml=True)
            if stream.metadata.get("_STATISTICS_WRITING_APP", "").startswith("mkvmerge "):
                hint += start
        except ValueError:
            hint = ((media.duration or 0) + (media.start_time or 0)) * 1000
    if hint <= start:
        raise ValueError("長さを推定できません。詳細解析で素材を追加してください。")
    return max(hint, observed or 0)


def sample_hash(path):
    # Detect common same-size substitutions without asserting full equality.
    h = hashlib.sha256()
    with path.open("rb") as f:
        for at in (0, path.stat().st_size // 2, max(0, path.stat().st_size - 65536)):
            f.seek(at)
            h.update(f.read(65536))
    return h.hexdigest()


def inspect(path, directory="", cancel=None, *, light=False, resolve_starts=False):
    cancel = cancel or Event()
    path = Path(path).resolve(strict=True)
    if not path.is_file():
        raise ValueError("通常の動画または音声ファイルを指定してください。")
    if is_amv4(path):
        raise ValueError("AMV4は専用デコーダーが必要なため、Composerでは使用できません。")
    exe = tools(directory)
    stat = path.stat()
    tracks, raw, info = scan(path, exe, cancel, light=light, resolve_starts=resolve_starts)
    warning = ""
    chapters = ()
    if raw or info.get("chapters"):
        try:
            chapters = read_chapters(path, exe, cancel, raw)
        except ValueError as exc:
            warning = f"チャプターの取り込みを省略しました。{exc}"
    source = Source(path, stat.st_size, stat.st_mtime_ns, "" if light else digest(path, cancel),
                    tracks, chapters, warning, file_id=file_key(stat), sample=sample_hash(path),
                    container=info["container"].get("type", ""))
    source.check()
    return source


def confirm_source(source, directory, cancel, *, detailed=False):
    source.check()
    observed = inspect(source.path, directory, cancel, light=not detailed)
    if (not source.matches_streams(observed.tracks)
            or source.sample and source.sample != observed.sample
            or detailed and source.digest and (source.digest != observed.digest or source.tracks != observed.tracks)):
        raise ValueError(f"素材の内容またはトラックが変わりました。{source.path.name}")
    source.check()
    return replace(observed, source_id=source.source_id)


class AnalysisError(ValueError):
    def __init__(self, source, reason):
        super().__init__(f"{source.path.name} の詳細解析に失敗しました。{reason}")
        self.source_id = source.source_id


def detailed_project(project, directory, cancel):
    # Keep O_i fixed. The editor presents timing differences before adopting
    # this snapshot. All existing SHA-256 baselines remain binding.
    sources = []
    tracks = {}
    for s in project.sources:
        if s.digest or not any(c.source_id == s.source_id for c in project.active):
            sources.append(s)
            continue
        try:
            exact = confirm_source(s, directory, cancel, detailed=True)
        except (ValueError, OSError) as exc:
            raise AnalysisError(s, exc) from exc
        sources.append(exact)
        for t in exact.tracks:
            tracks[s.source_id, t.mux_id] = t
    clips = tuple(replace(c, track=tracks.get((c.source_id, c.track.mux_id), c.track)) for c in project.clips)
    return replace(project, sources=tuple(sources), clips=clips)


def arguments(project, folder):
    # Resolve all mux IDs in the input's own namespace, including repeated files.
    clips = project.active
    sources = [s for s in project.sources if any(c.source_id == s.source_id for c in clips)]
    order = {s.source_id: i for i, s in enumerate(sources)}
    args = ["--output", str(folder / "preview.mkv"), "--track-order",
            ",".join(f"{order[c.source_id]}:{c.track.mux_id}" for c in clips)]
    # Preserve the original in-band VPS/SPS/PPS, including their absence.
    # mkvmerge 99 otherwise prefixes HEVC keyframes and changes the payload.
    if any(c.track.codec == "hevc" for c in clips):
        args.extend(["--engage", "dont_normalize_parameter_sets"])
    if project.chapters:
        path = folder / "chapters.xml"
        items = tuple(replace(ch, start_ns=ch.start_ns + project.shift) for ch in project.chapters)
        path.write_bytes(xml_format.serialize(b"", items))
        args.extend(["--chapters", str(path)])
    for source in sources:
        group = [c for c in clips if c.source_id == source.source_id]
        args.extend(["--regenerate-track-uids", "--no-chapters", "--no-global-tags", "--no-track-tags", "--no-subtitles",
                     "--no-attachments", "--no-buttons"])
        for kind in ("video", "audio"):
            ids = [str(c.track.mux_id) for c in group if c.track.kind == kind]
            args.extend([f"--{kind}-tracks", ",".join(ids)] if ids else [f"--no-{kind}"])
        for clip in group:
            tid = clip.track.mux_id
            if not re.fullmatch(r"[a-zA-Z]{2,3}(?:-[a-zA-Z0-9]{1,8})*", clip.language):
                raise ValueError("言語には ja、jpn、en、und などを指定してください。")
            if not clip.name.strip() or any(ord(x) < 32 for x in clip.name):
                raise ValueError("CH名は制御文字を含まない文字列にしてください。")
            # Round the displacement once, not both endpoints independently.
            delta = clip.offset + project.shift - clip.track.start
            ms = (delta + MS // 2) // MS
            default = int(clip.clip_id in (project.main, project.default_audio))
            args.extend(["--sync", f"{tid}:{ms}", "--track-name", f"{tid}:{clip.name}",
                         "--language", f"{tid}:{clip.language}", "--default-track-flag", f"{tid}:{default}",
                         "--forced-display-flag", f"{tid}:0", "--track-enabled-flag", f"{tid}:1"])
        args.extend(["=", str(source.path)])
    return args


@dataclass
class Preview:
    temp: tempfile.TemporaryDirectory
    mapping: list

    @property
    def folder(self):
        return Path(self.temp.name)

    def cleanup(self):
        self.temp.cleanup()


def language_key(tag, aliases):
    primary, _, suffix = tag.lower().partition("-")
    return aliases.get(primary, primary), suffix


def verify(project, output, aliases=None):
    logger = logging.getLogger(__name__)
    if len(project.active) != len(output):
        message = f"出力トラック数が一致しません。期待 {len(project.active)}、実測 {len(output)}"
        logger.error("%s in(sourceId,clipId,mux,index,uid)=%r out(slot,mux,index,uid)=%r",
                     message, [(c.source_id, c.clip_id, c.track.mux_id, c.track.index, c.track.uid)
                               for c in project.active],
                     [(i, t.mux_id, t.index, t.uid) for i, t in enumerate(output)])
        raise ValueError(message)
    mapping, errors = [], []
    seen = set()
    for slot, (c, actual) in enumerate(zip(project.active, output, strict=True)):
        t = c.track
        expected = c.offset + project.shift
        fields = [
            ("種類", t.kind, actual.kind),
            ("Codec", t.codec, actual.codec),
            ("CH名称", c.name, actual.title),
            ("言語", c.language, actual.language),
            ("Default Flag", c.clip_id in (project.main, project.default_audio), actual.default),
            ("パケットSHA-256", t.signature, actual.signature),
            ("パケット数", t.packets, actual.packets),
            ("開始PTS(ns)", expected, actual.start),
            ("終了PTS(ns)", expected + t.duration, actual.end),
        ]
        differences = []
        if actual.uid <= 0 or actual.uid in seen:
            differences.append(f"TrackUID（正の一意な値が必要です。実測 {actual.uid}）")
        seen.add(actual.uid)
        for label, want, got in fields:
            if label == "言語":
                ok = language_key(got, aliases or {}) == language_key(want, aliases or {})
            elif label == "パケット数" and t.codec.startswith("pcm_"):
                continue  # PCM packet boundaries can change. The byte hash must still match.
            elif label in ("開始PTS(ns)", "終了PTS(ns)"):
                ok = abs(got - want) <= (2 if label.startswith("開始") else 4) * MS
            else:
                ok = want == got
            if not ok:
                differences.append(f"{label}（期待 {want!r}、実測 {got!r}）")
        logger.log(logging.ERROR if differences else logging.DEBUG,
                   "verify sourceId=%s clipId=%s in(mux,index,uid)=%s out(slot,mux,index,uid)=%s "
                   "inputPTS(ns)=%s offset=%d shift=%d expected/actual=%r differences=%r",
                   c.source_id, c.clip_id, (t.mux_id, t.index, t.uid),
                   (slot, actual.mux_id, actual.index, actual.uid), (t.start, t.end), c.offset,
                   project.shift, fields, differences)
        if differences:
            errors.append(f"{c.name} の検証で不一致。{'、'.join(differences)}")
        mapping.append(dict(clipId=c.clip_id, uid=str(actual.uid), index=actual.index,
                            kind=t.kind, codec=t.codec, name=c.name, startNs=str(actual.start),
                            endNs=str(actual.end)))
    if errors:
        raise ValueError("\n".join(errors))
    return mapping


def validate(project):
    if not project.main:
        raise ValueError("基準映像が必要です。")
    for kind, key in (("video", project.main), ("audio", project.default_audio)):
        choices = [c.clip_id for c in project.active if c.track.kind == kind]
        if (choices and key not in choices) or (not choices and key):
            raise ValueError("基準映像と既定音声の指定を確認してください。")
    if project.clip(project.main).offset:
        raise ValueError("基準映像の開始時刻は0秒にしてください。")
    if project.outside and project.target:
        shifted = tuple(replace(ch, start_ns=ch.start_ns+project.shift) for ch in project.chapters)
        try:
            ChapterModel.validate(shifted, max(c.end for c in project.active)+project.shift)
        except ValueError as exc:
            raise ValueError(f"出力先の時間範囲にチャプターを保持できません。{exc}") from exc
        return
    if project.outside:
        raise ValueError("基準映像の範囲外にあるチャプターを調整してください。")
    ChapterModel.validate(project.chapters, project.duration)


def language_aliases(project, exe, cancel):
    # mkvmerge normalizes ISO 639-2 codes (e.g. jpn -> ja) in LanguageIETF.
    if not any(len(c.language.split("-")[0]) == 3 and c.language != "und" for c in project.active):
        return {}
    aliases = {}
    for line in run([exe, "--ui-language", "en", "--list-languages"], cancel).splitlines():
        fields = [v.strip() for v in line.split("|")]
        if len(fields) == 4 and len(fields[-1]) == 2:
            for code in fields[1:3]:
                if code:
                    aliases[code] = fields[-1]
    return aliases


def generate(project, directory="", cancel=None, progress=lambda value: None, *,
             destination=None, overwrite=False):
    """Create a private preview or atomically publish a fully checked MKV."""
    cancel = cancel or Event()
    check(cancel)
    if any(not project.source(c.source_id).digest for c in project.active):
        exact = detailed_project(project, directory, cancel)
        if any((c.track.start, c.track.end) != (d.track.start, d.track.end)
               for c, d in zip(project.active, exact.active)):
            raise ValueError("詳細解析で再生範囲が変わりました。配置と範囲を確認してください。")
        project = exact
    validate(project)
    exe = tools(directory)
    if destination:
        destination.check(project, overwrite)
    temp = tempfile.TemporaryDirectory(prefix="MediaCraft-Composer-",
                                       dir=destination.path.parent if destination else None,
                                       ignore_cleanup_errors=bool(destination))
    folder = Path(temp.name)
    keep = False
    try:
        with ExitStack() as stack:
            mapping, before, elapsed, count = _generate(
                project, folder, exe, cancel, progress, stack, bool(destination))
        if destination:
            # All verification streams have closed. No fallible verification
            # work may remain once the previous file is replaced.
            dest = folder / "preview.mkv"
            result = ExportResult(destination.path, mapping, before[2], elapsed, count)
            if identity(dest) != before:
                raise ValueError("検証中に一時ファイルが変更されました。")
            destination.check(project, overwrite)
            check(cancel)
            destination.publish(dest)
            return result
        progress(100)
        keep = True
        return Preview(temp, mapping)
    finally:
        if not keep:
            temp.cleanup()


def _generate(project, folder, exe, cancel, progress, stack, exporting):
    clips = project.active
    sources = [s for s in project.sources if any(c.source_id == s.source_id for c in clips)]
    size = sum(s.size for s in sources)
    extra = sum(c.track.packets * PacketTimes.pair.size for c in clips) if exporting else 0
    if shutil.disk_usage(folder).free < size * 1.05 + extra + 16 * 1024**2:
        raise ValueError("一時フォルダーの空き容量が不足しています。")
    aliases = language_aliases(project, exe, cancel)
    shift = project.shift
    times = {}
    original = {}
    for i, s in enumerate(sources):
        s.check()
        original[s.source_id] = identity(s.path)
        if digest(s.path, cancel) != s.digest:
            raise ValueError(f"素材の内容が変わりました。{s.path.name}")
        callbacks = {}
        for c in clips:
            if exporting and c.source_id == s.source_id and not c.track.codec.startswith("pcm_"):
                clock = PacketTimes(folder, stack, c, shift)
                times[c.clip_id] = clock
                callbacks[c.track.mux_id] = clock.record
        # Never trust track IDs or metadata supplied by a project file alone.
        if scan(s.path, exe, cancel, timing=[callbacks.get(t.mux_id) for t in s.tracks])[0] != s.tracks:
            raise ValueError(f"素材のトラック情報が一致しません。{s.path.name}")
        progress(int(20 * (i+1) / len(sources)))

    dest = folder / "preview.mkv"
    options = folder / "args.json"
    options.write_text(json.dumps(arguments(project, folder), ensure_ascii=False), encoding="utf8")

    def report():
        for s in sources:
            s.check()
        if dest.exists():
            progress(min(79, 20 + int(60 * dest.stat().st_size / size)))

    run([exe, "@" + str(options)], cancel, report)
    progress(80)
    started = monotonic()
    if exporting:
        from mediacraft.chapters.service import Tools
        from mediacraft.player import attachments

        rows = json.loads(run([exe, "-J", dest], cancel))["tracks"]
        assigned = [dict(clipId=c.clip_id, uid=str(row["properties"]["uid"]))
                    for c, row in zip(clips, rows, strict=True)]
        tools = Tools(exe.with_name("mkvextract.exe"), exe.with_name("mkvpropedit.exe"))
        check(cancel)
        package = attachments.embed(dest, project, assigned, tools)
        check(cancel)
    before = identity(dest)
    if exporting and attachments.stamp(dest) != package.identity:
        raise ValueError("再生構成の検証後にファイルが変わりました。")
    for clock in times.values():
        clock.file.seek(0)
    tracks, raw, _ = scan(dest, exe, cancel, timing=[
        times[c.clip_id].compare if c.clip_id in times else None for c in clips])
    mapping = verify(project, tracks, aliases)
    if exporting and assigned != [dict(clipId=r["clipId"], uid=r["uid"]) for r in mapping]:
        raise ValueError("再生構成を格納した後にTrackUIDが変わりました。")
    expected = tuple(replace(ch, start_ns=ch.start_ns + shift) for ch in project.chapters)
    if read_chapters(dest, exe, cancel, raw) != expected:
        raise ValueError("チャプターの時刻または名前が一致しません。")
    progress(95)
    for s in sources:
        if exporting and digest(s.path, cancel) != s.digest:
            raise ValueError(f"出力中に素材が変わりました。{s.path.name}")
    for s in sources:
        s.check()
        if identity(s.path) != original[s.source_id]:
            raise ValueError(f"素材が置き換えられました。{s.path.name}")
    check(cancel)
    return mapping, before, monotonic() - started, sum(t.count for t in times.values())
