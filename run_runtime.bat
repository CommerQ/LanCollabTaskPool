@echo off
rem ============================================================
rem  LanCollabTaskPool runtime 启动脚本
rem  双击运行；每次启动会弹 UAC 提权请求（设计如此，§12）。
rem  已有一个实例在跑时会直接唤起现有窗口，不会重复启动。
rem ============================================================
cd /d D:\workspace\LanCollabTaskPool
rem 清掉可能注入的 PYTHONPATH，避免污染 venv 的 import
set PYTHONPATH=
.venv\Scripts\python.exe -m runtime
set RC=%ERRORLEVEL%
if not "%RC%"=="0" (
    echo.
    echo [runtime 异常退出，退出码 %RC%]
    echo 若上面显示"用户拒绝提权"，请在 UAC 弹窗点"是"。
    pause
)