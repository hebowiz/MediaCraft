"""Opt-in PCM verification with real libmpv. No physical sound device required."""
import cmath
from dataclasses import replace
import math
import os
from pathlib import Path
import struct
import subprocess
from threading import Event
from time import monotonic, sleep

import pytest

from mediacraft.player.channels import Strip, graph, identify, probe
from multich_media import make_movie


pytestmark = pytest.mark.skipif(not os.getenv("MEDIACRAFT_TEST_MPV"), reason="requires libmpv and ffmpeg")


def window(raw, seconds):
    start = int(seconds * 48000) * 4
    data = raw[start:start + 4800 * 4]
    assert len(data) == 19200
    return list(struct.iter_unpack("<hh", data))


def measure(raw, seconds):
    samples = window(raw, seconds)
    return [round(abs(sum(x[ch] * cmath.exp(2j * cmath.pi * f * i / 48000)
                          for i, x in enumerate(samples))) / 2400)
            for ch in (0, 1) for f in (440, 880)]


@pytest.fixture
def recorder(tmp_path, monkeypatch):
    directory = Path(os.environ["MEDIACRAFT_TEST_MPV"])
    monkeypatch.setenv("PATH", str(directory) + os.pathsep + os.environ["PATH"])
    import mpv
    output = tmp_path / "test.wav"
    p = mpv.MPV(vo="null", ao="pcm", ao_pcm_file=str(output), audio_format="s16",
                keep_open=True, pause=True, untimed=True)

    def prepare(movie):
        with p.prepare_and_wait_for_event("file-loaded", timeout=10):
            p.command("loadfile", str(movie))
        plan = probe(movie, identify(p.track_list), 0, Event())
        p.command("stop")

        def record(*strips):
            p.lavfi_complex = graph(replace(plan, mixer=strips))
            p.command("loadfile", str(movie))
            p.pause = False
            deadline = monotonic() + 12
            while not p.eof_reached:
                assert monotonic() < deadline
                sleep(.02)
            p.command("stop")
            while not p.idle_active:
                assert monotonic() < deadline
                sleep(.02)
            return subprocess.check_output(["ffmpeg", "-v", "error", "-i", output,
                                            "-ar", "48000", "-ac", "2", "-f", "s16le", "-"])

        return record

    try:
        yield prepare
    finally:
        p.terminate()


def test_pcm(tmp_path, recorder):
    record = recorder(make_movie(tmp_path))
    cases = [
        (Strip(True), Strip(True), [2896, 2896, 2896, 2896]),
        (Strip(True, -6, -100, solo=True), Strip(True, pan=100, solo=True), [2052, 0, 0, 5792]),
        (Strip(True), Strip(True, solo=True), [0, 2896, 0, 2896]),
        (Strip(True, mute=True, solo=True), Strip(True, solo=True), [0, 2896, 0, 2896]),
        (Strip(False), Strip(False), [0, 0, 0, 0]),
        (Strip(True, mute=True), Strip(True, mute=True), [0, 0, 0, 0]),
        (Strip(True, pan=50), Strip(False), [2048, 0, 3546, 0]),
        (Strip(True), Strip(True, gain=-6, pan=-50, solo=True), [0, 2177, 0, 726]),
        (Strip(True), Strip(True, pan=75, mute=True), [2896, 0, 2896, 0]),
    ]
    for i, (first, second, expected) in enumerate(cases):
        raw = record(first, second)
        actual = measure(raw, 2.2)
        print(i, actual)
        assert actual == pytest.approx(expected, abs=4)
        if not i:
            for t in (.15, 4.2):
                assert measure(raw, t) == pytest.approx([2896, 0, 2896, 0], abs=4)


def stereo_signals(tmp_path):
    """Half-second segments A–E plus a loud in-phase segment for the limiter."""
    movie = tmp_path / "pan.mkv"
    low = [round(2048 * math.sin(math.tau * 440 * i / 48000)) for i in range(24000)]
    high = [round(2048 * math.sin(math.tau * 880 * i / 48000)) for i in range(24000)]
    silent = [0] * len(low)
    loud = [x * 12 for x in low]
    segments = [(low, low), (low, [-x for x in low]), (low, high),
                (low, silent), (silent, low), (loud, loud)]
    pcm = b"".join(struct.pack("<hh", x, y) for left, right in segments for x, y in zip(left, right))
    subprocess.run(["ffmpeg", "-v", "error", "-f", "s16le", "-ar", "48000", "-ac", "2",
                    "-i", "pipe:0", "-f", "lavfi", "-i", "anullsrc=r=48000:cl=mono:d=3",
                    "-map", "0:a", "-map", "1:a", "-c:a", "flac", movie], input=pcm, check=True)
    return movie


def test_stereo_pan_and_limiter(tmp_path, recorder):
    record = recorder(stereo_signals(tmp_path))
    # Expected L/R amplitudes with only one input active at a time.
    for pan, left, right in [
        (-100, (2048, 0), (2048, 0)),
        (-50, (2048, 0), (1024, 1024)),
        (0, (2048, 0), (0, 2048)),
        (50, (1024, 1024), (0, 2048)),
        (100, (0, 2048), (0, 2048)),
    ]:
        raw = record(Strip(True, pan=pan), Strip(False))
        a, b = left
        c, d = right
        expected = [
            [a + c, 0, b + d, 0], [abs(a - c), 0, abs(b - d), 0],
            [a, c, b, d], [a, 0, b, 0], [c, 0, d, 0],
        ]
        for i, levels in enumerate(expected):
            actual = measure(raw, .2 + i * .5)
            print(pan, "ABCDE"[i], levels, actual)
            assert actual == pytest.approx(levels, abs=3)
        # Opposite input phases must be preserved at center, including the sign.
        if pan == 0:
            assert max(abs(x + y) for x, y in window(raw, .7)) <= 4
        loud = window(raw, 2.7)
        peaks = [max(abs(pair[ch]) for pair in loud) for ch in (0, 1)]
        print(pan, "peak", peaks)
        if pan == 0:
            assert peaks == pytest.approx([24576, 24576], abs=4)
        elif abs(pan) == 100:
            active = int(pan > 0)
            assert peaks[active] == pytest.approx(.95 * 32768, abs=4)
            assert peaks[1 - active] <= 2


def test_pan_after_surround_downmix(tmp_path, recorder):
    movie = tmp_path / "surround.mkv"
    # Center at 440 Hz, right front at 880 Hz. The center must reach both sides.
    source = "aevalsrc=0|0.05*sin(2*PI*880*t)|0.05*sin(2*PI*440*t)|0|0|0:c=5.1:s=48000:d=1"
    subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", source, "-f", "lavfi",
                    "-i", "anullsrc=r=48000:cl=mono:d=1", "-map", "0:a", "-map", "1:a",
                    "-c:a", "flac", movie], check=True)
    record = recorder(movie)
    center = measure(record(Strip(True), Strip(False)), .4)
    left = measure(record(Strip(True, pan=-100), Strip(False)), .4)
    print("5.1", center, left)
    assert min(center[0], center[2], center[3]) > 100
    assert left == pytest.approx([center[0] + center[2], center[1] + center[3], 0, 0], abs=4)
