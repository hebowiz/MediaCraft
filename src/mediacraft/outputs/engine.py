"""One isolated libmpv. All potentially blocking calls run off the Qt thread."""
from bisect import bisect_left
from dataclasses import replace
import importlib
from pathlib import Path
import re
from threading import Event
from time import monotonic, sleep

from mediacraft.media.av_loader import load_av
from mediacraft.player import attachments
from mediacraft.player.channels import NS, Strip, audio_graph, identify, probe, tail_end
from mediacraft.player.mpv_backend import MpvBackend


def devices(player):
    return {item["name"]: item["description"] for item in player.audio_device_list
            if re.fullmatch(r"wasapi/\{[0-9a-fA-F-]+\}", item["name"])}


def resolve(package, plan, kind, uid):
    ids = package.ids(plan)
    for track in plan.choices(kind):
        if ids[track.index] == uid:
            return track
    raise ValueError("TrackUID not found for output type")


def interval(start, end, reference):
    if end <= start:
        raise ValueError("Unknown track limits")
    return (start-reference)/NS, (end-reference)/NS


def verify_video_position(track, target, actual):
    # mpv can present the adjacent sample for an in-between time. Inside the
    # existing bounded index, reject unrelated GOPs and non-video positions.
    times = track.presentation
    if times and times[0] <= target <= times[-1]:
        i = bisect_left(times, target - 1e-6)
        candidates = times[max(i-1, 0):i+1] if abs(times[i]-target) > 1e-6 else (times[i],)
        valid = any(abs(actual - t) <= .001 for t in candidates)
    else:
        valid = abs(actual - target) <= max(.25, 2 / (track.fps or 25))
    if not valid:
        raise ValueError(f"映像位置を確認できません（要求 {target:.3f} 秒、実測 {actual:.3f} 秒）")


def wait_for(test, cancel):
    until = monotonic() + 8
    while not test():
        if cancel.is_set() or monotonic() >= until:
            raise TimeoutError("mpv operation did not complete")
        sleep(.005)


class Engine:
    def __init__(self, kind, window_id, visible, cancel):
        if kind not in ("video", "audio"):
            raise ValueError("Unknown worker type")
        self.kind = kind
        self.visible = visible
        self.cancel = cancel
        self.backend = b = MpvBackend()
        b._configure_dll_search_path()
        b._mpv_module = importlib.import_module("mpv")
        opts = (dict(wid=str(window_id), audio="no", hwdec="auto-safe") if kind == "video"
                else dict(video="no", ao="null", ao_null_buffer=.08))
        self.p = b._player = b._mpv_module.MPV(
            **opts, idle=True, keep_open=True, pause=True, mute=True,
            config=False, load_scripts=False, osc=False, sub="no",
            input_default_bindings=False, audio_display="no",
            audio_file_auto="no", sub_auto="no", log_handler=b._log_message, loglevel="warn")
        self.p.register_event_callback(b._on_event)
        self.device = self.uid = self.path = None
        self.muted = True
        self.active = False
        self.ready = False
        self.bounds = None
        self.origin = self.reference = 0

    def output(self, device):
        if self.kind != "audio" or self.path:
            raise ValueError("Set the audio endpoint before loading")
        self.device = None
        if device != "null" and device not in devices(self.p):
            raise ValueError("No such WASAPI output")
        self.p.ao = "null" if device == "null" else "wasapi"
        if device != "null":
            self.p.audio_device = device
        self.device = device

    def check_output(self):
        if self.kind == "audio" and self.device not in (None, "null"):
            p = self.p
            if self.device not in devices(p) or p.audio_device != self.device or (
                    self.ready and p.current_ao != "wasapi"):
                self.silence()
                raise RuntimeError("Output device unavailable")

    def silence(self):
        self.active = False
        self.visible(False)
        self.p.mute = True
        self.p.pause = True

    def release(self):
        self.silence()
        self.backend.clear_media()
        wait_for(self.backend.media_released, self.cancel)
        self.p.lavfi_complex = ""
        self.p.vid = "auto" if self.kind == "video" else "no"
        self.p.aid = "auto" if self.kind == "audio" else "no"
        self.path = self.plan = self.package = self.uid = self.track = self.bounds = None
        self.ready = False

    def load(self, data):
        self.release()
        if self.kind == "audio" and not self.device:
            raise ValueError("Explicit audio endpoint required")
        self.check_output()
        path = Path(data["path"])
        if not path.is_absolute() or path.suffix.lower() != ".mkv" or not path.is_file():
            raise ValueError("Only local Matroska files supported")
        self.package = attachments.inspect(path)
        if list(self.package.identity) != data["identity"]:
            raise ValueError("File identity changed")
        self.backend.load(path, autoplay=False)
        wait_for(lambda: self.backend.ready() and self.p.time_pos is not None, self.cancel)
        rows, self.origin = self.backend.package_info()
        self.plan = probe(path, identify(rows), self.origin, self.cancel)
        if attachments.stamp(path) != self.package.identity:
            raise ValueError("File changed while opening")
        self.reference = resolve(self.package, self.plan, "video", data["referenceUid"]).start
        # The worker decodes physical PTS. Invert the correction exactly once
        # for bounds, seek, position and video frame verification.
        if self.kind == "video":
            self.reference -= data.get("delayNs", 0)
        self.path = path
        self.select(data)

    def select(self, data):
        self.silence()
        self.ready = False
        uid = data["trackUid"]
        t = resolve(self.package, self.plan, self.kind, uid)
        end = t.end
        if self.kind == "audio":
            with load_av().open(str(self.path)) as c:
                end = tail_end(c, c.streams[t.index], self.cancel, t.start)
        self.bounds = interval(t.start, end, self.reference)
        p = self.p
        # A single video has its own keyframe index. The composite graph's
        # multi-stream preroll would decode seconds of unused 4K video here.
        p.hr_seek_demuxer_offset = self.plan.preroll if self.kind == "audio" else 0
        # Only allow an internally built mixer graph. Never accept filter text via IPC.
        mix = data.get("mix", [])
        if mix:
            if self.kind != "audio" or uid not in mix:
                raise ValueError("Bad mix")
            tracks = [resolve(self.package, self.plan, "audio", u) for u in mix]
            with load_av().open(str(self.path)) as c:
                end = max(tail_end(c, c.streams[a.index], self.cancel, a.start) for a in tracks)
            self.bounds = interval(min(a.start for a in tracks), end, self.reference)
            strips = tuple(Strip(a in tracks) for a in self.plan.choices("audio"))
            p.lavfi_complex = audio_graph(replace(self.plan, mixer=strips))
        else:
            if p.lavfi_complex:
                p.lavfi_complex = ""
            if self.kind == "video":
                p.vid = t.id
            else:
                p.aid = t.id
        wait_for(lambda: any(r["selected"] and r["type"] == self.kind and r["id"] == t.id
                             for r in p.track_list), self.cancel)
        self.track = t
        self.uid = uid
        self.ready = True
        self.check_output()

    def position(self):
        pos = self.p.time_pos
        return None if pos is None else pos + (self.origin-self.reference)/NS

    def seek(self, value):
        if not self.bounds[0] <= value < self.bounds[1]:
            self.silence()
            return
        self.p.pause = True
        self.backend.seek_absolute(value + (self.reference-self.origin)/NS)
        wait_for(lambda: self.backend.settled_position() is not None, self.cancel)
        if self.kind == "video":
            verify_video_position(self.track, value + self.reference/NS, self.p.time_pos + self.origin/NS)
        self.check_output()
        self.active = True
        if self.kind == "video":
            self.visible(True)

    def monitor(self):
        self.check_output()
        if self.active and self.p.eof_reached:
            self.silence()

    def state(self):
        p = self.p
        return dict(ready=self.ready, released=self.path is None, trackUid=self.uid,
                    device=self.device, position=self.position() if self.active else None,
                    playbackState=("idle" if not self.ready else "outside" if not self.active
                                   else "paused" if p.pause else "playing"),
                    speed=p.speed, volume=p.volume, mute=p.mute, bounds=self.bounds,
                    originNs=self.origin, referenceNs=self.reference, ao=p.current_ao)

    def execute(self, op, data):
        p = self.p
        if op == "get_state":
            self.monitor()
            if data.get("probeFrame") and self.kind == "video" and self.active:
                image = p.command("screenshot-raw", "video")
                if image["format"] != "bgr0":
                    raise ValueError("Unexpected frame format")
                center = image["stride"] * (image["h"]//2) + 4*(image["w"]//2)
                return dict(self.state(), bgr=list(image["data"][center:center+3]))
        elif op == "release":
            self.release()
        elif op == "set_output_device":
            self.output(data["device"])
        elif op == "load":
            self.load(data)
        elif op == "set_mute":
            self.check_output()
            self.muted = bool(data["mute"])
            p.mute = self.muted or not self.active or p.pause
        elif op == "set_volume":
            p.volume = min(100, max(0, float(data["volume"])))
        elif op == "set_speed":
            self.backend.set_speed(float(data["speed"]))
        elif not self.ready:
            raise ValueError("No active file")
        elif op == "select_track":
            self.select(data)
        elif op == "stop":
            self.silence()
        elif op == "seek":
            self.seek(float(data["position"]))
        elif op == "pause":
            p.pause = True
        elif op == "play":
            if self.active:
                self.check_output()
                p.mute = self.muted
                self.backend.play()
        else:
            raise ValueError("Unknown operation")
        return self.state()
