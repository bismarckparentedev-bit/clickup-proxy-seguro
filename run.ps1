# Inicia o ClickUp Proxy localmente.
# Uso: .\run.ps1   (no PowerShell)
#
# Cria venv na primeira execucao, instala deps, carrega .env e roda uvicorn.

$ErrorActionPreference = "Stop"

$proxyDir = $PSScriptRoot
Set-Location $proxyDir

if (-not (Test-Path .env)) {
    Write-Error "Arquivo .env nao encontrado. Copie .env.example para .env e preencha PROXY_TOKEN."
    exit 1
}

# Carrega .env no ambiente atual
Get-Content .env | ForEach-Object {
    if ($_ -match '^\s*([^#=][^=]*?)\s*=\s*(.*)\s*$') {
        $name = $Matches[1].Trim()
        $value = $Matches[2].Trim() -replace '^["'']|["'']$', ''
        Set-Item -Path "Env:$name" -Value $value
    }
}

$port = if ($env:PROXY_PORT) { $env:PROXY_PORT } else { "8765" }

if (-not (Test-Path venv)) {
    Write-Host "[setup] criando venv..." -ForegroundColor Cyan
    python -m venv venv
    & venv\Scripts\python.exe -m pip install --upgrade pip
    & venv\Scripts\pip.exe install -r requirements.txt
} else {
    Write-Host "[setup] venv ja existe" -ForegroundColor DarkGray
}

Write-Host ""
Write-Host "=== ClickUp Proxy Seguro ===" -ForegroundColor Green
Write-Host "URL:        http://localhost:$port"
Write-Host "Health:     http://localhost:$port/health"
Write-Host "OpenAPI:    http://localhost:$port/docs"
Write-Host "Container:  http://host.docker.internal:$port"
Write-Host ""

# 0.0.0.0 para que host.docker.internal funcione vindo do container
& venv\Scripts\uvicorn.exe app:app --host 0.0.0.0 --port $port --log-level info
