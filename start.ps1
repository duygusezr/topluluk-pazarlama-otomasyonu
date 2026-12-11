# Topluluk pazarlama otomasyonu: tek komutla kurulum + başlatma (Windows)
# Kullanım:  powershell -ExecutionPolicy Bypass -File start.ps1
$ErrorActionPreference = "Stop"
Set-Location $PSScriptRoot
if (-not (Test-Path ".venv\Scripts\python.exe")) {
    Write-Host "İlk kurulum: sanal ortam oluşturuluyor..."
    python -m venv .venv
    .\.venv\Scripts\python.exe -m pip install --quiet --upgrade pip
    .\.venv\Scripts\python.exe -m pip install --quiet -r requirements.txt
}
if (-not (Test-Path ".env")) { Copy-Item ".env.example" ".env" }
.\.venv\Scripts\python.exe -m kpo @args
exit $LASTEXITCODE
