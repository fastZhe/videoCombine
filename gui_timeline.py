"""
可视化时间轴（Phase 2.1 后续）

用 QGraphicsView + 自绘 ClipBlock 实现：
- 每个片段是按 duration 比例的水平方块
- 默认 1 秒 = 60px；可缩放（0.5 px/s ~ 300 px/s）
- 拖 body 中部 → 重排
- 拖 body 左/右边缘 → 改 start / end
- 双击 body → 通知 MainWindow 打开帧选择弹窗
- 右键 → 上下文菜单（倍速 / 删除）
- 缩略图：ffmpeg 在后台抽帧 + 内存缓存，按需绘制在方块上
- 播放头：竖线 + 时间标签；点击跳转
- 播放：QMediaPlayer 串接各 clip，画面渲染到顶部的 QVideoWidget
"""
from __future__ import annotations

import subprocess
import sys
from functools import lru_cache
from pathlib import Path
from typing import Callable, Dict, List, Optional, Tuple

from PySide6.QtCore import (
    Qt, QRectF, QPointF, Signal, QObject, QRunnable, QThreadPool, QSize,
)
from PySide6.QtGui import (
    QBrush, QColor, QFont, QPainter, QPen, QCursor, QImage, QPixmap,
)
from PySide6.QtMultimedia import QAudioOutput, QMediaPlayer
from PySide6.QtMultimediaWidgets import QVideoWidget
from PySide6.QtWidgets import (
    QGraphicsItem, QGraphicsLineItem, QGraphicsRectItem,
    QGraphicsScene, QGraphicsSimpleTextItem, QGraphicsView,
    QHBoxLayout, QLabel, QMenu, QPushButton, QSizePolicy, QSlider,
    QStyleOptionGraphicsItem, QVBoxLayout, QWidget,
)

# 顶层 VideoSink 用：完整功能需要 import pipeline（避免循环 import 时报错，import 时捕获）
try:
    from pipeline import probe_duration  # noqa: F401
    _HAVE_PIPELINE = True
except Exception:
    _HAVE_PIPELINE = False


# ---- 视觉常量 ----
PX_PER_SEC_DEFAULT = 60
PX_PER_SEC_MIN = 0.0001   # 1 px ≈ 2.78 小时（适合几小时长视频拉通）
PX_PER_SEC_MAX = 300      # 0.1s = 30px（帧级精度）
BLOCK_HEIGHT = 50
HANDLE_WIDTH = 8
LEFT_PAD = 20
RULER_HEIGHT = 30
CONTROL_BAR_HEIGHT = 36
PLAYHEAD_COLOR = "#ff1744"


# ==================== 工具函数 ====================

def px_per_sec_from_zoom(zoom: float) -> float:
    """把滑块 zoom 值（0.0~1.0）映射到 px/s（对数刻度）。"""
    import math
    # log 区间：[PX_PER_SEC_MIN, PX_PER_SEC_MAX]
    log_min = math.log(PX_PER_SEC_MIN)
    log_max = math.log(PX_PER_SEC_MAX)
    log_val = log_min + (log_max - log_min) * max(0.0, min(1.0, zoom))
    return math.exp(log_val)


def zoom_from_px_per_sec(pps: float) -> float:
    """反函数：px/s → 滑块 zoom 值（0.0~1.0）"""
    import math
    log_min = math.log(PX_PER_SEC_MIN)
    log_max = math.log(PX_PER_SEC_MAX)
    log_val = math.log(max(PX_PER_SEC_MIN, min(PX_PER_SEC_MAX, pps)))
    return (log_val - log_min) / (log_max - log_min)


def fmt_time(seconds: float, px_per_sec: float) -> str:
    """根据当前缩放级别选合适的时间格式。

    - px_per_sec >= 30: 0.1s 精度
    - px_per_sec >= 3 : 整数秒
    - px_per_sec >= 0.3: mm:ss
    - px_per_sec <  0.3: hh:mm（小时级视频用这个）
    """
    if px_per_sec >= 30:
        return f"{seconds:.1f}s"
    if px_per_sec >= 3:
        return f"{int(round(seconds))}s"
    if px_per_sec >= 0.3:
        m = int(seconds // 60)
        s = int(seconds % 60)
        return f"{m}:{s:02d}"
    h = int(seconds // 3600)
    m = int((seconds % 3600) // 60)
    return f"{h}:{m:02d}h"


def fmt_ruler_step(px_per_sec: float) -> float:
    """根据 px/s 选标尺刻度间隔（秒），使刻度间距在 60~150 px。"""
    target_px = 100.0
    candidates = [0.1, 0.5, 1, 5, 10, 30, 60, 300, 600, 1800, 3600, 7200, 18000]
    for s in candidates:
        if s * px_per_sec >= target_px:
            return s
    return candidates[-1]


# ==================== 缩略图缓存 ====================

class _ExtractSignals(QObject):
    """QRunnable 不能直接发信号，借一个 QObject 转发。"""
    done = Signal(str, float, int, int, bytes)  # path, time, w, h, png_bytes
    fail = Signal(str, float, int, int, str)   # path, time, w, h, err


class _ExtractTask(QRunnable):
    """后台抽帧任务。"""
    def __init__(self, path: str, time_sec: float, w: int, h: int, signals: _ExtractSignals):
        super().__init__()
        self.path = path
        self.time_sec = time_sec
        self.w = w
        self.h = h
        self.signals = signals
        self.setAutoDelete(True)

    def _safe_emit(self, sig, *args):
        """信号源可能已被销毁（程序退出、widget 关闭等），加 try/except 兜底。"""
        try:
            sig.emit(*args)
        except (RuntimeError, Exception):
            # 源已删除；忽略。任务本身会被 autoDelete 清掉。
            pass

    def run(self):
        try:
            ffmpeg = _find_ffmpeg()
            if not ffmpeg:
                self._safe_emit(self.signals.fail, self.path, self.time_sec, self.w, self.h, "no ffmpeg")
                return
            cmd = [
                ffmpeg, "-y", "-hide_banner", "-loglevel", "error",
                "-ss", f"{self.time_sec:.3f}",
                "-i", self.path,
                "-frames:v", "1",
                "-vf", f"scale={self.w}:{self.h}:force_original_aspect_ratio=decrease,pad={self.w}:{self.h}:(ow-iw)/2:(oh-ih)/2",
                "-f", "image2pipe", "-vcodec", "png", "-",
            ]
            r = subprocess.run(cmd, capture_output=True, timeout=10)
            if r.returncode != 0 or not r.stdout:
                self._safe_emit(
                    self.signals.fail, self.path, self.time_sec, self.w, self.h,
                    r.stderr.decode("utf-8", "ignore")[:80] or "empty",
                )
                return
            self._safe_emit(self.signals.done, self.path, self.time_sec, self.w, self.h, r.stdout)
        except Exception as e:
            self._safe_emit(self.signals.fail, self.path, self.time_sec, self.w, self.h, str(e))


def _find_ffmpeg() -> Optional[str]:
    import shutil
    return shutil.which("ffmpeg")


class ThumbnailCache(QObject):
    """后台抽帧 + 内存缓存。

    key = (path, time_sec, w, h)
    用 QThreadPool 并行；同一 key 多次请求只抽一次。
    """
    thumbReady = Signal(str, float, int, int)  # path, time, w, h（场景收到后重绘对应 block）
    thumbFailed = Signal(str, float, int, int)

    def __init__(self, parent: Optional[QObject] = None):
        super().__init__(parent)
        self._cache: Dict[Tuple[str, float, int, int], QPixmap] = {}
        self._pending: set = set()
        self._signals = _ExtractSignals(self)  # parent 到本 cache：cache 销毁时 signals 一同销毁
        self._signals.done.connect(self._on_done)
        self._signals.fail.connect(self._on_fail)
        self._pool = QThreadPool.globalInstance()
        # 限并发：抽帧是 IO 密集型，开 4 个足矣
        self._pool.setMaxThreadCount(min(4, self._pool.maxThreadCount()))

    def get(self, path: str, time_sec: float, w: int, h: int) -> Optional[QPixmap]:
        """拿缓存（命中直接返回；未命中则调度后台抽帧，返回 None）。"""
        key = (path, float(time_sec), w, h)
        if key in self._cache:
            return self._cache[key]
        if key in self._pending:
            return None
        self._pending.add(key)
        self._pool.start(_ExtractTask(path, time_sec, w, h, self._signals))
        return None

    def get_sync(self, path: str, time_sec: float, w: int, h: int) -> Optional[QPixmap]:
        """同步抽一帧（用于必须立即拿到的小图标，不推荐主线程大量使用）。"""
        from PySide6.QtCore import QEventLoop, QTimer
        result_box = {"pix": None}
        loop = QEventLoop()
        def on_done(p, t, ww, hh, png):
            if (p, float(t), ww, hh) == (path, float(time_sec), w, h):
                img = QImage.fromData(png, "PNG")
                if not img.isNull():
                    result_box["pix"] = QPixmap.fromImage(img)
                loop.quit()
        def on_fail(p, t, ww, hh, _err):
            if (p, float(t), ww, hh) == (path, float(time_sec), w, h):
                loop.quit()
        self._signals.done.connect(on_done)
        self._signals.fail.connect(on_fail)
        self.get(path, time_sec, w, h)
        # 兜底超时
        QTimer.singleShot(5000, loop.quit)
        loop.exec()
        try:
            self._signals.done.disconnect(on_done)
            self._signals.fail.disconnect(on_fail)
        except Exception:
            pass
        return result_box["pix"]

    def _on_done(self, path: str, time_sec: float, w: int, h: int, png: bytes):
        key = (path, float(time_sec), w, h)
        self._pending.discard(key)
        img = QImage.fromData(png, "PNG")
        if not img.isNull():
            self._cache[key] = QPixmap.fromImage(img)
        self.thumbReady.emit(path, float(time_sec), w, h)

    def _on_fail(self, path: str, time_sec: float, w: int, h: int, _err: str):
        key = (path, float(time_sec), w, h)
        self._pending.discard(key)
        # 失败也发信号（场景可以做"灰色占位"防反复触发）
        self.thumbFailed.emit(path, float(time_sec), w, h)

    def clear(self):
        self._cache.clear()
        self._pending.clear()


# ==================== ClipBlock ====================

class ClipBlock(QGraphicsItem):
    """单个片段方块：自绘 body + 左/右 handle + 缩略图条 + label

    状态变更通过 callback 通知上层（不在 drag 中直接改 clip，避免 N 次 rebuild）。
    drag release 时再 commit。
    """
    # 缩略图条带的绘制区域高度
    THUMB_HEIGHT = BLOCK_HEIGHT
    THUMB_PAD_TOP = 4  # 缩略图与上下边缘的间距

    def __init__(self, clip, row: int, callback: Callable):
        super().__init__()
        self.clip = clip
        self.row = row
        self.callback = callback
        self._width = 100.0
        # 缩略图：按 clip 时间均匀排；key=(time, w, h) -> pixmap
        self._thumbs: Dict[Tuple[float, int, int], QPixmap] = {}
        self._thumbs_size: Tuple[int, int] = (0, 0)  # 当前请求的尺寸 (w, h)
        self._thumb_dur_phys: float = 0.0   # 当前块的物理时长（决定缩略图时间点）
        self._drag_kind: Optional[str] = None
        self._drag_start_x = 0.0
        self._drag_start_value = 0.0
        self._drag_start_width = 100.0
        self.setAcceptHoverEvents(True)
        self.setFlag(QGraphicsItem.ItemIsSelectable, True)
        # 半透明叠加：表示"正在拖"
        self._dragging = False

    # ---- 几何 / 绘制 ----

    def boundingRect(self) -> QRectF:
        return QRectF(0, 0, self._width, BLOCK_HEIGHT)

    def set_width(self, w: float):
        self.prepareGeometryChange()
        self._width = max(20.0, w)
        self.update()

    def set_thumb_size(self, w: int, h: int):
        """设置本块请求的缩略图尺寸；尺寸变了要清掉旧缩略图。"""
        if self._thumbs_size == (w, h):
            return
        self._thumbs_size = (w, h)
        self._thumbs.clear()
        self.update()

    def add_thumb(self, time_sec: float, w: int, h: int, pix: QPixmap):
        self._thumbs[(time_sec, w, h)] = pix
        self.update()

    def set_phys_duration(self, dur_sec: float):
        """设置当前块的物理时长，用于决定缩略图时间点排布。"""
        self._thumb_dur_phys = max(0.0, dur_sec)

    def paint(self, painter: QPainter, option: QStyleOptionGraphicsItem, widget=None):
        rect = self.boundingRect()
        # 底色
        painter.setBrush(QBrush(QColor("#5b9bd5")))
        painter.setPen(QPen(QColor("#1e88e5"), 1))
        painter.drawRect(rect)
        # 缩略图条（避免 handle 区域）
        thumb_area = QRectF(
            HANDLE_WIDTH, self.THUMB_PAD_TOP,
            max(0.0, self._width - HANDLE_WIDTH * 2),
            self.THUMB_HEIGHT - self.THUMB_PAD_TOP * 2,
        )
        if self._thumbs and thumb_area.width() > 1 and thumb_area.height() > 1:
            # 按 time 排序后均匀绘制
            items = sorted(self._thumbs.items())
            if items:
                # 单帧宽 = thumb_area / N
                n = len(items)
                single_w = thumb_area.width() / n
                for i, (_key, pix) in enumerate(items):
                    if pix.isNull():
                        continue
                    x = thumb_area.x() + i * single_w
                    # pixmap 居中绘制（保持比例）
                    target = QRectF(x, thumb_area.y(), single_w, thumb_area.height())
                    painter.drawPixmap(target, pix, pix.rect())
        else:
            # 没缩略图时画个浅色斜纹/loading 文字
            painter.setPen(QPen(QColor(255, 255, 255, 120)))
            f = QFont()
            f.setPixelSize(10)
            painter.setFont(f)
            text = "正在加载预览…" if self._thumb_dur_phys > 0 else ""
            if text:
                painter.drawText(thumb_area, Qt.AlignCenter, text)
        # 半透明蒙层（拖动中）
        if self._dragging:
            painter.setBrush(QBrush(QColor(255, 255, 255, 60)))
            painter.setPen(Qt.NoPen)
            painter.drawRect(rect)
        # handles（左右两条更深的色块）
        painter.setBrush(QBrush(QColor("#1e88e5")))
        painter.setPen(Qt.NoPen)
        painter.drawRect(QRectF(0, 0, HANDLE_WIDTH, BLOCK_HEIGHT))
        painter.drawRect(QRectF(self._width - HANDLE_WIDTH, 0, HANDLE_WIDTH, BLOCK_HEIGHT))
        # label
        painter.setPen(QPen(QColor("white")))
        end_str = f"{self.clip.end:.1f}s" if self.clip.end > 0 else "end"
        text = f"{Path(self.clip.path).name}  [{self.clip.start:.1f}s, {end_str})  {self.clip.speed:.1f}x"
        painter.setFont(self._label_font())
        text_rect = rect.adjusted(HANDLE_WIDTH + 4, 0, -HANDLE_WIDTH - 4, 0)
        # 文字加个阴影背景，避免缩略图花色把字糊掉
        bg_rect = text_rect.adjusted(-2, 0, 2, 0)
        painter.setBrush(QBrush(QColor(0, 0, 0, 120)))
        painter.setPen(Qt.NoPen)
        painter.drawRect(bg_rect)
        painter.setPen(QPen(QColor("white")))
        painter.drawText(text_rect, Qt.AlignVCenter | Qt.AlignLeft, text)
        # 选中态
        if self.isSelected():
            painter.setBrush(Qt.NoBrush)
            painter.setPen(QPen(QColor("#ffeb3b"), 2))
            painter.drawRect(rect)

    def _label_font(self) -> QFont:
        f = QFont()
        f.setPixelSize(12)
        return f

    # ---- 鼠标 ----

    def mousePressEvent(self, event):
        if event.button() != Qt.LeftButton:
            super().mousePressEvent(event)
            return
        pos = event.pos()
        if pos.x() <= HANDLE_WIDTH:
            self._drag_kind = 'resize_l'
            self._drag_start_value = self.clip.start
        elif pos.x() >= self._width - HANDLE_WIDTH:
            self._drag_kind = 'resize_r'
            self._drag_start_value = self.clip.end
        else:
            self._drag_kind = 'move'
            self._drag_start_value = self.x()
        self._drag_start_x = event.scenePos().x()
        self._drag_start_width = self._width
        self._dragging = True
        event.accept()

    def mouseMoveEvent(self, event):
        if self._drag_kind is None:
            super().mouseMoveEvent(event)
            return
        delta_px = event.scenePos().x() - self._drag_start_x
        if self.callback:
            self.callback('drag', self.row, self._drag_kind, self._drag_start_value, delta_px)
        event.accept()

    def mouseReleaseEvent(self, event):
        if self._drag_kind:
            kind = self._drag_kind
            self._drag_kind = None
            self._dragging = False
            self.update()
            if self.callback:
                self.callback('drag_done', self.row, kind, 0, 0)
        super().mouseReleaseEvent(event)

    def mouseDoubleClickEvent(self, event):
        if self.callback:
            self.callback('dblclick', self.row, None, 0, 0)
        super().mouseDoubleClickEvent(event)

    def contextMenuEvent(self, event):
        if self.callback:
            self.callback('contextmenu', self.row, event.screenPos(), 0, 0)
        event.accept()


# ==================== 播放头 ====================

class PlayheadItem(QGraphicsLineItem):
    """红色竖线播放头。"""
    def __init__(self):
        super().__init__(0, 0, 0, 200)
        self.setPen(QPen(QColor(PLAYHEAD_COLOR), 2))
        self.setZValue(100)
        self.setFlag(QGraphicsItem.ItemIsMovable, False)
        self._label_text = "0.0s"
        self._label = QGraphicsSimpleTextItem("0.0s", self)
        self._label.setBrush(QBrush(QColor(PLAYHEAD_COLOR)))
        f = QFont()
        f.setPixelSize(10)
        f.setBold(True)
        self._label.setFont(f)
        self._label.setPos(4, 2)
        self._label.setZValue(101)
        # 默认不可见
        self.setVisible(False)
        self._label.setVisible(False)

    def set_time(self, time_sec: float, px_per_sec: float, total_h: float):
        x = LEFT_PAD + time_sec * px_per_sec
        self.setLine(x, 0, x, total_h)
        self._label_text = fmt_time(time_sec, px_per_sec)
        self._label.setText(self._label_text)
        self.setVisible(True)
        self._label.setVisible(True)
        self.update()

    def hide(self):
        super().hide()
        self._label.hide()

    def time_at_x(self, x: float, px_per_sec: float) -> float:
        return max(0.0, (x - LEFT_PAD) / px_per_sec)


# ==================== 时间轴场景 ====================

class TimelineScene(QGraphicsScene):
    """时间轴场景：上方画标尺 + 下方放 ClipBlock + 播放头。"""

    def __init__(self, view: "TimelineView"):
        super().__init__()
        self._view = view
        self._blocks: List[ClipBlock] = []
        self._clips: list = []
        self._get_dur_fn: Callable = lambda p: 5.0
        self._px_per_sec: float = PX_PER_SEC_DEFAULT
        self._playhead: Optional[PlayheadItem] = None
        self._ruler_items: list = []   # 标尺的图形项（每次重建要清）
        self._ruler_bg = None
        self._total_h: float = 200.0
        # 缩略图缓存
        self._thumbs = ThumbnailCache(self)
        self._thumbs.thumbReady.connect(self._on_thumb_ready)
        self._thumbs.thumbFailed.connect(self._on_thumb_failed)
        # 缩略图尺寸：固定高度 = 块高 - 2*pad；宽 = 按 px_per_sec 算的 1 秒宽度（取下限 30）
        self._thumb_h: int = BLOCK_HEIGHT - 2 * ClipBlock.THUMB_PAD_TOP
        self._thumb_w: int = 60  # 60x42 默认；缩放时调整
        # 用户手动拖播放头时，临时关闭"播放器驱动"
        self._user_scrubbing = False
        # 鼠标点击标尺 → 跳转
        self.setSceneRect(0, 0, 1000, 200)

    # ---- 公共 API ----

    @property
    def px_per_sec(self) -> float:
        return self._px_per_sec

    def set_px_per_sec(self, pps: float):
        if abs(pps - self._px_per_sec) < 1e-3:
            return
        self._px_per_sec = max(PX_PER_SEC_MIN, min(PX_PER_SEC_MAX, pps))
        # 缩放变了要重建：宽/缩略图尺寸都变了
        self._rebuild()
        # 通知 view
        if self._view is not None:
            self._view.zoomChanged.emit(self._px_per_sec)

    def get_dur(self, path: str) -> float:
        try:
            return float(self._get_dur_fn(path))
        except Exception:
            return 5.0

    def set_clips(self, clips: list, get_dur_fn: Callable):
        self._clips = clips
        self._get_dur_fn = get_dur_fn
        self._rebuild()
        # 缩略图清缓存（旧尺寸可能不匹配）
        self._thumbs.clear()

    def get_clips(self) -> list:
        return self._clips

    def set_playhead_time(self, t: float, visible: bool = True):
        """外部调用：把播放头放到 t 秒位置。"""
        if self._playhead is None:
            self._playhead = PlayheadItem()
            self.addItem(self._playhead)
        if not visible:
            self._playhead.hide()
            return
        self._playhead.set_time(t, self._px_per_sec, self._total_h)

    def current_playhead_time(self) -> float:
        if self._playhead is None or not self._playhead.isVisible():
            return -1.0
        # 从 line.x1() 反算
        x = self._playhead.line().x1()
        return max(0.0, (x - LEFT_PAD) / self._px_per_sec)

    def total_duration(self) -> float:
        """整个项目最终输出时长（秒）。"""
        total = 0.0
        for c in self._clips:
            if c.end > 0:
                d = c.end - c.start
            else:
                d = max(0.0, self.get_dur(c.path) - c.start)
            if d > 0 and c.speed > 0:
                total += d / c.speed
        return total

    # ---- 内部 ----

    def _rebuild(self):
        # 清空旧（除播放头）
        for b in self._blocks:
            self.removeItem(b)
        self._blocks.clear()
        for it in self._ruler_items:
            self.removeItem(it)
        self._ruler_items.clear()
        if self._ruler_bg is not None:
            self.removeItem(self._ruler_bg)
            self._ruler_bg = None
        # 重建
        x = LEFT_PAD
        y = RULER_HEIGHT + 10
        for i, clip in enumerate(self._clips):
            if clip.end > 0:
                dur_phys = max(0.0, clip.end - clip.start)
            else:
                dur_phys = max(0.0, self.get_dur(clip.path) - clip.start)
            # 显示宽度按"输出时长"（含 speed），跟摘要口径一致
            dur_disp = dur_phys / max(0.1, clip.speed)
            w = max(20.0, dur_disp * self._px_per_sec)
            block = ClipBlock(clip, i, self._on_block_event)
            block.setPos(x, y)
            block.set_width(w)
            block.set_phys_duration(dur_phys)
            # 缩略图尺寸：随缩放变（宽 = max(30, pps * 1) = 1 秒的像素宽）
            self._thumb_w = max(30, int(self._px_per_sec))
            self._thumb_h = BLOCK_HEIGHT - 2 * ClipBlock.THUMB_PAD_TOP
            block.set_thumb_size(self._thumb_w, self._thumb_h)
            self.addItem(block)
            self._blocks.append(block)
            # 触发该 block 的缩略图请求
            self._request_block_thumbs(block)
            x += w + 5  # 块间小缝隙
        self.total_width = x - 5
        self._total_h = RULER_HEIGHT + 10 + BLOCK_HEIGHT + 20
        # sceneRect
        self.setSceneRect(0, 0, max(self.total_width + LEFT_PAD * 2, 800), self._total_h)
        # 标尺
        self._draw_ruler()
        # 播放头：放回新坐标
        if self._playhead is not None and self._playhead.isVisible():
            t = self.current_playhead_time()
            self._playhead.set_time(t, self._px_per_sec, self._total_h)
        # 通知 view 调整 sceneRect / 视口滚动
        if self._view is not None:
            self._view._on_scene_rebuilt()

    def _draw_ruler(self):
        # 背景
        bg = QGraphicsRectItem(0, 0, self.total_width + LEFT_PAD * 2, RULER_HEIGHT)
        bg.setBrush(QBrush(QColor("#f5f5f5")))
        bg.setPen(Qt.NoPen)
        bg.setZValue(-1)
        self.addItem(bg)
        self._ruler_bg = bg
        # 标尺刻度
        step = fmt_ruler_step(self._px_per_sec)
        # 最大时间：scene 宽 / px_per_sec
        max_sec = int((self.total_width + LEFT_PAD * 2) / self._px_per_sec) + 2
        s = 0.0
        while s <= max_sec:
            x = LEFT_PAD + s * self._px_per_sec
            # 主刻度
            tick = QGraphicsRectItem(x, RULER_HEIGHT - 8, 1.5, 8)
            tick.setBrush(QBrush(QColor("#666")))
            tick.setPen(Qt.NoPen)
            tick.setZValue(-1)
            self.addItem(tick)
            self._ruler_items.append(tick)
            lbl = QGraphicsSimpleTextItem(fmt_time(s, self._px_per_sec))
            lbl.setBrush(QBrush(QColor("#333")))
            f = QFont()
            f.setPixelSize(10)
            lbl.setFont(f)
            lbl.setPos(x + 3, 4)
            lbl.setZValue(-1)
            self.addItem(lbl)
            self._ruler_items.append(lbl)
            s += step
        # 标尺整体也可点击跳转
        if self._view is not None:
            bg.setCursor(Qt.PointingHandCursor)
            bg.mousePressEvent = self._ruler_mouse_press
            bg.mouseMoveEvent = self._ruler_mouse_move
            bg.mouseReleaseEvent = self._ruler_mouse_release

    def _ruler_mouse_press(self, event):
        if event.button() != Qt.LeftButton:
            return
        x = event.scenePos().x()
        t = max(0.0, (x - LEFT_PAD) / self._px_per_sec)
        if self._view is not None:
            self._view.seekRequested.emit(t)
        event.accept()

    def _ruler_mouse_move(self, event):
        # 鼠标按住拖动 → 持续跳转
        if event.buttons() & Qt.LeftButton:
            x = event.scenePos().x()
            t = max(0.0, (x - LEFT_PAD) / self._px_per_sec)
            if self._view is not None:
                self._view.seekRequested.emit(t)
            event.accept()

    def _ruler_mouse_release(self, event):
        event.accept()

    def _request_block_thumbs(self, block: ClipBlock):
        """为单个 block 请求若干缩略图（按 duration 均匀分布）。"""
        if block._thumb_dur_phys <= 0:
            return
        # 缩略图数量：按块宽自适应（每 ~80px 一帧，最少 2，最多 12）
        n = max(2, min(12, int(block._width / 80)))
        dur = block._thumb_dur_phys
        path = block.clip.path
        for i in range(n):
            t = block.clip.start + dur * (i + 0.5) / n
            self._request_thumb(path, t)

    def _request_thumb(self, path: str, time_sec: float):
        pix = self._thumbs.get(path, time_sec, self._thumb_w, self._thumb_h)
        if pix is not None:
            # 已缓存：直接放进对应 block
            self._dispatch_thumb(path, time_sec, pix)

    def _on_thumb_ready(self, path: str, time_sec: float, w: int, h: int):
        if (w, h) != (self._thumb_w, self._thumb_h):
            return  # 旧尺寸的过期回调
        pix = self._thumbs._cache.get((path, time_sec, w, h))
        if pix is None:
            return
        self._dispatch_thumb(path, time_sec, pix)

    def _on_thumb_failed(self, _path: str, _time: float, _w: int, _h: int):
        # 失败：让 block 显示占位（不重试，避免雪崩）
        pass

    def _dispatch_thumb(self, path: str, time_sec: float, pix: QPixmap):
        for b in self._blocks:
            if b.clip.path == path:
                b.add_thumb(time_sec, self._thumb_w, self._thumb_h, pix)

    def _on_block_event(self, kind: str, row: int, payload, start_value: float, delta_px: float):
        if kind == 'drag' and payload == 'move':
            block = self._blocks[row]
            block.setX(start_value + delta_px)
        elif kind == 'drag' and payload == 'resize_l':
            block = self._blocks[row]
            new_start = start_value + delta_px / self._px_per_sec
            if new_start < 0:
                new_start = 0.0
            if new_start >= self._clips[row].end:
                new_start = max(0.0, self._clips[row].end - 0.1)
            self._clips[row].start = new_start
            if self._clips[row].end > 0:
                dur_phys = max(0.0, self._clips[row].end - new_start)
            else:
                dur_phys = max(0.0, self.get_dur(self._clips[row].path) - new_start)
            dur_disp = dur_phys / max(0.1, self._clips[row].speed)
            block.set_width(dur_disp * self._px_per_sec)
        elif kind == 'drag' and payload == 'resize_r':
            block = self._blocks[row]
            new_end = start_value + delta_px / self._px_per_sec
            if new_end <= self._clips[row].start:
                new_end = self._clips[row].start + 0.1
            self._clips[row].end = new_end
            if new_end > 0:
                dur_phys = max(0.0, new_end - self._clips[row].start)
            else:
                dur_phys = max(0.0, self.get_dur(self._clips[row].path) - self._clips[row].start)
            dur_disp = dur_phys / max(0.1, self._clips[row].speed)
            block.set_width(dur_disp * self._px_per_sec)
        elif kind == 'drag_done':
            if payload == 'move':
                block = self._blocks[row]
                new_x = block.x()
                new_row = self._compute_drop_row(new_x, row)
                if new_row != row:
                    self._view.clipReordered.emit(row, new_row)
                else:
                    self._rebuild()
            elif payload == 'resize_l':
                self._view.clipStartChanged.emit(row, self._clips[row].start)
                # start 变了，缩略图要重新按新时间抽
                block = self._blocks[row]
                block._thumbs.clear()
                self._request_block_thumbs(block)
            elif payload == 'resize_r':
                self._view.clipEndChanged.emit(row, self._clips[row].end)
                block = self._blocks[row]
                block._thumbs.clear()
                self._request_block_thumbs(block)
        elif kind == 'dblclick':
            self._view.clipDoubleClicked.emit(row)
        elif kind == 'contextmenu':
            self._view.clipContextMenu.emit(row, payload)

    def _compute_drop_row(self, new_x: float, old_row: int) -> int:
        if not self._blocks:
            return 0
        if new_x < self._blocks[0].x():
            return 0
        for i, b in enumerate(self._blocks):
            block_center_x = b.x() + b._width / 2
            if new_x < block_center_x:
                return i
        return len(self._blocks) - 1

    def mousePressEvent(self, event):
        """空白处点击 → 跳转 + 选中。"""
        if event.button() == Qt.LeftButton:
            # 是否点到了 block？scene 默认会处理；这里只处理"点空"
            item = self.itemAt(event.scenePos(), self.views()[0].transform() if self.views() else None)
            if item is None:
                t = max(0.0, (event.scenePos().x() - LEFT_PAD) / self._px_per_sec)
                if self._view is not None:
                    self._view.seekRequested.emit(t)
        super().mousePressEvent(event)


# ==================== 时间轴播放 ====================

class TimelinePlayer(QObject):
    """时间轴播放：QMediaPlayer 串接各 clip。

    - 音视频都接：传入 video_output（QVideoWidget / QVideoSink）后视频画面也由本类渲染
    - 串接规则：按 project.clips 顺序，每段用 setSource + seek 到 clip.start；
      到达 clip.end（或 QMediaPlayer.EndOfMedia）就切下一段
    - speed 用 setPlaybackRate 实现
    - 状态：stopped / playing / paused

    信号：
        playbackStateChanged(bool)    # True=playing
        playbackTimeChanged(float)   # 全局时间（秒），用于驱动播放头
        playbackFinished()           # 全部播完
        currentClipChanged(int)      # 当前正在播的 clip 行号（-1 = 无）
    """
    playbackStateChanged = Signal(bool)
    playbackTimeChanged = Signal(float)
    playbackFinished = Signal()
    currentClipChanged = Signal(int)

    def __init__(self, scene: "TimelineScene", video_output=None,
                 parent: Optional[QObject] = None):
        super().__init__(parent)
        self._scene = scene
        self._audio = QAudioOutput(self)
        self._player = QMediaPlayer(self)
        self._player.setAudioOutput(self._audio)
        if video_output is not None:
            self._player.setVideoOutput(video_output)
        self._audio.setVolume(0.8)
        self._player.positionChanged.connect(self._on_position)
        self._player.mediaStatusChanged.connect(self._on_media_status)
        self._player.playbackStateChanged.connect(self._on_state)
        self._player.errorOccurred.connect(self._on_error)
        # 状态
        self._is_playing = False
        self._cur_idx = -1
        # 当前 clip 在全局时间轴上的起点（秒）
        self._cur_global_start = 0.0
        # 全局时间（秒）
        self._global_time = 0.0

    # ---- 公共 API ----

    def is_playing(self) -> bool:
        return self._is_playing

    def current_global_time(self) -> float:
        return self._global_time

    def play(self, from_global_time: float = -1.0):
        """从指定全局时间开始播放（< 0 = 从当前播放头位置开始）。"""
        if from_global_time < 0:
            from_global_time = self._global_time
        from_global_time = max(0.0, from_global_time)
        clips = self._scene._clips
        if not clips:
            return
        # 找到 from_global_time 所在 clip
        idx, in_clip_time = self._locate_global_time(from_global_time, clips)
        if idx < 0:
            return
        self._load_clip(idx, in_clip_time)
        self._player.play()
        # 同步全局时间起点
        self._cur_global_start = self._global_start_of(idx)
        self._global_time = from_global_time
        self.playbackTimeChanged.emit(self._global_time)

    def pause(self):
        if self._is_playing:
            self._player.pause()

    def stop(self):
        self._player.stop()
        self._is_playing = False
        self._cur_idx = -1
        self._global_time = 0.0
        self.playbackStateChanged.emit(False)
        self.currentClipChanged.emit(-1)
        self.playbackTimeChanged.emit(0.0)

    def seek(self, global_time: float):
        """跳到指定全局时间（暂停状态下也支持）。"""
        global_time = max(0.0, global_time)
        clips = self._scene._clips
        if not clips:
            return
        idx, in_clip_time = self._locate_global_time(global_time, clips)
        if idx < 0:
            return
        was_playing = self._is_playing
        if was_playing:
            self._player.pause()
        self._load_clip(idx, in_clip_time)
        self._cur_global_start = self._global_start_of(idx)
        self._global_time = global_time
        self.playbackTimeChanged.emit(self._global_time)
        if was_playing:
            self._player.play()

    # ---- 内部 ----

    def _global_start_of(self, idx: int) -> float:
        """idx 号 clip 在全局时间轴上的起点（累加前面所有 clip 的输出时长）。"""
        start = 0.0
        for i in range(idx):
            c = self._scene._clips[i]
            if c.end > 0:
                d = c.end - c.start
            else:
                d = max(0.0, self._scene.get_dur(c.path) - c.start)
            start += d / max(0.1, c.speed)
        return start

    def _locate_global_time(self, t: float, clips: list) -> Tuple[int, float]:
        """给定全局时间 t，返回 (clip_idx, 该 clip 内的物理时间秒)。

        物理时间 = 在源文件中的时间（不含 speed），QMediaPlayer.seek 用的就是物理时间。
        """
        cur = 0.0
        for i, c in enumerate(clips):
            if c.end > 0:
                d = c.end - c.start
            else:
                d = max(0.0, self._scene.get_dur(c.path) - c.start)
            disp_dur = d / max(0.1, c.speed)
            if t <= cur + disp_dur:
                # 在这个 clip 内
                in_clip_disp = t - cur
                in_clip_phys = in_clip_disp * c.speed
                return i, in_clip_phys
            cur += disp_dur
        # 超过末尾 → 定位到最后一个 clip 的 end
        last = clips[-1]
        if last.end > 0:
            return len(clips) - 1, last.end - last.start
        return len(clips) - 1, max(0.0, self._scene.get_dur(last.path) - last.start)

    def _load_clip(self, idx: int, in_clip_phys: float):
        """加载指定 clip，并 seek 到 in_clip_phys（clip 内的物理时间）。"""
        c = self._scene._clips[idx]
        self._cur_idx = idx
        self.currentClipChanged.emit(idx)
        # 速度
        self._player.setPlaybackRate(max(0.1, min(10.0, c.speed)))
        # 设置源（不立刻 play，先 seek）
        from PySide6.QtCore import QUrl
        self._player.setSource(QUrl.fromLocalFile(str(Path(c.path).resolve())))
        # 计算绝对 seek 位置
        target = c.start + in_clip_phys
        # 用 setPosition seek；可能需要等 LoadedMedia 后再设
        self._pending_seek_ms = int(target * 1000)
        self._seeked = False
        # 如果已经加载完，立刻 seek
        if self._player.mediaStatus() == QMediaPlayer.LoadedMedia or \
           self._player.mediaStatus() == QMediaPlayer.BufferedMedia or \
           self._player.mediaStatus() == QMediaPlayer.EndOfMedia:
            self._player.setPosition(self._pending_seek_ms)
            self._seeked = True

    def _on_position(self, pos_ms: int):
        if self._cur_idx < 0 or not self._scene._clips:
            return
        c = self._scene._clips[self._cur_idx]
        pos_sec = pos_ms / 1000.0
        in_clip_phys = pos_sec - c.start
        if in_clip_phys < 0:
            return
        # 检查是否到本 clip 末尾
        if c.end > 0 and pos_sec >= c.end - 0.05:
            # 切下一段
            self._advance()
            return
        # 全局时间 = clip 起点 + 物理时间 / speed
        self._global_time = self._cur_global_start + in_clip_phys / max(0.1, c.speed)
        self.playbackTimeChanged.emit(self._global_time)

    def _on_media_status(self, status):
        if status == QMediaPlayer.LoadedMedia and not getattr(self, "_seeked", True):
            if hasattr(self, "_pending_seek_ms"):
                self._player.setPosition(self._pending_seek_ms)
                self._seeked = True
        elif status == QMediaPlayer.EndOfMedia:
            # 自动切下一段
            if self._is_playing:
                self._advance()

    def _on_state(self, state):
        playing = (state == QMediaPlayer.PlayingState)
        if playing != self._is_playing:
            self._is_playing = playing
            self.playbackStateChanged.emit(playing)

    def _on_error(self, _err):
        # 播放出错就停
        self.stop()

    def _advance(self):
        """切到下一个 clip。"""
        if self._cur_idx < 0:
            return
        next_idx = self._cur_idx + 1
        if next_idx >= len(self._scene._clips):
            # 没下一个了
            self._player.pause()
            self._is_playing = False
            self.playbackStateChanged.emit(False)
            self.playbackFinished.emit()
            return
        # 加载下一个，从头播
        self._load_clip(next_idx, 0.0)
        self._cur_global_start = self._global_start_of(next_idx)
        self._player.play()


# ==================== 时间轴视图（带控制栏） ====================

class TimelineView(QWidget):
    """时间轴主控件：控制栏 + QGraphicsView。

    新增信号：
        zoomChanged(float)   # px/s
        seekRequested(float) # 秒
    """
    clipReordered = Signal(int, int)
    clipStartChanged = Signal(int, float)
    clipEndChanged = Signal(int, float)
    clipDoubleClicked = Signal(int)
    clipContextMenu = Signal(int, object)
    zoomChanged = Signal(float)
    seekRequested = Signal(float)

    def __init__(self, parent=None):
        super().__init__(parent)
        # 视频预览区（容器 + QVideoWidget + 海报 QLabel 叠层）
        self._video_box = QWidget(self)
        self._video_box.setMinimumHeight(220)
        self._video_box.setMaximumHeight(360)
        self._video_box.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Expanding)
        self._video_box.setStyleSheet("background-color: #000;")
        vb_lay = QVBoxLayout(self._video_box)
        vb_lay.setContentsMargins(0, 0, 0, 0)
        self._video = QVideoWidget(self._video_box)
        self._video.setAspectRatioMode(Qt.KeepAspectRatio)
        self._video.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Expanding)
        vb_lay.addWidget(self._video)
        # 海报（叠在视频上面）：默认显示引导文案；播片时隐藏；显示首帧缩略图
        self._poster = QLabel(self._video_box)
        self._poster.setAlignment(Qt.AlignCenter)
        self._poster.setStyleSheet(
            "color: #aaa; font-size: 14px; background-color: rgba(0,0,0,0.55);"
        )
        self._poster.setText("把片段拖进时间轴\n或点击 ▶ 播放")
        self._poster.setAttribute(Qt.WA_TransparentForMouseEvents, True)  # 不挡视频区交互
        # 缩略图缓存（抽首帧做海报用）
        self._thumbs = ThumbnailCache(self)
        self._thumbs.thumbReady.connect(self._on_poster_thumb_ready)
        # 控制栏
        self._build_control_bar()
        # 视图
        self._view = _TimelineGraphicsView(self)
        self._scene = TimelineScene(self)
        self._view.setScene(self._scene)
        self._view.setHorizontalScrollBarPolicy(Qt.ScrollBarAsNeeded)
        self._view.setVerticalScrollBarPolicy(Qt.ScrollBarAsNeeded)
        self._view.setRenderHint(QPainter.Antialiasing)
        self._view.setRenderHint(QPainter.SmoothPixmapTransform)
        # 布局：视频(顶部) + 控制栏 + 时间轴视图
        v = QVBoxLayout(self)
        v.setContentsMargins(0, 0, 0, 0)
        v.setSpacing(2)
        v.addWidget(self._video_box)
        v.addLayout(self._ctrl_lay)
        v.addWidget(self._view, 1)
        # 当前期望显示在海报上的 clip（暂停/停止时显示它的首帧；空时显示引导语）
        self._poster_clip_idx: int = -1
        self._show_poster(show=True)
        # 启动时如果是空就显示引导语
        self._refresh_poster_for_state()
        # 状态
        self._zoom = zoom_from_px_per_sec(PX_PER_SEC_DEFAULT)
        self._slider_zoom.setValue(int(self._zoom * 1000))
        # 信号
        self._slider_zoom.valueChanged.connect(self._on_zoom_slider)
        self._btn_zoom_in.clicked.connect(lambda: self._zoom_by(1.25))
        self._btn_zoom_out.clicked.connect(lambda: self._zoom_by(1 / 1.25))
        self._btn_zoom_fit.clicked.connect(self._zoom_fit)
        self._btn_zoom_1s.clicked.connect(lambda: self.set_px_per_sec(PX_PER_SEC_DEFAULT))
        self._btn_zoom_30s.clicked.connect(lambda: self.set_px_per_sec(2.0))     # 30s/pixel
        self._btn_zoom_5min.clicked.connect(lambda: self.set_px_per_sec(2.0 / 60))  # 5min/pixel
        self._btn_zoom_1h.clicked.connect(lambda: self.set_px_per_sec(2.0 / 3600))  # 1h/pixel
        # 播放（把顶部视频区接给 TimelinePlayer，画面就在这里显示）
        self._player = TimelinePlayer(self._scene, video_output=self._video, parent=self)
        self._player.playbackTimeChanged.connect(self._on_player_time)
        self._player.playbackStateChanged.connect(self._on_player_state)
        self._player.playbackFinished.connect(self._on_player_finished)
        self._player.currentClipChanged.connect(self._on_current_clip_changed)
        self._btn_play.clicked.connect(self._on_play_pause)
        self._btn_stop.clicked.connect(self._on_stop)
        # 点击标尺 / 空白跳转 → 同步给播放器（如果在播，就 seek；不在播就只移播放头）
        self.seekRequested.connect(self._on_seek_requested)

    def _build_control_bar(self):
        """控制栏拆成两行：上排播放 + 当前时间；下排缩放控件 + 总时长。
        解决一长条挤不下导致右侧被截断 / 缩放滑块挤压时间标签的问题。"""
        self._ctrl_lay = QVBoxLayout()
        self._ctrl_lay.setContentsMargins(6, 4, 6, 4)
        self._ctrl_lay.setSpacing(2)

        # === 上排：播放控制 + 当前时间 ===
        row1 = QHBoxLayout()
        row1.setSpacing(6)
        self._btn_play = QPushButton("▶")
        self._btn_play.setFixedWidth(34)
        self._btn_play.setToolTip("播放 / 暂停（空格）")
        row1.addWidget(self._btn_play)
        self._btn_stop = QPushButton("■")
        self._btn_stop.setFixedWidth(34)
        self._btn_stop.setToolTip("停止（回到 0）")
        row1.addWidget(self._btn_stop)
        self._lbl_cur_time = QLabel("00:00.0")
        self._lbl_cur_time.setMinimumWidth(90)
        self._lbl_cur_time.setStyleSheet("font-family: Menlo, monospace; font-size: 11px; color: #d32f2f;")
        row1.addWidget(self._lbl_cur_time)
        row1.addStretch()
        # 总时长放右上
        self._lbl_total = QLabel("总时长 0.0s")
        self._lbl_total.setStyleSheet("font-family: Menlo, monospace; font-size: 11px; color: #555;")
        row1.addWidget(self._lbl_total)
        self._ctrl_lay.addLayout(row1)

        # === 下排：缩放控件 + 预设按钮 ===
        row2 = QHBoxLayout()
        row2.setSpacing(6)
        row2.addWidget(QLabel("缩放:"))
        self._btn_zoom_out = QPushButton("−")
        self._btn_zoom_out.setFixedWidth(28)
        self._btn_zoom_out.setToolTip("缩小（Cmd/Ctrl + -）")
        row2.addWidget(self._btn_zoom_out)
        self._slider_zoom = QSlider(Qt.Horizontal)
        self._slider_zoom.setRange(0, 1000)
        self._slider_zoom.setMinimumWidth(120)
        self._slider_zoom.setMaximumWidth(240)   # 别让滑块吃太多空间
        self._slider_zoom.setToolTip("横向拖动缩放时间轴")
        row2.addWidget(self._slider_zoom, 1)     # stretch=1 让滑块吃剩余
        self._btn_zoom_in = QPushButton("+")
        self._btn_zoom_in.setFixedWidth(28)
        self._btn_zoom_in.setToolTip("放大（Cmd/Ctrl + +）")
        row2.addWidget(self._btn_zoom_in)
        self._lbl_zoom = QLabel("60 px/s")
        self._lbl_zoom.setMinimumWidth(70)
        self._lbl_zoom.setStyleSheet("font-family: Menlo, monospace; font-size: 11px; color: #555;")
        row2.addWidget(self._lbl_zoom)
        # 分隔
        sep2 = QLabel("│")
        sep2.setStyleSheet("color: #ccc;")
        row2.addWidget(sep2)
        # 预设按钮
        for label, pps, tip in [
            ("1秒", PX_PER_SEC_DEFAULT, "1 秒 = 60 像素（默认）"),
            ("30秒", 2.0, "1 秒 = 2 像素（30 秒/pixel）"),
            ("5分", 2.0 / 60, "1 秒 = 1/30 像素（5 分/pixel）"),
            ("1时", 2.0 / 3600, "1 秒 = 1/1800 像素（1 时/pixel）"),
        ]:
            btn = QPushButton(f"/{label}/格")
            btn.setToolTip(tip)
            if pps == PX_PER_SEC_DEFAULT:
                self._btn_zoom_1s = btn
            elif abs(pps - 2.0) < 1e-6:
                self._btn_zoom_30s = btn
            elif abs(pps - 2.0 / 60) < 1e-6:
                self._btn_zoom_5min = btn
            else:
                self._btn_zoom_1h = btn
            row2.addWidget(btn)
        # 自适应按钮
        self._btn_zoom_fit = QPushButton("自适应")
        self._btn_zoom_fit.setToolTip("按窗口宽度自动适配缩放（Cmd/Ctrl + 0）")
        row2.addWidget(self._btn_zoom_fit)
        self._ctrl_lay.addLayout(row2)

    # ---- 缩放 ----

    def set_px_per_sec(self, pps: float):
        self._zoom = zoom_from_px_per_sec(pps)
        # 同步滑块（blockSignals 避免重入）
        v = int(self._zoom * 1000)
        if self._slider_zoom.value() != v:
            self._slider_zoom.blockSignals(True)
            self._slider_zoom.setValue(v)
            self._slider_zoom.blockSignals(False)
        self._scene.set_px_per_sec(pps)
        self._lbl_zoom.setText(_fmt_px_per_sec(pps))

    def _on_zoom_slider(self, v: int):
        z = v / 1000.0
        pps = px_per_sec_from_zoom(z)
        self._zoom = z
        # 直接重建 scene（不走 set_px_per_sec，否则会和滑块互相触发）
        self._scene._px_per_sec = pps
        self._scene._rebuild()
        self._lbl_zoom.setText(_fmt_px_per_sec(pps))
        self.zoomChanged.emit(pps)

    def _zoom_by(self, factor: float):
        new_z = max(0.0, min(1.0, self._zoom * factor))
        self.set_px_per_sec(px_per_sec_from_zoom(new_z))

    def _zoom_fit(self):
        """按当前窗口宽度自适应。"""
        total = self._scene.total_duration()
        if total <= 0:
            return
        view_w = self._view.viewport().width()
        if view_w <= 0:
            return
        # 让总宽 = view_w，留 LEFT_PAD*2
        target_pps = max(PX_PER_SEC_MIN, min(PX_PER_SEC_MAX, (view_w - LEFT_PAD * 4) / total))
        self.set_px_per_sec(target_pps)

    def _on_scene_rebuilt(self):
        # sceneRect 变了：让 view 滚到最左
        self._view.horizontalScrollBar().setValue(0)
        # 更新总时长标签
        total = self._scene.total_duration()
        self._lbl_total.setText(f"总时长 {fmt_time(total, self._scene.px_per_sec)}")
        # 同步缩放标签
        self._lbl_zoom.setText(_fmt_px_per_sec(self._scene.px_per_sec))

    # ---- 公共 API ----

    def set_clips(self, clips: list, get_dur_fn: Callable[[str], float]):
        self._scene.set_clips(clips, get_dur_fn)
        # 重建后更新总时长
        total = self._scene.total_duration()
        self._lbl_total.setText(f"总时长 {fmt_time(total, self._scene.px_per_sec)}")
        # 海报：默认展示第 0 个 clip 的首帧；空时显示引导语
        if clips:
            self.set_poster_for_clip_idx(0)
        else:
            self._poster_clip_idx = -1
            self._show_poster_text("把片段拖进时间轴\n或点击 ▶ 播放")

    # ---- 海报（首帧 / 引导语） ----

    def _show_poster(self, show: bool):
        """显示/隐藏海报层。播放时隐藏。"""
        self._poster.setVisible(show)
        if show:
            self._poster.raise_()

    def _show_poster_text(self, text: str):
        """把海报切到纯文字模式（清掉之前抽到的缩略图）。"""
        self._poster.setPixmap(QPixmap())
        self._poster.setText(text)
        self._show_poster(True)

    def _show_poster_pixmap(self, pix: QPixmap):
        """把海报切到图片模式：黑底 + 居中显示首帧。"""
        if pix.isNull():
            return
        scaled = pix.scaled(
            self._video_box.size(),
            Qt.KeepAspectRatio,
            Qt.SmoothTransformation,
        )
        self._poster.setPixmap(scaled)
        self._poster.setText("")
        self._show_poster(True)

    def set_poster_for_clip_idx(self, idx: int):
        """指定要展示首帧的 clip 行号。-1 = 切回引导语。"""
        clips = self._scene._clips
        if not clips or idx < 0 or idx >= len(clips):
            self._poster_clip_idx = -1
            self._show_poster_text("把片段拖进时间轴\n或点击 ▶ 播放")
            return
        self._poster_clip_idx = idx
        clip = clips[idx]
        # 计算海报用的目标尺寸（视频区像素）
        target_w = max(160, self._video_box.width() or 480)
        target_h = max(90, self._video_box.height() or 270)
        # 先查缓存；未命中调度后台抽帧（命中则 _on_poster_thumb_ready 也会被调一次）
        pix = self._thumbs.get(clip.path, clip.start, target_w, target_h)
        if pix is not None:
            self._show_poster_pixmap(pix)
        else:
            # 占位提示，等抽帧完成
            self._show_poster_text(f"抽帧中…\n{Path(clip.path).name}")

    def _on_poster_thumb_ready(self, path: str, time_sec: float, w: int, h: int):
        """ThumbnailCache 抽帧完成 → 同步给海报（如果还是当前期望的那条）。"""
        # 只在还是这条 clip 时更新
        idx = self._poster_clip_idx
        if idx < 0:
            return
        clip = self._scene._clips[idx] if idx < len(self._scene._clips) else None
        if clip is None or clip.path != path or abs(clip.start - time_sec) > 0.5:
            return
        pix = self._thumbs._cache.get((path, float(time_sec), w, h))
        if pix is not None:
            self._show_poster_pixmap(pix)

    def _refresh_poster_for_state(self):
        """根据 clips 列表 + 播放状态，决定是否展示海报。"""
        clips = self._scene._clips
        if not clips:
            self._show_poster_text("把片段拖进时间轴\n或点击 ▶ 播放")
            return
        if self._player.is_playing():
            self._show_poster(False)
            return
        # 没在播：展示当前 clip 的首帧（默认第一个）
        idx = self._poster_clip_idx if 0 <= self._poster_clip_idx < len(clips) else 0
        self.set_poster_for_clip_idx(idx)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        # 海报跟随视频区尺寸
        if hasattr(self, "_poster") and hasattr(self, "_video_box"):
            self._poster.resize(self._video_box.size())

    def get_clips(self) -> list:
        return self._scene.get_clips()

    def scene(self) -> TimelineScene:
        return self._scene

    def graphicsView(self) -> "_TimelineGraphicsView":
        return self._view

    def player(self) -> "TimelinePlayer":
        return self._player

    # ---- 播放控制 ----

    def _on_play_pause(self):
        if not self._scene._clips:
            return
        if self._player.is_playing():
            self._player.pause()
        else:
            # 从当前播放头位置开始
            cur = self._scene.current_playhead_time()
            if cur < 0:
                cur = 0.0
            # 如果已经播到末尾，从头开始
            if cur >= self._scene.total_duration() - 0.01:
                cur = 0.0
            self._player.play(from_global_time=cur)

    def _on_stop(self):
        self._player.stop()
        # 播放头回到 0
        self._scene.set_playhead_time(0.0)
        self._lbl_cur_time.setText("00:00.0")
        self._btn_play.setText("▶")
        # 海报：回到第一个 clip 的首帧
        self._poster_clip_idx = 0
        self._refresh_poster_for_state()

    def _on_current_clip_changed(self, idx: int):
        """播放器切到新 clip 时（可能因为播放中跨段）→ 更新海报用 idx。
        播放中不显示海报；停止/暂停时才显示。"""
        self._poster_clip_idx = idx
        # 播放中不刷新（避免闪烁），停止/暂停时由 _refresh_poster_for_state 触发
        if not self._player.is_playing():
            self._refresh_poster_for_state()

    def _on_seek_requested(self, t: float):
        """用户点击标尺 / 时间轴空白 → 跳转播放头；如果在播则同步 seek 播放器。"""
        # 限制到总时长
        t = max(0.0, min(t, self._scene.total_duration()))
        self._scene.set_playhead_time(t)
        self._lbl_cur_time.setText(fmt_time(t, self._scene.px_per_sec))
        if self._player.is_playing():
            self._player.seek(t)
        else:
            # 不在播：让播放头也带位置
            self._player._global_time = t
            # 不发 playbackTimeChanged（已经手动更新了 UI）

    def _on_player_time(self, t: float):
        """播放器驱动播放头 + 时间标签。"""
        self._scene.set_playhead_time(t)
        self._lbl_cur_time.setText(fmt_time(t, self._scene.px_per_sec))

    def _on_player_state(self, playing: bool):
        self._btn_play.setText("⏸" if playing else "▶")
        self._lbl_cur_time.setStyleSheet(
            "font-family: Menlo, monospace; font-size: 11px; color: #d32f2f; font-weight: bold;"
            if playing else
            "font-family: Menlo, monospace; font-size: 11px; color: #d32f2f;"
        )
        # 海报：播时隐藏，停/暂停时显示当前 clip 首帧
        self._refresh_poster_for_state()

    def _on_player_finished(self):
        self._btn_play.setText("▶")
        # 播放头保留在末尾
        total = self._scene.total_duration()
        self._lbl_cur_time.setText(fmt_time(total, self._scene.px_per_sec))

    # ---- 键盘 ----

    def keyPressEvent(self, event):
        # Cmd/Ctrl + '+' / '-' / '0' 缩放
        if event.modifiers() & (Qt.ControlModifier | Qt.MetaModifier):
            if event.key() in (Qt.Key_Plus, Qt.Key_Equal):
                self._zoom_by(1.25)
                event.accept()
                return
            if event.key() == Qt.Key_Minus:
                self._zoom_by(1 / 1.25)
                event.accept()
                return
            if event.key() == Qt.Key_0:
                self._zoom_fit()
                event.accept()
                return
        # 空格 → 播放/暂停
        if event.key() == Qt.Key_Space:
            self._on_play_pause()
            event.accept()
            return
        # ←/→ 1 秒跳转；Shift+←/→ 5 秒
        if event.key() in (Qt.Key_Left, Qt.Key_Right):
            cur = self._scene.current_playhead_time()
            if cur < 0:
                cur = 0.0
            step = 5.0 if event.modifiers() & Qt.ShiftModifier else 1.0
            if event.key() == Qt.Key_Left:
                cur = max(0.0, cur - step)
            else:
                cur = min(self._scene.total_duration(), cur + step)
            self._on_seek_requested(cur)
            event.accept()
            return
        super().keyPressEvent(event)


def _fmt_px_per_sec(pps: float) -> str:
    """滑块右边那个标签的显示。"""
    if pps >= 1:
        return f"{pps:.1f} px/s"
    if pps >= 0.01:
        # 用 1/pps 表示"几秒/pixel"
        return f"{1/pps:.1f} s/px"
    return f"{1/pps:.0f} s/px"


class _TimelineGraphicsView(QGraphicsView):
    """QGraphicsView 子类：把滚轮/键盘事件转发到外层 TimelineView 处理。"""

    def wheelEvent(self, event):
        # Ctrl/Cmd + 滚轮：缩放
        if event.modifiers() & (Qt.ControlModifier | Qt.MetaModifier):
            delta = event.pixelDelta().y() or event.angleDelta().y()
            if delta != 0:
                tl = self.parent()
                while tl is not None and not isinstance(tl, TimelineView):
                    tl = tl.parent()
                if isinstance(tl, TimelineView):
                    tl._zoom_by(1.15 if delta > 0 else 1 / 1.15)
            event.accept()
            return
        # Shift + 滚轮：水平滚动
        if event.modifiers() & Qt.ShiftModifier:
            dx = event.pixelDelta().x() or event.angleDelta().x()
            if dx != 0:
                hbar = self.horizontalScrollBar()
                hbar.setValue(hbar.value() - dx)
            event.accept()
            return
        # 默认：垂直 swipe → 水平滚动
        pixel_x = event.pixelDelta().x()
        pixel_y = event.pixelDelta().y()
        angle_y = event.angleDelta().y()
        if pixel_x != 0:
            delta = pixel_x
        elif pixel_y != 0:
            delta = pixel_y
        else:
            delta = angle_y
        if delta != 0:
            hbar = self.horizontalScrollBar()
            hbar.setValue(hbar.value() - delta)
        event.accept()
