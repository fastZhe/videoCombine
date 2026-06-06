"""
帧级选择（Phase 2.2 v3）：视窗懒加载 + 翻页

- 默认只渲染当前窗口（~15 帧 @ 1fps = 15s）
- 顶部"时间位置滑块" + "← 上一页 / 下一页 →" 按钮
- 翻页/拖动滑块时按需 ffmpeg 抽该时间点附近的帧
- 每次显示窗口下方有"窗口: [Xs, Ys]" 提示
- 错误时显示完整 stderr 便于排查
"""
from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
from pathlib import Path
from typing import List, Optional, Tuple

from PySide6.QtCore import Qt, Signal
from PySide6.QtGui import QPixmap
from PySide6.QtWidgets import (
    QApplication, QDialog, QHBoxLayout, QLabel, QPushButton, QScrollArea, QSlider, QVBoxLayout, QWidget,
)

THUMB_W = 160
WINDOW_FRAMES = 15          # 一次渲染 15 帧
WINDOW_FPS = 1.0            # 1fps 采样
WINDOW_SEC = WINDOW_FRAMES / WINDOW_FPS   # 15 秒


class ClickableLabel(QWidget):
    """缩略图 + 下方时间标签。整块可点击。"""
    clicked = Signal(float)   # 发出该缩略图对应的时间（秒）

    def __init__(self, time: float, parent=None):
        super().__init__(parent)
        self.time = time
        self._build()

    def _build(self):
        v = QVBoxLayout(self)
        v.setContentsMargins(1, 1, 1, 1)
        v.setSpacing(0)
        self.img = QLabel()
        self.img.setAlignment(Qt.AlignCenter)
        # 内层 label 透明传鼠标事件到外层 QWidget（确保任何位置点击都触发）
        self.img.setAttribute(Qt.WA_TransparentForMouseEvents, True)
        v.addWidget(self.img)
        self.time_label = QLabel()
        self.time_label.setAlignment(Qt.AlignCenter)
        self.time_label.setStyleSheet("color: #555; font-size: 10px;")
        self.time_label.setAttribute(Qt.WA_TransparentForMouseEvents, True)
        v.addWidget(self.time_label)
        self.setStyleSheet("border: 3px solid transparent; padding: 0;")
        self.setFixedWidth(THUMB_W + 6)
        self.setMouseTracking(True)
        self.time_label.setText(f"{self.time:.1f}s")

    def set_pixmap(self, pm: QPixmap):
        h = int(THUMB_W * pm.height() / pm.width()) if pm.width() else THUMB_W
        self.img.setPixmap(pm)
        self.img.setFixedSize(THUMB_W, h)

    def set_highlight(self, kind: Optional[str]):
        """None / 'start' / 'end' / 'both'"""
        if kind is None:
            self.setStyleSheet("border: 3px solid transparent; padding: 0;")
        elif kind == 'start':
            self.setStyleSheet("border: 3px solid #4caf50; padding: 0;")
        elif kind == 'end':
            self.setStyleSheet("border: 3px solid #f44336; padding: 0;")
        elif kind == 'both':
            self.setStyleSheet("border: 3px solid #ff9800; padding: 0;")

    def mousePressEvent(self, event):
        if event.button() == Qt.LeftButton:
            self.clicked.emit(self.time)
        super().mousePressEvent(event)


class LazyThumbnailStrip(QWidget):
    """缩略图条：只渲染当前窗口。翻页/拖动滑块时外部调 set_window 加载新窗口。"""
    thumbnailClicked = Signal(float)

    def __init__(self, parent=None):
        super().__init__(parent)
        self._scroll = QScrollArea(self)
        self._scroll.setWidgetResizable(True)
        self._scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAsNeeded)
        self._scroll.setVerticalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self._scroll.setFixedHeight(THUMB_W + 36)
        self._inner = QWidget()
        self._inner_layout = QHBoxLayout(self._inner)
        self._inner_layout.setContentsMargins(4, 4, 4, 4)
        self._inner_layout.setSpacing(2)
        self._scroll.setWidget(self._inner)
        v = QVBoxLayout(self)
        v.setContentsMargins(0, 0, 0, 0)
        v.addWidget(self._scroll)
        self.window_label = QLabel("—")
        self.window_label.setStyleSheet("color: #666; font-size: 11px;")
        v.addWidget(self.window_label)
        self._labels: List[ClickableLabel] = []
        self._times: List[float] = []

    def set_window(self, pixmaps: List[QPixmap], times: List[float]):
        # 清旧
        for i in reversed(range(self._inner_layout.count())):
            item = self._inner_layout.itemAt(i)
            if item:
                w = item.widget()
                if w:
                    w.setParent(None)
                    w.deleteLater()
        self._labels.clear()
        self._times = times
        for i, pm in enumerate(pixmaps):
            lbl = ClickableLabel(times[i] if i < len(times) else 0.0)
            lbl.set_pixmap(pm)
            lbl.clicked.connect(self._on_label_clicked)
            self._inner_layout.addWidget(lbl)
            self._labels.append(lbl)
        if times:
            self.window_label.setText(
                f"窗口: [{times[0]:.1f}s, {times[-1]:.1f}s]   ({len(times)} 帧)"
            )
        else:
            self.window_label.setText("窗口: (空)")

    def highlight_start_end(self, start_time: Optional[float], end_time: Optional[float]):
        """根据当前窗口里的时间，找最接近的缩略图打高亮（start/end 不在当前窗口就不亮）"""
        if not self._times:
            return
        start_idx = self._nearest_idx(start_time) if start_time is not None else -1
        end_idx = self._nearest_idx(end_time) if end_time is not None else -1
        for i, lbl in enumerate(self._labels):
            if i == start_idx and i == end_idx:
                lbl.set_highlight('both')
            elif i == start_idx:
                lbl.set_highlight('start')
            elif i == end_idx:
                lbl.set_highlight('end')
            else:
                lbl.set_highlight(None)

    def _nearest_idx(self, target_time: Optional[float]) -> int:
        if target_time is None or not self._times:
            return -1
        best_i, best_d = -1, float("inf")
        for i, t in enumerate(self._times):
            d = abs(t - target_time)
            if d < best_d:
                best_d = d
                best_i = i
        return best_i

    def _on_label_clicked(self, time: float):
        self.thumbnailClicked.emit(time)


class FrameSelectDialog(QDialog):
    """缩略图条选起点/终点（懒加载版）

    用法：
        dlg = FrameSelectDialog(parent, video_path, start, end, total_dur, fps)
        if dlg.exec() == QDialog.Accepted:
            new_start, new_end = dlg.get_result()
    """
    MODE_START = "start"
    MODE_END = "end"

    def __init__(
        self,
        parent: Optional[QWidget],
        video_path: str,
        current_start: float,
        current_end: float,         # 0 = 到末尾
        total_duration: float,
        fps: float,
    ):
        super().__init__(parent)
        self.setWindowTitle("选起止（精确到帧）")
        self.resize(720, 340)
        self.video_path = video_path
        self.total_duration = max(0.001, total_duration)
        self.fps = max(1, int(round(fps)))
        # 默认起止 = 视频头尾
        self.result_start: float = 0.0
        self.result_end: float = self.total_duration
        self._mode: str = self.MODE_START

        # 当前窗口中心（初始在视频 1/4 处，更容易看到中间和后半段）
        self._center_time = self.total_duration / 4.0

        self._build_ui()
        self._load_window()  # 初始抽帧

    def _build_ui(self):
        v = QVBoxLayout(self)
        # 信息
        info = QLabel(
            f"视频: {Path(self.video_path).name}   "
            f"fps: {self.fps}   "
            f"全片: [0.0s, {self.total_duration:.1f}s]   "
            f"每窗口 {WINDOW_FRAMES} 帧 @ {WINDOW_FPS} fps"
        )
        v.addWidget(info)
        # 模式按钮
        mode_box = QHBoxLayout()
        mode_box.addWidget(QLabel("当前模式:"))
        self.btn_mode_start = QPushButton("设起点")
        self.btn_mode_end = QPushButton("设终点")
        for b in (self.btn_mode_start, self.btn_mode_end):
            b.setCheckable(True)
            b.setAutoExclusive(True)
            b.setStyleSheet("padding: 6px 16px;")
        self.btn_mode_start.clicked.connect(lambda: self._set_mode(self.MODE_START))
        self.btn_mode_end.clicked.connect(lambda: self._set_mode(self.MODE_END))
        mode_box.addWidget(self.btn_mode_start)
        mode_box.addWidget(self.btn_mode_end)
        mode_box.addStretch()
        v.addLayout(mode_box)
        # 缩略图条
        self.strip = LazyThumbnailStrip()
        self.strip.thumbnailClicked.connect(self._on_thumb_clicked)
        v.addWidget(self.strip)
        # 翻页 / 滑块
        nav_box = QHBoxLayout()
        self.btn_prev = QPushButton("← 上一页")
        self.btn_prev.clicked.connect(self._on_prev)
        nav_box.addWidget(self.btn_prev)
        self.pos_slider = QSlider(Qt.Horizontal)
        self.pos_slider.setRange(0, int(self.total_duration))
        self.pos_slider.setValue(int(self._center_time))
        self.pos_slider.setToolTip("拖动跳到指定时间；窗口会自动加载该时间点附近的帧")
        self.pos_slider.valueChanged.connect(self._on_slider_changed)
        nav_box.addWidget(self.pos_slider, 1)
        self.btn_next = QPushButton("下一页 →")
        self.btn_next.clicked.connect(self._on_next)
        nav_box.addWidget(self.btn_next)
        v.addLayout(nav_box)
        # 状态
        self.status_label = QLabel("就绪")
        v.addWidget(self.status_label)
        # 按钮
        btn_box = QHBoxLayout()
        btn_box.addStretch()
        self.btn_cancel = QPushButton("取消")
        self.btn_cancel.clicked.connect(self.reject)
        btn_box.addWidget(self.btn_cancel)
        self.btn_ok = QPushButton("应用")
        self.btn_ok.setDefault(True)
        self.btn_ok.setStyleSheet("font-weight: bold; padding: 6px 20px;")
        self.btn_ok.clicked.connect(self._on_ok)
        btn_box.addWidget(self.btn_ok)
        v.addLayout(btn_box)
        # 初始激活"设起点"
        self._set_mode(self.MODE_START)

    def _set_mode(self, mode: str):
        self._mode = mode
        if mode == self.MODE_START:
            self.btn_mode_start.setChecked(True)
        else:
            self.btn_mode_end.setChecked(True)
        self._update_status()

    def _on_prev(self):
        self._center_time = max(0.0, self._center_time - WINDOW_SEC)
        self.pos_slider.blockSignals(True)
        self.pos_slider.setValue(int(self._center_time))
        self.pos_slider.blockSignals(False)
        self._load_window()

    def _on_next(self):
        self._center_time = min(self.total_duration, self._center_time + WINDOW_SEC)
        self.pos_slider.blockSignals(True)
        self.pos_slider.setValue(int(self._center_time))
        self.pos_slider.blockSignals(False)
        self._load_window()

    def _on_slider_changed(self, value: int):
        self._center_time = float(value)
        self._load_window()

    def _load_window(self):
        # 窗口中心 = _center_time，半宽 = WINDOW_SEC/2
        half = WINDOW_SEC / 2.0
        window_start = max(0.0, self._center_time - half)
        # 抽帧：从 window_start 起，15 帧 @ 1fps
        n_frames = WINDOW_FRAMES
        # 视频末尾可能不足 15 帧
        actual_end = min(self.total_duration, window_start + WINDOW_SEC)
        actual_n = max(1, int((actual_end - window_start) * WINDOW_FPS))
        n_frames = min(WINDOW_FRAMES, actual_n)
        self.status_label.setText(f"抽帧中…  窗口 [{window_start:.1f}s, {window_start + n_frames / WINDOW_FPS:.1f}s]")
        app = QApplication.instance()
        if app:
            app.processEvents()  # 让 status label 立即更新

        tmpdir = tempfile.mkdtemp(prefix="vc_thumbs_")
        try:
            cmd = [
                "ffmpeg", "-y",
                "-ss", f"{window_start:.3f}",
                "-i", self.video_path,
                "-vf", f"fps={WINDOW_FPS},scale={THUMB_W}:-1",
                "-frames:v", str(n_frames),
                f"{tmpdir}/thumb_%02d.png",
            ]
            try:
                result = subprocess.run(cmd, check=True, capture_output=True, timeout=30)
            except subprocess.CalledProcessError as e:
                stderr = e.stderr.decode(errors="ignore") if isinstance(e.stderr, bytes) else (e.stderr or "")
                self.status_label.setText(
                    f"抽帧失败: {e}\nstderr: {stderr[-200:]}"
                )
                return
            except Exception as e:
                self.status_label.setText(f"抽帧失败: {e}")
                return
            # 加载
            pixmaps: List[QPixmap] = []
            times: List[float] = []
            for idx in range(n_frames):
                p = f"{tmpdir}/thumb_{idx + 1:02d}.png"
                if not os.path.exists(p):
                    break
                pm = QPixmap(p)
                if pm.isNull():
                    break
                pixmaps.append(pm)
                times.append(window_start + idx / WINDOW_FPS)
            self.strip.set_window(pixmaps, times)
            self.strip.highlight_start_end(self.result_start, self.result_end)
            self._update_status()
        finally:
            shutil.rmtree(tmpdir, ignore_errors=True)

    def _on_thumb_clicked(self, time: float):
        """单击缩略图 → 设为当前模式对应的位置"""
        if self._mode == self.MODE_START:
            self.result_start = time
        else:
            self.result_end = time
        self.strip.highlight_start_end(self.result_start, self.result_end)
        self._update_status()

    def _update_status(self):
        s_frame = int(round(self.result_start * self.fps))
        e_frame = int(round(self.result_end * self.fps))
        self.status_label.setText(
            f"起点: {self.result_start:.2f}s (帧 {s_frame})    "
            f"终点: {self.result_end:.2f}s (帧 {e_frame})    "
            f"时长: {max(0, self.result_end - self.result_start):.2f}s    "
            f"模式: {'设起点' if self._mode == self.MODE_START else '设终点'}"
        )

    def _on_ok(self):
        if self.result_start > self.result_end:
            from PySide6.QtWidgets import QMessageBox
            QMessageBox.warning(self, "范围错误", "起点不能大于终点")
            return
        if self.result_end >= self.total_duration - 0.1:
            self.result_end = 0.0
        self.accept()

    def get_result(self) -> Tuple[float, float]:
        return self.result_start, self.result_end
