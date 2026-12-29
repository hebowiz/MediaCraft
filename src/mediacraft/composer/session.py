"""Run the editor and its one embedded player in an isolated process."""
import json
from mediacraft import telemetry
from pathlib import Path
import sys
from threading import Event

from PySide6.QtCore import QObject, QProcess, QProcessEnvironment, QThreadPool, QTimer, Signal


class Jobs(QObject):
    done = Signal(object)
    progress = Signal(int)

    def __init__(self, parent):
        super().__init__(parent)
        self.pool = QThreadPool(self)
        self.pool.setMaxThreadCount(1)
        self.cancel = Event()
        self.busy = False

    def start(self, fn):
        self.busy = True
        self.cancel.clear()
        def work():
            try:
                result = fn(self.cancel)
            except Exception as exc:
                result = exc
            self.done.emit(result)
        self.pool.start(work)


class ComposerProcess(QProcess):
    """Ask the editor to close asynchronously so its save prompt can veto exit."""

    def __init__(self, player):
        super().__init__(player)
        self.player = player
        self.closing = False
        self.ready = False
        self.release = None
        self.readyReadStandardOutput.connect(self.receive)
        self.finished.connect(self.ended)
        self.errorOccurred.connect(self.failed)
        self.setProcessChannelMode(QProcess.ProcessChannelMode.ForwardedErrorChannel)
        env = QProcessEnvironment.systemEnvironment()
        env.insert("PYTHONPATH", str(Path(__file__).resolve().parents[2]))
        env.insert("PYTHONUTF8", "1")
        self.setProcessEnvironment(env)

    def activate(self, path=None):
        if self.state() == QProcess.ProcessState.NotRunning:
            self.ready = False
            args = (["--mediacraft-composer"] if getattr(sys, "frozen", False)
                    else ["-P", "-m", "mediacraft.composer"])
            self.start(sys.executable, [*args, "--managed", self.player._settings.mkvtoolnix_directory()])
        else:
            self.write(b"raise\n")
        if path:
            self.write(b"edit " + json.dumps(str(path)).encode() + b"\n")

    def request_close(self):
        if self.state() == QProcess.ProcessState.NotRunning:
            return True
        if not self.closing:
            self.closing = True
            self.write(b"close\n")
        return False

    def reply(self, message):
        if self.state() == QProcess.ProcessState.Running:
            self.write(b"released " + json.dumps(message).encode() + b"\n")
        elif self.release:
            self.release.returned(())

    def diagnostics(self):
        if self.ready and self.state() == QProcess.ProcessState.Running:
            origin = telemetry.active.start if telemetry.active else 0
            self.write(f"diagnostics {origin}\n".encode())

    def receive(self):
        while self.canReadLine():
            msg = bytes(self.readLine()).strip()
            if msg.startswith(b"trace "):
                tr = telemetry.active
                if tr:
                    origin, rows = json.loads(msg[6:])
                    if origin == tr.start:
                        with tr.lock:
                            for row in rows:
                                row.update(generation=tr.generation, process="composer")
                                tr.append("events", row)
            elif msg.startswith(b"release "):
                from mediacraft.composer.bridge import release_player
                release_player(self, msg[8:])
            elif msg.startswith(b"return ") and self.release:
                self.release.returned(json.loads(msg[7:]))
            elif msg == b"cancel":
                self.closing = False
            elif msg == b"ready":
                self.ready = True
                if telemetry.active:
                    self.diagnostics()
            elif msg.startswith(b"open ") and not self.closing:
                try:
                    path = Path(json.loads(msg[5:]))
                    if not path.is_absolute() or path.suffix.lower() != ".mkv" or not path.is_file():
                        raise ValueError
                except (ValueError, TypeError, OSError):
                    self.player.statusBar().showMessage("出力ファイルを開けません。", 8000)
                    continue
                if self.player.isMinimized():
                    self.player.showNormal()
                self.player.raise_()
                self.player.activateWindow()
                # Includes the normal unsaved chapter prompt.
                self.player._load_file(str(path))

    def failed(self, error):
        self.closing = False
        self.player.statusBar().showMessage(f"コンポーザーの実行に失敗しました。{self.errorString()}", 10000)

    def ended(self, code, reason):
        self.receive()
        if self.release:
            self.release.returned(())
        self.ready = False
        closing, self.closing = self.closing, False
        if code or reason == QProcess.ExitStatus.CrashExit:
            self.player.statusBar().showMessage(f"コンポーザーが異常終了しました（{code}）。", 10000)
        elif closing:
            QTimer.singleShot(0, self.player, self.player.close)
