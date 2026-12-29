"""Opt-in process-local event sink. Never export user paths or media data."""
from functools import wraps
from time import perf_counter as monotonic

active = None


def event(name, **data):
    if sink := active:
        sink.event(name, **data)


def trace(name, *, path_arg=None):
    def wrap(fn):
        @wraps(fn)
        def run(*args, **kwargs):
            sink = active
            if sink is None:
                return fn(*args, **kwargs)
            owner = args[0] if args else None
            path = args[path_arg] if path_arg is not None and len(args) > path_arg else getattr(owner, "path", None)
            token = sink.begin(name, path)
            status = "finished"
            try:
                return fn(*args, **kwargs)
            except Exception as exc:
                status = "cancelled" if isinstance(exc, InterruptedError) else type(exc).__name__
                raise
            finally:
                cancelled = getattr(owner, "_cancelled", None)
                if hasattr(cancelled, "is_set") and cancelled.is_set():
                    status = "cancelled"
                sink.finish(token, status, monotonic())
        return run
    return wrap
