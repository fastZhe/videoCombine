# -*- mode: python ; coding: utf-8 -*-
"""
PyInstaller spec for video-combine

打包产物：
  macOS   : dist/video-combine.app
  Windows : dist/video-combine/video-combine.exe
  Linux   : dist/video-combine/video-combine

执行：
  pyinstaller video-combine.spec

ffmpeg / ffprobe 用 spec 里的 datas 手动 bundle（PyInstaller 不会自动找非 Python 二进制）。
运行时由 pipeline.find_ffmpeg() 通过 sys._MEIPASS 找到。
"""
import shutil
import sys
from pathlib import Path


# ---- 1. 定位 ffmpeg/ffprobe（开发机必须已 brew install ffmpeg） ----
def _resolve_ffmpeg_paths():
    ffmpeg = shutil.which("ffmpeg")
    ffprobe = shutil.which("ffprobe")
    if not ffmpeg or not ffprobe:
        raise SystemExit(
            "❌ 找不到 ffmpeg/ffprobe。打包前请先：\n"
            "   macOS:  brew install ffmpeg\n"
            "   Linux:  sudo apt install ffmpeg  (或对应包管理器)\n"
            "   Windows:  choco install ffmpeg  (并加到 PATH)"
        )
    return Path(ffmpeg).resolve(), Path(ffprobe).resolve()


FFMPEG_BIN, FFPROBE_BIN = _resolve_ffmpeg_paths()
print(f"[spec] ffmpeg  = {FFMPEG_BIN}")
print(f"[spec] ffprobe = {FFPROBE_BIN}")


# ---- 2. PyInstaller Analysis ----
a = Analysis(
    ['main.py'],
    # 关键：项目根加到 pathex。
    # main.py 里用 sys.path.insert(0, Path(__file__).parent) 是 dev 模式用的小聪明，
    # PyInstaller 静态分析不会模拟它 → 找不到 gui/gui_* 等本地模块 → 打包后报
    # "missing module named gui"。加 pathex 让分析器能找到这些模块。
    pathex=[str(Path('.').resolve())],
    binaries=[],
    # 把 ffmpeg/ffprobe 作为数据文件 bundle 进去（运行时由 _MEIPASS 找）
    datas=[
        (str(FFMPEG_BIN),  'ffmpeg-bin'),
        (str(FFPROBE_BIN), 'ffmpeg-bin'),
    ],
    # PySide6 多媒体相关：QMediaPlayer + QVideoWidget 用到
    hiddenimports=[
        'PySide6.QtMultimedia',
        'PySide6.QtMultimediaWidgets',
    ],
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=[
        # 不打包的（减小体积）：tkinter、test 模块、numpy/pandas 等
        'tkinter',
        'test',
        'unittest',
        'xmlrpc',
        'pydoc',
    ],
    win_no_prefer_redirects=False,
    win_private_assemblies=False,
    cipher=None,
    noarchive=False,
)
pyz = PYZ(a.pure, a.zipped_data, cipher=None)


# ---- 3. 平台特定的可执行文件配置 ----
# macOS / Linux 是普通 ELF / Mach-O；Windows 是 .exe
if sys.platform.startswith("win"):
    # Windows: --onedir（一次性，目录里是 exe + dll）
    exe = EXE(
        pyz,
        a.scripts,
        [],
        exclude_binaries=True,
        name='video-combine',
        debug=False,
        bootloader_ignore_signals=False,
        strip=False,
        upx=False,  # 不要 UPX 压缩（PySide6 大文件 UPX 慢、可能触发杀软误报）
        console=False,  # GUI：无控制台
        disable_windowed_traceback=False,
        target_arch=None,
        codesign_identity=None,
        entitlements_file=None,
        icon=None,  # 想要图标就写 'assets/icon.ico'
    )
    coll = COLLECT(
        exe,
        a.binaries,
        a.zipfiles,
        a.datas,
        strip=False,
        upx=False,
        upx_exclude=[],
        name='video-combine',
    )
else:
    # macOS / Linux: 同样的 --onedir 结构（macOS 上后续会 BUNDLE 成 .app）
    exe = EXE(
        pyz,
        a.scripts,
        [],
        exclude_binaries=True,
        name='video-combine',
        debug=False,
        bootloader_ignore_signals=False,
        strip=False,
        upx=False,
        console=False,
        disable_windowed_traceback=False,
        target_arch=None,
        codesign_identity=None,
        entitlements_file=None,
    )
    coll = COLLECT(
        exe,
        a.binaries,
        a.zipfiles,
        a.datas,
        strip=False,
        upx=False,
        upx_exclude=[],
        name='video-combine',
    )


# ---- 4. macOS: 在 --onedir 基础上再生成 .app bundle ----
if sys.platform == 'darwin':
    app = BUNDLE(
        coll,
        name='video-combine.app',
        icon=None,  # 想要图标就写 'assets/icon.icns'
        bundle_identifier='com.videocombine.app',
        info_plist={
            'CFBundleName': 'video-combine',
            'CFBundleDisplayName': 'video-combine',
            'CFBundleVersion': '0.1.0',
            'CFBundleShortVersionString': '0.1.0',
            'NSHighResolutionCapable': 'True',
            'NSRequiresAquaSystemAppearance': 'False',  # 跟随系统深色/浅色模式
            'LSMinimumSystemVersion': '12.0',  # macOS 12+
        },
    )
