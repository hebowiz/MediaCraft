"""Serialize metadata writes with preview, waveform and main Player readers."""
from pathlib import Path
from time import monotonic

from PySide6.QtCore import QObject, Qt, QStandardPaths, QTimer
from PySide6.QtWidgets import QMessageBox

from mediacraft.chapters.service import WriteUnknown
from mediacraft.composer.existing import chapters_dirty, output_reason, playback_hash, save_metadata


def request(window, *, chapters=False):
    w = window
    w.commit_input()
    if w.jobs.busy or w.writer or w.preview.locked or w.preview.desired:
        w.notice("プレビューの調整が完了してから保存してください。")
        return
    p = w.project
    if w.issues or output_reason(p):
        w.notice(output_reason(p) or "素材の変更を確認してください。")
        return
    label = "チャプター" if chapters else "再生設定"
    note = ("再生設定は保存しません。" if chapters else
            "未保存のチャプターは別途保存してください。" if chapters_dirty(p) else "映像・音声の時刻は変更しません。")
    box = QMessageBox(w)
    box.setTextFormat(Qt.TextFormat.PlainText)
    box.setWindowTitle(label + "を保存")
    box.setText(f"{p.sources[0].path}\n\n録画終了後のMKVに{label}だけを書き込みます。"
                f"再多重化は行いません。{note}\n書き込み中に中断すると破損するおそれがあります。")
    ok = box.addButton("保存", QMessageBox.ButtonRole.AcceptRole)
    box.setDefaultButton(box.addButton(QMessageBox.StandardButton.Cancel))
    box.exec()
    if box.clickedButton() != ok:
        return
    w.writer = Writer(w, chapters)
    w.writer.begin()


class Writer(QObject):
    def __init__(self, w, chapters):
        super().__init__(w)
        self.w = w
        self.chapters = chapters
        self.project = w.project
        self.identity = self.project.target.identity
        self.key = w.current.clip_id
        self.timer = QTimer(self, interval=35)
        self.timer.timeout.connect(self.poll)
        self.resume = self.sent = False
        self.was_ready = w.preview.ready
        self.position = w.timeline.cursor_ns / 1e9
        self.phase = "release"

    def begin(self):
        w = self.w
        if self.was_ready:
            backend = w.preview.player.channels.backend
            pos = backend.settled_position()
            if pos is None:
                w.writer = None
                self.deleteLater()
                w.notice("シークが完了してから保存してください。")
                return
            self.position = pos
            self.resume = not backend.is_paused()
        w.controls()
        w.notice("プレビューと波形解析を停止しています…")
        w.timeline.waves.cancel.set()
        w.timeline.waves.watch.stop()
        w.preview.dispose(clear=True)
        self.deadline = monotonic() + 20
        self.timer.start()

    def poll(self):
        w = self.w
        pane = w.preview
        if self.phase == "restore":
            if not pane.locked and pane.ready:
                b = pane.player.channels.backend
                pos = b.settled_position()
                if pos is not None and abs(pos-self.position) <= .001:
                    if self.resume:
                        b.play()
                    self.finish()
                    return
            if monotonic() > self.deadline or not (pane.ready or pane.locked):
                self.finish("プレビュー位置を復元できません。")
            return
        if monotonic() > self.deadline:
            self.done(ValueError("Player・プレビュー・波形解析のファイル解放を確認できません。"))
            return
        if self.sent:
            return
        waves = w.timeline.waves
        if any(f and not f.done() for f in (waves.future, waves.checking)):
            return
        if pane.player and (not pane.player.chapter_readers_idle() or
                            not pane.player.channels.backend.media_released()):
            return
        if w.managed:
            self.sent = True
            w.reader_command.emit("release", self.identity)
        else:
            self.grant("")

    def grant(self, error):
        if self.phase != "release":
            return
        self.timer.stop()
        if error:
            self.done(ValueError(error))
            return
        self.phase = "write"
        folder = QStandardPaths.writableLocation(QStandardPaths.StandardLocation.AppLocalDataLocation)
        if not folder:
            self.done(ValueError("復旧用フォルダーを取得できません。"))
            return
        self.w.notice("MKVのメタデータを書き込み・検証中…")
        self.w.jobs.start(lambda _: save_metadata(self.project, self.w.directory, Path(folder), self.chapters))

    def done(self, result):
        self.timer.stop()
        w = self.w
        self.error = ""
        if isinstance(result, Exception):
            self.error = str(result)
            if isinstance(result, WriteUnknown):
                w.issues[self.project.target.source_id] = self.error
                self.error = "書き込み結果が不明です。再保存せずにMKVを確認してください。" + self.error
        else:
            w.project = result
            self.identity = result.target.identity
            w.undo.clear()
            if (not w.path and result.target.playback_hash == playback_hash(result)
                    and not chapters_dirty(result)):
                w.saved = result
        if self.sent:
            w.reader_command.emit("return", self.identity)
        w.render(self.key)
        if self.was_ready and not w.issues:
            self.phase = "restore"
            self.deadline = monotonic() + 20
            w.position(self.position)
            w.refresh()
            self.timer.start()
        else:
            self.finish()

    def finish(self, warning=""):
        self.timer.stop()
        w = self.w
        w.writer = None
        w.controls()
        w.title()
        w.timeline.waves.changed()
        if self.error:
            w.error(self.error + warning)
        else:
            w.notice(("チャプターを保存しました。" if self.chapters else "再生設定を保存しました。") + warning)
        self.deleteLater()
