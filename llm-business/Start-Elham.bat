@echo off
setlocal
cd /d "%~dp0"
docker.exe info --format "{{.OSType}}" 2>nul | findstr /x linux >nul
if errorlevel 1 (
    echo Start Docker Desktop in Linux containers mode and run this file again.
    pause
    exit /b 1
)

if defined CLINIC_OLLAMA_URL goto external
ollama.exe list >nul 2>&1
if errorlevel 1 goto bundled
if not defined CLINIC_OLLAMA_MODEL set "CLINIC_OLLAMA_MODEL=hf.co/tatsuyaaaaaaa/multilingual-e5-base-gguf:BF16"
ollama.exe show "%CLINIC_OLLAMA_MODEL%" >nul 2>&1
if errorlevel 1 (
    ollama.exe pull "%CLINIC_OLLAMA_MODEL%"
    if errorlevel 1 goto failed
)
set "CLINIC_OLLAMA_URL=http://host.docker.internal:11434"

:external
docker.exe compose -f compose.ollama.yaml up -d --build --wait --wait-timeout 2700
if errorlevel 1 goto failed
goto ready

:bundled
docker.exe compose -f compose.ollama.yaml --profile bundled-ollama up -d --build --wait --wait-timeout 2700
if errorlevel 1 goto failed

:ready
if not defined ELHAM_OLLAMA_KNOWLEDGE_PORT set "ELHAM_OLLAMA_KNOWLEDGE_PORT=8091"
start "" "http://127.0.0.1:%ELHAM_OLLAMA_KNOWLEDGE_PORT%/docs/knowledge"
exit /b 0

:failed
docker.exe compose -f compose.ollama.yaml --profile bundled-ollama ps -a
pause
exit /b 1
