"""
导出对话框（Phase 2.5）：让用户配置编码参数后开始渲染。

字段：
- 输出路径（必填）
- 分辨率（预设 4K/1080p/720p/480p/原画；或自定义 w×h）
- 帧率（24/25/30/50/60/原帧率）
- 视频编码（libx264 / libx265 / h264_videotoolbox / hevc_videotoolbox / copy）
- 码率控制：bitrate（指定 -b:v）或 crf（指定 -crf；x264/x265 推荐）
- preset（ultrafast~veryslow；硬件编码器忽略）
- 音频编码（aac / mp3 / flac / copy）
- 音频码率
- 像素格式（yuv420p / yuv420p10le / yuvj420p）
- faststart（mp4 边下边播）
"""
from __future__ import annotations

import dataclasses
import sys
from dataclasses import asdict
from pathlib import Path
from typing import Optional

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QDoubleSpinBox,
    QFileDialog,
    QFormLayout,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPushButton,
    QSpinBox,
    QVBoxLayout,
    QWidget,
)

from pipeline import OutputConfig


# 视频编码器选项（按平台/兼容性排序）
VIDEO_CODECS = [
    # (显示名, ffmpeg codec id, 是否需要 preset 选项)
    ("H.264 (libx264, 兼容性最好)", "libx264", True),
    ("H.265/HEVC (libx265, 同画质更小)", "libx265", True),
    ("H.264 VideoToolbox (macOS 硬解)", "h264_videotoolbox", False),
    ("HEVC VideoToolbox (macOS 硬解)", "hevc_videotoolbox", False),
    ("AV1 (SVT, 新)", "libsvtav1", True),
    ("Copy (不重编码, 极速)", "copy", False),
]
AUDIO_CODECS = [
    ("AAC (兼容性最好)", "aac"),
    ("MP3", "mp3"),
    ("FLAC (无损)", "flac"),
    ("Copy (不重编码)", "copy"),
]
PRESETS = [
    "ultrafast", "superfast", "veryfast", "faster", "fast",
    "medium", "slow", "slower", "veryslow",
]
RESOLUTIONS = [
    ("原画（按源）", None),
    ("4K (3840×2160)", (3840, 2160)),
    ("2K (2560×1440)", (2560, 1440)),
    ("1080p (1920×1080)", (1920, 1080)),
    ("720p (1280×720)", (1280, 720)),
    ("480p (854×480)", (854, 480)),
    ("360p (640×360)", (640, 360)),
]
FPS_OPTIONS = [("原帧率", 0), ("24", 24), ("25", 25), ("30", 30), ("50", 50), ("60", 60)]
PIX_FMTS = [
    ("yuv420p (8bit, 兼容性最好)", "yuv420p"),
    ("yuv420p10le (10bit, H.265 推荐)", "yuv420p10le"),
    ("yuvj420p (JPEG 全范围)", "yuvj420p"),
    ("yuv444p (4:4:4, 大文件)", "yuv444p"),
]
AUDIO_BITRATES = ["64k", "96k", "128k", "160k", "192k", "256k", "320k"]


class ExportDialog(QDialog):
    """导出对话框：让用户选路径 + 编码参数，返回新 OutputConfig。

    用法：
        dlg = ExportDialog(current_output, source_w_h, source_fps, parent=self)
        if dlg.exec() == QDialog.Accepted:
            cfg = dlg.get_config()
            self.project.output = cfg
            self.on_render()
    """
    def __init__(
        self,
        current: OutputConfig,
        source_w: int = 0,
        source_h: int = 0,
        source_fps: float = 0.0,
        parent: Optional[QWidget] = None,
    ):
        super().__init__(parent)
        self.setWindowTitle("导出视频")
        self.setMinimumWidth(560)
        self._source_w = source_w
        self._source_h = source_h
        self._source_fps = source_fps
        # 平台默认编码器：macOS 走 VideoToolbox（5-10x 加速）。仅当用户没显式
        # 改过编码器（仍是 libx264）时注入；如果上一次导出已选过别的，就保持。
        if sys.platform == "darwin" and current.video_codec == "libx264":
            current = dataclasses.replace(current, video_codec="h264_videotoolbox")
        self._build_ui(current)

    def _build_ui(self, current: OutputConfig):
        v = QVBoxLayout(self)
        v.setContentsMargins(12, 12, 12, 12)
        v.setSpacing(10)

        # ---- 输出路径 ----
        path_box = QGroupBox("输出")
        path_lay = QHBoxLayout(path_box)
        self.ed_path = QLineEdit(current.output_path)
        self.ed_path.setPlaceholderText("选择输出文件…")
        btn_browse = QPushButton("浏览…")
        btn_browse.clicked.connect(self._browse_output)
        path_lay.addWidget(self.ed_path, 1)
        path_lay.addWidget(btn_browse)
        v.addWidget(path_box)

        # ---- 视频参数 ----
        vid_box = QGroupBox("视频")
        vid_form = QFormLayout(vid_box)
        # 分辨率
        self.cmb_res = QComboBox()
        for label, _ in RESOLUTIONS:
            self.cmb_res.addItem(label)
        # 默认匹配 current
        for i, (_, wh) in enumerate(RESOLUTIONS):
            if wh is not None and wh == tuple(current.resolution):
                self.cmb_res.setCurrentIndex(i)
                break
        else:
            # 没匹配到 → 走"原画"或自定义
            if self._source_w and self._source_h:
                self.cmb_res.insertItem(
                    0, f"自定义 ({current.resolution[0]}×{current.resolution[1]})", current.resolution
                )
                self.cmb_res.setCurrentIndex(0)
        # 自定义宽高
        self.spin_w = QSpinBox()
        self.spin_w.setRange(64, 7680)
        self.spin_w.setValue(current.resolution[0])
        self.spin_h = QSpinBox()
        self.spin_h.setRange(64, 4320)
        self.spin_h.setValue(current.resolution[1])
        res_row = QHBoxLayout()
        res_row.addWidget(self.cmb_res)
        res_row.addWidget(QLabel("宽"))
        res_row.addWidget(self.spin_w)
        res_row.addWidget(QLabel("高"))
        res_row.addWidget(self.spin_h)
        res_w = QWidget(); res_w.setLayout(res_row)
        vid_form.addRow("分辨率:", res_w)
        self.cmb_res.currentIndexChanged.connect(self._on_res_preset_changed)

        # 帧率
        self.cmb_fps = QComboBox()
        for label, _ in FPS_OPTIONS:
            self.cmb_fps.addItem(label)
        for i, (_, fps) in enumerate(FPS_OPTIONS):
            if fps == current.fps:
                self.cmb_fps.setCurrentIndex(i)
                break
        vid_form.addRow("帧率:", self.cmb_fps)

        # 视频编码器
        self.cmb_vcodec = QComboBox()
        for label, code, _ in VIDEO_CODECS:
            self.cmb_vcodec.addItem(label, userData=code)
        for i, (_, code, _) in enumerate(VIDEO_CODECS):
            if code == current.video_codec:
                self.cmb_vcodec.setCurrentIndex(i)
                break
        vid_form.addRow("视频编码:", self.cmb_vcodec)

        # preset
        self.cmb_preset = QComboBox()
        self.cmb_preset.addItems(PRESETS)
        if current.preset in PRESETS:
            self.cmb_preset.setCurrentText(current.preset)
        vid_form.addRow("编码速度:", self.cmb_preset)

        # 码率控制
        self.cmb_rate_mode = QComboBox()
        self.cmb_rate_mode.addItem("固定码率 (-b:v)")
        self.cmb_rate_mode.addItem("恒定质量 (-crf)")
        self.cmb_rate_mode.setCurrentIndex(0 if current.rate_mode == "bitrate" else 1)
        vid_form.addRow("码率模式:", self.cmb_rate_mode)
        self.ed_bitrate = QLineEdit(current.video_bitrate)
        self.ed_bitrate.setToolTip("例：4M / 8M / 12M")
        self.spin_crf = QSpinBox()
        self.spin_crf.setRange(0, 51)
        self.spin_crf.setValue(current.crf)
        self.spin_crf.setToolTip("0=无损 18~28 常用 越大越糊；x264 推荐 18~23，x265 推荐 22~28")
        rate_row = QHBoxLayout()
        rate_row.addWidget(self.ed_bitrate)
        rate_row.addWidget(QLabel("CRF:"))
        rate_row.addWidget(self.spin_crf)
        rate_w = QWidget(); rate_w.setLayout(rate_row)
        vid_form.addRow("码率 / 质量:", rate_w)
        self.cmb_rate_mode.currentIndexChanged.connect(self._on_rate_mode_changed)
        self._on_rate_mode_changed(self.cmb_rate_mode.currentIndex())

        # ---- 速度档快捷预设（推荐） ----
        # 3 个按钮一键切到速度/平衡/质量档；按 macOS 选硬解/软解。
        is_macos = (sys.platform == "darwin")
        fast_codec = "h264_videotoolbox" if is_macos else "libx264"
        presets = [
            ("⚡ 速度优先",     fast_codec,   "ultrafast", 23, "crf"),
            ("⚖ 平衡（推荐）", fast_codec,   "medium",    20, "crf"),
            ("🎨 质量优先",     "libx264",    "slow",      18, "crf"),
        ]
        speed_box = QGroupBox("速度档（点一下自动设好编码器 / 速度 / 质量）")
        speed_lay = QHBoxLayout(speed_box)
        for label, codec, preset, crf, mode in presets:
            btn = QPushButton(label)
            btn.setStyleSheet("QPushButton { padding: 6px 12px; }")
            btn.setToolTip(f"编码器={codec}, 速度={preset}, CRF={crf}")
            btn.clicked.connect(
                lambda _, c=codec, p=preset, crf=crf, m=mode: self._apply_speed_preset(c, p, crf, m)
            )
            speed_lay.addWidget(btn)
        speed_lay.addStretch()
        vid_form.addRow("", speed_box)

        # 像素格式
        self.cmb_pix = QComboBox()
        for label, code in PIX_FMTS:
            self.cmb_pix.addItem(label, userData=code)
        for i, (_, code) in enumerate(PIX_FMTS):
            if code == current.pix_fmt:
                self.cmb_pix.setCurrentIndex(i)
                break
        vid_form.addRow("像素格式:", self.cmb_pix)

        # faststart
        self.chk_faststart = QCheckBox("MP4 faststart（边下边播，浏览器友好）")
        self.chk_faststart.setChecked(current.faststart)
        vid_form.addRow("", self.chk_faststart)

        v.addWidget(vid_box)

        # ---- 音频参数 ----
        aud_box = QGroupBox("音频")
        aud_form = QFormLayout(aud_box)
        self.cmb_acodec = QComboBox()
        for label, code in AUDIO_CODECS:
            self.cmb_acodec.addItem(label, userData=code)
        for i, (_, code) in enumerate(AUDIO_CODECS):
            if code == current.audio_codec:
                self.cmb_acodec.setCurrentIndex(i)
                break
        aud_form.addRow("音频编码:", self.cmb_acodec)

        self.cmb_abitrate = QComboBox()
        self.cmb_abitrate.addItems(AUDIO_BITRATES)
        if current.audio_bitrate in AUDIO_BITRATES:
            self.cmb_abitrate.setCurrentText(current.audio_bitrate)
        aud_form.addRow("音频码率:", self.cmb_abitrate)
        v.addWidget(aud_box)

        # ---- 提示 ----
        hint = QLabel(
            "提示：硬件编码器（macOS VideoToolbox）速度快、省 CPU，但画质/压缩比略逊于 libx264/libx265。"
            "Copy 表示不重编码，要求所有输入片段的参数完全一致（否则 ffmpeg 会失败）。"
        )
        hint.setWordWrap(True)
        hint.setStyleSheet("color: #888; font-size: 11px;")
        v.addWidget(hint)

        # ---- OK / Cancel ----
        btns = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        btns.button(QDialogButtonBox.Ok).setText("开始导出")
        btns.button(QDialogButtonBox.Ok).setStyleSheet("font-weight: bold; padding: 4px 18px;")
        btns.accepted.connect(self._on_accept)
        btns.rejected.connect(self.reject)
        v.addWidget(btns)

    # ---- 事件 ----

    def _browse_output(self):
        start_path = self.ed_path.text() or "output.mp4"
        path, _ = QFileDialog.getSaveFileName(
            self, "选择输出文件", start_path, "MP4 (*.mp4);;MKV (*.mkv);;MOV (*.mov);;All (*)",
        )
        if path:
            # 自动补扩展名
            if not Path(path).suffix:
                path += ".mp4"
            self.ed_path.setText(path)

    def _on_res_preset_changed(self, idx: int):
        label, wh = RESOLUTIONS[idx]
        if wh is not None:
            self.spin_w.setValue(wh[0])
            self.spin_h.setValue(wh[1])

    def _on_rate_mode_changed(self, idx: int):
        is_crf = (idx == 1)
        self.ed_bitrate.setEnabled(not is_crf)
        self.spin_crf.setEnabled(is_crf)

    def _apply_speed_preset(self, codec: str, preset: str, crf: int, mode: str):
        """速度档按钮：把编码器/preset/CRF/rate_mode 控件一次性设好。"""
        # 编码器
        for i in range(self.cmb_vcodec.count()):
            if self.cmb_vcodec.itemData(i) == codec:
                self.cmb_vcodec.setCurrentIndex(i)
                break
        # preset
        if preset in PRESETS:
            self.cmb_preset.setCurrentText(preset)
        # 码率模式
        idx = 1 if mode == "crf" else 0
        self.cmb_rate_mode.setCurrentIndex(idx)
        # CRF 值
        self.spin_crf.setValue(crf)

    def _on_accept(self):
        path = self.ed_path.text().strip()
        if not path:
            QMessageBox.warning(self, "路径为空", "请填写输出文件路径")
            return
        parent_dir = Path(path).expanduser().parent
        if parent_dir and not parent_dir.exists():
            try:
                parent_dir.mkdir(parents=True, exist_ok=True)
            except Exception as e:
                QMessageBox.warning(self, "路径无效", f"无法创建目录: {e}")
                return
        self.accept()

    # ---- 输出 ----

    def get_config(self) -> OutputConfig:
        """把对话框里的值打包成 OutputConfig。"""
        w = self.spin_w.value()
        h = self.spin_h.value()
        # 帧率：选"原帧率"则尝试用源帧率
        fps_idx = self.cmb_fps.currentIndex()
        if fps_idx == 0 and self._source_fps > 0:
            fps = int(round(self._source_fps))
        else:
            _, fps = FPS_OPTIONS[fps_idx]
        return OutputConfig(
            output_path=self.ed_path.text().strip(),
            resolution=(w, h),
            fps=fps,
            video_codec=self.cmb_vcodec.currentData(),
            preset=self.cmb_preset.currentText(),
            rate_mode="crf" if self.cmb_rate_mode.currentIndex() == 1 else "bitrate",
            video_bitrate=self.ed_bitrate.text().strip() or "8M",
            crf=self.spin_crf.value(),
            pix_fmt=self.cmb_pix.currentData() or "yuv420p",
            audio_codec=self.cmb_acodec.currentData() or "aac",
            audio_bitrate=self.cmb_abitrate.currentText() or "192k",
            faststart=self.chk_faststart.isChecked(),
        )
