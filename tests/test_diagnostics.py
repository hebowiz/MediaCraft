from pathlib import Path
import json
from zipfile import ZipFile

from mediacraft.diagnostics import Trace, save_zip, summarize, prop


def test_session_boundary_and_privacy(tmp_path):
    t = Trace(capacity=12)
    t.request(Path("private-name.mkv"), True)
    t.event("load.dispatched",entry=4)
    t.request(Path("second.mkv"), True)
    t.event("END_FILE",entry=4,reason=4)
    t.event("mark")
    data = t.snapshot()
    assert data["events"][-2]["generation"] == 1
    assert data["events"][-1]["generation"] == 2
    path = tmp_path/"trace.zip"
    save_zip(path, data)
    with ZipFile(path) as z:
        assert set(z.namelist()) == {"summary.json","samples.csv","events.jsonl","mpv.log"}
        assert json.loads(z.read("summary.json"))["stalls"]["time-pos"]["count"] is None
        for name in z.namelist():
            assert b".mkv" not in z.read(name)


def test_missing_or_inactive_clocks_and_open_stall():
    t = Trace()
    for i in range(13):
        s = dict(t=i*.15, generation=1, playing=i!=3, seek_serial=i//3 if i<9 else 3,
                 speed=1.25, **{"time-pos":0 if i<9 else 2})
        if i<9:
            s["time-pos"] = i*.15
        t.detect(s)
        t.append("samples",s)
    stats = summarize(t.snapshot())["stalls"]
    assert stats["time-pos"]["count"] == 1
    assert .44 < stats["time-pos"]["max_s"] < .46
    assert stats["audio-pts"]["count"] is None
    assert sum(e["event"]=="stall" for e in t.events)==1


def test_overflow_and_mpv_property_api():
    t = Trace(capacity=1)
    t.event("a")
    t.event("b")
    assert t.snapshot()["lost"]["events"] == 1
    class Player:
        def _get_property(self,name):
            return {"time-pos":1.25}[name]
    assert prop(Player(),"time-pos")==1.25
    assert prop(Player(),"missing") is None


def test_dialog_controls_reset_export_and_close(qtbot, tmp_path, monkeypatch):
    from conftest import FakeBackend
    from PySide6.QtWidgets import QFileDialog
    from mediacraft import telemetry
    from mediacraft.ui.main_window import MainWindow

    w = MainWindow(FakeBackend())
    qtbot.addWidget(w)
    w.show()
    w.show_diagnostics()
    panel = w.diagnostics_dialog
    assert not panel.isModal() and telemetry.active is None
    panel.buttons[0].click()
    panel.buttons[3].click()
    t = telemetry.active
    assert any(e["event"]=="mark" for e in t.events)
    qtbot.waitUntil(lambda: len(t.samples)>1,timeout=10000)
    for i in (1,2,3,4,0):
        panel.tabs.setCurrentIndex(i)
        assert not panel.tabs.currentWidget().grab().isNull()
    panel.scale.setCurrentIndex(0)
    panel.options["process_cpu"].click()
    panel.buttons[1].click()
    assert t.done.is_set() and telemetry.active is None
    target = tmp_path/"diag.zip"
    monkeypatch.setattr(QFileDialog,"getSaveFileName",lambda *args:(str(target),""))
    panel.buttons[4].click()
    qtbot.waitUntil(lambda: not panel.saving)
    with ZipFile(target) as z:
        assert b'"mark"' in z.read("events.jsonl")
    panel.buttons[2].click()
    assert panel.session.trace is None
    panel.start()
    panel.close()
    assert telemetry.active is None and not panel.timer.isActive()
    w.close()
