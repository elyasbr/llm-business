@echo off
cd /d "%~dp0"
setlocal EnableExtensions

if not exist "%~dp0.env" (
    if exist "%~dp0.env.example" (
        copy /y "%~dp0.env.example" "%~dp0.env" >nul
    )
)

docker --version >nul 2>&1
if errorlevel 1 (
    echo [ERROR] Docker was not found on this PC.
    echo You can either install Docker Desktop OR run "run_showcase.bat" directly without Docker!
    pause
    exit /b 1
)

:menu
cls
echo ====================================================================
echo   AI Voice Medical Receptionist - Docker Container Launcher
echo ====================================================================
echo   [1] Build ^& Start Web Showcase Container (http://127.0.0.1:8080)
echo   [2] Start Interactive Receptionist Call inside Container
echo   [3] Export Portable Docker Image (.tar file to send to another PC)
echo   [4] Stop Container
echo   [0] Exit
echo ====================================================================
set "CHOICE="
set /p "CHOICE=Select an option [1-4, 0 to exit]: "

if "%CHOICE%"=="1" goto :up
if "%CHOICE%"=="2" goto :call
if "%CHOICE%"=="3" goto :export_tar
if "%CHOICE%"=="4" goto :down
if "%CHOICE%"=="0" exit /b 0
goto :menu

:up
docker compose up --build -d
if errorlevel 1 (
    echo [ERROR] Docker Compose failed. Make sure Docker Desktop is running.
    pause
    goto :menu
)
start "" http://127.0.0.1:8080
echo [OK] Container is running at http://127.0.0.1:8080
pause
goto :menu

:call
docker compose run --rm clinic-showcase python voice_talk.py --no-mic
pause
goto :menu

:export_tar
docker build -t clinic-showcase:latest .
if errorlevel 1 (
    pause
    goto :menu
)
docker save -o "%~dp0clinic-showcase-image.tar" clinic-showcase:latest
echo [OK] Exported "%~dp0clinic-showcase-image.tar"
pause
goto :menu

:down
docker compose down
pause
goto :menu
