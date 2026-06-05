#!/bin/bash
# video-combine 启动脚本
# 用 .venv/bin/python 直接跑，避免 shell 默认 python 走到 miniforge3（PySide6 装在 venv 里）

set -e

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$SCRIPT_DIR"

# 前置检查
if ! command -v ffmpeg &> /dev/null; then
    echo "❌ ffmpeg 未安装，请先：brew install ffmpeg"
    exit 1
fi

if [ ! -x ".venv/bin/python" ]; then
    echo "❌ .venv/bin/python 不存在，请先：uv sync"
    exit 1
fi

exec .venv/bin/python main.py "$@"
