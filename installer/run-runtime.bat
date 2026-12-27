@echo off
rem ============================================================
rem  LanCollab Runtime 启动器（安装版）
rem  数据根目录 = 用户环境变量 LANCOLLAB_DATA_DIR（安装器写入）
rem  单次覆盖：run-runtime.bat --data-dir D:\mydata
rem ============================================================
cd /d "%~dp0"
rem 清掉可能注入的 PYTHONPATH，避免污染自带 Python 的 import
set PYTHONPATH=
"%~dp0python\python.exe" -m runtime %*
set RC=%ERRORLEVEL%
if not "%RC%"=="0" (
    echo.
    echo [runtime 异常退出，退出码 %RC%]
    echo 若上面显示"用户拒绝提权"，请在 UAC 弹窗点"是"。
    pause
)