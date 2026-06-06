# video-combine

> 桌面视频切片拼接工具 — PySide6 + ffmpeg

把多个视频文件切片段、按顺序拼接、加转场和背景音乐，输出成单个 mp4。

## 功能特性

- 📁 **多视频素材管理** —— 统一素材库，支持搜索过滤、批量添加
- ✂️ **可视化时间轴** —— 拖拽片段调起止、调整顺序、双击选帧
- 🎬 **多种转场效果** —— 30+ 种 ffmpeg xfade 风格（fade / wipe / slide / cover / zoom / radial ...）
- 🎵 **背景音乐** —— BGM 自动循环 + 淡入淡出 + 音量调节
- 🚀 **macOS 硬件加速** —— 默认 h264_videotoolbox 导出（5-10x 加速）
- ⚡ **速度档预设** —— 速度优先 / 平衡 / 质量优先，一键切换编码参数
- 📦 **工程文件** —— 项目级保存/加载（`.vcproj.json`），最近列表，未保存提示
- 🖥 **全平台 GUI** —— macOS / Windows / Linux 原生窗口
- 📊 **实时进度** —— 渲染时显示耗时、ETA、文件大小

## 截图

（运行 `bash start.sh` 后自己看效果 😄）

## 快速开始

### 开发模式（需要 Python 3.12+ 和 ffmpeg）

```bash
# 1. 装 Python 依赖
uv sync

# 2. 装 ffmpeg
brew install ffmpeg          # macOS
sudo apt install ffmpeg      # Linux
choco install ffmpeg         # Windows

# 3. 跑
bash start.sh                # macOS / Linux
# 或：
.venv/bin/python main.py
```

### 打包成原生应用

```bash
./build.sh                   # macOS / Linux → 产 dist/video-combine.app
build.bat                    # Windows → 产 dist/video-combine/video-combine.exe
```

接收方**不需要装 Python 或 ffmpeg**，双击就能跑。详见 [BUILD.md](BUILD.md)。

## 使用流程

1. **新建/打开项目** —— 启动弹项目中心（新建 / 打开 / 最近）
2. **加视频素材** —— 拖进或点"📂 添加视频"（支持 mp4 / mov / mkv / avi ...）
3. **加片段** —— 选中源后点"⏮ 标起点 → ⏭ 标终点 → ➕ 添加到时间轴"，或用源播放器拖动选区
4. **调整顺序** —— 时间轴里拖片段换序、拖边缘改起止
5. **调参数** —— 右栏选转场类型 + 时长、配 BGM、设输出分辨率/帧率/码率
6. **导出** —— 点 `📤 导出视频…` 选路径 + 编码参数 + 速度档；完成后弹窗带"在 Finder 中显示"和"复制路径"按钮

## 项目结构

```
.
├── main.py                 # 入口
├── gui.py                  # 主窗口（三栏布局）
├── gui_timeline.py         # 时间轴视图
├── gui_source_player.py    # 源视频播放器
├── gui_frame_select.py     # 帧选择对话框
├── gui_export.py           # 导出对话框
├── gui_project_hub.py      # 项目中心
├── pipeline.py             # ffmpeg filter 构造
├── project.py              # 工程 save/load
├── video-combine.spec      # PyInstaller 打包配置
├── build.sh / build.bat    # 一键打包
├── BUILD.md                # 打包文档
└── pyproject.toml          # 依赖
```

## 技术栈

- **GUI**: PySide6 6.11+
- **视频处理**: ffmpeg (subprocess + filter_complex)
- **打包**: PyInstaller 6.10+
- **Python**: 3.12+

## 常见问题

### Q: 9 分钟 1080p 导出要多久？
默认 macOS VideoToolbox 硬解 + crf 22，约 30-60 秒；最快（⚡ 速度优先）可到 20-30 秒。

### Q: 音频和视频对不上？
如果用了转场（默认 0.5s），确保 pipeline.py 里的 `acrossfade` 链正常 —— 旧版本用 concat 会有漂移。

### Q: 我能加自己的转场吗？
[pipeline.py](pipeline.py) 里的 `TRANSITION_TYPES` 列表追加 ffmpeg xfade 支持的类型就行。

### Q: 打包的 .app 怎么分发给同事？
详见 [BUILD.md](BUILD.md#常见问题)。macOS 首次双击要右键"打开"放行；或者 `xattr -d com.apple.quarantine`。

## 贡献

欢迎提 Issue / PR。本项目是个人工具风格，主分支保持可工作状态就行。

## 许可

MIT License —— 见 [LICENSE](LICENSE)
