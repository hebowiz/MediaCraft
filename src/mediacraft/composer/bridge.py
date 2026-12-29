"""A bounded release handshake over the existing managed Composer pipe."""
import json
from threading import Event

from mediacraft.chapters.save_session import SaveSession
from mediacraft.player import attachments


class PlayerRelease(SaveSession):
    message = "コンポーザーの保存中…"

    def __init__(self, process):
        super().__init__(process.player.chapters, None)
        self.process = process
        self.ctrl = self.window.channels
        self.original = self.ctrl.package
        self.granted = False
        self.cancelled = False

    def prepare(self, directory):
        self._prepared(self.original)

    def validate_source(self):
        if self.player.current_file != self.path or self.ctrl.package != self.original:
            raise ValueError("Playerの保存対象が変わりました。")

    def released(self):
        self.granted = True
        if self.cancelled:
            self.returned(self.original.identity)
        else:
            self.process.reply("")

    def returned(self, identity):
        if not self.granted:
            self.cancelled = True
            return
        self.granted = False
        plan = self.channels or self.ctrl.single

        def read():
            from mediacraft.player.channels import probe
            from dataclasses import replace

            package = attachments.inspect(self.path)
            if package.identity != tuple(identity) or package.identity[:2] != self.original.identity[:2]:
                raise ValueError("保存後のファイルを照合できません。")
            if package.raw and plan:
                restored = package.restore(plan)
                if restored.timing and not self.channels:
                    measured = probe(self.path, plan.tracks, plan.origin, Event())
                    return package, replace(measured, timing=restored.timing)
                if self.channels:
                    return package, replace(plan, timing=restored.timing)
            return package, self.channels

        self.chapters.worker(read, self._written)

    def record(self, result):
        if isinstance(result, Exception):
            self.chapters.unknown = True
            self.ctrl.package = None
            return
        package, self.channels = result
        self.player.package_identity = package.identity
        self.ctrl.package = package
        if self.channels:
            self.ctrl.plan = self.channels
            if self.ctrl.default is None:
                self.ctrl.default = self.channels
            self.ctrl.action.setEnabled(True)
            self.ctrl.video_uids = self.ctrl.output_tracks()
            if self.ctrl.dialog:
                self.ctrl.dialog.sync(self.channels)

    def _configured(self, error):
        if not error:
            # Virtual stream IDs can change even when TrackUIDs are unchanged.
            self.tracks = dict(self.backend.tracks(), sid=self.tracks["sid"])
        super()._configured(error)

    def finished(self):
        self.process.release = None
        self.chapters.session = None
        self.window.set_chapter_busy(False)
        if isinstance(self.result, Exception) or self.restore_error:
            message = self.restore_error or str(self.result)
            self.process.reply(message)
            self.window.statusBar().showMessage(message, 10000)
        if self.ctrl.package and self.plan:
            self.chapters.reset(str(self.path))
            self.player.refresh()


def release_player(process, message):
    w = process.player
    ctrl = w.channels
    path = w._controller.current_file
    try:
        identity = tuple(json.loads(message))
        if not path or attachments.stamp(path)[:2] != identity[:2]:
            process.reply("")
            return
        if (not ctrl.available() or w.chapters.pending or w.chapters.pool.activeThreadCount()
                or not ctrl.package or ctrl.package.identity != identity or w.chapters.unknown):
            raise ValueError("Playerで対象MKVの読み込み、変更、またはシークが進行中です。")
        if w.chapters.model.dirty:
            raise ValueError("Playerの未保存チャプターを保存または破棄してください。")
        process.release = w.chapters.session = PlayerRelease(process)
        process.release.start()
    except (OSError, ValueError, TypeError) as exc:
        process.reply(str(exc))
