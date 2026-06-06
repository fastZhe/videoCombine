"""
源视频播放器（Phase 2.4 后续）：选中源后可播放/拖动/标记起止/添加到时间轴/全屏预览。

复用 gui_preview.py 的 QMediaPlayer + QVideoWidget + QAudioOutput 模式。
不是输出预览，是源视频的浏览/选段工具。
"""
from __future__ import annotations

from pathlib import Path
from typing import Optional

from PySide6.QtCore import QEvent, Qt, QUrl, Signal
from PySide6.QtGui import QKeySequence, QShortcut
from PySide6.QtMultimedia import QAudioOutput, QMediaPlayer
from PySide6.QtMultimediaWidgets import QVideoWidget
from PySide6.QtWidgets import (
    QDoubleSpinBox, QHBoxLayout, QLabel, QMainWindow, QPushButton, QSizePolicy,
    QSlider, QVBoxLayout, QWidget,
)


class SourcePlayerPane(QWidget):
    """选中源视频后用：播放/暂停/scrub/音量/标起止/微调/添加到时间轴/全屏预览。

    信号：
        segmentAdded(float, float)  # 用户点了"添加"，emit (start_sec, end_sec)
        fullscreenToggled(bool)    # 用户点了"全屏预览"
        videoAspectChanged(float)  # load_video 后 emit 视频的 width/height 比
    """
    segmentAdded = Signal(float, float)
    fullscreenToggled = Signal(bool)
    videoAspectChanged = Signal(float)

    # 微调步长（秒）
    NUDGE_STEP = 0.1

    def __init__(self, parent=None):
        super().__init__(parent)
        self._current_path: Optional[str] = None
        self._mark_in: float = -1.0   # -1 = 未设
        self._mark_out: float = -1.0
        self._video_w: int = 0        # 视频原始宽
        self._video_h: int = 0        # 视频原始高
        # 全屏状态：用一个独立的 QMainWindow 装 QVideoWidget，避免对浮窗态 QDockWidget
        # 调 showFullScreen() 行为不可靠（macOS 上尤其）。
        self._fs_window: Optional[QMainWindow] = None
        self._fs_shortcut: Optional[QShortcut] = None
        self._main_layout: Optional[QVBoxLayout] = None
        self._build_ui()
        self._update_marks_label()
        # 在视频 widget 上装事件过滤器，用于全屏时双击退出
        self.video.installEventFilter(self)

    def _build_ui(self):
        v = QVBoxLayout(self)
        v.setContentsMargins(0, 0, 0, 0)
        v.setSpacing(4)
        # 视频：KeepAspectRatio 完整展示，必要时上下/左右留黑边（letterbox）
        self.video = QVideoWidget()
        self.video.setMinimumHeight(180)
        self.video.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Expanding)
        self.video.setAspectRatioMode(Qt.KeepAspectRatio)
        v.addWidget(self.video, 1)
        # 保留主布局引用，全屏退出时把 video 放回原位置（index 0）
        self._main_layout = v
        # 播放控制
        ctrl = QHBoxLayout()
        self.btn_play = QPushButton("▶")
        self.btn_play.setFixedWidth(36)
        self.btn_play.clicked.connect(self._toggle_play)
        ctrl.addWidget(self.btn_play)
        self.btn_fullscreen = QPushButton("⛶")
        self.btn_fullscreen.setFixedWidth(36)
        self.btn_fullscreen.setToolTip("全屏预览（视频填满屏幕，比例与视频一致）")
        self.btn_fullscreen.clicked.connect(self._toggle_fullscreen)
        ctrl.addWidget(self.btn_fullscreen)
        self.lbl_time = QLabel("00:00 / 00:00")
        self.lbl_time.setMinimumWidth(110)
        self.lbl_time.setStyleSheet("font-family: Menlo, monospace; font-size: 11px;")
        ctrl.addWidget(self.lbl_time)
        self.slider = QSlider(Qt.Horizontal)
        self.slider.setEnabled(False)
        self.slider.sliderMoved.connect(self._on_slider_moved)
        ctrl.addWidget(self.slider, 1)
        v.addLayout(ctrl)
        # 音量
        vol_box = QHBoxLayout()
        vol_box.addWidget(QLabel("音量:"))
        self.vol_slider = QSlider(Qt.Horizontal)
        self.vol_slider.setRange(0, 100)
        self.vol_slider.setValue(80)
        self.vol_slider.setMaximumWidth(150)
        self.vol_slider.valueChanged.connect(self._on_volume_changed)
        vol_box.addWidget(self.vol_slider)
        self.lbl_vol = QLabel("80%")
        self.lbl_vol.setMinimumWidth(36)
        vol_box.addWidget(self.lbl_vol)
        vol_box.addStretch()
        v.addLayout(vol_box)
        # 标起止
        mark_box = QHBoxLayout()
        self.btn_mark_in = QPushButton("⏮ 标起点")
        self.btn_mark_in.clicked.connect(self._mark_in_at_current)
        mark_box.addWidget(self.btn_mark_in)
        self.lbl_marks = QLabel("起点: —  终点: —  时长: —")
        self.lbl_marks.setStyleSheet("font-family: Menlo, monospace; font-size: 11px;")
        # 锁单行高度 + 锁固定宽度（最坏情况文本的宽度，避免数字长短变化时把"标终点"
        # 按钮挤来挤去、把上方 slider 顶动）。最长可能的文本用 QFontMetrics 算出来。
        from PySide6.QtCore import Qt as _Qt
        longest_text = "起点: 99999.99s  终点: 99999.99s  时长: 99999.99s"
        fm = self.lbl_marks.fontMetrics()
        marks_w = fm.horizontalAdvance(longest_text) + 8  # 8px 内边距缓冲
        self.lbl_marks.setFixedWidth(marks_w)
        # 加 tooltip：窄到放不下时鼠标悬停看完整文本
        self.lbl_marks.setToolTip(longest_text)
        self.lbl_marks.setTextInteractionFlags(_Qt.TextSelectableByMouse)
        mark_box.addWidget(self.lbl_marks, 0)  # stretch=0，宽度已被固定
        self.btn_mark_out = QPushButton("⏭ 标终点")
        self.btn_mark_out.clicked.connect(self._mark_out_at_current)
        mark_box.addWidget(self.btn_mark_out)
        v.addLayout(mark_box)
        # 微调（QDoubleSpinBox 直接编辑 + ± 按钮帧步进）
        nudge_box = QHBoxLayout()
        nudge_box.addWidget(QLabel("微调:"))
        nudge_box.addWidget(QLabel("起点"))
        self.spin_in = QDoubleSpinBox()
        self.spin_in.setRange(0, 99999)
        self.spin_in.setDecimals(2)
        self.spin_in.setSingleStep(self.NUDGE_STEP)
        self.spin_in.setEnabled(False)
        self.spin_in.valueChanged.connect(self._on_spin_in_changed)
        # spin_in/out 在 disabled→enabled 时部分主题会微调 sizeHint；锁死策略防抖
        self.spin_in.setSizePolicy(QSizePolicy.Fixed, QSizePolicy.Fixed)
        self.spin_in.setMinimumWidth(80)
        nudge_box.addWidget(self.spin_in)
        nudge_box.addWidget(QLabel("终点"))
        self.spin_out = QDoubleSpinBox()
        self.spin_out.setRange(0, 99999)
        self.spin_out.setDecimals(2)
        self.spin_out.setSingleStep(self.NUDGE_STEP)
        self.spin_out.setEnabled(False)
        self.spin_out.valueChanged.connect(self._on_spin_out_changed)
        self.spin_out.setSizePolicy(QSizePolicy.Fixed, QSizePolicy.Fixed)
        self.spin_out.setMinimumWidth(80)
        nudge_box.addWidget(self.spin_out)
        nudge_box.addStretch()
        v.addLayout(nudge_box)
        # 添加 + 状态
        add_box = QHBoxLayout()
        self.btn_add = QPushButton("+ 添加到时间轴")
        self.btn_add.setStyleSheet("font-weight: bold; padding: 4px 12px;")
        self.btn_add.setEnabled(False)
        self.btn_add.clicked.connect(self._add_segment_to_timeline)
        # 锁死 add 按钮的尺寸策略：disabled→enabled 时不会撑大/撑高
        self.btn_add.setSizePolicy(QSizePolicy.Fixed, QSizePolicy.Fixed)
        add_box.addStretch()
        add_box.addWidget(self.btn_add)
        v.addLayout(add_box)
        self.lbl_status = QLabel("选中源视频以预览")
        self.lbl_status.setStyleSheet("color: #666; font-size: 11px;")
        # 状态条也要锁固定宽度：避免状态文字变长变短把整个 SourcePlayerPane 的高度
        # 顶起来。最长可能的文本用 QFontMetrics 算出来。
        longest_status = "已添加: [99999.99s, 99999.99s)  标记已重置"  # 实际最长
        fm_s = self.lbl_status.fontMetrics()
        status_w = fm_s.horizontalAdvance(longest_status) + 8
        self.lbl_status.setFixedWidth(status_w)
        self.lbl_status.setMaximumHeight(self.lbl_status.sizeHint().height())
        self.lbl_status.setToolTip(longest_status)
        v.addWidget(self.lbl_status, 0, Qt.AlignLeft)
        # 播放器：必须显式 QAudioOutput（macOS 不设就没声）
        self.audio_output = QAudioOutput(self)
        self.player = QMediaPlayer(self)
        self.player.setVideoOutput(self.video)
        self.player.setAudioOutput(self.audio_output)
        self.audio_output.setVolume(0.8)
        self.player.durationChanged.connect(self._on_duration_changed)
        self.player.positionChanged.connect(self._on_position_changed)
        self.player.playbackStateChanged.connect(self._on_state)
        # 没有视频时把视频区显示个提示
        self._show_placeholder()

    # ---- 占位提示（没视频时灰色提示） ----

    def _show_placeholder(self, msg: str = "选中源视频以预览"):
        # 简单做法：标签盖在视频上
        if not hasattr(self, "_placeholder"):
            from PySide6.QtWidgets import QLabel as _QL
            self._placeholder = _QL(msg, self.video)
            self._placeholder.setAlignment(Qt.AlignCenter)
            self._placeholder.setStyleSheet("color: #888; font-size: 14px; background: rgba(0,0,0,0.05);")
        self._placeholder.setText(msg)
        self._placeholder.resize(self.video.size())
        self._placeholder.show()

    def _hide_placeholder(self):
        if hasattr(self, "_placeholder"):
            self._placeholder.hide()

    def resizeEvent(self, event):
        super().resizeEvent(event)
        if hasattr(self, "_placeholder") and self._placeholder.isVisible():
            self._placeholder.resize(self.video.size())

    def eventFilter(self, obj, event):
        """拦截：全屏窗口的关闭事件 + 视频 widget 的双击事件（用于退出全屏）。"""
        if obj is self._fs_window and event.type() == QEvent.Close:
            # 窗口正在关闭（点标题栏 × 或系统级退出全屏）→ 同步清理内部状态
            self._exit_fullscreen()
            return False  # 让关闭事件正常传播
        if obj is self.video and event.type() == QEvent.MouseButtonDblClick:
            if self._fs_window is not None:
                self._exit_fullscreen()
                return True
        return super().eventFilter(obj, event)

    # ---- 公共 API ----

    def load_video(self, path: str):
        """源表选中时调用，加载视频到 player，重置标记。"""
        self._current_path = path
        if not path or not Path(path).exists():
            self._show_placeholder(f"文件不存在: {path}")
            return
        url = QUrl.fromLocalFile(str(Path(path).resolve()))
        self.player.setSource(url)
        self._mark_in = -1.0
        self._mark_out = -1.0
        self._update_marks_label()
        self.lbl_status.setText(f"加载: {Path(path).name}")
        self._hide_placeholder()
        # 探测视频原始宽高（用于 dock 按比例 resize）
        try:
            from pipeline import probe_video_info
            info = probe_video_info(path)
            w_ = int(info.get("width", 0) or 0)
            h_ = int(info.get("height", 0) or 0)
            if w_ > 0 and h_ > 0:
                self._video_w, self._video_h = w_, h_
                self.videoAspectChanged.emit(w_ / h_)
        except Exception:
            pass

    def current_path(self) -> Optional[str]:
        return self._current_path

    def video_size(self) -> tuple:
        """返回 (width, height)，未加载时为 (0, 0)。"""
        return (self._video_w, self._video_h)

    def current_path(self) -> Optional[str]:
        return self._current_path

    # ---- 播放控制 ----

    def _toggle_play(self):
        if self.player.playbackState() == QMediaPlayer.PlayingState:
            self.player.pause()
        else:
            self.player.play()

    def _toggle_fullscreen(self):
        """切到全屏：内部用独立 QMainWindow 装 QVideoWidget。
        不再走 dock.showFullScreen()（浮窗态 QDockWidget 在 macOS 上不可靠）。"""
        if self._fs_window is None:
            self._enter_fullscreen()
        else:
            self._exit_fullscreen()

    def _enter_fullscreen(self):
        """新建顶层 QMainWindow，把 QVideoWidget 搬进去并 showFullScreen。"""
        if self._fs_window is not None or not self._current_path:
            return
        if not Path(self._current_path).exists():
            self.lbl_status.setText(f"文件不存在，无法全屏: {self._current_path}")
            return
        # 新建顶层全屏窗口
        self._fs_window = QMainWindow()
        self._fs_window.setWindowTitle(f"全屏预览 - {Path(self._current_path).name}")
        self._fs_window.setStyleSheet("QMainWindow { background-color: #000; }")
        # 把 video 从原父（SourcePlayerPane）脱离
        if self.video.parentWidget() is not None:
            self.video.setParent(None)
        # 放到全屏窗口
        self._fs_window.setCentralWidget(self.video)
        # 让 video 真正填满黑底（无控制条时上下不会留白条）
        self.video.setMinimumSize(0, 0)
        # Esc 退出全屏
        self._fs_shortcut = QShortcut(QKeySequence(Qt.Key_Escape), self._fs_window)
        self._fs_shortcut.setContext(Qt.ApplicationShortcut)
        self._fs_shortcut.activated.connect(self._exit_fullscreen)
        # 拦截窗口关闭事件（用户点标题栏关闭按钮也能正确退出）
        self._fs_window.installEventFilter(self)
        # 显示全屏
        self._fs_window.showFullScreen()
        # 重新设置 video output（reparent 后确保播放器连上新窗口）
        self.player.setVideoOutput(self.video)
        # 按钮文字切换为"退出全屏"图标
        self.btn_fullscreen.setText("⤢")
        self.fullscreenToggled.emit(True)

    def _exit_fullscreen(self):
        """退出全屏：把 QVideoWidget 搬回 SourcePlayerPane 的主布局。"""
        if self._fs_window is None:
            return
        # 从全屏窗口取出 video（takeCentralWidget 会自动 setParent(None)）
        self._fs_window.takeCentralWidget()
        # 放回主布局（原来在 index 0，stretch=1）
        if self._main_layout is not None:
            self._main_layout.insertWidget(0, self.video, 1)
        self.video.setMinimumHeight(180)
        # 清理全屏窗口
        self._fs_window.removeEventFilter(self)
        if self._fs_shortcut is not None:
            self._fs_shortcut.deleteLater()
            self._fs_shortcut = None
        self._fs_window.close()
        self._fs_window.deleteLater()
        self._fs_window = None
        # 重新连回原父（虽然 widget 自己的 surface 会跟随 parent window，
        # 但显式再 setVideoOutput 一次最稳）
        self.player.setVideoOutput(self.video)
        # 按钮文字切回"进入全屏"
        self.btn_fullscreen.setText("⛶")
        self.fullscreenToggled.emit(False)

    def set_fullscreen_state(self, is_full: bool):
        """保留旧 API 以兼容 MainWindow 调用（现在全屏状态由本类内部管理）。"""
        # 防御性更新按钮文字（正常情况下 _enter/_exit 内部已设置）
        self.btn_fullscreen.setText("⤢" if is_full else "⛶")

    def _on_slider_moved(self, pos_ms: int):
        self.player.setPosition(pos_ms)

    def _on_volume_changed(self, value: int):
        self.audio_output.setVolume(value / 100.0)
        self.lbl_vol.setText(f"{value}%")

    def _on_duration_changed(self, dur_ms: int):
        self.slider.setRange(0, dur_ms)
        self.slider.setEnabled(dur_ms > 0)
        if dur_ms > 0:
            total = dur_ms / 1000.0
            self.spin_in.setMaximum(total)
            self.spin_out.setMaximum(total)
        self._update_time_label()

    def _on_position_changed(self, pos_ms: int):
        if not self.slider.isSliderDown():
            self.slider.setValue(pos_ms)
        self._update_time_label()

    def _on_state(self, state):
        if state == QMediaPlayer.PlayingState:
            self.btn_play.setText("⏸")
        else:
            self.btn_play.setText("▶")

    def _update_time_label(self):
        dur = self.player.duration() // 1000
        pos = self.player.position() // 1000
        self.lbl_time.setText(f"{pos//60:02d}:{pos%60:02d} / {dur//60:02d}:{dur%60:02d}")

    # ---- 标起止 ----

    def _mark_in_at_current(self):
        if self.player.duration() <= 0:
            self.lbl_status.setText("请先等待视频加载完")
            return
        self._mark_in = self.player.position() / 1000.0
        # 如果终点已设且 ≤ 起点，重置
        if self._mark_out > 0 and self._mark_out <= self._mark_in:
            self._mark_out = -1.0
        self._update_marks_label()
        self.lbl_status.setText(f"标起点 @ {self._mark_in:.2f}s")
        self.btn_add.setEnabled(self._can_add())

    def _mark_out_at_current(self):
        if self.player.duration() <= 0:
            self.lbl_status.setText("请先等待视频加载完")
            return
        self._mark_out = self.player.position() / 1000.0
        if self._mark_in >= 0 and self._mark_out <= self._mark_in:
            self._mark_out = -1.0
            self.lbl_status.setText("终点必须 > 起点")
            return
        self._update_marks_label()
        self.lbl_status.setText(f"标终点 @ {self._mark_out:.2f}s")
        self.btn_add.setEnabled(self._can_add())

    def _update_marks_label(self):
        in_s = f"{self._mark_in:.2f}s" if self._mark_in >= 0 else "—"
        out_s = f"{self._mark_out:.2f}s" if self._mark_out >= 0 else "—"
        if self._mark_in >= 0 and self._mark_out >= 0:
            dur = self._mark_out - self._mark_in
            dur_s = f"{dur:.2f}s"
        else:
            dur_s = "—"
        self.lbl_marks.setText(f"起点: {in_s}  终点: {out_s}  时长: {dur_s}")
        # 同步 spin（不触发 valueChanged 循环）
        if self._mark_in >= 0:
            self.spin_in.blockSignals(True)
            self.spin_in.setValue(self._mark_in)
            self.spin_in.setEnabled(True)
            self.spin_in.blockSignals(False)
        else:
            self.spin_in.blockSignals(True)
            self.spin_in.setValue(0.0)
            self.spin_in.setEnabled(False)
            self.spin_in.blockSignals(False)
        if self._mark_out >= 0:
            self.spin_out.blockSignals(True)
            self.spin_out.setValue(self._mark_out)
            self.spin_out.setEnabled(True)
            self.spin_out.blockSignals(False)
        else:
            self.spin_out.blockSignals(True)
            self.spin_out.setValue(0.0)
            self.spin_out.setEnabled(False)
            self.spin_out.blockSignals(False)
        self.btn_add.setEnabled(self._can_add())

    def _can_add(self) -> bool:
        return (self._mark_in >= 0 and self._mark_out > 0
                and self._mark_out > self._mark_in
                and self._current_path is not None)

    def _on_spin_in_changed(self, value: float):
        self._mark_in = value
        # 如果终点 < 起点，重置终点
        if self._mark_out > 0 and self._mark_out <= self._mark_in:
            self._mark_out = -1.0
        self._update_marks_label()

    def _on_spin_out_changed(self, value: float):
        self._mark_out = value
        self._update_marks_label()

    def _add_segment_to_timeline(self):
        if not self._can_add():
            self.lbl_status.setText("请先标记合法的起点和终点")
            return
        # 保存当前值，因为重置会清掉
        start = self._mark_in
        end = self._mark_out
        self.segmentAdded.emit(start, end)
        # 重置标记
        self._mark_in = -1.0
        self._mark_out = -1.0
        self._update_marks_label()
        self.lbl_status.setText(f"已添加: [{start:.2f}s, {end:.2f}s)  标记已重置")
