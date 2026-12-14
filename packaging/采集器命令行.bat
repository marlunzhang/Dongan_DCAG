@echo off
chcp 65001 >nul
setlocal EnableExtensions

set "BUNDLE_ROOT=%~dp0"
if "%BUNDLE_ROOT:~-1%"=="\" set "BUNDLE_ROOT=%BUNDLE_ROOT:~0,-1%"

set "PYTHON_EXE=%BUNDLE_ROOT%\runtime\python\python.exe"
if not exist "%PYTHON_EXE%" (
  echo [错误] 未找到便携式 Python 运行环境："%PYTHON_EXE%"
  pause
  exit /b 1
)

set "DCF_HOME=%BUNDLE_ROOT%"
set "PYTHONDONTWRITEBYTECODE=1"
set "PYTHONUTF8=1"

if "%~1"=="" (
  echo 用法示例：
  echo   采集器命令行.bat drivers --json
  echo   采集器命令行.bat sql --dialect dm -o readonly_dm.sql
  echo   采集器命令行.bat parse-ddl schema.sql --dialect auto -o parsed.json
  echo   采集器命令行.bat scan --db-type mysql --host 10.1.2.3 --database app --user readonly
  echo.
  "%PYTHON_EXE%" -B -m app.collectors.cli --help
  pause
  exit /b 0
)

"%PYTHON_EXE%" -B -m app.collectors.cli %*
endlocal & exit /b %ERRORLEVEL%
