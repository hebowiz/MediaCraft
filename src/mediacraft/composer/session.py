"""Own worker results and temporary files until the preview process has exited."""
from pathlib import Path
import json
import sys
from threading import Event

from PySide6.QtCore import QObject, QProcess, QProcessEnvironment, QThreadPool, Signal

from mediacraft.composer.project import validate_preview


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


class Session(QObject):
    message = Signal(str)
    position = Signal(float)
    settings = Signal(dict)
    ended = Signal()

    def __init__(self, parent):
        super().__init__(parent)
        self.cache = None
        self.stale = False
        self.ready = False
        self.child = QProcess(self)
        self.child.readyReadStandardOutput.connect(self.receive)
        self.child.finished.connect(self.finished)
        self.child.errorOccurred.connect(self.error)
        self.child.setProcessChannelMode(QProcess.ProcessChannelMode.ForwardedErrorChannel)
        env = QProcessEnvironment.systemEnvironment()
        env.insert("PYTHONPATH", str(Path(__file__).resolve().parents[2]))
        env.insert("PYTHONUTF8", "1")
        self.child.setProcessEnvironment(env)

    @property
    def running(self):
        return self.child.state() != QProcess.ProcessState.NotRunning

    def send(self, **values):
        if self.running:
            self.child.write(json.dumps(values).encode("ascii") + b"\n")

    def open(self, project, seconds):
        if self.running:
            if not self.stale:
                self.send(**{"seek": seconds, "raise": True})
            return
        self.stale = False
        self.ready = False
        self.child.start(sys.executable, ["-P", "-m", "mediacraft.composer.preview"])
        self.send(path=str(self.cache.folder / "preview.mkv"), mapping=self.cache.mapping,
                  main=project.main, audio=project.default_audio, preview=project.preview, seek=seconds)

    def receive(self):
        while self.child.canReadLine():
            line = bytes(self.child.readLine())
            if self.stale:
                continue
            try:
                data = json.loads(line)
                if "settings" in data:
                    validate_preview(data["settings"])
                    self.settings.emit(data["settings"])
                    self.ready = True
                    self.message.emit("プレビュー更新済み  ·  再生画面の「マルチCH…」で表示映像と音声を調整できます。")
                elif "position" in data:
                    self.position.emit(data["position"])
                elif "error" in data:
                    self.message.emit(data["error"])
            except (KeyError, ValueError, TypeError):
                self.message.emit("プレビューからの通知を確認できません。")

    def error(self, error):
        self.message.emit(f"プレビューの実行に失敗しました。{self.child.errorString()}")
        if not self.running:
            self.ended.emit()

    def finished(self, code, reason):
        self.receive()
        if code:
            self.message.emit(f"プレビューの終了コード {code}")
        if self.stale:
            self.dispose()
        self.ended.emit()

    def dispose(self):
        self.stale = True
        if self.running:
            self.send(close=True)
        elif self.cache:
            try:
                self.cache.cleanup()
            except OSError as exc:
                self.message.emit(f"一時ファイルを削除できません。{exc}")
            self.cache = None
