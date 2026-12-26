$ErrorActionPreference = "Stop"
$env:PYTHONUTF8 = "1"

$Root = Split-Path -Parent $MyInvocation.MyCommand.Path
$KnowledgeDir = Join-Path $Root "llm-business"
$SalamatDir = Join-Path $Root "salamat_clinic_gemini_stt_tts"

$KnowledgePython = Join-Path $KnowledgeDir ".venv\Scripts\python.exe"
if (-not (Test-Path $KnowledgePython)) {
    $KnowledgePython = "python"
}

$SalamatPython = Join-Path $SalamatDir ".venv\Scripts\python.exe"
if (-not (Test-Path $SalamatPython)) {
    $SalamatPython = "python"
}

function Read-DotEnvMap($Path) {
    $map = @{}
    if (-not (Test-Path $Path)) { return $map }
    foreach ($line in Get-Content -Path $Path -Encoding UTF8) {
        $trimmed = $line.Trim()
        if (-not $trimmed -or $trimmed.StartsWith("#") -or -not $trimmed.Contains("=")) { continue }
        $parts = $trimmed.Split("=", 2)
        $k = $parts[0].Trim()
        $v = $parts[1].Trim().Trim('"').Trim("'")
        if ($k) { $map[$k] = $v }
    }
    return $map
}

$KnowledgeEnv = Read-DotEnvMap (Join-Path $KnowledgeDir ".env")
$SalamatEnv = Read-DotEnvMap (Join-Path $SalamatDir ".env")

$KnowledgePort = if ($KnowledgeEnv["KNOWLEDGE_PORT"]) { $KnowledgeEnv["KNOWLEDGE_PORT"] } else { "8081" }
$DashboardPort = if ($SalamatEnv["DASHBOARD_PORT"]) { $SalamatEnv["DASHBOARD_PORT"] } else { "8080" }

Write-Host "Starting Exon Knowledge & Reservation API (llm-business) on http://127.0.0.1:$KnowledgePort ..." -ForegroundColor Cyan
$KnowledgeProc = Start-Process -FilePath $KnowledgePython `
    -ArgumentList @("knowledge_server.py") `
    -WorkingDirectory $KnowledgeDir `
    -PassThru `
    -NoNewWindow

try {
    $ready = $false
    for ($i = 0; $i -lt 40; $i++) {
        Start-Sleep -Milliseconds 300
        try {
            $resp = Invoke-WebRequest -Uri "http://127.0.0.1:$KnowledgePort/readyz" -UseBasicParsing -TimeoutSec 2
            $ready = $true
            break
        } catch [System.Net.WebException] {
            if ($_.Exception.Response) {
                # 503 MODEL_UNAVAILABLE / MODEL_LOADING still means HTTP server is up
                $ready = $true
                break
            }
        } catch {
        }
    }

    if (-not $ready) {
        Write-Warning "llm-business did not respond on /readyz yet; continuing to start Salamat Clinic."
    } else {
        Write-Host "llm-business is listening on http://127.0.0.1:$KnowledgePort" -ForegroundColor Green
    }

    $deepfaKey = if ($env:DEEPFA_API_KEY) { $env:DEEPFA_API_KEY } else { $SalamatEnv["DEEPFA_API_KEY"] }
    $geminiKey = if ($env:GEMINI_API_KEY) { $env:GEMINI_API_KEY } else { $SalamatEnv["GEMINI_API_KEY"] }
    $googleKey = if ($env:GOOGLE_API_KEY) { $env:GOOGLE_API_KEY } else { $SalamatEnv["GOOGLE_API_KEY"] }

    $hasVoiceKey = -not [string]::IsNullOrWhiteSpace($deepfaKey) -or -not [string]::IsNullOrWhiteSpace($geminiKey) -or -not [string]::IsNullOrWhiteSpace($googleKey)

    Write-Host ""
    Write-Host "=== Active Service URLs ===" -ForegroundColor Yellow
    Write-Host "  Dashboard:         http://127.0.0.1:$DashboardPort/"
    Write-Host "  Customer Portal:   http://127.0.0.1:$DashboardPort/customer"
    Write-Host "  Salamat Swagger:   http://127.0.0.1:$DashboardPort/docs"
    Write-Host "  Knowledge Swagger: http://127.0.0.1:$KnowledgePort/docs/knowledge"
    Write-Host "  Knowledge Readyz:  http://127.0.0.1:$KnowledgePort/readyz"
    Write-Host ""

    Push-Location $SalamatDir
    try {
        if ($hasVoiceKey) {
            Write-Host "API key detected -> Starting Gemini/DeepFA Voice Server (gemini_voice_server.py)..." -ForegroundColor Green
            & $SalamatPython "gemini_voice_server.py"
        } else {
            Write-Host "No DEEPFA_API_KEY or GEMINI_API_KEY set in salamat_clinic_gemini_stt_tts\.env." -ForegroundColor Yellow
            Write-Host "Add a key in salamat_clinic_gemini_stt_tts\.env to enable browser voice mode." -ForegroundColor Yellow
            Write-Host "Starting Web Dashboard + Exon Bridge text booking (web_dashboard.py)..." -ForegroundColor Cyan
            & $SalamatPython "web_dashboard.py"
        }
    } finally {
        Pop-Location
    }
} finally {
    if ($KnowledgeProc -and -not $KnowledgeProc.HasExited) {
        Write-Host "Stopping llm-business (PID $($KnowledgeProc.Id))..."
        Stop-Process -Id $KnowledgeProc.Id -Force -ErrorAction SilentlyContinue
    }
}
