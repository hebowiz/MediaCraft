"""Optional startup profiling entry; never used by the product executable.

Set MEDIACRAFT_STARTUP_TRACE to a JSONL file. Set
MEDIACRAFT_PROFILE_CLOSE_MS to close the diagnostic window automatically.
Preserves lazy imports and records first paints separately from playback progress.
"""

import time

STARTED = time.perf_counter()

import json
import os
from pathlib import Path

TRACE = Path(os.environ.get("MEDIACRAFT_STARTUP_TRACE", "startup-trace.jsonl"))
TRACE.parent.mkdir(parents=True, exist_ok=True)


def mark(event, **details):
    with TRACE.open("a", encoding="utf-8") as stream:
        stream.write(json.dumps({"pid": os.getpid(), "event": event,
                                 "elapsed_s": time.perf_counter() - STARTED,
                                 "clock_s": time.perf_counter(), **details}) + "\n")


def timed(owner, name, label):
    original = getattr(owner, name)

    def wrapped(*args, **kwargs):
        mark(label + "_begin")
        result = original(*args, **kwargs)
        mark(label + "_end")
        return result

    setattr(owner, name, wrapped)


mark("python_entry")
mark("application_import_begin")
from mediacraft.app import application
from PySide6.QtCore import QTimer
mark("application_import_end")

for owner, name, label in (
    (application, "create_application", "qapplication"),
    (application, "configure_logging", "logging"),
    (application.SingleInstance, "acquire_or_notify", "single_instance"),
):
    timed(owner, name, label)

original_startup_paint = application.StartupWindow.paintEvent
startup_painted = False


def startup_paint(self, event):
    global startup_painted
    original_startup_paint(self, event)
    if not startup_painted:
        startup_painted = True
        mark("startup_first_paint")


application.StartupWindow.paintEvent = startup_paint


def create_profiled_main_window():
    mark("main_import_begin")
    from mediacraft.ui.main_window import MainWindow
    from mediacraft.player.mpv_backend import MpvBackend
    mark("main_import_end")
    for owner, name, label in (
        (MainWindow, "_restore_settings", "restore_settings"),
        (MainWindow, "_initialize_player", "player_initialize"),
        (MainWindow, "_load_file", "load_file"),
        (MpvBackend, "initialize", "mpv_initialize"),
    ):
        timed(owner, name, label)

    class ProfiledWindow(MainWindow):
        painted = False

        def paintEvent(self, event):
            super().paintEvent(event)
            if not self.painted:
                self.painted = True
                mark("main_first_paint")
                QTimer.singleShot(0, lambda: mark("event_loop_after_paint"))

    mark("window_construct_begin")
    window = ProfiledWindow()
    mark("window_construct_end")
    progressed = False

    def position_changed(position, duration):
        nonlocal progressed
        if position > 0 and not progressed:
            progressed = True
            mark("playback_progress", position=position, duration=duration)

    window._controller.position_changed.connect(position_changed)
    window._controller.error_occurred.connect(lambda message: mark("playback_error", message=message))
    window._media_probe.analysis_ready.connect(lambda _path, fps, _vfr: mark("video_metadata", fps=fps))
    window._audio_metadata_probe.metadata_ready.connect(lambda _path, data: mark("audio_metadata", codec=data.codec))
    window._thumbnail_provider.coarse_thumbnail_ready.connect(lambda *_args: mark("thumbnail_ready"))
    close_ms = int(os.environ.get("MEDIACRAFT_PROFILE_CLOSE_MS", "0"))
    if close_ms > 0:
        QTimer.singleShot(close_ms, window.close)
    return window


application._create_main_window = create_profiled_main_window
raise SystemExit(application.run())
