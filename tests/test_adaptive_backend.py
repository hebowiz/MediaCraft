from pathlib import Path

import pytest

from conftest import FakeBackend
from mediacraft.player.adaptive_backend import AdaptiveBackend
from mediacraft.player.player_backend import BackendError


@pytest.fixture
def backends(monkeypatch):
    mpv, windows = FakeBackend(), FakeBackend()
    monkeypatch.setattr("mediacraft.player.adaptive_backend.MpvBackend", lambda: mpv)
    monkeypatch.setattr(
        "mediacraft.player.adaptive_backend.WindowsMediaBackend", lambda _factory: windows
    )
    monkeypatch.setattr(
        "mediacraft.player.adaptive_backend.is_amv4", lambda path: path.suffix == ".avi"
    )
    return AdaptiveBackend(lambda: None), mpv, windows


def test_empty_startup_and_settings_do_not_initialize_native_players(backends):
    backend, mpv, windows = backends
    backend.initialize(123)
    backend.set_volume(42)
    backend.set_mute(True)
    backend.set_speed(1.5)
    backend.clear_media()
    backend.set_ab_loop(None, None)

    assert not mpv.initialized and not windows.initialized
    assert mpv.volume == 100
    assert not mpv.clear_called
    backend.load(Path("first.mp4"))
    assert mpv.initialized and not windows.initialized
    assert (mpv.volume, mpv.muted, mpv.speed) == (42, True, 1.5)


def test_amv4_first_load_and_backend_switching(backends, monkeypatch):
    backend, mpv, windows = backends
    backend.initialize(123)
    backend.set_volume(30)
    backend.load(Path("first.avi"))
    assert windows.initialized and not mpv.initialized
    assert not mpv.clear_called
    backend.load(Path("second.mp4"))
    assert windows.clear_called and mpv.initialized
    assert mpv.volume == 30

    def unexpected_initialize(_window_id):
        pytest.fail("already initialized backend must be reused")

    monkeypatch.setattr(windows, "initialize", unexpected_initialize)
    backend.set_volume(60)
    backend.load(Path("third.avi"))
    assert mpv.clear_called and windows.volume == 60
    backend.shutdown()
    assert mpv.shutdown_called and windows.shutdown_called


def test_failed_first_initialization_can_be_retried(backends, monkeypatch):
    backend, mpv, windows = backends
    backend.initialize(123)
    initialize = mpv.initialize

    def fail(_window_id):
        raise BackendError("initialization failed")

    monkeypatch.setattr(mpv, "initialize", fail)
    with pytest.raises(BackendError, match="initialization failed"):
        backend.load(Path("first.mp4"))
    assert mpv.loaded_path is None
    monkeypatch.setattr(mpv, "initialize", initialize)
    backend.load(Path("first.mp4"))
    assert mpv.initialized and mpv.loaded_path == Path("first.mp4")
    assert not windows.initialized


@pytest.mark.parametrize("suffix", [".mp4", ".avi"])
def test_stopped_load_is_forwarded_to_selected_backend(backends, suffix):
    backend, mpv, windows = backends
    backend.initialize(123)
    backend.load(Path("first" + suffix), autoplay=False)
    active = windows if suffix == ".avi" else mpv
    assert active.loaded_path == Path("first" + suffix)
    assert active.paused and active.current_position == 0
