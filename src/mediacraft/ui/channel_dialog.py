from dataclasses import replace

from PySide6.QtCore import Qt
from PySide6.QtGui import QColor, QIcon, QPixmap
from PySide6.QtWidgets import (
    QCheckBox, QColorDialog, QComboBox, QDialog, QDoubleSpinBox, QFormLayout, QGridLayout,
    QGroupBox, QHBoxLayout, QLabel, QPushButton, QScrollArea, QSpinBox, QVBoxLayout, QWidget,
)

from mediacraft.player.channels import Inset, Strip, inset_rect


class ChannelDialog(QDialog):
    def __init__(self, controller):
        super().__init__(controller.window)
        self.setStyleSheet("""
            QCheckBox::indicator:unchecked {
                background: #20232a;
                border: 1px solid #858e9e;
                border-radius: 2px;
                width: 12px;
                height: 12px;
            }
        """)
        self.controller = controller
        self.syncing = True
        self.setWindowTitle("マルチCH")
        layout = QVBoxLayout(self)
        form = QFormLayout()
        layout.addLayout(form)
        self.videos = controller.plan.choices("video")
        self.sounds = controller.plan.choices("audio")
        self.reference = self.combo(form, "基準映像", self.videos)
        if controller.window.preview:
            self.reference.setEnabled(False)
            self.reference.setToolTip("基準映像はコンポーザーで指定してください。")
        self.display = self.combo(form, "表示映像", self.videos)
        self.audio = self.combo(form, "選択音声", self.sounds)
        if len(self.videos) > 1:
            self.display.currentIndexChanged.disconnect(self.changed)
            self.display.currentIndexChanged.connect(self.select_video)
            layout.addWidget(self.video_panel())
        self.strips = []
        if self.sounds:
            self.audio.currentIndexChanged.disconnect(self.changed)
            self.audio.currentIndexChanged.connect(self.single)
            layout.addWidget(self.mixer_panel())
        self.status = QLabel()
        self.status.setTextFormat(Qt.TextFormat.PlainText)
        self.status.setWordWrap(True)
        layout.addWidget(self.status)
        self.sync(controller.plan)

    def video_panel(self):
        box = QGroupBox("ピクチャーインピクチャー")
        form = QFormLayout(box)
        self.pip = QCheckBox("小画面を表示")
        self.pip.toggled.connect(self.changed)
        self.swap = QPushButton("映像を入れ替え")
        self.swap.setAutoDefault(False)
        self.swap.clicked.connect(self.controller.exchange)
        self.swap.setToolTip("小画面をダブルクリックしても映像を入れ替えられます。")
        form.addRow(self.pip, self.swap)
        self.sub = self.combo(form, "小画面", self.videos)
        self.sub.currentIndexChanged.disconnect(self.changed)
        self.sub.currentIndexChanged.connect(self.select_video)
        self.corner = QComboBox()
        for name, code in [("右下", "br"), ("左下", "bl"), ("右上", "tr"), ("左上", "tl")]:
            self.corner.addItem(name, code)
        self.corner.addItem("自由配置", "custom")
        self.custom_position = (0., 0.)
        self.corner.setToolTip("映像上で小画面をドラッグして移動、辺や隅をドラッグして拡大・縮小できます。")
        self.corner.currentIndexChanged.connect(self.changed)
        form.addRow("位置", self.corner)
        self.percent = QDoubleSpinBox()
        self.percent.setRange(15, 55)
        self.percent.setSuffix(" %")
        self.percent.setValue(30)
        self.percent.valueChanged.connect(self.changed)
        form.addRow("幅", self.percent)
        row = QHBoxLayout()
        self.border = QCheckBox("枠線を表示")
        self.border.setChecked(True)
        self.border_color = QPushButton()
        self.border_color.setAutoDefault(False)
        self.border_color.setToolTip("枠線の色を選択")
        self.border_color.clicked.connect(self.choose_color)
        self.set_color("#FFFFFF")
        self.border_width = QSpinBox()
        self.border_width.setRange(1, 4)
        self.border_width.setValue(2)
        self.border_width.setSuffix(" px")
        self.border_width.setAccessibleName("枠線の太さ")
        self.border_width.setToolTip("基準映像のピクセル数（小画面の内側）")
        self.border.toggled.connect(self.border_color.setEnabled)
        self.border.toggled.connect(self.border_width.setEnabled)
        self.border.toggled.connect(self.changed)
        self.border_width.valueChanged.connect(self.changed)
        for widget in (self.border, self.border_color, self.border_width):
            row.addWidget(widget)
        form.addRow("枠線", row)
        return box

    def set_color(self, value):
        swatch = QPixmap(16, 16)
        swatch.fill(QColor(value))
        self.border_color.setIcon(QIcon(swatch))
        self.border_color.setText(value.upper())

    def choose_color(self):
        color = QColorDialog.getColor(QColor(self.border_color.text()), self, "枠線の色")
        if color.isValid() and self.controller.dialog is self:
            self.set_color(color.name())
            self.changed()

    def select_video(self, *_):
        if self.syncing:
            return
        if self.display.currentIndex() == self.sub.currentIndex():
            other = self.sub if self.sender() is self.display else self.display
            self.syncing = True
            other.setCurrentIndex(1 if not other.currentIndex() else 0)
            self.syncing = False
        self.changed()

    def mixer_panel(self):
        box = QGroupBox("音声ミキサー")
        layout = QVBoxLayout(box)
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        grid = QGridLayout()
        for col, title in enumerate(("有効", "ゲイン (dB)", "パン", "Mute", "Solo")):
            grid.addWidget(QLabel(title), 0, col)
        for row, track in enumerate(self.sounds, 1):
            label = track.label
            enabled = QCheckBox(f"CH {track.id}　{track.title[:14]}  ({track.channels} ch)")
            enabled.setToolTip(label)
            gain, pan = QSpinBox(), QSpinBox()
            gain.setRange(-60, 12)
            pan.setRange(-100, 100)
            description = ("モノラル音声を等電力で左右に振り分けます。" if track.channels == 1 else
                           "左右の音声を指定方向へ振り分けます。端点では左右の音声が片側に合成されます。")
            pan.setToolTip(f"左 −100 ／ 中央 0 ／ 右 +100\n{description}")
            widgets = (enabled, gain, pan, QCheckBox(), QCheckBox())
            self.strips.append(widgets)
            for col, w in enumerate(widgets):
                w.setAccessibleName(f"CH {track.id} " + ("有効", "ゲイン", "パン", "Mute", "Solo")[col])
                grid.addWidget(w, row, col)
                (w.toggled if isinstance(w, QCheckBox) else w.valueChanged).connect(self.changed)
            reset = QPushButton("中央・0 dB")
            reset.setAutoDefault(False)
            reset.clicked.connect(lambda _, g=gain, p=pan: (g.setValue(0), p.setValue(0)))
            grid.addWidget(reset, row, 5)
        content = QWidget()
        content.setLayout(grid)
        grid.setAlignment(Qt.AlignmentFlag.AlignTop)
        scroll.setWidget(content)
        scroll.setMinimumSize(max(490, content.sizeHint().width() + 28),
                              min(240, content.sizeHint().height() + 8))
        layout.addWidget(scroll)
        self.single_button = QPushButton("選択音声だけに戻す")
        self.single_button.setAutoDefault(False)
        self.single_button.clicked.connect(self.single)
        layout.addWidget(self.single_button)
        layout.addWidget(QLabel("ミックス時はステレオ出力。Mute を優先し、複数の Solo を併用できます。"))
        return box

    def single(self, *_):
        if not self.syncing:
            self.syncing = True
            self.set_strips(())
            self.syncing = False
            self.changed()

    def set_strips(self, mixer):
        for i, (enabled, gain, pan, mute, solo) in enumerate(self.strips):
            strip = mixer[i] if mixer else Strip(i == self.audio.currentIndex())
            enabled.setChecked(strip.enabled)
            gain.setValue(strip.gain)
            pan.setValue(strip.pan)
            mute.setChecked(strip.mute)
            solo.setChecked(strip.solo)

    def combo(self, form, name, tracks):
        box = QComboBox()
        for track in tracks:
            box.addItem(track.label, track.id)
        if not tracks:
            box.addItem("なし")
        box.setEnabled(len(tracks) > 1)
        box.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
        box.setMinimumContentsLength(22)
        box.currentIndexChanged.connect(self.changed)
        box.setMaximumWidth(520)
        form.addRow(name, box)
        return box

    def sync(self, plan):
        self.syncing = True
        self.plan = plan
        for widget, track in [(self.reference, plan.reference), (self.display, plan.display),
                              (self.audio, plan.audio)]:
            if track:
                widget.setCurrentIndex(widget.findData(track.id))
        if len(self.videos) > 1:
            self.pip.setChecked(bool(plan.inset))
            if plan.inset:
                self.sub.setCurrentIndex(self.sub.findData(plan.inset.track.id))
                self.corner.setCurrentIndex(self.corner.findData(plan.inset.corner))
                self.percent.setValue(plan.inset.percent)
                if plan.inset.corner == "custom":
                    self.custom_position = (plan.inset.x, plan.inset.y)
                else:
                    x, y, _, _ = inset_rect(plan.reference, plan.inset)
                    self.custom_position = (x / plan.reference.width, y / plan.reference.height)
                self.border.setChecked(plan.inset.border_enabled)
                self.set_color(plan.inset.border_color)
                self.border_width.setValue(plan.inset.border_width)
            elif self.sub.currentIndex() == self.display.currentIndex():
                self.sub.setCurrentIndex(1 if not self.display.currentIndex() else 0)
            self.swap.setEnabled(bool(plan.inset))
        self.set_strips(plan.mixer)
        self.status.setText("基準映像を変えるとA-Bを解除し、範囲内のチャプターを表示します。"
                            "フレーム番号は推定値です。" if self.videos else "音声のみ")
        self.syncing = False

    def changed(self, *_):
        if self.syncing:
            return
        mixer = tuple(Strip(on.isChecked(), gain.value(), pan.value(), mute.isChecked(), solo.isChecked())
                      for on, gain, pan, mute, solo in self.strips)
        if all(s == Strip(i == self.audio.currentIndex()) for i, s in enumerate(mixer)):
            mixer = ()
        inset = None
        if len(self.videos) > 1 and self.pip.isChecked():
            corner = self.corner.currentData()
            x, y = self.custom_position if corner == "custom" else (0., 0.)
            inset = Inset(self.videos[self.sub.currentIndex()], corner, self.percent.value(),
                          x=x, y=y, border_enabled=self.border.isChecked(),
                          border_color=self.border_color.text(), border_width=self.border_width.value())
        plan = replace(self.plan, mixer=mixer, inset=inset,
                       reference=self.videos[self.reference.currentIndex()] if self.videos else None,
                       display=self.videos[self.display.currentIndex()] if self.videos else None,
                       audio=self.sounds[self.audio.currentIndex()] if self.sounds else None)
        self.status.setText("変更を反映中…")
        self.controller.change(plan)
