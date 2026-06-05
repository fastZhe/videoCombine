# video-combine 项目迁移文档

> 给接手这个项目的下一个 agent 看的一份"完整状态报告"。
> 读完应该能直接接着干 Phase 2。

---

## 1. 项目背景

**用户需求**：一个个人视频处理桌面工具，能做：
1. 选多个视频文件
2. 对每个视频切片（指定起止时间）+ 可选任意倍速
3. 把切片按顺序拼接，相邻之间加 **PPT 风格转场**（淡入淡出 / 滑动 / 覆盖等几何类）
4. 可选加 BGM（带淡入淡出；不选就用视频原声）
5. 保存"工程文件"（项目级配置）方便复用
6. 预览（**Phase 1 不做，Phase 2 再排**）

**用户场景**：经常要做这种操作，所以是个人生产力工具，不是 demo。

**工作目录**：`/Users/huangzhe/work/tmp/videoCombine`（macOS，darwin，Apple Silicon）

**技术栈拍板**：Python 3.12 + PySide6 6.11 + FFmpeg 7.1（macOS homebrew）

**为什么这个栈**（决策链，已和用户对齐过）：
- 桌面工具 → PySide6（Qt for Python）跨平台原生外观
- 视频处理 → 直接 subprocess 调 ffmpeg（不引 MoviePy/ffmpeg-python 之类）
- 理由：MoviePy 2022 后停更，xfade 支持差；ffmpeg-python 没必要，filter_complex 自己拼更直观

---

## 2. 用户拍板的关键决策（不要再问）

| # | 决策 | 用户选择 |
|---|---|---|
| 1 | 切片起点定义 | **拖时间轴 + 帧级选择**（要实现） |
| 2 | 加速范围 | **任意倍速**（0.1x ~ 10x） |
| 3 | 转场类型 | xfade 自带的 40 种几何/PPT 风格（fade/wipe/slide/cover/zoom/slice 等） |
| 4 | BGM | 可选，**默认用原声**；启用时支持淡入淡出 |
| 5 | 工程文件 | **要**（JSON 格式，扩展名 `.vcproj.json`） |
| 6 | 预览 | **要**（"生成预览"按钮方式，简单） |
| 7 | Phase 划分 | Phase 1 = 跑通核心（已完），Phase 2 = 时间轴拖拽 + 帧级选择 + 预览 |

**已删掉的方案**（备查）：
- ~~Python + MoviePy~~：年久失修
- ~~Electron + ffmpeg.wasm~~：包大、慢
- ~~QMediaPlayer 直播预览~~：遇冷门编码不播
- ~~A/B/C 三种预览方案的 A/B~~：选了 C（最简）

---

## 3. 当前 todo（迁移给新 agent 时直接接手）

### ✅ 已完成（Phase 1）
- [x] 初始化 Python 项目（uv 管的 venv + pyproject + 阿里源）
- [x] 装 PySide6 6.11.1
- [x] ffmpeg pipeline 核心（trim + 任意倍速 + xfade + BGM amix）
- [x] 工程文件 save/load（JSON）
- [x] 端到端测试跑通（无 BGM + 含 BGM 两个场景都过）
- [x] PySide6 GUI（视频列表 + 参数 + 生成 + 进度/日志）

### 🔄 当前正在进行
- [ ] 整理迁移文档 + 记 memory（**这条就是现在**）

### ⏳ 下一轮（Phase 2）
- [ ] 时间轴拖拽（每个视频一段，可拖起止 + 倍速）
- [ ] 帧级选择（拖滑块到大概位置 → 缩略图条精确选帧）
- [ ] 预览（"生成预览"按钮 → 后台 ffmpeg 5-10s 出低码率版 → QMediaPlayer 播）

---

## 4. 文件结构

```
/Users/huangzhe/work/tmp/videoCombine/
├── main.py                 # 入口：python main.py 启动 GUI
├── gui.py                  # PySide6 GUI（20K）
├── pipeline.py             # ffmpeg 核心（13K）—— **Phase 2 改这里会最多**
├── project.py              # 工程文件 save/load（3.5K）
├── __init__.py             # 包导出
├── test_e2e.py             # 端到端测试（已通过）
├── pyproject.toml          # 阿里源 + PySide6 依赖
├── .venv/                  # Python 3.12 + PySide6 6.11.1（uv 管）
└── .python-version         # uv 固定 3.12
```

### 各文件关键 API

**`pipeline.py`**：
- `Clip(path, start, end, speed)` — start/end 单位秒，end=0 表示到末尾
- `Transition(type, duration)` — type 是 xfade 名字，duration 秒
- `BGM(path, volume, fade_in, fade_out, enabled)` — enabled=False 用原声
- `OutputConfig(resolution, fps, video_bitrate, output_path)`
- `Project(clips, transition, bgm, output)` — 顶层容器
- `TRANSITION_TYPES` — 40 个 xfade 名字列表
- `probe_duration(path)` — 用 ffprobe 取时长
- `atempo_chain(speed)` — 构造 atempo filter 串（支持任意倍速，0.5-2.0 串联）
- `build_filter_complex(project)` — 返回 `(filter_complex_str, input_paths, total_dur)`
- `render(project, progress=None)` — 主入口，返回输出文件路径，progress 回调 `(pct 0-1, msg)`

**`project.py`**：
- `save_project(project, path)` / `load_project(path)` —— JSON 格式
- 工程文件 schema 在 `project_to_dict` / `project_from_dict`，新加字段要同步改这两处

**`gui.py`**：
- `MainWindow` —— 主窗口
- `RenderWorker` —— 后台线程跑 render，通过 Qt Signal 回调进度
- 关键回调：
  - `_append_clip_row(path, start, end, speed)` —— 表格加一行
  - `_sync_project_from_table()` —— 表格 → project（每次改完调一次）
  - `_load_project_to_ui(proj)` —— 工程文件 → UI
  - `on_render()` —— 启动后台渲染

**`test_e2e.py`**：
- 跑这个能验证 pipeline 正确性（不依赖 GUI）：`.venv/bin/python test_e2e.py`
- 三个测试：工程文件 round-trip、无 BGM 渲染、含 BGM 渲染

---

## 5. 启动方法

```bash
cd /Users/huangzhe/work/tmp/videoCombine

# GUI
.venv/bin/python main.py

# 端到端测试（不需要 GUI 也能跑）
.venv/bin/python test_e2e.py

# CLI 渲染（如果以后要加 pipeline.py 直接支持 JSON 工程）
.venv/bin/python pipeline.py <project.json> [output.mp4]
```

> ⚠️ **必须用 `.venv/bin/python`，不能用 `python` 或 `python3`**。当前 shell 默认 `python` 走的是 miniforge3，PySide6 装在 venv 里。

---

## 6. 关键设计选择

### 6.1 ffmpeg 调用方式

**用 subprocess + 单条 filter_complex 命令**，不用多 pass / 临时文件。
- N 个 clip → N 个 `-i` 输入 + 一个 `-filter_complex`
- filter_complex 内：每个 clip 独立处理 → xfade 视频链 → concat 音频链 → BGM amix
- 进度解析：从 ffmpeg stderr 抓 `time=HH:MM:SS.xx` 行

### 6.2 视频变速方案

- 视频：`setpts=PTS-STARTPTS,setpts=PTS/<speed>`（先重置时间戳再缩放）
- 音频：`atempo=<speed>`（单 filter 限 0.5-2.0，超出范围用 `atempo_chain` 串多个 atempo）
- 例：4x = `atempo=2.0,atempo=2.0`

### 6.3 转场 offset 计算

`offset` 是"第二个 clip 视频开始变到第一个 clip 的时刻"（从第一个 clip 开始算的秒数）。

对 N 个 clip：第 i 对 xfade 的 offset = `sum(durs[0..i-1]) - td * (i-1)`
其中 `durs[k]` 是第 k 个 clip 处理后实际时长（含变速），`td` 是转场时长。

### 6.4 BGM 处理

- BGM 单独作为额外输入（`-i bgm.mp3`）
- 链：`aloop → atrim 截到视频总长 → afade in → afade out → volume 调音量`
- 视频原声和 BGM 用 `amix=inputs=2:duration=first` 混合
- 视频总时长 < BGM 时长 → atrim 截断；视频总时长 > BGM 时长 → aloop 循环（注意 aloop 有 size 限制，给了 2e+09）

### 6.5 GUI 数据流

```
表格 / 控件 ── (改完触发 itemChanged) ──→ _sync_project_from_table()
                                              ↓
                                          self.project (内存)
                                              ↓
                                          on_render() ──→ RenderWorker
                                              ↓
                                          render(project) ──→ ffmpeg 子进程
                                              ↓
                                          Signal(progress/finished/failed) ──→ UI 更新
```

### 6.6 后台渲染

GUI 用 `threading.Thread` + Qt `Signal` 而不是 QThread 子类——更简单，跨平台稳定。

---

## 7. 已踩的坑（必读，下个 agent 不要再踩）

### 7.1 ffmpeg xfade 要求输入是 CFR（恒定帧率）
- **症状**：`Parsed_xfade N: The inputs needs to be a constant frame rate; current rate of 1/0 is invalid`
- **修法**：每个 clip 处理后**末尾加 `,fps=30`**（或其他固定帧率）
- **位置**：`pipeline.py:_clip_v_filter`

### 7.2 ffmpeg xfade 要求两端分辨率一致
- **症状**：`First input link main parameters (size 1280x720) do not match the corresponding second input link xfade parameters (size 1920x1080)`
- **修法**：每个 clip 处理时**强制 scale 到输出分辨率**（保持原始宽高比 + pad 黑边）
- **位置**：`pipeline.py:_clip_v_filter`，filter 形如：
  ```
  scale=W:H:force_original_aspect_ratio=decrease,pad=W:H:(ow-iw)/2:(oh-ih)/2,setsar=1
  ```

### 7.3 ffmpeg filter 串之间必须用 `;` 分隔
- **症状**：ffmpeg 退出码 234，stderr 没东西（吞了）
- **修法**：每个独立 filter 链末尾加 `;`（除最后一条 filter）
- **坑点**：bug 不会立即报，第 N 个 filter 才开始报
- **位置**：`pipeline.py:_build_no_bgm` 和 `_build_with_bgm` 里的 `parts.append(...);`

### 7.4 uv venv 默认不带 pip
- **症状**：`source .venv/bin/activate && pip install xxx` 实际装到了 miniforge3（PATH 优先级）
- **修法**：用 `VIRTUAL_ENV=/path/.venv uv pip install xxx` 或者 `uv add xxx`（用 pyproject 管依赖）
- **位置**：`pyproject.toml` 里有 `[[tool.uv.index]]` 配阿里源

### 7.5 PyPI 国内源
- 用清华源：`https://pypi.tuna.tsinghua.edu.cn/simple`
- 阿里源：`https://mirrors.aliyun.com/pypi/simple`（**PySide6 实际测下来阿里源更稳**）
- 配置方式：项目级写到 `pyproject.toml` 的 `[[tool.uv.index]]`；或 `~/.config/pip/pip.conf` 配 pip

### 7.6 PySide6 offscreen 平台做 smoke test
- `QT_QPA_PLATFORM=offscreen python xxx` —— 启动不弹窗，能验证 import / 构造 / 信号连接
- Cocoa 平台真实启动：`QT_QPA_PLATFORM=cocoa python xxx`（macOS），用 `QTimer.singleShot(ms, app.quit)` 限时退出
- 有 `propagateSizeHints` 警告是 offscreen 模式通病，忽略

### 7.7 macOS homebrew python 框架偶尔坏
- `/opt/homebrew/Cellar/python@3.13/.../Python.framework` 找不到 → 升 homebrew 后偶发
- **不要用 homebrew 的 python**，用 uv 自己管的（更可控）

---

## 8. Phase 2 设计建议

### 8.1 时间轴拖拽

**关键 widget**：自绘 QWidget，水平方向放每个 clip 的"片段"。

每个片段：
- 左边 handle 拖动起点
- 右边 handle 拖动终点
- 中间文本显示 `(start, end, speed)`
- 倍速用滑块或 spinbox

**数据同步**：
- 拖动时实时改 `self.project.clips[i]` 的 start/end
- 不要破坏当前 `_sync_project_from_table`（它是从表格读的，**时间轴和表格需要双向同步**）
- 建议：把"clip 列表数据"作为单一数据源，UI 控件都从它渲染，控件改完直接改数据源

**精度问题**：
- 鼠标拖动 = 像素 → 秒 转换
- 推荐用 `QPainter` 自绘 + `mousePressEvent` / `mouseMoveEvent`
- 也可用现成 QGraphicsView（更复杂但支持 zoom/pan）

### 8.2 帧级选择

**最简方案**（推荐）：
- 时间轴上点"选起点"按钮 → 后台 ffmpeg 抽附近 ±15 帧到图片 → 弹个缩略图条让用户点选
- 用 ffmpeg 命令：
  ```
  ffmpeg -ss <附近秒> -i <input> -vf "fps=1,scale=160:-1" -frames:v 31 thumbs_%02d.png
  ```
- 选完帧号 → `ffprobe` 算帧对应的精确 PTS → 写回 start/end

**复杂方案**：
- 实时 QMediaPlayer 播 + 拖动定位（遇冷门编码要兜底转码）

### 8.3 预览

按 Phase 1 拍板的方案 C：
- GUI 加"生成预览"按钮
- 点击 → 后台跑一次完整 ffmpeg（用低码率配置，比如 720p + 2M 码率）→ 完成后用 QMediaPlayer 播
- 不做实时拖动预览

**额外优化（可选）**：
- 增量渲染：维护"已处理片段缓存"，改完只重做受影响的部分
- 预渲染按钮：调 720p/2M 而不是 1080p/8M

---

## 9. 已知小问题（不阻塞，但未来要修）

1. `_swap_rows` 写得粗暴，cell widget 重设偶尔会闪烁
2. BGM 循环用 `aloop=loop=-1:size=2e+09`，实际可能 OOM 风险（极端长的视频）。先这样，等出问题再换成更稳的方案
3. GUI 没有撤销/重做，删错了要重新加
4. 转场时长 > clip 自身时长会出奇怪效果（xfade 行为未定义），GUI 没限制
5. 进度条只在 ffmpeg 跑起来后才更新，构造 filter_complex 那段时间（约 0.1s）没反馈

---

## 10. 上下文 / 备注

- 用户的偏好：拍板很果断（"C"、"好"），不啰嗦；别反复问"你看这样行不行"
- 用户语言：中文
- 用户暂时没说这个工具用在哪（剪 vlog / 做 demo / 其他），Phase 2 做时间轴时可能要问一下
- 我（Mavis）当前 session id：`mvs_dcfa1ec8d34b414881ad16897aaf3395`
- 用户 agent root：`mvs_82a61f7d4903b203cdf0279927aa`

---

**TL;DR 给新 agent**：
- 一切跑通，GUI 能用，e2e 测试过
- 看 `gui.py` 知道 UI 怎么组织，看 `pipeline.py` 知道 ffmpeg 怎么拼
- 改 GUI 时小步走，改完跑 `.venv/bin/python test_e2e.py` 验证不破坏 pipeline
- Phase 2 直接开始做时间轴就行，不用先问"怎么设计"（用户已经拍板了）
