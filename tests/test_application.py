from uuid import uuid4
import subprocess
import sys

import pytest
from PySide6.QtCore import QObject, Signal
from PySide6.QtGui import QIcon
from PySide6.QtWidgets import QWidget

from mediacraft.app.application import APP_ICON_PATH
from mediacraft.app.single_instance import SingleInstance, command_line_paths
from mediacraft.app import application
from mediacraft.app.startup_window import StartupWindow


def test_application_icon_contains_all_windows_sizes() -> None:
    icon = QIcon(str(APP_ICON_PATH))

    assert APP_ICON_PATH.is_file()
    assert not icon.isNull()
    assert [size.width() for size in icon.availableSizes()] == [
        16,
        24,
        32,
        48,
        64,
        128,
        256,
    ]


def test_command_line_paths_keeps_existing_files(tmp_path) -> None:
    media_file = tmp_path / "日本語 file.mp4"
    media_file.touch()

    assert command_line_paths(["--ignored", str(media_file)]) == [
        str(media_file.resolve())
    ]


def test_instance_lock_allows_only_one_primary(tmp_path) -> None:
    server_name = f"MediaCraft.Test.{uuid4()}"
    lock_path = tmp_path / "instance.lock"
    primary = SingleInstance(server_name=server_name, lock_path=str(lock_path))
    secondary = SingleInstance(server_name=server_name, lock_path=str(lock_path))

    if not primary.acquire_or_notify([]):
        pytest.skip("この実行環境ではQtローカルIPCを作成できません")
    assert not secondary._lock.tryLock(0)
    primary.close()
    assert secondary.acquire_or_notify([])
    secondary.close()


def test_startup_imports_do_not_load_media_libraries():
    result = subprocess.run(
        [sys.executable, "-c", "import sys; import mediacraft.app.application; "
         "assert 'mediacraft.ui.main_window' not in sys.modules; "
         "import mediacraft.ui.main_window; "
         "assert 'av' not in sys.modules; assert 'mpv' not in sys.modules"],
        capture_output=True, text=True, timeout=30,
    )
    assert result.returncode == 0, result.stderr


@pytest.fixture
def startup_environment(qapp, qtbot, monkeypatch):
    class FakeInstance(QObject):
        paths_received = Signal(list)
        primary = True
        closed = False

        def acquire_or_notify(self, paths):
            self.paths = paths
            return self.primary

        def close(self):
            self.closed = True

    instance = FakeInstance()
    monkeypatch.setattr(application, "create_application", lambda _argv: qapp)
    monkeypatch.setattr(application, "configure_logging", lambda: None)
    monkeypatch.setattr(application, "install_exception_hook", lambda: None)
    monkeypatch.setattr(application, "SingleInstance", lambda _app: instance)
    return instance


def test_startup_paints_before_building_main_and_keeps_received_files(
    qapp, qtbot, monkeypatch, tmp_path, startup_environment
):
    first = tmp_path / "first.mp4"
    first.touch()
    extra = str(tmp_path / "extra.mp4")
    received = []
    window = QWidget()
    window.open_paths_from_shell = lambda paths: received.append(list(paths))
    qtbot.addWidget(window)

    def create_window():
        startup = next(w for w in qapp.topLevelWidgets() if isinstance(w, StartupWindow))
        qtbot.addWidget(startup)
        assert startup.isVisible() and startup._painted
        startup_environment.paths_received.emit([extra])
        return window

    def event_loop():
        qtbot.waitUntil(lambda: bool(received))
        startup_environment.paths_received.emit(["later.mp4"])
        return 0

    monkeypatch.setattr(application, "_create_main_window", create_window)
    monkeypatch.setattr(qapp, "exec", event_loop)
    assert application.run(["MediaCraft", str(first)]) == 0
    assert received == [[str(first.resolve()), extra], ["later.mp4"]]
    assert window.isVisible() and startup_environment.closed
    assert not any(isinstance(w, StartupWindow) and w.isVisible() for w in qapp.topLevelWidgets())


def test_secondary_instance_does_not_create_startup_or_main_window(
    monkeypatch, startup_environment
):
    startup_environment.primary = False

    def unexpected():
        pytest.fail("secondary instance must only forward paths")

    monkeypatch.setattr(application, "StartupWindow", unexpected)
    monkeypatch.setattr(application, "_create_main_window", unexpected)
    assert application.run(["MediaCraft"]) == 0


def test_startup_failure_reports_error_and_exits(
    qapp, qtbot, monkeypatch, startup_environment
):
    errors, exits = [], []

    def fail():
        raise RuntimeError("test failure")

    def event_loop():
        qtbot.waitUntil(lambda: bool(exits))
        return exits[0]

    monkeypatch.setattr(application, "_create_main_window", fail)
    monkeypatch.setattr("PySide6.QtWidgets.QMessageBox.critical", lambda *args: errors.append(args))
    monkeypatch.setattr(qapp, "exit", exits.append)
    monkeypatch.setattr(qapp, "exec", event_loop)
    assert application.run(["MediaCraft"]) == 1
    assert len(errors) == 1 and startup_environment.closed
    assert not any(isinstance(w, StartupWindow) and w.isVisible() for w in qapp.topLevelWidgets())
