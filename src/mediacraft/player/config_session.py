"""Use the chapter writer's exclusive playback lifecycle, independent of its time origin."""
from dataclasses import replace

from PySide6.QtWidgets import QMessageBox

from mediacraft.chapters import service
from mediacraft.chapters.save_session import SaveSession
from mediacraft.player import attachments


class ConfigurationSession(SaveSession):
    message = "再生構成を変更中…"

    def __init__(self, chapters, delete):
        super().__init__(chapters, None)
        self.delete = delete
        self.ctrl = self.window.channels
        self.original = self.ctrl.package

    def prepare(self, directory):
        settings = self.ctrl.plan or self.ctrl.single
        tools = self.window._settings.mkvtoolnix_directory()
        self.chapters.worker(lambda: attachments.prepare(
            self.path, self.original, settings, self.delete, tools, directory / "configuration-recovery"
        ), self._prepared)

    def validate_source(self):
        if self.path != self.player.current_file or self.original != self.ctrl.package:
            raise ValueError("保存対象が変更されました。")

    def commit(self):
        return attachments.commit(self.plan)

    def record(self, result):
        if isinstance(result, attachments.Package):
            self.ctrl.package = result
            self.player.package_identity = result.identity
            snap = self.chapters.snapshot
            if snap and snap.identity == self.original.identity:
                self.chapters.snapshot = replace(snap, identity=result.identity)
        elif isinstance(result, service.WriteUnknown):
            self.ctrl.package = None
            self.chapters.unknown = True

    def finished(self):
        if isinstance(self.result, Exception) or self.restore_error:
            if self.chapters.unknown:
                message = "書き込み結果が不明です。再保存せず、元ファイルを確認してください。"
            elif isinstance(self.result, Exception):
                message = f"書き込みを中止しました。{self.result}"
            else:
                message = "MKVの変更を検証しましたが、再生を復元できませんでした。"
            if self.restore_error:
                message += f"\n{self.restore_error}"
            if self.plan:
                message += f"\n復旧用データ：{self.plan.backup}"
            QMessageBox.warning(self.window, "再生構成", message)
        else:
            self.window._show_toast("保存済みの再生構成を削除しました。" if self.delete else "再生構成を保存しました。")
        self.window.set_chapter_busy(False)
        self.chapters.session = None
        self.chapters.render("書き込み結果が不明です。" if self.chapters.unknown else "", self.row)
