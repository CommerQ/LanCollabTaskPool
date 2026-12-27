"""LanCollab Runtime PySide6 界面层（RT-107 / RT-108 / RT-203）。

- ``main_window``  单页六分区主窗口（design.md §11）
- ``tray``         系统托盘：暂停/继续/退出 + 新待发气泡
- ``adapter``      RuntimeApp 回调（工作线程）→ Qt 信号（主线程）
- ``project_dialog``  项目登记 / task_pool.py 手动指定（§5.4）
- ``settings_dialog`` 模型配置（§10.1）+ 辅助权限 16 项（§8.2.3）
- ``calibration_dialog`` 交互式窗口绑定与坐标校准向导（§6.4）
"""