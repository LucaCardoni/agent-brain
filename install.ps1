# Build the page and run Agent Brain on Windows: now, and again at every login (a shortcut in the
# Startup folder, so no admin rights are needed). The server runs without a console window.
#
# Usage:  powershell -ExecutionPolicy Bypass -File install.ps1 [-Port 8932]
#         powershell -ExecutionPolicy Bypass -File install.ps1 -Uninstall
# -Tailnet: also open it to your own Tailscale devices. -Lan: also to devices on the local network
# that bring the access key. Without either, only this machine can open it.
# -Replies: let the page send replies to running sessions (see "Reply from the page" in README.md).
param([int]$Port = 8932, [switch]$Tailnet, [switch]$Lan, [switch]$Replies, [switch]$Uninstall)
$ErrorActionPreference = "Stop"

$Dir = $PSScriptRoot
$Server = Join-Path $Dir "livesrv.py"
$Link = Join-Path ([Environment]::GetFolderPath("Startup")) "Agent Brain.lnk"

# Stop this folder's copy of the server only (another checkout may run its own).
function Stop-AgentBrain {
    Get-CimInstance Win32_Process -Filter "Name like 'python%'" |
        Where-Object { $_.CommandLine -and $_.CommandLine.Contains($Server) } |
        ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }
}

if ($Uninstall) {
    Stop-AgentBrain
    if (Test-Path -LiteralPath $Link) { Remove-Item -LiteralPath $Link }
    Write-Host "Agent Brain stopped and removed from startup."
    exit 0
}

# Python 3.7 or later: the py launcher first, then python on PATH. The Microsoft Store stub for
# "python" fails the check and is skipped.
function Find-Python {
    $check = "import sys; assert sys.version_info >= (3, 7); print(sys.executable)"
    foreach ($c in @(@("py", "-3"), @("python"), @("python3"))) {
        if (-not (Get-Command $c[0] -ErrorAction SilentlyContinue)) { continue }
        $rest = @($c | Select-Object -Skip 1)
        try { $exe = (& $c[0] @rest -c $check 2>$null | Select-Object -First 1) } catch { continue }
        if ($LASTEXITCODE -eq 0 -and $exe -and (Test-Path -LiteralPath $exe.Trim())) { return $exe.Trim() }
    }
    throw "Python 3 not found. Install it from https://www.python.org/downloads/ (tick 'Add python.exe to PATH'), then run this again."
}

$Python = Find-Python
# pythonw runs without a console window; fall back to python if it is missing
$PythonW = Join-Path (Split-Path -Parent $Python) "pythonw.exe"
if (-not (Test-Path -LiteralPath $PythonW)) { $PythonW = $Python }

& $Python -I (Join-Path $Dir "build.py")
if ($LASTEXITCODE -ne 0) { throw "build.py failed" }

$ArgLine = "-I -B `"$Server`" --port $Port"
if ($Tailnet) { $ArgLine += " --tailnet" }
if ($Lan) { $ArgLine += " --lan" }
if ($Replies) { $ArgLine += " --replies" }
$Shell = New-Object -ComObject WScript.Shell
$Lnk = $Shell.CreateShortcut($Link)
$Lnk.TargetPath = $PythonW
$Lnk.Arguments = $ArgLine
$Lnk.WorkingDirectory = $Dir
$Lnk.WindowStyle = 7  # minimized, in case pythonw was not found
$Lnk.Description = "Agent Brain: live trace of Claude Code sessions"
$Lnk.Save()

Stop-AgentBrain
Start-Process -FilePath $PythonW -ArgumentList $ArgLine -WorkingDirectory $Dir -WindowStyle Hidden

$Url = "http://127.0.0.1:$Port/"
for ($i = 0; $i -lt 20; $i++) {
    Start-Sleep -Milliseconds 500
    try {
        Invoke-WebRequest -Uri $Url -UseBasicParsing -TimeoutSec 2 | Out-Null
        Write-Host "Agent Brain is live on $Url (starts again at every login)"
        if ($Tailnet -or $Lan) { Write-Host "The links for your phone are in the page's settings (gear button)." }
        exit 0
    } catch { }
}
Write-Warning "The server did not answer on $Url. Run it in a console to see why:"
Write-Host "  `"$Python`" `"$Server`" --port $Port"
exit 1
