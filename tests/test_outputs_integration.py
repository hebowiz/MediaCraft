"""Opt-in Windows tests for independent outputs. Each invocation uses one main libmpv."""
import os
from pathlib import Path
from time import perf_counter

import pytest
from PySide6.QtCore import QSettings, QTimer
from PySide6.QtWidgets import QMessageBox

from mediacraft.chapters import service
from mediacraft.outputs.coordinator import PlaybackCoordinator, Route
from mediacraft.player import attachments
from mediacraft.ui.main_window import MainWindow
from output_media import high_resolution, sample

pytestmark = pytest.mark.skipif(not os.getenv("MEDIACRAFT_TEST_OUTPUTS"), reason="independent output probe")
TOOLS = str(Path(__file__).resolve().parents[1] / "vendor" / "mkvtoolnix")


@pytest.fixture
def main_player(qtbot, tmp_path, monkeypatch):
    warnings = []
    monkeypatch.setattr(QMessageBox, "warning", lambda *args: warnings.append(args[2]))
    monkeypatch.setattr(QMessageBox, "question", lambda *args: QMessageBox.StandardButton.Yes)
    monkeypatch.setattr("mediacraft.app.settings.QSettings",
                        lambda: QSettings(str(tmp_path / "player.ini"), QSettings.Format.IniFormat))
    for module in (attachments, service):
        monkeypatch.setattr(module, "prepare", lambda *args, fn=module.prepare:
                            fn(*args[:-1], tmp_path / "recovery"))
    w = MainWindow()
    w._settings.set_mkvtoolnix_directory(TOOLS)
    w.show()
    qtbot.waitUntil(lambda: w._player_initialized)
    w._controller.set_mute(True)
    yield w
    w.chapters.model.items = w.chapters.model.saved
    w.close()
    qtbot.waitUntil(lambda: (not w.outputs or not w.outputs.workers) and not w.isVisible(), timeout=10000)
    assert not warnings, warnings


@pytest.fixture
def window(main_player):
    main_player.outputs = PlaybackCoordinator(main_player)
    return main_player


def load(qtbot, w, path):
    w._load_file(str(path), autoplay=False)
    qtbot.waitUntil(lambda: w.channels.available() and w.channels.plan is not None, timeout=15000)
    pkg = w.channels.package
    return tuple([pkg.numbers[t.number] for t in w.channels.plan.choices(kind)]
                 for kind in ("video", "audio"))


def wait(qtbot, workers, pred, timeout=20000):
    def check():
        if any(w.failure for w in workers):
            raise RuntimeError([(w.worker_id, w.failure) for w in workers])
        return all(bool(w.snapshot) and pred(w.snapshot) for w in workers)
    try:
        qtbot.waitUntil(check, timeout=timeout)
    except Exception:
        print([(w.worker_id, w.snapshot, w.pending, w.failure) for w in workers])
        raise


def test_control(window, qtbot, tmp_path):
    w = window
    player = w._controller
    video, audio = load(qtbot, w, sample(tmp_path, multi=True))
    outputs = w.outputs
    assert not outputs.workers
    workers = [outputs.add("v1", Route("video", video[1])),
               outputs.add("v2", Route("video", video[2])),
               outputs.add("a1", Route("audio", audio[0], "null")),
               outputs.add("a2", Route("audio", audio[2], "null"))]
    for worker in workers:
        worker.changed.connect(lambda op, x=worker: print(x.worker_id, op, round(x.elapsed_ms, 1),
                               x.snapshot.get("position"), x.snapshot.get("bounds")) if op != "get_state" else None)
    wait(qtbot, workers, lambda s: s["ready"])
    wait(qtbot, workers[::2], lambda s: s["playbackState"] == "paused")
    wait(qtbot, workers[1::2], lambda s: s["playbackState"] == "outside")
    assert abs(w.channels.plan.offset-.4) < .001
    player.seek_absolute(2.)
    wait(qtbot, workers, lambda s: abs((s["position"] or 0)-2) < .11)
    import ctypes
    for worker, index in zip(workers[:2], [2, 0]):
        user = ctypes.windll.user32
        qtbot.waitUntil(lambda: bool(worker.window_state))
        handle = worker.window_state["window_id"]
        assert handle and user.IsWindowVisible(ctypes.c_void_p(handle))
        # get_state is dropped while another command is pending. Capture
        # this reply synchronously before the next poll replaces the snapshot.
        qtbot.waitUntil(lambda: not worker.pending and not worker.queue, timeout=20000)
        request = worker.serial + 1
        replies = []

        def capture(op):
            if op == "get_state" and worker.snapshot["requestId"] == request:
                replies.append(worker.snapshot)

        worker.changed.connect(capture)
        try:
            worker.submit("get_state", probeFrame=True)
            assert worker.serial == request
            wait(qtbot, [worker], lambda _: bool(replies))
        finally:
            worker.changed.disconnect(capture)
        pixel = replies[0]["bgr"]
        print("center BGR", pixel)
        assert pixel[index] > 220 and sum(pixel)-pixel[index] < 30
    player.toggle_play_pause()
    wait(qtbot, workers, lambda s: s["playbackState"] == "playing" and s["position"] > 2.2)
    player.set_speed(1.25)
    wait(qtbot, workers, lambda s: s["speed"] == 1.25)
    player.toggle_play_pause()
    wait(qtbot, workers, lambda s: s["playbackState"] == "paused")
    player.seek_relative(2.)
    wait(qtbot, workers, lambda s: s["position"] > 4.)
    player.stop()
    wait(qtbot, workers[1::2], lambda s: s["playbackState"] == "outside")
    w.close()
    qtbot.waitUntil(lambda: not outputs.workers, timeout=10000)
    assert all(x.closed and not x.failure for x in workers)


def test_lifetime(window, qtbot, tmp_path):
    import psutil
    from statistics import mean
    video, audio = load(qtbot, window, sample(tmp_path))
    coordinator = window.outputs
    proc = psutil.Process()
    times, loads, rss, failures, remaining = [], [], [], [], []
    count = int(os.getenv("OUTPUT_CYCLES", "3"))
    for i in range(count):
        start = perf_counter()
        child = coordinator.add(i, Route("video", video[1]) if i % 2 else Route("audio", audio[1], "null"))
        child.changed.connect(lambda op: (times.append(1000*(perf_counter()-start)) if op == "initialize"
                              else loads.append(child.elapsed_ms) if op == "load" else None))
        qtbot.waitUntil(lambda: bool(child.failure or child.snapshot.get("position") is not None), timeout=20000)
        pid = child.processId() if not child.failure else 0
        child.shutdown()
        qtbot.waitUntil(lambda: not coordinator.workers, timeout=6000)
        if child.failure or not child.closed:
            failures.append((i, child.failure, child.abnormal))
        if pid and psutil.pid_exists(pid):
            remaining.append(i)
        rss.append(round(proc.memory_info().rss/2**20, 2))
        if i%10 == 9:
            print("cycles", i+1, "rss", rss[-1], "failures", failures, flush=True)
    print("rss MiB first, last, max", rss[0], rss[-1], max(rss), "remaining", remaining)
    print("init/load ms mean, max", [(mean(v), max(v)) for v in (times, loads)])
    assert not failures and not remaining and len(times) == len(loads) == count


@pytest.mark.skipif(not os.getenv("OUTPUT_WASAPI"), reason="requires explicit endpoint names")
def test_routing(window, qtbot, tmp_path):
    import cmath
    import math
    from array import array
    from contextlib import ExitStack
    import pyaudiowpatch as pa

    names = os.environ["OUTPUT_WASAPI"].split("|")
    assert len(names) == len(set(names)) == 2
    video, audio = load(qtbot, window, sample(tmp_path))
    w = window.outputs
    # Discover endpoint IDs before assigning any track.
    workers = [w.add(i, Route("audio", "", mute=False)) for i in range(2)]
    wait(qtbot, workers, lambda s: bool(s.get("devices")))
    with ExitStack() as cleanup:
        api = pa.PyAudio()
        cleanup.callback(api.terminate)
        streams = []
        for i, (worker, name) in enumerate(zip(workers, names)):
            device, = [k for k, v in worker.devices.items() if v == name]
            desc, = [d for d in api.get_loopback_device_info_generator()
                     if d["name"] == name + " [Loopback]"]
            samples = array("f")
            def collect(data, size, info, status, buf=samples, channels=desc["maxInputChannels"]):
                buf.extend(array("f", data)[::channels])
                return None, pa.paContinue
            rate = int(desc["defaultSampleRate"])
            stream = api.open(format=pa.paFloat32, channels=desc["maxInputChannels"],
                              input=True, rate=rate, input_device_index=desc["index"],
                              stream_callback=collect)
            cleanup.callback(stream.close)
            streams.append((samples, rate))
            worker.route = Route("audio", audio[i], device, mute=False)
        wait(qtbot, workers, lambda s: s["position"] is not None and s["ao"] == "wasapi")

        def measure(mix):
            for samples, _ in streams:
                del samples[:]
            window._controller.toggle_play_pause()
            wait(qtbot, workers, lambda s: s["playbackState"] == "playing" and not s["mute"])
            qtbot.wait(1300)
            window._controller.toggle_play_pause()
            for i, (buf, rate) in enumerate(streams):
                chunk = buf[-rate//2:]
                assert len(chunk) == rate//2
                levels = [round(abs(sum(x*cmath.exp(2j*math.pi*f*n/rate)
                          for n, x in enumerate(chunk))) * 2/len(chunk), 7) for f in (440, 880)]
                print("WASAPI", names[i], "mix", mix, "440/880 Hz", levels)
                assert levels[i] > .00001
                if mix and not i:
                    assert levels[1] > .00001
                else:
                    assert levels[i] > 10 * levels[1-i]
            wait(qtbot, workers, lambda s: s["playbackState"] == "paused")

        measure(False)
        workers[0].route.mix = tuple(audio)
        qtbot.waitUntil(lambda: workers[0].mix == tuple(audio) and not workers[0].pending)
        wait(qtbot, workers, lambda s: s["playbackState"] == "paused")
        measure(True)


@pytest.mark.skipif(not os.getenv("OUTPUT_SECONDS"), reason="long performance run")
def test_profile(window, qtbot, tmp_path):
    import psutil
    import json

    seconds = int(os.environ["OUTPUT_SECONDS"])
    size = os.getenv("OUTPUT_SIZE")
    movie = (high_resolution(tmp_path, size, seconds) if size else
             sample(tmp_path, multi=True, duration=max(900, seconds+120)))
    video, audio = load(qtbot, window, movie)
    qtbot.waitUntil(window.chapter_readers_idle, timeout=30000)
    player = window._controller
    coordinator = window.outputs
    ticks = []
    heartbeat = QTimer(window, interval=16)
    heartbeat.timeout.connect(lambda: ticks.append(perf_counter()))
    heartbeat.start()
    routes = [Route("video", video[1]), Route("video", video[2]),
              Route("audio", audio[0], "null", mute=False), Route("audio", audio[2], "null", mute=False)]

    def measure(label, indices, length):
        player.set_speed(1)
        player.seek_absolute(2)
        qtbot.waitUntil(lambda: player.backend.settled_position() == 2)
        row = dict(case=label, size=size)
        data = {}
        def note(key, child, op):
            if op in ("initialize", "load", "seek", "play"):
                data.setdefault(key, {}).setdefault(op, []).append(round(child.elapsed_ms, 2))

        start = perf_counter()
        children = []
        for i in indices:
            child = coordinator.add(i, routes[i])
            child.changed.connect(lambda op, k=i, x=child: note(k, x, op))
            children.append(child)

        def ready():
            wait(qtbot, children, lambda s: s["playbackState"] == "paused"
                 and abs((s["position"] or 0)-2) < .11)
        ready()
        row["setup_ms"] = round((perf_counter()-start)*1000, 2)
        processes = [psutil.Process()] + [psutil.Process(w.processId()) for w in children]
        def delta(stage):
            # Sample each response once, relative to the main clock at reception.
            diff = {}
            def collect(w, op):
                if op == "get_state":
                    diff[w.worker_id] = round((w.snapshot["position"]-player.backend.position())*1000, 2)
            callbacks = []
            for w in children:
                callback = lambda op, x=w: collect(x, op)
                callbacks.append(callback)
                w.changed.connect(callback)
                w.submit("get_state")
            qtbot.waitUntil(lambda: len(diff) == len(children), timeout=3000)
            for w, callback in zip(children, callbacks):
                w.changed.disconnect(callback)
            row[stage] = diff
        start = perf_counter()
        player.toggle_play_pause()
        qtbot.waitUntil(lambda: player.backend.position() > 2.04)
        wait(qtbot, children, lambda s: s["playbackState"] == "playing" and s["position"] > 2.04)
        row["start_ms"] = round((perf_counter()-start)*1000, 2)
        delta("start")
        if os.getenv("OUTPUT_GPU"):
            # Read counters outside the GUI process. Only numeric owned PIDs
            # enter this fixed query. Report each hardware engine separately.
            import subprocess
            ids = "|".join(str(p.pid) for p in processes)
            query = r"""
            $ErrorActionPreference = 'Stop'
            $paths = (Get-Counter -ListSet 'GPU Engine').PathsWithInstances |
              Where-Object { $_ -match 'pid_(PIDS)_.*\\Utilization Percentage$' }
            if (-not $paths) { throw 'No owned GPU counters' }
            Get-Counter -Counter $paths -MaxSamples 3 |
              ForEach-Object {
                $_.CounterSamples | ForEach-Object {
                  if ($_.InstanceName -match '^pid_(PIDS)_(.*_engtype_.*)$' -and $_.CookedValue -gt 0) {
                    [PSCustomObject]@{Engine=$Matches[2]; Load=$_.CookedValue}
                  }
                }
              } | Group-Object Engine | ForEach-Object {
                $load = ($_.Group | Measure-Object Load -Sum).Sum / 3
                [PSCustomObject]@{Engine=$_.Name; Average=[Math]::Round($load, 3)} |
                  ConvertTo-Json -Compress
              }
            """.replace("PIDS", ids)
            with subprocess.Popen(["powershell.exe", "-NoProfile", "-Command", query],
                                  stdout=subprocess.PIPE, creationflags=subprocess.CREATE_NO_WINDOW) as counters:
                qtbot.waitUntil(lambda: counters.poll() is not None, timeout=25000)
                assert counters.returncode == 0
                row["gpu"] = [json.loads(line) for line in counters.stdout]
                assert row["gpu"]
        ticks.clear()
        for proc in processes:
            proc.cpu_percent()
        qtbot.wait(length*1000)
        row["seconds"] = length
        row["cpu_pct_1core"] = [p.cpu_percent() for p in processes]
        row["rss_mib"] = [round(p.memory_info().rss/2**20, 1) for p in processes]
        row["max_tick_ms"] = round(1000*max(b-a for a,b in zip(ticks,ticks[1:])), 2)
        delta("end")
        player.set_speed(1.25)
        wait(qtbot, children, lambda s: s["speed"] == 1.25)
        qtbot.wait(900)
        delta("speed")
        player.toggle_play_pause()
        wait(qtbot, children, lambda s: s["playbackState"] == "paused")
        qtbot.wait(250)
        delta("pause")
        start = perf_counter()
        player.seek_absolute(2)
        qtbot.waitUntil(lambda: player.backend.settled_position() == 2)
        wait(qtbot, children, lambda s: abs((s["position"] or 0)-2) < .11)
        row["seek_ms"] = round((perf_counter()-start)*1000, 2)
        delta("seek")
        row["ipc_ms"] = data
        print("PROFILE", json.dumps(row), flush=True)
        for child in children:
            child.shutdown()
        qtbot.waitUntil(lambda: not coordinator.workers, timeout=6000)
        assert not any(x.failure for x in children)
    # Warm up the same main decoder, probes and caches before comparing CPU.
    if "0" in os.getenv("OUTPUT_CASES", "0ABCDE"):
        measure("warmup", [], 5)
    for label, indices in zip("0ABCDE", ([], [0], [0, 1], [2], [2, 3], [0, 1, 2, 3])):
        if label in os.getenv("OUTPUT_CASES", "0ABCDE"):
            measure(label, indices, seconds if label == ("B" if size else "E") else 4)


def test_save_and_navigation(window, qtbot, tmp_path):
    w = window
    path = sample(tmp_path)
    video, audio = load(qtbot, w, path)
    qtbot.waitUntil(lambda: w.chapters.snapshot is not None)
    players = [w.outputs.add("v", Route("video", video[1])),
               w.outputs.add("a", Route("audio", audio[1], "null"))]
    ctrl = w._controller
    ctrl.seek_absolute(2)
    def restored():
        wait(qtbot, players, lambda s: abs((s["position"] or 0)-2) < .001)
        assert [p.snapshot["trackUid"] for p in players] == [video[1], audio[1]]
        assert abs(ctrl.backend.position()-2) < .001
    restored()
    with pytest.raises(OSError):
        service.exclusive(path)
    w.chapters.add()
    assert w.chapters.model.dirty
    for save in (w.chapters.save, w.channels.save):
        generation = players[0].generation
        save()
        assert w.chapters.session
        qtbot.waitUntil(lambda: w.chapters.session is None, timeout=35000)
        assert not w.chapters.model.dirty
        assert all(p.generation > generation for p in players)
        restored()
    assert attachments.inspect(path).raw
    assert len(ctrl.backend.chapters()) == 2
    ctrl.seek_absolute(4)
    wait(qtbot, players, lambda s: abs((s["position"] or 0)-4) < .001)
    assert w.chapters.jump(1) == 2.
    restored()
    w._frame_controller.set_inspection_mode(True)
    w._request_frame_step(1)
    qtbot.waitUntil(lambda: ctrl.backend.settled_position() == 2.04)
    wait(qtbot, players, lambda s: abs((s["position"] or 0)-2.04) < .034)
    print("frame at 25 fps -> 30 fps & audio", [x.snapshot["position"] for x in players])
    w._frame_controller.set_inspection_mode(False)
    ctrl.set_ab_loop(2., 3.)
    ctrl.toggle_play_pause()
    wait(qtbot, players, lambda s: s["playbackState"] == "playing" and s["position"] > 2.55)
    wait(qtbot, players, lambda s: s["playbackState"] == "playing" and s["position"] < 2.45)
    ctrl.set_ab_loop(None, None)
    ctrl.seek_absolute(10.6)
    wait(qtbot, players, lambda s: s["playbackState"] == "outside")
    assert not ctrl.backend.has_ended()
    ctrl.toggle_play_pause()
    # No worker track may silently carry over to another MKV.
    other = sample(tmp_path, multi=True)
    load(qtbot, w, other)
    qtbot.waitUntil(w.outputs.released)
    service.exclusive(path)
    for item in [path, other, path]:
        load(qtbot, w, item)
    assert not w.outputs.workers
    players = [w.outputs.add("v", Route("video", video[1])),
               w.outputs.add("a", Route("audio", audio[1], "null"))]
    ctrl.seek_absolute(2)
    restored()
    service.exclusive(other)


def test_faults(window, qtbot, tmp_path):
    import psutil
    video, audio = load(qtbot, window, sample(tmp_path, duration=35))
    player = window._controller
    player.toggle_play_pause()
    o = window.outputs
    survivor = o.add("survivor", Route("audio", audio[0], "null"))
    wait(qtbot, [survivor], lambda s: s["playbackState"] == "playing")
    for fault in ("init", "missing", "pipe", "crash", "load-timeout", "hung"):
        before = player.backend.position()
        child = o.add(fault, Route("invalid" if fault == "init" else "audio", audio[1],
                                  "wasapi/{0000}" if fault == "missing" else "null"))
        if fault == "load-timeout":
            # Expire the same watchdog in flight, without an artificial decoder stall.
            child.changed.connect(lambda op: QTimer.singleShot(0, child.expired)
                                  if op == "set_mute" else None)
        elif fault not in ("init", "missing"):
            wait(qtbot, [child], lambda s: s["playbackState"] == "playing")
            if fault == "pipe":
                child.closeWriteChannel()
            elif fault == "crash":
                child.kill()
            else:
                proc = psutil.Process(child.processId())
                proc.suspend()
                try:
                    child.shutdown()
                    qtbot.waitUntil(lambda: fault not in o.workers, timeout=6000)
                finally:
                    if proc.is_running():
                        proc.resume()
        qtbot.waitUntil(lambda: fault not in o.workers, timeout=7000)
        print(fault, child.failure, child.abnormal)
        assert child.failure, fault
        if fault == "load-timeout":
            assert child.failure == "Timeout: load"
        if fault == "hung":
            assert not proc.is_running() and child.failure == "Close timeout"
        assert player.backend.position() > before and not survivor.failure
    survivor.shutdown()
    qtbot.waitUntil(lambda: not o.workers)
    assert survivor.closed and not survivor.failure


def test_remux(window, qtbot, tmp_path):
    import subprocess
    src = sample(tmp_path)
    dest = tmp_path / "reordered.mkv"
    subprocess.run([Path(TOOLS) / "mkvmerge.exe", "-q", "-o", dest,
                    "--track-order", "0:1,0:0,0:3,0:2", src], check=True)
    v, a = load(qtbot, window, src)
    workers = [window.outputs.add("v", Route("video", v[1])),
               window.outputs.add("a", Route("audio", a[1], "null"))]
    wait(qtbot, workers, lambda s: s["position"] is not None)
    for path in (dest, src, dest):
        videos, sounds = load(qtbot, window, path)
        assert videos == (v if path == src else v[::-1])
        assert sounds == (a if path == src else a[::-1])
        qtbot.waitUntil(lambda: not window.outputs.workers)
        assert all(child.closed and not child.failure for child in workers)
        workers = [window.outputs.add("v", Route("video", v[1])),
                   window.outputs.add("a", Route("audio", a[1], "null"))]
        wait(qtbot, workers, lambda s: s["position"] is not None)
        assert [x.snapshot["trackUid"] for x in workers] == [v[1], a[1]]
        assert all(x.source[0] == path for x in workers)
    workers[0].route.uid = v[0]
    workers[1].route.uid = a[0]
    wait(qtbot, workers, lambda s: s["trackUid"] in (v[0], a[0]) and s["position"] is not None)
    service.exclusive(src)


def open_video_windows(qtbot, w, *uids):
    ctrl = w.channels
    assert ctrl.output_action.isEnabled()
    assert ctrl.output_action in w._video_menu.actions()
    assert any(ctrl.output_action in a.menu().actions() for a in w.menuBar().actions()
               if a.menu() and "再生" in a.text())
    ctrl.output_action.trigger()
    dialog = ctrl.dialog
    assert dialog.tabs.currentIndex() == 1
    for key in uids:
        dialog.output_boxes[key].click()
    workers = [w.outputs.workers[key] for key in uids]
    wait(qtbot, workers, lambda s: s["ready"])
    qtbot.waitUntil(lambda: all(x.window_state for x in workers))
    dialog.hide()
    return workers


def test_video_lifecycle(main_player, qtbot, tmp_path, monkeypatch):
    import ctypes
    import psutil
    from unittest.mock import Mock
    w = main_player
    assert not w.outputs and not w.channels.output_action.isEnabled()
    path = sample(tmp_path)
    video, _ = load(qtbot, w, path)
    ctrl, player = w.channels, w._controller
    assert w.outputs is None
    a, b = open_video_windows(qtbot, w, *video)
    dialog = ctrl.dialog
    assert a.window_state["geometry"] != b.window_state["geometry"]
    qtbot.waitUntil(lambda: w.chapters.snapshot is not None)
    player.seek_absolute(2)
    wait(qtbot, [a, b], lambda s: abs((s["position"] or 0)-2) < .001)
    assert a.snapshot["ao"] is None and b.snapshot["ao"] is None
    w.chapters.add()
    assert w.chapters.model.dirty
    with monkeypatch.context() as m:
        m.setattr(QMessageBox, "question", lambda *args: QMessageBox.StandardButton.Cancel)
        assert not w.close()
        w._load_file(str(sample(tmp_path, multi=True)))
        assert player.current_file == path and not a.closing and not b.closing
    w.chapters.discard()
    with monkeypatch.context() as m:
        m.setattr(w, "composer", Mock(request_close=lambda: False))
        assert not w.close()
        assert not a.closing and not b.closing
    # WM_CLOSE is delivered to our own top-level window, as with its title bar.
    hwnd = ctypes.c_void_p(a.window_state["window_id"])
    assert ctypes.windll.user32.PostMessageW(hwnd, 0x10, 0, 0)
    qtbot.waitUntil(lambda: video[0] not in w.outputs.workers)
    assert a.user_closed and a.closed and not a.failure
    assert not dialog.output_boxes[video[0]].isChecked() and not b.closing
    a, = open_video_windows(qtbot, w, video[0])
    player.toggle_play_pause()
    wait(qtbot, [a, b], lambda s: s["playbackState"] == "playing")
    pos = player.backend.position()
    a.kill()
    qtbot.waitUntil(lambda: video[0] in ctrl.output_errors)
    assert dialog.output_messages[video[0]].text() and not dialog.output_boxes[video[0]].isChecked()
    qtbot.waitUntil(lambda: player.backend.position() > pos + .2)
    assert not b.closing and len(w.outputs.workers) == 1
    a, = open_video_windows(qtbot, w, video[0])
    assert not ctrl.output_errors
    dialog.output_boxes[video[0]].click()
    qtbot.waitUntil(lambda: len(w.outputs.workers) == 1)
    dialog.close_outputs.click()
    qtbot.waitUntil(lambda: not w.outputs.workers)
    assert not w.outputs.timer.isActive()
    workers = open_video_windows(qtbot, w, *video)
    pids = [x.processId() for x in workers]
    w.close()
    qtbot.waitUntil(lambda: not w.isVisible() and not w.outputs.workers)
    assert all(x.closed and not x.failure for x in workers)
    assert not any(psutil.pid_exists(pid) for pid in pids)


def test_video_timeline(main_player, qtbot, tmp_path):
    w = main_player
    player, ctrl = w._controller, w.channels
    video, _ = load(qtbot, w, sample(tmp_path, multi=True, duration=18))
    a, b = open_video_windows(qtbot, w, video[1], video[2])
    wait(qtbot, [a], lambda s: s["playbackState"] == "paused")
    assert b.snapshot["playbackState"] == "outside"
    player.seek_absolute(2)
    wait(qtbot, [a, b], lambda s: abs((s["position"] or 0)-2) < .001)
    dialog = ctrl.dialog
    dialog.sub.setCurrentIndex(1)
    dialog.pip.click()
    qtbot.waitUntil(lambda: ctrl.available() and bool(ctrl.plan.inset), timeout=10000)
    assert ctrl.package.numbers[ctrl.plan.inset.track.number] == a.route.uid
    dialog.reference.setCurrentIndex(1)
    qtbot.waitUntil(lambda: ctrl.available() and ctrl.plan.reference == dialog.videos[1], timeout=10000)
    wait(qtbot, [a, b], lambda s: s["referenceNs"] == 0 and s["position"] is not None)
    assert abs(a.snapshot["position"]-player.backend.position()) < .04
    for t in [1, 5, 6, 2.4]:
        player.seek_absolute(t)
    qtbot.waitUntil(lambda: player.backend.settled_position() == pytest.approx(2.4, abs=.001))
    wait(qtbot, [a, b], lambda s: abs((s["position"] or 0)-2.4) < .001)
    w._frame_controller.set_inspection_mode(True)
    for step in [1, -1]:
        previous = player.backend.position()
        w._request_frame_step(step)
        qtbot.waitUntil(lambda: (player.backend.settled_position() is not None
                                and (player.backend.position()-previous)*step > 0))
        pos = player.backend.position()
        wait(qtbot, [a], lambda s: abs(s["position"]-pos) < .001)
        wait(qtbot, [b], lambda s: abs(s["position"]-pos) < .101)
    w._frame_controller.set_inspection_mode(False)
    player.set_ab_loop(2.4, 2.6)
    start = player.backend.seek_count
    records = []
    a.changed.connect(lambda op: records.append(a.snapshot["position"]) if op == "seek" else None)
    player.toggle_play_pause()
    qtbot.waitUntil(lambda: player.backend.seek_count-start >= 8, timeout=7000)
    print("short loop seeks", player.backend.seek_count-start, records)
    assert len(records) >= 6 and all(2.35 <= value <= 2.65 for value in records)
    assert not a.failure and not b.failure
    player.set_ab_loop(None, None)
    wait(qtbot, [a, b], lambda s: s["playbackState"] == "playing" and s["position"] > 3)


def test_video_desktop(main_player, qtbot, tmp_path):
    import ctypes as ct
    from ctypes import wintypes as wt
    from PySide6.QtGui import QGuiApplication

    w = main_player
    player = w._controller
    video, _ = load(qtbot, w, sample(tmp_path, multi=True))
    child, = open_video_windows(qtbot, w, video[2])
    hwnd = child.window_state["window_id"]
    user = ct.WinDLL("user32")
    handle = wt.HWND(hwnd)
    title = ct.create_unicode_buffer(256)
    user.GetWindowTextW(handle, title, 256)
    assert title.value == "MediaCraft — Video CH 3 — 同名"
    assert user.IsWindowVisible(handle)
    monitors = QGuiApplication.screens()
    print("screens", [(s.name(), s.geometry().getRect(), s.devicePixelRatio()) for s in monitors])
    screen = monitors[1] if len(monitors) > 1 else monitors[0]
    area = screen.availableGeometry()
    scale = screen.devicePixelRatio()
    assert user.SetWindowPos(handle, None, area.x()+120, area.y()+100,
                             round(640*scale), round(480*scale), 0x0040)
    qtbot.waitUntil(lambda: child.window_state["geometry"][2] > 500)

    def center():
        rect = wt.RECT()
        user.GetClientRect(handle, ct.byref(rect))
        # Request only the worker's own client area, even if another window
        # covers the same screen location. Include DWM-composed child content.
        gdi = ct.windll.gdi32
        gdi.CreateCompatibleDC.restype = wt.HDC
        gdi.CreateCompatibleBitmap.restype = wt.HBITMAP
        gdi.SelectObject.restype = wt.HANDLE
        user.GetDC.restype = wt.HDC
        dc = wt.HDC(user.GetDC(handle))
        mem = wt.HDC(gdi.CreateCompatibleDC(dc))
        bmp = wt.HBITMAP(gdi.CreateCompatibleBitmap(dc, rect.right, rect.bottom))
        old = wt.HANDLE(gdi.SelectObject(mem, bmp))
        try:
            assert user.PrintWindow(handle, mem, 3)
            rgb = gdi.GetPixel(mem, rect.right//2, rect.bottom//2)
            return tuple((rgb >> n) & 255 for n in (0, 8, 16))
        finally:
            gdi.SelectObject(mem, old)
            gdi.DeleteObject(bmp)
            gdi.DeleteDC(mem)
            user.ReleaseDC(handle, dc)

    def black():
        return max(center()) < 12

    def blue():
        return center()[2] > 220 and center()[0] < 32

    def key(window, code):
        for msg in (0x100, 0x101):
            assert user.PostMessageW(window, msg, code, 1)

    def double_click():
        user.GetWindow.restype = wt.HWND
        surface = wt.HWND(user.GetWindow(handle, 5))
        for _ in range(2):
            assert user.PostMessageW(surface, 0x201, 1, 0x00640064)
            assert user.PostMessageW(surface, 0x202, 0, 0x00640064)
            qtbot.wait(50)
    print("initial", center(), child.window_state, "visible", user.IsWindowVisible(handle))
    qtbot.waitUntil(black)
    player.seek_absolute(2)
    wait(qtbot, [child], lambda s: s["position"] == 2)
    qtbot.waitUntil(blue)
    print("video", center(), child.window_state)
    double_click()
    qtbot.waitUntil(lambda: child.window_state["fullscreen"])
    assert not w.isFullScreen()
    rect = wt.RECT()
    user.GetWindowRect(handle, ct.byref(rect))
    assert rect.left == screen.geometry().left()
    assert abs(rect.right - rect.left - screen.geometry().width()*scale) <= 1
    player.seek_absolute(11.)
    qtbot.waitUntil(black)
    assert child.window_state["fullscreen"] and user.IsWindowVisible(handle)
    player.seek_absolute(2)
    qtbot.waitUntil(blue)
    key(handle, 0x1b)
    qtbot.waitUntil(lambda: not child.window_state["fullscreen"])
    w.toggle_fullscreen()
    qtbot.waitUntil(w.isFullScreen)
    assert not child.window_state["fullscreen"]
    w.toggle_fullscreen()
    assert player.backend.is_paused()
    # Find the Qt popup belonging to this worker, never another application's menu.
    def popup():
        found = []
        @ct.WINFUNCTYPE(wt.BOOL, wt.HWND, wt.LPARAM)
        def visit(h, _):
            if h != hwnd and user.IsWindowVisible(wt.HWND(h)):
                name = ct.create_unicode_buffer(256)
                user.GetClassNameW(wt.HWND(h), name, 256)
                if "Popup" in name.value or "Menu" in name.value:
                    found.append(wt.HWND(h))
            return True
        user.EnumThreadWindows(user.GetWindowThreadProcessId(handle, None), visit, 0)
        return found

    surface = wt.HWND(user.GetWindow(handle, 5))
    assert user.PostMessageW(surface, 0x204, 2, 0x00780078)
    assert user.PostMessageW(surface, 0x205, 0, 0x00780078)
    qtbot.waitUntil(lambda: bool(popup()))
    menu = popup()[0]
    user.GetClientRect(menu, ct.byref(rect))
    item = (rect.right//2) | ((rect.bottom//2) << 16)
    for event in (0x200, 0x201, 0x202):
        assert user.PostMessageW(menu, event, int(event == 0x201), item)
    qtbot.waitUntil(lambda: child.window_state["topmost"])
    assert user.GetWindowLongW(handle, -20) & 8
    qtbot.waitUntil(blue)
    double_click()
    qtbot.waitUntil(lambda: child.window_state["fullscreen"])
    state = dict(child.window_state)
    pid = child.processId()
    player.set_speed(1.25)
    w.channels.save()
    assert w.chapters.session
    qtbot.waitUntil(lambda: w.chapters.session is None, timeout=35000)
    wait(qtbot, [child], lambda s: s["speed"] == 1.25 and s["playbackState"] == "paused"
         and abs(s["position"]-2) < .001)
    qtbot.waitUntil(blue)
    assert child.window_state == state and child.processId() == pid
    print("restored", state)


def test_video_save(main_player, qtbot, tmp_path, monkeypatch):
    import sys
    from dataclasses import replace
    from mediacraft.player.channels import Strip

    # Same interpreter pair as MediaCraft.bat.
    for attr in ("executable", "_base_executable"):
        path = Path(getattr(sys, attr)).with_name("pythonw.exe")
        assert path.is_file()
        monkeypatch.setattr(sys, attr, str(path))

    w = main_player
    video, _ = load(qtbot, w, sample(tmp_path, duration=40))
    player = w._controller
    qtbot.waitUntil(lambda: w.chapters.snapshot is not None)
    a, b = open_video_windows(qtbot, w, *video)
    pids = [x.processId() for x in (a, b)]
    states = [x.window_state for x in (a, b)]
    player.seek_absolute(2)
    wait(qtbot, [a, b], lambda s: abs((s["position"] or 0)-2) < .001)
    w.chapters.add()
    player.set_speed(1.25)
    player.toggle_play_pause()
    wait(qtbot, [a, b], lambda s: s["playbackState"] == "playing" and s["position"] > 2.3)
    w.chapters.save()
    assert w.chapters.session
    qtbot.waitUntil(lambda: not w.chapters.session, timeout=35000)
    assert not w.chapters.model.dirty
    wait(qtbot, [a, b], lambda s: s["playbackState"] == "playing" and s["speed"] == 1.25)
    assert not player.backend.is_paused()
    assert [x.processId() for x in (a,b)] == pids
    assert [x.window_state for x in (a,b)] == states
    player.toggle_play_pause()
    plan = replace(w.channels.plan, mixer=(Strip(True), Strip(True, -6)))
    w.channels.change(plan)
    qtbot.waitUntil(lambda: w.channels.plan == plan and w.channels.available())
    w.channels.save()
    assert w.chapters.session
    qtbot.waitUntil(lambda: not w.chapters.session, timeout=35000)
    wait(qtbot, [a, b], lambda s: s["playbackState"] == "paused" and s["speed"] == 1.25)
    assert w.channels.package.restore(plan) == plan
    assert [x.processId() for x in (a,b)] == pids
    assert [x.window_state for x in (a,b)] == states
    assert all(abs(player.backend.position()-x.snapshot["position"]) < .04 for x in (a, b))

def test_shifted_reference_chapter_save(main_player, qtbot, tmp_path):
    from mediacraft.chapters import xml_format
    from mediacraft.chapters.model import MS
    w = main_player
    video, _ = load(qtbot, w, sample(tmp_path, multi=True))
    qtbot.waitUntil(lambda: w.chapters.snapshot is not None)
    assert w.chapters.snapshot.timeline.reference_ns == 400 * MS
    workers = open_video_windows(qtbot, w, video[1], video[2])
    pids = [x.processId() for x in workers]
    w._controller.seek_absolute(2)
    wait(qtbot, workers, lambda s: abs((s["position"] or 0)-2) < .001)
    w.chapters.add()
    w.chapters.save()
    assert w.chapters.session
    qtbot.waitUntil(lambda: not w.chapters.session, timeout=35000)
    assert not w.chapters.model.dirty
    physical = xml_format.parse(w.chapters.snapshot.xml)
    assert [c.start_ns for c in physical] == [400*MS, 2400*MS]
    wait(qtbot, workers, lambda s: s["playbackState"] == "paused" and abs(s["position"]-2) < .001)
    assert [x.processId() for x in workers] == pids


def test_video_correction(window, qtbot, tmp_path):
    from dataclasses import replace

    video, _ = load(qtbot, window, sample(tmp_path, multi=True))
    ctrl = window.channels
    timing = tuple((t.index, {2: 600000000, 3: -400000000}.get(t.id, 0)
                    if t.kind == "video" else 0) for t in ctrl.plan.tracks if t.selectable)
    ctrl.change(replace(ctrl.plan, timing=timing))
    qtbot.waitUntil(lambda: ctrl.available(), timeout=15000)
    assert ctrl.plan.timing == timing, window.statusBar().currentMessage()
    workers = [window.outputs.add(uid, Route("video", uid)) for uid in video[1:]]
    wait(qtbot, workers, lambda s: s["playbackState"] == "outside")
    assert [w.snapshot["bounds"][0] for w in workers] == pytest.approx([.2, .4])
    window._controller.seek_absolute(2)
    wait(qtbot, workers, lambda s: abs((s["position"] or 0)-2) < .001)
    assert [w.snapshot["referenceNs"] for w in workers] == [-200000000, 800000000]
