"""
工程文件 save/load（JSON 格式）

文件结构（v2）：
{
  "version": 2,
  "sources": [ { "path": "/abs/a.mp4" }, ... ],
  "output": { "resolution": [1920, 1080], "fps": 30, "video_bitrate": "8M", "output_path": "..." },
  "transition": { "type": "fade", "duration": 0.5 },
  "bgm": { "path": null, "volume": 0.5, "fade_in": 1.0, "fade_out": 1.0, "enabled": true },
  "clips": [
    { "path": "/abs/a.mp4", "start": 0.0, "end": 10.0, "speed": 1.0 },
    ...
  ]
}

v1 老文件无 `sources` 字段，load 时从 clips 推导（按 path 去重）。
"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Dict, List

from pipeline import Project, SourceVideo, Clip, Transition, BGM, OutputConfig


PROJECT_VERSION = 2


def _source_to_dict(s: SourceVideo) -> Dict[str, Any]:
    return {"path": s.path}


def _source_from_dict(d: Dict[str, Any]) -> SourceVideo:
    return SourceVideo(path=d["path"])


def _clip_to_dict(c: Clip) -> Dict[str, Any]:
    return {
        "path": c.path,
        "start": c.start,
        "end": c.end,
        "speed": c.speed,
    }


def _clip_from_dict(d: Dict[str, Any]) -> Clip:
    return Clip(
        path=d["path"],
        start=float(d.get("start", 0.0)),
        end=float(d.get("end", 0.0)),
        speed=float(d.get("speed", 1.0)),
    )


def _transition_to_dict(t: Transition) -> Dict[str, Any]:
    return {"type": t.type, "duration": t.duration}


def _transition_from_dict(d: Dict[str, Any]) -> Transition:
    return Transition(
        type=d.get("type", "fade"),
        duration=float(d.get("duration", 0.5)),
    )


def _bgm_to_dict(b: BGM) -> Dict[str, Any]:
    return {
        "path": b.path,
        "volume": b.volume,
        "fade_in": b.fade_in,
        "fade_out": b.fade_out,
        "enabled": b.enabled,
    }


def _bgm_from_dict(d: Dict[str, Any]) -> BGM:
    return BGM(
        path=d.get("path"),
        volume=float(d.get("volume", 0.5)),
        fade_in=float(d.get("fade_in", 1.0)),
        fade_out=float(d.get("fade_out", 1.0)),
        enabled=bool(d.get("enabled", True)),
    )


def _output_to_dict(o: OutputConfig) -> Dict[str, Any]:
    return {
        "resolution": list(o.resolution),
        "fps": o.fps,
        "video_bitrate": o.video_bitrate,
        "output_path": o.output_path,
    }


def _output_from_dict(d: Dict[str, Any]) -> OutputConfig:
    res = d.get("resolution", [1920, 1080])
    return OutputConfig(
        resolution=(int(res[0]), int(res[1])),
        fps=int(d.get("fps", 30)),
        video_bitrate=d.get("video_bitrate", "8M"),
        output_path=d.get("output_path", "output.mp4"),
    )


def project_to_dict(p: Project) -> Dict[str, Any]:
    return {
        "version": PROJECT_VERSION,
        "sources": [_source_to_dict(s) for s in p.sources],
        "output": _output_to_dict(p.output),
        "transition": _transition_to_dict(p.transition),
        "bgm": _bgm_to_dict(p.bgm),
        "clips": [_clip_to_dict(c) for c in p.clips],
    }


def project_from_dict(d: Dict[str, Any]) -> Project:
    clips = [_clip_from_dict(c) for c in d.get("clips", [])]
    # v2 有 sources 字段；v1 老文件没有 → 从 clips 推导（按 path 去重保序）
    raw_sources = d.get("sources")
    if raw_sources is not None:
        sources = [_source_from_dict(s) for s in raw_sources]
    else:
        seen: Dict[str, None] = {}
        sources = []
        for c in clips:
            if c.path not in seen:
                seen[c.path] = None
                sources.append(SourceVideo(path=c.path))
    return Project(
        sources=sources,
        clips=clips,
        transition=_transition_from_dict(d.get("transition", {})),
        bgm=_bgm_from_dict(d.get("bgm", {})),
        output=_output_from_dict(d.get("output", {})),
    )


def save_project(project: Project, path: str) -> None:
    """保存工程到 JSON 文件"""
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    with p.open("w", encoding="utf-8") as f:
        json.dump(project_to_dict(project), f, ensure_ascii=False, indent=2)


def load_project(path: str) -> Project:
    """从 JSON 文件加载工程"""
    p = Path(path)
    if not p.exists():
        raise FileNotFoundError(f"工程文件不存在: {path}")
    with p.open("r", encoding="utf-8") as f:
        data = json.load(f)
    return project_from_dict(data)
