"""Compare decoded video and PCM via the actual three libmpv input graphs."""
from array import array
from dataclasses import replace
import os
from subprocess import check_output
from threading import Event
from time import monotonic, sleep

from mediacraft.chapters.model import MS
from mediacraft.composer import mux
from mediacraft.composer.direct import Direct
from mediacraft.composer.existing import open_mkv, save_metadata
from mediacraft.composer.model import Project
from mediacraft.player import attachments
from mediacraft.player.channels import graph, identify, probe
from mediacraft.player.timing import TimedInput
from test_chapter_integration import TOOLS, pytestmark, run
from test_export_integration import export


def signals(tmp_path):
    p = Project()
    for i, rate in enumerate((25, 20)):
        path = tmp_path / f"camera{i}.mkv"
        run("ffmpeg", "-v", "error", "-f", "lavfi", "-i",
            f"nullsrc=s=320x180:r={rate}:d=4,geq=lum=20+2*N:cb=128:cr=128",
            "-f", "lavfi", "-i", r"aevalsrc=0.1*eq(mod(n\,48000)\,24000):s=48000:d=4",
            "-c:v", "libx264", "-qp", "0", "-g", "48", "-c:a", "flac", path)
        p = p.add(mux.inspect(path, TOOLS))
    state = dict(large=p.main, audio=p.default_audio,
                 insets=[dict(clipId=p.clips[2].clip_id, options={"corner":"tl"})],
                 mixer={c.clip_id: dict(enabled=True, pan=pan)
                        for c, pan in zip(p.clips[1::2], (-100,100))})
    return replace(p, preview=state)


def test_pulses(tmp_path, monkeypatch):
    monkeypatch.setenv("PATH", os.environ["MEDIACRAFT_TEST_MPV"] + os.pathsep + os.environ["PATH"])
    import mpv

    path = export(signals(tmp_path), tmp_path/"base.mkv").path
    project = open_mkv(path, TOOLS)
    wav = tmp_path/"record.wav"
    engine = mpv.MPV(vo="null", ao="pcm", ao_pcm_file=str(wav), audio_format="s16",
                     keep_open=True, pause=True, untimed=True, demuxer_seekable_cache=True)

    def load(url):
        with engine.prepare_and_wait_for_event("file-loaded", timeout=10):
            engine.command("loadfile", str(url))
        return engine.track_list

    def stop():
        engine.command("stop")
        deadline = monotonic()+8
        while not engine.idle_active:
            assert monotonic() < deadline
            sleep(.005)
        engine.pause = True
        engine.lavfi_complex = ""

    def record(source, direct=None):
        rows = load(source)
        if direct:
            plan = direct.plan(direct.project, rows)
        else:
            pkg = attachments.inspect(source)
            plan = pkg.restore(probe(source, identify(rows), round(engine.demuxer_start_time*1e9), Event()))
            if plan.timing:
                timed = TimedInput(source, plan, [], engine.duration)
                stop()
                source = timed.url()
                timed.bind(plan, load(source))
                plan = timed.render(plan)
        stop()
        engine.lavfi_complex = graph(plan)
        engine.hr_seek_demuxer_offset = plan.preroll
        engine.start = plan.offset or "none"
        engine.end = plan.offset + plan.duration
        load(source)
        engine.pause = False
        deadline = monotonic()+12
        while not engine.eof_reached:
            assert monotonic() < deadline
            sleep(.005)
        stop()
        engine.start = engine.end = "none"
        raw = check_output(["ffmpeg", "-v", "error", "-i", wav, "-ar", "48000",
                            "-ac", "2", "-f", "s16le", "-"])
        data = array("h", raw)
        return [[i for i,x in enumerate(data[k::2]) if abs(x)>1000] for k in (0,1)]

    try:
        for ms in (1, -1, 10, 200, -200):
            for c in project.clips[2:]:
                project = project.move(c.clip_id, ms*MS, False)
            direct = Direct(project)
            try:
                a = record(direct.path, direct)
            finally:
                direct.cleanup()
            project = save_metadata(project, TOOLS, tmp_path)
            b = record(path)
            result = export(project, tmp_path/f"printed{ms}.mkv")
            c = record(result.path)
            print("ms / preview / player / output", ms, a, b, c)
            pulses = [24000 + i*48000 for i in range(4)]
            assert a == b == c == [pulses, [x+ms*48 for x in pulses]]
    finally:
        engine.terminate()
