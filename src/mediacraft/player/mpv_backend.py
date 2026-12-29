from mediacraft import telemetry
import importlib
import logging
import os
from pathlib import Path
import sys
import time
from types import ModuleType
from collections.abc import Callable
from typing import Any

from mediacraft.player.player_backend import (
    BackendError,
    BackendUnavailableError,
    PlayerBackend,
)
from mediacraft.player.seek_guard import SeekGuard

logger = logging.getLogger(__name__)


class MpvBackend(PlayerBackend):
    def __init__(self) -> None:
        self._mpv_module: ModuleType | None = None
        self._player: Any | None = None
        self._dll_directory: Any | None = None
        self._requested_id: int | None = None
        self._untracked_load = False
        self._end_error = None
        self._starting_id: int | None = None
        self._loaded_id: int | None = None
        self._plan = self._timed = None
        self._restarts = 0
        self.seek_count = 0
        self._guard = SeekGuard()
        self._selected = {}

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

    @telemetry.trace("mpv.loadfile", path_arg=1)
    def load(self, path: Path, *, autoplay: bool = True) -> None:
        self._audio_anchor = None
        self._end_error = None
        self._path = path
        self._timed = None
        player = self._require_player()
        self.last_settled = None
        self._guard.reset()
        self._selected.clear()
        try:
            if self._plan is not None:
                player.command("stop")
                player.lavfi_complex = ""
                player.end = "none"
                player.vid = player.aid = "auto"
                player.hwdec = "auto-safe"
                player.hr_seek_demuxer_offset = 0
                self._plan = None
            if not autoplay:
                player.pause = True
            # Start retaining keyframes before the first packet. Enabling this
            # only at track selection can be too late for a refresh seek.
            options = ()
            if path.suffix.lower() == ".mkv":
                options = (-1, "demuxer-seekable-cache=yes,demuxer-max-back-bytes=8388608")
            result = player.command("loadfile", str(path), "replace", *options)
            self._requested_id = result.get("playlist_entry_id") if isinstance(result, dict) else None
            if self._requested_id is None:
                # Older loadfile implementations expose the ID only via playlist.
                entries = getattr(player, "playlist", None) or ()
                if len(entries) == 1:
                    self._requested_id = entries[0].get("id")
            telemetry.event("load.dispatched", entry=self._requested_id)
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
            telemetry.event("START_FILE", entry=self._starting_id)
        elif event.event_id.value == ids.FILE_LOADED:
            self._loaded_id = self._starting_id
            telemetry.event("FILE_LOADED", entry=self._loaded_id)
        elif event.event_id.value == ids.CLIENT_MESSAGE:
            args = event.data.args
            if len(args) == 2 and args[0] == SeekGuard.MARKER.encode():
                self._guard.marker(args[1])
        elif event.event_id.value == ids.SEEK:
            telemetry.event("SEEK", entry=self._starting_id)
            self.last_settled = None
            self._guard.seeking()
            self.seek_count += 1
        elif event.event_id.value == ids.PLAYBACK_RESTART:
            telemetry.event("PLAYBACK_RESTART", entry=self._starting_id)
            self._guard.restarted()
            self._restarts += 1
            logger.debug("mpv playback-restart #%s", self._restarts)
        elif event.event_id.value == ids.END_FILE:
            if telemetry.active:
                telemetry.event("END_FILE", entry=event.data.playlist_entry_id,
                                reason=event.data.reason, error=event.data.error)
            ended = event.data.playlist_entry_id
            if event.data.reason == 4 or event.data.error < 0:
                self._end_error = (ended, event.data.error)
            if ended == self._loaded_id:
                self._loaded_id = None

    def load_error(self):
        if self._end_error and self._end_error[0] == self._requested_id:
            return f"libmpv が読み込みを中断しました（エラー {self._end_error[1]}）。"

    def media_released(self) -> bool:
        return self._player.idle_active is True and self._player.path is None

    def package_info(self):
        return MpvBackend.channel_info(self, force=True)

    @telemetry.trace("track.list")
    def channel_info(self, *, force=False):
        if not self.ready() or self._untracked_load:
            return None
        p = self._require_player()
        rows = p.track_list or ()
        if not force and not any(sum(r["type"] == kind for r in rows) > 1 for kind in ("audio", "video")):
            # A single video can still have leading/trailing audio. Only
            # probe if mkvmerge's per-video duration indicates a shorter span.
            from mediacraft.chapters.model import parse_time, SECOND
            video = next((r for r in rows if r["type"] == "video"), {})
            tags = video.get("metadata") or {}
            if not tags.get("_STATISTICS_WRITING_APP", "").startswith("mkvmerge "):
                return None
            try:
                length = parse_time(tags.get("DURATION", ""), xml=True) / SECOND
            except ValueError:
                return None
            if length + .002 >= (p.duration or 0):
                return None
        return rows, round(p.demuxer_start_time * 1_000_000_000)

    def video_margins(self):
        try:
            d = self._player.osd_dimensions
            if d and d["w"] > 0 and d["h"] > 0:
                return d["ml"] / d["w"], d["mt"] / d["h"], d["mr"] / d["w"], d["mb"] / d["h"]
        except (AttributeError, KeyError, TypeError, RuntimeError):
            pass
        return None

    @telemetry.trace("graph")
    def _channel_graph(self, plan):
        from mediacraft.player.channels import graph
        return graph(plan, self._audio_anchor if self._timed else None)

    def _check_tracks(self, plan):
        from mediacraft.player.channels import identify
        info = self.package_info()
        return info and plan.matches(identify(info[0]), info[1])

    def _switch_input(self, plan, timed):
        p = self._player
        p.pause = True
        p.command("stop")
        p.lavfi_complex = ""
        p.vid = p.aid = "auto"
        p.end = "none"
        self._guard.reset()
        self._selected.clear()
        path = timed.url() if timed else str(self._path)
        entry = p.command("loadfile", path, "replace", -1,
                          "demuxer-seekable-cache=yes,demuxer-max-back-bytes=8388608")
        self._requested_id = entry["playlist_entry_id"]
        telemetry.event("load.dispatched", entry=self._requested_id)
        deadline = time.monotonic() + 12
        while time.monotonic() < deadline:
            if self.ready() and not p.seeking and p.time_pos is not None:
                if timed:
                    timed.bind(plan, p.track_list)
                elif not self._check_tracks(plan):
                    raise BackendError("元のトラックを確認できません。")
                self._timed = timed
                self._audio_anchor = None
                return
            time.sleep(.01)
        raise BackendError("時間補正用の映像を開けません。")

    @telemetry.trace("channels.apply")
    def apply_channels(self, plan):
        from mediacraft.player.timing import TimedInput, reference_frame

        p = self._require_player()
        previous = self._plan
        if previous is None and not self._check_tracks(plan):
            raise BackendError("再読み込み後のトラック構成が一致しません。")
        if not plan.timing and not self._timed:
            return self._configure(plan, previous)
        old = self._timed
        proposed = TimedInput(self._path, plan, old.chapters if old else p.chapter_list or [],
                              old.duration if old else p.duration)
        timed = proposed if any(proposed.delays.values()) else None
        pos, paused = p.time_pos or 0, p.pause
        original_pos = pos
        rebasing = previous and plan.reference != previous.reference
        if rebasing:
            pos = reference_frame(self._path, plan, pos - previous.delay(plan.reference) / 1e9)
        if old and timed and old.delays == timed.delays and not rebasing:
            self._configure(old.render(plan), old.render(previous))
        else:
            try:
                self._switch_input(plan, timed)
                self._configure(timed.render(plan) if timed else plan, None, pos)
            except Exception:
                self._switch_input(previous or plan, old)
                if previous:
                    self._configure(old.render(previous) if old else previous, None, original_pos)
                    self._plan = previous
                raise
            finally:
                p.pause = paused
        self._plan = plan

    def _configure(self, plan, previous, destination=None):
        p = self._require_player()
        saved = self.tracks()
        pos, paused = p.time_pos or 0, p.pause
        if destination is not None:
            pos = destination
        old_graph = self._channel_graph(previous) if previous else ""
        new_graph = self._channel_graph(plan)
        if plan.reference and (plan.duration <= 0 or plan.offset < 0):
            raise BackendError("基準映像の範囲を確認できません。")

        def configure(target, filters, vid, aid):
            p.end = target.absolute(target.duration) if target and target.reference else "none"
            active = p.lavfi_complex or ""
            # Different video keyframe positions can otherwise cause a
            # seek to land on the next GOP of the reference track.
            # When disconnecting a composite, its last demux position may
            # still refer to the other video's keyframe. Keep the preroll
            # through this exact seek, then return to the single-video path.
            disconnecting = "[vo]" in active and "[vo]" not in filters
            preroll = target or previous
            p.hr_seek_demuxer_offset = (preroll.preroll if preroll and
                                        ("[vo]" in filters or disconnecting) else 0)
            p.hwdec = "no" if "[vo]" in filters else "auto-safe"
            if active != filters:
                p.lavfi_complex = filters
            for name, value, output in (("vid", vid, "[vo]"), ("aid", aid, "[ao]")):
                if output not in filters and value is not None and getattr(p, name) != value:
                    # Graph outputs mask the previous option. Setting the same
                    # id again is a no-op in mpv even after the decoder detached.
                    if output in active:
                        setattr(p, name, "no")
                    setattr(p, name, value)
            dest = target.absolute(pos - target.offset) if target else pos
            logger.debug("CH exact seek target=%s previous=%s restart=%s", dest, pos, self._restarts)
            self._guard.reset()
            self._selected.clear()
            p.command("seek", dest, "absolute", "exact")
            expected = {(t.kind, t.id) for t in (target.reference, target.display, target.audio)
                        if t} if target else set()
            if target and target.inset:
                expected.add(("video", target.inset.track.id))
            if "[ao]" in filters and target and target.mixer:
                expected.update(("audio", t.id) for t in target.choices("audio"))
            deadline = time.monotonic() + 5
            selected = set()
            while time.monotonic() < deadline:
                time.sleep(.02)
                if not p.seeking and p.time_pos is not None:
                    selected = {(r["type"], r["id"]) for r in p.track_list if r["selected"]}
                    if expected <= selected and (p.lavfi_complex or "") == filters:
                        if target and target.reference:
                            actual = p.time_pos
                            logger.debug("CH target=%s PTS=%s restart=%s", dest, actual, self._restarts)
                            if actual is None or abs(actual - dest) > .001:
                                raise BackendError(f"シーク位置が一致しません。要求 {dest} 秒、実測 {actual} 秒")
                        if disconnecting:
                            p.hr_seek_demuxer_offset = 0
                        return
            logger.warning("CH connection failed: expected=%s selected=%s seeking=%s aid=%s vid=%s",
                           expected, selected, p.seeking, p.aid, p.vid)
            raise BackendError("CHの接続またはシークに失敗しました。")

        vid = plan.display.id if plan.display else None
        aid = plan.audio.id if plan.audio else None
        try:
            if (destination is None and previous is None and not new_graph and (not vid or saved["vid"] == vid)
                    and (not aid or saved["aid"] == aid) and pos >= plan.offset
                    and (not plan.reference or pos < plan.offset + plan.duration)):
                if plan.reference:
                    p.end = plan.absolute(plan.duration)
            else:
                p.pause = True
                configure(plan, new_graph, vid, aid)
            self._plan = plan
        except Exception as exc:
            try:
                configure(previous, old_graph, saved["vid"], saved["aid"])
            except Exception as rollback:
                raise BackendError(f"CHを復元できません。再度開いてください。{rollback}") from exc
            raise BackendError(f"変更を取り消しました。{exc}") from exc
        finally:
            if p.pause != paused:
                p.pause = paused

    def _relative(self, seconds):
        return self._plan.relative(seconds) if self._plan else seconds

    def _absolute(self, seconds):
        return self._plan.absolute(seconds) if self._plan else max(0., seconds)

    def tracks(self) -> dict:
        return {key: getattr(self._player, key) for key in ("aid", "sid", "vid")}

    def restore_tracks(self, tracks: dict):
        logger.debug("restore tracks %s restart=%s", tracks, self._restarts)
        for name, value in tracks.items():
            if value is not None and getattr(self._player, name) != value:
                setattr(self._player, name, value)
                self._selected[name] = value

    def zero_origin(self) -> bool:
        try:
            return not self._untracked_load and self.ready() and self._player.demuxer_start_time == 0
        except Exception:
            return False

    def settled_position(self) -> float | None:
        self.last_settled = None
        try:
            if self.ready() and self._player.seeking is False:
                p = self._player
                if self._selected:
                    if any(getattr(p, k) != v for k, v in self._selected.items()):
                        return None
                    kinds = {"aid": "audio", "vid": "video", "sid": "sub"}
                    active = {(t["type"], t["id"]) for t in p.track_list if t["selected"]}
                    if any((kinds[k], v) not in active for k, v in self._selected.items()
                           if type(v) is int and v > 0):
                        return None
                    self._selected.clear()
                value = p.time_pos
                if (value is not None and self._guard.accepts(value, p.pause, self._plan)
                        and p.seeking is False):
                    self._guard.reset()
                    if logger.isEnabledFor(logging.DEBUG):
                        logger.debug("settled PTS=%s seeking=false restart=%s", value, self._restarts)
                    self.last_settled = self._relative(float(value))
                    return self.last_settled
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
        rows = self._perform("チャプターを取得できません", lambda p: p.chapter_list or [])
        if self._timed:
            rows = self._timed.chapters
        if self._plan and self._plan.reference:
            from mediacraft.chapters.model import SECOND
            ref = self._plan.reference
            result = []
            for row in rows:
                ns = round(row["time"] * SECOND) + self._plan.origin
                if ref.start <= ns < ref.end:
                    result.append(dict(row, time=(ns - ref.start) / SECOND))
            return result
        return rows

    def chapter_context(self, plan):
        from mediacraft.chapters.model import ChapterTimeline, SECOND

        ref = plan.reference
        if (not self.ready() or self._untracked_load or not ref or not self._plan
                or self._plan.reference != ref or self._plan.origin != plan.origin):
            raise BackendError("基準映像の時刻が未確定です。")

        def read(p):
            origin = self._timed.origin if self._timed else round(p.demuxer_start_time * SECOND)
            duration = self._timed.duration if self._timed else p.duration
            rows = self._timed.chapters if self._timed else p.chapter_list or ()
            if origin != plan.origin:
                raise ValueError("再生中に時刻原点が変わりました。")
            timeline = ChapterTimeline(origin, round(duration * SECOND),
                                       ref.start, ref.end - ref.start, ref.index)
            # mpv reports every chapter relative to demuxer-start-time.
            starts = tuple(round(row["time"] * SECOND) + origin for row in rows)
            return timeline, starts

        return self._perform("基準映像の時刻を取得できません", read)

    def current_chapter(self) -> int | None:
        try:
            return self._require_player().chapter
        except Exception:
            return None

    def play(self) -> None:
        self._guard.reset()
        self._perform("再生を開始できませんでした", lambda player: setattr(player, "pause", False))

    def pause(self) -> None:
        self._perform("一時停止できませんでした", lambda player: setattr(player, "pause", True))

    def stop(self) -> None:
        self._guard.reset()

        def stop_player(player: Any) -> None:
            player.pause = True
            player.command("seek", self._absolute(0), "absolute", "exact")

        self._perform("停止できませんでした", stop_player)

    def clear_media(self) -> None:
        self._guard.reset()
        self._requested_id = None
        self._untracked_load = False
        self._perform(
            "動画を閉じられませんでした",
            lambda player: player.command("stop"),
        )

    def seek_absolute(self, seconds: float) -> None:
        if self._timed and self._plan and self._plan.mixer:
            target = self._absolute(seconds)
            anchor = self._audio_anchor if self._audio_anchor is not None else self._plan.offset
            if not anchor <= target < anchor + 8:
                # Limit first_pts padding on long MKVs, as in Composer.
                self._audio_anchor = max(self._plan.offset, int(target) - 1)
                filters = self._channel_graph(self._timed.render(self._plan))
                self._perform("音声の同期に失敗しました", lambda p: setattr(p, "lavfi_complex", filters))
        logger.debug("exact seek target=%s restart=%s", self._absolute(seconds), self._restarts)
        self._seek(self._absolute(seconds), "absolute")

    def seek_relative(self, seconds: float) -> None:
        if self._plan and self._plan.reference:
            return self.seek_absolute(self.position() + seconds)
        self._seek(seconds, "relative")

    def _seek(self, seconds, mode):
        def issue(p):
            self._guard.begin(p, seconds if mode == "absolute" and p.pause else None)
            p.command("seek", seconds, mode, "exact")
        self._perform("シークできませんでした", issue)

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
            player.ab_loop_a = self._absolute(start)
            player.ab_loop_b = self._absolute(end)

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
        logger.debug("frame-step count=%s restart=%s", count, self._restarts)
        mode = "mute" if count > 0 else "seek"

        def issue(p):
            before = p.time_pos
            if before is not None:
                self._guard.step(before, count)
            p.command("frame-step", count, mode)
        self._perform("フレームを移動できませんでした", issue)

    def position(self) -> float:
        return self._relative(self._number_property("time_pos"))

    def duration(self) -> float:
        if self._plan and self._plan.reference:
            return self._plan.duration
        return self._number_property("duration")

    def is_paused(self) -> bool:
        player = self._require_player()
        try:
            return bool(player.pause)
        except Exception:
            return True

    def estimated_frame_number(self) -> int | None:
        if self._plan and self._plan.reference:
            return None
        player = self._require_player()
        try:
            value = player.estimated_frame_number
            return max(0, int(value)) if value is not None else None
        except Exception:
            return None

    def frame_rate(self) -> float:
        if self._plan and self._plan.reference:
            return self._plan.reference.fps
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
        if telemetry.active and level in ("warn", "error", "fatal"):
            # Classify messages without forwarding tags, paths or network URLs.
            topic = next((k for k in ("underrun","underflow","too many packets","cache","decode",
                         "audio","frame","queue","seek","timestamp","buffer","index","edl")
                         if k in message.lower()), "other")
            telemetry.event("mpv.log", level=level, component=component, topic=topic)
        log_method = logger.warning if level in {"warn", "error", "fatal"} else logger.debug
        log_method("mpv[%s]: %s", component, message.rstrip())
