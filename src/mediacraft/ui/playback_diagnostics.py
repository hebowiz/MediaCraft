"""Nonmodal, opt-in view. No timer or mpv observers until the user starts."""
import json
from pathlib import Path
from time import perf_counter
from itertools import islice

from PySide6.QtCore import QPointF, QRectF, Qt, QThreadPool, QTimer, Signal
from PySide6.QtGui import QColor, QPainter, QPen, QPolygonF
from PySide6.QtWidgets import (
    QCheckBox, QComboBox, QDialog, QFileDialog, QGridLayout, QHBoxLayout, QLabel,
    QPlainTextEdit, QPushButton, QSlider, QTabWidget, QVBoxLayout, QWidget,
)

from mediacraft.diagnostics import Session, intervals, save_zip, summarize

SERIES = {
    "time-pos": ("再生位置 (秒)", 1),
    "demuxer-cache-duration": ("先読み (秒)", 1),
    "process_read": ("読込 (MB/s)", 1e-6),
    "estimated-vf-fps": ("推定 FPS", 1),
    "frame-drop-count": ("描画ドロップ", 1),
    "process_cpu": ("CPU (%)", 1),
    "gpu_3D": ("GPU 3D (%)", 1),
    "gpu_VideoDecode": ("GPU 復号 (%)", 1),
    "disk_busy": ("ドライブ (%)", 1),
    "avsync": ("A/V 差 (ms)", 1000),
}


def fmt(value, digits=2, scale=1):
    if value is None:
        return "—"
    if isinstance(value, bool):
        return "ON" if value else "OFF"
    if isinstance(value, (float,int)):
        return f"{value*scale:.{digits}f}"
    return str(value)


class Timeline(QWidget):
    def __init__(self):
        super().__init__()
        self.setMinimumHeight(310)
        self.rows = []
        self.keys = list(SERIES)
        self.start = 0
        self.seconds = 60

    def paintEvent(self, event):
        p = QPainter(self)
        p.fillRect(self.rect(), QColor("#13202e"))
        area = self.rect().adjusted(253,12,-29,-29)
        x = lambda t: area.left() + area.width()*(t-self.start)/self.seconds
        h = area.height()/max(1,len(self.keys))
        p.setPen(QColor("#9bb3c8"))
        for i in range(6):
            t = self.start+self.seconds*i/5
            p.drawText(QPointF(x(t)-14,area.bottom()+21),f"{t:.0f}s")
        for a,b,_ in intervals(self.rows)[1]:
            p.fillRect(QRectF(x(a),area.top(),max(x(b)-x(a),2),area.height()),QColor("#943642"))
        for row in self.rows:
            if row.get("paused-for-cache"):
                p.fillRect(QRectF(x(row["t"]),area.top(),2,area.height()),QColor("#e7aa41"))
        for i,k in enumerate(self.keys):
            label, scale = SERIES[k]
            top = area.top()+i*h
            data = [(s["t"],s[k]*scale,s["generation"]) for s in self.rows if s.get(k) is not None]
            p.setPen(QColor("#3d5367"))
            p.drawLine(QPointF(area.left(),top+h),QPointF(area.right(),top+h))
            p.setPen(QColor("#dfeefa"))
            p.drawText(QPointF(10,top+h*.6),label)
            if not data:
                p.drawText(QPointF(area.left()+4,top+h*.6),"未取得")
                continue
            low, high = min(v for _,v,_ in data), max(v for _,v,_ in data)
            p.setPen(QPen(QColor("#58d4c6"),1.5))
            points = QPolygonF()
            previous = None
            for t,v,generation in data:
                if previous and (generation!=previous[1] or t-previous[0]>1.6):
                    p.drawPolyline(points)
                    points.clear()
                previous = t,generation
                points.append(QPointF(x(t),top+h-5-(v-low)*(h-10)/max(.001,high-low)))
            p.drawPolyline(points)
            p.setPen(QColor("#c6dfed"))
            p.drawText(QPointF(126,top+h*.6),f"{low:.2f} ～ {high:.2f}")
        p.end()


class DiagnosticsDialog(QDialog):
    saved = Signal(str)

    def __init__(self, window):
        super().__init__(window)
        self.setWindowTitle("再生診断")
        self.resize(840,645)
        self.session = Session(window)
        self.saving = False
        self.saved.connect(self.finished_save)
        layout = QVBoxLayout(self)
        actions = QHBoxLayout()
        layout.addLayout(actions)
        self.buttons = []
        for label, fn in (("開始",self.start),("停止",self.stop),("リセット",self.reset),
                          ("問題箇所をマーク",self.mark),("ログを保存…",self.export)):
            button = QPushButton(label)
            button.setAutoDefault(False)
            button.clicked.connect(fn)
            actions.addWidget(button)
            self.buttons.append(button)
        self.pictures = QCheckBox("映像の変化も推定する（負荷増）")
        self.pictures.setToolTip("合成映像の変化を比較します。静止した場面も停滞候補になります。画像は保存しません。")
        actions.addWidget(self.pictures)
        self.state = QLabel()
        self.state.setTextFormat(Qt.TextFormat.PlainText)
        layout.addWidget(self.state)
        self.tabs = QTabWidget()
        layout.addWidget(self.tabs)
        self.overview = self.text_page("概要")
        page = QWidget()
        self.tabs.addTab(page, "グラフ")
        box = QVBoxLayout(page)
        self.options = {}
        grid = QGridLayout()
        box.addLayout(grid)
        for i,(key,(name,_)) in enumerate(SERIES.items()):
            option = QCheckBox(name, checked=True)
            self.options[key] = option
            grid.addWidget(option,i//5,i%5)
            option.toggled.connect(self.draw)
        self.plot = Timeline()
        box.addWidget(self.plot)
        zoom = QHBoxLayout()
        box.addLayout(zoom)
        self.scale = QComboBox()
        self.scale.addItems(["15 秒","30 秒","60 秒","120 秒","300 秒"])
        self.scale.setCurrentIndex(2)
        self.scroll = QSlider(Qt.Orientation.Horizontal)
        self.scroll.setRange(0,1000)
        self.scroll.setValue(1000)
        self.scale.currentIndexChanged.connect(self.draw)
        self.scroll.valueChanged.connect(self.draw)
        zoom.addWidget(QLabel("表示範囲"))
        zoom.addWidget(self.scale)
        zoom.addWidget(self.scroll)
        zoom.addWidget(QLabel("右端で追従"))
        box.addWidget(QLabel("赤は再生位置の停滞、黄はキャッシュ待ち。縦軸は各項目の表示範囲で自動調整します。"))
        self.tasks = self.text_page("処理状況")
        self.events = self.text_page("イベント")
        self.summary = self.text_page("集計")
        self.note = QLabel("記録はこのPC内のみです。ZIPにはファイル名、映像、音声を含めません。")
        self.note.setWordWrap(True)
        layout.addWidget(self.note)
        self.timer = QTimer(self,interval=500)
        self.timer.timeout.connect(self.refresh)
        self.tabs.currentChanged.connect(self.refresh)
        self.refresh()

    def text_page(self,title):
        page = QPlainTextEdit(readOnly=True)
        page.setLineWrapMode(QPlainTextEdit.LineWrapMode.NoWrap)
        self.tabs.addTab(page,title)
        return page

    def start(self):
        self.session.start(self.pictures.isChecked())
        self.timer.start()
        self.refresh()

    def stop(self):
        self.timer.stop()
        self.session.stop()
        self.refresh()

    def reset(self):
        running = self.timer.isActive()
        self.stop()
        self.session.trace = None
        for page in (self.overview,self.tasks,self.events,self.summary):
            page.clear()
        self.plot.rows = []
        self.plot.update()
        self.scroll.setValue(1000)
        if running:
            self.start()
        else:
            self.refresh()

    def mark(self):
        self.session.trace.event("mark")
        self.note.setText("問題箇所を記録しました。イベント一覧で mark を確認できます。")

    def done(self, code):
        self.stop()
        super().done(code)

    def draw(self):
        tr = self.session.trace
        if not tr:
            return
        p = self.plot
        p.seconds = int(self.scale.currentText().split()[0])
        with tr.lock:
            rows = list(tr.samples)
        end = rows[-1]["t"] if rows else 0
        p.start = max(0,end-p.seconds)*self.scroll.value()/1000
        p.rows = [s for s in rows if p.start<=s["t"]<=p.start+p.seconds]
        p.keys = [k for k,o in self.options.items() if o.isChecked()]
        p.update()

    def refresh(self):
        tr = self.session.trace
        running = self.timer.isActive()
        self.pictures.setEnabled(not running)
        for btn,enable in zip(self.buttons,(not running, running, bool(tr), running, bool(tr) and not self.saving)):
            btn.setEnabled(enable)
        if not tr:
            self.state.setText("未開始　ファイルを開く前から記録できます。")
            self.overview.setPlainText("［開始］を押すと、再生・読み込み・PCの負荷を記録します。\n"
                                      "再生が止まったら［問題箇所をマーク］を押してください。")
            return
        with tr.lock:
            recent = list(islice(reversed(tr.samples),24))
            events = list(islice(reversed(tr.events),300))
            active = list(tr.active.values())
            lost = dict(tr.lost)
        now = perf_counter()
        t = now-tr.start if running else max(events[0]["t"] if events else 0,recent[0]["t"] if recent else 0)
        label = "記録中" if running else "停止中"
        if running and not tr.thread.is_alive():
            label = "サンプル取得停止（イベント記録中）"
        self.state.setText(f"{label}　{t:.1f} 秒　ファイル切替番号 {tr.generation}　"
                           f"上書き済み　イベント {lost['events']} 件 ／ サンプル {lost['samples']} 件")
        page = self.tabs.currentWidget()
        if page is self.overview:
            r = {}
            for row in reversed(recent):
                if row["generation"] == tr.generation:
                    r.update(row)
            with tr.lock:
                req = next((e for e in reversed(tr.events) if e["event"]=="file.size" and e["generation"]==tr.generation),{})
            path = self.session.window._controller.current_file
            if running:
                self.filename = path.name if path else "未選択"
            val = lambda key, digits=2, scale=1: fmt(r.get(key),digits,scale)
            selected = "　".join(f"{v['type']} {v['id']} ({v['codec']})" for v in r.get("tracks",[]) if v["selected"])
            page.setPlainText("\n".join((
                f"{getattr(self,'filename','未選択')}　{fmt(req.get('size'),2,1e-9)} GB",
                f"{val('state')}　位置 {val('time-pos')} 秒　速度 {val('speed')} 倍　設定待ち {val('start_pending')}",
                f"{val('video-codec')}　{val('width',0)} × {val('height',0)}　素材 {val('container-fps')} fps",
                f"音声 {val('audio-codec-name')}　{val('audio-params/samplerate',0)} Hz　{val('current-ao')}",
                f"選択CH　{selected or '—'}",
                f"PiP {val('pip')}　ミキサー {val('mixer')}　独立出力 {val('worker_count',0)}",
                f"ハードウェア復号 {val('hwdec-current')}　描画 {val('current-vo')}",
                "",
                f"フィルター出力の推定 {val('estimated-vf-fps')} fps　復号ドロップ {val('decoder-frame-drop-count',0)}"
                f"　描画ドロップ {val('frame-drop-count',0)}",
                f"先読み {val('demuxer-cache-duration')} 秒　{val('cache_fw-bytes',2,1e-6)} MB　"
                f"キャッシュ待ち {val('paused-for-cache')}　A/V 差 {val('avsync',2,1000)} ms",
                f"CPU 全体 {val('cpu',1)} %　Player {val('process_cpu',1)} %　メモリ {val('rss',0,1e-6)} MB",
                f"GPU 3D {val('gpu_3D',1)} %　復号 {val('gpu_VideoDecode',1)} %　コピー {val('gpu_Copy',1)} %",
                f"読込　Player {val('process_read',2,1e-6)} MB/s　ドライブ {val('disk_read',2,1e-6)} MB/s",
                f"ドライブ稼働率 {val('disk_busy',1)} %　応答 {val('disk_response',1,1000)} ms　キュー {val('disk_queue')}",
                "", "— は未取得です。推定 fps は画面に表示したフレーム数とは異なります。")))
        elif page is self.tasks:
            page.setPlainText("\n".join(f"{r.get('file') or '—'}　{r['task']}　{t+tr.start-start:.2f} 秒"
                                          for start,r in active) or "実行中の計測対象はありません。")
        elif page is self.events:
            page.setPlainText("\n".join(
                f"{e['t']:9.3f}   #{e['generation']}   {e['event']}   "+
                json.dumps({k:v for k,v in e.items() if k not in ('generation','t','event')},ensure_ascii=False)
                for e in events))
        elif page is self.summary:
            # Recalculate the entire retained window only on request or stop.
            if running and self.sender() is self.timer:
                return
            data = summarize(tr.snapshot())
            m = data["metrics"]
            lines = ["集計タブを開いた時点の記録（停止時に更新）", ""]
            for load in data["loads"]:
                lines.append(f"{load['file']}　読込 {fmt(load.get('FILE_LOADED'),3)} 秒　"
                             f"位置進行 {fmt(load.get('advancing'),3)} 秒　一覧 {fmt(load.get('chapters.list'),3)} 秒")
            for key,title in (("time-pos","再生位置"),("audio-pts","音声時刻"),("video-frame-info/pts","映像時刻"),
                              ("picture_changes","映像の変化（推定・静止場面を含む）")):
                s = data["stalls"][key]
                lines.extend(("",f"{title}　停滞 {fmt(s['count'],0)} 回　合計 {fmt(s['total_s'])} 秒　"
                              f"最大 {fmt(s['max_s'])} 秒　平均間隔 {fmt(s['mean_interval_s'])} 秒",
                              f"観測対象 {s['observed_s']:.2f} 秒　停滞率 {fmt(s['rate'],2,100)} %"))
            lines.extend(("",f"描画ドロップ増分 {fmt(m['frame-drop-count'],0)}　読込 {fmt(m['read_bytes'],1,1e-6)} MB",
                          f"平均 CPU {fmt(m.get('process_cpu',{}).get('mean'))} %　"
                          f"GPU 3D {fmt(m.get('gpu_3D',{}).get('mean'))} %",
                          "記録した事象　"+("、".join(data["issues"]) or "なし")))
            page.setPlainText("\n".join(lines))
        else:
            self.draw()

    def export(self):
        name,_ = QFileDialog.getSaveFileName(self,"診断ログを保存","MediaCraft-diagnostics.zip","ZIP (*.zip)")
        if not name:
            return
        if Path(name).suffix.lower() != ".zip":
            self.note.setText("保存先には拡張子 .zip のファイルを指定してください。")
            return
        data = self.session.trace.snapshot()
        self.saving = True
        self.note.setText("保存中…")
        self.refresh()
        def write():
            try:
                save_zip(Path(name),data)
                self.saved.emit("診断ログを保存しました。")
            except Exception as exc:
                self.saved.emit(f"診断ログを保存できません。{exc}")
        QThreadPool.globalInstance().start(write)

    def finished_save(self, message):
        self.saving = False
        self.note.setText(message)
        self.refresh()
