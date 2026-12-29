"""Standalone editor entry point. The normal player owns no preview widgets."""
import json
from mediacraft import telemetry
import os
from queue import SimpleQueue
import sys
from threading import Thread

from PySide6.QtCore import QProcess, QTimer
from PySide6.QtWidgets import QApplication

from mediacraft.app.application import create_application
from mediacraft.app.logging_config import configure_logging, install_exception_hook
from mediacraft.composer.window import Composer


def listen(commands, fd):
    buffer = b""
    while block := os.read(fd, 4096):
        buffer += block
        while b"\n" in buffer:
            command, buffer = buffer.split(b"\n", 1)
            commands.put(command.strip())
    commands.put(b"close")


def pipes():
    if sys.stdin is not None and sys.stdout is not None:
        return sys.stdin.fileno(), sys.stdout
    # A windowed PyInstaller entry point can lack Python's standard streams.
    # QProcess still supplies the two inherited Windows pipe handles.
    import ctypes
    import msvcrt
    handle = ctypes.windll.kernel32.GetStdHandle
    handle.restype = ctypes.c_void_p
    source = msvcrt.open_osfhandle(handle(-10), os.O_RDONLY | os.O_BINARY)
    sink = msvcrt.open_osfhandle(handle(-11), os.O_WRONLY | os.O_BINARY)
    return source, os.fdopen(sink, "w", encoding="ascii")


def main():
    app = create_application([])
    app.setApplicationName("MediaCraftComposer")
    configure_logging()
    install_exception_hook()
    managed = sys.argv[1:2] == ["--managed"]
    editor = Composer(sys.argv[2] if managed and len(sys.argv) > 2 else "")
    editor.show()
    if managed:
        source, sink = pipes()
        editor.open_output.connect(lambda path: print("open", json.dumps(path), file=sink, flush=True))
        editor.managed = True
        editor.reader_command.connect(lambda op, data: print(op, json.dumps(data), file=sink, flush=True))
        commands = SimpleQueue()
        Thread(target=listen, args=(commands, source), daemon=True).start()

        def poll():
            if tr := telemetry.active:
                with tr.lock:
                    rows = [r for r in tr.events if r.get("task","").startswith("composer.")]
                    tr.events.clear()
                    if tr.lost["events"]:
                        rows.append(dict(t=rows[-1]["t"] if rows else 0, event="composer.overflow"))
                        tr.lost["events"] = 0
                if rows:
                    print("trace", json.dumps((tr.start, rows)), file=sink, flush=True)
            while not commands.empty():
                command = commands.get()
                if command.startswith(b"diagnostics "):
                    origin = float(command.split()[1])
                    telemetry.active = None
                    if origin:
                        from mediacraft.diagnostics import Trace
                        tr = Trace(512)
                        tr.start = origin
                        telemetry.active = tr
                    continue
                if command.startswith(b"released "):
                    if editor.writer:
                        editor.writer.grant(json.loads(command[9:]))
                    continue
                modal = QApplication.activeModalWidget()
                target = modal or editor
                if editor.isMinimized():
                    editor.showNormal()
                target.raise_()
                target.activateWindow()
                if command.startswith(b"edit "):
                    if not modal:
                        editor.edit_mkv(json.loads(command[5:]))
                    continue
                if command == b"close":
                    if modal or not editor.close():
                        print("cancel", file=sink, flush=True)
                    return

        timer = QTimer(editor, interval=100)
        timer.timeout.connect(poll)
        timer.start()
        print("ready", file=sink, flush=True)
    else:
        editor.open_output.connect(lambda path: QProcess.startDetached(
            sys.executable, ["-m", "mediacraft", path]))
    return app.exec()


if __name__ == "__main__":
    sys.exit(main())
