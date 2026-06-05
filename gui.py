"""
PySide6 GUI

Phase 1 版本：列表 + 参数 + 生成 + 进度
Phase 2 待加：时间轴拖拽 + 帧级选择 + 预览
"""
from __future__ import annotations

import sys
import threading
from collections import Counter
from pathlib import Path
from typing import List, Optional

from PySide6.QtCore import Qt, QObject, Signal, QSize
from PySide6.QtGui import QAction, QIcon
from PySide6.QtWidgets import (
    QAbstractItemView,
    QApplication,
    QCheckBox,
    QComboBox,
    QDoubleSpinBox,
    QFileDialog,
    QFormLayout,
    QFrame,
    QGroupBox,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QMainWindow,
    QMessageBox,
    QProgressBar,
    QPushButton,
    QSpinBox,
    QSplitter,
    QStatusBar,
    QTableWidget,
    QTableWidgetItem,
    QTextEdit,
    QToolBar,
    QVBoxLayout,
    QWidget,
)

# 调整 sys.path
sys.path.insert(0, str(Path(__file__).parent))

from pipeline import (
    BGM,
    Clip,
    OutputConfig,
    Project,
    SourceVideo,
    TRANSITION_TYPES,
    Transition,
    probe_duration,
    probe_video_info,
    render,
)
from project import load_project, save_project


# ---------------- 后台渲染 worker（避免阻塞 UI） ----------------

class RenderWorker(QObject):
    """QObject 包装一个线程，发送 progress/finished/error 信号"""
    progress = Signal(float, str)
    finished = Signal(str)         # output path
    failed = Signal(str)           # error message

    def __init__(self, project: Project):
        super().__init__()
        self.project = project
        self._thread: Optional[threading.Thread] = None

    def start(self):
        def run():
            try:
                def cb(pct, msg):
                    self.progress.emit(pct, msg)
                out = render(self.project, progress=cb)
                self.finished.emit(out)
            except Exception as e:
                self.failed.emit(str(e))
        self._thread = threading.Thread(target=run, daemon=True)
        self._thread.start()


# ---------------- 拖拽重排的 QTableWidget 子类 ----------------

class DragDropTable(QTableWidget):
    """片段表：手动 mouse-event 拖拽重排。

    不依赖 Qt 自带的 InternalMove（macOS 上有 item 数据丢失的坑），
    改用 mousePressEvent / mouseMoveEvent / mouseReleaseEvent 自己实现：
    拖动时显示一条水平指示线，松手时把源行的 (text, UserRole data) 存为
    纯 Python 然后用 setItem 写回——完全可控，跨平台一致。
    """
    rowsReordered = Signal()

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        # 拖拽状态
        self._press_pos = None           # type: Optional[QPoint]
        self._press_row = -1
        self._dragging = False
        # 拖拽指示线（覆盖在 viewport 上）
        self._indicator = QFrame(self.viewport())
        self._indicator.setFrameShape(QFrame.NoFrame)
        self._indicator.setStyleSheet("background-color: #1e88e5;")
        self._indicator.setFixedHeight(2)
        self._indicator.hide()
        # 禁用 Qt 自带 drag-drop（自己接管 mouse event）
        self.setDragEnabled(False)
        self.setAcceptDrops(False)
        self.setDragDropMode(QAbstractItemView.NoDragDrop)

    # ---- 鼠标事件：自己实现 drag ----

    def mousePressEvent(self, event):
        if event.button() == Qt.LeftButton:
            idx = self.indexAt(event.pos())
            if idx.isValid():
                self._press_pos = event.pos()
                self._press_row = idx.row()
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event):
        # 只在左键按住时检测
        if (self._press_pos is not None
                and (event.buttons() & Qt.LeftButton)
                and not self._dragging):
            # 超过 5px 算进入 drag
            if (event.pos() - self._press_pos).manhattanLength() > 5:
                self._dragging = True
                self.viewport().setCursor(Qt.SizeVerCursor)
        if self._dragging:
            # 更新指示线 Y 位置
            self._update_indicator_y(event.pos().y())
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event):
        if self._dragging and self._press_row >= 0 and event.button() == Qt.LeftButton:
            target = self._row_at_y(event.pos().y())
            self._perform_move(self._press_row, target)
        # 清理状态
        self._dragging = False
        self._press_pos = None
        self._press_row = -1
        self._indicator.hide()
        self.viewport().setCursor(Qt.ArrowCursor)
        super().mouseReleaseEvent(event)

    # ---- 拖拽实现细节 ----

    def _update_indicator_y(self, y):
        # 限制指示线在 viewport 范围内
        h = self.viewport().height()
        y = max(0, min(h - 1, y))
        self._indicator.setGeometry(0, y - 1, self.viewport().width(), 2)
        self._indicator.show()
        self._indicator.raise_()

    def _row_at_y(self, y):
        """根据 Y 坐标返回目标插入行索引。落在某行中心上方 → 该行；下方 → 下一行。"""
        n = self.rowCount()
        if n == 0:
            return 0
        for r in range(n):
            rect = self.visualItemRect(self.item(r, 0))
            if rect.isValid() and y < rect.center().y():
                return r
        return n  # 末尾

    def _perform_move(self, source: int, target: int):
        """手动搬行：先存 (text, UserRole data) 纯数据，删行，插入新行，setItem 写回。"""
        if source < 0 or source >= self.rowCount():
            return
        n_cols = self.columnCount()
        # 1) 先把源行所有 cell 的 (text, UserRole data) 存为纯 Python
        saved: list = []
        for c in range(n_cols):
            item = self.item(source, c)
            if item is None:
                saved.append(('', None))
            else:
                saved.append((item.text(), item.data(Qt.UserRole)))
        # 2) no-op：拖到原位或紧邻下一位
        if target == source or target == source + 1:
            return
        # 3) 解除源行 cell widget 父对象
        for c in range(n_cols):
            w = self.cellWidget(source, c)
            if w is not None:
                w.setParent(None)
                w.deleteLater()
        # 4) 删源行
        self.removeRow(source)
        # 5) 目标行 > 源行 → 索引上移补偿
        if target > source:
            target -= 1
        # 6) 插入新行
        self.insertRow(target)
        for c, (text, data) in enumerate(saved):
            new_item = QTableWidgetItem(text)
            if data is not None:
                new_item.setData(Qt.UserRole, data)
            if c == 0:
                new_item.setFlags(new_item.flags() & ~Qt.ItemIsEditable)
            self.setItem(target, c, new_item)
        self.setCurrentCell(target, 0)
        # 7) 通知父窗口：重绑所有删除按钮 + 同步 project
        self.rowsReordered.emit()


# ---------------- 主窗口 ----------------

class MainWindow(QMainWindow):
    def __init__(self):
        super().__init__()
        self.setWindowTitle("视频切片拼接 - video-combine")
        self.resize(1200, 760)
        self.project = Project()
        self._render_worker: Optional[RenderWorker] = None
        # 源视频 ffprobe 缓存：path -> probe_video_info 返回的 dict
        self._info_cache: dict = {}

        self._build_ui()
        self._build_menu()
        self._connect_signals()

    # ---------- UI 构造 ----------

    def _build_menu(self):
        m = self.menuBar()
        file_menu = m.addMenu("文件")

        a_add = QAction("添加视频...", self)
        a_add.setShortcut("Ctrl+O")
        a_add.triggered.connect(self.on_add_videos)
        file_menu.addAction(a_add)

        a_save = QAction("保存工程...", self)
        a_save.setShortcut("Ctrl+S")
        a_save.triggered.connect(self.on_save_project)
        file_menu.addAction(a_save)

        a_load = QAction("加载工程...", self)
        a_load.setShortcut("Ctrl+L")
        a_load.triggered.connect(self.on_load_project)
        file_menu.addAction(a_load)

        file_menu.addSeparator()

        a_quit = QAction("退出", self)
        a_quit.setShortcut("Ctrl+Q")
        a_quit.triggered.connect(self.close)
        file_menu.addAction(a_quit)

        run_menu = m.addMenu("生成")
        a_render = QAction("开始渲染", self)
        a_render.setShortcut("Ctrl+R")
        a_render.triggered.connect(self.on_render)
        run_menu.addAction(a_render)

    def _build_ui(self):
        # 中央 splitter —— 三栏：源视频 / 拼接片段 / 参数（栏间分隔可拖）
        splitter = QSplitter(Qt.Horizontal)
        splitter.setChildrenCollapsible(False)   # 不允许把任何一栏拖到完全收起
        splitter.setHandleWidth(6)              # 分隔条明显一点，方便拖
        splitter.addWidget(self._build_sources_pane())
        splitter.addWidget(self._build_clips_pane())
        splitter.addWidget(self._build_params_pane())
        splitter.setStretchFactor(0, 1)   # 源
        splitter.setStretchFactor(1, 3)   # 片段
        splitter.setStretchFactor(2, 2)   # 参数
        splitter.setSizes([220, 600, 320])
        self.setCentralWidget(splitter)

        # === 底部：进度 + 日志 ===
        bottom = QWidget()
        bot_lay = QVBoxLayout(bottom)
        bot_lay.setContentsMargins(8, 4, 8, 8)
        self.progress = QProgressBar()
        self.progress.setRange(0, 100)
        self.progress.setValue(0)
        bot_lay.addWidget(self.progress)
        self.txt_log = QTextEdit()
        self.txt_log.setReadOnly(True)
        self.txt_log.setMaximumHeight(180)
        self.txt_log.setStyleSheet("font-family: Menlo, monospace; font-size: 11px;")
        bot_lay.addWidget(self.txt_log, 1)
        h_bottom = QHBoxLayout()
        self.btn_render = QPushButton("开始渲染")
        self.btn_render.setStyleSheet("font-weight: bold; padding: 6px 18px;")
        self.btn_render.clicked.connect(self.on_render)
        h_bottom.addStretch()
        h_bottom.addWidget(self.btn_render)
        bot_lay.addLayout(h_bottom)

        # 用 dock 放底部（可隐藏）
        from PySide6.QtWidgets import QDockWidget
        dock = QDockWidget("进度与日志", self)
        dock.setWidget(bottom)
        dock.setFeatures(QDockWidget.DockWidgetMovable | QDockWidget.DockWidgetFloatable)
        self.addDockWidget(Qt.BottomDockWidgetArea, dock)
        self.dock_bottom = dock

        self.status = QStatusBar()
        self.setStatusBar(self.status)
        self.status.showMessage("就绪")

    # ---------- 各栏构造 ----------

    def _build_sources_pane(self) -> QWidget:
        """左栏：源视频列表（不可拖拽；选中后"添加片段"启用）"""
        pane = QWidget()
        lay = QVBoxLayout(pane)
        lay.setContentsMargins(8, 8, 4, 8)
        lay.addWidget(QLabel("源视频素材"))

        self.src_table = QTableWidget(0, 3)
        self.src_table.setHorizontalHeaderLabels(["文件", "段数", "操作"])
        self.src_table.horizontalHeader().setSectionResizeMode(0, QHeaderView.Interactive)
        self.src_table.horizontalHeader().setSectionResizeMode(1, QHeaderView.ResizeToContents)
        self.src_table.horizontalHeader().setSectionResizeMode(2, QHeaderView.ResizeToContents)
        self.src_table.setColumnWidth(0, 160)   # 初始宽度（可拖列边改）
        self.src_table.verticalHeader().setDefaultSectionSize(32)
        self.src_table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.src_table.setSelectionMode(QAbstractItemView.SingleSelection)
        self.src_table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        lay.addWidget(self.src_table, 1)

        # 详情区（选中源后用 ffprobe 抓信息）
        gb_info = QGroupBox("选中源视频信息")
        f_info = QFormLayout(gb_info)
        f_info.setLabelAlignment(Qt.AlignRight)
        self.lbl_info_name = QLabel("—")
        self.lbl_info_res = QLabel("—")
        self.lbl_info_fps = QLabel("—")
        self.lbl_info_dur = QLabel("—")
        self.lbl_info_codec = QLabel("—")
        for lbl in (self.lbl_info_name, self.lbl_info_res, self.lbl_info_fps,
                    self.lbl_info_dur, self.lbl_info_codec):
            lbl.setTextInteractionFlags(Qt.TextSelectableByMouse)
        f_info.addRow("文件名:", self.lbl_info_name)
        f_info.addRow("分辨率:", self.lbl_info_res)
        f_info.addRow("帧率:", self.lbl_info_fps)
        f_info.addRow("时长:", self.lbl_info_dur)
        f_info.addRow("编码:", self.lbl_info_codec)
        lay.addWidget(gb_info)

        src_btns = QHBoxLayout()
        b_add_src = QPushButton("添加视频")
        b_add_src.clicked.connect(self.on_add_videos)
        self.b_add_seg = QPushButton("添加片段")
        self.b_add_seg.setToolTip("为选中的源视频添加一个片段（智能接续 start）")
        self.b_add_seg.setEnabled(False)
        self.b_add_seg.clicked.connect(self.on_add_segment)
        src_btns.addWidget(b_add_src)
        src_btns.addWidget(self.b_add_seg)
        src_btns.addStretch()
        lay.addLayout(src_btns)
        return pane

    def _build_clips_pane(self) -> QWidget:
        """中栏：拼接片段列表（可拖拽重排）"""
        pane = QWidget()
        lay = QVBoxLayout(pane)
        lay.setContentsMargins(4, 8, 4, 8)
        lay.addWidget(QLabel("拼接片段（顺序=拼接顺序，可拖拽行重排）"))

        self.table = DragDropTable(0, 5)
        self.table.setHorizontalHeaderLabels(["文件", "起点(秒)", "结束(秒)", "倍速", "操作"])
        self.table.horizontalHeader().setSectionResizeMode(0, QHeaderView.Interactive)
        self.table.horizontalHeader().setSectionResizeMode(1, QHeaderView.ResizeToContents)
        self.table.horizontalHeader().setSectionResizeMode(2, QHeaderView.ResizeToContents)
        self.table.horizontalHeader().setSectionResizeMode(3, QHeaderView.ResizeToContents)
        self.table.horizontalHeader().setSectionResizeMode(4, QHeaderView.ResizeToContents)
        self.table.setColumnWidth(0, 140)   # 初始宽度（可拖列边改，长文件名不会把列撑爆）
        self.table.verticalHeader().setDefaultSectionSize(32)
        # 选中行为（DragDropTable 内部用 mousePressEvent 实现拖拽，所以 click 不会进入拖拽）
        self.table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.table.setSelectionMode(QAbstractItemView.SingleSelection)
        # 编辑：双击 或 F2/Enter 才进编辑
        self.table.setEditTriggers(
            QAbstractItemView.DoubleClicked | QAbstractItemView.EditKeyPressed
        )
        lay.addWidget(self.table, 1)

        clip_btns = QHBoxLayout()
        b_del = QPushButton("删除选中")
        b_del.clicked.connect(self.on_delete_selected)
        b_up = QPushButton("上移")
        b_up.clicked.connect(self.on_move_up)
        b_down = QPushButton("下移")
        b_down.clicked.connect(self.on_move_down)
        clip_btns.addWidget(b_del)
        clip_btns.addWidget(b_up)
        clip_btns.addWidget(b_down)
        clip_btns.addStretch()
        lay.addLayout(clip_btns)
        return pane

    def _build_params_pane(self) -> QWidget:
        """右栏：参数面板（转场 / BGM / 输出）"""
        right = QWidget()
        right_lay = QVBoxLayout(right)
        right_lay.setContentsMargins(4, 8, 8, 8)

        # --- 转场 ---
        gb_tr = QGroupBox("转场（应用于所有相邻视频对）")
        f_tr = QFormLayout(gb_tr)
        self.cmb_transition = QComboBox()
        self.cmb_transition.addItems(TRANSITION_TYPES)
        self.cmb_transition.setCurrentText("fade")
        f_tr.addRow("类型:", self.cmb_transition)
        self.spn_trans_dur = QDoubleSpinBox()
        self.spn_trans_dur.setRange(0.0, 10.0)
        self.spn_trans_dur.setSingleStep(0.1)
        self.spn_trans_dur.setValue(0.5)
        f_tr.addRow("时长(秒):", self.spn_trans_dur)
        right_lay.addWidget(gb_tr)

        # --- BGM ---
        gb_bgm = QGroupBox("背景音乐")
        f_bgm = QFormLayout(gb_bgm)
        self.chk_bgm = QCheckBox("启用 BGM（不勾选则用视频原声）")
        self.chk_bgm.setChecked(False)
        f_bgm.addRow(self.chk_bgm)
        h_bgm_path = QHBoxLayout()
        self.edt_bgm_path = QLineEdit()
        b_bgm = QPushButton("选择...")
        b_bgm.clicked.connect(self.on_choose_bgm)
        h_bgm_path.addWidget(self.edt_bgm_path, 1)
        h_bgm_path.addWidget(b_bgm)
        f_bgm.addRow("BGM 文件:", h_bgm_path)
        self.spn_bgm_vol = QDoubleSpinBox()
        self.spn_bgm_vol.setRange(0.0, 2.0)
        self.spn_bgm_vol.setSingleStep(0.05)
        self.spn_bgm_vol.setValue(0.5)
        f_bgm.addRow("音量:", self.spn_bgm_vol)
        self.spn_bgm_fi = QDoubleSpinBox()
        self.spn_bgm_fi.setRange(0.0, 30.0)
        self.spn_bgm_fi.setSingleStep(0.5)
        self.spn_bgm_fi.setValue(1.0)
        f_bgm.addRow("淡入(秒):", self.spn_bgm_fi)
        self.spn_bgm_fo = QDoubleSpinBox()
        self.spn_bgm_fo.setRange(0.0, 30.0)
        self.spn_bgm_fo.setSingleStep(0.5)
        self.spn_bgm_fo.setValue(1.0)
        f_bgm.addRow("淡出(秒):", self.spn_bgm_fo)
        right_lay.addWidget(gb_bgm)

        # --- 输出 ---
        gb_out = QGroupBox("输出")
        f_out = QFormLayout(gb_out)
        h_out = QHBoxLayout()
        self.edt_out_path = QLineEdit("output.mp4")
        b_out = QPushButton("选择...")
        b_out.clicked.connect(self.on_choose_output)
        h_out.addWidget(self.edt_out_path, 1)
        h_out.addWidget(b_out)
        f_out.addRow("输出文件:", h_out)
        self.cmb_res = QComboBox()
        self.cmb_res.addItems(["1920x1080", "1280x720", "3840x2160", "854x480", "自定义"])
        self.cmb_res.setCurrentText("1280x720")
        self.cmb_res.currentTextChanged.connect(self._on_res_changed)
        f_out.addRow("分辨率:", self.cmb_res)
        self.edt_res_cust = QLineEdit()
        self.edt_res_cust.setPlaceholderText("宽x高，例如 1600x900")
        self.edt_res_cust.setVisible(False)
        f_out.addRow("自定义:", self.edt_res_cust)
        self.spn_fps = QSpinBox()
        self.spn_fps.setRange(10, 120)
        self.spn_fps.setValue(30)
        f_out.addRow("帧率:", self.spn_fps)
        self.edt_bitrate = QLineEdit("8M")
        f_out.addRow("视频码率:", self.edt_bitrate)
        right_lay.addWidget(gb_out)

        right_lay.addStretch()
        return right

    def _connect_signals(self):
        # === 源视频表信号 ===
        # 选中行变化 → 更新"添加片段"按钮可用性 + 详情区
        self.src_table.itemSelectionChanged.connect(self._update_add_segment_enabled)
        self.src_table.itemSelectionChanged.connect(self._show_source_info_for_current)
        # 行增/删 → 也更新按钮可用性
        self.src_table.model().rowsInserted.connect(lambda *_: self._update_add_segment_enabled())
        self.src_table.model().rowsRemoved.connect(lambda *_: self._update_add_segment_enabled())
        # 行增/删 → 清掉详情区
        self.src_table.model().rowsRemoved.connect(lambda *_: self._show_source_info_for_current())

        # === 片段表信号 ===
        # 任何修改后能反映回 project
        self.table.itemChanged.connect(self._on_table_item_changed)
        # 片段增/删 → 刷新源表"段数"列 + 重绑删除按钮
        self.table.model().rowsInserted.connect(lambda *_: self._update_src_counts())
        self.table.model().rowsRemoved.connect(lambda *_: self._update_src_counts())
        # 拖拽（Qt 原生 InternalMove）→ 也会触发 rowsInserted/rowsRemoved，
        # 所以同一对 handler 把删除按钮重新绑到新位置 + 同步 project
        self.table.model().rowsInserted.connect(self._on_rows_reordered)
        self.table.model().rowsRemoved.connect(self._on_rows_reordered)
        # 兼容老信号（保留以防有旧代码引用）
        self.table.rowsReordered.connect(self._on_rows_reordered)
        # 初始化一次（启动时禁用 + 清空详情）
        self._update_add_segment_enabled()
        self._clear_source_info()

    # ---------- 源视频操作 ----------

    def on_add_videos(self):
        """添加视频：写文件对话框选文件 → 写入 sources（去重）"""
        files, _ = QFileDialog.getOpenFileNames(
            self, "选择视频文件", "",
            "视频文件 (*.mp4 *.mov *.mkv *.avi *.m4v);;所有文件 (*.*)"
        )
        for f in files:
            self._add_source(f)

    def _add_source(self, path: str) -> bool:
        """添加一个源视频（去重）。返回 True 表示新增了，False 表示已存在。"""
        if any(s.path == path for s in self.project.sources):
            return False
        self.project.sources.append(SourceVideo(path=path))
        self._append_src_row(path)
        self._log(f"添加源视频: {Path(path).name}")
        return True

    def _append_src_row(self, path: str):
        """往 src_table 末尾加一行（不触发同步）"""
        self.src_table.blockSignals(True)
        try:
            row = self.src_table.rowCount()
            self.src_table.insertRow(row)

            # 文件名（basename，path 存到 UserRole）
            item_path = QTableWidgetItem(Path(path).name)
            item_path.setToolTip(path)
            item_path.setData(Qt.UserRole, path)
            item_path.setFlags(item_path.flags() & ~Qt.ItemIsEditable)
            self.src_table.setItem(row, 0, item_path)

            # 段数（占位，下一步 _update_src_counts 统一刷新）
            item_count = QTableWidgetItem("0 段")
            item_count.setTextAlignment(Qt.AlignCenter)
            item_count.setFlags(item_count.flags() & ~Qt.ItemIsEditable)
            self.src_table.setItem(row, 1, item_count)

            # 删除按钮
            btn = QPushButton("删除")
            btn.clicked.connect(lambda _, r=row: self._remove_source_row(r))
            self.src_table.setCellWidget(row, 2, btn)

            self.src_table.setCurrentCell(row, 0)
        finally:
            self.src_table.blockSignals(False)
        self._update_src_counts()
        self._update_add_segment_enabled()
        # blockSignals 期间 setCurrentCell 不会触发 itemSelectionChanged，
        # 所以主动刷一次详情区（新加的视频自动显示信息）
        self._show_source_info_for_current()

    def _remove_source_row(self, row: int):
        """删除一个源视频（同时删除其所有片段，弹 confirm）"""
        if not (0 <= row < self.src_table.rowCount()):
            return
        path_item = self.src_table.item(row, 0)
        if path_item is None:
            return
        path = path_item.data(Qt.UserRole) or path_item.text()

        # 计算该 source 有几个 clip
        n_clips = sum(1 for c in self.project.clips if c.path == path)
        if n_clips > 0:
            ret = QMessageBox.question(
                self, "删除源视频",
                f"确定删除 {Path(path).name} 吗？\n"
                f"将同时删除该视频的 {n_clips} 个片段。",
                QMessageBox.Yes | QMessageBox.No, QMessageBox.No,
            )
            if ret != QMessageBox.Yes:
                return
        else:
            ret = QMessageBox.question(
                self, "删除源视频",
                f"确定删除 {Path(path).name} 吗？",
                QMessageBox.Yes | QMessageBox.No, QMessageBox.No,
            )
            if ret != QMessageBox.Yes:
                return

        # 从 project 删
        self.project.sources = [s for s in self.project.sources if s.path != path]
        self.project.clips = [c for c in self.project.clips if c.path != path]
        # 清缓存
        self._info_cache.pop(path, None)
        # 重建两表（简单起见，删除整行后刷新 clip 表）
        self.src_table.blockSignals(True)
        try:
            self.src_table.removeRow(row)
        finally:
            self.src_table.blockSignals(False)
        self._rebuild_clip_table()
        self._update_src_counts()
        self._update_add_segment_enabled()
        self._log(f"删除源视频: {Path(path).name}（连带 {n_clips} 个片段）")

    def _update_src_counts(self):
        """根据当前 project.clips，刷新 src_table 的"段数"列"""
        counts = Counter(c.path for c in self.project.clips)
        for r in range(self.src_table.rowCount()):
            path_item = self.src_table.item(r, 0)
            if path_item is None:
                continue
            path = path_item.data(Qt.UserRole) or path_item.text()
            n = counts.get(path, 0)
            count_item = self.src_table.item(r, 1)
            if count_item is not None:
                count_item.setText(f"{n} 段")

    def _update_add_segment_enabled(self):
        """源表有选中行时启用"添加片段"按钮"""
        self.b_add_seg.setEnabled(self.src_table.currentRow() >= 0)

    # ---------- 源视频详情（ffprobe） ----------

    def _show_source_info_for_current(self):
        """源表选中行变化时调用：探测选中文件 + 填详情区"""
        r = self.src_table.currentRow()
        if r < 0:
            self._clear_source_info()
            return
        path_item = self.src_table.item(r, 0)
        if path_item is None:
            self._clear_source_info()
            return
        path = path_item.data(Qt.UserRole) or path_item.text()
        self._show_source_info(path)

    def _show_source_info(self, path: str):
        """探测并显示指定 path 的元信息。带缓存避免重复 ffprobe。"""
        # 文件名（不论探测成功失败都显示）
        self.lbl_info_name.setText(Path(path).name)
        # 探测（带缓存）
        if path not in self._info_cache:
            self._info_cache[path] = probe_video_info(path)
        info = self._info_cache[path]

        if info.get("error"):
            self.lbl_info_res.setText("—")
            self.lbl_info_fps.setText("—")
            self.lbl_info_dur.setText("—")
            self.lbl_info_codec.setText("—")
            err = info["error"]
            self.lbl_info_codec.setText(f"探测失败: {err[:40]}" if err else "探测失败")
            # 用 fps 行展示错误以避免信息丢失
            self.lbl_info_fps.setText(f"⚠ {err[:50]}")
            return
        if not info.get("has_video"):
            self.lbl_info_res.setText("—（无视频流）")
            self.lbl_info_fps.setText("—")
            self.lbl_info_codec.setText("—")
        else:
            self.lbl_info_res.setText(f"{info['width']} × {info['height']}")
            fps = info['fps']
            self.lbl_info_fps.setText(f"{fps:.2f} fps" if fps > 0 else "—")
            self.lbl_info_codec.setText(info['codec'] or "—")
        dur = info.get("duration", 0.0)
        self.lbl_info_dur.setText(f"{dur:.2f} 秒" if dur > 0 else "—")

    def _clear_source_info(self):
        for lbl in (self.lbl_info_name, self.lbl_info_res, self.lbl_info_fps,
                    self.lbl_info_dur, self.lbl_info_codec):
            lbl.setText("—")

    # ---------- 拼接片段操作 ----------

    def on_add_segment(self):
        """为当前选中的源视频追加一个片段（按现有顺序智能接续 start）"""
        r = self.src_table.currentRow()
        if r < 0:
            return
        path_item = self.src_table.item(r, 0)
        if path_item is None:
            return
        path = path_item.data(Qt.UserRole) or path_item.text()

        # 智能接续：start = 该 source 在 clips 中按当前顺序最后一段的 end
        # （end=0 即整段，取不到接续点，置 0）
        last_end = 0.0
        for c in self.project.clips:
            if c.path == path:
                if c.end > 0:
                    last_end = c.end
                # else 保留 0.0（无法接续）
        new_start = last_end
        new_end = 0.0
        new_speed = 1.0

        self._append_clip_row(path, new_start, new_end, new_speed)
        self._update_src_counts()
        self._log(f"添加片段: {Path(path).name} (从 {new_start}s 开始)")

    def _append_clip_row(self, path: str, start: float = 0.0, end: float = 0.0, speed: float = 1.0):
        row = self.table.rowCount()
        self.table.insertRow(row)
        self._set_row_content(row, path, start, end, speed)

        # 同步到 project
        self._sync_project_from_table()
        self._log(f"添加: {Path(path).name}")

    def _rebuild_clip_table(self):
        """按 project.clips 顺序完全重建 clip 表（在删源/加载工程时用）"""
        self.table.blockSignals(True)
        try:
            self.table.setRowCount(0)
            for c in self.project.clips:
                self.table.insertRow(self.table.rowCount())
                self._set_row_content(self.table.rowCount() - 1, c.path, c.start, c.end, c.speed)
        finally:
            self.table.blockSignals(False)
        self._sync_project_from_table()

    def _set_row_content(self, row: int, path: str, start: float, end: float, speed: float):
        """把一个 clip 的内容（4 个 cell item + 删除按钮）写到指定行。"""
        # 文件名（只显示 basename，path 存到 user data）
        item_path = QTableWidgetItem(Path(path).name)
        item_path.setToolTip(path)
        item_path.setData(Qt.UserRole, path)
        item_path.setFlags(item_path.flags() & ~Qt.ItemIsEditable)
        self.table.setItem(row, 0, item_path)

        # 起点
        self.table.setItem(row, 1, QTableWidgetItem(f"{start:.2f}"))

        # 结束
        self.table.setItem(row, 2, QTableWidgetItem(f"{end:.2f}"))

        # 倍速
        self.table.setItem(row, 3, QTableWidgetItem(f"{speed:.2f}"))

        # 删除按钮（r 用默认参数捕获，避免循环闭包）
        btn = QPushButton("删除")
        btn.clicked.connect(lambda _, r=row: self._delete_row(r))
        self.table.setCellWidget(row, 4, btn)

    def _delete_row(self, row: int):
        if 0 <= row < self.table.rowCount():
            self.table.removeRow(row)
            self._sync_project_from_table()

    def on_delete_selected(self):
        rows = sorted({i.row() for i in self.table.selectedIndexes()}, reverse=True)
        for r in rows:
            self.table.removeRow(r)
        self._sync_project_from_table()

    def on_move_up(self):
        r = self.table.currentRow()
        if r <= 0:
            return
        self._swap_rows(r, r - 1)
        self.table.setCurrentCell(r - 1, 0)
        self._sync_project_from_table()

    def on_move_down(self):
        r = self.table.currentRow()
        if r < 0 or r >= self.table.rowCount() - 1:
            return
        self._swap_rows(r, r + 1)
        self.table.setCurrentCell(r + 1, 0)
        self._sync_project_from_table()

    def _swap_rows(self, a: int, b: int):
        # 简单做法：拿出两行的所有 cell（包括 widget），重设
        # 这里为简化：仅交换数据
        for col in range(self.table.columnCount()):
            item_a = self.table.takeItem(a, col)
            item_b = self.table.takeItem(b, col)
            self.table.setItem(a, col, item_b)
            self.table.setItem(b, col, item_a)
        # cell widget 单独处理（删除按钮）
        wa = self.table.cellWidget(a, 4)
        wb = self.table.cellWidget(b, 4)
        self.table.removeCellWidget(a, 4)
        self.table.removeCellWidget(b, 4)
        if wb:
            self.table.setCellWidget(a, 4, wb)
        if wa:
            self.table.setCellWidget(b, 4, wa)

    def _on_rows_reordered(self):
        """拖拽完成后：清掉所有旧删除按钮，按当前行号重新绑一遍 + 同步 project。
        DragDropTable 已经搬好了 cell item（path/start/end/speed），这里只管按钮。
        """
        for r in range(self.table.rowCount()):
            old = self.table.cellWidget(r, 4)
            if old is not None:
                self.table.removeCellWidget(r, 4)
                old.setParent(None)
                old.deleteLater()
            btn = QPushButton("删除")
            btn.clicked.connect(lambda _, r=r: self._delete_row(r))
            self.table.setCellWidget(r, 4, btn)
        self._sync_project_from_table()

    def _on_table_item_changed(self, item: QTableWidgetItem):
        # 任意单元格改动都同步 project（简化处理，不做精细判断）
        self._sync_project_from_table()

    def _sync_project_from_table(self):
        clips: List[Clip] = []
        for r in range(self.table.rowCount()):
            path_item = self.table.item(r, 0)
            if not path_item:
                continue
            path = path_item.data(Qt.UserRole) or path_item.text()
            try:
                start = float(self.table.item(r, 1).text())
            except Exception:
                start = 0.0
            try:
                end = float(self.table.item(r, 2).text())
            except Exception:
                end = 0.0
            try:
                speed = float(self.table.item(r, 3).text())
            except Exception:
                speed = 1.0
            clips.append(Clip(path=path, start=start, end=end, speed=speed))
        self.project.clips = clips

        # 同步其他参数
        self.project.transition = Transition(
            type=self.cmb_transition.currentText(),
            duration=self.spn_trans_dur.value(),
        )
        bgm_path = self.edt_bgm_path.text().strip() or None
        self.project.bgm = BGM(
            path=bgm_path,
            volume=self.spn_bgm_vol.value(),
            fade_in=self.spn_bgm_fi.value(),
            fade_out=self.spn_bgm_fo.value(),
            enabled=self.chk_bgm.isChecked(),
        )

        # 输出分辨率
        res_text = self.cmb_res.currentText()
        if res_text == "自定义":
            try:
                w, h = self.edt_res_cust.text().lower().split("x")
                res = (int(w), int(h))
            except Exception:
                res = (1280, 720)
        else:
            w, h = res_text.split("x")
            res = (int(w), int(h))
        self.project.output = OutputConfig(
            resolution=res,
            fps=self.spn_fps.value(),
            video_bitrate=self.edt_bitrate.text().strip() or "8M",
            output_path=self.edt_out_path.text().strip() or "output.mp4",
        )

    def _on_res_changed(self, txt: str):
        self.edt_res_cust.setVisible(txt == "自定义")

    # ---------- 文件对话框 ----------

    def on_choose_bgm(self):
        f, _ = QFileDialog.getOpenFileName(
            self, "选择 BGM", "",
            "音频文件 (*.mp3 *.wav *.m4a *.aac *.flac);;所有文件 (*.*)"
        )
        if f:
            self.edt_bgm_path.setText(f)

    def on_choose_output(self):
        f, _ = QFileDialog.getSaveFileName(
            self, "选择输出文件", self.edt_out_path.text() or "output.mp4",
            "MP4 (*.mp4);;所有文件 (*.*)"
        )
        if f:
            self.edt_out_path.setText(f)

    # ---------- 工程文件 ----------

    def on_save_project(self):
        self._sync_project_from_table()
        f, _ = QFileDialog.getSaveFileName(
            self, "保存工程", "", "video-combine 工程 (*.vcproj.json);;JSON (*.json)"
        )
        if not f:
            return
        try:
            save_project(self.project, f)
            self._log(f"工程已保存: {f}")
            self.status.showMessage(f"已保存: {f}", 3000)
        except Exception as e:
            QMessageBox.critical(self, "保存失败", str(e))

    def on_load_project(self):
        f, _ = QFileDialog.getOpenFileName(
            self, "加载工程", "", "video-combine 工程 (*.vcproj.json);;JSON (*.json)"
        )
        if not f:
            return
        try:
            proj = load_project(f)
        except Exception as e:
            QMessageBox.critical(self, "加载失败", str(e))
            return
        self._load_project_to_ui(proj)
        self._log(f"工程已加载: {f}")
        self.status.showMessage(f"已加载: {f}", 3000)

    def _load_project_to_ui(self, proj: Project):
        self.project = proj
        # 清缓存（旧的 path 可能不再用）
        self._info_cache.clear()
        # 源视频表
        self.src_table.blockSignals(True)
        try:
            self.src_table.setRowCount(0)
            for s in proj.sources:
                self._append_src_row(s.path)
        finally:
            self.src_table.blockSignals(False)
        # 片段表
        self._rebuild_clip_table()
        self._update_src_counts()
        # 详情区清空
        self._clear_source_info()

        # 控件
        self.cmb_transition.setCurrentText(proj.transition.type)
        self.spn_trans_dur.setValue(proj.transition.duration)
        self.chk_bgm.setChecked(proj.bgm.enabled)
        self.edt_bgm_path.setText(proj.bgm.path or "")
        self.spn_bgm_vol.setValue(proj.bgm.volume)
        self.spn_bgm_fi.setValue(proj.bgm.fade_in)
        self.spn_bgm_fo.setValue(proj.bgm.fade_out)
        self.edt_out_path.setText(proj.output.output_path)
        w, h = proj.output.resolution
        rstr = f"{w}x{h}"
        idx = self.cmb_res.findText(rstr)
        if idx >= 0:
            self.cmb_res.setCurrentIndex(idx)
        else:
            self.cmb_res.setCurrentText("自定义")
            self.edt_res_cust.setText(rstr)
        self.spn_fps.setValue(proj.output.fps)
        self.edt_bitrate.setText(proj.output.video_bitrate)
        self._update_add_segment_enabled()

    # ---------- 渲染 ----------

    def on_render(self):
        self._sync_project_from_table()
        if not self.project.clips:
            QMessageBox.warning(self, "无视频", "请先添加至少一个视频")
            return
        # 校验文件存在
        for c in self.project.clips:
            if not Path(c.path).exists():
                QMessageBox.warning(self, "找不到文件", f"文件不存在: {c.path}")
                return
        if self.project.bgm.enabled and self.project.bgm.path:
            if not Path(self.project.bgm.path).exists():
                QMessageBox.warning(self, "找不到 BGM", f"BGM 文件不存在: {self.project.bgm.path}")
                return
        # 输出文件不能和任何输入文件同名（ffmpeg 拒绝原地覆盖）
        try:
            out_path = Path(self.project.output.output_path).expanduser().resolve()
            for c in self.project.clips:
                if Path(c.path).expanduser().resolve() == out_path:
                    QMessageBox.warning(
                        self, "输出路径冲突",
                        f"输出文件与某个输入片段同名：\n{out_path}\n\n"
                        "ffmpeg 不允许覆盖输入文件，请换一个输出文件名。",
                    )
                    return
            if self.project.bgm.enabled and self.project.bgm.path:
                if Path(self.project.bgm.path).expanduser().resolve() == out_path:
                    QMessageBox.warning(
                        self, "输出路径冲突",
                        f"输出文件与 BGM 同名：\n{out_path}\n\n"
                        "ffmpeg 不允许覆盖输入文件，请换一个输出文件名。",
                    )
                    return
        except Exception:
            pass  # 路径解析失败不影响主流程

        # 启动后台渲染
        self.btn_render.setEnabled(False)
        self.progress.setValue(0)
        self.txt_log.clear()
        self._log(f"开始渲染 → {self.project.output.output_path}")
        self.status.showMessage("渲染中...")

        self._render_worker = RenderWorker(self.project)
        self._render_worker.progress.connect(self._on_render_progress)
        self._render_worker.finished.connect(self._on_render_finished)
        self._render_worker.failed.connect(self._on_render_failed)
        self._render_worker.start()

    def _on_render_progress(self, pct: float, msg: str):
        self.progress.setValue(int(pct * 100))
        self._log(f"[{pct*100:5.1f}%] {msg}")

    def _on_render_finished(self, out_path: str):
        self.progress.setValue(100)
        self.btn_render.setEnabled(True)
        self._log(f"完成 → {out_path}")
        self.status.showMessage(f"完成: {out_path}", 8000)
        QMessageBox.information(self, "渲染完成", f"输出文件:\n{out_path}")

    def _on_render_failed(self, err: str):
        self.btn_render.setEnabled(True)
        self.progress.setValue(0)
        self._log(f"失败: {err}")
        self.status.showMessage("渲染失败", 5000)
        QMessageBox.critical(self, "渲染失败", err)

    # ---------- helpers ----------

    def _log(self, msg: str):
        self.txt_log.append(msg)


# ---------------- 入口 ----------------

def main():
    app = QApplication(sys.argv)
    app.setApplicationName("video-combine")
    win = MainWindow()
    win.show()
    sys.exit(app.exec())


if __name__ == "__main__":
    main()
