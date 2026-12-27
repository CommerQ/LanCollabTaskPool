@echo off
rem ============================================================
rem  LanCollabTaskPool 安装器构建脚本
rem  产物：dist\LanCollabTaskPool-Setup-1.0.0.exe（自包含，目标机无需装 Python）
rem  依赖：E:\Python\Python313（基础解释器）、.venv（PySide6/Pillow）、NSIS 3
rem ============================================================
setlocal
cd /d "%~dp0.."

set STAGING=dist\staging
set PYBASE=E:\Python\Python313
set VENVSP=.venv\Lib\site-packages
set MAKENSIS=C:\Program Files (x86)\NSIS\Bin\makensis.exe

if not exist "%PYBASE%\python.exe" (echo [错误] 找不到基础 Python：%PYBASE% & exit /b 1)
if not exist "%MAKENSIS%"           (echo [错误] 找不到 makensis，请安装 NSIS 3 & exit /b 1)

if exist "%STAGING%" rmdir /s /q "%STAGING%"
mkdir "%STAGING%"

echo [1/5] 复制 Python 基础解释器（排除 test/idlelib/tcl/site-packages/__pycache__）...
robocopy "%PYBASE%" "%STAGING%\python" /E /XD __pycache__ "%PYBASE%\Lib\test" "%PYBASE%\Lib\idlelib" "%PYBASE%\tcl" "%PYBASE%\Lib\site-packages" /NFL /NDL /NJH /NJS >nul
if %ERRORLEVEL% GEQ 8 (echo [错误] robocopy 基础 Python 失败 & exit /b 1)

echo [2/5] 复制依赖（PySide6/Pillow/shiboken6，剔除 pip）...
robocopy "%VENVSP%" "%STAGING%\python\Lib\site-packages" /E /XD __pycache__ /NFL /NDL /NJH /NJS >nul
if %ERRORLEVEL% GEQ 8 (echo [错误] robocopy 依赖失败 & exit /b 1)
rmdir /s /q "%STAGING%\python\Lib\site-packages\pip" 2>nul
for /d %%d in ("%STAGING%\python\Lib\site-packages\pip-*") do rmdir /s /q "%%d"

echo [3/5] 复制 runtime 与启动器...
robocopy "runtime" "%STAGING%\runtime" /E /XD __pycache__ /NFL /NDL /NJH /NJS >nul
if %ERRORLEVEL% GEQ 8 (echo [错误] robocopy runtime 失败 & exit /b 1)
copy /y "installer\run-runtime.bat" "%STAGING%\run-runtime.bat" >nul

echo [4/5] 自检暂存 Python（依赖 + runtime 导入）...
for %%i in ("%STAGING%") do set "STAGING_ABS=%%~fi"
"%STAGING_ABS%\python\python.exe" -c "import PySide6, PIL, shiboken6; print('  DEPS_OK', PySide6.__version__)" || (echo [错误] 依赖导入失败 & exit /b 1)
pushd "%STAGING_ABS%"
"%STAGING_ABS%\python\python.exe" -c "import runtime.app; print('  RUNTIME_OK')" || (echo [错误] runtime 导入失败 & exit /b 1)
popd

echo [5/5] 编译 NSIS 安装器...
rem installer.nsi 含中文，确保带 UTF-8 BOM（NSIS 3 无 BOM 会按 ANSI 读导致乱码）
.venv\Scripts\python.exe -c "p=r'installer.nsi'; d=open(p,'rb').read(); open(p,'wb').write((b'\xef\xbb\xbf'+d) if not d.startswith(b'\xef\xbb\xbf') else d); print('  BOM_OK')"
if not exist dist mkdir dist
"%MAKENSIS%" /V2 installer.nsi
if errorlevel 1 (echo [错误] makensis 编译失败 & exit /b 1)

echo.
echo 构建完成：dist\LanCollabTaskPool-Setup-1.0.0.exe
for %%f in ("dist\LanCollabTaskPool-Setup-1.0.0.exe") do echo 大小：%%~zf 字节
endlocal