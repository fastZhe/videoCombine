"""
PySide6 GUI

Phase 1 版本：列表 + 参数 + 生成 + 进度
Phase 2 待加：时间轴拖拽 + 帧级选择 + 预览
"""
from __future__ import annotations

import subprocess
import sys
import threading
import time
from collections import Counter
from pathlib import Path
from typing import List, Optional

from PySide6.QtCore import Qt, QObject, Signal, QSize, QTimer, QSettings
from PySide6.QtGui import QAction, QIcon
from PySide6.QtWidgets import (
    QAbstractItemView,
    QApplication,
    QCheckBox,
    QComboBox,
    QDialog,
    QDoubleSpinBox,
    QFileDialog,
    QFormLayout,
    QGroupBox,
    QHBoxLayout,
    QHeaderView,
    QInputDialog,
    QLabel,
    QLineEdit,
    QMainWindow,
    QMenu,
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
    QToolButton,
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
from gui_timeline import TimelineView
from gui_frame_select import FrameSelectDialog
from gui_source_player import SourcePlayerPane
from gui_export import ExportDialog
from gui_project_hub import ProjectHubDialog, add_recent_project


# ---------------- 后台渲染 worker（避免阻塞 UI） ----------------

class RenderWorker(QObject):
    """QObject 包装一个线程，发送 progress/finished/error 信号"""
    progress = Signal(float, str)
    finished = Signal(str)         # output path
    failed = Signal(str)           # error message

    def __init__(self, project: Project, stop_event: Optional[threading.Event] = None):
        super().__init__()
        self.project = project
        self._stop_event = stop_event
        self._thread: Optional[threading.Thread] = None

    def start(self):
        def run():
            try:
                def cb(pct, msg):
                    self.progress.emit(pct, msg)
                out = render(self.project, progress=cb, stop_event=self._stop_event)
                self.finished.emit(out)
            except Exception as e:
                self.failed.emit(str(e))
        self._thread = threading.Thread(target=run, daemon=True)
        self._thread.start()


# ---------------- 主窗口 ----------------

class MainWindow(QMainWindow):
    def __init__(self):
        super().__init__()
        self.setWindowTitle("视频切片拼接 - video-combine")
        self.resize(1200, 760)
        self.project = Project()
        self._render_worker: Optional[RenderWorker] = None
        # 用于打断正在跑的 ffmpeg 渲染线程
        self._render_stop_event: Optional[threading.Event] = None
        # 源视频 ffprobe 缓存：path -> probe_video_info 返回的 dict
        self._info_cache: dict = {}
        # 当前工程文件路径（None = 未保存的新项目）
        self._project_path: Optional[str] = None
        # 脏标记：是否有未保存的修改
        self._dirty: bool = False
        # 脏标记防抖定时器（拖时间轴/拖视频时频繁触发，去抖到 150ms）
        self._dirty_timer = QTimer(self)
        self._dirty_timer.setSingleShot(True)
        self._dirty_timer.setInterval(150)
        self._dirty_timer.timeout.connect(self._commit_dirty)

        self._build_ui()
        self._build_menu()
        self._connect_signals()
        # 初始化标题（带"未保存"提示）
        self._refresh_title()

    # ---------- 窗口事件：关闭时提示未保存；首次显示时锁定 splitter 比例 ----------

    def closeEvent(self, event):
        """关闭前检查脏标记，弹保存对话框"""
        if self._dirty:
            ret = QMessageBox.question(
                self, "未保存的修改",
                "当前项目有未保存的修改，是否保存后再退出？\n\n"
                "是 = 保存并退出\n"
                "否 = 不保存直接退出\n"
                "取消 = 不退出",
                QMessageBox.Yes | QMessageBox.No | QMessageBox.Cancel,
                QMessageBox.Yes,
            )
            if ret == QMessageBox.Cancel:
                event.ignore()
                return
            if ret == QMessageBox.Yes:
                if not self._save_project_interactive():
                    # 用户在保存对话框里取消了 → 中断退出
                    event.ignore()
                    return
        # 接受关闭
        event.accept()

    def showEvent(self, event):
        """首次显示时强制 setSizes，把构造期写的初始比例落定（构造期父 layout 还没准备好会被覆盖）。"""
        super().showEvent(event)
        # 只在第一次显示时做一次（避免用户手动调好比例后被覆盖）
        if not getattr(self, "_splitter_locked", False):
            self._main_splitter.setSizes(self._main_splitter_sizes)
            if hasattr(self, "_inner_splitter"):
                self._inner_splitter.setSizes(self._inner_splitter_sizes)
            self._splitter_locked = True

    def _on_splitter_moved(self, _pos: int, _idx: int):
        """主 splitter 用户拖动：记住新比例，下次 mutate 之后会用它恢复。"""
        sizes = self._main_splitter.sizes()
        # sizes 可能是 [0, ..., 0]（窗口还没分配大小）；跳过这种状态
        if any(s > 0 for s in sizes):
            self._main_splitter_sizes = list(sizes)

    def _on_inner_splitter_moved(self, _pos: int, _idx: int):
        """左栏内 splitter 用户拖动：记住源表/预览的高度比例。"""
        if not hasattr(self, "_inner_splitter"):
            return
        sizes = self._inner_splitter.sizes()
        if any(s > 0 for s in sizes):
            self._inner_splitter_sizes = list(sizes)

    def _restore_splitter_sizes(self):
        """在可能改比例的操作之后调用，强制把比例恢复。"""
        # 用 singleShot 0 延迟到本轮事件循环末：避免 Qt 在 mutate 期间覆盖我们写的值
        QTimer.singleShot(0, lambda: self._main_splitter.setSizes(self._main_splitter_sizes))
        if hasattr(self, "_inner_splitter"):
            QTimer.singleShot(0, lambda: self._inner_splitter.setSizes(self._inner_splitter_sizes))

    # ---------- 脏标记 ----------

    def _mark_dirty(self):
        """标记工程已修改（去抖到 150ms）。"""
        self._dirty_timer.start()

    def _commit_dirty(self):
        """_dirty_timer 触发：真把 _dirty 置 True + 刷新标题。"""
        if not self._dirty:
            self._dirty = True
            self._refresh_title()
            self._refresh_status_project()

    def _clear_dirty(self):
        self._dirty = False
        self._dirty_timer.stop()
        self._refresh_title()

    def _refresh_title(self):
        """更新窗口标题：项目名 + 脏标记。"""
        name = "未保存的项目" if self._project_path is None else Path(self._project_path).name
        dirty_mark = " ●" if self._dirty else ""
        self.setWindowTitle(f"视频切片拼接 — {name}{dirty_mark}  ·  video-combine")

    def _refresh_status_project(self):
        """状态栏左侧/中部显示当前项目名。"""
        if not hasattr(self, "_lbl_status_project"):
            return
        if self._project_path is None:
            txt = "项目：未保存" + (" ●" if self._dirty else "")
        else:
            txt = f"项目：{Path(self._project_path).name}" + (" ●" if self._dirty else "")
        self._lbl_status_project.setText(txt)

    def _save_project_interactive(self) -> bool:
        """保存对话框走完后是否真的保存了（用户没取消）。True=已保存，False=取消。"""
        self._sync_project_from_table()
        f, _ = QFileDialog.getSaveFileName(
            self, "保存工程", self._project_path or "",
            "video-combine 工程 (*.vcproj.json);;JSON (*.json)"
        )
        if not f:
            return False
        # 自动补扩展名
        if not Path(f).suffix:
            f += ".vcproj.json"
        try:
            save_project(self.project, f)
        except Exception as e:
            QMessageBox.critical(self, "保存失败", str(e))
            return False
        self._project_path = f
        self._clear_dirty()
        self._refresh_title()
        self._refresh_status_project()
        self._add_recent_project(f)
        self._log(f"工程已保存: {f}")
        self.status.showMessage(f"已保存: {f}", 3000)
        return True

    # ---------- UI 构造 ----------

    def _build_menu(self):
        m = self.menuBar()
        file_menu = m.addMenu("文件")

        # === 项目级操作（在主流程最前面） ===
        a_new_proj = QAction("📄 新建项目", self)
        a_new_proj.setShortcut("Ctrl+N")
        a_new_proj.triggered.connect(self.on_new_project)
        file_menu.addAction(a_new_proj)

        a_open_proj = QAction("📂 打开项目...", self)
        a_open_proj.setShortcut("Ctrl+Shift+O")
        a_open_proj.triggered.connect(self.on_open_project)
        file_menu.addAction(a_open_proj)

        # 最近项目子菜单（在填充时按当前 QSettings 重建）
        self.menu_recent = file_menu.addMenu("🕐 最近项目")
        self._rebuild_recent_menu()

        file_menu.addSeparator()

        # === 素材 / 工程保存（旧的"添加视频 / 保存工程 / 加载工程"功能） ===
        a_add = QAction("添加视频...", self)
        a_add.setShortcut("Ctrl+O")
        a_add.triggered.connect(self.on_add_videos)
        file_menu.addAction(a_add)

        a_save = QAction("保存工程...", self)
        a_save.setShortcut("Ctrl+S")
        a_save.triggered.connect(self.on_save_project)
        file_menu.addAction(a_save)

        file_menu.addSeparator()

        a_quit = QAction("退出", self)
        a_quit.setShortcut("Ctrl+Q")
        a_quit.triggered.connect(self.close)
        file_menu.addAction(a_quit)

        run_menu = m.addMenu("生成")
        a_export = QAction("📤 导出视频…", self)
        a_export.setShortcut("Ctrl+E")
        a_export.triggered.connect(self.on_export)
        run_menu.addAction(a_export)
        run_menu.addSeparator()
        a_render = QAction("开始渲染", self)
        a_render.setShortcut("Ctrl+R")
        a_render.triggered.connect(self.on_render)
        run_menu.addAction(a_render)

        view_menu = m.addMenu("视图")
        # 源播放器已嵌入左栏，菜单里不再有独立开关
        view_menu.addSeparator()
        a_toggle_log = QAction("底部面板（进度/日志/预览/源信息）", self)
        a_toggle_log.setCheckable(True)
        a_toggle_log.setChecked(True)
        a_toggle_log.setShortcut("Ctrl+Shift+L")
        a_toggle_log.triggered.connect(
            lambda checked: self.dock_bottom.setVisible(checked)
        )
        self.dock_bottom.visibilityChanged.connect(
            lambda v: a_toggle_log.setChecked(v)
        )
        view_menu.addAction(a_toggle_log)

    def _build_ui(self):
        # === 顶部工具栏：显眼的一键导出 ===
        tb = QToolBar("主工具栏", self)
        tb.setMovable(False)
        tb.setIconSize(QSize(20, 20))
        tb.setStyleSheet("QToolBar { padding: 4px; spacing: 6px; }")
        self.addToolBar(Qt.TopToolBarArea, tb)
        # 导出（主操作，最大、最显眼的按钮）
        self.action_export = QAction("📤 导出视频…", self)
        self.action_export.setToolTip("选择输出路径 + 编码参数，然后渲染（Ctrl+E）")
        self.action_export.setShortcut("Ctrl+E")
        self.action_export.triggered.connect(self.on_export)
        # 渲染快捷键（直接用当前 OutputConfig 渲染，跳过对话框）
        self.action_render = QAction("▶ 渲染", self)
        self.action_render.setToolTip("直接用当前 OutputConfig 渲染（Ctrl+R）")
        self.action_render.setShortcut("Ctrl+R")
        self.action_render.triggered.connect(self.on_render)
        tb.addAction(self.action_export)
        tb.addAction(self.action_render)
        tb.addSeparator()

        # === 源视频播放器（先建出来，因为 _build_sources_pane 要把它嵌进左栏） ===
        self.source_player = SourcePlayerPane()
        self.dock_source_player = None  # 旧 dock 名保留为 None，避免别处报 AttributeError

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
        # 三栏初始比例：220/600/320（源/片段/参数）
        # 用户拖动分隔条后由 splitterMoved 把新比例缓存到 _main_splitter_sizes，
        # 然后在所有可能改 sizes 的时机（showEvent / 源表变化 / 渲染中等）强制 setSizes 回去。
        self._main_splitter_sizes: List[int] = [220, 600, 320]
        splitter.setSizes(self._main_splitter_sizes)
        splitter.splitterMoved.connect(self._on_splitter_moved)
        self._main_splitter = splitter
        self.setCentralWidget(splitter)

        # === 底部：进度 + 日志 ===
        bottom = QWidget()
        bot_lay = QVBoxLayout(bottom)
        bot_lay.setContentsMargins(8, 4, 8, 8)
        # 整个底部 tab 内容区都强制不透明（避免某些 macOS 主题下透出主界面）
        bottom.setStyleSheet("QWidget { background-color: #f5f5f5; }")
        bottom.setAutoFillBackground(True)
        self.progress = QProgressBar()
        self.progress.setRange(0, 100)
        self.progress.setValue(0)
        bot_lay.addWidget(self.progress)
        self.txt_log = QTextEdit()
        self.txt_log.setReadOnly(True)
        self.txt_log.setMaximumHeight(180)
        # 显式白底深字：避免任何"透到主界面"的视觉效果
        self.txt_log.setStyleSheet(
            "QTextEdit { background-color: #1e1e1e; color: #d4d4d4;"
            " font-family: Menlo, monospace; font-size: 11px;"
            " border: 1px solid #555; }"
        )
        self.txt_log.setAutoFillBackground(True)
        bot_lay.addWidget(self.txt_log, 1)
        h_bottom = QHBoxLayout()
        h_bottom.addStretch()
        self.btn_stop = QPushButton("停止")
        self.btn_stop.setStyleSheet("background-color: #d32f2f; color: white; font-weight: bold; padding: 6px 18px;")
        self.btn_stop.setEnabled(False)
        self.btn_stop.clicked.connect(self._on_stop_render)
        h_bottom.addWidget(self.btn_stop)
        self.btn_render = QPushButton("开始渲染")
        self.btn_render.setStyleSheet("font-weight: bold; padding: 6px 18px;")
        self.btn_render.clicked.connect(self.on_render)
        h_bottom.addWidget(self.btn_render)
        bot_lay.addLayout(h_bottom)

        # 用 dock 放底部（可隐藏），内含 2 个 tab：进度/日志 + 源信息
        from PySide6.QtWidgets import QDockWidget, QTabWidget
        bottom_tabs = QTabWidget()
        bottom_tabs.setDocumentMode(False)
        bottom_tabs.setAutoFillBackground(True)
        bottom_tabs.addTab(bottom, "进度 / 日志")
        # 源信息 tab：选中源视频时显示 ffprobe 结果
        src_info_widget = self._build_source_info_tab()
        bottom_tabs.addTab(src_info_widget, "源信息")
        self._bottom_tabs = bottom_tabs
        dock = QDockWidget("进度 / 日志 / 预览 / 源信息", self)
        dock.setWidget(bottom_tabs)
        dock.setFeatures(QDockWidget.DockWidgetMovable | QDockWidget.DockWidgetFloatable)
        # 显式不透明：避免某些 macOS 主题下 dock 透明
        dock.setAutoFillBackground(True)
        dock.setStyleSheet(
            "QDockWidget { background-color: #f5f5f5; }"
            "QDockWidget::title { background-color: #e0e0e0; padding: 4px; }"
        )
        self.addDockWidget(Qt.BottomDockWidgetArea, dock)
        # 默认折叠：底部 dock 隐藏，只在状态栏露出一个按钮
        dock.hide()
        self.dock_bottom = dock
        # 双向同步：dock 被用户点 × 关掉时也要更新按钮状态
        dock.visibilityChanged.connect(self._on_bottom_dock_visibility_changed)

        # （源视频播放器已嵌入到左栏源视频列表下方，无独立 dock）

        self.status = QStatusBar()
        self.setStatusBar(self.status)
        self.status.showMessage("就绪")
        # 状态栏左侧：当前项目名（带脏标记）
        self._lbl_status_project = QLabel("项目：未保存")
        self._lbl_status_project.setStyleSheet("color: #555; padding: 0 8px;")
        self.status.addWidget(self._lbl_status_project)
        # 状态栏右侧：底部面板折叠按钮（默认折叠）
        self._btn_toggle_bottom = QToolButton()
        self._btn_toggle_bottom.setText("📋 日志 / 预览")
        self._btn_toggle_bottom.setToolTip(
            "显示/隐藏底部面板（进度 / 日志 / 预览 / 源信息）"
        )
        self._btn_toggle_bottom.setCheckable(True)
        self._btn_toggle_bottom.setChecked(False)
        self._btn_toggle_bottom.setStyleSheet("padding: 2px 10px;")
        self._btn_toggle_bottom.clicked.connect(self._toggle_bottom_dock)
        self.status.addPermanentWidget(self._btn_toggle_bottom)

    # ---------- 各栏构造 ----------

    def _build_sources_pane(self) -> QWidget:
        """左栏：源视频列表 + 源视频播放器（直接嵌入，不再用浮动 dock）"""
        pane = QWidget()
        outer = QVBoxLayout(pane)
        outer.setContentsMargins(8, 8, 4, 8)
        outer.setSpacing(6)
        # 标题行：左标题 + 右按钮
        header = QHBoxLayout()
        header.addWidget(QLabel("源视频素材"))
        header.addStretch()
        b_add_src = QPushButton("+ 添加视频")
        b_add_src.clicked.connect(self.on_add_videos)
        header.addWidget(b_add_src)
        self.b_add_seg = QPushButton("+ 添加片段")
        self.b_add_seg.setToolTip("为选中的源视频添加一个片段（智能接续 start）")
        self.b_add_seg.setEnabled(False)
        self.b_add_seg.clicked.connect(self.on_add_segment)
        header.addWidget(self.b_add_seg)
        outer.addLayout(header)

        # === 搜索框：按文件名（basename）实时过滤源表 ===
        from PySide6.QtWidgets import QLineEdit
        search_row = QHBoxLayout()
        search_row.setSpacing(4)
        self.edt_src_search = QLineEdit()
        self.edt_src_search.setPlaceholderText("🔍  搜索源视频（按文件名）")
        self.edt_src_search.setClearButtonEnabled(True)
        self.edt_src_search.setMaximumHeight(28)
        self.edt_src_search.textChanged.connect(self._on_src_search_changed)
        search_row.addWidget(self.edt_src_search, 1)
        self.lbl_src_search_count = QLabel("")
        self.lbl_src_search_count.setStyleSheet("color: #888; font-size: 11px;")
        self.lbl_src_search_count.setMinimumWidth(50)
        self.lbl_src_search_count.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
        search_row.addWidget(self.lbl_src_search_count)
        outer.addLayout(search_row)

        # 源表
        from PySide6.QtWidgets import QSizePolicy as _QSP2
        self.src_table = QTableWidget(0, 3)
        self.src_table.setHorizontalHeaderLabels(["文件", "段数", "操作"])
        self.src_table.horizontalHeader().setSectionResizeMode(0, QHeaderView.Stretch)
        self.src_table.horizontalHeader().setSectionResizeMode(1, QHeaderView.ResizeToContents)
        self.src_table.horizontalHeader().setSectionResizeMode(2, QHeaderView.ResizeToContents)
        self.src_table.verticalHeader().setDefaultSectionSize(32)
        self.src_table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.src_table.setSelectionMode(QAbstractItemView.SingleSelection)
        self.src_table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        # 高度策略：去掉 setMaximumHeight 限制，让下方的垂直 splitter 自由分配高度；
        # 仅保留最小高度防止被拖到 0。
        self.src_table.setSizePolicy(_QSP2.Expanding, _QSP2.Expanding)
        self.src_table.setMinimumHeight(80)
        # 右键菜单：弹出"打开所在文件夹 / 删除"
        self.src_table.setContextMenuPolicy(Qt.CustomContextMenu)
        self.src_table.customContextMenuRequested.connect(self._on_src_table_context_menu)

        # 源视频播放器段（label + 播放器，合一个 widget 放进 splitter 下半）
        player_box_label = QLabel("源视频预览（选中上方行加载）")
        player_box_label.setStyleSheet("color: #555; font-size: 11px;")
        player_section = QWidget()
        player_lay = QVBoxLayout(player_section)
        player_lay.setContentsMargins(0, 4, 0, 0)
        player_lay.setSpacing(4)
        player_lay.addWidget(player_box_label)
        player_lay.addWidget(self.source_player, 1)
        # 播放器需要至少 250px（视频 180 + 控件 ~70）
        player_section.setMinimumHeight(250)

        # === 垂直 splitter：源表 ↔ 源视频预览（可拖动调整边界）===
        self._inner_splitter = QSplitter(Qt.Vertical)
        self._inner_splitter.setChildrenCollapsible(False)   # 不允许把任一侧拖到 0
        self._inner_splitter.setHandleWidth(6)              # 分隔条明显一点
        self._inner_splitter.addWidget(self.src_table)
        self._inner_splitter.addWidget(player_section)
        self._inner_splitter.setStretchFactor(0, 1)
        self._inner_splitter.setStretchFactor(1, 1)
        # 初始 200/280（源表 200，预览 280）。用户拖动后由 splitterMoved 缓存到 _inner_splitter_sizes
        self._inner_splitter_sizes: List[int] = [200, 280]
        self._inner_splitter.setSizes(self._inner_splitter_sizes)
        self._inner_splitter.splitterMoved.connect(self._on_inner_splitter_moved)
        outer.addWidget(self._inner_splitter, 1)  # 左栏 stretch=1 占据剩余高度
        return pane

    def _build_source_info_tab(self) -> QWidget:
        """底部 dock 的"源信息"tab：选中源时显示 ffprobe 详情。"""
        widget = QWidget()
        lay = QVBoxLayout(widget)
        lay.setContentsMargins(12, 12, 12, 12)
        title = QLabel("选中源视频信息")
        title.setStyleSheet("font-weight: bold; font-size: 13px;")
        lay.addWidget(title)
        form = QFormLayout()
        form.setLabelAlignment(Qt.AlignRight)
        form.setContentsMargins(0, 8, 0, 0)
        # 5 个 label
        self.lbl_info_name = QLabel("—")
        self.lbl_info_name.setMaximumWidth(400)
        self.lbl_info_name.setTextInteractionFlags(Qt.TextSelectableByMouse)
        self.lbl_info_res = QLabel("—")
        self.lbl_info_fps = QLabel("—")
        self.lbl_info_dur = QLabel("—")
        self.lbl_info_codec = QLabel("—")
        for lbl in (self.lbl_info_res, self.lbl_info_fps, self.lbl_info_dur,
                    self.lbl_info_codec):
            lbl.setTextInteractionFlags(Qt.TextSelectableByMouse)
        self.lbl_info_name.setToolTip("")
        form.addRow("文件名:", self.lbl_info_name)
        form.addRow("分辨率:", self.lbl_info_res)
        form.addRow("帧率:", self.lbl_info_fps)
        form.addRow("时长:", self.lbl_info_dur)
        form.addRow("编码:", self.lbl_info_codec)
        lay.addLayout(form)
        lay.addStretch()
        return widget

    def _build_clips_pane(self) -> QWidget:
        """中栏：拼接片段摘要 + 可视化时间轴 + 操作按钮"""
        pane = QWidget()
        lay = QVBoxLayout(pane)
        lay.setContentsMargins(4, 8, 4, 8)
        lay.addWidget(QLabel("拼接片段（顺序=拼接顺序；拖块中间重排，拖边缘改起止，双击选帧，右键菜单）"))

        # 摘要条：总段数 / 总输出时长 / 每段明细
        from PySide6.QtWidgets import QScrollArea as _QSA
        gb_summary = QGroupBox("摘要")
        s_lay = QVBoxLayout(gb_summary)
        s_lay.setContentsMargins(6, 4, 6, 4)
        self.lbl_summary_top = QLabel("共 0 段 / 总输出时长 0.0s")
        self.lbl_summary_top.setStyleSheet("font-weight: bold;")
        s_lay.addWidget(self.lbl_summary_top)
        # 每段明细用滚动区放（多段时方便看）
        self.lbl_clips_detail = QLabel("（空）")
        self.lbl_clips_detail.setWordWrap(True)
        self.lbl_clips_detail.setStyleSheet("color: #444; font-size: 11px; font-family: Menlo, monospace;")
        self.lbl_clips_detail.setTextInteractionFlags(Qt.TextSelectableByMouse)
        scroll = _QSA()
        scroll.setWidgetResizable(True)
        scroll.setWidget(self.lbl_clips_detail)
        scroll.setFixedHeight(70)
        s_lay.addWidget(scroll)
        lay.addWidget(gb_summary)

        # 可视化时间轴（sizePolicy 设为 Ignored 锁高度，splitter 比例不变）
        from PySide6.QtWidgets import QSizePolicy as _QSP
        self.timeline = TimelineView()
        self.timeline.setSizePolicy(_QSP.Ignored, _QSP.Expanding)
        self.timeline.setMinimumHeight(200)
        lay.addWidget(self.timeline, 1)

        # 下方操作按钮
        clip_btns = QHBoxLayout()
        b_del = QPushButton("删除选中片段")
        b_del.clicked.connect(self._delete_selected_clip)
        clip_btns.addWidget(b_del)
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
        # 选中行变化 → 更新"添加片段"按钮可用性 + 详情区 + 源视频播放器加载
        self.src_table.itemSelectionChanged.connect(self._update_add_segment_enabled)
        self.src_table.itemSelectionChanged.connect(self._show_source_info_for_current)
        self.src_table.itemSelectionChanged.connect(self._on_source_selection_changed)
        # 行增/删 → 也更新按钮可用性
        self.src_table.model().rowsInserted.connect(lambda *_: self._update_add_segment_enabled())
        self.src_table.model().rowsRemoved.connect(lambda *_: self._update_add_segment_enabled())
        # 行增/删 → 清掉详情区
        self.src_table.model().rowsRemoved.connect(lambda *_: self._show_source_info_for_current())
        # 源视频播放器 → 添加新片段到时间轴
        self.source_player.segmentAdded.connect(self._on_source_segment_added)
        # 源视频播放器 → 全屏预览切换
        self.source_player.fullscreenToggled.connect(self._on_source_player_fullscreen)
        # 源视频播放器 → 视频比例变化（让 dock 按比例 resize）
        self.source_player.videoAspectChanged.connect(self._on_source_player_aspect_changed)
        # 源视频播放器 → 浮层态下"上一个/下一个"
        self.source_player.prevSourceRequested.connect(lambda: self._navigate_source(-1))
        self.source_player.nextSourceRequested.connect(lambda: self._navigate_source(+1))
        # 源视频播放器 → 浮层关闭（防止内部状态不一致，单纯兜底）
        self.source_player.floatingClosed.connect(lambda: self._log("源预览已放回主界面"))

        # === 时间轴信号 ===
        self.timeline.clipReordered.connect(self._on_clip_reordered)
        self.timeline.clipStartChanged.connect(self._on_clip_start_or_end_changed)
        self.timeline.clipEndChanged.connect(self._on_clip_start_or_end_changed)
        self.timeline.clipDoubleClicked.connect(self._on_clip_double_clicked)
        self.timeline.clipContextMenu.connect(self._on_clip_context_menu)

        # 初始化一次（启动时禁用 + 清空详情）
        self._update_add_segment_enabled()
        self._clear_source_info()

    # ---------- 源视频操作 ----------

    # 常见视频文件后缀（ffmpeg/ffprobe 全部能解析；QMediaPlayer 视系统编解码器而定）
    VIDEO_FILE_FILTER = (
        "常见视频 ("
        "*.mp4 *.mov *.mkv *.avi *.m4v *.flv *.wmv *.ts *.m2ts "
        "*.webm *.3gp *.3g2 *.rmvb *.rm *.vob *.mpg *.mpeg *.mpe *.ogv *.ogm "
        "*.asf *.f4v *.dat"
        ");;"
        "所有文件 (*.*)"
    )

    def on_add_videos(self):
        """添加视频：写文件对话框选文件 → 写入 sources（去重）"""
        files, _ = QFileDialog.getOpenFileNames(
            self, "选择视频文件", "",
            self.VIDEO_FILE_FILTER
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
        self._mark_dirty()
        self._restore_splitter_sizes()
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

            # 操作列：两个按钮（打开位置 + 删除），放在小容器里
            action_w = QWidget()
            action_lay = QHBoxLayout(action_w)
            action_lay.setContentsMargins(2, 2, 2, 2)
            action_lay.setSpacing(4)
            btn_reveal = QPushButton("📂")
            btn_reveal.setToolTip("在文件管理器中显示（macOS Finder / Windows 资源管理器 / Linux 文件管理器）")
            btn_reveal.setFixedWidth(30)
            btn_reveal.clicked.connect(lambda _, p=path: self._reveal_in_file_manager(p))
            action_lay.addWidget(btn_reveal)
            btn_del = QPushButton("删除")
            btn_del.clicked.connect(lambda _, r=row: self._remove_source_row(r))
            action_lay.addWidget(btn_del)
            self.src_table.setCellWidget(row, 2, action_w)

            self.src_table.setCurrentCell(row, 0)
        finally:
            self.src_table.blockSignals(False)
        self._update_src_counts()
        self._update_add_segment_enabled()
        # 应用当前搜索过滤（新加的行如果不符合搜索词会被隐藏）
        self._apply_src_filter(self.edt_src_search.text())
        # blockSignals 期间 setCurrentCell 不会触发 itemSelectionChanged，
        # 所以主动刷一次详情区 + 源视频播放器（新加的视频自动显示信息和加载）
        self._show_source_info_for_current()
        self._on_source_selection_changed()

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
        self._refresh_timeline()
        self._update_src_counts()
        self._update_add_segment_enabled()
        # 重新应用搜索过滤（行数变了，匹配数要刷新）
        self._apply_src_filter(self.edt_src_search.text())
        self._log(f"删除源视频: {Path(path).name}（连带 {n_clips} 个片段）")
        self._mark_dirty()
        self._restore_splitter_sizes()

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

    def _on_src_table_context_menu(self, pos):
        """源表右键菜单：在文件管理器中显示 / 删除。"""
        row = self.src_table.rowAt(pos.y())
        if row < 0:
            return
        path_item = self.src_table.item(row, 0)
        if path_item is None:
            return
        path = path_item.data(Qt.UserRole) or path_item.text()
        menu = QMenu(self)
        act_reveal = menu.addAction("📂 在文件管理器中显示")
        act_reveal.triggered.connect(lambda: self._reveal_in_file_manager(path))
        menu.addSeparator()
        act_del = menu.addAction("删除")
        act_del.triggered.connect(lambda: self._remove_source_row(row))
        menu.exec(self.src_table.viewport().mapToGlobal(pos))

    def _reveal_in_file_manager(self, path: str):
        """在系统文件管理器中显示该文件（跨平台）。

        - macOS: `open -R <path>` 唤起 Finder 并选中文件
        - Windows: `explorer /select,<path>` 资源管理器选中
        - Linux: `xdg-open <parent_dir>` 打开父目录（多数文件管理器不支持选中单文件）
        """
        p = Path(path)
        if not p.exists():
            QMessageBox.warning(self, "文件不存在", f"找不到文件:\n{path}")
            return
        abs_path = str(p.resolve())
        try:
            if sys.platform == "darwin":
                # open -R 会在 Finder 中高亮选中文件
                subprocess.Popen(["open", "-R", abs_path])
            elif sys.platform.startswith("win"):
                # Windows 下要确保 /select, 与路径之间无空格，用 list 传参即可
                subprocess.Popen(["explorer", f"/select,{abs_path}"])
            else:
                # Linux / *BSD：直接打开父目录
                subprocess.Popen(["xdg-open", str(p.parent.resolve())])
            self._log(f"已在文件管理器中显示: {p.name}")
        except FileNotFoundError as e:
            QMessageBox.warning(
                self, "打开失败",
                f"找不到对应的系统命令:\n{e}\n\n"
                f"请手动打开: {p.parent}",
            )
        except Exception as e:
            QMessageBox.warning(self, "打开失败", str(e))

    def _update_add_segment_enabled(self):
        """源表有选中行时启用"添加片段"按钮"""
        self.b_add_seg.setEnabled(self.src_table.currentRow() >= 0)

    # ---------- 源表搜索 / 过滤 ----------

    def _on_src_search_changed(self, text: str):
        """搜索框文字变化时调用：按文件名（basename）大小写不敏感地过滤源表。"""
        self._apply_src_filter(text)

    def _apply_src_filter(self, query: str):
        """按 query 过滤源表。空 query = 显示全部。"""
        q = (query or "").strip().lower()
        total = self.src_table.rowCount()
        if total == 0:
            self.lbl_src_search_count.setText("")
            return
        matched = 0
        for row in range(total):
            item = self.src_table.item(row, 0)
            if item is None:
                continue
            name = (item.text() or "").lower()
            # 子串匹配（大小写不敏感；中文天然 OK）
            show = (q == "") or (q in name)
            if not self.src_table.isRowHidden(row) == (not show):
                self.src_table.setRowHidden(row, not show)
            if show:
                matched += 1
        # 计数：仅在有过滤词时显示
        if q:
            self.lbl_src_search_count.setText(f"{matched} / {total}")
            self.lbl_src_search_count.setStyleSheet(
                "color: #1976d2; font-size: 11px; font-weight: bold;"
                if matched == 0 else
                "color: #888; font-size: 11px;"
            )
        else:
            self.lbl_src_search_count.setText(f"共 {total}")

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
        # 文件名：长名字 elide 到 label 宽度内，悬停看完整路径
        name = Path(path).name
        max_w = self.lbl_info_name.maximumWidth()
        fm = self.lbl_info_name.fontMetrics()
        elided = fm.elidedText(name, Qt.ElideRight, max_w)
        self.lbl_info_name.setText(elided)
        self.lbl_info_name.setToolTip(path)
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

        self.project.clips.append(Clip(path=path, start=new_start, end=new_end, speed=new_speed))
        self._refresh_timeline()
        self._update_src_counts()
        self._log(f"添加片段: {Path(path).name} (从 {new_start}s 开始)")
        self._mark_dirty()

    def _on_source_selection_changed(self):
        """源表选中行变化 → 源视频播放器加载该视频。"""
        r = self.src_table.currentRow()
        if r < 0:
            return
        path_item = self.src_table.item(r, 0)
        if path_item is None:
            return
        path = path_item.data(Qt.UserRole) or path_item.text()
        if path:
            self.source_player.load_video(path)

    def _on_source_segment_added(self, start: float, end: float):
        """源视频播放器点了"+ 添加到时间轴" → 用当前选中的源 + 标好的起止创建新片段。"""
        path = self.source_player.current_path()
        if not path:
            return
        self.project.clips.append(Clip(path=path, start=start, end=end, speed=1.0))
        self._refresh_timeline()
        self._update_src_counts()
        self._log(f"已从源添加片段: {Path(path).name} [{start:.2f}s, {end:.2f}s)")
        self._mark_dirty()

    def _on_source_player_fullscreen(self, is_full: bool):
        """源播放器全屏切换：现在由 SourcePlayerPane 内部用独立 QMainWindow 处理。
        MainWindow 这边只做按钮文字兜底同步。"""
        # 兜底：把按钮文字与内部状态对齐（正常情况下 _enter/_exit 已自行设置）
        self.source_player.set_fullscreen_state(is_full)

    def _on_source_player_aspect_changed(self, aspect: float):
        """视频加载完：源播放器已嵌入左栏，不再需要按 dock 宽 resize。
        保留此回调用于将来扩展（比如想按比例调左栏宽度）。"""
        # no-op：源播放器已嵌入左栏，宽高由 splitter 拖动控制
        return

    def _navigate_source(self, direction: int):
        """源预览浮层态"上一个/下一个" → 在源表中选另一行。

        direction: -1 = 上一个（行号减 1，wrap 到末尾）；+1 = 下一个（行号加 1，wrap 到开头）。
        只在可见行（未过滤掉）之间跳转；找不到则给出状态提示。
        """
        n = self.src_table.rowCount()
        if n <= 0:
            return
        cur = self.src_table.currentRow()
        if cur < 0:
            cur = 0
        # 收集所有可见行
        visible_rows = [r for r in range(n) if not self.src_table.isRowHidden(r)]
        if not visible_rows:
            return
        # 在可见行中找当前 row 的索引
        try:
            i = visible_rows.index(cur)
        except ValueError:
            # 当前选中的行被过滤掉了：定位到第一个可见行
            new_row = visible_rows[0]
            self.src_table.setCurrentCell(new_row, 0)
            self._log(f"切换到 {Path(self.src_table.item(new_row, 0).data(Qt.UserRole)).name}")
            return
        new_i = (i + direction) % len(visible_rows)
        if new_i == i:
            # 已经是首/尾，循环回自身 —— 显式提示一下
            return
        new_row = visible_rows[new_i]
        self.src_table.setCurrentCell(new_row, 0)
        # setCurrentCell 会触发 itemSelectionChanged → _on_source_selection_changed → load_video
        path_item = self.src_table.item(new_row, 0)
        if path_item is not None:
            path = path_item.data(Qt.UserRole)
            if path:
                self._log(f"切换源: {Path(path).name}")

    # ---------- 时间轴操作 ----------

    def _refresh_timeline(self):
        """按 project.clips 当前顺序重建时间轴。"""
        self.timeline.set_clips(self.project.clips, get_dur_fn=self._get_clip_dur)
        self._update_timeline_summary()
        # 时间轴里内容多了之后，splitter 可能把左/右栏挤小；restore 一下
        self._restore_splitter_sizes()

    def _update_timeline_summary(self):
        """刷新时间轴摘要：总段数 / 总输出时长 / 每段明细。"""
        clips = self.project.clips
        n = len(clips)
        if n == 0:
            self.lbl_summary_top.setText("共 0 段 / 总输出时长 0.0s")
            self.lbl_clips_detail.setText("（空 —— 加源视频后点「+ 添加片段」或用源播放器标起止）")
            return
        # 总输出时长：sum(clip 物理时长 / speed)
        total_out = 0.0
        for c in clips:
            if c.end > 0:
                d = c.end - c.start
            else:
                d = max(0.0, self._get_clip_dur(c.path) - c.start)
            total_out += max(0.0, d / c.speed)
        self.lbl_summary_top.setText(f"共 {n} 段 / 总输出时长 {total_out:.2f}s")

        # 每段明细（按时间轴顺序）
        lines = []
        for i, c in enumerate(clips, 1):
            name = Path(c.path).name
            in_s = f"{c.start:.1f}"
            out_s = f"{c.end:.1f}" if c.end > 0 else "end"
            # 物理时长 = end-start（end=0 时拿源时长）
            if c.end > 0:
                phys = c.end - c.start
            else:
                phys = max(0.0, self._get_clip_dur(c.path) - c.start)
            out_dur = phys / c.speed
            speed_s = f"@{c.speed:.1f}x" if c.speed != 1.0 else ""
            lines.append(
                f"{i:>2}. {name}  [{in_s}s, {out_s}s)  {out_dur:.1f}s  {speed_s}"
            )
        self.lbl_clips_detail.setText("\n".join(lines))

    def _get_clip_dur(self, path: str) -> float:
        """取视频源时长（用于 time=0 时的 end=0 兜底）。带缓存避免重复 ffprobe。"""
        if not hasattr(self, "_dur_cache"):
            self._dur_cache = {}
        if path not in self._dur_cache:
            try:
                self._dur_cache[path] = probe_duration(path)
            except Exception:
                self._dur_cache[path] = 5.0
        return self._dur_cache[path]

    def _on_clip_reordered(self, old_row: int, new_row: int):
        """时间轴里片段被拖到新位置。"""
        if old_row == new_row or not (0 <= old_row < len(self.project.clips)):
            self._refresh_timeline()
            return
        clip = self.project.clips.pop(old_row)
        # 插入位置：old < new 时，pop 后 new 已经减 1
        insert_at = new_row
        if old_row < new_row:
            insert_at = new_row  # 因为已经 pop 了
        self.project.clips.insert(insert_at, clip)
        self._refresh_timeline()
        self._log(f"片段重排: {old_row} → {new_row}")
        self._mark_dirty()

    def _on_clip_start_or_end_changed(self, row: int, _value: float):
        """时间轴里片段的 start 或 end 被改。Clip 对象已被 scene 直接改好，这里 rebuild。"""
        if 0 <= row < len(self.project.clips):
            self._refresh_timeline()
            c = self.project.clips[row]
            self._log(f"片段 {row} 已更新: [{c.start}s, {c.end if c.end > 0 else 'end'})")
            # 拖时间轴会高频触发，去抖由 _mark_dirty 处理
            self._mark_dirty()

    def _on_clip_double_clicked(self, row: int):
        """双击片段 → 打开帧选择弹窗（一次完成起止设置，不需要中间选"起点/终点"）。"""
        if not (0 <= row < len(self.project.clips)):
            return
        clip = self.project.clips[row]
        # 探测视频时长 + fps
        try:
            info = probe_video_info(clip.path)
            total_dur = info.get("duration", 30.0) or 30.0
            fps = info.get("fps", 30.0) or 30.0
        except Exception:
            total_dur = 30.0
            fps = 30.0
        dlg = FrameSelectDialog(
            self, clip.path,
            clip.start,
            clip.end if clip.end > 0 else total_dur,
            total_dur, fps,
        )
        if dlg.exec() == FrameSelectDialog.Accepted:
            new_start, new_end = dlg.get_result()
            clip.start = new_start
            clip.end = new_end
            self._refresh_timeline()
            self._log(f"片段 {row} 更新: [{new_start}s, {new_end if new_end > 0 else 'end'})")
            self._mark_dirty()

    def _on_clip_context_menu(self, row: int, screen_pos):
        """右键片段弹菜单：倍速 / 删除。"""
        if not (0 <= row < len(self.project.clips)):
            return
        clip = self.project.clips[row]
        menu = QMenu(self)
        # 倍速子菜单
        speed_menu = menu.addMenu("倍速")
        for s in [0.5, 1.0, 1.5, 2.0]:
            act = speed_menu.addAction(f"{s}x")
            act.triggered.connect(lambda _, sp=s: self._set_clip_speed(row, sp))
        menu.addSeparator()
        act_del = menu.addAction("删除此片段")
        act_del.triggered.connect(lambda: self._delete_clip(row))
        menu.exec(screen_pos)

    def _set_clip_speed(self, row: int, speed: float):
        if 0 <= row < len(self.project.clips):
            self.project.clips[row].speed = speed
            self._refresh_timeline()
            self._log(f"片段 {row} 倍速 → {speed}x")
            self._mark_dirty()

    def _delete_clip(self, row: int):
        if 0 <= row < len(self.project.clips):
            del self.project.clips[row]
            self._refresh_timeline()
            self._update_src_counts()
            self._log(f"删除片段 {row}")
            self._mark_dirty()

    def _delete_selected_clip(self):
        """时间轴上没 selectedItems API 的简单版：删最后一个。"""
        if self.project.clips:
            self._delete_clip(len(self.project.clips) - 1)

    def _sync_project_from_table(self):
        """把 GUI 控件值同步到 project（clips 来自时间轴，这里只同步非 clip 参数）。

        保留旧名字以最小化改动。Phase 2.1 之后 clips 由 TimelineView 直接维护。
        """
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

    def on_new_project(self):
        """新建项目：先检查当前 dirty 状态，让用户选择保存/丢弃/取消。"""
        if self._dirty:
            ret = QMessageBox.question(
                self, "未保存的修改",
                "当前项目有未保存的修改。新建项目前是否先保存？\n\n"
                "是 = 保存后新建\n"
                "否 = 不保存直接新建\n"
                "取消 = 不新建",
                QMessageBox.Yes | QMessageBox.No | QMessageBox.Cancel,
                QMessageBox.Yes,
            )
            if ret == QMessageBox.Cancel:
                return
            if ret == QMessageBox.Yes:
                if not self._save_project_interactive():
                    return  # 用户在保存对话框里取消了
        self.open_project(None)

    def on_open_project(self):
        """打开项目：先检查 dirty，再弹文件选择对话框。"""
        if self._dirty:
            ret = QMessageBox.question(
                self, "未保存的修改",
                "当前项目有未保存的修改。打开其他项目前是否先保存？\n\n"
                "是 = 保存后打开\n"
                "否 = 不保存直接打开\n"
                "取消 = 不打开",
                QMessageBox.Yes | QMessageBox.No | QMessageBox.Cancel,
                QMessageBox.Yes,
            )
            if ret == QMessageBox.Cancel:
                return
            if ret == QMessageBox.Yes:
                if not self._save_project_interactive():
                    return
        f, _ = QFileDialog.getOpenFileName(
            self, "打开项目", "",
            "video-combine 工程 (*.vcproj.json *.json);;所有文件 (*.*)"
        )
        if not f:
            return
        self.open_project(f)

    def open_project(self, path: Optional[str]):
        """真正的"载入/新建项目"入口。

        - path is None: 新建空项目
        - path is str:  从这个 path 加载
        """
        if path is not None:
            try:
                proj = load_project(path)
            except Exception as e:
                QMessageBox.critical(self, "加载失败", f"无法加载项目：\n{path}\n\n{e}")
                return
            self._load_project_to_ui(proj)
            self._project_path = path
            self._add_recent_project(path)
            self._log(f"工程已打开: {path}")
            self.status.showMessage(f"已打开: {path}", 3000)
        else:
            # 新建空项目
            self.project = Project()
            self._info_cache.clear()
            # 清空 UI
            self.src_table.blockSignals(True)
            try:
                self.src_table.setRowCount(0)
            finally:
                self.src_table.blockSignals(False)
            self.project.clips = []
            self._refresh_timeline()
            self._update_src_counts()
            self._clear_source_info()
            # 控件重置成默认
            self.cmb_transition.setCurrentText("fade")
            self.spn_trans_dur.setValue(0.5)
            self.chk_bgm.setChecked(False)
            self.edt_bgm_path.setText("")
            self.spn_bgm_vol.setValue(0.5)
            self.spn_bgm_fi.setValue(1.0)
            self.spn_bgm_fo.setValue(1.0)
            self.edt_out_path.setText("output.mp4")
            self.cmb_res.setCurrentText("1280x720")
            self.spn_fps.setValue(30)
            self.edt_bitrate.setText("8M")
            self._project_path = None
            self._log("已新建空项目")
            self.status.showMessage("新建空项目", 3000)
        self._clear_dirty()
        self._refresh_title()
        self._refresh_status_project()
        self._restore_splitter_sizes()

    def _add_recent_project(self, path: str):
        """把一个 path 加到最近项目（持久化 + 刷新菜单）。"""
        add_recent_project(path)
        self._rebuild_recent_menu()

    def _rebuild_recent_menu(self):
        """按 QSettings 里的最近列表重建"最近项目"子菜单。"""
        from gui_project_hub import load_recent_projects
        self.menu_recent.clear()
        items = load_recent_projects()
        if not items:
            empty = self.menu_recent.addAction("（暂无）")
            empty.setEnabled(False)
            return
        for d in items:
            path = d.get("path", "")
            name = d.get("name", Path(path).name)
            exists_mark = "" if Path(path).exists() else " ⚠"
            act = self.menu_recent.addAction(f"{name}{exists_mark}")
            act.setToolTip(path)
            act.triggered.connect(lambda checked=False, p=path: self._open_recent_path(p))
        self.menu_recent.addSeparator()
        clear = self.menu_recent.addAction("清空最近列表")
        clear.triggered.connect(self._clear_recent_projects)

    def _open_recent_path(self, path: str):
        if not Path(path).exists():
            QMessageBox.warning(self, "文件不存在", f"找不到项目文件：\n{path}")
            return
        if self._dirty:
            ret = QMessageBox.question(
                self, "未保存的修改",
                "当前项目有未保存的修改。打开其他项目前是否先保存？",
                QMessageBox.Yes | QMessageBox.No | QMessageBox.Cancel,
                QMessageBox.Yes,
            )
            if ret == QMessageBox.Cancel:
                return
            if ret == QMessageBox.Yes:
                if not self._save_project_interactive():
                    return
        self.open_project(path)

    def _clear_recent_projects(self):
        from gui_project_hub import save_recent_projects
        save_recent_projects([])
        self._rebuild_recent_menu()

    # 旧的"保存工程"按钮 / 菜单：仍保留"另存为"语义
    def on_save_project(self):
        self._sync_project_from_table()
        # 默认目录：当前工程所在目录（或上次保存目录）
        if self._project_path:
            start_dir = str(Path(self._project_path).parent)
        else:
            start_dir = ""
        f, _ = QFileDialog.getSaveFileName(
            self, "保存工程", start_dir,
            "video-combine 工程 (*.vcproj.json);;JSON (*.json)"
        )
        if not f:
            return
        if not Path(f).suffix:
            f += ".vcproj.json"
        try:
            save_project(self.project, f)
        except Exception as e:
            QMessageBox.critical(self, "保存失败", str(e))
            return
        self._project_path = f
        self._add_recent_project(f)
        self._clear_dirty()
        self._refresh_title()
        self._refresh_status_project()
        self._log(f"工程已保存: {f}")
        self.status.showMessage(f"已保存: {f}", 3000)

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
        # 片段表（时间轴）
        self._refresh_timeline()
        self._update_src_counts()
        # 详情区清空
        self._clear_source_info()
        # 重新应用搜索过滤（如果当前搜索词非空，新加的行要按它过滤）
        self._apply_src_filter(self.edt_src_search.text())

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
        # 加载完后比例有可能被挤压，恢复一下
        self._restore_splitter_sizes()

    # ---------- 渲染 ----------

    def on_export(self):
        """导出按钮：弹编码参数对话框 → 用户确认 → 写入 project.output → 调 on_render 渲染。"""
        self._sync_project_from_table()
        if not self.project.clips:
            QMessageBox.warning(self, "无视频", "请先添加至少一个视频")
            return
        # 取第一个源的宽高 / 帧率作为对话框的"原画"参考
        sw, sh, sfps = 0, 0, 0.0
        try:
            from pipeline import probe_video_info
            info = probe_video_info(self.project.clips[0].path)
            sw, sh = int(info.get("width", 0) or 0), int(info.get("height", 0) or 0)
            sfps = float(info.get("fps", 0.0) or 0.0)
        except Exception:
            pass
        dlg = ExportDialog(
            self.project.output,
            source_w=sw, source_h=sh, source_fps=sfps,
            parent=self,
        )
        if dlg.exec() == QDialog.Accepted:
            self.project.output = dlg.get_config()
            # 同步到参数面板（如果它有绑定）
            try:
                if hasattr(self, "spn_fps"):
                    self.spn_fps.setValue(self.project.output.fps)
                if hasattr(self, "edt_bitrate"):
                    self.edt_bitrate.setText(self.project.output.video_bitrate)
            except Exception:
                pass
            self._log(f"导出配置: {self.project.output}")
            self.on_render()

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
        self.btn_stop.setEnabled(True)
        self.progress.setValue(0)
        self.progress.setFormat("%p%  (00:00)")  # 重置进度条文字
        self.txt_log.clear()
        self._log(f"开始渲染 → {self.project.output.output_path}")
        self.status.showMessage("渲染中...")
        # 记录开始时间，渲染完成时算总耗时
        self._render_start_time = time.monotonic()

        # 共享 stop_event：用户点停止 → set → 渲染线程下一轮检查时 kill ffmpeg
        self._render_stop_event = threading.Event()
        self._render_worker = RenderWorker(self.project, stop_event=self._render_stop_event)
        self._render_worker.progress.connect(self._on_render_progress)
        self._render_worker.finished.connect(self._on_render_finished)
        self._render_worker.failed.connect(self._on_render_failed)
        self._render_worker.start()


    def _on_stop_render(self):
        """停止按钮：发信号给渲染线程，下一轮 ffmpeg 输出读取时会 kill 子进程。"""
        if self._render_stop_event and not self._render_stop_event.is_set():
            self._render_stop_event.set()
            self.btn_stop.setEnabled(False)
            self.btn_stop.setText("停止中…")
            self._log("停止请求已发送…")
            self.status.showMessage("正在停止…")

    # ---------- 底部面板折叠 ----------

    def _toggle_bottom_dock(self, checked: bool):
        """状态栏按钮：展开/收起底部面板（进度 / 日志 / 预览 / 源信息）。"""
        if checked:
            self.dock_bottom.show()
        else:
            self.dock_bottom.hide()

    def _on_bottom_dock_visibility_changed(self, visible: bool):
        """dock 自身被关闭时同步状态栏按钮的 checked 状态。"""
        if self._btn_toggle_bottom.isChecked() != visible:
            self._btn_toggle_bottom.blockSignals(True)
            self._btn_toggle_bottom.setChecked(visible)
            self._btn_toggle_bottom.blockSignals(False)

    def _on_render_progress(self, pct: float, msg: str):
        self.progress.setValue(int(pct * 100))
        # 算已耗时（从 on_render 启动时算起）
        elapsed = 0.0
        start = getattr(self, "_render_start_time", None)
        if start is not None:
            elapsed = time.monotonic() - start
        elapsed_str = self._format_duration(elapsed)
        # 进度条文字里也带上耗时（QProgressBar 的 setFormat 接受 %p = 百分比）
        self.progress.setFormat(f"%p%  (已耗时 {elapsed_str})")
        self._log(f"[{pct*100:5.1f}%] {msg}  (已耗时 {elapsed_str})")
        # 状态栏也带一下
        self.status.showMessage(f"渲染中... {pct*100:.1f}%  (已耗时 {elapsed_str})")

    def _on_render_finished(self, out_path: str):
        self.btn_render.setEnabled(True)
        self.btn_stop.setEnabled(False)
        self.btn_stop.setText("停止")
        self.progress.setValue(100)
        # 总耗时
        elapsed = 0.0
        start = getattr(self, "_render_start_time", None)
        if start is not None:
            elapsed = time.monotonic() - start
        elapsed_str = self._format_duration(elapsed)
        self.progress.setFormat(f"%p%  (总耗时 {elapsed_str})")
        # 文件大小
        size_str = "未知"
        try:
            size_bytes = Path(out_path).stat().st_size
            size_str = self._format_bytes(size_bytes)
        except OSError as e:
            size_str = f"获取失败: {e}"
        # log
        self._log(f"完成 → {out_path}")
        self._log(f"  总耗时: {elapsed_str}")
        self._log(f"  文件大小: {size_str}")
        # 自动 ffprobe 校验输出文件流情况（便于排查"没声音"之类问题）
        self._verify_output_streams(out_path)
        self.status.showMessage(
            f"完成: {out_path}  ·  耗时 {elapsed_str}  ·  {size_str}", 8000,
        )
        self._show_render_done_dialog(out_path, elapsed_str, size_str)

    def _verify_output_streams(self, out_path: str):
        """用 ffprobe 校验输出文件的音视频流情况，log 出来便于排查。"""
        import subprocess
        try:
            # 视频流
            v_r = subprocess.run(
                ["ffprobe", "-v", "error", "-select_streams", "v", "-show_entries",
                 "stream=codec_name,width,height,r_frame_rate", "-of", "csv=p=0", out_path],
                capture_output=True, text=True, timeout=10,
            )
            # 音频流
            a_r = subprocess.run(
                ["ffprobe", "-v", "error", "-select_streams", "a", "-show_entries",
                 "stream=codec_name,channels,channel_layout", "-of", "csv=p=0", out_path],
                capture_output=True, text=True, timeout=10,
            )
            v_info = v_r.stdout.strip() or "（无）"
            a_info = a_r.stdout.strip() or "（无）"
            self._log(f"  视频流: {v_info}")
            self._log(f"  音频流: {a_info}")
            if not a_r.stdout.strip():
                self._log("  ⚠ 输出文件没有音频流！可能源视频都没音，或 BGM 路径/启用问题")
        except FileNotFoundError:
            self._log("  (ffprobe 未找到，跳过流校验)")
        except Exception as e:
            self._log(f"  (流校验失败: {e})")

    def _on_render_failed(self, err: str):
        self.btn_render.setEnabled(True)
        self.btn_stop.setEnabled(False)
        self.btn_stop.setText("停止")
        self.progress.setValue(0)
        # 用户主动停止：弹信息弹窗（不是错误），且 reset 进度
        if "被用户停止" in err:
            self._log(f"已停止")
            self.status.showMessage("已停止", 5000)
            QMessageBox.information(self, "已停止", "渲染已停止。")
            return
        self._log(f"失败: {err}")
        self.status.showMessage("渲染失败", 5000)
        QMessageBox.critical(self, "渲染失败", err)

    # ---------- helpers ----------

    def _log(self, msg: str):
        self.txt_log.append(msg)

    @staticmethod
    def _format_duration(seconds: float) -> str:
        """把秒数格式化成 'MM:SS'（> 1 小时用 'H:MM:SS'）。"""
        s = max(0, int(seconds))
        h, rem = divmod(s, 3600)
        m, sec = divmod(rem, 60)
        if h > 0:
            return f"{h}:{m:02d}:{sec:02d}"
        return f"{m:02d}:{sec:02d}"

    @staticmethod
    def _format_bytes(n: int) -> str:
        """字节数 → '234.5 MB' / '1.20 GB'。"""
        size = float(n)
        for unit in ("B", "KB", "MB", "GB", "TB"):
            if size < 1024.0:
                if unit == "B":
                    return f"{int(size)} {unit}"
                return f"{size:.2f} {unit}"
            size /= 1024.0
        return f"{size:.2f} PB"

    def _show_render_done_dialog(self, out_path: str, elapsed_str: str, size_str: str):
        """渲染完成弹窗：路径 + 耗时 + 大小 + 三个动作按钮。"""
        from PySide6.QtWidgets import QMessageBox
        box = QMessageBox(self)
        box.setIcon(QMessageBox.Information)
        box.setWindowTitle("渲染完成")
        box.setText("视频已渲染完成")
        box.setInformativeText(
            f"路径: {out_path}\n"
            f"耗时: {elapsed_str}\n"
            f"大小: {size_str}"
        )
        # 三个自定义按钮
        btn_reveal = box.addButton("📂 在 Finder 中显示", QMessageBox.ActionRole)
        btn_copy = box.addButton("📋 复制路径", QMessageBox.ActionRole)
        box.addButton(QMessageBox.Ok)
        box.setDefaultButton(QMessageBox.Ok)
        box.exec()
        clicked = box.clickedButton()
        if clicked is btn_reveal:
            self._reveal_in_file_manager(out_path)
        elif clicked is btn_copy:
            QApplication.clipboard().setText(out_path)
            self.status.showMessage("已复制路径到剪贴板", 3000)


# ---------------- 入口 ----------------

def main():
    app = QApplication(sys.argv)
    app.setApplicationName("video-combine")
    app.setOrganizationName("videoCombine")
    win = MainWindow()
    # 先弹项目中心（新建/打开/最近）。用户取消 → 退出 app。
    # 父窗口设为 win 但 win 不显示，所以是"无主窗的模态"——选好后才 show 主窗口。
    hub = ProjectHubDialog(parent=win)
    if hub.exec() != QDialog.Accepted:
        sys.exit(0)
    path = hub.result_path()
    # 选完之后才把项目内容加载到 win，再 show
    win.open_project(path)
    win.show()
    sys.exit(app.exec())


if __name__ == "__main__":
    main()
