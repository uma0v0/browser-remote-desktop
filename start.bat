@echo off
cd /d %~dp0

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
