"""JSON Lines on inherited pipes. A closed input pipe also revokes ownership."""
import json
import os
from queue import Empty, Queue
import sys
from threading import Event, Thread
from time import monotonic

from .engine import Engine, devices


def read_requests(queue, closed):
    try:
        buffer = b""
        while chunk := os.read(sys.stdin.fileno(), 4096):
            buffer += chunk
            while b"\n" in buffer:
                line, buffer = buffer.split(b"\n", 1)
                if len(line) > 65536:
                    return
                msg = json.loads(line)
                queue.put(msg)
                if msg["op"] == "close":
                    return
            if len(buffer) > 65536:
                return
    finally:
        queue.put(None)
        # An orphan must exit even if its decoder or pipe is stuck.
        if not closed.wait(5):
            os._exit(2)


def serve(kind, requests, done, visible, window_id):
    last = generation = 0
    engine = None
    cancel = Event()
    state = {}
    try:
        deadline = monotonic()
        while True:
            try:
                msg = requests.get(timeout=.1)
            except Empty:
                if engine and monotonic() >= deadline:
                    deadline = monotonic() + .2
                    engine.monitor()
                continue
            if msg is None:
                break
            request, gen, op = msg["requestId"], msg["mediaGeneration"], msg["op"]
            if request <= last or gen < generation:
                continue
            if gen > generation and op not in ("initialize", "release", "load", "close"):
                raise ValueError("Missing generation boundary")
            last, generation = request, gen
            if op == "close":
                break
            if op == "initialize" and not engine:
                engine = Engine(kind, window_id, visible, cancel)
                state = dict(engine.state(), pid=os.getpid(), devices=devices(engine.p) if kind == "audio" else {})
            elif engine:
                state = engine.execute(op, msg)
            else:
                raise ValueError("Not initialized")
            print(json.dumps(dict(state, requestId=last, mediaGeneration=generation,
                                  applied=True, error=None), allow_nan=False), flush=True)
    except Exception as exc:
        print(json.dumps(dict(requestId=last, mediaGeneration=generation, error=str(exc),
                              applied=False, ready=False, position=None, playbackState="error",
                              released=False)), flush=True)
    finally:
        if engine:
            engine.backend.shutdown()
        try:
            print(json.dumps(dict(requestId=last, mediaGeneration=generation, error=None,
                                  applied=True, ready=False, position=None, playbackState="closed",
                                  released=True)), flush=True)
        finally:
            done.set()


def main():
    requests, done = Queue(), Event()
    Thread(target=read_requests, args=(requests, done), daemon=True).start()
    kind = sys.argv[1]
    if kind != "video":
        serve(kind, requests, done, lambda _: None, 0)
        return
    from PySide6.QtCore import Qt, QTimer, Signal
    from PySide6.QtWidgets import QApplication, QWidget

    class Display(QWidget):
        visibility = Signal(bool)

        def closeEvent(self, event):
            requests.put(None)
            event.accept()

    app = QApplication([])
    app.setQuitOnLastWindowClosed(False)
    view = Display()
    view.setWindowTitle(f"MediaCraft • Video {os.getpid()}")
    view.resize(480, 270)
    view.setStyleSheet("background:black")
    view.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating)
    view.visibility.connect(view.setVisible)
    thread = Thread(target=serve, args=(kind, requests, done, view.visibility.emit, int(view.winId())))
    thread.start()
    timer = QTimer(interval=30)
    timer.timeout.connect(lambda: app.quit() if done.is_set() else None)
    timer.start()
    app.exec()
    requests.put(None)
    thread.join()


if __name__ == "__main__":
    main()
