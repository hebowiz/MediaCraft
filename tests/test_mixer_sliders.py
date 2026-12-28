from dataclasses import replace
from threading import Event

import pytest
from PySide6.QtCore import QPoint, QSettings, Qt
from PySide6.QtWidgets import QPushButton

from conftest import FakeBackend
from mediacraft.player.channels import Strip
from mediacraft.ui.direct_slider import DirectSlider
from mediacraft.ui.main_window import MainWindow
from test_channels import sample


@pytest.fixture
def mixer(qtbot, tmp_path, monkeypatch):
    monkeypatch.setattr("mediacraft.app.settings.QSettings",
                        lambda: QSettings(str(tmp_path / "sliders.ini"), QSettings.Format.IniFormat))
    w = MainWindow(FakeBackend())
    qtbot.addWidget(w)
    ctrl = w.channels
    plan = sample()
    tracks = tuple(replace(plan.audio, id=i+1, index=i+5, title="音声収録チャンネル") for i in range(24))
    ctrl.plan = replace(plan, tracks=(plan.reference, plan.tracks[2], *tracks), audio=tracks[0])
    ctrl.open()
    qtbot.waitUntil(ctrl.dialog.isVisible)
    return ctrl


def test_levels_and_reset(qtbot, mixer):
    d = mixer.dialog
    requests = []
    mixer.change = requests.append
    gain, pan = d.strips[0][1:3]
    db, value = d.readouts[0]
    widths = db.width(), value.width()
    assert db.text() == "0 dB" and value.text() == "0"
    for slider, minimum, maximum in ((gain, -60, 12), (pan, -100, 100)):
        assert isinstance(slider, DirectSlider) and slider.orientation() == Qt.Orientation.Horizontal
        assert (slider.minimum(), slider.maximum(), slider.singleStep()) == (minimum, maximum, 1)
        for x, expected in ((1, minimum), (slider.width()-1, maximum)):
            qtbot.mouseClick(slider, Qt.MouseButton.LeftButton, pos=QPoint(x, slider.height()//2))
            assert slider.value() == expected
    assert db.text() == "+12 dB" and value.text() == "+100"
    qtbot.mouseClick(pan, Qt.MouseButton.LeftButton, pos=pan.rect().center())
    assert value.text() == "0"
    qtbot.keyClick(pan, Qt.Key.Key_Left)
    qtbot.keyClick(gain, Qt.Key.Key_Right)
    assert value.text() == "-1" and db.text() == "+12 dB"
    assert widths == (db.width(), value.width())
    requests.clear()
    reset = next(b for b in d.findChildren(QPushButton) if b.text() == "中央・0 dB")
    reset.click()
    assert requests == [mixer.plan]
    assert db.text() == "0 dB" and value.text() == "0"
    d.set_strips((Strip(True, -60, -100),) * 24)
    assert db.text() == "-60 dB" and value.text() == "-100"
    d.sync(mixer.plan)
    assert len(requests) == 1
    scroll = d.mixer_scroll
    assert scroll.verticalScrollBar().maximum() > 0
    last = d.strips[-1][2]
    scroll.ensureWidgetVisible(last)
    assert scroll.verticalScrollBar().value() > 0


def test_drag_latest_value_and_failure(qtbot, mixer):
    d = mixer.dialog
    gain, pan = d.strips[0][1:3]
    calls = []
    finish = Event()

    def apply(plan):
        calls.append(plan.mixer[0].pan)
        assert finish.wait(4)
        if len(calls) == 3:
            raise ValueError("test failure")

    mixer.backend.apply_channels = apply
    y = pan.height() // 2
    qtbot.mousePress(pan, Qt.MouseButton.LeftButton, pos=QPoint(2, y))
    for x in range(5, pan.width() - 1, 6):
        qtbot.mouseMove(pan, pos=QPoint(x, y))
    qtbot.wait(240)
    assert d.dragging() and not calls and d.readouts[0][1].text() == f"{pan.value():+d}"
    qtbot.mouseRelease(pan, Qt.MouseButton.LeftButton, pos=QPoint(pan.width()-1, y))
    qtbot.waitUntil(lambda: len(calls) == 1)
    assert calls == [100]
    for i in range(80, -61, -1):
        pan.setValue(i)
    gain.setValue(-25)
    finish.set()
    qtbot.waitUntil(lambda: not mixer.busy and mixer.request is None)
    assert calls == [100, -60] and mixer.plan.mixer[0] == Strip(True, -25, -60)
    pan.setValue(25)
    qtbot.waitUntil(lambda: not mixer.busy and mixer.request is None)
    assert calls[-1] == 25 and pan.value() == -60 and "test failure" in d.status.text()
    assert [label.text() for label in d.readouts[0]] == ["-25 dB", "-60"]
