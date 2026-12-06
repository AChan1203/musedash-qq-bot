# start-bot.ps1 - MuseDash QQ bot launcher (idempotent).
#   .\start-bot.ps1            start supervisor (and bot) in background if not running
#   .\start-bot.ps1 -Status    print status JSON
#   .\start-bot.ps1 -Restart   restart supervisor + bot
#   .\start-bot.ps1 -Stop      stop supervisor + bot
# ASCII only on purpose: Windows PowerShell 5.1 reads BOM-less scripts as ANSI.
param([switch]$Stop, [switch]$Restart, [switch]$Status)

$ErrorActionPreference = 'Stop'
$root = Split-Path -Parent $MyInvocation.MyCommand.Path
$port = 6213
try {
    $cfgText = [System.IO.File]::ReadAllText((Join-Path $root 'config.json'), [System.Text.Encoding]::UTF8)
    $cfg = $cfgText | ConvertFrom-Json
    if ($cfg.status_port) { $port = [int]$cfg.status_port }
} catch { }

function Test-Port([int]$p) {
    $client = New-Object System.Net.Sockets.TcpClient
    try {
        $ar = $client.BeginConnect('127.0.0.1', $p, $null, $null)
        if ($ar.AsyncWaitHandle.WaitOne(800)) { $client.EndConnect($ar); return $true }
        return $false
    } catch { return $false } finally { $client.Close() }
}

function Test-Health([int]$p) {
    # an open port is not enough: it must be OUR supervisor answering /health
    try {
        $h = Invoke-RestMethod -Uri "http://127.0.0.1:$p/health" -TimeoutSec 3
        return ($h.service -eq 'musedash-bot')
    } catch { return $false }
}

$supPath = Join-Path $root 'supervisor.py'

function Stop-Supervisor {
    $pidFile = Join-Path $root 'data\supervisor.pid'
    if (-not (Test-Path $pidFile)) { return $false }
    $spid = 0
    [void][int]::TryParse(([System.IO.File]::ReadAllText($pidFile)).Trim(), [ref]$spid)
    if ($spid -le 0) { Remove-Item $pidFile -ErrorAction SilentlyContinue; return $false }
    $proc = Get-CimInstance Win32_Process -Filter "ProcessId=$spid" -ErrorAction SilentlyContinue
    # match the FULL supervisor.py path so a reused PID (another python / another bot) is never killed
    if ($proc -and $proc.CommandLine -and $proc.Name -like 'python*' -and
        $proc.CommandLine.IndexOf($supPath, [System.StringComparison]::OrdinalIgnoreCase) -ge 0) {
        Stop-Process -Id $spid -Force   # the job object takes the bot down with it
        for ($i = 0; $i -lt 20 -and (Test-Port $port); $i++) { Start-Sleep -Milliseconds 300 }
        return $true
    }
    Remove-Item $pidFile -ErrorAction SilentlyContinue   # stale pid file
    return $false
}

if ($Status) {
    try {
        $s = Invoke-RestMethod -Uri "http://127.0.0.1:$port/api/status" -Headers @{ 'X-MD-Bridge' = '1' } -TimeoutSec 5
        $s | ConvertTo-Json -Depth 6
    } catch { Write-Output "supervisor not reachable on 127.0.0.1:$port" ; exit 1 }
    return
}

if ($Stop -or $Restart) {
    if (Stop-Supervisor) { Write-Output 'supervisor stopped' } else { Write-Output 'supervisor was not running' }
    if ($Stop) { return }
}

if (Test-Health $port) { Write-Output "already running (127.0.0.1:$port)"; return }
if (Test-Port $port) {
    # port open but no valid /health: a hung supervisor (verified by PID + full path) or a foreign program
    if (Stop-Supervisor) { Write-Output 'stopped an unresponsive supervisor' }
    if (Test-Port $port) { Write-Output "127.0.0.1:$port is used by another program - change status_port in config.json"; exit 1 }
}

$pyw = Join-Path $root '.venv\Scripts\pythonw.exe'
if (-not (Test-Path $pyw)) { Write-Output "missing $pyw - create the venv first (see README.md)"; exit 1 }
$sup = $supPath
$cmd = '"' + $pyw + '" "' + $sup + '"'

# Create the process through WMI so it is not tied to the caller's job object / console.
$created = $false
try {
    $r = Invoke-CimMethod -ClassName Win32_Process -MethodName Create -Arguments @{ CommandLine = $cmd; CurrentDirectory = $root }
    $created = ($r.ReturnValue -eq 0)
} catch { $created = $false }
if (-not $created) {
    Start-Process -FilePath $pyw -ArgumentList ('"' + $sup + '"') -WorkingDirectory $root -WindowStyle Hidden
}

for ($i = 0; $i -lt 30; $i++) {
    Start-Sleep -Milliseconds 500
    if (Test-Health $port) { Write-Output "started (127.0.0.1:$port)"; return }
}
Write-Output "supervisor did not open 127.0.0.1:$port - see logs\supervisor.log"
exit 1
