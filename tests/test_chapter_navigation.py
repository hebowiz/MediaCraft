from types import SimpleNamespace

from conftest import FakeBackend
from mediacraft.chapters.model import Chapter, ChapterModel, SECOND, timestamp
from mediacraft.player.mpv_backend import MpvBackend
from mediacraft.ui.main_window import MainWindow


def test_chapter_boundary_and_previous_rule():
    first, last = Chapter(1, SECOND, "a"), Chapter(2, SECOND * 4, "b")
    model = ChapterModel((first, last))
    assert model.current(0) == -1
    assert model.current(SECOND) == 0
    assert model.adjacent(0, True) == first
    assert model.adjacent(SECOND, False) is None
    assert model.adjacent(5 * SECOND, False) == first
    assert model.adjacent(5 * SECOND + 1, False) == last
    assert model.adjacent(5 * SECOND, True) is None
    assert timestamp(100 * 3600 * SECOND) == "100:00:00.000"


def test_mpv_ignores_old_file_loaded():
    backend = MpvBackend()
    backend._mpv_module = SimpleNamespace(MpvEventID=SimpleNamespace(START_FILE=6, FILE_LOADED=8, END_FILE=7))
    backend._player = SimpleNamespace(chapter_list=[{"time": 1}])
    backend._requested_id = 2
    for i in (1, 2):
        for event in (6, 8):
            backend._on_event(SimpleNamespace(event_id=SimpleNamespace(value=event),
                                              data=SimpleNamespace(playlist_entry_id=i)))
        assert backend.chapters() == (None if i == 1 else [{"time": 1}])


def test_mp4_navigation_and_hover(qtbot, tmp_path):
    backend = FakeBackend()
    backend.chapters = lambda: [{"time": 5, "title": "序章"}, {"time": 10}]
    window = MainWindow(backend)
    qtbot.addWidget(window)
    window.show()
    qtbot.waitUntil(lambda: backend.initialized)
    path = tmp_path / "read.mp4"
    path.touch()
    window._load_file(str(path), autoplay=False)
    window._controller.refresh()
    panel = window.chapter_panel
    assert panel.listing.count() == 2
    assert panel._current == -1
    assert "序章" in window.control_bar.seek_slider.hovered_chapter(5)
    assert not window.control_bar.seek_slider.hovered_chapter(7)
    panel.listing.setCurrentRow(1)
    window.chapters.navigate(True)
    assert backend.position() == 5 and backend.paused
    assert panel._current == 0 and panel.listing.currentRow() == 1
    panel.jump.emit(1)
    assert backend.position() == 10
    window._playlist_controller.clear()
    assert not panel.listing.count()


def test_legacy_mpv_without_ids_keeps_playback_but_refuses_edit(tmp_path):
    backend = MpvBackend()
    backend._player = SimpleNamespace(command=lambda *args: None, demuxer_start_time=0)
    backend.load(tmp_path / "video.mkv")
    assert backend.ready() and backend.chapters() == [] and not backend.zero_origin()
