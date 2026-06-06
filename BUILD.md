# 打包成 native 应用

用 **PyInstaller** 把 video-combine 打包成可分发的原生应用，接收方**无需安装 Python 或 ffmpeg**。

## 产物

| 平台 | 产物 | 大小（约） |
|---|---|---|
| macOS | `dist/video-combine.app` | 80-150 MB |
| Windows | `dist/video-combine/video-combine.exe` | 80-150 MB |
| Linux | `dist/video-combine/video-combine` | 80-150 MB |

## 一键打包

```bash
# macOS / Linux
./build.sh

# Windows
build.bat
```

首次打包会装 PyInstaller + 拉一堆 PySide6 依赖，**约 1-3 分钟**。之后再打包只要 10-30 秒（增量）。

## 核心原理

1. **ffmpeg/ffprobe 不是 Python 包** → 在 `video-combine.spec` 的 `datas` 里手动 bundle 进去
2. **运行时定位** → `pipeline.find_ffmpeg()` 先查系统 PATH，找不到就去 `sys._MEIPASS/ffmpeg-bin/` 找
3. **PySide6 多媒体** → `hiddenimports` 显式列 `PySide6.QtMultimedia` + `PySide6.QtMultimediaWidgets`

## 手动打包（调试用）

```bash
# 1. 装依赖
uv sync --group dev

# 2. 跑 spec
.venv/bin/pyinstaller video-combine.spec --noconfirm

# 3. 清产物
.venv/bin/pyinstaller video-combine.spec --noconfirm --clean
```

## 常见问题

### Q: macOS 提示"无法打开，因为来自身份不明的开发者"
第一次双击 `.app` 时会弹这个。两种解法：
- 右键 → 打开 → 弹窗里再点"打开"（一次性放行）
- 或终端：`xattr -d com.apple.quarantine /path/to/video-combine.app`

### Q: macOS 启动后秒退
先看 crash log：`~/Library/Logs/DiagnosticReports/video-combine*.ips`。
最常见原因：ffmpeg/ffprobe 没正确 bundle。检查：
```bash
ls -la dist/video-combine.app/Contents/Resources/ffmpeg-bin/
# 应该看到 ffmpeg 和 ffprobe 两个文件
```

### Q: 启动慢（2-3 秒才出界面）
PyInstaller 启动时要解压 archive 到临时目录，**这是正常行为**。要更快启动可以换 Nuitka，但配置复杂得多。

### Q: Windows 杀软误报
PyInstaller 的 bootloader 偶尔被启发式扫描误判为木马。**code-sign** 能解决（用 `signtool` 签名）。个人内部分发可以加杀软白名单。

### Q: 体积太大（150 MB+）
PySide6 本身就 80+ MB，PyInstaller 又不解耦。优化手段：
- `pip install pyside6-essentials` 而不是 `pyside6`（去掉 webengine / 3d 等用不到的模块）
- 用 UPX 压缩（spec 里 `upx=True`；但可能触发杀软误报）
- 换 Nuitka（重新写 spec，工作量大）

### Q: 怎么加图标？
1. 准备图标文件：
   - macOS: `.icns`（用 `iconutil` 从 `.iconset` 转换）
   - Windows: `.ico`（用 GIMP / ImageMagick 转）
2. 编辑 `video-combine.spec`：
   ```python
   # macOS
   app = BUNDLE(coll, ..., icon='assets/icon.icns')
   # Windows
   exe = EXE(..., icon='assets/icon.ico')
   ```

### Q: 怎么分发给同事？
- **macOS**: 把 `.app` 压成 zip / dmg；首次启动右键"打开"
- **Windows**: 把 `dist/video-combine/` 整个目录压成 zip；或者用 NSIS / Inno Setup 打成单 exe 安装包
- **Linux**: tar.gz 整个目录；或者用 AppImage（需要 `linuxdeploy` 工具链）

## 想要更"正式"的打包？

如果以后想正式分发（带自动更新、签名、商店发布），可以考虑：

| 工具 | 优势 | 学习成本 |
|---|---|---|
| **Nuitka** | 启动快、运行快、签名后误报少 | 中（要重写 spec） |
| **Briefcase** (BeeWare) | 一键产出 .app / .msi / .deb / .dmg | 低（但 PySide6 支持还在完善） |
| **Tauri** | 用 Rust + Web 前端；包最小（5-10 MB） | 高（要重写 UI） |

短中期**PyInstaller 完全够用**。
