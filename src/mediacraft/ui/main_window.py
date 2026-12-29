import logging
from pathlib import Path
from time import monotonic

from PySide6.QtCore import QEvent, QObject, QPoint, QSignalBlocker, QTimer, Qt
from PySide6.QtGui import (
    QAction,
    QCloseEvent,
    QDragEnterEvent,
    QDropEvent,
    QImage,
    QKeySequence,
    QMoveEvent,
    QResizeEvent,
    QShortcut,
    QShowEvent,
)
from PySide6.QtWidgets import (
    QApplication,
    QDialog,
    QFileDialog,
    QMainWindow,
    QSplitter,
    QTabWidget,
    QMenu,
    QLineEdit,
    QToolTip,
    QVBoxLayout,
    QWidget,
)

from mediacraft.app.settings import AppSettings
from mediacraft.chapters.controller import ChapterController
from mediacraft.player.channel_controller import ChannelController
from mediacraft.ui.chapter_panel import ChapterPanel
from mediacraft.frame.frame_controller import FrameController
from mediacraft.frame.media_probe import MediaProbe
from mediacraft.media.audio_metadata import AudioMetadata, AudioMetadataProbe
from mediacraft.player.adaptive_backend import AdaptiveBackend
from mediacraft.player.player_backend import BackendError, PlayerBackend
from mediacraft.player.player_controller import PlayerController
from mediacraft.player.playback_state import PlaybackState
from mediacraft.playlist.playlist_controller import PlaylistController
from mediacraft.playlist.metadata_probe import PlaylistMetadataProbe
from mediacraft.repeat.ab_repeat_controller import ABRepeatController
from mediacraft.screenshot.file_naming import build_screenshot_path
from mediacraft.thumbnail.thumbnail_provider import ThumbnailProvider
from mediacraft.ui.control_bar import ControlBar
from mediacraft.ui.fullscreen_overlay import FullscreenOverlay, FullscreenSidebar
from mediacraft.ui.playlist_panel import PlaylistPanel
from mediacraft.ui.settings_dialog import SettingsDialog
from mediacraft.ui.shortcut_dialog import ShortcutDialog, ShortcutHelpEntry
from mediacraft.ui.thumbnail_preview import ThumbnailPreview
from mediacraft.ui.toast_notification import ToastNotification
from mediacraft.ui.video_widget import VideoWidget
from mediacraft.utils.drop_paths import local_drop_paths

logger = logging.getLogger(__name__)


class MainWindow(QMainWindow):
    VIDEO_EXTENSIONS = {
        ".mp4", ".mkv", ".avi", ".mov", ".wmv", ".webm", ".mpeg", ".mpg",
        ".mts", ".m2ts", ".ts", ".flv",
    }
    AUDIO_EXTENSIONS = {
        ".mp3", ".m4a", ".aac", ".wav", ".flac", ".ogg", ".opus", ".wma",
        ".aif", ".aiff",
    }
    MEDIA_EXTENSIONS = VIDEO_EXTENSIONS | AUDIO_EXTENSIONS
    MEDIA_FILTER = (
        "メディアファイル (*.mp4 *.mkv *.avi *.mov *.wmv *.webm *.mpeg *.mpg "
        "*.mts *.m2ts *.ts *.flv *.mp3 *.m4a *.aac *.wav *.flac *.ogg *.opus "
        "*.wma *.aif *.aiff);;動画ファイル (*.mp4 *.mkv *.avi *.mov *.wmv "
        "*.webm *.mpeg *.mpg *.mts *.m2ts *.ts *.flv);;音声ファイル (*.mp3 "
        "*.m4a *.aac *.wav *.flac *.ogg *.opus *.wma *.aif *.aiff);;"
        "すべてのファイル (*)"
    )

    def __init__(self, backend: PlayerBackend | None = None, *, preview=None) -> None:
        super().__init__()
        self.preview = preview
        self.diagnostics_dialog = None
        self.composer = None
        self.outputs = None
        self.setWindowTitle("MediaCraft")
        self.setAcceptDrops(True)
        self.resize(1100, 700)
        self.setMinimumSize(720, 480)

        self._settings = AppSettings()
        self.video_widget = VideoWidget()
        selected_backend = backend or AdaptiveBackend(self.video_widget.windows_media_control)
        self._controller = PlayerController(selected_backend, self)
        self._frame_controller = FrameController(self._controller, self)
        self._playlist_controller = PlaylistController(self)
        self._ab_repeat_controller = ABRepeatController(self._controller, self)
        self._playlist_metadata_probe = PlaylistMetadataProbe(self)
        self._media_probe = MediaProbe(self)
        self._audio_metadata_probe = AudioMetadataProbe(self)
        self._thumbnail_provider = ThumbnailProvider(self)
        self._player_initialized = False
        self._playback_active = False
        self._audio_mode = False
        self._shortcuts: list[QShortcut] = []
        self._shortcut_by_key: dict[str, QShortcut] = {}
        self._shortcut_help_entries: list[ShortcutHelpEntry] = []
        self._playlist_was_visible = True
        self._thumbnail_hover_time = 0.0
        self._thumbnail_hover_position: QPoint | None = None
        self._thumbnail_request_key: int | None = None
        self._media_fps = 0.0
        self._media_variable_rate: bool | None = None
        self._pending_shell_paths: list[str] = []
        self._thumbnail_preload_enabled = self._settings.thumbnail_preload_enabled()

        self.control_bar = ControlBar(preview=preview is not None)
        self.playlist_panel = PlaylistPanel()
        self.chapter_panel = ChapterPanel()
        self.sidebar = QTabWidget()
        self.sidebar.setMinimumWidth(260)
        self.sidebar.addTab(self.playlist_panel, "プレイリスト")
        self.sidebar.addTab(self.chapter_panel, "チャプター")
        self.channels = ChannelController(self)
        self.chapters = ChapterController(self)
        self._playlist_controller.allow_change = self.chapters.allow_change
        slider = self.control_bar.seek_slider
        slider.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        slider.customContextMenuRequested.connect(self._chapter_menu)

        self._content_splitter = QSplitter(Qt.Orientation.Horizontal)
        self._content_splitter.setChildrenCollapsible(False)
        self._content_splitter.addWidget(self.video_widget)
        self._content_splitter.addWidget(self.sidebar)
        self._content_splitter.setStretchFactor(0, 1)
        self._content_splitter.setStretchFactor(1, 0)
        self._content_splitter.setSizes([820, 280])

        central = QWidget()
        self._main_layout = QVBoxLayout(central)
        self._main_layout.setContentsMargins(0, 0, 0, 0)
        self._main_layout.setSpacing(0)
        self._main_layout.addWidget(self._content_splitter, 1)
        self._main_layout.addWidget(self.control_bar)
        self.setCentralWidget(central)

        self._fullscreen_overlay = FullscreenOverlay(self)
        self._sidebar_overlay = FullscreenSidebar(self)
        self._normal_splitter_state = None
        self._was_maximized = False
        self._panel_navigation = QTimer(self)
        self._panel_navigation.setInterval(50)
        self._panel_navigation.timeout.connect(self._check_panel_navigation)
        self._panel_target: float | None = None
        self._panel_started = 0.0
        self._toast = ToastNotification(self)
        self._thumbnail_preview = ThumbnailPreview()
        self._thumbnail_timer = QTimer(self)
        self._thumbnail_timer.setSingleShot(True)
        self._thumbnail_timer.setInterval(50)
        self._thumbnail_timer.timeout.connect(self._request_thumbnail)
        self._overlay_hide_timer = QTimer(self)
        self._overlay_hide_timer.setSingleShot(True)
        self._overlay_hide_timer.setInterval(2000)
        self._overlay_hide_timer.timeout.connect(self._hide_fullscreen_overlay)
        self._shell_open_timer = QTimer(self)
        self._shell_open_timer.setSingleShot(True)
        self._shell_open_timer.setInterval(150)
        self._shell_open_timer.timeout.connect(self._apply_shell_paths)

        app = QApplication.instance()
        if app is not None:
            app.installEventFilter(self)

        self._create_menu()
        self._connect_signals()
        self._create_shortcuts()
        self._restore_settings()
        self.statusBar().showMessage(
            "ファイルを開くか、動画・音声ファイルをドロップしてください。"
        )

    def showEvent(self, event: QShowEvent) -> None:
        super().showEvent(event)
        if not self._player_initialized:
            QTimer.singleShot(0, self._initialize_player)

    def closeEvent(self, event: QCloseEvent) -> None:
        if self.composer and not self.composer.request_close():
            event.ignore()
            return
        if not self.chapters.allow_change(self.close):
            event.ignore()
            if self.channels.busy:
                self.channels.close_requested = True
            if self.chapters.session:
                self.statusBar().showMessage("保存中です。完了までお待ちください。")
            return
        if self.outputs and self.outputs.workers:
            event.ignore()
            if not self.outputs.closing:
                self.outputs.drained.connect(self.close, Qt.ConnectionType.QueuedConnection)
                self.outputs.shutdown()
            return
        if self.diagnostics_dialog:
            self.diagnostics_dialog.close()
        self.channels.reset()
        self.chapters.generation += 1
        self.chapters.scan.set()
        self.chapters.pool.clear()
        app = QApplication.instance()
        if app is not None:
            app.removeEventFilter(self)
        self._overlay_hide_timer.stop()
        self._shell_open_timer.stop()
        self._thumbnail_timer.stop()
        self._thumbnail_preview.close()
        self._panel_navigation.stop()
        self._sidebar_overlay.hide()
        self._fullscreen_overlay.hide()
        self._set_fullscreen_cursor_hidden(False)
        self._toast.stop()
        self._save_settings()
        self._media_probe.shutdown()
        self._audio_metadata_probe.shutdown()
        self._thumbnail_provider.shutdown()
        self._playlist_metadata_probe.shutdown()
        self._controller.shutdown()
        event.accept()

    def resizeEvent(self, event: QResizeEvent) -> None:
        super().resizeEvent(event)
        self._position_overlays()

    def moveEvent(self, event: QMoveEvent) -> None:
        super().moveEvent(event)
        self._position_overlays()

    def changeEvent(self, event: QEvent) -> None:
        super().changeEvent(event)
        if event.type() == QEvent.Type.WindowStateChange:
            # Wait for any intermediate states during showFullScreen to settle.
            QTimer.singleShot(0, self, self._restore_if_windowed)

    def _restore_if_windowed(self) -> None:
        if not self.isMinimized() and not self.isFullScreen() and self._normal_splitter_state is not None:
            self._leave_fullscreen()

    def _display_scale_changed(self) -> None:
        if self.isFullScreen() and not self.isMinimized():
            self.video_widget.sync_native_size()
            self._position_overlays()

    def _position_overlays(self) -> None:
        if self.isFullScreen() and not self.isMinimized():
            self._fullscreen_overlay.update_position(self)
            if self._sidebar_overlay.isVisible():
                self._sidebar_overlay.update_position(self, self._fullscreen_overlay.height())

    def dragEnterEvent(self, event: QDragEnterEvent) -> None:
        if local_drop_paths(event.mimeData()):
            event.acceptProposedAction()
            return
        super().dragEnterEvent(event)

    def dropEvent(self, event: QDropEvent) -> None:
        paths = local_drop_paths(event.mimeData())
        if paths:
            self._replace_playlist_from_drop(paths)
            event.acceptProposedAction()
            return
        super().dropEvent(event)

    def eventFilter(self, watched: QObject, event: QEvent) -> bool:
        pip = self.channels.pip
        if pip and (watched is self.video_widget or pip.handle) and pip.event(watched, event):
            return True
        if (event.type() == QEvent.Type.ShortcutOverride
                and ((isinstance(watched, QLineEdit) and not watched.isReadOnly())
                     or (isinstance(watched, QWidget) and self.channels.dialog
                         and watched.window() is self.channels.dialog))):
            event.accept()
            return True
        if watched is self and event.type() == QEvent.Type.DevicePixelRatioChange:
            QTimer.singleShot(0, self, self._display_scale_changed)
        if watched is self._sidebar_overlay and event.type() == QEvent.Type.Close:
            self._set_playlist_visible(False)
        mouse_events = {
            QEvent.Type.MouseMove,
            QEvent.Type.MouseButtonPress,
            QEvent.Type.MouseButtonDblClick,
            QEvent.Type.Wheel,
        }
        if (self.isFullScreen() and event.type() in mouse_events
                and (not pip or (not pip.handle and isinstance(watched, QWidget)))
                and not self.chapters.session and not QApplication.activeModalWidget()):
            if isinstance(watched, QWidget) and watched.window() is self._sidebar_overlay:
                if event.type() in (QEvent.Type.MouseButtonPress, QEvent.Type.Wheel):
                    self._panel_navigation.stop()
            else:
                self._show_fullscreen_overlay()
        return super().eventFilter(watched, event)

    def open_files(self) -> None:
        paths, _ = QFileDialog.getOpenFileNames(
            self,
            "ファイルを開く",
            self._settings.last_directory(),
            self.MEDIA_FILTER,
        )
        if paths:
            self._add_paths(paths, play_first=True, replace=True)

    def add_files(self) -> None:
        paths, _ = QFileDialog.getOpenFileNames(
            self,
            "動画・音声ファイルをプレイリストへ追加",
            self._settings.last_directory(),
            self.MEDIA_FILTER,
        )
        if paths:
            self._add_paths(paths, play_first=self._controller.current_file is None)

    def add_folder(self) -> None:
        path = QFileDialog.getExistingDirectory(
            self,
            "メディアを含むフォルダをプレイリストへ追加",
            self._settings.last_directory(),
        )
        if path:
            self._add_paths([path], play_first=self._controller.current_file is None)

    def take_screenshot(self) -> None:
        media_path = self._controller.current_file
        if media_path is None:
            return
        if self._audio_mode:
            self.statusBar().showMessage(
                "音声ファイルではスクリーンショットを保存できません。", 3000
            )
            return
        directory_text = self._settings.screenshot_directory()
        directory = Path(directory_text) if directory_text else media_path.parent / "MediaCraft"
        try:
            directory.mkdir(parents=True, exist_ok=True)
            output_path = build_screenshot_path(
                directory,
                media_path,
                self._controller.frame_number,
                self._settings.screenshot_format(),
            )
        except (OSError, ValueError) as exc:
            self._show_error(f"スクリーンショットの保存先を準備できませんでした: {exc}")
            return

        if not self._controller.save_screenshot(output_path, include_subtitles=False):
            return
        logger.info("Screenshot requested: %s", output_path)
        self._show_toast(f"スクリーンショットを保存しました\n{output_path.name}")

    def toggle_fullscreen(self) -> None:
        if self.isFullScreen():
            self._leave_fullscreen()
        else:
            self._enter_fullscreen()

    def leave_fullscreen(self) -> None:
        if self.isFullScreen():
            self._leave_fullscreen()

    def _enter_fullscreen(self) -> None:
        self._playlist_was_visible = self.sidebar.isVisible()
        self._was_maximized = self.isMaximized()
        self._normal_splitter_state = self._content_splitter.saveState()
        self.playlist_action.setChecked(False)
        self._sidebar_overlay.attach(self.sidebar)
        self._main_layout.removeWidget(self.control_bar)
        self._fullscreen_overlay.attach_control_bar(self.control_bar)
        self.menuBar().hide()
        self.statusBar().hide()
        self.showFullScreen()
        self.control_bar.set_fullscreen(True)
        QTimer.singleShot(0, self._show_fullscreen_overlay)

    def _leave_fullscreen(self) -> None:
        self._overlay_hide_timer.stop()
        self._panel_navigation.stop()
        self._sidebar_overlay.hide()
        self._content_splitter.addWidget(self.sidebar)
        if self._normal_splitter_state is not None:
            self._content_splitter.restoreState(self._normal_splitter_state)
        self._normal_splitter_state = None
        self._fullscreen_overlay.hide()
        self._set_fullscreen_cursor_hidden(False)
        control_bar = self._fullscreen_overlay.detach_control_bar()
        if control_bar is not None:
            self._main_layout.addWidget(control_bar)
        self.menuBar().show()
        self.statusBar().show()
        if self.isFullScreen():
            if self._was_maximized:
                self.showMaximized()
            else:
                self.showNormal()
        self._set_playlist_visible(self._playlist_was_visible)
        self.control_bar.set_fullscreen(False)

    def _show_fullscreen_overlay(self) -> None:
        if self.channels.pip and self.channels.pip.handle:
            return
        if not self.isFullScreen() or not self._fullscreen_overlay.isEnabled() or QApplication.activeModalWidget():
            return
        self._set_fullscreen_cursor_hidden(False)
        self._position_overlays()
        self._fullscreen_overlay.show()
        self._fullscreen_overlay.raise_()
        if self._playback_active:
            self._overlay_hide_timer.start()
        else:
            self._overlay_hide_timer.stop()

    def _hide_fullscreen_overlay(self) -> None:
        if self.channels.pip and self.channels.pip.handle:
            return
        if QApplication.activeModalWidget() or QApplication.activePopupWidget():
            self._overlay_hide_timer.start()
            return
        if self.isFullScreen() and self._playback_active:
            self._fullscreen_overlay.hide()
            if self.channels.pip and self.channels.pip.hover:
                return
            self._set_fullscreen_cursor_hidden(not self._sidebar_overlay.isVisible()
                                               and not (self.channels.dialog and self.channels.dialog.isVisible()))

    def _on_playback_changed(self, playing: bool) -> None:
        self._playback_active = playing
        if not self.isFullScreen():
            return
        if playing:
            self._overlay_hide_timer.start()
        else:
            self._show_fullscreen_overlay()

    def _initialize_player(self) -> None:
        if self._player_initialized:
            return
        self._player_initialized = self._controller.initialize(int(self.video_widget.winId()))
        if self._player_initialized:
            self.statusBar().showMessage("ファイルを開くか、ここにドロップしてください。", 3000)
            if self._pending_shell_paths:
                self._shell_open_timer.start()

    def open_paths_from_shell(self, paths: list[str]) -> None:
        if self.chapters.session:
            self.statusBar().showMessage("保存中はファイルを開けません。", 3000)
            return
        supported_paths = [
            str(path)
            for value in paths
            if (path := Path(value).expanduser().resolve()).is_file()
            and path.suffix.lower() in self.MEDIA_EXTENSIONS
        ]
        if self.isMinimized():
            self.showNormal()
        else:
            self.show()
        self.raise_()
        self.activateWindow()
        for path in supported_paths:
            if path not in self._pending_shell_paths:
                self._pending_shell_paths.append(path)
        if supported_paths:
            self._shell_open_timer.start()

    def _apply_shell_paths(self) -> None:
        if self.chapters.session:
            self._pending_shell_paths.clear()
            return
        if self.channels.busy or QApplication.activeModalWidget() or QApplication.activePopupWidget():
            self._shell_open_timer.start()
            return
        if not self._player_initialized or not self._pending_shell_paths:
            return
        paths = self._pending_shell_paths
        self._pending_shell_paths = []
        replace = self._settings.shell_open_mode() == "replace"
        play_first = (
            replace
            or self._controller.current_file is None
            or self._controller.state is PlaybackState.STOPPED
        )
        self._add_paths(paths, play_first=play_first, replace=replace)

    def _load_file(self, path: str, *, autoplay: bool = True, from_panel: bool = False) -> None:
        self._panel_navigation.stop()
        if not self.chapters.allow_change(
            lambda: self._load_file(path, autoplay=autoplay, from_panel=from_panel)
        ):
            return
        if not self._player_initialized:
            self._show_error("再生エンジンが利用できないため、ファイルを開けません。")
            return
        self._playlist_controller.add_files([path])
        requested_index = self._playlist_controller.index_for_path(path)
        self.statusBar().showMessage(f"開いています… {Path(path).name}")
        self.statusBar().repaint()
        if self._controller.load_file(path, autoplay=autoplay):
            if from_panel:
                self._wait_for_panel_navigation()
            media_path = Path(path)
            self._settings.set_last_directory(str(media_path.parent))
            self.setWindowTitle(f"{media_path.name} - MediaCraft")
            self.statusBar().showMessage(str(media_path), 5000)
        elif autoplay and requested_index + 1 < len(self._playlist_controller.entries):
            QTimer.singleShot(
                0,
                lambda index=requested_index + 1: self._playlist_controller.request_play(index),
            )

    def _load_dropped_files(self, paths: list[str]) -> None:
        if paths:
            self._replace_playlist_from_drop(paths)

    def _replace_playlist_from_drop(self, paths: list[str]) -> None:
        self._add_paths(paths, play_first=True, replace=True)

    def _append_playlist_from_drop(self, paths: list[str]) -> None:
        self._add_paths(paths, play_first=False)

    def _add_paths(
        self,
        paths: list[str],
        *,
        play_first: bool,
        replace: bool = False,
    ) -> None:
        if self.chapters.session:
            return
        files: list[Path] = []
        for value in paths:
            path = Path(value).expanduser().resolve()
            if path.is_file():
                files.append(path)
            elif path.is_dir():
                files.extend(
                    sorted(
                        (
                            child
                            for child in path.iterdir()
                            if child.is_file() and child.suffix.lower() in self.MEDIA_EXTENSIONS
                        ),
                        key=lambda child: child.name.casefold(),
                    )
                )
        if files and (replace or play_first) and not self.chapters.allow_change(
            lambda: self._add_paths(paths, play_first=play_first, replace=replace)
        ):
            return
        if replace and files:
            self._playlist_controller.clear()
        first_added = self._playlist_controller.add_files(files)
        if files:
            self._settings.set_last_directory(str(files[0].parent))
        if files and play_first:
            self._playlist_controller.request_play(
                self._playlist_controller.index_for_path(files[0])
            )
        elif first_added >= 0:
            self.statusBar().showMessage(f"{len(files)}件をプレイリストへ追加しました。", 3000)

    def show_diagnostics(self):
        if self.diagnostics_dialog is None:
            from mediacraft.ui.playback_diagnostics import DiagnosticsDialog
            self.diagnostics_dialog = DiagnosticsDialog(self)
        self.diagnostics_dialog.showNormal()
        self.diagnostics_dialog.raise_()
        self.diagnostics_dialog.activateWindow()

    def edit_in_composer(self):
        path = self._controller.current_file
        if not path or path.suffix.lower() != ".mkv":
            self._show_toast("再編集するMKVを開いてください。")
            return
        if self.chapters.session or self.chapters.model.dirty:
            self._show_toast("チャプターを保存または破棄してから開いてください。")
            return
        self.open_composer(path=path)

    def open_composer(self, *, path=None):
        if self.composer is None:
            from mediacraft.composer.session import ComposerProcess
            self.composer = ComposerProcess(self)
        self.composer.activate(path)

    def _create_menu(self) -> None:
        file_menu = self.menuBar().addMenu("ファイル")
        open_action = QAction("ファイルを開く\tCtrl+O", self)
        open_action.triggered.connect(self.open_files)
        file_menu.addAction(open_action)

        add_folder_action = QAction("フォルダを追加", self)
        add_folder_action.triggered.connect(self.add_folder)
        file_menu.addAction(add_folder_action)
        if self.preview is None:
            file_menu.addAction("メディアコンポーザー…", self.open_composer)
            file_menu.addAction("コンポーザーで編集…", self.edit_in_composer)
        else:
            open_action.setVisible(False)
            add_folder_action.setVisible(False)

        file_menu.addSeparator()
        self.screenshot_action = QAction("スクリーンショットを保存\tCtrl+S", self)
        self.screenshot_action.setEnabled(False)
        self.screenshot_action.triggered.connect(self.take_screenshot)
        file_menu.addAction(self.screenshot_action)

        file_menu.addSeparator()
        exit_action = QAction("終了", self)
        exit_action.triggered.connect(self.close)
        file_menu.addAction(exit_action)

        settings_menu = self.menuBar().addMenu("設定")
        preferences_action = QAction("MediaCraftの設定...", self)
        preferences_action.triggered.connect(self.open_settings)
        settings_menu.addAction(preferences_action)

        playback_menu = self.menuBar().addMenu("再生")
        self.set_a_action = QAction("A点を設定\tA", self)
        self.set_a_action.triggered.connect(self._ab_repeat_controller.set_point_a)
        playback_menu.addAction(self.set_a_action)

        self.set_b_action = QAction("B点を設定\tB", self)
        self.set_b_action.triggered.connect(self._ab_repeat_controller.set_point_b)
        playback_menu.addAction(self.set_b_action)

        self.ab_repeat_action = QAction("A-Bリピート\tR", self)
        self.ab_repeat_action.setCheckable(True)
        self.ab_repeat_action.triggered.connect(self._ab_repeat_controller.set_enabled)
        playback_menu.addAction(self.ab_repeat_action)

        playback_menu.addSeparator()
        self.seek_a_action = QAction("A点へ移動", self)
        self.seek_a_action.triggered.connect(self._ab_repeat_controller.seek_to_a)
        playback_menu.addAction(self.seek_a_action)

        self.seek_b_action = QAction("B点へ移動", self)
        self.seek_b_action.triggered.connect(self._ab_repeat_controller.seek_to_b)
        playback_menu.addAction(self.seek_b_action)

        playback_menu.addSeparator()
        self.clear_a_action = QAction("A点を解除\tShift+A", self)
        self.clear_a_action.triggered.connect(self._ab_repeat_controller.clear_point_a)
        playback_menu.addAction(self.clear_a_action)
        self.clear_b_action = QAction("B点を解除\tShift+B", self)
        self.clear_b_action.triggered.connect(self._ab_repeat_controller.clear_point_b)
        playback_menu.addAction(self.clear_b_action)
        clear_ab_action = QAction("A-B設定をすべて解除", self)
        clear_ab_action.triggered.connect(self._ab_repeat_controller.clear)
        playback_menu.addAction(clear_ab_action)

        self._ab_media_actions = (
            self.set_a_action,
            self.set_b_action,
            self.ab_repeat_action,
            self.seek_a_action,
            self.seek_b_action,
            self.clear_a_action,
            self.clear_b_action,
            clear_ab_action,
        )
        for action in self._ab_media_actions:
            action.setEnabled(False)

        view_menu = self.menuBar().addMenu("表示")
        self._video_menu = QMenu(self)
        self._panel_menu_action = self._video_menu.addAction("プレイリスト／チャプター欄を表示")
        self.playlist_action = QAction("プレイリスト／チャプター\tCtrl+L", self)
        self.playlist_action.setCheckable(True)
        self.playlist_action.setChecked(True)
        self.playlist_action.triggered.connect(self._set_playlist_visible)
        playback_menu.addSeparator()
        playback_menu.addAction(self.channels.action)
        self._video_menu.addAction(self.channels.action)
        if not self.preview:
            for menu in (playback_menu, self._video_menu):
                menu.addAction(self.channels.output_action)
                menu.addActions(self.channels.commands)
                menu.aboutToShow.connect(self.channels.update_commands)
        self._panel_menu_action.triggered.connect(self.playlist_action.trigger)
        view_menu.addAction(self.playlist_action)
        view_menu.addSeparator()

        self.frame_inspection_action = QAction("フレーム確認モード\tI", self)
        self.frame_inspection_action.setCheckable(True)
        self.frame_inspection_action.setEnabled(False)
        self.frame_inspection_action.triggered.connect(
            self._frame_controller.set_inspection_mode
        )
        view_menu.addAction(self.frame_inspection_action)
        view_menu.addSeparator()

        self.fullscreen_action = QAction("フルスクリーン\tF", self)
        self.fullscreen_action.triggered.connect(self.toggle_fullscreen)
        view_menu.addAction(self.fullscreen_action)

        help_menu = self.menuBar().addMenu("ヘルプ")
        self.shortcut_help_action = QAction("キーボードショートカット...", self)
        self.shortcut_help_action.triggered.connect(self.show_shortcut_help)
        help_menu.addAction(self.shortcut_help_action)
        if not self.preview:
            help_menu.addAction("再生診断…", self.show_diagnostics)

    def _connect_signals(self) -> None:
        controls = self.control_bar
        controls.previous_requested.connect(self._play_previous)
        controls.play_pause_requested.connect(self._play_selected_or_toggle)
        controls.stop_requested.connect(self._controller.stop)
        controls.next_requested.connect(self._play_next)
        controls.shuffle_requested.connect(self._playlist_controller.toggle_shuffle)
        controls.repeat_requested.connect(self._playlist_controller.cycle_repeat_mode)
        controls.frame_back_requested.connect(lambda: self._request_frame_step(-1))
        controls.frame_forward_requested.connect(lambda: self._request_frame_step(1))
        controls.seek_requested.connect(self._controller.seek_absolute)
        controls.volume_requested.connect(self._controller.set_volume)
        controls.mute_requested.connect(self._controller.toggle_mute)
        controls.speed_requested.connect(self._controller.set_speed)
        controls.fullscreen_requested.connect(self.toggle_fullscreen)
        controls.seek_hovered.connect(self._on_seek_hovered)
        controls.seek_hover_left.connect(self._hide_thumbnail_preview)

        self.video_widget.menu_requested.connect(self._show_video_menu)
        self.video_widget.native_mouse_moved.connect(self._show_fullscreen_overlay)
        self.video_widget.files_dropped.connect(self._load_dropped_files)
        self.video_widget.clicked.connect(self._controller.toggle_play_pause)
        if self.preview is None:
            self.video_widget.double_clicked.connect(self.toggle_fullscreen)
        self.video_widget.volume_wheel.connect(
            lambda steps: self._controller.adjust_volume(steps * 5)
        )
        self.video_widget.speed_wheel.connect(
            lambda steps: self._controller.adjust_speed(steps * 0.05)
        )

        self.playlist_panel.add_files_requested.connect(self.add_files)
        self.playlist_panel.add_folder_requested.connect(self.add_folder)
        self.playlist_panel.remove_requested.connect(self._playlist_controller.remove_indices)
        self.playlist_panel.clear_requested.connect(self._playlist_controller.clear)
        self.playlist_panel.play_requested.connect(self._play_playlist_item)
        self.chapter_panel.jump.connect(self._jump_from_panel)
        self.sidebar.currentChanged.connect(self._panel_navigation.stop)
        self._controller.manual_navigation_started.connect(self._panel_navigation.stop)
        self._controller.error_occurred.connect(self._panel_navigation.stop)
        self._playlist_controller.cleared.connect(self._panel_navigation.stop)
        self.playlist_panel.order_changed.connect(self._playlist_controller.reorder)
        self.playlist_panel.files_dropped.connect(self._append_playlist_from_drop)
        self._playlist_controller.play_requested.connect(self._load_file)
        self._playlist_controller.playlist_changed.connect(self.playlist_panel.set_entries)
        self._playlist_controller.playlist_changed.connect(self._probe_playlist_metadata)
        self._playlist_controller.current_index_changed.connect(
            self.playlist_panel.set_current_index
        )
        self._playlist_controller.current_item_removed.connect(
            self._on_current_playlist_item_removed
        )
        self._playlist_controller.cleared.connect(self._reset_media_view)
        self._playlist_controller.shuffle_changed.connect(controls.set_shuffle)
        self._playlist_controller.repeat_mode_changed.connect(controls.set_repeat_mode)
        self._playlist_metadata_probe.duration_ready.connect(
            self._playlist_controller.update_duration
        )

        self._controller.position_changed.connect(controls.set_position)
        self._controller.position_changed.connect(self._start_thumbnail_preload)
        self._controller.position_changed.connect(
            lambda _position, duration: self._playlist_controller.update_current_duration(duration)
        )
        self._controller.playback_changed.connect(self._on_playback_changed)
        self._controller.state_changed.connect(self._sync_playback_icon)
        self._controller.volume_changed.connect(controls.set_volume)
        self._controller.speed_changed.connect(controls.set_speed)
        self._controller.file_changed.connect(self._on_media_changed)
        self._controller.file_changed.connect(self._playlist_controller.set_current_path)
        self._controller.file_changed.connect(
            lambda _path: self._set_ab_actions_enabled(True)
        )
        self._controller.error_occurred.connect(self._show_error)
        self._controller.media_ended.connect(self._on_media_ended)
        self._frame_controller.inspection_mode_changed.connect(controls.set_frame_inspection)
        self._frame_controller.inspection_mode_changed.connect(
            self.frame_inspection_action.setChecked
        )
        self._frame_controller.frame_display_changed.connect(controls.set_frame_info)
        self._media_probe.analysis_ready.connect(self._on_media_analysis)
        self._media_probe.codecs_ready.connect(self._on_media_codecs)
        self._audio_metadata_probe.metadata_ready.connect(self._on_audio_metadata)
        self._thumbnail_provider.thumbnail_ready.connect(self._on_thumbnail_ready)
        self._thumbnail_provider.coarse_thumbnail_ready.connect(
            self._on_coarse_thumbnail_ready
        )
        self._ab_repeat_controller.state_changed.connect(self._sync_ab_repeat_ui)
        self._ab_repeat_controller.message.connect(
            lambda message: self.statusBar().showMessage(message, 4000)
        )

    def _create_shortcuts(self) -> None:
        bindings = (
            ("チャプター", "Ctrl+Shift+S", "MKVに保存", "同じ", self.chapters.save),
            ("チャプター", "Ctrl+Shift+C", "現在位置に追加", "同じ", self.chapters.add),
            ("チャプター", "Ctrl+PgUp", "前のチャプター", "同じ", lambda: self.chapters.navigate(False)),
            ("チャプター", "Ctrl+PgDown", "次のチャプター", "同じ", lambda: self.chapters.navigate(True)),
            ("ファイル・表示", "Ctrl+O", "ファイルを開く", "同じ", self.open_files),
            ("ファイル・表示", "Ctrl+S", "現在フレームを保存", "同じ", self.take_screenshot),
            ("ファイル・表示", "Ctrl+L", "プレイリスト／チャプター欄の表示切り替え", "同じ", self.playlist_action.trigger),
            ("ファイル・表示", "F", "フルスクリーン切り替え", "同じ", self.fullscreen_action.trigger),
            ("ファイル・表示", "Esc", "フルスクリーン解除", "確認モード解除", self._handle_escape),
            ("再生", "Space", "再生／一時停止", "同じ", self._controller.toggle_play_pause),
            ("再生", "Return", "選択項目を再生／一時停止", "同じ", self._play_selected_or_toggle),
            ("再生", "S", "停止して先頭へ戻る", "同じ", self._controller.stop),
            ("再生", "PgUp", "前のファイル", "同じ", self._play_previous),
            ("再生", "PgDown", "次のファイル", "同じ", self._play_next),
            ("シーク・フレーム", "Left", "5秒戻る", "1フレーム戻る", lambda: self._seek_or_step(-1, -5)),
            ("シーク・フレーム", "Right", "5秒進む", "1フレーム進む", lambda: self._seek_or_step(1, 5)),
            ("シーク・フレーム", "Shift+Left", "30秒戻る", "10フレーム戻る", lambda: self._seek_or_step(-10, -30)),
            ("シーク・フレーム", "Shift+Right", "30秒進む", "10フレーム進む", lambda: self._seek_or_step(10, 30)),
            ("シーク・フレーム", "Ctrl+Left", "—", "100フレーム戻る", lambda: self._inspection_step(-100)),
            ("シーク・フレーム", "Ctrl+Right", "—", "100フレーム進む", lambda: self._inspection_step(100)),
            ("シーク・フレーム", ",", "1フレーム戻る", "同じ", lambda: self._request_frame_step(-1)),
            ("シーク・フレーム", ".", "1フレーム進む", "同じ", lambda: self._request_frame_step(1)),
            ("シーク・フレーム", "I", "確認モード切り替え", "確認モード解除", self.frame_inspection_action.trigger),
            ("音量・速度", "M", "ミュート切り替え", "同じ", self._controller.toggle_mute),
            ("音量・速度", "Up", "音量を5%上げる", "同じ", lambda: self._controller.adjust_volume(5)),
            ("音量・速度", "Down", "音量を5%下げる", "同じ", lambda: self._controller.adjust_volume(-5)),
            ("音量・速度", "[", "再生速度を0.05x下げる", "同じ", lambda: self._controller.adjust_speed(-0.05)),
            ("音量・速度", "]", "再生速度を0.05x上げる", "同じ", lambda: self._controller.adjust_speed(0.05)),
            ("音量・速度", "Backspace", "再生速度を1.00xへ戻す", "同じ", lambda: self._controller.set_speed(1.0)),
            ("A-Bリピート", "A", "A点を設定", "同じ", self.set_a_action.trigger),
            ("A-Bリピート", "B", "B点を設定", "同じ", self.set_b_action.trigger),
            ("A-Bリピート", "R", "A-Bリピート切り替え", "同じ", self.ab_repeat_action.trigger),
            ("A-Bリピート", "Shift+A", "A点を解除", "同じ", self.clear_a_action.trigger),
            ("A-Bリピート", "Shift+B", "B点を解除", "同じ", self.clear_b_action.trigger),
        )
        self._shortcut_help_entries = [
            ShortcutHelpEntry(category, key, normal, inspection)
            for category, key, normal, inspection, _callback in bindings
        ]
        for _category, key, _normal, _inspection, callback in bindings:
            if self.preview is not None and key in {
                    "Ctrl+O", "Ctrl+S", "Ctrl+L", "F", "Ctrl+Shift+S", "Ctrl+Shift+C", "PgUp", "PgDown"}:
                continue
            shortcut = self._register_shortcut(key, callback)
            if key in {"Ctrl+Shift+C", "Ctrl+Shift+S", "Ctrl+L"}:
                shortcut.setAutoRepeat(False)
            if key == "Ctrl+S":
                self.screenshot_shortcut = shortcut

    def show_shortcut_help(self) -> None:
        ShortcutDialog(self._shortcut_help_entries, self).exec()

    def _register_shortcut(self, key: str, callback) -> QShortcut:
        sequence = QKeySequence(key)
        normalized_key = sequence.toString(QKeySequence.SequenceFormat.PortableText)
        if sequence.isEmpty():
            raise ValueError(f"ショートカットを解釈できません: {key}")
        if normalized_key in self._shortcut_by_key:
            raise ValueError(f"ショートカットが重複しています: {normalized_key}")
        shortcut = QShortcut(sequence, self)
        shortcut.setContext(Qt.ShortcutContext.WidgetWithChildrenShortcut if self.preview is not None
                            else Qt.ShortcutContext.ApplicationShortcut)

        def invoke():
            if self.chapters.session or self.channels.busy:
                return
            focus = QApplication.focusWidget()
            if QApplication.activeModalWidget() or (isinstance(focus, QLineEdit) and not focus.isReadOnly()):
                return
            callback()

        shortcut.activated.connect(invoke)
        self._shortcut_by_key[normalized_key] = shortcut
        self._shortcuts.append(shortcut)
        return shortcut

    def _play_previous(self) -> None:
        if not self._playlist_controller.play_previous():
            self.statusBar().showMessage("前のファイルはありません。", 2000)

    def _play_selected_or_toggle(self) -> None:
        if self.sidebar.isVisible() and self.sidebar.currentWidget() is self.chapter_panel:
            self._controller.toggle_play_pause()
            return
        selected_index = self.playlist_panel.selected_index()
        current_index = self._playlist_controller.current_index
        if (
            self._controller.state is not PlaybackState.PLAYING
            and selected_index >= 0
            and selected_index != current_index
            and self._play_playlist_item(selected_index)
        ):
            return
        self._controller.toggle_play_pause()

    def _play_next(self) -> None:
        if not self._playlist_controller.play_next():
            self.statusBar().showMessage("プレイリストの末尾です。", 2000)

    def _on_media_ended(self, _path: str) -> None:
        if self.chapters.session:
            return
        if QApplication.activeModalWidget() or QApplication.activePopupWidget():
            generation = self.chapters.generation
            QTimer.singleShot(150, self, lambda: self._resume_end(_path, generation))
            return
        if not self.chapters.allow_change(lambda: self._on_media_ended(_path)):
            return
        if self._playlist_controller.play_next(automatic=True):
            return
        if self._playlist_controller.entries:
            self._load_file(str(self._playlist_controller.entries[0].path), autoplay=False)
            if self._controller.state is PlaybackState.STOPPED:
                self.statusBar().showMessage("プレイリストの再生が終了しました。", 3000)

    def _resume_end(self, path, generation):
        if self._controller.state is PlaybackState.ENDED and self.chapters.generation == generation:
            self._on_media_ended(path)

    def _sync_playback_icon(self, state: PlaybackState) -> None:
        self.control_bar.set_playing(state is PlaybackState.PLAYING)
        if state is PlaybackState.NO_MEDIA:
            self._set_ab_actions_enabled(False)
            self.screenshot_action.setEnabled(False)

    def _sync_ab_repeat_ui(self, start: float, end: float, enabled: bool) -> None:
        self.control_bar.set_ab_points(start, end, enabled)
        blocker = QSignalBlocker(self.ab_repeat_action)
        self.ab_repeat_action.setChecked(enabled)
        del blocker

    def _set_ab_actions_enabled(self, enabled: bool) -> None:
        for action in self._ab_media_actions:
            action.setEnabled(enabled)

    def _on_current_playlist_item_removed(self, replacement_path: str) -> None:
        self._load_file(replacement_path, autoplay=False)

    def _reset_media_view(self) -> None:
        if not self._controller.clear_media():
            return
        self.channels.reset()
        self.chapters.reset()
        self.video_widget.set_media_loaded(False)
        self._audio_mode = False
        self.control_bar.set_audio_mode(False)
        self._thumbnail_provider.set_media(None)
        self._audio_metadata_probe.cancel()
        self._hide_thumbnail_preview()
        self.frame_inspection_action.setEnabled(False)
        self.screenshot_action.setEnabled(False)
        self.setWindowTitle("MediaCraft")
        self.statusBar().showMessage(
            "ファイルを開くか、動画・音声ファイルをドロップしてください。"
        )

    def _seek_or_step(self, frame_count: int, seconds: float) -> None:
        if self._frame_controller.inspection_mode and not self._audio_mode:
            self._frame_controller.request_step(frame_count)
        else:
            self._controller.seek_relative(seconds)

    def _inspection_step(self, frame_count: int) -> None:
        if self._frame_controller.inspection_mode and not self._audio_mode:
            self._frame_controller.request_step(frame_count)

    def _request_frame_step(self, frame_count: int) -> None:
        if not self._audio_mode:
            self._frame_controller.request_step(frame_count)

    def _handle_escape(self) -> None:
        if self.channels.pip and self.channels.pip.handle:
            self.channels.pip.cancel()
            return
        if self._frame_controller.inspection_mode:
            self._frame_controller.set_inspection_mode(False)
        else:
            self.leave_fullscreen()

    def _on_media_analysis(self, path: str, fps: float, variable: object) -> None:
        current_file = self._controller.current_file
        if current_file is None or Path(path).resolve() != current_file:
            return
        if self.channels.plan and self.channels.plan.reference:
            return
        variable_rate = variable if isinstance(variable, bool) else None
        self._media_fps = fps
        self._media_variable_rate = variable_rate
        self._frame_controller.set_frame_rate_analysis(fps, variable_rate)

    def _on_media_codecs(
        self, path: str, video_codec: str, audio_codec: str
    ) -> None:
        current_file = self._controller.current_file
        if current_file is None or Path(path).resolve() != current_file:
            return
        self.control_bar.set_codecs(video_codec, audio_codec)

    def _on_media_changed(self, path: str) -> None:
        media_path = Path(path)
        self._audio_mode = media_path.suffix.lower() in self.AUDIO_EXTENSIONS
        self.control_bar.set_audio_mode(self._audio_mode)
        self.frame_inspection_action.setEnabled(not self._audio_mode)
        self.screenshot_action.setEnabled(not self._audio_mode)
        for key in ("Ctrl+S", ",", ".", "I"):
            shortcut = self._shortcut_by_key.get(key)
            if shortcut is not None:
                shortcut.setEnabled(not self._audio_mode)
        if self._audio_mode:
            if self._frame_controller.inspection_mode:
                self._frame_controller.set_inspection_mode(False)
            self.video_widget.set_audio_loaded(media_path.name)
            self._audio_metadata_probe.probe(str(media_path))
            self._thumbnail_provider.set_media(None)
            self._hide_thumbnail_preview()
            self._media_fps = 0.0
            self._media_variable_rate = None
            return
        self._audio_metadata_probe.cancel()
        self.video_widget.set_media_loaded(True)
        self._media_probe.probe(path)
        self._on_thumbnail_media_changed(path)

    def _on_audio_metadata(self, path: str, metadata: AudioMetadata) -> None:
        current_file = self._controller.current_file
        if (
            not self._audio_mode
            or current_file is None
            or Path(path).resolve() != current_file
        ):
            return
        self.video_widget.set_audio_metadata(
            title=metadata.title or current_file.stem,
            artist=metadata.artist,
            album=metadata.album,
            bitrate_kbps=metadata.bitrate_kbps,
            codec=metadata.codec,
            artwork=metadata.artwork,
        )

    def _on_thumbnail_media_changed(self, path: str) -> None:
        self._thumbnail_timer.stop()
        self._thumbnail_preview.hide()
        self._thumbnail_request_key = None
        self._media_fps = 0.0
        self._media_variable_rate = None
        self._thumbnail_provider.set_media(path)

    def _chapter_menu(self, pos: QPoint):
        menu = QMenu(self)
        menu.addAction("前のチャプター", lambda: self.chapters.navigate(False))
        menu.addAction("次のチャプター", lambda: self.chapters.navigate(True))
        menu.addSeparator()
        for i, item in enumerate(self.chapters.model.items):
            menu.addAction(item.label().replace("&", "&&"), lambda checked=False, row=i: self.chapters.jump(row))
        menu.exec(self.control_bar.seek_slider.mapToGlobal(pos))
        menu.deleteLater()

    def _on_seek_hovered(self, timestamp: float, global_position: QPoint) -> None:
        chapter = self.control_bar.seek_slider.hovered_chapter(timestamp)
        self._thumbnail_preview.set_chapter(chapter)
        if self._audio_mode:
            self._hide_thumbnail_preview()
            QToolTip.showText(global_position, chapter, self.control_bar.seek_slider)
            return
        self._thumbnail_hover_time = timestamp
        self._thumbnail_hover_position = global_position
        self._thumbnail_request_key = None
        key, image = self._thumbnail_provider.cached(timestamp)
        if image is None:
            self._thumbnail_preview.show_pending(
                timestamp,
                self._thumbnail_frame_text(timestamp),
                global_position,
            )
        else:
            self._thumbnail_request_key = key
            self._thumbnail_preview.show_thumbnail(
                image,
                timestamp,
                self._thumbnail_frame_text(timestamp),
                global_position,
            )
        self._thumbnail_timer.start()

    def _request_thumbnail(self) -> None:
        if self._thumbnail_hover_position is None:
            return
        key, image = self._thumbnail_provider.request(self._thumbnail_hover_time)
        self._thumbnail_request_key = key
        if image is not None:
            self._thumbnail_preview.show_thumbnail(
                image,
                self._thumbnail_hover_time,
                self._thumbnail_frame_text(self._thumbnail_hover_time),
                self._thumbnail_hover_position,
            )

    def _start_thumbnail_preload(self, _position: float, duration: float) -> None:
        if self._thumbnail_preload_enabled and not self._audio_mode and not self.channels.pending:
            self._thumbnail_provider.start_preload(duration)

    def _on_thumbnail_ready(
        self,
        _path: str,
        key: int,
        _actual_timestamp: float,
        image: QImage,
    ) -> None:
        if (
            self._thumbnail_hover_position is None
            or key != self._thumbnail_request_key
            or not self._thumbnail_preview.isVisible()
        ):
            return
        self._thumbnail_preview.show_thumbnail(
            image,
            self._thumbnail_hover_time,
            self._thumbnail_frame_text(self._thumbnail_hover_time),
            self._thumbnail_hover_position,
        )

    def _on_coarse_thumbnail_ready(
        self,
        _path: str,
        _timestamp: float,
        _image: QImage,
    ) -> None:
        if (
            self._thumbnail_hover_position is None
            or not self._thumbnail_preview.isVisible()
        ):
            return
        _key, cached = self._thumbnail_provider.cached(self._thumbnail_hover_time)
        if cached is None:
            return
        self._thumbnail_preview.show_thumbnail(
            cached,
            self._thumbnail_hover_time,
            self._thumbnail_frame_text(self._thumbnail_hover_time),
            self._thumbnail_hover_position,
        )

    def _hide_thumbnail_preview(self) -> None:
        self._thumbnail_timer.stop()
        self._thumbnail_hover_position = None
        self._thumbnail_request_key = None
        self._thumbnail_preview.hide()

    def _thumbnail_frame_text(self, timestamp: float) -> str:
        if self._media_fps <= 0:
            return "Frame: --"
        frame_number = max(0, round(timestamp * self._media_fps))
        approximate = self._media_variable_rate is True or bool(self.channels.plan)
        suffix = " (推定)" if approximate else ""
        return f"Frame: {frame_number:,}{suffix}"

    def use_reference(self, track):
        self._hide_thumbnail_preview()
        self._thumbnail_provider.set_media(str(self._controller.current_file),
                                           track.index, track.start / 1_000_000_000)
        self._media_fps = track.fps
        self._media_variable_rate = None
        self._frame_controller.set_frame_rate_analysis(track.fps, None)

    def set_channel_busy(self, busy):
        self.centralWidget().setEnabled(not busy)
        self._fullscreen_overlay.setEnabled(not busy)
        self._sidebar_overlay.setEnabled(not busy)
        self.menuBar().setEnabled(not busy)
        self.statusBar().showMessage("CHを切り替え中…" if busy else "")

    def set_chapter_busy(self, busy: bool):
        if busy and self.channels.pip:
            self.channels.pip.cancel()
        if self.channels.dialog:
            self.channels.dialog.setEnabled(not busy)
        self.centralWidget().setEnabled(not busy)
        self.menuBar().setEnabled(not busy)
        self._fullscreen_overlay.setEnabled(not busy)
        self._sidebar_overlay.setEnabled(not busy)
        self._panel_navigation.stop()
        self.setAcceptDrops(not busy)
        message = getattr(self.chapters.session, "message", "チャプターを保存中…")
        self.statusBar().showMessage(message if busy else "", 0)
        if busy:
            self._hide_thumbnail_preview()
            self._overlay_hide_timer.stop()
            if self.isFullScreen():
                self._show_toast(message)
        elif self.isFullScreen():
            self._show_fullscreen_overlay()

    def release_chapter_readers(self):
        if self.outputs:
            self.outputs.release()
        self._thumbnail_provider.set_media(None)
        self._audio_metadata_probe.cancel()

    def chapter_readers_idle(self):
        if self.outputs and not self.outputs.released():
            return False
        return not self.channels.pool.activeThreadCount() and all(reader.idle() for reader in (
            self._thumbnail_provider, self._media_probe,
            self._audio_metadata_probe, self._playlist_metadata_probe,
        ))

    def resume_chapter_readers(self, path):
        if self.outputs:
            if self.chapters.unknown:
                self.outputs.close_all()
            self.outputs.resume()
        if self.channels.plan and self.channels.plan.reference:
            self.use_reference(self.channels.plan.reference)
        else:
            self._thumbnail_provider.set_media(str(path))

    def _probe_playlist_metadata(self, entries: object) -> None:
        if self.chapters.session:
            return
        self._playlist_metadata_probe.probe(
            [str(entry.path) for entry in entries if entry.duration is None]
        )

    def _show_video_menu(self, position: QPoint) -> None:
        if self.chapters.session or self.channels.busy or self._video_menu.isVisible():
            return
        verb = "非表示" if self.playlist_action.isChecked() else "表示"
        self._panel_menu_action.setText(f"プレイリスト／チャプター欄を{verb}")
        self._video_menu.popup(position)

    def _set_playlist_visible(self, visible: bool) -> None:
        self.playlist_action.setChecked(visible)
        if not self.isFullScreen():
            self.sidebar.setVisible(visible)
            return
        self._panel_navigation.stop()
        if visible:
            self._set_fullscreen_cursor_hidden(False)
            self._fullscreen_overlay.update_position(self)
            self._sidebar_overlay.update_position(self, self._fullscreen_overlay.height())
            self._sidebar_overlay.show()
            self._sidebar_overlay.raise_()
        else:
            self._sidebar_overlay.hide()
            if self._playback_active:
                self._overlay_hide_timer.start()

    def _play_playlist_item(self, index: int) -> bool:
        if not self._sidebar_overlay.isVisible():
            return self._playlist_controller.request_play(index)
        entries = self._playlist_controller.entries
        if not 0 <= index < len(entries):
            return False
        self._load_file(str(entries[index].path), from_panel=True)
        return True

    def _jump_from_panel(self, index: int) -> None:
        self._panel_navigation.stop()
        target = self.chapters.jump(index)
        if target is not None:
            self._wait_for_panel_navigation(target)

    def _wait_for_panel_navigation(self, target: float | None = None) -> None:
        # loadfile and seek are asynchronous. Do not close on command acceptance.
        if self._sidebar_overlay.isVisible():
            self._panel_target = target
            self._panel_started = monotonic()
            self._panel_navigation.start()

    def _check_panel_navigation(self) -> None:
        elapsed = monotonic() - self._panel_started
        if (elapsed > 10 or not self._sidebar_overlay.isVisible()
                or QApplication.activeModalWidget() or QApplication.activePopupWidget()):
            self._panel_navigation.stop()
            return
        backend = self._controller.backend
        try:
            if not backend.ready():
                return
            position = backend.settled_position()
            if position is None:
                return
            if self._panel_target is None:
                if backend.is_paused() or backend.has_ended():
                    return
            else:
                travel = 0 if backend.is_paused() else elapsed * self._controller.speed
                if not -0.1 <= position - self._panel_target <= travel + 0.1:
                    return
        except BackendError:
            self._panel_navigation.stop()
            return
        self._set_playlist_visible(False)

    def open_settings(self) -> None:
        dialog = SettingsDialog(
            self._settings.screenshot_directory(),
            self._settings.screenshot_format(),
            self._thumbnail_preload_enabled,
            self._settings.shell_open_mode(),
            self,
            mkvtoolnix_directory=self._settings.mkvtoolnix_directory(),
        )
        if dialog.exec() != QDialog.DialogCode.Accepted:
            return

        self._settings.set_screenshot_directory(dialog.screenshot_directory)
        self._settings.set_screenshot_format(dialog.screenshot_format)
        self._settings.set_thumbnail_preload_enabled(dialog.thumbnail_preload_enabled)
        self._settings.set_shell_open_mode(dialog.shell_open_mode)
        if dialog.mkvtoolnix_directory != self._settings.mkvtoolnix_directory():
            self._settings.set_mkvtoolnix_directory(dialog.mkvtoolnix_directory)
            if self.chapters.path and not self.chapters.model.dirty:
                self.chapters.reset(str(self.chapters.path))
        self._thumbnail_preload_enabled = dialog.thumbnail_preload_enabled

        if self._thumbnail_preload_enabled:
            self._thumbnail_provider.start_preload(self._controller.duration)
        else:
            self._thumbnail_provider.cancel_preload()
        self.statusBar().showMessage("設定を保存しました。", 3000)

    def _set_fullscreen_cursor_hidden(self, hidden: bool) -> None:
        if hidden:
            cursor = Qt.CursorShape.BlankCursor
            self.setCursor(cursor)
            self.video_widget.setCursor(cursor)
            self._fullscreen_overlay.setCursor(cursor)
            return
        self.unsetCursor()
        self.video_widget.unsetCursor()
        self._fullscreen_overlay.unsetCursor()

    def _show_toast(self, message: str) -> None:
        bottom_margin = (
            self.control_bar.sizeHint().height() + 20 if self.isFullScreen() else 24
        )
        self._toast.show_message(
            message,
            self,
            bottom_margin=bottom_margin,
        )

    def _restore_settings(self) -> None:
        geometry = self._settings.window_geometry()
        if not geometry.isEmpty():
            self.restoreGeometry(geometry)
        state = self._settings.playlist_splitter_state()
        if not state.isEmpty():
            self._content_splitter.restoreState(state)
        self._set_playlist_visible(self._settings.playlist_visible())
        self._controller.set_volume(self._settings.volume())
        self._controller.set_mute(self._settings.muted())
        self._controller.set_speed(self._settings.speed())

    def _save_settings(self) -> None:
        self._settings.set_window_geometry(self.saveGeometry())
        if self._normal_splitter_state is not None:
            self._settings.set_playlist_splitter_state(self._normal_splitter_state)
            self._settings.set_playlist_visible(self._playlist_was_visible)
        else:
            self._settings.set_playlist_splitter_state(self._content_splitter.saveState())
            self._settings.set_playlist_visible(self.playlist_action.isChecked())
        self._settings.set_volume(self._controller.volume)
        self._settings.set_muted(self._controller.muted)
        self._settings.set_speed(self._controller.speed)

    def _show_error(self, message: str) -> None:
        logger.error(message)
        self.statusBar().showMessage(message, 10_000)
