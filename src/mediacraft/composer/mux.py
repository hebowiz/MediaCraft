"""Private preview generation. Never pass a user-chosen destination to mkvmerge."""
from dataclasses import dataclass, replace
import hashlib
import json
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
from threading import Event

from mediacraft.chapters import service, xml_format
from mediacraft.chapters.model import Chapter, ChapterModel, MS, SECOND, new_uid
from mediacraft.composer.model import Source, Track
from mediacraft.media.av_loader import load_av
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


def scan(path, exe, cancel):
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
        # Container packet durations can include encoder delay or omit final
        # padding. For these codecs use the actual decoded sample boundaries.
        samples = {s.index: [None, None] for s in streams
                   if s.type == "audio" and s.codec_context.name in ("opus", "aac", "mp3float", "mp3")}
        for packet in media.demux(*streams):
            check(cancel)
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
            end = round((packet.pts + (packet.duration or 0)) * packet.time_base * SECOND)
            entry[0] = min(entry[0], start) if entry[0] is not None else start
            entry[1] = max(entry[1], end) if entry[1] is not None else end
            entry[2] += 1
            entry[3].update(packet)
        tracks = []
        for s, r in zip(streams, rows, strict=True):
            p = r["properties"]
            start, end, count, sha = stats[s.index]
            if not count or start >= end or s.type != r["type"] or not s.codec_context:
                raise ValueError("トラックの形式または再生範囲を確認できません。")
            if s.type == "video":
                if p.get("pixel_dimensions", f"{s.width}x{s.height}") != f"{s.width}x{s.height}":
                    raise ValueError("映像サイズが一致しません。")
            elif p.get("audio_channels", s.channels) != s.channels:
                raise ValueError("音声チャンネル数が一致しません。")
            if s.index in samples:
                start, end = samples[s.index]
                if start is None:
                    raise ValueError("音声の有効範囲を確認できません。")
            if "minimum_timestamp" in p and abs(start - p["minimum_timestamp"]) > 2 * MS:
                raise ValueError("開始PTSとトラックの表示開始時刻が一致しません。")
            tracks.append(Track(s.type, r["id"], s.index, p.get("uid", 0), s.codec_context.name,
                                start, end, count, sha.hexdigest(), p.get("track_name", ""),
                                p.get("language_ietf") or p.get("language") or "und",
                                float(s.average_rate or 0) if s.type == "video" else 0.,
                                p.get("default_track", False)))
        return tuple(tracks), media.chapters(), info


def inspect(path, directory="", cancel=None):
    cancel = cancel or Event()
    path = Path(path).resolve(strict=True)
    if not path.is_file():
        raise ValueError("通常の動画または音声ファイルを指定してください。")
    if is_amv4(path):
        raise ValueError("AMV4は専用デコーダーが必要なため、Composerでは使用できません。")
    exe = tools(directory)
    stat = path.stat()
    tracks, raw, info = scan(path, exe, cancel)
    warning = ""
    chapters = ()
    if raw or info.get("chapters"):
        try:
            chapters = read_chapters(path, exe, cancel, raw)
        except ValueError as exc:
            warning = f"チャプターの取り込みを省略しました。{exc}"
    source = Source(path, stat.st_size, stat.st_mtime_ns, digest(path, cancel), tracks, chapters, warning)
    source.check()
    return source


def arguments(project, folder):
    # Resolve all mux IDs in the input's own namespace, including repeated files.
    clips = project.active
    sources = [s for s in project.sources if any(c.source_id == s.source_id for c in clips)]
    order = {s.source_id: i for i, s in enumerate(sources)}
    args = ["--output", str(folder / "preview.mkv"), "--track-order",
            ",".join(f"{order[c.source_id]}:{c.track.mux_id}" for c in clips)]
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


def verify(project, output):
    if len(project.active) != len(output) or len({t.uid for t in output if t.uid}) != len(output):
        raise ValueError("出力トラック数またはUIDが不正です。")
    mapping = []
    for c, actual in zip(project.active, output, strict=True):
        t = c.track
        expected = c.offset + project.shift
        if (actual.kind != t.kind or actual.codec != t.codec or actual.title != c.name
                or actual.default != (c.clip_id in (project.main, project.default_audio))
                or actual.signature != t.signature
                or (actual.packets != t.packets and not t.codec.startswith("pcm_"))):
            raise ValueError(f"{c.name} のトラック情報またはパケットが一致しません。形式を確認してください。")
        if abs(actual.start - expected) > 2 * MS or abs(actual.end - expected - t.duration) > 4 * MS:
            raise ValueError(f"{c.name} の時刻が一致しません。開始差 {(actual.start-expected)/MS:+.3f} ms、"
                             f"終了差 {(actual.end-expected-t.duration)/MS:+.3f} ms。同期条件を確認してください。")
        mapping.append(dict(clipId=c.clip_id, uid=str(actual.uid), index=actual.index,
                            kind=t.kind, codec=t.codec, name=c.name, startNs=str(actual.start),
                            endNs=str(actual.end)))
    return mapping


def generate(project, directory="", cancel=None, progress=lambda value: None):
    cancel = cancel or Event()
    if not project.main:
        raise ValueError("プレビューには基準映像が必要です。")
    if project.outside:
        raise ValueError("基準映像の範囲外にあるチャプターを調整してください。")
    ChapterModel.validate(project.chapters, project.duration)
    exe = tools(directory)
    temp = tempfile.TemporaryDirectory(prefix="MediaCraft-Composer-")
    folder = Path(temp.name)
    try:
        sources = [s for s in project.sources if any(c.source_id == s.source_id for c in project.active)]
        size = sum(s.size for s in sources)
        if shutil.disk_usage(folder).free < size * 1.05 + 16 * 1024**2:
            raise ValueError("一時フォルダーの空き容量が不足しています。")
        for s in sources:
            s.check()
            if digest(s.path, cancel) != s.digest:
                raise ValueError(f"素材の内容が変わりました。{s.path.name}")
            # Project metadata is not trusted as a mux instruction.
            if scan(s.path, exe, cancel)[0] != s.tracks:
                raise ValueError(f"素材のトラック情報が一致しません。{s.path.name}")
        progress(20)
        dest = folder / "preview.mkv"
        options = folder / "args.json"
        options.write_text(json.dumps(arguments(project, folder), ensure_ascii=False), encoding="utf8")
        def report():
            if dest.exists():
                progress(min(89, 20 + int(70 * dest.stat().st_size / size)))
        run([exe, "@" + str(options)], cancel, report)
        progress(90)
        tracks, raw, info = scan(dest, exe, cancel)
        mapping = verify(project, tracks)
        expected = tuple(replace(ch, start_ns=ch.start_ns + project.shift) for ch in project.chapters)
        if read_chapters(dest, exe, cancel, raw) != expected:
            raise ValueError("チャプターの時刻または名前が一致しません。")
        for s in sources:
            s.check()
        check(cancel)
        progress(100)
        return Preview(temp, mapping)
    except BaseException:
        temp.cleanup()
        raise
