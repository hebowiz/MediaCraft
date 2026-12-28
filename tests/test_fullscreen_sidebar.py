import pytest
from PySide6.QtCore import QPoint, QSettings, Qt
from PySide6.QtGui import QContextMenuEvent
from PySide6.QtWidgets import QApplication

from conftest import FakeBackend
from mediacraft.player.player_backend import BackendError
from mediacraft.ui.main_window import MainWindow

LEFT = Qt.MouseButton.LeftButton


@pytest.fixture
def fullscreen(qtbot, tmp_path, monkeypatch):
    monkeypatch.setattr("mediacraft.app.settings.QSettings",
                        lambda: QSettings(str(tmp_path / "sidebar.ini"), QSettings.Format.IniFormat))
    backend = FakeBackend()
    backend.chapters = lambda: [{"title": "開始", "time": 0}, {"title": "後半", "time": 60}]
    window = MainWindow(backend)
    qtbot.addWidget(window)
    window.show()
    qtbot.waitUntil(lambda: backend.initialized)
    paths = [tmp_path / name for name in ("first.mp4", "second.mp4", "third.mp4")]
    for path in paths:
        path.touch()
    window._add_paths([str(p) for p in paths], play_first=True)
    window._controller.refresh()
    window._set_playlist_visible(True)
    window.toggle_fullscreen()
    qtbot.waitUntil(window._fullscreen_overlay.isVisible)
    window.playlist_action.trigger()
    qtbot.waitUntil(window.sidebar.isVisible)
    yield window, backend, paths
    window.close()


def double_click(qtbot, listing, index):
    pos = listing.visualItemRect(listing.item(index)).center()
    qtbot.mouseClick(listing.viewport(), LEFT, pos=pos)
    qtbot.mouseDClick(listing.viewport(), LEFT, pos=pos)


def test_video_menu_and_native_video_geometry(fullscreen, qtbot):
    window, backend, _ = fullscreen
    video = window.video_widget
    panel = window._sidebar_overlay
    bar = window._fullscreen_overlay
    assert panel.isWindow() and window.sidebar.window() is panel
    assert 0.8 < panel.windowOpacity() < 1
    assert panel.geometry().right() == window.mapToGlobal(window.rect().topRight()).x()
    assert panel.geometry().top() == window.mapToGlobal(QPoint()).y()
    assert panel.geometry().bottom() < bar.geometry().top()
    geometry = video.size(), video.mapToGlobal(QPoint()), video.winId()
    for visible in (False, True):
        pos = video.rect().center()
        event = QContextMenuEvent(QContextMenuEvent.Reason.Mouse, pos, video.mapToGlobal(pos))
        QApplication.sendEvent(video, event)
        qtbot.waitUntil(window._video_menu.isVisible)
        label = "表示" if visible else "非表示"
        assert window._panel_menu_action.text() == "プレイリスト／チャプター欄を" + label
        qtbot.mouseClick(window._video_menu, LEFT,
                         pos=window._video_menu.actionGeometry(window._panel_menu_action).center())
        qtbot.waitUntil(lambda: window.sidebar.isVisible() == visible)
        assert (video.size(), video.mapToGlobal(QPoint()), video.winId()) == geometry
        assert window.isFullScreen() and not backend.paused


def test_playlist_activates_only_after_ready(fullscreen, qtbot):
    window, backend, paths = fullscreen
    listing = window.playlist_panel.list_widget
    qtbot.mouseClick(listing.viewport(), LEFT, pos=listing.visualItemRect(listing.item(1)).center())
    assert window.sidebar.isVisible() and backend.loaded_path == paths[0]
    backend.ready = lambda: False
    double_click(qtbot, listing, 1)
    assert backend.loaded_path == paths[1]
    qtbot.wait(150)
    assert window.sidebar.isVisible()
    backend.ready = lambda: True
    qtbot.waitUntil(lambda: not window.sidebar.isVisible())
    assert window.isFullScreen() and not backend.paused
    assert window._overlay_hide_timer.isActive()


def test_failure_and_fallback_keep_panel(fullscreen, qtbot):
    window, backend, paths = fullscreen
    backend.fail_load_paths.add(paths[1])
    double_click(qtbot, window.playlist_panel.list_widget, 1)
    qtbot.waitUntil(lambda: backend.loaded_path == paths[2])
    qtbot.wait(120)
    assert window.sidebar.isVisible() and not window._panel_navigation.isActive()


def test_selection_reordering_and_deletion_keep_panel(fullscreen, qtbot):
    window, backend, paths = fullscreen
    playlist = window._playlist_controller
    playlist.reorder(paths[::-1])
    playlist.remove_indices([2])
    assert backend.loaded_path == paths[1] and backend.paused
    window._append_playlist_from_drop([str(paths[0])])
    window.sidebar.setCurrentIndex(1)
    window.sidebar.setCurrentIndex(0)
    qtbot.wait(120)
    assert window.sidebar.isVisible() and not window._panel_navigation.isActive()


def test_chapter_seek_waits_for_position_and_preserves_pause(fullscreen, qtbot):
    window, backend, _ = fullscreen
    window._controller.toggle_play_pause()
    window.sidebar.setCurrentIndex(1)
    listing = window.chapter_panel.listing
    backend.settled_position = lambda: None
    double_click(qtbot, listing, 1)
    qtbot.wait(130)
    assert backend.position() == 60 and window.sidebar.isVisible()
    backend.settled_position = backend.position
    qtbot.waitUntil(lambda: not window.sidebar.isVisible())
    assert window.isFullScreen() and backend.paused


def test_seek_error_or_context_jump_does_not_close(fullscreen, qtbot):
    window, backend, _ = fullscreen
    window.sidebar.setCurrentIndex(1)
    window.chapters.jump(1)  # same action as the seek bar context menu
    assert backend.position() == 60

    def reject(seconds):
        raise BackendError("seek failed")

    backend.seek_absolute = reject
    double_click(qtbot, window.chapter_panel.listing, 0)
    qtbot.wait(120)
    assert window.sidebar.isVisible() and not window._panel_navigation.isActive()


def test_repeated_transitions_preserve_panel_state(fullscreen, qtbot):
    window, backend, _ = fullscreen
    window.leave_fullscreen()
    window._content_splitter.setSizes([680, 340])
    qtbot.wait(60)
    listing = window.playlist_panel.list_widget
    listing.setCurrentRow(1)
    window.sidebar.setCurrentIndex(1)
    window.chapter_panel.listing.setCurrentRow(1)
    normal_width = window.sidebar.width()
    backend.current_position = 20
    for _ in range(4):
        window.toggle_fullscreen()
        qtbot.waitUntil(window._fullscreen_overlay.isVisible)
        assert not window.sidebar.isVisible()
        qtbot.keyClick(window, Qt.Key.Key_L, Qt.KeyboardModifier.ControlModifier)
        qtbot.waitUntil(window.sidebar.isVisible)
        assert window.sidebar.width() == normal_width
        assert window.sidebar.currentIndex() == 1
        window.leave_fullscreen()
        qtbot.waitUntil(lambda: window.sidebar.window() is window and window.sidebar.isVisible())
        assert window._content_splitter.count() == 2
        assert window._content_splitter.widget(1) is window.sidebar
        assert window.sidebar.width() == normal_width
        assert listing.currentRow() == 1 and window.chapter_panel.listing.currentRow() == 1
        assert backend.position() == 20 and not backend.paused


def test_sidebar_idle_and_shortcut_focus(fullscreen, qtbot):
    window, backend, _ = fullscreen
    window._overlay_hide_timer.start(50)
    qtbot.waitUntil(lambda: not window._fullscreen_overlay.isVisible())
    assert window.sidebar.isVisible() and window.cursor().shape() != Qt.CursorShape.BlankCursor
    listing = window.playlist_panel.list_widget
    qtbot.mouseClick(listing.viewport(), LEFT, pos=listing.visualItemRect(listing.item(1)).center())
    qtbot.keyClick(listing, Qt.Key.Key_L, Qt.KeyboardModifier.ControlModifier)
    qtbot.waitUntil(lambda: not window.sidebar.isVisible())
    qtbot.waitUntil(lambda: window.cursor().shape() == Qt.CursorShape.BlankCursor)
    assert window.isFullScreen() and not backend.paused


def test_reopening_cancels_previous_pending_close(fullscreen, qtbot):
    window, backend, _ = fullscreen
    backend.ready = lambda: False
    window.playlist_panel.play_requested.emit(1)
    assert window._panel_navigation.isActive()
    window.playlist_action.trigger()
    window.playlist_action.trigger()
    backend.ready = lambda: True
    qtbot.wait(120)
    assert window.sidebar.isVisible()


def test_normal_mode_video_menu_and_fullscreen_exit_settings(fullscreen, qtbot):
    window, _, _ = fullscreen
    window.leave_fullscreen()
    video = window.video_widget
    video.menu_requested.emit(video.mapToGlobal(video.rect().center()))
    qtbot.waitUntil(window._video_menu.isVisible)
    qtbot.mouseClick(window._video_menu, LEFT,
                     pos=window._video_menu.actionGeometry(window._panel_menu_action).center())
    assert not window.sidebar.isVisible()
    normal = window._content_splitter.saveState()
    window.toggle_fullscreen()
    assert not window._playlist_was_visible
    window.playlist_action.trigger()
    assert window.sidebar.isVisible()
    window._save_settings()
    assert not window._settings.playlist_visible()
    assert window._settings.playlist_splitter_state() == normal
    window.leave_fullscreen()
    assert not window.sidebar.isVisible()


def test_external_restore_removes_both_overlays(fullscreen, qtbot):
    window, _, _ = fullscreen
    window.showNormal()
    qtbot.waitUntil(lambda: not window._sidebar_overlay.isVisible())
    assert not window._fullscreen_overlay.isVisible()
    assert window.sidebar.parentWidget() is window._content_splitter
    assert window.playlist_action.isChecked()
    assert window.control_bar.parentWidget() is window.centralWidget()


def test_maximized_window_is_restored(fullscreen, qtbot):
    window, _, _ = fullscreen
    window.leave_fullscreen()
    window.showMaximized()
    qtbot.waitUntil(window.isMaximized)
    window.toggle_fullscreen()
    qtbot.waitUntil(window._fullscreen_overlay.isVisible)
    window.leave_fullscreen()
    qtbot.waitUntil(window.isMaximized)
    assert window.sidebar.isVisible()
