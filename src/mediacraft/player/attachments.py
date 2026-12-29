"""Bounded Matroska metadata reads and targeted, verified attachment edits."""
from mediacraft import telemetry
from dataclasses import dataclass, replace
import hashlib
import json
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory, mkdtemp

from mediacraft.chapters import service
from mediacraft.player import configuration as config

NAME = "mediacraft.json"
MIME = "application/json"
TRACKS, ATTACHMENTS = 0x1654AE6B, 0x1941A469


@dataclass(frozen=True)
class Package:
    identity: tuple
    tracks: dict
    numbers: dict
    raw: bytes | None
    uid: int
    ordinal: int
    protected: tuple

    @telemetry.trace("track.uid")
    def ids(self, plan):
        result = {}
        for track in plan.tracks:
            if track.selectable:
                uid = self.numbers.get(track.number)
                config.require(uid in self.tracks and self.tracks[uid]["kind"] == track.kind)
                result[track.index] = uid
        config.require(len(result) == len(self.tracks) and set(result.values()) == self.tracks.keys())
        return result

    def restore(self, plan):
        ref, state, offsets = config.decode(self.raw, self.tracks, with_timing=True)
        ids = self.ids(plan)
        restored = config.apply(plan, ids, state, ref, state["audio"])
        timing = tuple((i, offsets[uid]) for i, uid in ids.items()) if any(offsets.values()) else ()
        return replace(restored, timing=timing)

    def encode(self, plan):
        ids = self.ids(plan)
        values = None
        if plan.timing or self.raw and json.loads(self.raw)["schemaVersion"] == 2:
            values = {ids[t.index]: plan.delay(t) for t in plan.tracks if t.selectable}
        return config.encode(self.tracks, ids[plan.reference.index], config.settings(plan, ids), values)


def stamp(path):
    st = path.stat()
    return st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns


def _entries(stream, end, cancel):
    count = 0
    while stream.tell() < end:
        if cancel and cancel.is_set():
            raise InterruptedError
        kind, size = service._element(stream)
        stop = stream.tell() + size
        count += 1
        if stop > end or count > 500000:
            raise ValueError("MKVの要素が不正です。")
        yield kind, size, stop
        stream.seek(stop)


def _fields(stream, end, limits):
    fields = {}
    for tag, size, _ in _entries(stream, end, None):
        if tag in limits:
            if tag in fields or size > limits[tag]:
                raise ValueError("MKVの項目が重複または上限を超えています。")
            fields[tag] = stream.read(size)
        elif tag == 0x465C:  # FileData may precede FileName and can be huge.
            config.require(tag not in fields)
            fields[tag] = stream.tell(), size
    return fields


def _hash(stream, start, stop):
    stream.seek(start)
    h = hashlib.sha256()
    while stream.tell() < stop:
        block = stream.read(min(1 << 20, stop-stream.tell()))
        if not block:
            raise ValueError("MKVの読み取りが中断されました。")
        h.update(block)
    return h.digest()


def _indexed_metadata(stream, length, cancel):
    """Validate the front directory and chained SeekHeads for playback only."""
    base = stream.tell()
    seek, cluster, cues, info = 0x114D9B74, 0x1F43B675, 0x1C53BB6B, 0x1549A966
    found = {}
    heads = []
    address = base
    for tag, size, end in _entries(stream, length, cancel):
        if tag == cluster:
            first_cluster = address
            break
        if tag == seek:
            heads.append(address)
        if tag in (TRACKS, ATTACHMENTS, info):
            found[address] = tag
        address = end
        config.require(len(heads) <= 2)
    else:
        raise ValueError
    checked = set()
    indexed = {}
    while heads:
        pos = heads.pop()
        if pos in checked:
            continue
        checked.add(pos)
        config.require(len(checked) <= 2)
        stream.seek(pos)
        tag, n = service._element(stream)
        stop = stream.tell()+n
        config.require(tag == seek and n <= 4*1024**2 and stop <= length)
        for entry, _, end in _entries(stream, stop, cancel):
            if entry != 0x4DBB:
                continue
            fields = _fields(stream, end, {0x53AB:4, 0x53AC:8})
            wanted = int.from_bytes(fields[0x53AB], "big")
            address = base + int.from_bytes(fields[0x53AC], "big")
            config.require(base <= address < length)
            if wanted == seek:
                heads.append(address)
                config.require(len(heads) <= 2)
            elif wanted in (TRACKS, ATTACHMENTS, cues, info):
                config.require(wanted not in indexed)
                indexed[wanted] = address
    config.require({TRACKS, cues, info} <= indexed.keys())
    for wanted, addr in indexed.items():
        stream.seek(addr)
        actual, size = service._element(stream)
        config.require(actual == wanted and stream.tell()+size <= length)
        if wanted != cues:
            found[addr] = wanted
        elif addr > first_cluster:
            # Also catch unindexed attachments appended after a terminal Cues.
            address = stream.tell()+size
            stream.seek(address)
            for tag, _, end in _entries(stream, length, cancel):
                if tag == cluster:
                    break
                if tag in (TRACKS, ATTACHMENTS, info):
                    found[address] = tag
                address = end
    return sorted(found.items())


def _metadata(stream, length, cancel, playback):
    if playback:
        base = stream.tell()
        try:
            entries = _indexed_metadata(stream, length, cancel)
        except (KeyError, ValueError, OverflowError):
            stream.seek(base)
            telemetry.event("attachment.fallback")
        else:
            telemetry.event("attachment.index", count=len(entries))
            for pos, expected in entries:
                stream.seek(pos)
                tag, size = service._element(stream)
                config.require(tag == expected)
                yield tag, size, stream.tell()+size
            return
    yield from _entries(stream, length, cancel)


@telemetry.trace("attachment.inspect", path_arg=0)
def inspect(path, *, writing=False, cancel=None, playback=False):
    """Skip Cluster payloads. Never extract a filename from the file onto disk."""
    before = stamp(path)
    tracks, numbers, track_ids = {}, {}, set()
    attachments, protected = set(), []
    uid = ordinal = 0
    raw = None
    seen = set()
    with path.open("rb") as stream:
        tag, size = service._element(stream)
        config.require(tag == 0x1A45DFA3 and size <= 65536 and b"matroska" in stream.read(size))
        tag, size = service._element(stream)
        config.require(tag == 0x18538067 and stream.tell()+size == before[2])
        for tag, size, end in _metadata(stream, before[2], cancel, playback and not writing):
            if tag in (TRACKS, ATTACHMENTS, 0x1549A966):
                config.require(tag not in seen)
            seen.add(tag)
            if writing and tag == 0x1549A966:
                service._check_info(stream, end)
            if writing and tag in (TRACKS, 0x1043A770, 0x1254C367):
                protected.append((tag, _hash(stream, end-size, end)))
                stream.seek(end-size)
            if tag == TRACKS:
                for entry, _, stop in _entries(stream, end, cancel):
                    if entry != 0xAE:
                        continue
                    fields = _fields(stream, stop, {0xD7:8, 0x73C5:8, 0x83:1, 0x86:256})
                    number = int.from_bytes(fields.get(0xD7, b""), "big")
                    key = str(int.from_bytes(fields.get(0x73C5, b""), "big"))
                    config.require(number and key != "0" and number not in numbers and key not in track_ids)
                    track_ids.add(key)
                    numbers[number] = key
                    kind = {b"\x01":"video", b"\x02":"audio"}.get(fields.get(0x83))
                    if kind:
                        codec = fields.get(0x86, b"").decode("ascii")
                        config.require(codec)
                        tracks[key] = dict(kind=kind, codec=codec)
            elif tag == ATTACHMENTS:
                for entry, length, stop in _entries(stream, end, cancel):
                    if entry != 0x61A7:
                        continue
                    fields = _fields(stream, stop, {0x466E:4096, 0x4660:512, 0x46AE:8})
                    key = int.from_bytes(fields.get(0x46AE, b""), "big")
                    config.require(key and key not in attachments)
                    attachments.add(key)
                    name = fields.get(0x466E, b"").rstrip(b"\0")
                    if name.lower() == NAME.encode():
                        if raw is not None or name != NAME.encode() or fields.get(0x4660, b"").rstrip(b"\0") != MIME.encode():
                            raise ValueError("mediacraft.json の重複または形式の不一致があります。")
                        offset, count = fields.get(0x465C, (0, 0))
                        config.require(0 < count <= config.LIMIT)
                        stream.seek(offset)
                        raw = stream.read(count)
                        uid, ordinal = key, len(attachments)
                    elif writing:
                        protected.append((entry, _hash(stream, stop-length, stop)))
    if writing:
        config.require({TRACKS, 0x1549A966, 0x1F43B675, 0x1C53BB6B} <= seen)
    config.require(before == stamp(path))
    if raw is not None:
        config.decode(raw, tracks)
    return Package(before, tracks, numbers, raw, uid, ordinal, tuple(sorted(protected)))


def _extract(path, package, tools):
    if package.raw is None:
        return
    with TemporaryDirectory() as temp:
        output = Path(temp) / NAME
        result = service._run(tools.extract, path, "attachments", f"{package.ordinal}:{output}", timeout=120)
        if (result.returncode or not output.exists() or output.stat().st_size != len(package.raw)
                or output.read_bytes() != package.raw):
            raise ValueError("添付ファイルの再抽出結果が一致しません。")


def edit(path, before, tools, raw, folder):
    """Exactly one editor invocation. Never retry or kill a running writer."""
    target = folder / NAME
    if raw is None:
        config.require(before.uid)
        args = ["--delete-attachment", f"={before.uid}"]
    else:
        config.decode(raw, before.tracks)
        if target.read_bytes() != raw:
            raise ValueError("保存用JSONが変更されました。")
        args = ["--attachment-name", NAME, "--attachment-mime-type", MIME]
        if before.uid:
            args += ["--replace-attachment", f"={before.uid}:{target}"]
        else:
            args += ["--add-attachment", target]
    service.exclusive(path)
    config.require(service.identity(path) == before.identity)
    proc = subprocess.Popen([tools.edit, path, *args], stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    try:
        output, _ = proc.communicate()
        service._store(folder / "attachment.log", f"exit={proc.returncode}\n".encode() + output)
        if proc.returncode:
            raise ValueError(f"mkvpropedit 終了コード {proc.returncode} {output.decode('utf8','replace')[-500:]}")
        after = inspect(path, writing=True)
        config.require(after.identity[:2] == before.identity[:2] and after.raw == raw
                       and after.tracks == before.tracks and after.protected == before.protected)
        _extract(path, after, tools)
        config.require(service.identity(path) == after.identity)
        return after
    except Exception as exc:
        if proc.poll() is None:
            proc.wait()
        raise service.WriteUnknown(f"添付の書き込み結果を確認できません。{exc}") from exc


def embed(path, project, mapping, tools):
    before = inspect(path, writing=True)
    config.require(before.raw is None and set(r["uid"] for r in mapping) == before.tracks.keys())
    raw = config.composer_bytes(project, mapping, before.tracks)
    service._store(path.parent / NAME, raw)
    return edit(path, before, tools, raw, path.parent)


@dataclass(frozen=True)
class Prepared:
    path: Path
    package: Package
    tools: service.Tools
    raw: bytes | None
    backup: Path


def prepare(path, loaded, plan, delete, directory, root):
    config.require(service.identity(path) == loaded.identity)
    before = inspect(path, writing=True)
    config.require(before.identity == loaded.identity and before.raw == loaded.raw)
    tools = service.detect(directory)
    _extract(path, before, tools)
    raw = None if delete else (plan if isinstance(plan, bytes) else before.encode(plan))
    if raw is not None:
        config.decode(raw, before.tracks)
    if before.raw == raw:
        raise ValueError("保存する変更がありません。")
    root.mkdir(parents=True, exist_ok=True)
    backup = Path(mkdtemp(prefix="settings-", dir=root))
    service._store(backup / "source.json", json.dumps(dict(path=str(path), identity=before.identity)).encode())
    service._store(backup / ("original.json" if before.raw else "original.empty"), before.raw or b"")
    if raw:
        service._store(backup / NAME, raw)
    return Prepared(path, before, tools, raw, backup)


def commit(job):
    old = job.backup / ("original.json" if job.package.raw else "original.empty")
    metadata = dict(path=str(job.path), identity=list(job.package.identity))
    config.require(json.loads((job.backup / "source.json").read_bytes()) == metadata)
    config.require(old.read_bytes() == (job.package.raw or b""))
    config.require(inspect(job.path, writing=True) == job.package)
    return edit(job.path, job.package, job.tools, job.raw, job.backup)
