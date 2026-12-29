"""GUI-side asynchronous owner of one independent output."""
from collections import deque
import json
from pathlib import Path
import sys
from time import perf_counter

from PySide6.QtCore import QProcess, QProcessEnvironment, QTimer, Signal


class PlaybackWorker(QProcess):
    changed = Signal(str)
    ended = Signal()
    closing_changed = Signal()

    def __init__(self, parent, worker_id, kind):
        super().__init__(parent)
        self.worker_id, self.kind = worker_id, kind
        self.generation = self.serial = 0
        self.pending = None
        self.queue = deque()
        self.snapshot = {}
        self.devices = {}
        self.window_state = None
        self.user_closed = False
        self.failure = None
        self.abnormal = self.closing = self.closed = False
        self.timeout = QTimer(self, singleShot=True)
        self.timeout.timeout.connect(self.expired)
        self.readyReadStandardOutput.connect(self.receive)
        self.finished.connect(self.finished_process)
        self.errorOccurred.connect(self.process_error)
        self.setProcessChannelMode(QProcess.ProcessChannelMode.ForwardedErrorChannel)
        env = QProcessEnvironment.systemEnvironment()
        env.insert("PYTHONPATH", str(Path(__file__).resolve().parents[2]))
        env.insert("PYTHONUTF8", "1")
        # Windows venv's redirector otherwise leaves QProcess owning only the
        # launcher, not the decoder. Preserve venv paths but start CPython directly.
        executable = sys.executable
        if sys.platform == "win32" and sys.prefix != sys.base_prefix:
            executable = sys._base_executable
            env.insert("__PYVENV_LAUNCHER__", sys.executable)
        self.setProcessEnvironment(env)
        self.started.connect(lambda: self.submit("initialize"))
        self.timeout.start(15000)
        self.start(executable, ["-P", "-m", "mediacraft.outputs", kind])

    def submit(self, op, **data):
        if self.closing:
            return
        if op == "get_state" and (self.pending or self.queue):
            return
        self.queue.append((op, data))
        self.dispatch()

    def dispatch(self):
        if self.pending or not self.queue or self.closing:
            return
        op, data = self.queue.popleft()
        self.send(op, data)

    def send(self, op, data):
        from mediacraft import telemetry
        if op != "get_state":
            telemetry.event("worker.send", op=op, pid=self.processId())
        self.serial += 1
        self.pending = op, perf_counter()
        packet = dict(data, requestId=self.serial, mediaGeneration=self.generation, op=op)
        self.write(json.dumps(packet, allow_nan=False).encode() + b"\n")
        self.timeout.start(3000 if op == "close" else 15000)

    def release(self):
        if self.closing:
            return
        self.generation += 1
        self.queue.clear()
        if self.pending and self.pending[0] == "initialize":
            self.queue.append(("release", {}))
        elif self.state() == QProcess.ProcessState.Running:
            self.snapshot = {}
            self.send("release", {})

    def receive(self):
        while self.canReadLine():
            try:
                reply = json.loads(bytes(self.readLine()))
                if reply.get("event") == "userClose":
                    self.user_closed = True
                    self.shutdown()
                    continue
                if reply.get("event") == "window":
                    if not self.closing and reply["track_uid"] == self.route.uid:
                        self.window_state = reply
                    continue
                if not self.matches(reply):
                    continue
                if self.pending and self.pending[0] != "get_state":
                    from mediacraft import telemetry
                    telemetry.event("worker.reply", op=self.pending[0], pid=self.processId(),
                                    failed=bool(reply["error"]), ms=round((perf_counter()-self.pending[1])*1000,2))
                if reply["error"] or not reply["applied"]:
                    self.fail(reply["error"] or "Not applied")
                    continue
                if reply["playbackState"] == "closed":
                    self.closed = True
                    continue
                if not self.pending:
                    continue
                self.timeout.stop()
                op, at = self.pending
                self.pending = None
                self.elapsed_ms = 1000 * (perf_counter()-at)
                if op == "initialize":
                    if reply["pid"] != self.processId():
                        self.fail("Unexpected child PID")
                        continue
                    self.devices = reply["devices"]
                self.snapshot = reply
                self.changed.emit(op)
                self.dispatch()
            except (KeyError, TypeError, ValueError) as exc:
                self.fail(f"IPC: {exc}")

    def matches(self, reply):
        return (reply["requestId"] == self.serial
                and (reply["mediaGeneration"] == self.generation
                     or self.pending and self.pending[0] == "initialize"))

    def fail(self, reason):
        self.failure = self.failure or reason
        self.shutdown()

    def shutdown(self):
        if not self.closing:
            self.closing = True
            self.queue.clear()
            self.send("close", {})
            self.closeWriteChannel()
            self.closing_changed.emit()

    def expired(self):
        if self.closing:
            self.abnormal = True
            self.failure = self.failure or "Close timeout"
            self.kill()
        else:
            self.fail(f"Timeout: {self.pending[0] if self.pending else 'start'}")

    def process_error(self, error):
        if error == QProcess.ProcessError.FailedToStart:
            self.failure = self.errorString()
            self.finished_process(-1, QProcess.ExitStatus.CrashExit)
        elif not self.closing:
            if error == QProcess.ProcessError.Crashed:
                self.failure = self.errorString()
            else:
                self.fail(self.errorString())

    def finished_process(self, code, status):
        expected = self.closing
        self.receive()
        self.timeout.stop()
        self.closing = True
        if code or status == QProcess.ExitStatus.CrashExit or not self.closed or not expected:
            self.abnormal = True
            self.failure = self.failure or f"Unexpected worker exit ({code})"
        self.ended.emit()
