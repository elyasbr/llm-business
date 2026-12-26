@echo off
cd /d "%~dp0"
setlocal EnableExtensions

set "MODE=%~1"
set "DASHBOARD_PORT=8080"

if not exist "%~dp0.env" (
    if exist "%~dp0.env.example" (
        copy /y "%~dp0.env.example" "%~dp0.env" >nul
    )
)

if exist "%~dp0.env" (
    for /f "usebackq eol=# tokens=1,* delims==" %%A in ("%~dp0.env") do (
        if /i "%%~A"=="DASHBOARD_PORT" if not "%%~B"=="" set "DASHBOARD_PORT=%%~B"
    )
)

call :ensure_python_and_deps
if errorlevel 1 (
    if /i not "%MODE%"=="check" pause
    exit /b 1
)

if /i "%MODE%"=="check" (
    echo [OK] Portable environment is ready in "%~dp0"
    echo [OK] Python: "%PY_EXE%"
    exit /b 0
)
if /i "%MODE%"=="voice" goto :run_voice
if /i "%MODE%"=="returning" goto :run_returning
if /i "%MODE%"=="text" goto :run_text
if /i "%MODE%"=="dashboard" goto :run_dashboard
if /i "%MODE%"=="reset" goto :run_reset

:menu
cls
echo ====================================================================
echo   AI Voice Medical Receptionist Showcase (Gemini 3.8 Live + SQLite)
echo ====================================================================
echo   Folder: %~dp0
echo   Python: %PY_EXE%
echo.
echo   [1] Start Full Voice Receptionist + Web Dashboard
echo   [2] Start Voice Receptionist as Returning Patient (09121112233)
echo   [3] Start Receptionist in Text-Only Mode (No Microphone)
echo   [4] Start Web Dashboard Only (No API Key Needed)
echo   [5] Reset Demo Database to Initial State
echo   [0] Exit
echo ====================================================================
set "CHOICE="
set /p "CHOICE=Select an option [1-5, 0 to exit]: "

if "%CHOICE%"=="1" goto :run_voice
if "%CHOICE%"=="2" goto :run_returning
if "%CHOICE%"=="3" goto :run_text
if "%CHOICE%"=="4" goto :run_dashboard
if "%CHOICE%"=="5" goto :run_reset
if "%CHOICE%"=="0" exit /b 0
goto :menu

:run_voice
call :open_browser
"%PY_EXE%" "%~dp0voice_talk.py"
echo.
echo [Session ended] Returning to menu...
pause
goto :menu

:run_returning
call :open_browser
"%PY_EXE%" "%~dp0voice_talk.py" --caller-id 09121112233
echo.
echo [Session ended] Returning to menu...
pause
goto :menu

:run_text
call :open_browser
"%PY_EXE%" "%~dp0voice_talk.py" --no-mic
echo.
echo [Session ended] Returning to menu...
pause
goto :menu

:run_dashboard
call :open_browser
"%PY_EXE%" "%~dp0web_dashboard.py" --port %DASHBOARD_PORT%
echo.
echo [Dashboard stopped] Returning to menu...
pause
goto :menu

:run_reset
"%PY_EXE%" "%~dp0voice_talk.py" --reset-only
echo.
pause
goto :menu

:open_browser
start "" /min cmd /c "timeout /t 2 /nobreak >nul & start http://127.0.0.1:%DASHBOARD_PORT%"
exit /b 0

:ensure_python_and_deps
set "PY_EXE="

rem 1. Prefer bundled self-contained portable runtime (.venv\python.exe) or local venvs
if exist "%~dp0.venv\python.exe" (
    "%~dp0.venv\python.exe" -c "import sys" >nul 2>&1
    if not errorlevel 1 set "PY_EXE=%~dp0.venv\python.exe"
)
if "%PY_EXE%"=="" if exist "%~dp0.venv_local\Scripts\python.exe" (
    "%~dp0.venv_local\Scripts\python.exe" -c "import sys" >nul 2>&1
    if not errorlevel 1 set "PY_EXE=%~dp0.venv_local\Scripts\python.exe"
)
if "%PY_EXE%"=="" if exist "%~dp0.venv\Scripts\python.exe" (
    "%~dp0.venv\Scripts\python.exe" -c "import sys" >nul 2>&1
    if not errorlevel 1 set "PY_EXE=%~dp0.venv\Scripts\python.exe"
)

rem 2. Fallback: locate any system Python 3 (avoiding > or ( inside cmd.exe for /f strings)
if "%PY_EXE%"=="" (
    for /f "delims=" %%P in ('py -3 -c "import sys; print(sys.executable)" 2^>nul') do (
        if "%PY_EXE%"=="" set "PY_EXE=%%~P"
    )
)
if "%PY_EXE%"=="" (
    for /f "delims=" %%P in ('python -c "import sys; print(sys.executable)" 2^>nul') do (
        if "%PY_EXE%"=="" set "PY_EXE=%%~P"
    )
)
if "%PY_EXE%"=="" (
    for /d %%D in ("%LOCALAPPDATA%\Programs\Python\Python3*" "%ProgramFiles%\Python3*" "C:\Python3*") do (
        if exist "%%~D\python.exe" (
            "%%~D\python.exe" -c "import sys" >nul 2>&1
            if not errorlevel 1 if "%PY_EXE%"=="" set "PY_EXE=%%~D\python.exe"
        )
    )
)

if "%PY_EXE%"=="" (
    echo [ERROR] Python 3 was not found on this PC.
    echo Please keep the bundled ".venv" folder or install Python 3.11+ from https://www.python.org/
    exit /b 1
)

rem 3. Check if google.genai is already usable (directly or via bundled .venv site-packages)
set "PYTHONPATH=%~dp0"
"%PY_EXE%" -c "import google.genai" >nul 2>&1
if not errorlevel 1 exit /b 0

if exist "%~dp0.venv\Lib\site-packages" (
    set "PYTHONPATH=%~dp0;%~dp0.venv\Lib\site-packages"
    "%PY_EXE%" -c "import google.genai" >nul 2>&1
    if not errorlevel 1 exit /b 0
    set "PYTHONPATH=%~dp0"
)

echo [Setup] Installing google-genai in local environment (.venv_local)...
"%PY_EXE%" -m venv "%~dp0.venv_local" >nul 2>&1
if not errorlevel 1 if exist "%~dp0.venv_local\Scripts\python.exe" (
    "%~dp0.venv_local\Scripts\python.exe" -m pip --version >nul 2>&1
    if not errorlevel 1 set "PY_EXE=%~dp0.venv_local\Scripts\python.exe"
)

"%PY_EXE%" -m pip install --upgrade pip >nul 2>&1
if exist "%~dp0requirements.txt" (
    "%PY_EXE%" -m pip install -r "%~dp0requirements.txt"
) else (
    "%PY_EXE%" -m pip install google-genai
)

if errorlevel 1 (
    "%PY_EXE%" -m pip install --user google-genai >nul 2>&1
)

"%PY_EXE%" -c "import google.genai" >nul 2>&1
if errorlevel 1 (
    echo.
    echo [Notice] Optional cloud package could not be installed (no internet, firewall, or missing pip).
    echo [Notice] Continuing in Built-in Offline Call ^& Web Dashboard Mode...
)
exit /b 0
