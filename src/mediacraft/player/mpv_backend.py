import importlib
import logging
import os
from pathlib import Path
import sys
from types import ModuleType
from collections.abc import Callable
from typing import Any

from mediacraft.player.player_backend import (
    BackendError,
    BackendUnavailableError,
    PlayerBackend,
)

logger = logging.getLogger(__name__)


class MpvBackend(PlayerBackend):
    def __init__(self) -> None:
        self._mpv_module: ModuleType | None = None
        self._player: Any | None = None
        self._dll_directory: Any | None = None
        self._requested_id: int | None = None
        self._untracked_load = False
        self._starting_id: int | None = None
        self._loaded_id: int | None = None

    def initialize(self, window_id: int) -> None:
        if self._player is not None:
            return

        try:
            self._configure_dll_search_path()
            self._mpv_module = importlib.import_module("mpv")
            self._player = self._mpv_module.MPV(
                wid=str(window_id),
                idle="yes",
                keep_open="yes",
                osc=False,
                input_default_bindings=False,
                input_vo_keyboard=False,
                audio_display="no",
                hwdec="auto-safe",
                log_handler=self._log_message,
                loglevel="warn",
            )
            self._player.register_event_callback(self._on_event)
        except (ImportError, OSError) as exc:
            raise BackendUnavailableError(
                "libmpvを読み込めません。libmpv-2.dllの配置を確認してください。"
            ) from exc
        except Exception as exc:
            raise BackendError(f"libmpvの初期化に失敗しました: {exc}") from exc

    def load(self, path: Path, *, autoplay: bool = True) -> None:
        player = self._require_player()
        try:
            if not autoplay:
                player.pause = True
            result = player.command("loadfile", str(path), "replace")
            self._requested_id = result.get("playlist_entry_id") if isinstance(result, dict) else None
            if self._requested_id is None:
                # Older loadfile implementations expose the ID only via playlist.
                entries = getattr(player, "playlist", None) or ()
                if len(entries) == 1:
                    self._requested_id = entries[0].get("id")
            self._untracked_load = self._requested_id is None
            # mpv may set pause at EOF while replacing the previous file.
            player.pause = not autoplay
        except Exception as exc:
            raise BackendError(f"動画を読み込めませんでした: {exc}") from exc

    def _on_event(self, event) -> None:
        # Only copy IDs on mpv's event thread. Qt polls the matching load.
        ids = self._mpv_module.MpvEventID
        if event.event_id.value == ids.START_FILE:
            self._starting_id = event.data.playlist_entry_id
        elif event.event_id.value == ids.FILE_LOADED:
            self._loaded_id = self._starting_id
        elif event.event_id.value == ids.END_FILE:
            self._loaded_id = None

    def media_released(self) -> bool:
        return self._player.idle_active is True and self._player.path is None

    def tracks(self) -> dict:
        return {key: getattr(self._player, key) for key in ("aid", "sid", "vid")}

    def restore_tracks(self, tracks: dict):
        for name, value in tracks.items():
            if value is not None and getattr(self._player, name) != value:
                setattr(self._player, name, value)

    def zero_origin(self) -> bool:
        try:
            return not self._untracked_load and self.ready() and self._player.demuxer_start_time == 0
        except Exception:
            return False

    def settled_position(self) -> float | None:
        try:
            if self.ready() and self._player.seeking is False:
                value = self._player.time_pos
                if value is not None and self._player.seeking is False:
                    return float(value)
        except Exception:
            pass
        return None

    def ready(self) -> bool:
        return self._untracked_load or (self._requested_id is not None and self._requested_id == self._loaded_id)

    def chapters(self) -> list[dict] | None:
        if self._untracked_load:
            return []
        if not self.ready():
            return None
        return self._perform("チャプターを取得できません", lambda p: p.chapter_list or [])

    def current_chapter(self) -> int | None:
        try:
            return self._require_player().chapter
        except Exception:
            return None

    def play(self) -> None:
        self._perform("再生を開始できませんでした", lambda player: setattr(player, "pause", False))

    def pause(self) -> None:
        self._perform("一時停止できませんでした", lambda player: setattr(player, "pause", True))

    def stop(self) -> None:
        def stop_player(player: Any) -> None:
            player.pause = True
            player.command("seek", 0, "absolute", "exact")

        self._perform("停止できませんでした", stop_player)

    def clear_media(self) -> None:
        self._requested_id = None
        self._untracked_load = False
        self._perform(
            "動画を閉じられませんでした",
            lambda player: player.command("stop"),
        )

    def seek_absolute(self, seconds: float) -> None:
        self._perform(
            "シークできませんでした",
            lambda player: player.command("seek", max(0.0, seconds), "absolute", "exact"),
        )

    def seek_relative(self, seconds: float) -> None:
        self._perform(
            "シークできませんでした",
            lambda player: player.command("seek", seconds, "relative", "exact"),
        )

    def set_speed(self, speed: float) -> None:
        self._perform("再生速度を変更できませんでした", lambda player: setattr(player, "speed", speed))

    def set_volume(self, volume: int) -> None:
        self._perform("音量を変更できませんでした", lambda player: setattr(player, "volume", volume))

    def set_mute(self, muted: bool) -> None:
        self._perform("ミュートを変更できませんでした", lambda player: setattr(player, "mute", muted))

    def set_ab_loop(self, start: float | None, end: float | None) -> None:
        def update_loop(player: Any) -> None:
            if start is None or end is None:
                player.ab_loop_b = "no"
                player.ab_loop_a = "no"
                return
            player.ab_loop_a = max(0.0, start)
            player.ab_loop_b = max(0.0, end)

        self._perform("A-Bリピートを変更できませんでした", update_loop)

    def save_screenshot(self, path: Path, include_subtitles: bool = False) -> None:
        flags = "subtitles" if include_subtitles else "video"
        self._perform(
            "スクリーンショットを保存できませんでした",
            lambda player: player.command("screenshot-to-file", str(path), flags),
        )

    def frame_step(self, count: int) -> None:
        if count == 0:
            return
        mode = "mute" if count > 0 else "seek"
        self._perform(
            "フレームを移動できませんでした",
            lambda player: player.command("frame-step", count, mode),
        )

    def position(self) -> float:
        return self._number_property("time_pos")

    def duration(self) -> float:
        return self._number_property("duration")

    def is_paused(self) -> bool:
        player = self._require_player()
        try:
            return bool(player.pause)
        except Exception:
            return True

    def estimated_frame_number(self) -> int | None:
        player = self._require_player()
        try:
            value = player.estimated_frame_number
            return max(0, int(value)) if value is not None else None
        except Exception:
            return None

    def frame_rate(self) -> float:
        container_fps = self._number_property("container_fps")
        if container_fps > 0:
            return container_fps
        return self._number_property("estimated_vf_fps")

    def has_ended(self) -> bool:
        player = self._require_player()
        try:
            return bool(player.eof_reached)
        except Exception:
            return False

    def shutdown(self) -> None:
        if self._player is None:
            return
        try:
            self._player.terminate()
        except Exception:
            logger.exception("Failed to terminate libmpv cleanly")
        finally:
            self._player = None

    def _number_property(self, name: str) -> float:
        player = self._require_player()
        try:
            value = getattr(player, name)
            return max(0.0, float(value)) if value is not None else 0.0
        except Exception:
            return 0.0

    def _require_player(self) -> Any:
        if self._player is None:
            raise BackendUnavailableError("libmpvが初期化されていません。")
        return self._player

    def _perform(self, message: str, operation: Callable[[Any], Any]) -> Any:
        player = self._require_player()
        try:
            return operation(player)
        except Exception as exc:
            raise BackendError(f"{message}: {exc}") from exc

    def _configure_dll_search_path(self) -> None:
        if os.name != "nt":
            return

        project_root = Path(__file__).resolve().parents[3]
        candidates = [
            project_root / "vendor" / "mpv",
            Path(sys.executable).resolve().parent,
            Path(sys.executable).resolve().parent / "mpv",
        ]
        bundle_root = getattr(sys, "_MEIPASS", None)
        if bundle_root:
            candidates.insert(0, Path(bundle_root))
        for directory in candidates:
            if not (directory / "libmpv-2.dll").is_file():
                continue
            directory_text = str(directory.resolve())
            path_entries = os.environ.get("PATH", "").split(os.pathsep)
            if directory_text not in path_entries:
                os.environ["PATH"] = directory_text + os.pathsep + os.environ.get("PATH", "")
            if hasattr(os, "add_dll_directory"):
                self._dll_directory = os.add_dll_directory(directory_text)
            return

    @staticmethod
    def _log_message(level: str, component: str, message: str) -> None:
        log_method = logger.warning if level in {"warn", "error", "fatal"} else logger.debug
        log_method("mpv[%s]: %s", component, message.rstrip())
