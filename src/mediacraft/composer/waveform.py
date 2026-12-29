"""Source-relative audio extrema. No edit offsets or mixer settings enter the cache."""
from array import array
from dataclasses import dataclass
import hashlib
from pathlib import Path
import sqlite3
from time import time_ns

from mediacraft.chapters.model import SECOND, MS
from mediacraft.composer.model import Source, Track
from mediacraft.media.av_loader import load_av


BIN = MS // 2
BINS = 32768
CHUNK = BIN * BINS
COARSE = 256
DISK_LIMIT = 512 * 1024**2


@dataclass(frozen=True)
class Audio:
    source: Source
    track: Track

    @property
    def key(self):
        s, t = self.source, self.track
        fields = ("peaks-s16-v1", BIN, BINS, COARSE, str(s.path), s.size, s.modified, s.file_id,
                  s.sample or s.digest, t.index, t.uid, t.mux_id, t.codec, t.channels,
                  t.sample_rate, t.start, t.end)
        return hashlib.sha256(repr(fields).encode()).hexdigest()


def resolution(scale):
    # At least one bin per pixel, even at maximum zoom.
    count = int(SECOND / (scale * BIN))
    return min(BINS, 1 << max(0, count.bit_length() - 1))


def reduce_peaks(data, factor):
    """Planar pairs (minimum, maximum), grouped without discarding any samples."""
    if factor == 1:
        return data
    values = memoryview(data).cast("h")
    out = array("h")
    step = factor * 2
    for i in range(0, len(values), step):
        out.append(min(values[i:i+step:2]))
        out.append(max(values[i+1:i+step:2]))
    return out.tobytes()


def accumulate(peaks, frame, ns, duration):
    # A frame PTS identifies its first decoded sample, after codec delay/skip.
    # Locate bin boundaries in sample units rather than rounding a frame length.
    rate = frame.sample_rate
    for ch, plane in enumerate(frame.planes):
        samples = memoryview(plane).cast("h")[:frame.samples]
        lane = peaks[ch if len(peaks) == 2 else 0]
        start = max(0, -((ns * rate + rate // 2) // SECOND))
        stop = min(frame.samples, -(((ns - duration) * rate + rate // 2) // SECOND))
        while start < stop:
            index = (ns * rate + start * SECOND + rate // 2) // (BIN * rate)
            if index >= BINS:
                break
            finish = min(stop, -(((ns - (index+1)*BIN) * rate + rate // 2) // SECOND))
            segment = samples[start:finish]
            k = 2 * index
            lane[k] = min(lane[k], min(segment))
            lane[k+1] = max(lane[k+1], max(segment))
            start = finish


class SampleClock:
    """Keep sample continuity across packet timestamps quantized to one container tick."""
    def __init__(self, start, rate):
        self.origin = start
        self.rate = rate
        self.count = None
        self.block = None

    def position(self, pts, tick, samples, block):
        if self.count is None:
            # For a seek into regularly packetized audio, recover the nearest
            # packet boundary on the source sample grid if the PTS supports it.
            self.count = round((pts-self.origin)*self.rate / (SECOND*samples)) * samples
        ns = self.origin + round(self.count*SECOND / self.rate)
        # Only the first packet in a Matroska lace has an independent
        # timestamp. Subsequent demuxer PTS can accumulate rounding error.
        boundary = block is None or block != self.block
        self.block = block
        if boundary and abs(ns-pts) > min(MS, tick):
            self.origin, self.count, ns = pts, 0, pts  # gap or change in cadence
        self.count += samples
        return ns


def decode(audio, number, cancel):
    """Decode one tile with seek preroll. PyAV takes care of skip/discard side data."""
    av = load_av()
    t = audio.track
    begin = t.start + number * CHUNK
    duration = min(CHUNK, t.end - begin)
    with av.open(str(audio.source.path)) as media:
        stream = media.streams[t.index]
        if (stream.type != "audio" or stream.codec_context.name != t.codec
                or t.channels and t.channels != stream.channels):
            raise ValueError("音声トラックが一致しません。")
        # A delayed channel may start far into a long recording.
        if number or begin // 1000 > (media.start_time or 0) + 2_000_000:
            media.seek((begin - SECOND) // 1000, backward=True)
        lanes = 2 if stream.channels == 2 else 1
        peaks = [array("h", [32767, -32768]) * BINS for _ in range(lanes)]
        convert = av.AudioResampler(format="s16p", layout=stream.layout, rate=stream.sample_rate)
        clock = SampleClock(t.start, stream.sample_rate)
        matroska = "matroska" in media.format.name
        # Check cancellation even in long gaps between audio packets.
        for packet in media.demux():
            if cancel.is_set():
                return None
            if packet.stream.index != stream.index:
                continue
            for frame in packet.decode():
                if frame.pts is None:
                    raise ValueError("音声フレームのPTSを取得できません。")
                pts = round(frame.pts * frame.time_base * SECOND)
                if t.codec == "aac" or t.codec.startswith("pcm_"):
                    pts = clock.position(pts, round(frame.time_base * SECOND), frame.samples,
                                         packet.pos if matroska else None)
                ns = pts - begin
                if ns >= duration:
                    break
                if ns + round(frame.samples * SECOND / frame.sample_rate) <= 0:
                    continue
                for pcm in convert.resample(frame):
                    accumulate(peaks, pcm, ns, duration)
            else:
                continue
            break
    # Empty bins (gaps, short last tile) represent silence, not the initial extrema.
    for lane in peaks:
        for i in range(0, len(lane), 2):
            if lane[i] > lane[i+1]:
                lane[i] = lane[i+1] = 0
    return b"".join(lane.tobytes() for lane in peaks)


class Cache:
    """One SQLite connection per worker batch, shared across Composer sessions."""
    def __init__(self, folder: Path, limit=DISK_LIMIT):
        self.path = folder / "composer-peaks-v1.sqlite3"
        self.limit = limit

    def open(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        db = sqlite3.connect(self.path, timeout=1)
        try:
            size = db.execute("PRAGMA page_size").fetchone()[0]
            db.execute(f"PRAGMA max_page_count={self.limit // size}")
            db.execute("""CREATE TABLE IF NOT EXISTS peaks (
                id TEXT, tile INTEGER, used INTEGER, fine BLOB, coarse BLOB,
                PRIMARY KEY(id,tile))""")
            return db
        except Exception:
            db.close()
            raise

    def clear(self):
        if not self.path.exists():
            return
        db = self.open()
        try:
            with db:
                db.execute("DELETE FROM peaks")
            db.execute("VACUUM")
        finally:
            db.close()

    @staticmethod
    def read(db, key, tile, step):
        coarse = step >= COARSE
        query = ("SELECT coarse FROM peaks WHERE id=? AND tile=?" if coarse else
                 "SELECT fine FROM peaks WHERE id=? AND tile=?")
        row = db.execute(query, (key, tile)).fetchone()
        if row:
            db.execute("UPDATE peaks SET used=? WHERE id=? AND tile=?", (time_ns(), key, tile))
            return reduce_peaks(row[0], step // COARSE if coarse else step)

    def write(self, db, key, tile, data):
        small = reduce_peaks(data, COARSE)
        size = len(small) + len(data)
        # Reserve headroom for indexes, partially filled pages and metadata.
        budget = self.limit * 9 // 10
        if size > budget:
            return
        used = db.execute("SELECT sum(length(fine)+length(coarse)) FROM peaks").fetchone()[0] or 0
        if used + size > budget:
            for rowid, length in db.execute(
                    "SELECT rowid,length(fine)+length(coarse) FROM peaks ORDER BY used").fetchall():
                db.execute("DELETE FROM peaks WHERE rowid=?", (rowid,))
                used -= length
                if used + size <= budget:
                    break
        db.execute("INSERT OR REPLACE INTO peaks VALUES (?,?,?,?,?)",
                   (key, tile, time_ns(), data, small))
