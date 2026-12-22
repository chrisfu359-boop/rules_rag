@echo off
setlocal
cd /d "%~dp0"
chcp 65001 >nul
set "PY=%CD%\.venv\Scripts\python.exe"
set "PYTHONIOENCODING=utf-8"
set "PYTHONUNBUFFERED=1"
set "PYTHONNOUSERSITE=1"
if not exist "%PY%" (
  echo Missing .venv. See README.md.
  pause
  exit /b 1
)
"%PY%" -B run.py --check
set RC=%ERRORLEVEL%
if not "%RC%"=="0" pause
if "%RC%"=="0" pause
exit /b %RC%
