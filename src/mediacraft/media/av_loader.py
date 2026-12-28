from threading import Lock
from types import ModuleType


_lock = Lock()
_av: ModuleType | None = None


def uses_sample_timing(stream) -> bool:
    """Encoder delay or padding can move the first or last audible sample."""
    return stream.type == "audio" and stream.codec_context.name in ("opus", "aac", "mp3float", "mp3")


def load_av() -> ModuleType:
    """Serialize the first PyAV/Cython import across metadata and image workers."""
    global _av
    with _lock:
        if _av is None:
            import av

            _av = av
        return _av
