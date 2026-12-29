"""MKV inspection and editing. Run on the chapter worker, never on the GUI thread."""

from mediacraft import telemetry
import ctypes
from dataclasses import dataclass, replace
from datetime import datetime
from functools import lru_cache
import json
import math
import os
from pathlib import Path
import stat
import struct
import subprocess
import sys
from tempfile import TemporaryDirectory, mkdtemp

from mediacraft.chapters import xml_format
from mediacraft.chapters.model import Chapter, ChapterModel, ChapterTimeline, SECOND
from mediacraft.media.av_loader import load_av


@dataclass(frozen=True)
class Tools:
    extract: Path
    edit: Path


@dataclass(frozen=True)
class Snapshot:
    path: Path
    identity: tuple[int, ...]
    xml: bytes
    items: tuple[Chapter, ...]
    duration: int
    tools: Tools
    timeline: ChapterTimeline | None = None
    outside: tuple[Chapter, ...] = ()

    def physical(self, items):
        ChapterModel.validate(items, self.duration)
        return self.timeline.combine(items, self.outside) if self.timeline else items


def _run(*args, timeout=30):
    return subprocess.run(args, capture_output=True, text=True, encoding="utf8",
                          errors="replace", timeout=timeout,
                          creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))


@lru_cache(maxsize=16)
def _version(exe: Path, modified: int) -> str:
    result = _run(exe, "--version", timeout=5)
    if result.returncode or not result.stdout.startswith(exe.stem + " v"):
        raise ValueError(f"{exe.name}を実行できません。")
    return result.stdout.strip()


def detect(directory: str) -> Tools:
    base = (Path(sys.executable).parent if getattr(sys, "frozen", False)
            else Path(__file__).resolve().parents[3] / "vendor")
    folders = [Path(directory), base / "mkvtoolnix", base]
    folders.extend(Path(p.strip('"')) for p in os.get_exec_path() if p)
    folders.extend(Path(os.environ[key]) / "MKVToolNix"
                   for key in ("ProgramFiles", "ProgramFiles(x86)") if key in os.environ)
    for folder in folders:
        if not folder.is_absolute():
            continue
        paths = [folder / (name + ".exe") for name in ("mkvextract", "mkvpropedit")]
        if not all(p.is_file() for p in paths):
            continue
        for path in paths:
            _version(path, path.stat().st_mtime_ns)
        return Tools(*paths)
    raise ValueError("設定でMKVToolNixのフォルダーを指定してください。")


def identity(path: Path) -> tuple[int, ...]:
    if (os.name != "nt" or not path.is_absolute() or path.suffix.lower() != ".mkv"
            or path.drive.startswith("\\") or ":" in str(path)[2:]
            or ctypes.windll.kernel32.GetDriveTypeW(path.anchor) != 3):
        raise ValueError("ローカル固定ドライブ上のMKVだけを編集できます。")
    info = path.lstat()
    if (not stat.S_ISREG(info.st_mode) or not info.st_ino or info.st_nlink != 1
            or info.st_file_attributes & (stat.FILE_ATTRIBUTE_REPARSE_POINT
                                          | stat.FILE_ATTRIBUTE_READONLY
                                          | stat.FILE_ATTRIBUTE_OFFLINE)
            or path.resolve(strict=True) != path or not os.access(path, os.W_OK)):
        raise ValueError("書き込み可能な通常ファイルではありません。")
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


def _element(stream):
    def vint(size):
        first = int.from_bytes(stream.read(1), "big")
        width = 9 - first.bit_length()
        if width > (8 if size else 4):
            raise ValueError("MKVの要素を判別できません。")
        tail = stream.read(width - 1)
        if len(tail) != width - 1:
            raise ValueError("MKVの要素が途中で切れています。")
        if size:
            first &= 0xff >> width
        value = (first << (8 * (width - 1))) | int.from_bytes(tail, "big")
        if size and value == (1 << (7 * width)) - 1:
            raise ValueError("サイズ未確定のMKVは編集できません。")
        return value

    return vint(False), vint(True)


def _check_info(stream, end: int):
    # Require a finalized Duration in Segment Info, not an estimate from packets.
    duration = None
    while stream.tell() < end:
        kind, size = _element(stream)
        if stream.tell() + size > end or kind in (0x3CB923, 0x3EB923, 0x4444):
            raise ValueError("不完全または他のSegmentと連結したMKVです。")
        if kind == 0x4489:
            if size not in (4, 8) or duration is not None:
                raise ValueError("MKVの記録時間が不正です。")
            duration, = struct.unpack(">f" if size == 4 else ">d", stream.read(size))
        else:
            stream.seek(size, os.SEEK_CUR)
    if duration is None or not math.isfinite(duration) or duration <= 0:
        raise ValueError("MKVの記録時間が確定していません。")


# Reject elements that an older mkvextract might omit from the XML.
# IDs: https://www.matroska.org/technical/elements.html#chapters-element
_CHAPTER_CHILDREN = {
    0x1043A770: {0x45B9},  # Chapters
    0x45B9: {0x45BC, 0x45BD, 0x45DB, 0x45DD, 0xB6},  # EditionEntry
    0xB6: {0x73C4, 0x91, 0x98, 0x4598, 0x80},  # ChapterAtom
    0x80: {0x85, 0x437C, 0x437D},  # ChapterDisplay
}


def _check_chapter_elements(stream, parent, end):
    seen = set()
    while stream.tell() < end:
        kind, size = _element(stream)
        if stream.tell() + size > end:
            raise ValueError("チャプターの記録が途中で切れています。")
        if kind not in (0xEC, 0xBF):  # Void, CRC-32
            if kind not in _CHAPTER_CHILDREN[parent] or (kind in seen and kind != 0xB6):
                raise ValueError("単一のEditionと階層のないチャプターだけを編集できます。")
            seen.add(kind)
        if kind in _CHAPTER_CHILDREN:
            _check_chapter_elements(stream, kind, stream.tell() + size)
        else:
            stream.seek(size, os.SEEK_CUR)


def _structure(path: Path, length: int, cancel=None) -> tuple[bool, bool]:
    # Read only EBML element headers. Skip compressed clusters without decoding.
    with path.open("rb") as stream:
        kind, size = _element(stream)
        if kind != 0x1A45DFA3 or size > 65536 or b"matroska" not in stream.read(size):
            raise ValueError("通常のMatroskaヘッダーがありません。")
        kind, size = _element(stream)
        if kind != 0x18538067 or stream.tell() + size != length:
            raise ValueError("MKVの記録範囲がファイルサイズと一致しません。")
        counts = {}
        while stream.tell() < length:
            if cancel and cancel.is_set():
                raise InterruptedError
            kind, size = _element(stream)
            if stream.tell() + size > length:
                raise ValueError("MKVに不完全な要素があります。")
            counts[kind] = counts.get(kind, 0) + 1
            if kind == 0x1549A966:
                _check_info(stream, stream.tell() + size)
            elif kind == 0x1043A770:
                _check_chapter_elements(stream, kind, stream.tell() + size)
            else:
                stream.seek(size, os.SEEK_CUR)
        if (counts.get(0x1549A966) != 1 or counts.get(0x1654AE6B) != 1
                or not counts.get(0x1F43B675) or not counts.get(0x1C53BB6B)):
            raise ValueError("録画の完了を確認できません（索引などがありません）。")
        chapters, tags = counts.get(0x1043A770, 0), counts.get(0x1254C367, 0)
        if chapters > 1 or tags > 1:
            raise ValueError("複数のチャプター領域またはタグ領域があります。")
        return bool(chapters), bool(tags)


@telemetry.trace("chapter.extract", path_arg=0)
def extract(path: Path, tools: Tools, length: int, *, cancel=None) -> bytes:
    # Keep the full safety check. Only the background reader yields I/O priority.
    kernel = ctypes.windll.kernel32 if cancel is not None and sys.platform == "win32" else None
    thread = ctypes.c_void_p(-2)  # GetCurrentThread pseudo-handle
    low = kernel and kernel.SetThreadPriority(thread, 0x10000)
    try:
        expected = _structure(path, length, cancel)
    finally:
        if low:
            kernel.SetThreadPriority(thread, 0x20000)
    if cancel and cancel.is_set():
        raise InterruptedError
    with TemporaryDirectory() as temp:
        chapters = Path(temp) / "chapters.xml"
        tags = Path(temp) / "tags.xml"
        result = _run(tools.extract, path, "chapters", chapters, "tags", tags, timeout=120)
        if result.returncode:
            raise ValueError(f"チャプター・タグの抽出に失敗しました。{result.stderr or result.stdout}")
        if (chapters.exists(), tags.exists()) != expected:
            raise ValueError("MKVの構造と抽出結果が一致しません。")
        for file in (chapters, tags):
            if file.exists() and not 0 < file.stat().st_size <= 16 * 1024**2:
                raise ValueError("XMLが空か大きすぎます。")
        if tags.exists():
            xml_format.check_tags(tags.read_bytes())
        return chapters.read_bytes() if chapters.exists() else b""


def _verify_timeline(path: Path, duration: int, timeline: ChapterTimeline | None = None):
    # Compare like clocks. Segment duration and demuxer origin are independent
    # of the presentation interval already measured by channels.probe().
    total = timeline.container_ns if timeline else duration
    origin = timeline.origin_ns if timeline else 0
    if timeline and (duration != timeline.duration_ns or duration <= 0 or total <= 0
                     or timeline.reference_ns < max(0, origin)
                     or timeline.reference_ns + duration > total + SECOND // 10):
        raise ValueError("基準映像の再生範囲を確認できません。")
    # Low-fps MKVs can require a longer initial analysis to identify the origin.
    for options in (None, {"analyzeduration": "30000000"}):
        with load_av().open(str(path), options=options) as container:
            if not container.duration or abs(container.duration * 1000 - total) > SECOND // 10:
                break
            if container.start_time is None:
                continue
            if container.start_time * 1000 != origin:
                break
            if timeline:
                i = timeline.reference_index
                if not 0 <= i < len(container.streams) or container.streams[i].type != "video":
                    raise ValueError("基準映像のトラックを確認できません。")
            return
    raise ValueError("MKVの時刻原点または総時間を確認できません。")


@telemetry.trace("chapter.safety", path_arg=0)
def inspect(path: Path, directory: str, starts: tuple[int, ...], duration: int,
            timeline: ChapterTimeline | None = None, *, cancel=None) -> Snapshot:
    tools = detect(directory)
    before = identity(path)
    xml = extract(path, tools, before[2], cancel=cancel) if cancel else extract(path, tools, before[2])
    physical = xml_format.parse(xml)
    _verify_timeline(path, duration, timeline)
    ChapterModel.validate(physical, timeline.container_ns if timeline else duration)
    # Compare the entire chapter list, including entries outside the reference.
    if len(physical) != len(starts) or any(abs(a.start_ns - b) > 1000 for a, b in zip(physical, starts)):
        raise ValueError("mpvとMKVのチャプター数または時刻が一致しません。")
    items, outside = timeline.split(physical) if timeline else (physical, ())
    ChapterModel.validate(items, duration)
    if identity(path) != before:
        raise ValueError("読み込み中にファイルが変化しました。")
    return Snapshot(path, before, xml, items, duration, tools, timeline, outside)


@dataclass(frozen=True)
class Prepared:
    source: Snapshot
    items: tuple[Chapter, ...]
    backup: Path
    xml: bytes


@dataclass(frozen=True)
class Saved:
    snapshot: Snapshot
    warning: str = ""


class WriteUnknown(RuntimeError):
    """The editor started, so a failed result can no longer imply no change."""


def _unchanged(source: Snapshot):
    if identity(source.path) != source.identity:
        raise ValueError("ファイルが外部で変更されました。再読み込みしてください。")


def _recheck(source: Snapshot):
    _unchanged(source)
    if source.timeline and source.physical(source.items) != xml_format.parse(source.xml):
        raise ValueError("基準映像内外のチャプターが元のXMLと一致しません。")
    if extract(source.path, source.tools, source.identity[2]) != source.xml:
        raise ValueError("元のチャプターが変更されています。")
    _unchanged(source)


def _store(path: Path, data: bytes):
    with path.open("xb") as stream:
        stream.write(data)
        stream.flush()
        os.fsync(stream.fileno())


def _metadata(source, items):
    info = {
        "path": str(source.path), "identity": source.identity,
        "original_empty": not source.xml, "delete_all": not items and not source.outside,
        "editor": str(source.tools.edit), "extractor": str(source.tools.extract),
    }
    return json.dumps(info, ensure_ascii=False, indent=2).encode()


def prepare(source: Snapshot, items: tuple[Chapter, ...], root: Path) -> Prepared:
    if source.items == items:
        raise ValueError("変更がありません。")
    physical = source.physical(items)
    _recheck(source)
    edited = xml_format.serialize(source.xml, physical)
    if xml_format.parse(edited) != physical:
        raise ValueError("保存用XMLを検証できません。")
    root.mkdir(parents=True, exist_ok=True)
    backup = Path(mkdtemp(prefix=datetime.now().strftime("%Y%m%d-%H%M%S-"), dir=root))
    _store(backup / "media.json", _metadata(source, items))
    _store(backup / ("original.xml" if source.xml else "original.empty"), source.xml)
    _store(backup / ("edited.xml" if edited else "edited.empty"), edited)
    return Prepared(source, items, backup, edited)


def exclusive(path: Path):
    # No sharing. A recorder, another player or one of our own decoders
    # must not have a data handle. The external editor needs its own handle.
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    create = kernel.CreateFileW
    create.restype = ctypes.c_void_p
    create.argtypes = [ctypes.c_wchar_p, ctypes.c_uint32, ctypes.c_uint32, ctypes.c_void_p,
                       ctypes.c_uint32, ctypes.c_uint32, ctypes.c_void_p]
    handle = create(str(path), 0xC0000000, 0, None, 3, 0, None)
    if handle == ctypes.c_void_p(-1).value:
        raise OSError(f"ファイルを排他的に開けません。使用中または書き込み不可です。"
                      f"（Windows {ctypes.get_last_error()}）")
    if not kernel.CloseHandle(ctypes.c_void_p(handle)):
        raise ctypes.WinError(ctypes.get_last_error())


def commit(plan: Prepared) -> Saved:
    source = plan.source
    path = source.path
    _recheck(source)
    if source.physical(plan.items) != xml_format.parse(plan.xml):
        raise ValueError("保存用のチャプターとXMLが一致しません。")
    original = plan.backup / ("original.xml" if source.xml else "original.empty")
    target = plan.backup / ("edited.xml" if plan.xml else "edited.empty")
    if ((plan.backup / "media.json").read_bytes() != _metadata(source, plan.items)
            or original.read_bytes() != source.xml or target.read_bytes() != plan.xml):
        raise ValueError("復旧用ファイルが変更されています。")
    _unchanged(source)
    exclusive(path)
    _unchanged(source)
    # Popen failures precede the write. Never kill or retry a running editor.
    proc = subprocess.Popen(
        [source.tools.edit, path, "--chapters", target if plan.xml else ""],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    try:
        out, err = proc.communicate()
        _store(plan.backup / "editor.log", f"exit={proc.returncode}\n".encode() + out + b"\n" + err)
        after = identity(path)
        if after[:2] != source.identity[:2]:
            raise ValueError("保存中にファイルが置き換わりました。")
        xml = extract(path, source.tools, after[2])
        _store(plan.backup / ("verified.xml" if xml else "verified.empty"), xml)
        xml_format.verify(plan.xml, xml)
        if identity(path) != after:
            raise ValueError("検証中にファイルが変化しました。")
        if proc.returncode not in (0, 1):
            raise ValueError(f"mkvpropedit 終了コード {proc.returncode}")
        reason = (err + out).decode("utf8", "replace")[:500] if proc.returncode else ""
        return Saved(replace(source, identity=after, xml=xml, items=plan.items),
                     reason or ("mkvpropedit 終了コード 1" if proc.returncode else ""))
    except Exception as exc:
        if proc.poll() is None:
            proc.wait()
        raise WriteUnknown(f"{exc}（mkvpropedit: {proc.returncode}）") from exc
