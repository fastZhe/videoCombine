@echo off
REM 一键打包：Windows .exe
REM
REM 用法（在 cmd 或 PowerShell 里）：
REM   build.bat           完整打包
REM   build.bat --clean   先清理再打包
REM
REM 产物：dist\video-combine\video-combine.exe  （双击即可运行）

setlocal enabledelayedexpansion

cd /d "%~dp0"

REM ---- 1. 前置检查 ----
where ffmpeg >nul 2>&1
if errorlevel 1 (
    echo ❌ ffmpeg 未安装。请先：
    echo    choco install ffmpeg
    echo    或手动下载 https://www.gyan.dev/ffmpeg/builds/ 解压到 PATH
    exit /b 1
)
if not exist ".venv\Scripts\python.exe" (
    echo ❌ .venv\Scripts\python.exe 不存在，请先：uv sync
    exit /b 1
)

REM ---- 2. 装 dev 依赖 ----
echo ==^> 同步 dev 依赖（含 PyInstaller）
.venv\Scripts\python.exe -m pip install -e .[dev] 2>nul
if errorlevel 1 (
    uv sync --group dev
)

REM ---- 3. 清理（可选） ----
if "%1"=="--clean" (
    echo ==^> 清理 dist\ build\
    if exist dist rmdir /s /q dist
    if exist build rmdir /s /q build
)

REM ---- 4. 打包 ----
echo ==^> 开始打包（首次会比较慢，约 2-5 分钟）
.venv\Scripts\pyinstaller.exe video-combine.spec --noconfirm
if errorlevel 1 (
    echo ❌ 打包失败
    exit /b 1
)

REM ---- 5. 打印产物 ----
echo.
echo ==========================================
echo ✅ 打包完成！
echo ==========================================
if exist "dist\video-combine\video-combine.exe" (
    echo   产物: dist\video-combine\video-combine.exe
    echo   双击即可运行；整个 dist\video-combine\ 目录可以打包分发
    echo   接收方无需安装 Python 或 ffmpeg
)
echo.
echo 提示：
echo   - 首次启动 PyInstaller 解压要 2-3 秒（正常）
echo   - 想换图标：把 icon.ico 放到项目根目录，编辑 video-combine.spec 的 icon= 字段
echo   - 想减小体积：用 Enigma Virtual Box 或 NSIS 把整个目录打成单 exe

endlocal
