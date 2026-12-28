"""Opt-in PCM verification with real libmpv. No physical sound device required."""
import cmath
from dataclasses import replace
import os
from pathlib import Path
import struct
import subprocess
from threading import Event
from time import monotonic, sleep

import pytest

from mediacraft.player.channels import Strip, graph, identify, probe
from multich_media import make_movie


def measure(raw, seconds):
    start = int(seconds * 48000) * 4
    data = raw[start:start + 4800 * 4]
    assert len(data) == 19200
    return [round(abs(sum(x[ch] * cmath.exp(2j * cmath.pi * f * i / 48000)
                          for i, x in enumerate(struct.iter_unpack("<hh", data)))) / 2400)
            for ch in (0, 1) for f in (440, 880)]


@pytest.mark.skipif(not os.getenv("MEDIACRAFT_TEST_MPV"), reason="requires libmpv and ffmpeg")
def test_pcm(tmp_path, monkeypatch):
    directory = Path(os.environ["MEDIACRAFT_TEST_MPV"])
    monkeypatch.setenv("PATH", str(directory) + os.pathsep + os.environ["PATH"])
    import mpv
    movie = make_movie(tmp_path)
    output = tmp_path / "test.wav"
    p = mpv.MPV(vo="null", ao="pcm", ao_pcm_file=str(output), audio_format="s16",
                keep_open=True, pause=True, untimed=True)
    try:
        with p.prepare_and_wait_for_event("file-loaded", timeout=10):
            p.command("loadfile", str(movie))
        plan = probe(movie, identify(p.track_list), 0, Event())
        p.command("stop")
        cases = [
            (Strip(True), Strip(True), [2896, 2896, 2896, 2896]),
            (Strip(True, -6, -100, solo=True), Strip(True, pan=100, solo=True), [2052, 0, 0, 2896]),
            (Strip(True), Strip(True, solo=True), [0, 2896, 0, 2896]),
            (Strip(True, mute=True, solo=True), Strip(True, solo=True), [0, 2896, 0, 2896]),
            (Strip(False), Strip(False), [0, 0, 0, 0]),
            (Strip(True, mute=True), Strip(True, mute=True), [0, 0, 0, 0]),
        ]
        for i, (left, right, expected) in enumerate(cases):
            p.lavfi_complex = graph(replace(plan, mixer=(left, right)))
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
            raw = subprocess.check_output(["ffmpeg", "-v", "error", "-i", output,
                                           "-ar", "48000", "-ac", "2", "-f", "s16le", "-"])
            actual = measure(raw, 2.2)
            print(i, actual)
            assert actual == pytest.approx(expected, abs=4)
            if not i:
                for t in (.15, 4.2):
                    assert measure(raw, t) == pytest.approx([2896, 0, 2896, 0], abs=4)
    finally:
        p.terminate()
