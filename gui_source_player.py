"""
源视频播放器（Phase 2.4 后续）：选中源后可播放/拖动/标记起止/添加到时间轴/全屏预览/浮层独立预览。

复用 gui_preview.py 的 QMediaPlayer + QVideoWidget + QAudioOutput 模式。
不是输出预览，是源视频的浏览/选段工具。

特性：
- 播放控制：播放/暂停/快进5s/快退5s/倍速（0.25/0.5/0.75/1/1.5/2/3/4x）/音量
- 标记起止：标起点/标终点/微调
- 空格标记时间点：Space 添加标记；标记渲染在时间线(slider)上，点击跳转、右键弹出菜单
  （设为起点/设为终点/删除）
- 全屏预览（独立 QMainWindow）
- 浮层独立预览：把整个面板从主界面拆出来成为独立窗口；左右箭头切换上一个/下一个源视频
"""
from __future__ import annotations

from pathlib import Path
from typing import List, Optional, Tuple

from PySide6.QtCore import (
    QEvent, QObject, QPoint, QRect, QSize, Qt, QUrl, Signal,
)
from PySide6.QtGui import QKeySequence, QPainter, QPen, QShortcut
from PySide6.QtMultimedia import QAudioOutput, QMediaPlayer
from PySide6.QtMultimediaWidgets import QVideoWidget
from PySide6.QtWidgets import (
    QComboBox, QDoubleSpinBox, QHBoxLayout, QLabel, QMainWindow, QMenu,
    QPushButton, QSizePolicy, QSlider, QStyle, QStyleOptionSlider,
    QVBoxLayout, QWidget,
)


# ====================== 支持标记点的 Slider ======================

class MarkedSlider(QSlider):
    """在 QSlider 上绘制标记点（彩色小三角），点击/右键/修饰键有交互。

    标记数据是绝对毫秒值列表。颜色默认是橙色。
    交互：
      - 左键点标记              → 跳转到该时间点
      - Shift+左键点标记         → 把该标记设为起点（emit markerAssigned(ms, "in")）
      - Alt+左键点标记           → 把该标记设为终点（emit markerAssigned(ms, "out")）
      - 右键点标记              → 弹出菜单
    选中状态在 _selected_ms；外部可读 selected_ms()。
    """
    # 用户点击了某个标记（毫秒值）
    markerActivated = Signal(int)   # 单击：跳转
    markerContextRequested = Signal(int, QPoint)  # 右键：弹出菜单（毫秒值，全局坐标）
    # 用户用修饰键把标记分配为起点/终点（毫秒值，"in"/"out"）
    markerAssigned = Signal(int, str)
    # 选中状态变化（参数：是否有选中）
    selectionChanged = Signal(bool)

    def __init__(self, orientation=Qt.Horizontal, parent=None):
        super().__init__(orientation, parent)
        self._markers_ms: List[int] = []
        self._selected_ms: Optional[int] = None
        # 让 slider 上下都留点空间给标记
        self.setMinimumHeight(28)

    def set_markers(self, markers_sec: List[float], selected_sec: Optional[float] = None):
        self._markers_ms = sorted(max(0, int(round(m * 1000))) for m in markers_sec)
        old_selected = self._selected_ms
        if selected_sec is not None:
            self._selected_ms = max(0, int(round(selected_sec * 1000)))
        else:
            self._selected_ms = None
        if old_selected != self._selected_ms:
            self.selectionChanged.emit(self._selected_ms is not None)
        self.update()

    def clear_markers(self):
        self._markers_ms = []
        old_selected = self._selected_ms
        self._selected_ms = None
        if old_selected is not None:
            self.selectionChanged.emit(False)
        self.update()

    def selected_ms(self) -> Optional[int]:
        return self._selected_ms

    def _set_selected(self, m_ms: Optional[int]):
        old = self._selected_ms
        self._selected_ms = m_ms
        if old != m_ms:
            self.selectionChanged.emit(m_ms is not None)
        self.update()

    def paintEvent(self, event):
        super().paintEvent(event)
        if not self._markers_ms:
            return
        # PySide6 没暴露 SE_SliderGroove —— 直接从 widget geometry 推 groove 区域
        # groove 高度 = handle 高度；横向左右各缩 handle/2
        groove = self._compute_groove_rect()
        if groove.width() <= 0:
            return
        # 三角形底部在 groove.top() 上方 2px，顶部再向上 tick_h
        tick_h = 8
        base_y = groove.top() - 2
        tip_y = base_y - tick_h
        painter = QPainter(self)
        for m_ms in self._markers_ms:
            x = self._pos_for_value(m_ms, groove)
            if x < 0:
                continue
            color = self.palette().color(self.foregroundRole())
            if self._selected_ms is not None and m_ms == self._selected_ms:
                painter.setPen(QPen(color.darker(150), 1))
                painter.setBrush(self.palette().highlight())
            else:
                painter.setPen(QPen(color.darker(130), 1))
                painter.setBrush(self.palette().highlight().color().lighter(150))
            from PySide6.QtGui import QPolygon
            from PySide6.QtCore import QPoint
            poly = QPolygon([
                QPoint(x, base_y),
                QPoint(x - 4, tip_y),
                QPoint(x + 4, tip_y),
            ])
            painter.drawPolygon(poly)
        painter.end()

    def _compute_groove_rect(self) -> QRect:
        """估算 groove 矩形：横向 (handle/2, width - handle/2)，纵向居中。
        handle 大小 = min(width, height) 的 ~60%（QSlider 默认风格 handle 是正方形）。"""
        w = self.width()
        h = self.height()
        if w <= 0 or h <= 0:
            return QRect(0, 0, 0, 0)
        handle = max(8, int(min(w, h) * 0.6))
        # 横向 inset
        left = handle // 2
        right = w - (handle - handle // 2)
        # 纵向：groove 高度 = 4px，垂直居中
        groove_h = 4
        top = (h - groove_h) // 2
        return QRect(left, top, max(0, right - left), groove_h)

    def _pos_for_value(self, value_ms: int, groove: QRect) -> int:
        """把毫秒值映射到 groove 内的 x 像素。value 越界返回 -1。"""
        span = self.maximum() - self.minimum()
        if span <= 0:
            return -1
        if value_ms < self.minimum() or value_ms > self.maximum():
            return -1
        ratio = (value_ms - self.minimum()) / span
        return int(groove.left() + ratio * groove.width())

    def _value_for_pos(self, x: int) -> int:
        """把 x 像素映射回 value (毫秒)。"""
        groove = self._compute_groove_rect()
        if groove.width() <= 0:
            return self.minimum()
        ratio = (x - groove.left()) / groove.width()
        ratio = max(0.0, min(1.0, ratio))
        return int(self.minimum() + ratio * (self.maximum() - self.minimum()))

    def _hit_test_marker(self, x: int, y: int, tol: int = 6) -> Optional[int]:
        """判断 (x, y) 是否落在某个标记的 ±tol 范围内。"""
        groove = self._compute_groove_rect()
        for m_ms in self._markers_ms:
            mx = self._pos_for_value(m_ms, groove)
            if mx < 0:
                continue
            if abs(x - mx) <= tol and y <= groove.top() + 2:
                return m_ms
        return None

    def mousePressEvent(self, event):
        mods = event.modifiers()
        x, y = int(event.position().x()), int(event.position().y())
        # 左键：修饰键决定行为
        if event.button() == Qt.LeftButton and self._markers_ms:
            hit = self._hit_test_marker(x, y)
            if hit is not None:
                # 修饰键：Shift = in, Alt/Ctrl = out
                if mods & Qt.ShiftModifier:
                    self._set_selected(hit)
                    self.markerAssigned.emit(hit, "in")
                    event.accept()
                    return
                if mods & (Qt.AltModifier | Qt.ControlModifier):
                    self._set_selected(hit)
                    self.markerAssigned.emit(hit, "out")
                    event.accept()
                    return
                # 无修饰键：跳转到该时间点（保留原有"点击=跳转"行为）
                self._set_selected(hit)
                self.markerActivated.emit(hit)
                event.accept()
                return
        # 右键
        if event.button() == Qt.RightButton and self._markers_ms:
            hit = self._hit_test_marker(x, y)
            if hit is not None:
                self._set_selected(hit)
                self.markerContextRequested.emit(hit, event.globalPosition().toPoint())
                event.accept()
                return
        # 其它点击（非标记区域）：清掉选中
        if event.button() == Qt.LeftButton and self._selected_ms is not None:
            self._set_selected(None)
        super().mousePressEvent(event)


# ====================== 浮层独立窗口 ======================

class FloatingPlayerWindow(QMainWindow):
    """源视频预览的浮层独立窗口。

    把 SourcePlayerPane 从主界面 reparent 进来作为 central widget。
    顶部自定义条带上有：上一个 / 文件名 / 下一个 / 关闭浮层。
    """
    closed = Signal()  # 浮层关闭（用户点 × 或 close_emit）

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setWindowTitle("源视频预览 - 浮层")
        # 自定义顶栏（不用 QToolBar，避免复杂样式）
        self._topbar = QWidget()
        tb_lay = QHBoxLayout(self._topbar)
        tb_lay.setContentsMargins(6, 4, 6, 4)
        tb_lay.setSpacing(6)
        self.btn_prev = QPushButton("◀ 上一个")
        self.btn_prev.setToolTip("切换到源表中的上一个视频")
        self.lbl_name = QLabel("—")
        self.lbl_name.setStyleSheet("font-weight: bold;")
        self.lbl_name.setAlignment(Qt.AlignCenter)
        self.lbl_name.setMinimumWidth(150)
        self.btn_next = QPushButton("下一个 ▶")
        self.btn_next.setToolTip("切换到源表中的下一个视频")
        self.btn_close = QPushButton("✕ 回到主界面")
        self.btn_close.setToolTip("把预览放回主界面左栏")
        tb_lay.addWidget(self.btn_prev)
        tb_lay.addWidget(self.lbl_name, 1)
        tb_lay.addWidget(self.btn_next)
        tb_lay.addWidget(self.btn_close)
        # 浮层窗口整体布局：顶栏 + central widget
        wrapper = QWidget()
        wrap_lay = QVBoxLayout(wrapper)
        wrap_lay.setContentsMargins(0, 0, 0, 0)
        wrap_lay.setSpacing(0)
        wrap_lay.addWidget(self._topbar)
        # central widget 由外部 set_central_player() 设置
        self._central_holder = QWidget()
        wrap_lay.addWidget(self._central_holder, 1)
        self.setCentralWidget(wrapper)
        self.resize(720, 540)
        # 关闭事件 → 发 closed 信号，让 SourcePlayerPane 走清理逻辑
        self.installEventFilter(_FloatingEventFilter(self))

    def set_central_player(self, player: QWidget):
        """把 SourcePlayerPane reparent 到 _central_holder。"""
        lay = self._central_holder.layout()
        if lay is None:
            lay = QVBoxLayout(self._central_holder)
            lay.setContentsMargins(0, 0, 0, 0)
            lay.setSpacing(0)
        else:
            # 清理旧子 widget
            while lay.count():
                item = lay.takeAt(0)
                w = item.widget()
                if w is not None:
                    w.setParent(None)
        lay.addWidget(player, 1)

    def take_central_player(self) -> Optional[QWidget]:
        """把 SourcePlayerPane 取出（调用后 player 的 parent 变 None）。"""
        lay = self._central_holder.layout()
        if lay is None or lay.count() == 0:
            return None
        item = lay.takeAt(0)
        w = item.widget()
        if w is not None:
            w.setParent(self)  # 给个临时 parent 防止被销毁
        return w

    def set_source_name(self, name: str):
        self.lbl_name.setText(name if name else "—")


class _FloatingEventFilter(QObject):
    """把浮层 QMainWindow 的 Close 事件转成 Signal。"""
    def __init__(self, win: FloatingPlayerWindow):
        super().__init__(win)
        self._win = win
        win.installEventFilter(self)

    def eventFilter(self, obj, event):
        if obj is self._win and event.type() == QEvent.Close:
            self._win.closed.emit()
        return False


# ====================== 主面板 ======================

class SourcePlayerPane(QWidget):
    """选中源视频后用：播放/暂停/scrub/音量/倍速/快进快退/标起止/微调/标记时间点/添加到时间轴/全屏/浮层。

    信号：
        segmentAdded(float, float)  # 用户点了"添加"，emit (start_sec, end_sec)
        fullscreenToggled(bool)    # 用户点了"全屏预览"
        videoAspectChanged(float)  # load_video 后 emit 视频的 width/height 比
        prevSourceRequested()      # 浮层态下用户点了"上一个"
        nextSourceRequested()      # 浮层态下用户点了"下一个"
        floatingClosed()           # 浮层窗口关闭（要求回到主界面）
    """
    segmentAdded = Signal(float, float)
    fullscreenToggled = Signal(bool)
    videoAspectChanged = Signal(float)
    prevSourceRequested = Signal()
    nextSourceRequested = Signal()
    floatingClosed = Signal()

    # 微调步长（秒）
    NUDGE_STEP = 0.1
    # 标记点路径（ms）→ 颜色
    MARK_COLOR = None  # 留空用调色板
    # 快进/快退默认 5 秒；支持 5s 和 10s 两档（10s 用 Ctrl+←/→ 触发）
    SKIP_STEP_SEC = 5.0
    SKIP_STEP_LARGE_SEC = 10.0
    # 支持的倍速
    SPEED_OPTIONS = [0.25, 0.5, 0.75, 1.0, 1.5, 2.0, 3.0, 4.0]

    def __init__(self, parent=None):
        super().__init__(parent)
        self._current_path: Optional[str] = None
        self._mark_in: float = -1.0   # -1 = 未设
        self._mark_out: float = -1.0
        self._video_w: int = 0        # 视频原始宽
        self._video_h: int = 0        # 视频原始高
        # 标记点（秒，浮点）
        self._markers: List[float] = []
        # 全屏状态：用一个独立的 QMainWindow 装 QVideoWidget，避免对浮窗态 QDockWidget
        # 调 showFullScreen() 行为不可靠（macOS 上尤其）。
        self._fs_window: Optional[QMainWindow] = None
        self._fs_shortcut: Optional[QShortcut] = None
        # 浮层独立窗口
        self._float_window: Optional[FloatingPlayerWindow] = None
        # 标记点上下文菜单（避免重复创建）
        self._marker_menu: Optional[QMenu] = None
        self._marker_menu_target_ms: int = 0
        self._main_layout: Optional[QVBoxLayout] = None
        self._build_ui()
        self._update_marks_label()
        # 在视频 widget 上装事件过滤器，用于全屏时双击退出
        self.video.installEventFilter(self)
        # 焦点策略：让 SourcePlayerPane 可以接收键盘事件（空格）
        self.setFocusPolicy(Qt.StrongFocus)
        # 全局空格快捷键（在面板激活时也响应）
        self._space_shortcut = QShortcut(QKeySequence(Qt.Key_Space), self)
        self._space_shortcut.setContext(Qt.WidgetWithChildrenShortcut)
        self._space_shortcut.activated.connect(self._on_space_pressed)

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
        # === 播放控制行（仅 transport：▶/⏪⏩/倍速/全屏/浮层）===
        ctrl = QHBoxLayout()
        self.btn_play = QPushButton("▶")
        self.btn_play.setFixedWidth(36)
        self.btn_play.setToolTip("播放 / 暂停")
        self.btn_play.clicked.connect(self._toggle_play)
        ctrl.addWidget(self.btn_play)
        # 快退 10s / 5s
        self.btn_rewind_10 = QPushButton("⏪ 10s")
        self.btn_rewind_10.setToolTip("快退 10 秒（Ctrl+←）")
        self.btn_rewind_10.setFixedWidth(62)
        self.btn_rewind_10.clicked.connect(self._rewind_10)
        ctrl.addWidget(self.btn_rewind_10)
        self.btn_rewind = QPushButton("⏪ 5s")
        self.btn_rewind.setToolTip("快退 5 秒（Shift+←）")
        self.btn_rewind.setFixedWidth(58)
        self.btn_rewind.clicked.connect(self._rewind)
        ctrl.addWidget(self.btn_rewind)
        # 快进 5s / 10s
        self.btn_forward = QPushButton("5s ⏩")
        self.btn_forward.setToolTip("快进 5 秒（Shift+→）")
        self.btn_forward.setFixedWidth(58)
        self.btn_forward.clicked.connect(self._forward)
        ctrl.addWidget(self.btn_forward)
        self.btn_forward_10 = QPushButton("10s ⏩")
        self.btn_forward_10.setToolTip("快进 10 秒（Ctrl+→）")
        self.btn_forward_10.setFixedWidth(62)
        self.btn_forward_10.clicked.connect(self._forward_10)
        ctrl.addWidget(self.btn_forward_10)
        # 倍速
        self.cmb_speed = QComboBox()
        for sp in self.SPEED_OPTIONS:
            self.cmb_speed.addItem(f"{sp:g}x", sp)
        idx_1x = self.SPEED_OPTIONS.index(1.0)
        self.cmb_speed.setCurrentIndex(idx_1x)
        self.cmb_speed.setToolTip("倍速播放")
        self.cmb_speed.setFixedWidth(72)
        self.cmb_speed.currentIndexChanged.connect(self._on_speed_changed)
        ctrl.addWidget(self.cmb_speed)
        # 全屏
        self.btn_fullscreen = QPushButton("⛶")
        self.btn_fullscreen.setFixedWidth(36)
        self.btn_fullscreen.setToolTip("全屏预览（视频填满屏幕，比例与视频一致）")
        self.btn_fullscreen.clicked.connect(self._toggle_fullscreen)
        ctrl.addWidget(self.btn_fullscreen)
        # 浮层独立窗口
        self.btn_floating = QPushButton("🪟")
        self.btn_floating.setFixedWidth(36)
        self.btn_floating.setToolTip("把整个预览作为浮层独立出来（可切换上一个/下一个视频）")
        self.btn_floating.clicked.connect(self._toggle_floating)
        ctrl.addWidget(self.btn_floating)
        ctrl.addStretch()
        v.addLayout(ctrl)
        # === 时间轴行（独占整行：左侧时间 + 右侧 slider）===
        timeline_row = QHBoxLayout()
        timeline_row.setSpacing(6)
        self.lbl_time = QLabel("00:00 / 00:00")
        self.lbl_time.setMinimumWidth(100)
        self.lbl_time.setAlignment(Qt.AlignCenter)
        self.lbl_time.setStyleSheet("font-family: Menlo, monospace; font-size: 12px;")
        timeline_row.addWidget(self.lbl_time, 0)
        # 带标记的 slider（stretch=1 占据剩余宽度）
        self.slider = MarkedSlider(Qt.Horizontal)
        self.slider.setEnabled(False)
        self.slider.sliderMoved.connect(self._on_slider_moved)
        self.slider.markerActivated.connect(self._on_marker_activated)
        self.slider.markerContextRequested.connect(self._on_marker_context)
        self.slider.markerAssigned.connect(self._on_marker_assigned)
        self.slider.selectionChanged.connect(self._on_marker_selection_changed)
        timeline_row.addWidget(self.slider, 1)
        v.addLayout(timeline_row)
        # 标记点操作行
        mark_ctrl = QHBoxLayout()
        self.btn_add_marker = QPushButton("+ 标记 (Space)")
        self.btn_add_marker.setToolTip("在当前播放位置插入一个时间点标记（快捷键：空格）")
        self.btn_add_marker.clicked.connect(self._add_marker_at_current)
        mark_ctrl.addWidget(self.btn_add_marker)
        self.btn_clear_markers = QPushButton("清空标记")
        self.btn_clear_markers.setToolTip("清掉所有标记点")
        self.btn_clear_markers.clicked.connect(self._clear_markers)
        mark_ctrl.addWidget(self.btn_clear_markers)
        # 选中标记→起止（无选中时灰掉）
        self.btn_sel_to_in = QPushButton("← 选中→起点")
        self.btn_sel_to_in.setToolTip("把当前选中的标记点设为起点（无选中时灰掉）\n"
                                      "也可 Shift+左键点标记直接设起点")
        self.btn_sel_to_in.setEnabled(False)
        self.btn_sel_to_in.clicked.connect(self._on_sel_to_in_clicked)
        mark_ctrl.addWidget(self.btn_sel_to_in)
        self.btn_sel_to_out = QPushButton("选中→终点 →")
        self.btn_sel_to_out.setToolTip("把当前选中的标记点设为终点（无选中时灰掉）\n"
                                       "也可 Alt+左键点标记直接设终点")
        self.btn_sel_to_out.setEnabled(False)
        self.btn_sel_to_out.clicked.connect(self._on_sel_to_out_clicked)
        mark_ctrl.addWidget(self.btn_sel_to_out)
        self.lbl_marker_count = QLabel("标记: 0")
        self.lbl_marker_count.setStyleSheet("font-family: Menlo, monospace; font-size: 11px; color: #555;")
        mark_ctrl.addWidget(self.lbl_marker_count)
        mark_ctrl.addStretch()
        v.addLayout(mark_ctrl)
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
        longest_text = "起点: 99999.99s  终点: 99999.99s  时长: 99999.99s"
        fm = self.lbl_marks.fontMetrics()
        marks_w = fm.horizontalAdvance(longest_text) + 8  # 8px 内边距缓冲
        self.lbl_marks.setFixedWidth(marks_w)
        # 加 tooltip：窄到放不下时鼠标悬停看完整文本
        self.lbl_marks.setToolTip(longest_text)
        self.lbl_marks.setTextInteractionFlags(Qt.TextSelectableByMouse)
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

    def keyPressEvent(self, event):
        """处理方向键（1秒跳转）和其它键；空格交给 QShortcut 处理（避免和 focus 抢占）。
        之所以不用 keyPressEvent 处理 Space：focus 可能不在 pane 上；用 QShortcut 覆盖
        WidgetWithChildren 范围更稳。
        """
        # I / O 键：在当前位置直接设起点/终点（不依赖标记点，剪片最常用）
        if event.key() == Qt.Key_I and not (event.modifiers() & (Qt.ControlModifier | Qt.MetaModifier)):
            self._mark_in_at_current()
            event.accept()
            return
        if event.key() == Qt.Key_O and not (event.modifiers() & (Qt.ControlModifier | Qt.MetaModifier)):
            self._mark_out_at_current()
            event.accept()
            return
        # Ctrl+←/→ 10 秒跳转（与 ⏪ 10s / 10s ⏩ 按钮一致）—— 必须放在 Shift/裸键之前
        if event.key() in (Qt.Key_Left, Qt.Key_Right) and event.modifiers() & Qt.ControlModifier:
            self._skip(-10.0 if event.key() == Qt.Key_Left else 10.0)
            event.accept()
            return
        # Shift+←/→ 5 秒跳转
        if event.key() in (Qt.Key_Left, Qt.Key_Right) and event.modifiers() & Qt.ShiftModifier:
            self._skip(-5.0 if event.key() == Qt.Key_Left else 5.0)
            event.accept()
            return
        # ←/→ 1 秒跳转（裸键）
        if event.key() in (Qt.Key_Left, Qt.Key_Right):
            self._skip(-1.0 if event.key() == Qt.Key_Left else 1.0)
            event.accept()
            return
        # F 切全屏
        if event.key() == Qt.Key_F:
            self._toggle_fullscreen()
            event.accept()
            return
        # M 标记
        if event.key() == Qt.Key_M:
            self._add_marker_at_current()
            event.accept()
            return
        super().keyPressEvent(event)

    # ---- 公共 API ----

    def load_video(self, path: str):
        """源表选中时调用，加载视频到 player，重置标记（注意：保留用户已加的标记点，标记点
        通常是用户切视频前想保留的；这里只重置标起止/音量外的标记点不重置）。"""
        self._current_path = path
        if not path or not Path(path).exists():
            self._show_placeholder(f"文件不存在: {path}")
            return
        url = QUrl.fromLocalFile(str(Path(path).resolve()))
        self.player.setSource(url)
        self._mark_in = -1.0
        self._mark_out = -1.0
        self._update_marks_label()
        # 标记点不重置：跨视频保留。duration 变化时由 _on_duration_changed 自动 clamp。
        self._refresh_slider_markers()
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
        # 同步浮层顶栏的文件名
        if self._float_window is not None:
            self._float_window.set_source_name(Path(path).name)

    def current_path(self) -> Optional[str]:
        return self._current_path

    def video_size(self) -> tuple:
        """返回 (width, height)，未加载时为 (0, 0)。"""
        return (self._video_w, self._video_h)

    def is_floating(self) -> bool:
        return self._float_window is not None

    def is_fullscreen(self) -> bool:
        return self._fs_window is not None

    # ---- 播放控制 ----

    def _toggle_play(self):
        if self.player.playbackState() == QMediaPlayer.PlayingState:
            self.player.pause()
        else:
            self.player.play()

    def _on_speed_changed(self, idx: int):
        sp = self.cmb_speed.itemData(idx)
        if sp is None:
            return
        self.player.setPlaybackRate(float(sp))

    def _rewind(self):
        self._skip(-self.SKIP_STEP_SEC)

    def _forward(self):
        self._skip(self.SKIP_STEP_SEC)

    def _rewind_10(self):
        self._skip(-self.SKIP_STEP_LARGE_SEC)

    def _forward_10(self):
        self._skip(self.SKIP_STEP_LARGE_SEC)

    def _skip(self, delta_sec: float):
        """相对当前位置 ±delta_sec 秒，clamp 到 [0, duration]。"""
        dur_ms = self.player.duration()
        if dur_ms <= 0:
            return
        cur = self.player.position()
        new_pos = cur + int(delta_sec * 1000)
        new_pos = max(0, min(dur_ms, new_pos))
        self.player.setPosition(new_pos)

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

    # ---- 浮层独立窗口 ----

    def _toggle_floating(self):
        """切换浮层：把整个 SourcePlayerPane 拆出来作为独立窗口。"""
        if self._float_window is None:
            self._enter_floating()
        else:
            self._exit_floating()

    def _enter_floating(self):
        """把 SourcePlayerPane 从主布局 reparent 到 FloatingPlayerWindow。"""
        if self._float_window is not None:
            return
        # 找到当前 home 布局（向上遍历 parent chain 找包含 self 的 layout）
        home_layout, home_index = self._find_home_layout_and_index()
        if home_layout is None:
            self.lbl_status.setText("无法进入浮层（找不到主布局）")
            return
        # 真正取出：从 layout 移除（removeWidget 会 setParent(None)）
        home_layout.removeWidget(self)
        # 创建浮层窗口
        self._float_window = FloatingPlayerWindow()
        self._float_window.set_central_player(self)
        self._float_window.btn_prev.clicked.connect(self.prevSourceRequested)
        self._float_window.btn_next.clicked.connect(self.nextSourceRequested)
        self._float_window.btn_close.clicked.connect(self._exit_floating)
        # 拦截浮层窗口的关闭（点 × 也要走 _exit_floating）
        self._float_window.closed.connect(self._on_floating_closed)
        # 同步当前文件名
        if self._current_path:
            self._float_window.set_source_name(Path(self._current_path).name)
        # 标记 home 位置（用于回到主界面时插回）
        self._home_layout = home_layout
        self._home_index = home_index
        # 切换按钮文字
        self.btn_floating.setText("⤵")
        self.btn_floating.setToolTip("把预览放回主界面")
        # 显示
        self._float_window.show()
        # 触发全屏/浮层关闭回调
        self.fullscreenToggled.emit(False)  # 浮层不等于全屏，但保留接口语义一致
        # 浮层打开后焦点给它，方便快捷键（左右切换）
        self._float_window.activateWindow()
        self._float_window.setFocus()

    def _find_home_layout_and_index(self) -> Tuple[Optional[QVBoxLayout], int]:
        """向上遍历 parent chain，找到第一个包含 self 的 layout，返回 (layout, index)。
        用于浮层态记录"原位置"，回来时插回。
        """
        w = self.parentWidget()
        while w is not None:
            layout = w.layout()
            if layout is not None:
                for i in range(layout.count()):
                    item = layout.itemAt(i)
                    if item is not None and item.widget() is self:
                        return layout, i
            w = w.parentWidget()
        return None, -1

    def _exit_floating(self):
        """关闭浮层：把 SourcePlayerPane 放回主布局。"""
        if self._float_window is None:
            return
        # 断开信号（防止 _on_floating_closed 在我们主动 close 时被二次调用）
        try:
            self._float_window.closed.disconnect(self._on_floating_closed)
        except Exception:
            pass
        # 取出 player
        player = self._float_window.take_central_player()
        if player is None:
            player = self
        # 放回主布局（在 _home_index 位置）
        home_layout = getattr(self, "_home_layout", None)
        home_index = getattr(self, "_home_index", 0)
        if home_layout is not None:
            # insertWidget 会保留 player 的 parent（这里已经是 _float_window，需要切回）
            player.setParent(None)
            home_layout.insertWidget(home_index, player, 1)
        # 关闭浮层
        self._float_window.close()
        self._float_window.deleteLater()
        self._float_window = None
        # 恢复按钮文字
        self.btn_floating.setText("🪟")
        self.btn_floating.setToolTip("把整个预览作为浮层独立出来（可切换上一个/下一个视频）")
        # 通知主界面（如果有需要刷新布局）
        self.floatingClosed.emit()

    def _on_floating_closed(self):
        """用户点了浮层窗口的 × —— 走正常退出流程。"""
        self._exit_floating()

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
            # clamp 标记点到新 duration
            self._markers = [m for m in self._markers if 0 <= m <= total]
            self._refresh_slider_markers()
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

    # ---- 标记点 ----

    def _on_space_pressed(self):
        """空格键：添加标记点（不抢播放/暂停，播放/暂停由 ▶ 按钮控制）。"""
        self._add_marker_at_current()

    def _add_marker_at_current(self):
        if self.player.duration() <= 0:
            self.lbl_status.setText("请先等待视频加载完")
            return
        t = self.player.position() / 1000.0
        # 避免重复（容差 50ms）
        if any(abs(m - t) < 0.05 for m in self._markers):
            self.lbl_status.setText(f"标记点过近（{t:.2f}s），已忽略")
            return
        self._markers.append(t)
        self._markers.sort()
        self._refresh_slider_markers()
        self.lbl_status.setText(f"已标记 @ {t:.2f}s（共 {len(self._markers)} 个）")

    def _clear_markers(self):
        if not self._markers:
            return
        n = len(self._markers)
        self._markers.clear()
        self._refresh_slider_markers()
        self.lbl_status.setText(f"已清空 {n} 个标记")

    def _refresh_slider_markers(self):
        self.slider.set_markers(self._markers)
        self.lbl_marker_count.setText(f"标记: {len(self._markers)}")

    def _on_marker_activated(self, m_ms: int):
        """点击标记：跳转到该时间点。"""
        self.player.setPosition(m_ms)

    def _on_marker_assigned(self, m_ms: int, role: str):
        """修饰键点击标记：直接把该标记设到 in/out。
        role: "in" or "out"
        """
        t = m_ms / 1000.0
        if role == "in":
            self._marker_menu_target_ms = m_ms  # 复用 set_marker_as_in 内部状态
            self._set_marker_as_in()
        elif role == "out":
            self._marker_menu_target_ms = m_ms
            self._set_marker_as_out()

    def _on_marker_selection_changed(self, has_selection: bool):
        """slider 选中状态变化：切换工具栏按钮 enable 状态。"""
        self.btn_sel_to_in.setEnabled(has_selection)
        self.btn_sel_to_out.setEnabled(has_selection)
        if has_selection:
            t = self.slider.selected_ms() / 1000.0
            self.lbl_status.setText(f"已选中标记 @ {t:.2f}s（按工具栏按钮或 Shift/Alt+点 设起止）")

    def _on_sel_to_in_clicked(self):
        """工具栏按钮：把当前选中的标记设为起点。"""
        m = self.slider.selected_ms()
        if m is None:
            return
        self._marker_menu_target_ms = m
        self._set_marker_as_in()

    def _on_sel_to_out_clicked(self):
        """工具栏按钮：把当前选中的标记设为终点。"""
        m = self.slider.selected_ms()
        if m is None:
            return
        self._marker_menu_target_ms = m
        self._set_marker_as_out()

    def _on_marker_context(self, m_ms: int, global_pos: QPoint):
        """右键标记：弹出菜单（设为起点/设为终点/删除）。"""
        self._marker_menu_target_ms = m_ms
        if self._marker_menu is None:
            self._marker_menu = QMenu(self)
            self._marker_menu.addAction("⏮ 设为起点", lambda: self._set_marker_as_in())
            self._marker_menu.addAction("⏭ 设为终点", lambda: self._set_marker_as_out())
            self._marker_menu.addSeparator()
            self._marker_menu.addAction("🗑 删除此标记", lambda: self._delete_marker())
            self._marker_menu.addAction("清空所有标记", lambda: self._clear_markers())
        # 更新"删除此标记"项的 tooltip
        for act in self._marker_menu.actions():
            if act.text() == "⏮ 设为起点":
                act.setText(f"⏮ 设为起点  ({m_ms/1000:.2f}s)")
            elif act.text().startswith("⏭ 设为终点"):
                act.setText(f"⏭ 设为终点  ({m_ms/1000:.2f}s)")
            elif act.text().startswith("🗑 删除此标记"):
                act.setText(f"🗑 删除此标记  ({m_ms/1000:.2f}s)")
        self._marker_menu.popup(global_pos)

    def _set_marker_as_in(self):
        t = self._marker_menu_target_ms / 1000.0
        self._mark_in = t
        if self._mark_out > 0 and self._mark_out <= self._mark_in:
            self._mark_out = -1.0
        self._update_marks_label()
        self.btn_add.setEnabled(self._can_add())
        self.lbl_status.setText(f"标记 {t:.2f}s → 起点")

    def _set_marker_as_out(self):
        t = self._marker_menu_target_ms / 1000.0
        if self._mark_in >= 0 and t <= self._mark_in:
            self.lbl_status.setText(f"终点 ({t:.2f}s) 必须 > 起点 ({self._mark_in:.2f}s)")
            return
        self._mark_out = t
        self._update_marks_label()
        self.btn_add.setEnabled(self._can_add())
        self.lbl_status.setText(f"标记 {t:.2f}s → 终点")

    def _delete_marker(self):
        t = self._marker_menu_target_ms / 1000.0
        self._markers = [m for m in self._markers if abs(m - t) > 0.001]
        self._refresh_slider_markers()
        self.lbl_status.setText(f"已删除标记 {t:.2f}s")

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
