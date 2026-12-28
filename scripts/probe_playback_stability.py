"""Opt-in Windows regression probe. Only uses synthetic media in a private directory."""
import argparse
from dataclasses import replace
import json
import os
from pathlib import Path
import subprocess
import sys
from time import perf_counter as monotonic

from PySide6.QtCore import QSettings
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QWidget


ROOT = Path(__file__).resolve().parents[1]


def movie(folder, vfr, gop, tracks):
    path = folder / f"{'vfr' if vfr else 'cfr'}-{gop}-{tracks}.mkv"
    if not path.exists():
        sub = folder / "test.srt"
        sub.write_text("1\n00:00:00,100 --> 00:00:03,000\nMarker\n", encoding="utf8")
        # Encode the original 25 Hz frame counter both visibly and as 8 binary cells.
        vf = ["drawbox=0:0:128:16:black:t=fill"]
        vf += [f"drawbox={16*i}:0:16:16:white:t=fill:enable='bitand(n,{1<<i})'" for i in range(8)]
        vf += [r"drawtext=fontfile='C\:/Windows/Fonts/arial.ttf':text='%{n}':x=8:y=30:fontsize=24:fontcolor=white:box=1:boxcolor=black"]
        if vfr:
            vf += [r"select=not(mod(n\,2))+not(mod(n\,5))"]
        maps = ["-map", "0:v"] * (2 if tracks == "dual" else 1)
        maps += ["-map", "1:a"] * (1 if tracks == "single" else 2)
        subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "testsrc2=size=256x144:rate=25",
                        "-f", "lavfi", "-i", "anullsrc=r=48000:cl=mono", "-i", sub, "-t", "8",
                        *maps, "-map", "2:s", "-vf", ",".join(vf), "-fps_mode", "vfr",
                        "-c:v", "libx264", "-g", str(gop), "-c:a", "flac", "-c:s", "srt", path],
                       check=True)
    frames = json.loads(subprocess.check_output(
        ["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries",
         "packet=pts_time,flags", "-of", "json", path]))["packets"]
    pts = sorted(round(float(f["pts_time"])*1000) for f in frames)
    assert pts == [40*n for n in range(200) if not vfr or not n%2 or not n%5]
    return path, pts, [f["pts_time"] for f in frames if "K" in f["flags"]]


def pixels(p):
    image = p.command("screenshot-raw", "video")
    assert image["format"] == "bgr0" and image["w"] == 256
    data = image["data"]
    return 40 * sum(1 << i for i in range(8) if data[8*image["stride"]+4*(8+16*i)] > 127)


def wait(predicate, timeout=5):
    until = monotonic()+timeout
    while not predicate():
        if monotonic() > until:
            raise TimeoutError("operation did not complete")
        QTest.qWait(2)


def run(args, folder, out):
    start = monotonic()
    trace = []
    def log(*event):
        trace.append([round((monotonic()-start)*1000, 3), *event])

    app = QApplication([])
    if args.engine != "player":
        w = QWidget()
        w.resize(512, 288)
        w.show()
        import mpv
        if args.engine == "backend":
            from mediacraft.player.mpv_backend import MpvBackend
            backend = MpvBackend()
            backend.initialize(int(w.winId()))
            p = backend._player
            p.mute = True
        else:
            p = mpv.MPV(wid=str(int(w.winId())), idle=True, keep_open=True, pause=True,
                        hwdec="auto-safe", mute=True, osc=False)
            backend = None
        if args.read is not None:
            p.demuxer_readahead_secs = args.read
        if args.sync:
            p.demuxer_thread = False
        if args.lavf:
            p.demuxer = "lavf"
        p.hr_seek_demuxer_offset = args.preroll
        if args.no_drop:
            p.hr_seek_framedrop = False
        if args.debug:
            p.set_loglevel("debug")
            def msg(level, prefix, text):
                if prefix in ("mkv", "vd", "cplayer", "demux", "ffmpeg/video"):
                    log(prefix, text.strip())
            p._log_handler = msg
    else:
        from mediacraft.app import settings
        from mediacraft.ui.main_window import MainWindow
        settings.QSettings = lambda: QSettings(str(folder / "probe.ini"), QSettings.Format.IniFormat)
        w = MainWindow()
        w.show()
        wait(lambda: w._player_initialized)
        player = w._controller
        player.set_mute(True)
        backend = player.backend
        w._load_file(str(movie(folder, False, 180, "audio")[0]), autoplay=False)
        wait(lambda: backend.ready() and not w.channels.pending and w.chapters.snapshot is not None)
        p = backend._mpv._player
        import mpv
    events = {getattr(mpv.MpvEventID, key):key for key in
              ("SEEK", "PLAYBACK_RESTART", "FILE_LOADED", "TRACKS_CHANGED", "VIDEO_RECONFIG", "AUDIO_RECONFIG")
              if hasattr(mpv.MpvEventID, key)}
    def event(e):
        if e.event_id.value in events:
            log(events[e.event_id.value])
    p.register_event_callback(event)
    def changed(name, value):
        log(name, value)
    for key in ("time-pos", "pause", "seeking", "aid", "vid", "hwdec-current"):
        p.observe_property(key, changed)

    def settled():
        if backend:
            return backend.settled_position()
        if p.seeking is False:
            position = p.time_pos
            if p.seeking is False:
                return position

    def seek(value):
        log("request-seek", value)
        if args.engine == "backend":
            backend.seek_absolute(value)
        elif backend:
            player.seek_absolute(value)
        else:
            p.command("seek", value, "absolute", "exact")

    def perform(case, path, pts):
        vfr, gop, tracks, hw, cache, speed, full, playing, pip, mix, burst = case
        if args.engine == "backend":
            p.command("stop")
            p.aid = "auto"
            p.sid = "no"
            backend.load(path, autoplay=False)
            wait(lambda: backend.ready() and settled() is not None)
            p.speed = speed
        elif backend:
            w._load_file(str(path), autoplay=False)
            wait(lambda: backend.ready() and not w.channels.pending and not w.chapters.pending
                 and not w.chapters.pool.activeThreadCount() and settled() is not None)
            assert not w.channels.failed
            w._frame_controller.set_inspection_mode(True)
            player.set_speed(speed)
        else:
            p.pause = True
            p.command("loadfile", str(path), "replace", -1, "aid=1,sid=no")
            wait(lambda: any(ev[1] == "FILE_LOADED" for ev in trace) and settled() is not None)
            p.speed = speed
        if args.engine == "player":
            if p.hwdec != hw:
                p.hwdec = hw
                wait(lambda: settled() is not None)
        if backend and tracks == "dual":
            from mediacraft.player.channels import Inset, Strip
            ctrl = w.channels
            plan = ctrl.plan
            ctrl.change(replace(plan, display=plan.choices("video")[1],
                                inset=Inset(plan.reference) if pip else None,
                                mixer=(Strip(True), Strip(True, -6)) if mix else ()))
            wait(lambda: not ctrl.busy and ctrl.request is None)
            assert ctrl.plan.display.id == 2
        if full:
            w.toggle_fullscreen()
            wait(w.isFullScreen)
        if playing:
            player.toggle_play_pause()
            wait(lambda: p.time_pos > .04)
        if args.idle:
            wait(lambda: p.demuxer_cache_state.get("idle"))
        if args.late_cache:
            p.demuxer_seekable_cache = "yes"
        if tracks != "single":
            log("switch", p.aid, p.sid, "subtitle" if mix else args.switch)
            if backend:
                backend.restore_tracks({"aid":2, "sid":1} if not mix else {"sid":1})
            else:
                if args.switch in ("both", "audio"):
                    p.aid = 2
                if args.switch in ("both", "subtitle"):
                    p.sid = 1
                log("switched", args.switch)
        if burst:
            seek(6.4)
            seek(.8)
        seek(1.6)
        if playing and args.pause_at_request:
            player.toggle_play_pause()
        wait(lambda: (settled() or 0) >= 1.59)
        if playing and not args.pause_at_request:
            player.toggle_play_pause()
            wait(lambda: settled() is not None and p.pause)
        at = settled()
        log("seek-returned", at)
        if args.inspect_seek:
            seek_image = pixels(p)
            log("seek-image-ms", seek_image, p.video_frame_info, p.audio_pts)
        log("step", 1)
        if args.engine == "backend":
            backend.frame_step(1)
            wait(lambda: (settled() or 0) > 1.6 and p.pause)
        elif backend:
            w._request_frame_step(1)
            if w.chapters.snapshot:
                w.chapters.add()
                assert not w.chapters.model.dirty
                log("early-chapter-rejected")
            wait(lambda: not w._frame_controller.stepping and (settled() or 0) > 1.6)
        else:
            p.command("frame-step", 1, "mute")
            wait(lambda: (settled() or 0) > 1.6 and p.pause)

        actual = settled()
        chapter = None
        if args.engine == "player" and w.chapters.snapshot:
            w.chapters.add()
            if w.chapters.model.dirty:
                chapter = w.chapters.model.items[-1].start_ns/1e6
                w.chapters.model.items = w.chapters.model.saved
            else:
                chapter = -1
        shown = pixels(p)
        log("options", p.demuxer_seekable_cache, p.demuxer_max_back_bytes, p.demuxer_thread)
        log("step-image-ms", shown, actual, chapter, p.video_frame_info, p.audio_pts, p.eof_reached, p.demuxer_cache_state.get("reader-pts"))
        expected = pts[pts.index(1600)+1]
        errors = [abs(1600-at*1000), abs(actual*1000-expected), abs(shown-expected)]
        if args.inspect_seek:
            errors.append(abs(seek_image - 1600))
        if chapter is not None:
            errors.append(abs(chapter-expected))
        back = None
        if args.reverse:
            log("step", -1)
            if args.engine == "backend":
                backend.frame_step(-1)
                wait(lambda: settled() is not None and p.time_pos < actual)
            elif backend:
                w._request_frame_step(-1)
                wait(lambda: not w._frame_controller.stepping and settled() is not None)
            else:
                p.command("frame-step", -1, "seek")
                wait(lambda: settled() is not None and p.time_pos < actual)
            back = [settled()*1000, pixels(p)]
            log("back-ms", *back)
            errors.extend(abs(x-1600) for x in back)
        return dict(seek=at*1000, expected=expected, position=actual*1000, image=shown,
                    chapter=chapter, back=back, error=max(errors), hw=p.hwdec_current)
    try:
        failures = 0
        print(p.mpv_version, args.engine, flush=True)
        for case in cases(args):
            vfr, gop, tracks, hw, cache, *_ = case
            path, pts, keys = movie(folder, vfr, gop, tracks)
            p.hwdec = hw
            p.demuxer_seekable_cache = cache
            errors = []
            for i in range(args.count):
                if args.late_cache:
                    p.demuxer_seekable_cache = "auto"
                trace = []
                start = monotonic()
                log("load", path.name)
                try:
                    result = perform(case, path, pts)
                except TimeoutError as exc:
                    if args.engine == "player":
                        log("timeout-state", w.channels.pending, w.channels.busy, w.chapters.pending,
                            w.chapters.pool.activeThreadCount(), w._frame_controller.stepping)
                    result = dict(error=None, timeout=str(exc), position=p.time_pos,
                                  seeking=p.seeking, paused=p.pause, hw=p.hwdec_current)
                print(json.dumps(dict(case=case, i=i, keys=keys, trace=trace, **result)), file=out, flush=True)
                errors.append(result["error"])
                if w.isFullScreen():
                    w.leave_fullscreen()
                    wait(lambda: not w.isFullScreen())
            failed = sum(x is None or x > 1 for x in errors)
            failures += failed
            print(case, len(errors), "fail", failed,
                  "max-ms", max((x for x in errors if x is not None), default=None), flush=True)
    finally:
        if args.engine == "backend":
            backend.shutdown()
        elif not backend:
            p.terminate()
        w.close()
        app.processEvents()
    return failures


def cases(args):
    for vfr in (False, True):
        if not args.matrix:
            yield (vfr, 180, "audio", args.hw, args.cache, 1.25, False, False, False, False, False)
            continue
        # gop, tracks, hw, cache, speed, full screen, playing, PiP, mix, burst
        yield (vfr, 180, "audio", "auto-safe", "auto", 1.25, True, False, False, False, False)
        yield (vfr, 12, "single", "no", "no", 1., False, True, False, False, True)
        yield (vfr, 180, "single", "auto-safe", "yes", 1.25, True, False, False, False, True)
        yield (vfr, 12, "audio", "no", "auto", 1., False, False, False, False, False)
        yield (vfr, 180, "dual", "auto-safe", "auto", 1.25, True, False, True, True, True)
        yield (vfr, 12, "dual", "auto-safe", "auto", 1., False, True, False, True, False)
        yield (vfr, 180, "dual", "auto-safe", "yes", 1., False, False, True, False, False)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path)
    parser.add_argument("--count", type=int, default=1)
    parser.add_argument("--engine", choices=("raw", "backend", "player"), default="raw")
    parser.add_argument("--switch", choices=("both", "audio", "subtitle", "none"), default="both")
    parser.add_argument("--pause-at-request", action="store_true")
    parser.add_argument("--matrix", action="store_true")
    parser.add_argument("--sync", action="store_true")
    parser.add_argument("--late-cache", action="store_true")
    parser.add_argument("--idle", action="store_true")
    parser.add_argument("--lavf", action="store_true")
    parser.add_argument("--no-drop", action="store_true")
    parser.add_argument("--debug", action="store_true")
    parser.add_argument("--preroll", type=float, default=0)
    parser.add_argument("--read", type=float)
    parser.add_argument("--cache", default="auto")
    parser.add_argument("--hw", default="auto-safe")
    parser.add_argument("--reverse", action="store_true")
    parser.add_argument("--inspect-seek", action="store_true")
    args = parser.parse_args()
    if args.count < 1:
        parser.error("--count must be positive")
    if args.engine != "raw" and args.switch != "both":
        parser.error("--switch is only for raw libmpv")
    if args.matrix and args.engine != "player":
        parser.error("--matrix requires --engine player")
    sys.path.insert(0, str(ROOT / "src"))
    vendor = ROOT / "vendor/mpv"
    dll = os.add_dll_directory(str(vendor))
    os.environ["PATH"] = str(vendor) + os.pathsep + os.environ["PATH"]
    from tempfile import TemporaryDirectory
    with TemporaryDirectory() as temp, args.output.open("x", encoding="utf8") as out:
        failed = run(args, Path(temp), out)
    sys.exit(1 if failed else 0)
