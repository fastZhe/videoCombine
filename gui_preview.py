"""
预览播放器（Phase 2.3）：低码率快速渲染 + QMediaPlayer 播放。

设计：
- 复用 pipeline.render，传入低码率 OutputConfig 副本
- 复用 RenderWorker 线程模式
- 渲染完成后自动切到预览 tab 播放
- 失败时弹错误
"""
from __future__ import annotations

import dataclasses
import tempfile
from pathlib import Path
from typing import Optional

from PySide6.QtCore import QUrl, Signal
from PySide6.QtMultimedia import QAudioOutput, QMediaPlayer
from PySide6.QtMultimediaWidgets import QVideoWidget
from PySide6.QtWidgets import (
    QHBoxLayout, QLabel, QPushButton, QSlider, QVBoxLayout, QWidget,
)
from PySide6.QtCore import Qt


class PreviewPane(QWidget):
    """预览播放器面板：视频 + 播放控制 + 状态条"""
    previewReady = Signal(str)  # 渲染成功 → output path

    def __init__(self, parent=None):
        super().__init__(parent)
        self._build_ui()
        self._current_path: Optional[str] = None

    def _build_ui(self):
        v = QVBoxLayout(self)
        v.setContentsMargins(0, 0, 0, 0)
        # 显式不透明灰底，避免预览 tab 透到主界面
        self.setAutoFillBackground(True)
        self.setStyleSheet("QWidget { background-color: #2b2b2b; }")
        # 视频区
        self.video = QVideoWidget(self)
        self.video.setMinimumHeight(240)
        self.video.setAutoFillBackground(True)
        self.video.setStyleSheet("background-color: #000;")
        v.addWidget(self.video, 1)
        # 播放控制
        ctrl = QHBoxLayout()
        self.btn_play = QPushButton("播放")
        self.btn_play.setEnabled(False)
        self.btn_play.clicked.connect(self._toggle_play)
        self.lbl_time = QLabel("00:00 / 00:00")
        self.lbl_time.setMinimumWidth(120)
        self.slider = QSlider(Qt.Horizontal)
        self.slider.setEnabled(False)
        self.slider.sliderMoved.connect(self._on_slider_moved)
        ctrl.addWidget(self.btn_play)
        ctrl.addWidget(self.lbl_time)
        ctrl.addWidget(self.slider, 1)
        v.addLayout(ctrl)
        # 音量控制
        vol_box = QHBoxLayout()
        vol_box.addWidget(QLabel("音量:"))
        self.vol_slider = QSlider(Qt.Horizontal)
        self.vol_slider.setRange(0, 100)
        self.vol_slider.setValue(80)   # 默认 80%
        self.vol_slider.setMaximumWidth(150)
        self.vol_slider.valueChanged.connect(self._on_volume_changed)
        vol_box.addWidget(self.vol_slider)
        self.lbl_vol = QLabel("80%")
        self.lbl_vol.setMinimumWidth(40)
        vol_box.addWidget(self.lbl_vol)
        vol_box.addStretch()
        v.addLayout(vol_box)
        # 状态
        self.lbl_status = QLabel("就绪")
        v.addWidget(self.lbl_status)
        # 播放器：必须显式设 QAudioOutput（macOS 上不设就没声）+ 设默认音量
        self.audio_output = QAudioOutput(self)
        self.player = QMediaPlayer(self)
        self.player.setVideoOutput(self.video)
        self.player.setAudioOutput(self.audio_output)
        self.audio_output.setVolume(0.8)
        self.player.durationChanged.connect(self._on_duration_changed)
        self.player.positionChanged.connect(self._on_position_changed)
        self.player.mediaStatusChanged.connect(self._on_media_status)
        self.player.playbackStateChanged.connect(self._on_state)

    def load_and_play(self, path: str):
        """加载并播放给定路径的视频文件。"""
        self._current_path = path
        self.lbl_status.setText(f"加载: {Path(path).name}")
        url = QUrl.fromLocalFile(str(Path(path).resolve()))
        self.player.setSource(url)
        self.btn_play.setEnabled(True)

    def stop(self):
        self.player.stop()
        self.btn_play.setText("播放")

    def set_status(self, text: str):
        self.lbl_status.setText(text)

    def _toggle_play(self):
        if self.player.playbackState() == QMediaPlayer.PlayingState:
            self.player.pause()
        else:
            self.player.play()

    def _on_slider_moved(self, pos: int):
        self.player.setPosition(pos)

    def _on_volume_changed(self, value: int):
        """音量滑块：0-100 → 0.0-1.0"""
        vol = value / 100.0
        self.audio_output.setVolume(vol)
        self.lbl_vol.setText(f"{value}%")

    def _on_duration_changed(self, dur_ms: int):
        self.slider.setRange(0, dur_ms)
        if dur_ms > 0:
            self.slider.setEnabled(True)
        self._update_time_label(0, dur_ms)

    def _on_position_changed(self, pos_ms: int):
        if not self.slider.isSliderDown():
            self.slider.setValue(pos_ms)
        self._update_time_label(pos_ms, self.player.duration())

    def _on_media_status(self, status):
        if status == QMediaPlayer.EndOfMedia:
            self.btn_play.setText("播放")
        elif status == QMediaPlayer.LoadedMedia:
            # 自动开始播放
            self.player.play()

    def _on_state(self, state):
        if state == QMediaPlayer.PlayingState:
            self.btn_play.setText("暂停")
        else:
            self.btn_play.setText("播放")

    def _update_time_label(self, pos_ms: int, dur_ms: int):
        def fmt(ms: int) -> str:
            s = ms // 1000
            return f"{s // 60:02d}:{s % 60:02d}"
        self.lbl_time.setText(f"{fmt(pos_ms)} / {fmt(dur_ms)}")
