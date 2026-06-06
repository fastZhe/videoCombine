"""
可视化时间轴（Phase 2.1）

用 QGraphicsView + 自绘 ClipBlock 实现：
- 每个片段是按 duration 比例的水平方块
- 1 秒 = 60px（可缩放）
- 拖 body 中部 → 重排
- 拖 body 左/右边缘 → 改 start / end
- 双击 body → 通知 MainWindow 打开帧选择弹窗
- 右键 → 上下文菜单（倍速 / 删除）
"""
from __future__ import annotations

from pathlib import Path
from typing import Callable, List, Optional

from PySide6.QtCore import Qt, QRectF, QPointF, Signal
from PySide6.QtGui import (
    QBrush, QColor, QFont, QPainter, QPen,
    QAction, QCursor,
)
from PySide6.QtWidgets import (
    QGraphicsItem, QGraphicsScene, QGraphicsView,
    QMenu, QStyleOptionGraphicsItem, QWidget,
)

# ---- 视觉常量 ----
PX_PER_SEC = 60
BLOCK_HEIGHT = 50
BLOCK_GAP_Y = 10
HANDLE_WIDTH = 8
LEFT_PAD = 20
RULER_HEIGHT = 30


class ClipBlock(QGraphicsItem):
    """单个片段方块：自绘 body + 左/右 handle + label

    所有状态变更通过 callback 通知上层（不在 drag 中直接改 clip，避免 N 次 rebuild）。
    drag release 时再 commit。
    """

    def __init__(self, clip, row: int, callback: Callable):
        super().__init__()
        self.clip = clip
        self.row = row
        self.callback = callback
        self._width = 100.0
        self._drag_kind: Optional[str] = None   # 'move' | 'resize_l' | 'resize_r'
        self._drag_start_x = 0.0
        self._drag_start_value = 0.0            # move: x 位置; resize_l: start; resize_r: end
        self._drag_start_width = 100.0
        self.setAcceptHoverEvents(True)
        self.setFlag(QGraphicsItem.ItemIsSelectable, True)

    # ---- 几何 / 绘制 ----

    def boundingRect(self) -> QRectF:
        return QRectF(0, 0, self._width, BLOCK_HEIGHT)

    def set_width(self, w: float):
        self.prepareGeometryChange()
        self._width = max(20.0, w)
        self.update()

    def paint(self, painter: QPainter, option: QStyleOptionGraphicsItem, widget=None):
        rect = self.boundingRect()
        # body
        painter.setBrush(QBrush(QColor("#5b9bd5")))
        painter.setPen(QPen(QColor("#1e88e5"), 1))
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
        # 文字只画在 body 区域内（避开 handle）
        text_rect = rect.adjusted(HANDLE_WIDTH + 4, 0, -HANDLE_WIDTH - 4, 0)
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
        event.accept()

    def mouseMoveEvent(self, event):
        if self._drag_kind is None:
            super().mouseMoveEvent(event)
            return
        delta_px = event.scenePos().x() - self._drag_start_x
        # 实时回调给 scene
        if self.callback:
            self.callback('drag', self.row, self._drag_kind, self._drag_start_value, delta_px)
        event.accept()

    def mouseReleaseEvent(self, event):
        if self._drag_kind:
            kind = self._drag_kind
            self._drag_kind = None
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


class TimelineView(QGraphicsView):
    """时间轴主视图：滚动 + 缩放。"""
    # 信号：old_idx, new_idx
    clipReordered = Signal(int, int)
    # 信号：row, new_start
    clipStartChanged = Signal(int, float)
    # 信号：row, new_end
    clipEndChanged = Signal(int, float)
    # 信号：row
    clipDoubleClicked = Signal(int)
    # 信号：row, screen_pos
    clipContextMenu = Signal(int, object)

    def __init__(self, parent=None):
        super().__init__(parent)
        self._scene = TimelineScene(self)
        self.setScene(self._scene)
        # 横向滚动
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarAsNeeded)
        self.setVerticalScrollBarPolicy(Qt.ScrollBarAsNeeded)
        self.setRenderHint(QPainter.Antialiasing)
        # 滚轮缩放
        self._zoom = 1.0
        # 触摸板优化：scrollbar 步长加大让滑动更跟手
        self.horizontalScrollBar().setSingleStep(30)
        self.horizontalScrollBar().setPageStep(120)

    def wheelEvent(self, event):
        # Ctrl+Cmd + 滚轮：缩放
        if event.modifiers() & Qt.ControlModifier:
            # 优先 pixelDelta（trackpad），fallback angleDelta（鼠标）
            delta = event.pixelDelta().y() or event.angleDelta().y()
            if delta != 0:
                factor = 1.15 if delta > 0 else 1 / 1.15
                self.scale(factor, 1.0)
                self._zoom *= factor
            event.accept()
            return
        # Shift + 滚轮：水平滚动（兼容老习惯）
        if event.modifiers() & Qt.ShiftModifier:
            dx = event.pixelDelta().x() or event.angleDelta().x()
            if dx != 0:
                hbar = self.horizontalScrollBar()
                hbar.setValue(hbar.value() - dx)
            event.accept()
            return
        # 默认：垂直 swipe（trackpad）或垂直滚轮（鼠标）都映射为水平滚动
        # 因为时间轴是水平的，垂直方向没用
        pixel_x = event.pixelDelta().x()
        pixel_y = event.pixelDelta().y()
        angle_y = event.angleDelta().y()
        if pixel_x != 0:
            delta = pixel_x           # 横向 trackpad swipe
        elif pixel_y != 0:
            delta = pixel_y           # 纵向 trackpad swipe → 水平滚动
        else:
            delta = angle_y           # 鼠标滚轮
        if delta != 0:
            hbar = self.horizontalScrollBar()
            hbar.setValue(hbar.value() - delta)
        event.accept()

    # ---- 公共 API ----

    def set_clips(self, clips: list, get_dur_fn: Callable[[str], float]):
        """按 project.clips 重建整个时间轴。"""
        self._scene.set_clips(clips, get_dur_fn)
        # 自适应 sceneRect（左右留 20px padding）
        total_w = self._scene.total_width + LEFT_PAD * 2
        total_h = max(200, self._scene.height() + RULER_HEIGHT + 40)
        self._scene.setSceneRect(0, 0, total_w, total_h)

    def get_clips(self) -> list:
        return self._scene.get_clips()


class TimelineScene(QGraphicsScene):
    """时间轴场景：上方画标尺 + 下方放 ClipBlock。"""

    def __init__(self, view: TimelineView):
        super().__init__()
        self._view = view
        self._blocks: List[ClipBlock] = []
        self._clips: list = []
        self._get_dur_fn: Callable = lambda p: 5.0
        self.total_width = 0.0

    def get_dur(self, path: str) -> float:
        try:
            return float(self._get_dur_fn(path))
        except Exception:
            return 5.0

    def set_clips(self, clips: list, get_dur_fn: Callable):
        self._clips = clips
        self._get_dur_fn = get_dur_fn
        self._rebuild()

    def get_clips(self) -> list:
        return self._clips

    def _rebuild(self):
        # 清空旧
        for b in self._blocks:
            self.removeItem(b)
        self._blocks.clear()
        # 重建
        x = LEFT_PAD
        y = RULER_HEIGHT + 10
        for i, clip in enumerate(self._clips):
            if clip.end > 0:
                dur_phys = max(0.0, clip.end - clip.start)
            else:
                dur_phys = max(0.0, self.get_dur(clip.path) - clip.start)
            # 显示宽度按物理时长（未考虑 speed；speed 用文字标在块上）
            w = max(20.0, dur_phys * PX_PER_SEC)
            block = ClipBlock(clip, i, self._on_block_event)
            block.setPos(x, y)
            block.set_width(w)
            self.addItem(block)
            self._blocks.append(block)
            x += w + 5  # 块间小缝隙
        self.total_width = x - 5
        # 标尺
        self._draw_ruler()

    def _draw_ruler(self):
        # 用背景 brush 替代复杂标尺：scene 顶层画一个半透明横条 + 每秒一格
        # 这里简化：在 RULER_HEIGHT 区域放一个浅色矩形 + 文本
        from PySide6.QtWidgets import QGraphicsRectItem, QGraphicsSimpleTextItem
        bg = QGraphicsRectItem(0, 0, self.total_width + LEFT_PAD * 2, RULER_HEIGHT)
        bg.setBrush(QBrush(QColor("#f5f5f5")))
        bg.setPen(Qt.NoPen)
        bg.setZValue(-1)
        self.addItem(bg)
        # 每秒一刻度
        max_sec = int(self.total_width / PX_PER_SEC) + 1
        for s in range(0, max_sec + 1):
            x = LEFT_PAD + s * PX_PER_SEC
            # 刻度线（小竖线）
            tick = QGraphicsRectItem(x, RULER_HEIGHT - 6, 1, 6)
            tick.setBrush(QBrush(QColor("#888")))
            tick.setPen(Qt.NoPen)
            tick.setZValue(-1)
            self.addItem(tick)
            if s % 5 == 0:
                # 数字
                lbl = QGraphicsSimpleTextItem(f"{s}s")
                lbl.setBrush(QBrush(QColor("#333")))
                f = QFont()
                f.setPixelSize(10)
                lbl.setFont(f)
                lbl.setPos(x + 2, 4)
                lbl.setZValue(-1)
                self.addItem(lbl)

    def _on_block_event(self, kind: str, row: int, payload, start_value: float, delta_px: float):
        if kind == 'drag' and payload == 'move':
            # 移动中：实时更新方块 X（不 commit）
            block = self._blocks[row]
            block.setX(start_value + delta_px)
        elif kind == 'drag' and payload == 'resize_l':
            # 拖左 handle 改 start
            block = self._blocks[row]
            new_start = start_value + delta_px / PX_PER_SEC
            if new_start < 0:
                new_start = 0.0
            if new_start >= self._clips[row].end:
                new_start = max(0.0, self._clips[row].end - 0.1)
            self._clips[row].start = new_start
            # 重算宽度
            if self._clips[row].end > 0:
                dur_phys = max(0.0, self._clips[row].end - new_start)
            else:
                dur_phys = max(0.0, self.get_dur(self._clips[row].path) - new_start)
            block.set_width(dur_phys * PX_PER_SEC)
            # 重新定位（X 不变，Y 不变）
            # 块 X 已经在 scene 中固定，这里只更新宽度
            # 但因为 start 改了，后续 rebuild 时位置会变。这里实时改的话，
            # 块的 X 应该跟着调整。
            # 简单：块的 X 是绝对位置，我们让 X 保持，但 start 改了；
            # 用户松手后 rebuild 会按新的 start 重新计算 X。
        elif kind == 'drag' and payload == 'resize_r':
            block = self._blocks[row]
            new_end = start_value + delta_px / PX_PER_SEC
            if new_end <= self._clips[row].start:
                new_end = self._clips[row].start + 0.1
            self._clips[row].end = new_end
            if new_end > 0:
                dur_phys = max(0.0, new_end - self._clips[row].start)
            else:
                dur_phys = max(0.0, self.get_dur(self._clips[row].path) - self._clips[row].start)
            block.set_width(dur_phys * PX_PER_SEC)
        elif kind == 'drag_done':
            # 拖完，通知 view 发出对应信号
            if payload == 'move':
                # 计算新行号
                block = self._blocks[row]
                new_x = block.x()
                new_row = self._compute_drop_row(new_x, row)
                if new_row != row:
                    # 通知 view 重排
                    self._view.clipReordered.emit(row, new_row)
                else:
                    # 归位
                    self._rebuild()
            elif payload == 'resize_l':
                self._view.clipStartChanged.emit(row, self._clips[row].start)
            elif payload == 'resize_r':
                self._view.clipEndChanged.emit(row, self._clips[row].end)
        elif kind == 'dblclick':
            self._view.clipDoubleClicked.emit(row)
        elif kind == 'contextmenu':
            self._view.clipContextMenu.emit(row, payload)

    def _compute_drop_row(self, new_x: float, old_row: int) -> int:
        """根据方块的新 X 坐标算出插入到哪一行（0..N-1）"""
        if not self._blocks:
            return 0
        if new_x < self._blocks[0].x():
            return 0
        for i, b in enumerate(self._blocks):
            block_center_x = b.x() + b._width / 2
            if new_x < block_center_x:
                return i
        return len(self._blocks) - 1
