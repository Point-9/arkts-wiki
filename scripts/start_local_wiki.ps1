[CmdletBinding()]
param(
    [int]$Port = 8000,
    [switch]$Foreground
)

$ErrorActionPreference = "Stop"
Set-StrictMode -Version Latest

$projectRoot = Split-Path -Parent $PSScriptRoot
$requiredUserVariables = @(
    "ARKTS_WIKI_ADMIN_PASSWORD_HASH",
    "ARKTS_WIKI_ADMIN_USER",
    "ARKTS_WIKI_TRUSTED_ORIGINS",
    "ARKTS_WIKI_COOKIE_SECURE",
    "DEEPSEEK_API_KEY"
)

foreach ($name in $requiredUserVariables) {
    $value = [Environment]::GetEnvironmentVariable($name, "User")
    if ([string]::IsNullOrWhiteSpace($value)) {
        throw "Missing required Windows user environment variable: $name"
    }
    Set-Item -Path "Env:$name" -Value $value
}

if (Get-NetTCPConnection -LocalPort $Port -State Listen -ErrorAction SilentlyContinue) {
    throw "Port $Port is already in use; refusing to start a duplicate Wiki service."
}

$python = (Get-Command python -ErrorAction Stop).Source
$arguments = @(
    "-m", "arkts_wiki.cli.serve",
    "--db", "work/knowledge.db",
    "--work", "work",
    "--host", "127.0.0.1",
    "--port", $Port.ToString(),
    "--publication-worker",
    "--ai"
)

if ($Foreground) {
    Push-Location $projectRoot
    try {
        & $python @arguments
        exit $LASTEXITCODE
    }
    finally {
        Pop-Location
    }
}

$logDirectory = Join-Path $projectRoot "work/logs"
New-Item -ItemType Directory -Path $logDirectory -Force | Out-Null
$stamp = [DateTime]::UtcNow.ToString("yyyyMMddTHHmmssZ")
$stdout = Join-Path $logDirectory "server-$stamp.out.log"
$stderr = Join-Path $logDirectory "server-$stamp.err.log"

$process = Start-Process `
    -FilePath $python `
    -ArgumentList $arguments `
    -WorkingDirectory $projectRoot `
    -RedirectStandardOutput $stdout `
    -RedirectStandardError $stderr `
    -WindowStyle Hidden `
    -PassThru

$listener = $null
for ($attempt = 0; $attempt -lt 120; $attempt++) {
    $listener = Get-NetTCPConnection -LocalPort $Port -State Listen -ErrorAction SilentlyContinue |
        Select-Object -First 1
    if ($listener) {
        break
    }
    if ($process.HasExited) {
        throw "Wiki service exited during startup; inspect $stderr"
    }
    Start-Sleep -Milliseconds 500
}

if (-not $listener) {
    Stop-Process -Id $process.Id -ErrorAction SilentlyContinue
    throw "Wiki service did not listen on port $Port within 60 seconds; inspect $stderr"
}

Set-Content -LiteralPath (Join-Path $logDirectory "server.pid") -Value $process.Id -Encoding ascii
$capabilities = Invoke-RestMethod -Uri "http://127.0.0.1:$Port/v1/capabilities" -TimeoutSec 20

[ordered]@{
    launcher_pid = $process.Id
    listener_pid = $listener.OwningProcess
    release_id = $capabilities.index_release_id
    stdout = $stdout
    stderr = $stderr
} | ConvertTo-Json -Compress
