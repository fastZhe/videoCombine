"""
项目中心对话框

启动 app 时弹出，让用户选择：
  - 新建空项目
  - 打开已有项目
  - 从最近项目列表里挑一个
  - 退出

最近项目用 QSettings 持久化（写到 ~/Library/Preferences/com.videoCombine.videoCombine.plist）。
"""
from __future__ import annotations

import json
from pathlib import Path
from typing import List, Optional

from PySide6.QtCore import Qt, QSettings, Signal
from PySide6.QtWidgets import (
    QDialog,
    QFileDialog,
    QHBoxLayout,
    QLabel,
    QListWidget,
    QListWidgetItem,
    QMessageBox,
    QPushButton,
    QVBoxLayout,
    QWidget,
)


# QSettings 的 org / app 标识：决定 plist 文件名（macOS 上是
# ~/Library/Preferences/com.videoCombine.videoCombine.plist）
SETTINGS_ORG = "videoCombine"
SETTINGS_APP = "videoCombine"
RECENT_KEY = "recentProjects"
MAX_RECENT = 8


def load_recent_projects() -> List[dict]:
    """从 QSettings 读最近项目列表。每项形如 {"path": str, "name": str, "last_opened": iso}。

    读不到 / 解析失败 → 返回空列表。
    """
    s = QSettings(SETTINGS_ORG, SETTINGS_APP)
    raw = s.value(RECENT_KEY, "")
    if not raw:
        return []
    try:
        data = json.loads(raw)
        if isinstance(data, list):
            # 过滤掉 path 已不存在的
            return [d for d in data if isinstance(d, dict) and d.get("path")]
        return []
    except (json.JSONDecodeError, TypeError):
        return []


def save_recent_projects(items: List[dict]) -> None:
    """把最近项目列表写回 QSettings。"""
    s = QSettings(SETTINGS_ORG, SETTINGS_APP)
    s.setValue(RECENT_KEY, json.dumps(items, ensure_ascii=False))


def add_recent_project(path: str) -> List[dict]:
    """把一个 path 加到最近项目队首（去重 / 截到 MAX_RECENT），持久化，返回新列表。"""
    items = load_recent_projects()
    # 去重
    items = [d for d in items if d.get("path") != path]
    # 队首
    new_item = {
        "path": path,
        "name": Path(path).name,
        "last_opened": _now_iso(),
    }
    items.insert(0, new_item)
    items = items[:MAX_RECENT]
    save_recent_projects(items)
    return items


def _now_iso() -> str:
    """返回本地时间 ISO 字符串（避免引入 datetime 依赖）。"""
    from datetime import datetime
    return datetime.now().astimezone().isoformat(timespec="seconds")


class ProjectHubDialog(QDialog):
    """启动时弹出的项目中心。

    用户选好之后通过 accepted_with_path 信号发路径出去：
      - None  = 新建空项目
      - str   = 打开这个 path

    也支持直接 exec() 后读 result_path()。
    """
    accepted_with_path = Signal(object)  # str | None

    def __init__(self, parent: Optional[QWidget] = None):
        super().__init__(parent)
        self.setWindowTitle("video-combine — 项目中心")
        self.setModal(True)
        self.setMinimumSize(560, 460)
        self._result_path: Optional[str] = "__cancelled__"  # 用哨兵区分"未选"和"选新建(None)"
        self._build_ui()
        self._refresh_recent()

    # ---------- UI ----------

    def _build_ui(self):
        v = QVBoxLayout(self)
        v.setContentsMargins(28, 24, 28, 24)
        v.setSpacing(14)

        # 标题
        title = QLabel("video-combine")
        title.setStyleSheet("font-size: 22px; font-weight: bold; color: #222;")
        v.addWidget(title)

        sub = QLabel("选择或新建一个项目开始")
        sub.setStyleSheet("font-size: 13px; color: #666; margin-bottom: 8px;")
        v.addWidget(sub)

        # 大按钮：新建 / 打开
        btn_row = QHBoxLayout()
        btn_row.setSpacing(12)
        self.btn_new = QPushButton("📄  新建空项目")
        self.btn_new.setMinimumHeight(56)
        self.btn_new.setStyleSheet(
            "QPushButton { font-size: 14px; font-weight: bold;"
            " background-color: #1976d2; color: white; border-radius: 6px; }"
            "QPushButton:hover { background-color: #1565c0; }"
        )
        self.btn_new.clicked.connect(self._on_new)
        btn_row.addWidget(self.btn_new)

        self.btn_open = QPushButton("📂  打开已有项目…")
        self.btn_open.setMinimumHeight(56)
        self.btn_open.setStyleSheet(
            "QPushButton { font-size: 14px; font-weight: bold;"
            " background-color: #455a64; color: white; border-radius: 6px; }"
            "QPushButton:hover { background-color: #37474f; }"
        )
        self.btn_open.clicked.connect(self._on_open)
        btn_row.addWidget(self.btn_open)
        v.addLayout(btn_row)

        # 最近项目
        recent_label = QLabel("最近项目")
        recent_label.setStyleSheet("font-weight: bold; margin-top: 8px;")
        v.addWidget(recent_label)

        self.lst_recent = QListWidget()
        self.lst_recent.setStyleSheet(
            "QListWidget { border: 1px solid #ccc; border-radius: 4px;"
            " background-color: #fafafa; }"
            "QListWidget::item { padding: 8px 10px; }"
            "QListWidget::item:hover { background-color: #e3f2fd; }"
            "QListWidget::item:selected { background-color: #1976d2; color: white; }"
        )
        self.lst_recent.itemDoubleClicked.connect(self._on_recent_activated)
        v.addWidget(self.lst_recent, 1)

        # 最近项目的操作行
        rec_btn_row = QHBoxLayout()
        rec_btn_row.setSpacing(8)
        self.btn_recent_open = QPushButton("打开选中")
        self.btn_recent_open.clicked.connect(self._on_recent_open_clicked)
        rec_btn_row.addWidget(self.btn_recent_open)
        self.btn_recent_remove = QPushButton("从列表移除")
        self.btn_recent_remove.clicked.connect(self._on_recent_remove_clicked)
        rec_btn_row.addWidget(self.btn_recent_remove)
        rec_btn_row.addStretch()
        v.addLayout(rec_btn_row)

        # 底部：退出
        bottom = QHBoxLayout()
        bottom.addStretch()
        self.btn_quit = QPushButton("退出")
        self.btn_quit.clicked.connect(self.reject)
        bottom.addWidget(self.btn_quit)
        v.addLayout(bottom)

    # ---------- 最近项目刷新 ----------

    def _refresh_recent(self):
        self.lst_recent.clear()
        items = load_recent_projects()
        if not items:
            placeholder = QListWidgetItem("（暂无最近项目）")
            placeholder.setFlags(Qt.NoItemFlags)  # 不可选
            placeholder.setForeground(Qt.gray)
            self.lst_recent.addItem(placeholder)
            self.btn_recent_open.setEnabled(False)
            self.btn_recent_remove.setEnabled(False)
            return
        self.btn_recent_open.setEnabled(True)
        self.btn_recent_remove.setEnabled(True)
        for d in items:
            path = d.get("path", "")
            name = d.get("name", Path(path).name)
            last = d.get("last_opened", "")
            exists = "✓ " if Path(path).exists() else "⚠ "
            it = QListWidgetItem(f"{exists}{name}   —   {last}")
            it.setData(Qt.UserRole, path)
            it.setToolTip(path)
            if not Path(path).exists():
                it.setForeground(Qt.gray)
            self.lst_recent.addItem(it)

    # ---------- 槽 ----------

    def _on_new(self):
        self._result_path = None
        self.accepted_with_path.emit(None)
        self.accept()

    def _on_open(self):
        f, _ = QFileDialog.getOpenFileName(
            self, "打开项目", "",
            "video-combine 工程 (*.vcproj.json *.json);;所有文件 (*.*)"
        )
        if not f:
            return
        self._result_path = f
        self.accepted_with_path.emit(f)
        self.accept()

    def _on_recent_activated(self, item: QListWidgetItem):
        path = item.data(Qt.UserRole)
        if not path:
            return
        if not Path(path).exists():
            QMessageBox.warning(
                self, "文件不存在",
                f"找不到该项目文件：\n{path}\n\n可能已被移动或删除。",
            )
            return
        self._result_path = path
        self.accepted_with_path.emit(path)
        self.accept()

    def _on_recent_open_clicked(self):
        item = self.lst_recent.currentItem()
        if item:
            self._on_recent_activated(item)

    def _on_recent_remove_clicked(self):
        item = self.lst_recent.currentItem()
        if not item:
            return
        path = item.data(Qt.UserRole)
        if not path:
            return
        items = [d for d in load_recent_projects() if d.get("path") != path]
        save_recent_projects(items)
        self._refresh_recent()

    # ---------- 结果 ----------

    def result_path(self) -> Optional[str]:
        """返回用户选择结果。

        - None        = 新建空项目
        - str (path)  = 打开此 path
        - "__cancelled__"  = 用户点了取消 / 退出（用 accept()/reject() 区分）
        """
        return self._result_path
