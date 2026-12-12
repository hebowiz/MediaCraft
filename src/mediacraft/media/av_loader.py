from threading import Lock
from types import ModuleType


_lock = Lock()
_av: ModuleType | None = None


def load_av() -> ModuleType:
    """Serialize the first PyAV/Cython import across metadata and image workers."""
    global _av
    with _lock:
        if _av is None:
            import av

            _av = av
        return _av
