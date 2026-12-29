@echo off
cd /d %~dp0

rem ---- Settings (remove "rem " at the start of a line to use it) ----
rem Clear any old H.264 encoder setting so GPU encoders are tried first.
set RD_H264=
rem set RD_H264=libx264
rem set RD_CAPTURE=mss
rem set RD_FPS=30
rem -------------------------------------------------------------------

echo [1/3] Checking Python...
where python
python --version
if errorlevel 1 (
    echo.
    echo ERROR: Python was not found. Install Python first.
    pause
    exit /b 1
)

:restart
echo.
echo [2/3] Installing libraries... (first time may take 1-2 minutes)
python -m pip install -r requirements.txt
if errorlevel 1 (
    echo.
    echo ERROR: Library install failed. Send the messages above.
    pause
    exit /b 1
)

rem H.264 support (optional). If it cannot be installed, JPEG is used instead.
python -m pip install --only-binary=:all: av
if errorlevel 1 (
    echo.
    echo NOTE: H.264 support could not be installed. JPEG will be used.
)

echo.
echo [3/3] Starting server...
python server.py
rem Exit code 3 = restart requested from the browser
if %errorlevel%==3 (
    echo.
    echo Restarting...
    goto restart
)
pause
