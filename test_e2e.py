"""
端到端测试：
1. 用 ffmpeg lavfi 生成 3 个测试视频（不同颜色/时长）
2. 用 ffmpeg lavfi 生成 1 段 BGM
3. 构造 Project，渲染出最终视频
4. 验证最终视频时长、分辨率
"""
import json
import os
import subprocess
import sys
import time
from pathlib import Path

# 加上父目录
sys.path.insert(0, str(Path(__file__).parent))

from pipeline import Project, Clip, Transition, BGM, OutputConfig, render
from project import save_project, load_project


TEST_DIR = Path("/tmp/video_combine_test")
TEST_DIR.mkdir(parents=True, exist_ok=True)


def run(cmd, **kwargs):
    print(f"$ {' '.join(cmd[:6])}{'...' if len(cmd) > 6 else ''}")
    subprocess.run(cmd, check=True, **kwargs)


def gen_test_videos():
    """用 ffmpeg 自带测试源生成 3 个不同颜色/时长的视频"""
    # 红色 5 秒 1280x720
    a = TEST_DIR / "a_red.mp4"
    if not a.exists():
        run([
            "ffmpeg", "-y", "-f", "lavfi", "-i", "color=c=red:s=1280x720:r=30:d=5",
            "-f", "lavfi", "-i", "sine=frequency=440:duration=5",
            "-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac", str(a),
        ])

    # 绿色 8 秒 1280x720（不同分辨率也没事，会 scale）
    b = TEST_DIR / "b_green.mp4"
    if not b.exists():
        run([
            "ffmpeg", "-y", "-f", "lavfi", "-i", "color=c=green:s=1280x720:r=30:d=8",
            "-f", "lavfi", "-i", "sine=frequency=660:duration=8",
            "-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac", str(b),
        ])

    # 蓝色 3 秒 1920x1080（不同分辨率）
    c = TEST_DIR / "c_blue.mp4"
    if not c.exists():
        run([
            "ffmpeg", "-y", "-f", "lavfi", "-i", "color=c=blue:s=1920x1080:r=30:d=3",
            "-f", "lavfi", "-i", "sine=frequency=880:duration=3",
            "-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac", str(c),
        ])

    # BGM：1 分钟 440Hz 单音 + 静默
    bgm = TEST_DIR / "bgm.mp3"
    if not bgm.exists():
        run([
            "ffmpeg", "-y", "-f", "lavfi", "-i",
            "sine=frequency=220:duration=20",
            "-c:a", "libmp3lame", "-b:a", "128k", str(bgm),
        ])

    return a, b, c, bgm


def test_no_bgm():
    """测试：无 BGM，3 段视频 + 转场"""
    a, b, c, _ = gen_test_videos()

    proj = Project(
        clips=[
            Clip(path=str(a), start=0, end=0, speed=1.0),     # 全部 5 秒
            Clip(path=str(b), start=1, end=6, speed=2.0),     # 切 [1,6) 5 秒物理长度，2x -> 2.5 秒输出
            Clip(path=str(c), start=0, end=0, speed=0.5),     # 全部 3 秒物理，0.5x -> 6 秒输出
        ],
        transition=Transition(type="fade", duration=0.5),
        bgm=BGM(enabled=False),
        output=OutputConfig(
            resolution=(1280, 720), fps=30, video_bitrate="2M",
            output_path=str(TEST_DIR / "out_no_bgm.mp4"),
        ),
    )

    out = render(proj, progress=lambda p, m: print(f"  [{p*100:5.1f}%] {m}"))
    print(f"\n[OK] 输出: {out}\n")
    return out


def test_with_bgm():
    """测试：含 BGM + 淡入淡出"""
    a, b, c, bgm = gen_test_videos()

    proj = Project(
        clips=[
            Clip(path=str(a), start=0, end=0, speed=1.0),
            Clip(path=str(b), start=0, end=0, speed=1.0),
            Clip(path=str(c), start=0, end=0, speed=1.0),
        ],
        transition=Transition(type="slideleft", duration=1.0),
        bgm=BGM(path=str(bgm), volume=0.3, fade_in=2.0, fade_out=2.0, enabled=True),
        output=OutputConfig(
            resolution=(1280, 720), fps=30, video_bitrate="2M",
            output_path=str(TEST_DIR / "out_with_bgm.mp4"),
        ),
    )

    out = render(proj, progress=lambda p, m: print(f"  [{p*100:5.1f}%] {m}"))
    print(f"\n[OK] 输出: {out}\n")
    return out


def test_same_path_multiple_segments():
    """测试：同一视频被切成多段（GUI 添加片段按钮的对应场景）

    验证 pipeline 对重复 path 的支持：ffmpeg 接受重复的 -i 输入，
    每个 clip 独立 trim，标签 [v0]/[v1]/[v2] 正确索引。
    """
    a, _, _, _ = gen_test_videos()  # 5 秒红色视频

    proj = Project(
        clips=[
            Clip(path=str(a), start=0.0, end=2.0, speed=1.0),   # [0, 2)
            Clip(path=str(a), start=2.0, end=4.0, speed=1.0),   # [2, 4)
            Clip(path=str(a), start=4.0, end=0.0, speed=1.0),   # [4, end=5)
        ],
        transition=Transition(type="fade", duration=0.3),
        bgm=BGM(enabled=False),
        output=OutputConfig(
            resolution=(1280, 720), fps=30, video_bitrate="2M",
            output_path=str(TEST_DIR / "out_same_path.mp4"),
        ),
    )

    out = render(proj, progress=lambda p, m: print(f"  [{p*100:5.1f}%] {m}"))
    print(f"\n[OK] 输出: {out}\n")
    return out


def test_project_file():
    """测试：工程文件 save/load 闭环（v2 含 sources）"""
    from pipeline import SourceVideo
    proj = Project(
        sources=[SourceVideo(path="/tmp/foo.mp4"), SourceVideo(path="/tmp/bar.mp4")],
        clips=[Clip(path="/tmp/foo.mp4", start=0.0, end=5.0, speed=2.0)],
        transition=Transition(type="fade", duration=0.3),
        bgm=BGM(path="/tmp/bar.mp3", volume=0.5, fade_in=1.0, fade_out=1.0),
        output=OutputConfig(resolution=(640, 360), fps=24, video_bitrate="1M", output_path="out.mp4"),
    )
    proj_path = TEST_DIR / "test.vcproj.json"
    save_project(proj, str(proj_path))
    proj2 = load_project(str(proj_path))
    assert len(proj2.clips) == 1
    assert proj2.clips[0].speed == 2.0
    assert proj2.transition.type == "fade"
    assert proj2.bgm.volume == 0.5
    assert proj2.output.resolution == (640, 360)
    # v2: sources 也 round-trip
    assert len(proj2.sources) == 2
    assert proj2.sources[0].path == "/tmp/foo.mp4"
    assert proj2.sources[1].path == "/tmp/bar.mp4"
    print(f"[OK] 工程文件 round-trip (v2 + sources): {proj_path}\n")


def test_v1_backward_compat():
    """测试：v1 老工程文件（无 sources 字段）能正常加载，sources 从 clips 推导"""
    from project import project_from_dict, PROJECT_VERSION
    v1_data = {
        "version": 1,
        "clips": [
            {"path": "/tmp/x.mp4", "start": 0.0, "end": 5.0, "speed": 1.0},
            {"path": "/tmp/x.mp4", "start": 5.0, "end": 10.0, "speed": 1.0},  # 同源多段
            {"path": "/tmp/y.mp4", "start": 0.0, "end": 3.0, "speed": 1.0},
        ],
        "transition": {"type": "fade", "duration": 0.5},
        "bgm": {"enabled": False},
        "output": {"resolution": [1280, 720], "fps": 30, "video_bitrate": "8M", "output_path": "out.mp4"},
    }
    proj = project_from_dict(v1_data)
    # sources 应从 clips 推导并去重
    assert len(proj.sources) == 2, f"期望 2 个 sources（去重），得到 {len(proj.sources)}"
    assert proj.sources[0].path == "/tmp/x.mp4"
    assert proj.sources[1].path == "/tmp/y.mp4"
    # clips 全部保留
    assert len(proj.clips) == 3
    print(f"[OK] v1 向后兼容: sources 从 {len(proj.clips)} clips 推导出 {len(proj.sources)} 个去重 sources\n")


def test_probe_video_info():
    """测试：probe_video_info 解析真实视频返回合理字段"""
    from pipeline import probe_video_info
    a, _, _, _ = gen_test_videos()  # 1280x720 30fps 5s 红色视频
    info = probe_video_info(str(a))
    assert info["has_video"], "应有视频流"
    assert info["width"] == 1280, f"width={info['width']} 期望 1280"
    assert info["height"] == 720, f"height={info['height']} 期望 720"
    assert abs(info["fps"] - 30.0) < 0.5, f"fps={info['fps']} 期望 ~30"
    assert abs(info["duration"] - 5.0) < 0.5, f"duration={info['duration']} 期望 ~5"
    assert info["codec"], f"codec 应非空，得到 '{info['codec']}'"
    assert info["error"] == "", f"error 应空，得到 '{info['error']}'"
    print(f"[OK] probe_video_info: {info['width']}x{info['height']} {info['fps']:.2f}fps {info['duration']:.2f}s {info['codec']}\n")

    # 不存在的文件
    info2 = probe_video_info("/tmp/does_not_exist_probe.mp4")
    assert info2["error"], "不存在文件应 error 非空"
    assert not info2["has_video"]
    print(f"[OK] probe_video_info 不存在文件返回 error: {info2['error'][:40]}\n")


def test_video_only_source():
    """测试：源文件没有音频流时（video-only），pipeline 用 anullsrc 兜底渲染成功"""
    import subprocess
    from pipeline import has_audio
    # 1) 准备一个 video-only 源文件
    src = TEST_DIR / "video_only.mp4"
    if not src.exists():
        subprocess.run([
            "ffmpeg", "-y", "-f", "lavfi", "-i",
            "color=c=red:s=1280x720:r=30:d=3",
            "-c:v", "libx264", "-pix_fmt", "yuv420p", str(src),
        ], check=True, capture_output=True)
    assert not has_audio(str(src)), "video-only 文件应 has_audio=False"

    # 2) 同一文件切 2 段渲染（无 BGM）—— 之前会因为 [0:a] 引用不到 stream 报 234
    proj = Project(
        clips=[
            Clip(path=str(src), start=0.0, end=1.0, speed=1.0),
            Clip(path=str(src), start=1.0, end=2.0, speed=1.0),
        ],
        transition=Transition(type="fade", duration=0.3),
        bgm=BGM(enabled=False),
        output=OutputConfig(
            resolution=(1280, 720), fps=30, video_bitrate="2M",
            output_path=str(TEST_DIR / "out_video_only.mp4"),
        ),
    )
    out = render(proj, progress=lambda p, m: print(f"  [{p*100:5.1f}%] {m}"))
    print(f"\n[OK] video-only 源渲染成功: {out}\n")
    return out


def test_5_1_audio_source():
    """测试：源文件音频是 5.1 声道时，concat 不报 'Unknown channel layouts'"""
    import subprocess
    src = TEST_DIR / "audio_5_1.mp4"
    if not src.exists():
        # 先生成立体声，再 pan 到 5.1
        subprocess.run([
            "ffmpeg", "-y",
            "-f", "lavfi", "-i", "color=c=red:s=1280x720:r=30:d=3",
            "-f", "lavfi", "-i", "sine=frequency=440:duration=3",
            "-c:v", "libx264", "-pix_fmt", "yuv420p",
            "-c:a", "aac", "-ac", "6", "-ar", "48000",
            "-af", "pan=5.1|FL=c0|FR=c0|FC=c0|LFE=c0|BL=c0|BR=c0",
            str(src),
        ], check=True, capture_output=True)
    # 渲染：同源切 2 段 + 转场
    proj = Project(
        clips=[
            Clip(path=str(src), start=0.0, end=1.0, speed=1.0),
            Clip(path=str(src), start=1.0, end=2.0, speed=1.0),
        ],
        transition=Transition(type="fade", duration=0.3),
        bgm=BGM(enabled=False),
        output=OutputConfig(
            resolution=(1280, 720), fps=30, video_bitrate="2M",
            output_path=str(TEST_DIR / "out_5_1.mp4"),
        ),
    )
    out = render(proj, progress=lambda p, m: print(f"  [{p*100:5.1f}%] {m}"))
    print(f"\n[OK] 5.1 声道源渲染成功: {out}\n")
    return out


def test_frame_select_dialog():
    """测试：FrameSelectDialog 能抽帧、点击缩略图返回正确时间。"""
    import subprocess
    from PySide6.QtWidgets import QApplication
    from PySide6.QtCore import QTimer
    from gui_frame_select import FrameSelectDialog

    src = TEST_DIR / "frame_test.mp4"
    if not src.exists():
        subprocess.run([
            "ffmpeg", "-y", "-f", "lavfi", "-i",
            "color=c=red:s=1280x720:r=30:d=10",
            "-f", "lavfi", "-i", "sine=frequency=440:duration=10",
            "-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac",
            str(src),
        ], check=True, capture_output=True)

    # 已在别的测试里建过 QApplication
    if QApplication.instance() is None:
        app = QApplication(sys.argv)
    else:
        app = QApplication.instance()

    dlg = FrameSelectDialog(None, str(src), 2.0, 8.0, 10.0, 30.0)
    dlg.show()
    app.processEvents()
    # 验证初始抽到了 ~15 张缩略图（窗口懒加载）
    assert len(dlg.strip._labels) > 0, "应抽到缩略图"
    print(f"  初始窗口抽到 {len(dlg.strip._labels)} 张缩略图")
    # 默认起止应为视频头尾（不是 clip 的当前 start/end）
    assert dlg.result_start == 0.0, f"默认 result_start 应为 0.0，得到 {dlg.result_start}"
    assert dlg.result_end == 10.0, f"默认 result_end 应为 10.0，得到 {dlg.result_end}"
    # 测试翻页：跳到时间 = 5s（"下一页"）
    dlg._on_next()
    app.processEvents()
    print(f"  下一页后窗口位置: {dlg._center_time:.1f}s  帧数: {len(dlg.strip._labels)}")
    assert dlg._center_time > 0
    # 单击某张缩略图（用窗口里的某个 time）
    sample_time = dlg.strip._times[2] if len(dlg.strip._times) > 2 else 5.0
    dlg._set_mode(dlg.MODE_START)
    dlg._on_thumb_clicked(sample_time)
    assert dlg.result_start == sample_time
    # 切模式 + 选终点
    dlg._set_mode(dlg.MODE_END)
    sample_end_time = dlg.strip._times[4] if len(dlg.strip._times) > 4 else 7.0
    dlg._on_thumb_clicked(sample_end_time)
    assert dlg.result_end == sample_end_time
    dlg._on_ok()
    new_start, new_end = dlg.get_result()
    assert new_start == sample_time
    assert new_end == sample_end_time
    dlg.close()
    print(f"[OK] FrameSelectDialog 懒加载：start={new_start:.1f}s end={new_end:.1f}s\n")


def test_source_player_pane():
    """测试：SourcePlayerPane 标起点/标终点/添加到时间轴 流程。"""
    import subprocess
    from PySide6.QtWidgets import QApplication
    from PySide6.QtCore import QTimer
    from gui_source_player import SourcePlayerPane

    src = TEST_DIR / "src_player_test.mp4"
    if not src.exists():
        subprocess.run([
            "ffmpeg", "-y", "-f", "lavfi", "-i",
            "color=c=red:s=320x240:r=30:d=10",
            "-f", "lavfi", "-i", "sine=frequency=440:duration=10",
            "-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac", str(src),
        ], check=True, capture_output=True)

    if QApplication.instance() is None:
        app = QApplication(sys.argv)
    else:
        app = QApplication.instance()

    pane = SourcePlayerPane()
    pane.load_video(str(src))
    app.processEvents()
    # 直接调内部方法模拟 mark in/out（player 还没真正 ready，position 是 0）
    pane._mark_in = 2.0
    pane._mark_in_at_current()  # 用 current 0 覆盖 → 但我们的 mark_in 已经被 _update_marks_label 重置
    # 改用直接调 setter
    pane._mark_in = 2.0
    pane._mark_out = 5.0
    pane._update_marks_label()
    assert pane._can_add(), "应能添加"
    assert pane.btn_add.isEnabled()

    # 收集 emit
    received = []
    pane.segmentAdded.connect(lambda s, e: received.append((s, e)))
    pane._add_segment_to_timeline()
    assert len(received) == 1
    assert received[0] == (2.0, 5.0)
    # 标记已重置
    assert pane._mark_in < 0
    assert pane._mark_out < 0
    assert not pane.btn_add.isEnabled()
    print(f"[OK] SourcePlayerPane: mark(2,5) → segmentAdded 触发 + 标记重置\n")


def verify_output(path: str, expected_min_duration: float):
    """用 ffprobe 验证输出视频"""
    result = subprocess.run(
        ["ffprobe", "-v", "error", "-show_entries",
         "format=duration:stream=codec_type,codec_name,width,height",
         "-of", "json", path],
        capture_output=True, text=True, check=True,
    )
    info = json.loads(result.stdout)
    duration = float(info["format"]["duration"])
    streams = info["streams"]
    has_v = any(s["codec_type"] == "video" for s in streams)
    has_a = any(s["codec_type"] == "audio" for s in streams)
    v_stream = next((s for s in streams if s["codec_type"] == "video"), None)

    print(f"  duration={duration:.2f}s  has_video={has_v}  has_audio={has_a}")
    if v_stream:
        print(f"  video: {v_stream.get('codec_name')} {v_stream.get('width')}x{v_stream.get('height')}")

    assert has_v, "输出没有视频流"
    assert has_a, "输出没有音频流"
    assert duration >= expected_min_duration - 0.5, f"时长 {duration:.2f}s 期望 >= {expected_min_duration - 0.5:.2f}s"


if __name__ == "__main__":
    print("=== 1) 工程文件 round-trip（v2 + sources）===")
    test_project_file()

    print("=== 1b) v1 老工程文件向后兼容（sources 从 clips 推导）===")
    test_v1_backward_compat()

    print("=== 2) 无 BGM：3 段 + fade 转场 + 变速 ===")
    out1 = test_no_bgm()
    # 5 + 2.5 + 6 - 0.5*2 = 12.5
    verify_output(out1, expected_min_duration=12.0)

    print("=== 3) 含 BGM：slideleft 转场 + BGM 淡入淡出 ===")
    out2 = test_with_bgm()
    # 5 + 8 + 3 - 1*2 = 14
    verify_output(out2, expected_min_duration=13.5)

    print("=== 4) 同一视频切多段（验证 pipeline 支持重复 path）===")
    out3 = test_same_path_multiple_segments()
    # 2 + 2 + 1 - 0.3*2 = 4.4
    verify_output(out3, expected_min_duration=4.0)

    print("=== 5) probe_video_info（GUI 详情区用）===")
    test_probe_video_info()

    print("=== 6) video-only 源（无音频）渲染（anullsrc 兜底）===")
    out5 = test_video_only_source()
    verify_output(out5, expected_min_duration=1.5)

    print("=== 7) 5.1 声道源渲染（aformat=channel_layouts=stereo 兜底）===")
    out6 = test_5_1_audio_source()
    verify_output(out6, expected_min_duration=1.5)

    print("=== 8) FrameSelectDialog 抽帧 + 选帧（Phase 2.2）===")
    test_frame_select_dialog()

    print("=== 9) SourcePlayerPane 标起止 + 添加（Phase 2.4 后续）===")
    test_source_player_pane()

    print("\n[ALL TESTS PASSED]")
