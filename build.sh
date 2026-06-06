#!/bin/bash
# 一键打包：macOS .app / Linux 可执行目录
# Windows 用户请用 build.bat
#
# 用法：
#   ./build.sh           完整打包（先装 dev 依赖，再跑 spec）
#   ./build.sh --clean   先清理 dist/ 和 build/ 再打包
#
# 产物：
#   macOS:  dist/video-combine.app  （双击即可运行；约 80-150 MB）
#   Linux:  dist/video-combine/video-combine  （二进制 + 依赖目录）

set -e

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$SCRIPT_DIR"

# ---- 1. 前置检查 ----
if ! command -v ffmpeg &> /dev/null; then
    echo "❌ ffmpeg 未安装。请先："
    echo "   macOS:  brew install ffmpeg"
    echo "   Linux:  sudo apt install ffmpeg"
    exit 1
fi
if [ ! -x ".venv/bin/python" ]; then
    echo "❌ .venv/bin/python 不存在，请先：uv sync"
    exit 1
fi

# ---- 2. 装 dev 依赖（PyInstaller） ----
echo "==> 同步 dev 依赖（含 PyInstaller）"
.venv/bin/python -m pip install -e ".[dev]" 2>/dev/null || \
    uv sync --group dev

# ---- 3. 清理（可选） ----
if [ "${1:-}" = "--clean" ]; then
    echo "==> 清理 dist/ build/"
    rm -rf dist build
fi

# ---- 4. 打包 ----
echo "==> 开始打包（首次会比较慢，约 1-3 分钟）"
.venv/bin/pyinstaller video-combine.spec --noconfirm

# ---- 5. 打印产物 ----
echo ""
echo "=========================================="
echo "✅ 打包完成！"
echo "=========================================="
if [ "$(uname)" = "Darwin" ]; then
    APP="dist/video-combine.app"
    if [ -d "$APP" ]; then
        SIZE=$(du -sh "$APP" | cut -f1)
        echo "  产物: $APP  (大小: $SIZE)"
        echo "  双击或在终端: open $APP"
        echo "  命令行运行:   $APP/Contents/MacOS/video-combine"
    fi
else
    BIN="dist/video-combine/video-combine"
    if [ -x "$BIN" ]; then
        SIZE=$(du -sh "dist/video-combine" | cut -f1)
        echo "  产物目录: dist/video-combine/  (大小: $SIZE)"
        echo "  可执行:   $BIN"
        echo "  运行:     $BIN"
    fi
fi
echo ""
echo "提示："
echo "  - 首次启动 PyInstaller 解压要 2-3 秒（正常）"
echo "  - 分发时把整个 .app / 目录一起压缩，接收方解压即可用，无需装 ffmpeg"
echo "  - 想换图标：在 spec 文件里改 icon= 字段（macOS 需 .icns，Windows 需 .ico）"
