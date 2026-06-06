"""
ffmpeg pipeline 核心

负责：trim + 变速 + xfade 转场 + BGM 混音 + 进度回调

数据流：
  N 个输入视频
  -> 每个 clip: trim + setpts(变速) + atempo(音频变速)
  -> 视频链: xfade 串接
  -> 音频链: concat 串接 (Phase 1 简单方案；可改 acrossfade)
  -> BGM: afade 淡入淡出 + amix 混入
  -> 输出 mp4
"""
from __future__ import annotations

import json
import re
import shutil
import subprocess
import sys
import threading
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Dict, List, Optional, Tuple


# ffmpeg xfade 支持的几何/PPT 风格转场
TRANSITION_TYPES: List[str] = [
    # 淡入淡出
    "fade", "fadeblack", "fadewhite", "wipetl", "wipetr", "wipebl", "wipebr",
    # 线性擦除
    "wipeleft", "wiperight", "wipeup", "wipedown",
    # 滑动
    "slideleft", "slideright", "slideup", "slidedown",
    # 覆盖
    "coverleft", "coverright", "coverup", "coverdown",
    # 揭开
    "revealleft", "revealright", "revealup", "revealdown",
    # 缩放
    "zoomleft", "zoomright",
    # 切片
    "hlslice", "hrslice", "vuslice", "vdslice",
    # 形状
    "circlecrop", "rectcrop", "circleopen", "circleclose",
    "hlwind", "hrwind", "vuwind", "vdwind",
    "dissolve", "pixelize", "radial",
]


@dataclass
class SourceVideo:
    """原始视频素材（GUI 用作"素材库"）。

    pipeline 不依赖这个概念——`Clip.path` 仍是绝对路径，渲染时直接用 path。
    这里只是给 GUI 一层"源视频"抽象，让"加素材"和"切片段"两个动作解耦。
    """
    path: str                   # 原始视频的绝对路径


@dataclass
class Clip:
    path: str
    start: float = 0.0          # 秒；起始时间
    end: float = 0.0            # 秒；结束时间；0 = 取到末尾
    speed: float = 1.0          # 倍速；> 0；范围 0.1 ~ 10.0


@dataclass
class Transition:
    type: str = "fade"
    duration: float = 0.5        # 秒；每个相邻对之间的转场时长


@dataclass
class BGM:
    path: Optional[str] = None
    volume: float = 0.5          # 0.0 ~ 1.0
    fade_in: float = 1.0         # 秒
    fade_out: float = 1.0        # 秒
    enabled: bool = True         # False = 用原声


@dataclass
class OutputConfig:
    """输出配置。

    - 视频编码：
      - codec: 'libx264' / 'libx265' / 'h264_videotoolbox' / 'hevc_videotoolbox' / 'libsvtav1' / 'copy'
      - preset: 'ultrafast' / 'fast' / 'medium' / 'slow' / 'veryfast' ...  硬件编码器忽略
      - rate_mode: 'bitrate'（按 -b:v 走）或 'crf'（按 -crf 走，CRF 模式质量更稳）
      - crf: 0~51；18~28 是常用区间，越小质量越高
    - 音频编码：
      - audio_codec: 'aac' / 'mp3' / 'flac' / 'copy'
      - audio_bitrate: '128k' / '192k' / '320k'
    - 像素：pix_fmt（默认 yuv420p 兼容性最好）
    - 容器优化：faststart（mp4 边下边播；非 mp4 自动忽略）
    """
    # 容器与路径
    output_path: str = "output.mp4"
    # 视频
    resolution: Tuple[int, int] = (1920, 1080)
    fps: int = 30
    video_codec: str = "libx264"
    preset: str = "medium"
    rate_mode: str = "bitrate"        # 'bitrate' | 'crf'
    video_bitrate: str = "8M"         # rate_mode='bitrate' 时使用
    crf: int = 20                     # rate_mode='crf' 时使用
    pix_fmt: str = "yuv420p"
    # 音频
    audio_codec: str = "aac"
    audio_bitrate: str = "192k"
    # 容器
    faststart: bool = True


@dataclass
class Project:
    sources: List[SourceVideo] = field(default_factory=list)
    clips: List[Clip] = field(default_factory=list)
    transition: Transition = field(default_factory=Transition)
    bgm: BGM = field(default_factory=BGM)
    output: OutputConfig = field(default_factory=OutputConfig)


# ----------------------------- ffmpeg 工具函数 -----------------------------

def find_ffmpeg() -> str:
    """定位 ffmpeg / ffprobe 可执行文件。

    查找顺序：
      1. 系统 PATH（开发模式：`brew install ffmpeg` 之后）
      2. PyInstaller bundle 里的 ffmpeg-bin/ 子目录（打包后的 .app / .exe）
    """
    ffmpeg = shutil.which("ffmpeg")
    ffprobe = shutil.which("ffprobe")
    if ffmpeg and ffprobe:
        return ffmpeg, ffprobe
    # PyInstaller 打包后：sys._MEIPASS 指向 bundle 根；ffmpeg-bin/ 里放着 ffmpeg/ffprobe
    meipass = getattr(sys, "_MEIPASS", None)
    if meipass:
        bin_dir = Path(meipass) / "ffmpeg-bin"
        exe_ext = ".exe" if sys.platform.startswith("win") else ""
        ffmpeg_p = bin_dir / f"ffmpeg{exe_ext}"
        ffprobe_p = bin_dir / f"ffprobe{exe_ext}"
        if ffmpeg_p.exists() and ffprobe_p.exists():
            # 某些场景（macOS bundle 内的子进程）需要可执行权限；这里 chmod 一下保险
            try:
                ffmpeg_p.chmod(0o755)
                ffprobe_p.chmod(0o755)
            except Exception:
                pass
            return str(ffmpeg_p), str(ffprobe_p)
    if not ffmpeg:
        raise RuntimeError(
            "找不到 ffmpeg。开发模式请 `brew install ffmpeg`；"
            "打包后的应用应自带 ffmpeg（在 ffmpeg-bin/ 子目录），请检查 bundle 是否完整。"
        )
    if not ffprobe:
        raise RuntimeError("找不到 ffprobe（ffmpeg 同源）")
    return ffmpeg, ffprobe


def probe_duration(path: str) -> float:
    """用 ffprobe 取视频时长（秒）"""
    _, ffprobe = find_ffmpeg()
    result = subprocess.run(
        [ffprobe, "-v", "error", "-show_entries", "format=duration",
         "-of", "default=noprint_wrappers=1:nokey=1", path],
        capture_output=True, text=True, check=True,
    )
    return float(result.stdout.strip())


def has_audio(path: str) -> bool:
    """用 ffprobe 检查视频文件是否含有音频流。无音频的源需要用 anullsrc 兜底。"""
    _, ffprobe = find_ffmpeg()
    try:
        result = subprocess.run(
            [ffprobe, "-v", "error", "-select_streams", "a",
             "-show_entries", "stream=codec_type",
             "-of", "default=noprint_wrappers=1:nokey=1", path],
            capture_output=True, text=True, check=True,
        )
        return bool(result.stdout.strip())
    except Exception:
        return False


def _parse_frame_rate(rate_str: str) -> float:
    """把 ffprobe 的 "30000/1001" 形式解析为 float fps。失败返回 0.0。"""
    try:
        if "/" in rate_str:
            num, den = rate_str.split("/", 1)
            den_f = float(den)
            return float(num) / den_f if den_f != 0 else 0.0
        return float(rate_str)
    except (ValueError, ZeroDivisionError):
        return 0.0


def probe_video_info(path: str) -> dict:
    """用 ffprobe 取视频文件的元信息。

    返回字典字段：
      - duration: float（秒；可能为 0.0）
      - width: int（视频流宽度；无视频流时 0）
      - height: int（视频流高度；无视频流时 0）
      - fps: float（avg_frame_rate；无视频流时 0.0）
      - codec: str（如 "h264"；无视频流时 ""）
      - has_video: bool
      - error: str（成功时为空字符串；失败时为错误信息）

    抛异常时不抛——把错误塞进 `error` 字段，方便 GUI 显示"—"。
    """
    info: dict = {
        "duration": 0.0,
        "width": 0,
        "height": 0,
        "fps": 0.0,
        "codec": "",
        "has_video": False,
        "error": "",
    }
    try:
        _, ffprobe = find_ffmpeg()
        result = subprocess.run(
            [ffprobe, "-v", "error",
             "-show_entries",
             "format=duration:stream=codec_type,codec_name,width,height,avg_frame_rate",
             "-select_streams", "v:0",
             "-of", "json", path],
            capture_output=True, text=True, check=True,
        )
        data = json.loads(result.stdout)
        # format.duration
        if "format" in data and "duration" in data["format"]:
            try:
                info["duration"] = float(data["format"]["duration"])
            except (ValueError, TypeError):
                pass
        # video stream
        streams = data.get("streams", [])
        if streams:
            s = streams[0]
            info["has_video"] = True
            info["width"] = int(s.get("width", 0) or 0)
            info["height"] = int(s.get("height", 0) or 0)
            info["codec"] = s.get("codec_name", "") or ""
            info["fps"] = _parse_frame_rate(s.get("avg_frame_rate", "0/1"))
    except FileNotFoundError as e:
        info["error"] = f"文件不存在: {e}"
    except subprocess.CalledProcessError as e:
        info["error"] = f"ffprobe 失败: {e.stderr.strip()[:100] if e.stderr else '未知错误'}"
    except Exception as e:
        info["error"] = f"探测失败: {e}"
    return info


def atempo_chain(speed: float) -> str:
    """构造 atempo filter 链。

    atempo 单 filter 限 0.5~2.0；超出范围需串联。
    例：4.0  -> atempo=2.0,atempo=2.0
       0.25 -> atempo=0.5,atempo=0.5
    """
    if speed <= 0:
        raise ValueError(f"speed 必须 > 0，得到 {speed}")
    if abs(speed - 1.0) < 1e-6:
        return "atempo=1.0"

    parts: List[str] = []
    remaining = speed
    # 处理 > 2.0：分解为 2.0 * 2.0 * ...
    while remaining > 2.0 + 1e-6:
        parts.append("atempo=2.0")
        remaining /= 2.0
    # 处理 < 0.5：分解为 0.5 * 0.5 * ...
    while remaining < 0.5 - 1e-6:
        parts.append("atempo=0.5")
        remaining /= 0.5
    parts.append(f"atempo={remaining:.4f}")
    return ",".join(parts)


def trim_durations(project: Project) -> List[float]:
    """计算每个 clip 处理后（变速后）的实际输出时长（秒）"""
    durations: List[float] = []
    for clip in project.clips:
        if clip.end > 0:
            d = clip.end - clip.start
        else:
            d = probe_duration(clip.path) - clip.start
        if d <= 0:
            raise ValueError(f"Clip 切片长度 <= 0: {clip.path} start={clip.start} end={clip.end}")
        durations.append(d / clip.speed)
    return durations


# ----------------------------- 构造 filter_complex -----------------------------

def _clip_v_filter(clip: Clip, target_w: int, target_h: int, target_fps: int) -> str:
    """单 clip 视频处理：trim + 变速 + 重置时间戳 + 统一分辨率 + 强制 CFR

    配合 render() 的 input seek (`-ss <clip.start>` before `-i`)：input 已经在
    clip.start 位置了，所以 trim 用相对时间 0..(end-start) 来裁出这一段。
    这样长视频里晚的片段不会因为 trim filter 而从头解码整个源文件。
    """
    if clip.end > 0:
        dur = max(0.0, clip.end - clip.start)
        trim = f"trim=start=0:end={dur:.4f},setpts=PTS-STARTPTS"
    else:
        # end=0 = 到末尾
        trim = f"trim=start=0,setpts=PTS-STARTPTS"
    setpts = f"setpts=PTS/{clip.speed}"
    # 统一分辨率（xfade 要求）+ SAR + CFR
    scale = f"scale={target_w}:{target_h}:force_original_aspect_ratio=decrease,pad={target_w}:{target_h}:(ow-iw)/2:(oh-ih)/2,setsar=1,fps={target_fps}"
    return f"{trim},{setpts},{scale}"


def _clip_a_filter(clip: Clip) -> str:
    """单 clip 音频处理：atrim + atempo + aresample + aformat

    强制每个 clip 音频统一到 stereo / 44100 Hz：
      - stereo：避免 5.1 环绕声源让 concat 报 "Unknown channel layouts"
      - 44100 Hz：acrossfade 链要求相邻输入采样率一致；不统一会拒绝工作
        或产生 sample drift（直接体现为 A/V 不同步）

    配合 render() 的 input seek：atrim 用相对时间 0..(end-start)。
    """
    if clip.end > 0:
        dur = max(0.0, clip.end - clip.start)
        trim = f"atrim=start=0:end={dur:.4f},asetpts=PTS-STARTPTS"
    else:
        trim = f"atrim=start=0,asetpts=PTS-STARTPTS"
    return (
        f"{trim},{atempo_chain(clip.speed)}"
        f",aresample=44100,aformat=sample_fmts=fltp:channel_layouts=stereo"
    )


def _build_no_bgm(
    project: Project,
    durs: List[float],
) -> Tuple[str, List[str], float]:
    """不含 BGM 的 filter_complex 构造"""
    n = len(project.clips)
    td = max(0.0, project.transition.duration)
    tt = project.transition.type
    input_paths = [c.path for c in project.clips]
    tw, th = project.output.resolution
    tf = project.output.fps
    parts: List[str] = []

    # 0) 探测每个 source 是否有音频（无音频的用 anullsrc 兜底）
    audio_status = {p: has_audio(p) for p in set(c.path for c in project.clips)}

    # 1) 每个 clip 处理
    for i, clip in enumerate(project.clips):
        parts.append(f"[{i}:v]{_clip_v_filter(clip, tw, th, tf)}[v{i}];")
        if audio_status[clip.path]:
            parts.append(f"[{i}:a]{_clip_a_filter(clip)}[a{i}];")
        else:
            # 源文件没音频，用 anullsrc 生成静默音轨代替（atrim 时长与视频段匹配）
            parts.append(
                f"anullsrc=cl=stereo:r=44100,{_clip_a_filter(clip)}[a{i}];"
            )

    # 2) 视频 xfade（每个 filter 串必须以 ; 结尾）
    if n == 1:
        parts.append("[v0]format=yuv420p[vout];")
    else:
        prev = "v0"
        offset = durs[0] - td
        for i in range(1, n):
            cur = f"v{i}"
            out_lbl = "vout" if i == n - 1 else f"vx{i}"
            parts.append(
                f"[{prev}][{cur}]xfade=transition={tt}:duration={td}:offset={offset:.4f}[{out_lbl}];"
            )
            if i < n - 1:
                offset = offset + durs[i] - td
            prev = out_lbl

    # 3) 音频 acrossfade 链：必须与视频 xfade 长度匹配！
    # 视频用 xfade 串接时每对相邻 overlap `td` 秒 → 视频总长 = sum(durs) - td*(N-1)。
    # 旧实现用 concat → 音频总长 = sum(durs)，比视频长 td*(N-1) 秒。
    # 10 段 + 0.5s 转场 → 4.5s 漂移，越往后越明显。
    # 改用 acrossfade 链（c1/c2=tri 对应视频的 fade linear）让音频同样 overlap `td`。
    if n == 1:
        # 单片段：直接 pass-through
        parts.append("[a0]aresample=44100[aout];")
    else:
        prev = "a0"
        for i in range(1, n):
            cur = f"a{i}"
            out_lbl = "aout" if i == n - 1 else f"ax{i}"
            parts.append(
                f"[{prev}][{cur}]acrossfade=d={td}:c1=tri:c2=tri[{out_lbl}];"
            )
            prev = out_lbl

    total_dur = durs[0] + sum(durs[1:]) - td * (n - 1)
    return "".join(parts), input_paths, total_dur


def build_filter_complex(project: Project) -> Tuple[str, List[str], float]:
    """构造 ffmpeg filter_complex。

    返回 (filter_complex_str, input_paths, total_duration_sec)
    始终走 _build_no_bgm 或 _build_with_bgm，内部决策。
    """
    n = len(project.clips)
    if n == 0:
        raise ValueError("项目里没有任何 clip")

    durs = trim_durations(project)
    use_bgm = (
        project.bgm.enabled
        and project.bgm.path
        and Path(project.bgm.path).exists()
    )

    if use_bgm:
        # 先算 total_dur
        td = max(0.0, project.transition.duration)
        total_dur = durs[0] + sum(durs[1:]) - td * (n - 1)
        return _build_with_bgm(
            project, durs, total_dur,
            [c.path for c in project.clips] + [project.bgm.path],
        )
    return _build_no_bgm(project, durs)


def _build_with_bgm(
    project: Project,
    durs: List[float],
    total_dur: float,
    input_paths: List[str],
) -> Tuple[str, List[str], float]:
    """含 BGM 的完整 filter_complex 构造（独立函数，避免上面嵌套的混乱）"""
    n = len(project.clips)
    td = max(0.0, project.transition.duration)
    tt = project.transition.type
    tw, th = project.output.resolution
    tf = project.output.fps

    parts: List[str] = []

    # 0) 探测每个 source 是否有音频（无音频的用 anullsrc 兜底）
    audio_status = {p: has_audio(p) for p in set(c.path for c in project.clips)}

    # 1) 每个 clip 处理
    for i, clip in enumerate(project.clips):
        parts.append(f"[{i}:v]{_clip_v_filter(clip, tw, th, tf)}[v{i}];")
        if audio_status[clip.path]:
            parts.append(f"[{i}:a]{_clip_a_filter(clip)}[a{i}];")
        else:
            parts.append(
                f"anullsrc=cl=stereo:r=44100,{_clip_a_filter(clip)}[a{i}];"
            )

    # 2) 视频 xfade（每个 filter 串必须以 ; 结尾）
    if n == 1:
        # 重新 label
        parts.append(f"[0:v]format=yuv420p[vout];")
    else:
        prev = "v0"
        offset = durs[0] - td
        for i in range(1, n):
            cur = f"v{i}"
            out_lbl = f"vx{i}" if i < n - 1 else "vout"
            parts.append(
                f"[{prev}][{cur}]xfade=transition={tt}:duration={td}:offset={offset:.4f}[{out_lbl}];"
            )
            if i < n - 1:
                offset = offset + durs[i] - td
            prev = out_lbl

    # 3) 音频 acrossfade 链 -> [a_pre]
    # 配套视频 xfade：每对 overlap `td` 秒；否则音频比视频长 td*(N-1) 导致 A/V 漂移。
    if n == 1:
        parts.append("[a0]aresample=44100[a_pre];")
    else:
        prev = "a0"
        for i in range(1, n):
            cur = f"a{i}"
            out_lbl = "a_pre" if i == n - 1 else f"ax{i}"
            parts.append(
                f"[{prev}][{cur}]acrossfade=d={td}:c1=tri:c2=tri[{out_lbl}];"
            )
            prev = out_lbl

    # 4) BGM 处理
    bgm_idx = n
    parts.append(
        f"[{bgm_idx}:a]"
        f"aloop=loop=-1:size=2e+09,"
        f"atrim=0:{total_dur:.4f},"
        f"asetpts=PTS-STARTPTS,"
        f"afade=t=in:st=0:d={max(0.0, project.bgm.fade_in)},"
        f"afade=t=out:st={max(0.0, total_dur - project.bgm.fade_out):.4f}:d={max(0.0, project.bgm.fade_out)},"
        f"volume={project.bgm.volume}"
        f"[bgm];"
    )

    # 5) 混合 [a_pre] + [bgm] -> [aout_mixed]
    parts.append(
        f"[a_pre][bgm]amix=inputs=2:duration=first:dropout_transition=0[aout_mixed]"
    )

    return "".join(parts), input_paths, total_dur


# ----------------------------- 渲染主入口 -----------------------------

ProgressCB = Callable[[float, str], None]


def render(
    project: Project,
    progress: Optional[ProgressCB] = None,
    stop_event: Optional[threading.Event] = None,
) -> str:
    """主入口：渲染整个项目，返回输出文件路径。

    stop_event: threading.Event；被设置时，render 会尽快 kill ffmpeg 子进程并 raise
    RuntimeError("渲染被用户停止")。可选。
    """
    ffmpeg, _ = find_ffmpeg()

    # 0) 启动时检查 stop（如果用户在命令还没拼完时点了停止）
    if stop_event and stop_event.is_set():
        raise RuntimeError("渲染被用户停止")
    ffmpeg, _ = find_ffmpeg()

    # 1) 校验
    if not project.clips:
        raise ValueError("项目里没有任何 clip")
    for clip in project.clips:
        if not Path(clip.path).exists():
            raise FileNotFoundError(f"找不到视频: {clip.path}")

    # 2) 构造 filter_complex
    if (
        project.bgm.enabled
        and project.bgm.path
        and Path(project.bgm.path).exists()
    ):
        durs = trim_durations(project)
        # 重算 total_dur
        n = len(project.clips)
        td = max(0.0, project.transition.duration)
        total_dur = durs[0] + sum(durs[1:]) - td * (n - 1)
        filter_complex, input_paths, total_dur = _build_with_bgm(
            project, durs, total_dur,
            [c.path for c in project.clips] + [project.bgm.path],
        )
    else:
        filter_complex, input_paths, total_dur = build_filter_complex(project)

    # 3) 准备输出路径
    out_path = Path(project.output.output_path).expanduser().resolve()
    out_path.parent.mkdir(parents=True, exist_ok=True)

    # 4) 拼装 ffmpeg 命令
    cmd: List[str] = [ffmpeg, "-y", "-hide_banner", "-loglevel", "info"]
    # 每个 input 前面加 `-ss <最早用到的时间>`，避免从头解码整个源文件
    # （对长视频里晚的片段尤其重要，比如 start=3525 时不加 -ss 就要解码 58 分钟才到）
    for inp_idx, inp in enumerate(input_paths):
        ss_time = 0.0
        # 找这个 input 对应的 clip（按 input_idx 顺序，input_paths 顺序与 clips 顺序一致）
        if inp_idx < len(project.clips):
            ss_time = max(0.0, project.clips[inp_idx].start)
        if ss_time > 0:
            cmd += ["-ss", f"{ss_time:.3f}"]
        cmd += ["-i", inp]
    cmd += [
        "-filter_complex", filter_complex,
        "-map", "[vout]",
        "-map", "[aout_mixed]" if (
            project.bgm.enabled and project.bgm.path
            and Path(project.bgm.path).exists()
        ) else "[aout]",
    ]
    # 视频编码器
    vcodec = project.output.video_codec
    cmd += ["-c:v", vcodec]
    # 硬件编码器（videotoolbox / nvenc / qsv / vaapi）不读 -preset
    _HW_CODECS = (
        "h264_videotoolbox", "hevc_videotoolbox",
        "h264_nvenc", "hevc_nvenc",
        "h264_qsv", "hevc_qsv",
        "h264_vaapi", "hevc_vaapi",
    )
    if vcodec not in _HW_CODECS and vcodec != "copy":
        cmd += ["-preset", project.output.preset]
    # 码率 / CRF
    if project.output.rate_mode == "crf" and vcodec != "copy":
        cmd += ["-crf", str(int(project.output.crf))]
    else:
        cmd += ["-b:v", project.output.video_bitrate]
    # 像素格式（copy 不设）
    if vcodec != "copy":
        cmd += ["-pix_fmt", project.output.pix_fmt]
    cmd += ["-r", str(project.output.fps)]
    # 音频编码器
    cmd += ["-c:a", project.output.audio_codec]
    if project.output.audio_codec != "copy":
        cmd += ["-b:a", project.output.audio_bitrate]
    # faststart 仅 mp4 生效
    if project.output.faststart and str(out_path).lower().endswith(".mp4"):
        cmd += ["-movflags", "+faststart"]
    cmd += [str(out_path)]

    if progress:
        progress(0.0, f"开始渲染 → {out_path}")
        progress(0.0, f"命令: {' '.join(cmd[:6])} ... ({len(cmd)} args)")
        # 调试用：把完整 filter_complex 打出来（234 错误时直接看）
        progress(0.0, f"filter_complex: {filter_complex}")

    # 5) 执行 + 解析进度
    time_re = re.compile(r"time=(\d+):(\d+):(\d+\.\d+)")
    last_pct = -1.0
    proc = subprocess.Popen(
        cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, bufsize=1
    )
    # 收集 stderr 行（错误时全部 dump 出来）
    captured_lines: list = []
    try:
        for line in proc.stdout:  # type: ignore[union-attr]
            captured_lines.append(line)
            # 检查停止事件
            if stop_event and stop_event.is_set():
                proc.kill()
                proc.wait()
                if progress:
                    progress(0.0, "停止请求已发送，正在终止 ffmpeg...")
                raise RuntimeError("渲染被用户停止")
            m = time_re.search(line)
            if m and total_dur > 0:
                h, mm, ss = m.groups()
                cur = int(h) * 3600 + int(mm) * 60 + float(ss)
                pct = min(1.0, cur / total_dur)
                if pct - last_pct >= 0.02 or pct >= 1.0:
                    last_pct = pct
                    if progress:
                        progress(pct, f"渲染中... {pct*100:.1f}%")
        ret = proc.wait()
    except KeyboardInterrupt:
        proc.kill()
        raise

    if ret != 0:
        # 失败时把 ffmpeg 的关键错误信息塞进异常（filtergraph / codec / io 错误等）
        tail = "".join(captured_lines[-30:])  # 留最后 30 行（错误通常在末尾）
        raise RuntimeError(f"ffmpeg 退出码 {ret}，渲染失败\nffmpeg 输出（末尾）:\n{tail}")

    if progress:
        progress(1.0, f"完成 → {out_path}")
    return str(out_path)


# ----------------------------- CLI 入口（方便调试） -----------------------------

def _cli():
    """命令行入口：python pipeline.py <project.json> [output.mp4]"""
    import json
    from project import load_project

    if len(sys.argv) < 2:
        print("usage: python pipeline.py <project.json> [output.mp4]")
        sys.exit(1)
    proj_path = sys.argv[1]
    project = load_project(proj_path)
    if len(sys.argv) >= 3:
        project.output.output_path = sys.argv[2]

    def cb(pct, msg):
        print(f"[{pct*100:5.1f}%] {msg}", flush=True)

    render(project, progress=cb)


if __name__ == "__main__":
    _cli()
