@echo off
chcp 65001 >nul
setlocal EnableExtensions

set "BUNDLE_ROOT=%~dp0"
if "%BUNDLE_ROOT:~-1%"=="\" set "BUNDLE_ROOT=%BUNDLE_ROOT:~0,-1%"

set "PYTHON_EXE=%BUNDLE_ROOT%\runtime\python\python.exe"
if not exist "%PYTHON_EXE%" (
  echo [错误] 未找到便携式 Python 运行环境："%PYTHON_EXE%"
  echo 请确认已完整解压离线压缩包，不要在压缩包预览窗口中直接双击运行。
  pause
  exit /b 1
)

set "DCF_HOME=%BUNDLE_ROOT%"
set "DCF_OPEN_BROWSER=1"
set "PYTHONDONTWRITEBYTECODE=1"
set "PYTHONUTF8=1"
set "NO_PROXY=127.0.0.1,localhost"
set "no_proxy=127.0.0.1,localhost"

echo ============================================================
echo   数据分类分级现场交付工作台（Windows 离线便携版）
echo   仅监听 127.0.0.1 本机回环端口 · 零外链 · 凭证与样本不落盘
echo ============================================================
echo.

"%PYTHON_EXE%" -B -m app.main
set "EXIT_CODE=%ERRORLEVEL%"

if not "%EXIT_CODE%"=="0" (
  echo.
  echo [提示] 工作台异常退出（退出码：%EXIT_CODE%），请检查上方日志。
  pause
)
endlocal & exit /b %EXIT_CODE%
