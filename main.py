"""video-combine 启动入口

直接运行：
    python main.py
"""
import sys
from pathlib import Path

# 把当前目录加到 sys.path
sys.path.insert(0, str(Path(__file__).parent))

from gui import main

if __name__ == "__main__":
    main()
