"""``python -m runtime`` 进程入口（RT-001 计划内文件，design.md 3.2/9）。

真正的启动逻辑（DPI 感知、提权、单实例、5s 主循环、Qt UI）都在
:func:`runtime.app.main`；本模块只是让包可直接运行，保持与
``runtime/app.py`` 末尾 ``sys.exit(main())`` 相同的约定。
"""
import sys

from .app import main

if __name__ == "__main__":
    sys.exit(main())
