from abc import ABC, abstractmethod
from pathlib import Path


class BackendError(RuntimeError):
    """Raised when the playback backend cannot complete an operation."""


class BackendUnavailableError(BackendError):
    """Raised when libmpv or its Python binding cannot be loaded."""


class PlayerBackend(ABC):
    # Count native seeks, including A-B wraps that do not call the controller.
    seek_count = 0

    def chapters(self) -> list[dict] | None:
        """None while loading, empty for backends without chapters."""
        return []

    def chapter_context(self, plan):
        raise BackendError("基準映像の時刻を取得できません。")

    def current_chapter(self) -> int | None:
        return None

    def media_released(self) -> bool:
        return True

    def channel_info(self):
        """Optional capability. Return track-list and mpv origin, or None."""
        return None

    def apply_channels(self, plan):
        raise BackendError("この再生方式ではマルチCHを利用できません。")

    def video_margins(self) -> tuple[float, float, float, float] | None:
        """Fractions of the output window occupied by left/top/right/bottom bars."""
        return None

    def tracks(self) -> dict:
        return {}

    def restore_tracks(self, tracks: dict):
        pass

    def zero_origin(self) -> bool:
        return False

    def settled_position(self) -> float | None:
        return self.position()

    def ready(self) -> bool:
        return True

    @abstractmethod
    def initialize(self, window_id: int) -> None:
        """Initialize the backend and bind video output to a native window."""

    @abstractmethod
    def load(self, path: Path, *, autoplay: bool = True) -> None:
        """Open a file at its start, optionally leaving playback stopped."""

    @abstractmethod
    def play(self) -> None:
        pass

    @abstractmethod
    def pause(self) -> None:
        pass

    @abstractmethod
    def stop(self) -> None:
        pass

    @abstractmethod
    def clear_media(self) -> None:
        pass

    @abstractmethod
    def seek_absolute(self, seconds: float) -> None:
        pass

    @abstractmethod
    def seek_relative(self, seconds: float) -> None:
        pass

    @abstractmethod
    def set_speed(self, speed: float) -> None:
        pass

    @abstractmethod
    def set_volume(self, volume: int) -> None:
        pass

    @abstractmethod
    def set_mute(self, muted: bool) -> None:
        pass

    @abstractmethod
    def set_ab_loop(self, start: float | None, end: float | None) -> None:
        pass

    @abstractmethod
    def save_screenshot(self, path: Path, include_subtitles: bool = False) -> None:
        pass

    @abstractmethod
    def frame_step(self, count: int) -> None:
        pass

    @abstractmethod
    def position(self) -> float:
        pass

    @abstractmethod
    def duration(self) -> float:
        pass

    @abstractmethod
    def is_paused(self) -> bool:
        pass

    @abstractmethod
    def estimated_frame_number(self) -> int | None:
        pass

    @abstractmethod
    def frame_rate(self) -> float:
        pass

    @abstractmethod
    def has_ended(self) -> bool:
        pass

    @abstractmethod
    def shutdown(self) -> None:
        pass
