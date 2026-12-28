"""One disposable player process per preview. No SingleInstance or shared settings."""
from dataclasses import asdict, replace
import json
import os
from pathlib import Path
from queue import SimpleQueue
import sys
from threading import Thread

from PySide6.QtCore import QSettings, QTimer
from mediacraft.app.application import create_application
from mediacraft.composer.project import validate_preview
from mediacraft.player.channels import Inset, Strip, NS
from mediacraft.player.mpv_backend import MpvBackend
from mediacraft.ui.main_window import MainWindow


def send(**message):
    print(json.dumps(message), flush=True)


class Adapter:
    def __init__(self, manifest):
        self.data = manifest
        self.ids = {row["index"]: row["clipId"] for row in manifest["mapping"]}
        uids = {int(row["uid"]) for row in manifest["mapping"]}
        if 0 in uids or len(uids) != len(self.ids) or len(self.ids) != len(manifest["mapping"]):
            raise ValueError("プレビューのトラックIDが重複しています。")

    def restore(self, plan):
        rows = self.data["mapping"]
        by_index = {t.index: t for t in plan.tracks if t.selectable}
        tracks = {}
        for row in rows:
            t = by_index[row["index"]]
            if ((t.kind, t.codec, t.title) != (row["kind"], row["codec"], row["name"])
                    or abs(t.start - int(row["startNs"])) > 2_000_000):
                raise ValueError("出力UIDと再生トラックの対応を確認できません。")
            tracks[row["clipId"]] = replace(t, end=int(row["endNs"]))
        if len(tracks) != len(by_index) or len(tracks) != len(rows):
            raise ValueError("トラックを一意に識別できません。")
        state = self.data["preview"]
        validate_preview(state)
        ref = tracks[self.data["main"]]
        view = tracks.get(state.get("large"), ref)
        audio = tracks.get(state.get("audio"), tracks.get(self.data["audio"]))
        inset = None
        if state.get("insets"):
            row = state["insets"][0]
            mini = tracks.get(row["clipId"])
            if mini and mini != view and mini.kind == "video":
                inset = Inset(mini, **row["options"])
        if view.kind != "video" or (audio and audio.kind != "audio"):
            raise ValueError("プレビューのCH種別が一致しません。")
        mixer = state.get("mixer", {})
        strips = ()
        if mixer and any(key in tracks for key in mixer):
            strips = tuple(Strip(**mixer.get(self.ids[t.index], {"enabled": False}))
                           for t in plan.choices("audio"))
        return replace(plan, tracks=tuple(tracks[self.ids[t.index]] for t in plan.tracks if t.selectable),
                       reference=ref, display=view, audio=audio, inset=inset, mixer=strips)

    def settings(self, plan):
        insets = []
        if plan.inset:
            options = asdict(plan.inset)
            del options["track"]
            insets.append(dict(clipId=self.ids[plan.inset.track.index], options=options))
        mixer = {self.ids[t.index]: asdict(strip)
                 for t, strip in zip(plan.choices("audio"), plan.mixer)}
        return dict(large=self.ids[plan.display.index], insets=insets, mixer=mixer,
                    audio=self.ids[plan.audio.index] if plan.audio else "")

    def applied(self, plan):
        send(settings=self.settings(plan))


class PreviewBackend(MpvBackend):
    def channel_info(self):
        if self.ready():
            p = self._require_player()
            return p.track_list, round(p.demuxer_start_time * NS)


class PreviewWindow(MainWindow):
    def _initialize_player(self):
        if self._player_initialized:
            return
        super()._initialize_player()
        if self._player_initialized:
            super()._load_file(str(self.preview.data["path"]), autoplay=False)
            self.setWindowTitle("同期プレビュー  ·  MediaCraft")
            self.sidebar.setCurrentWidget(self.chapter_panel)
            self.sidebar.setTabEnabled(0, False)
        else:
            send(error="プレビュー用のlibmpvを初期化できません。")
            self.close()

    def _load_file(self, *args, **kwargs):
        pass

    def closeEvent(self, event):
        if self.channels.request and not self.channels.busy:
            self.channels.apply()
            if self.channels.request:
                event.ignore()
                QTimer.singleShot(200, self, self.close)
                return
        super().closeEvent(event)

    def _add_paths(self, *args, **kwargs):
        pass

    def open_files(self):
        pass

    def _show_error(self, message):
        send(error=message)
        QTimer.singleShot(0, self.close)


def listen(queue):
    buffer = b""
    while block := os.read(0, 4096):
        buffer += block
        while b"\n" in buffer:
            line, buffer = buffer.split(b"\n", 1)
            queue.put(json.loads(line))
    queue.put({"close": True})


def main():
    app = create_application([])
    queue = SimpleQueue()
    Thread(target=listen, args=(queue,), daemon=True).start()
    manifest = queue.get()
    if manifest.get("close"):
        return 0
    folder = str(Path(manifest["path"]).parent)
    QSettings.setDefaultFormat(QSettings.Format.IniFormat)
    QSettings.setPath(QSettings.Format.IniFormat, QSettings.Scope.UserScope, folder)
    app.setApplicationName("ComposerPreview")
    window = PreviewWindow(PreviewBackend(), preview=Adapter(manifest))
    window.show()
    pending = {"seek": manifest["seek"]}
    ctrl = window.channels

    def tick():
        while not queue.empty():
            pending.update(queue.get())
        if pending.get("close"):
            window.close()
            return
        if ctrl.failed:
            send(error=window.statusBar().currentMessage() or "プレビューを開始できません。")
            window.close()
            return
        if not ctrl.plan or ctrl.busy or ctrl.request:
            return
        if "seek" in pending:
            window._controller.seek_absolute(float(pending.pop("seek")))
        if pending.pop("raise", False):
            window.raise_()
            window.activateWindow()
        send(position=window._controller.position, paused=ctrl.backend.is_paused())

    timer = QTimer(window, interval=100)
    timer.timeout.connect(tick)
    timer.start()
    return app.exec()


if __name__ == "__main__":
    sys.exit(main())
