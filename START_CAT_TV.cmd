@echo off
setlocal
cd /d "%~dp0"
chcp 65001 >nul
echo CAT FIELD LAB - local video studio
if exist ".venv\Scripts\python.exe" goto deps
where py >nul 2>nul
if not errorlevel 1 (
  py -3 -c "import sys; assert sys.version_info >= (3,10)" >nul 2>nul
  if not errorlevel 1 (
    py -3 -m venv .venv
    goto venvcheck
  )
)
where python >nul 2>nul
if errorlevel 1 goto missing
python -c "import sys; assert sys.version_info >= (3,10)" >nul 2>nul
if errorlevel 1 goto missing
python -m venv .venv
:venvcheck
if not exist ".venv\Scripts\python.exe" goto fail
:deps
".venv\Scripts\python.exe" -c "import PIL,numpy,imageio_ffmpeg" >nul 2>nul
if errorlevel 1 (
  echo Installing Python dependencies and FFmpeg on first launch...
  ".venv\Scripts\python.exe" -m pip install -r requirements.txt
  if errorlevel 1 goto fail
)
".venv\Scripts\python.exe" -c "import wgpu; assert wgpu.__version__.startswith('0.33.')" >nul 2>nul
if errorlevel 1 (
  echo Installing optional GPU compositor...
  ".venv\Scripts\python.exe" -m pip install -r requirements-gpu.txt
  if errorlevel 1 echo Optional GPU dependency unavailable. CPU rendering remains available.
)
echo Opening local studio. Keep this window open, Ctrl+C to stop.
".venv\Scripts\python.exe" -m cat_tv
if errorlevel 1 goto fail
exit /b 0
:missing
echo Install Python 3.10 or newer from https://www.python.org/downloads/windows/
echo Make sure Add Python to PATH is selected, then run this file again.
pause
exit /b 1
:fail
echo Startup failed. Read the error above.
pause
exit /b 1
