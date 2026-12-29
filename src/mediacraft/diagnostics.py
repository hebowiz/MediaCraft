"""Opt-in playback trace. The sampler only reads mpv, never advances SeekGuard."""
from collections import deque
import csv
from datetime import datetime, timezone
from importlib.metadata import version, PackageNotFoundError
import json
import os
from pathlib import Path
import platform
import subprocess
from threading import Event, RLock, Thread
from time import perf_counter as monotonic
from zipfile import ZipFile, ZIP_DEFLATED
from io import StringIO

from PySide6.QtCore import QObject, QTimer

from mediacraft import telemetry


FAST = ("time-pos pause seeking idle-active eof-reached speed paused-for-cache cache-buffering-state "
        "demuxer-cache-duration cache-speed decoder-frame-drop-count frame-drop-count estimated-vf-fps "
        "avsync audio-pts video-frame-info/pts estimated-frame-number video-pts").split()
SLOW = ("container-fps display-fps video-codec video-bitrate hwdec-current current-vo width height "
        "audio-bitrate current-ao audio-codec-name audio-params/samplerate cache demuxer-via-network "
        "mpv-version gpu-context").split()


def prop(p, name):
    try:
        return p._get_property(name)
    except (AttributeError, KeyError, TypeError, ValueError, RuntimeError, SystemError):
        return None


def source_info(p):
    data = {k: prop(p, k) for k in SLOW}
    tracks = prop(p, "track-list")
    if isinstance(tracks, list):
        data["tracks"] = [{k: t.get(k) for k in ("id","src-id","type","codec","selected","default",
                          "demux-w","demux-h","demux-fps","demux-samplerate")} for t in tracks[:256]]
    for key in ("af","vf"):
        filters = prop(p, key)
        if isinstance(filters, list):
            data[key] = [f.get("name") for f in filters]
    lavfi = prop(p, "lavfi-complex")
    if isinstance(lavfi, str):
        # The graph is constructed by MediaCraft. Never include a file URL.
        data["lavfi"] = lavfi[:4096] if "/" not in lavfi and "\\" not in lavfi else "active"
    return data


def system_info():
    info = dict(os=platform.platform(), cpu=os.getenv("PROCESSOR_IDENTIFIER") or platform.processor(),
                logical_cpus=os.cpu_count(), python=platform.python_version(), git=None)
    try:
        info["version"] = version("mediacraft")
    except PackageNotFoundError:
        info["version"] = None
    root = Path(__file__).resolve().parents[2]
    if (root/".git").exists():
        try:
            info["git"] = subprocess.check_output(["git","rev-parse","HEAD"], cwd=root, timeout=3,
                    creationflags=getattr(subprocess,"CREATE_NO_WINDOW",0)).decode().strip()
        except (OSError, subprocess.SubprocessError):
            pass
    if os.name == "nt":
        import ctypes as ct
        class Display(ct.Structure):
            _fields_ = [("size",ct.c_uint),("name",ct.c_wchar*32),("label",ct.c_wchar*128),
                        ("flags",ct.c_uint),("id",ct.c_wchar*128),("key",ct.c_wchar*128)]
        row = Display(ct.sizeof(Display))
        gpu = set()
        for i in range(32):
            if not ct.windll.user32.EnumDisplayDevicesW(None,i,ct.byref(row),0):
                break
            if row.flags & 1:
                gpu.add(row.label)
        info["gpu"] = sorted(gpu)
    return info


CLOCKS = ("time-pos","audio-pts","video-frame-info/pts","picture_changes")


def picture_change(p):
    # A fingerprint never leaves this thread. Only the count is recorded.
    try:
        frame = p.command("screenshot-raw", "video")
        return hash(frame["data"][::251])
    except Exception:
        return None


class Trace:
    def __init__(self, capacity=24000):
        self.start = monotonic()
        self.utc = datetime.now(timezone.utc).isoformat()
        self.lock = RLock()
        self.done = Event()
        self.events = deque(maxlen=capacity)
        self.samples = deque(maxlen=capacity)
        self.lost = {"events":0, "samples":0}
        self.active = {}
        self.files = {}
        self.entry = {}
        self.info = {}
        self.generation = 0
        self.seq = 0
        self.state = {}
        self.p = None
        self.drive = ""
        self.path = None
        self.workers = ()
        self.compare_pictures = False
        self.interval = .15
        self.last = {}
        self.stop_since = {}
        self.thread = None

    def file_id(self, path):
        if not path:
            return None
        key = str(path).casefold()
        if key not in self.files and len(self.files) < 2048:
            self.files[key] = f"F{len(self.files)+1}"
        return self.files.get(key)

    def request(self, path, autoplay):
        with self.lock:
            self.generation += 1
            self.drive = path.drive
            self.state = {}
            self.path = path
            self.event("load.request", file=self.file_id(path), autoplay=autoplay)

    def append(self, key, data):
        rows = getattr(self,key)
        if len(rows) == rows.maxlen:
            self.lost[key] += 1
        rows.append(data)

    def event(self, name, **data):
        with self.lock:
            entry = data.get("entry")
            if name == "load.dispatched" and entry is not None:
                self.entry[entry] = self.generation
                if len(self.entry)>2048:
                    self.entry.pop(next(iter(self.entry)))
            gen = data.pop("generation", self.entry.get(entry,self.generation))
            self.append("events",dict(t=round(monotonic()-self.start,6), generation=gen, event=name, **data))

    def begin(self, name, path):
        with self.lock:
            self.seq += 1
            row = dict(task=name, file=self.file_id(path), token=self.seq, generation=self.generation)
            self.active[self.seq] = (monotonic(),row)
            self.event("begin", **row)
            return self.seq

    def finish(self, token, status, end):
        with self.lock:
            if token in self.active:
                start,row = self.active.pop(token)
                self.event("end", status=status, elapsed_ms=round((end-start)*1000,3), **row)

    def snapshot(self):
        with self.lock:
            return dict(events=sorted(self.events,key=lambda e:e["t"]), samples=list(self.samples), lost=dict(self.lost),
                        utc=self.utc, system=dict(self.info), interval=self.interval, compare_pictures=self.compare_pictures)

    def detect(self, s):
        last = self.last
        self.last = s
        t = s["t"]
        active = (last and last["generation"] == s["generation"] and s.get("playing") and last.get("playing")
                  and s.get("seek_serial") == last.get("seek_serial") and t-last["t"] < .75)
        for key in CLOCKS:
            v = s.get(key)
            old = last.get(key)
            if (active and v is not None and old is not None
                    and 0 <= v-old < (t-last["t"])*(s.get("speed") or 1)*.1):
                begin = self.stop_since.setdefault(key,last["t"])
                if t-begin >= .28 and last["t"]-begin < .28:
                    self.event("stall", clock=key, start=begin, cache=s.get("paused-for-cache"))
            elif key in self.stop_since:
                begin = self.stop_since.pop(key)
                if last["t"]-begin >= .28:
                    self.event("resume", clock=key, start=begin, duration=round(last["t"]-begin,4),
                               generation=last["generation"])
        for key in ("pause","paused-for-cache","seeking","eof-reached","playing"):
            if s.get(key) != last.get(key):
                self.event("change", property=key, value=s.get(key))

    def run(self):
        counters = None
        try:
            self.info = system_info()
            if os.name == "nt":
                from mediacraft.diagnostic_resources import Counters
                counters = Counters()
            slow = 0
            prior = image = None
            changes = 0
            while not self.done.is_set():
                tick = monotonic()
                gen,p,gui = self.generation,self.p,self.state
                row = dict(gui, t=round(tick-self.start,6), generation=gen)
                if p is not None:
                    row.update({k:prop(p,k) for k in FAST})
                    cache = prop(p,"demuxer-cache-state") or {}
                    for k in ("fw-bytes","total-bytes","reader-pts","cache-end","eof","underrun","raw-input-rate"):
                        row["cache_"+k] = cache.get(k)
                    if row.get("video-frame-info/pts") is None:
                        row["video-frame-info/pts"] = row.get("video-pts")
                if prior != gen and self.path:
                    try:
                        size = self.path.stat().st_size
                    except OSError:
                        size = None
                    self.event("file.size", generation=gen, size=size)
                if tick >= slow or prior != gen:
                    prior = gen
                    if p is not None:
                        row.update(source_info(p))
                    if counters:
                        try:
                            row.update(counters.sample(self.drive,self.workers))
                        except Exception as exc:
                            self.event("counters.error",error=type(exc).__name__)
                    slow = tick+1
                row["playing"] = (row.get("state")=="PLAYING" and not any(row.get(k) for k in
                        ("start_pending","busy","stepping","seeking","eof-reached","switching"))
                        and (row.get("pause") is False or row.get("paused-for-cache") is True))
                if self.compare_pictures and row["playing"]:
                    current = picture_change(p)
                    if current is not None:
                        changes += current != image
                        row["picture_changes"] = changes
                    image = current
                else:
                    image = None
                row["sample_ms"] = round((monotonic()-tick)*1000,3)
                with self.lock:
                    if gen == self.generation and not self.done.is_set():
                        self.detect(row)
                        self.append("samples",row)
                self.interval = .25 if row["sample_ms"] > 70 else .15
                self.done.wait(max(.02,self.interval-(monotonic()-tick)))
        except Exception as exc:
            self.event("sampler.error",error=type(exc).__name__)
        finally:
            if counters:
                counters.close()


class Session(QObject):
    def __init__(self, window):
        super().__init__(window)
        self.window = window
        self.trace = None
        self.timer = QTimer(self, interval=100)
        self.timer.timeout.connect(self.beat)

    def start(self, compare_pictures=False):
        self.stop()
        tr = self.trace = Trace()
        tr.compare_pictures = compare_pictures
        telemetry.active = tr
        if self.window.composer:
            self.window.composer.diagnostics()
        tr.event("session.start")
        self.last = monotonic()
        p = self.window._controller
        if p.current_file:
            tr.request(p.current_file, False)
            tr.event("session.attached")
        self.beat()
        tr.thread = Thread(target=tr.run,daemon=True,name="Playback diagnostics")
        tr.thread.start()
        self.timer.start()

    def stop(self):
        self.timer.stop()
        tr = self.trace
        if tr and telemetry.active is tr:
            telemetry.active = None
            if self.window.composer:
                self.window.composer.diagnostics()
            tr.done.set()
            tr.event("session.stop")
            tr.p = None

    def beat(self):
        w = self.window
        c,p = w.channels,w._controller
        t = monotonic()
        gap = (t-self.last)*1000
        self.last = t
        b = getattr(p.backend,"_active",p.backend)
        tr = self.trace
        tr.p = getattr(b,"_player",None)
        tr.workers = tuple(x.processId() for x in w.outputs.workers.values()) if w.outputs else ()
        if w.composer and w.composer.processId():
            tr.workers += (w.composer.processId(),)
        state = dict(state=p.state.name,start_pending=p.start_pending,pending=c.pending,reading=c.reading,
                     check=c.check,busy=c.busy,ready=b.ready() if tr.p else None,
                     settled=getattr(b,"last_settled",None),chapters_pending=w.chapters.pending,
                     generation_id=c.generation,stepping=w._frame_controller.stepping,
                     switching=bool(c.request or w.chapters.session or getattr(b,"_selected",{})),seek_serial=getattr(b,"seek_count",0),
                     pip=bool(c.plan and c.plan.inset),mixer=bool(c.plan and c.plan.mixer),
                     worker_count=len(w.outputs.workers) if w.outputs else 0,
                     reference=c.plan.reference.index if c.plan and c.plan.reference else None,
                     timing=bool(c.plan and c.plan.timing),
                     channel_tasks=c.pool.activeThreadCount(),
                     chapter_tasks=w.chapters.pool.activeThreadCount(),preload=w._thumbnail_preload_enabled)
        changes = {k:v for k,v in state.items() if k!="settled" and tr.state.get(k)!=v}
        if changes:
            tr.event("state",values=changes)
        if gap>200:
            tr.event("GUI.delay",ms=round(gap,2))
        tr.state = dict(state,gui_ms=round(gap,2),heartbeat_ms=round((monotonic()-t)*1000,3))


def intervals(samples, key="time-pos"):
    """Include still-open stalls. Never bridge resets, seeks or missing samples."""
    spans = []
    start = None
    total = 0.
    prev = {}
    for s in samples:
        dt = s["t"] - prev.get("t", s["t"])
        a, b = prev.get(key), s.get(key)
        valid = (prev.get("playing") and s.get("playing") and 0 < dt < .75
                 and prev["generation"] == s["generation"] and prev.get("seek_serial")==s.get("seek_serial")
                 and a is not None and b is not None and b >= a)
        if valid:
            total += dt
        if valid and b-a < .1*dt*(s.get("speed") or 1):
            if start is None:
                start = prev["t"]
        elif start is not None:
            if prev["t"]-start >= .28:
                spans.append((start,prev["t"],prev["generation"]))
            start = None
        prev = s
    if start is not None and prev["t"]-start >= .28:
        spans.append((start,prev["t"],prev["generation"]))
    return total,spans


def stats(samples, key):
    total,spans = intervals(samples,key)
    lengths = [b-a for a,b,_ in spans]
    gaps = [y[0]-x[0] for x,y in zip(spans,spans[1:]) if x[2]==y[2]]
    return dict(observed_s=total, count=len(spans) if total else None, spans=spans,
                total_s=sum(lengths) if total else None, max_s=max(lengths,default=0) if total else None,
                mean_s=sum(lengths)/len(lengths) if lengths else None,
                mean_interval_s=sum(gaps)/len(gaps) if gaps else None,
                rate=sum(lengths)/total if total else None)


def summarize(data):
    samples, events = data["samples"], data["events"]
    loads = {}
    issues = set()
    for e in events:
        g, name = e["generation"], e["event"]
        if name == "load.request":
            loads[g] = dict(e, breakdown_ms={})
        if name in ("GUI.delay","mpv.log","sampler.error","counters.error","stall","load.error"):
            issues.add(name)
        if g not in loads:
            continue
        load = loads[g]
        if name == "file.size":
            load["size"] = e["size"]
        elif name == "end":
            load["breakdown_ms"].setdefault(e["task"],[]).append(e["elapsed_ms"])
        elif name in ("START_FILE","FILE_LOADED","PLAYBACK_RESTART","start.release","chapters.list",
                      "chapters.checked","session.attached","load.error"):
            load.setdefault(name,e["t"]-load["t"])
    metrics = {}
    last = {}
    seen = set()
    for s in samples:
        g = s["generation"]
        seen.update(k for k,v in s.items() if v is not None)
        if s.get("paused-for-cache"):
            issues.add("paused-for-cache")
        if g in loads:
            load = loads[g]
            if s.get("tracks"):
                for k in ("tracks","lavfi","af","vf","pip","mixer","hwdec-current","mpv-version","speed","worker_count","preload","reference","timing"):
                    load[k] = s.get(k)
            if "session.attached" not in load and s.get("playing") and s.get("time-pos") is not None:
                prev = last.get(g)
                if prev is not None and s["time-pos"]>prev:
                    load.setdefault("advancing",s["t"]-load["t"])
                last[g] = s["time-pos"]
            else:
                last.pop(g,None)
    for k in ("cpu","process_cpu","gpu_VideoDecode","gpu_3D","disk_busy","sample_ms","gui_ms","rss","avsync"):
        values = [s[k] for s in samples if s.get(k) is not None]
        if values:
            metrics[k] = dict(mean=sum(values)/len(values),max=max(values),min=min(values))
    for k in ("read_bytes","write_bytes","frame-drop-count","decoder-frame-drop-count"):
        values = [s[k] for s in samples if s.get(k) is not None]
        metrics[k] = sum(max(0,b-a) for a,b in zip(values,values[1:])) if len(values)>1 else None
    keys = FAST+SLOW+" cpu process_cpu disk_busy disk_read disk_response disk_queue gpu_VideoDecode gpu_Copy gpu_3D gpu_memory".split()
    return dict(system=data["system"], utc=data["utc"], lost=data["lost"], loads=list(loads.values()),
                interval_s=data["interval"], compare_pictures=data["compare_pictures"], threshold_s=.28, metrics=metrics, issues=sorted(issues),
                missing=sorted(set(keys)-seen), stalls={k:stats(samples,k) for k in CLOCKS})


def save_zip(path, data):
    def encode(value):
        return json.dumps(value, ensure_ascii=False, allow_nan=False)
    samples = data["samples"]
    stream = StringIO(newline="")
    keys = sorted(set().union(*(s.keys() for s in samples))-{"t","generation"})
    writer = csv.DictWriter(stream,fieldnames=["t","generation",*keys])
    writer.writeheader()
    for s in samples:
        writer.writerow({k:encode(v) if isinstance(v,(list,dict)) else v for k,v in s.items()})
    with ZipFile(path,"w",compression=ZIP_DEFLATED) as z:
        z.writestr("summary.json",encode(summarize(data)))
        z.writestr("samples.csv",stream.getvalue())
        z.writestr("events.jsonl","".join(encode(e)+"\n" for e in data["events"]))
        z.writestr("mpv.log","".join(encode(e)+"\n" for e in data["events"]
                                   if e["event"]=="mpv.log" or e["event"].isupper()))
