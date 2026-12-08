# The Windows smoke test (windows/README.md). On a clean Windows runner: install the release as a
# person would, use the app through its API, restore a backup, kill it, upgrade and uninstall. Any
# failed step stops the job. smoke.py makes the calls; it runs on the app's own Python.
#
#   smoke.ps1 -Release <tag> [-Previous <tag>]     (GH_TOKEN reads the releases, drafts too)
#
# The licence key comes in AEP_SMOKE_KEY and is never printed.

param(
    [Parameter(Mandatory = $true)] [string] $Release,
    [string] $Previous = "",
    [string] $Repo = $env:GITHUB_REPOSITORY
)

$ErrorActionPreference = "Stop"
$PSNativeCommandUseErrorActionPreference = $true  # a program's non-zero exit stops the script too
$ProgressPreference = "SilentlyContinue"
# Python's output in UTF-8, read as UTF-8: the paths below are not ASCII
$env:PYTHONUTF8 = "1"
[Console]::OutputEncoding = [Text.UTF8Encoding]::new($false)

# Paths with a space and an accented letter, as many people's are: C:\smoke\Donnees Jose with the e's
# accented. This file stays ASCII; [char]0xE9 is the accented e.
$e = [char]0xE9
$Person = "C:\smoke\Donn${e}es Jos${e}"
$env:LOCALAPPDATA = "$Person\AppData\Local"
$Documents = "$Person\Documents"
$Install = "$env:LOCALAPPDATA\Programs\AuditEase Pro"
$Data = "$env:LOCALAPPDATA\AuditEase Pro"
$Logs = "C:\smoke-logs"  # ASCII: uploaded as the job's artifact
$State = "C:\smoke\state.json"
$Python = "$Install\python\python.exe"
$Launcher = "$Install\launcher\aep_launcher.py"
$Smoke = Join-Path $PSScriptRoot "smoke.py"
$script:App = $null
$script:Port = 0
$script:Starts = 0

New-Item -ItemType Directory -Force $Documents, $env:LOCALAPPDATA, $Logs | Out-Null

# The Documents folder moved, as OneDrive or a company policy moves it: backups must follow it.
$folders = "HKCU:\Software\Microsoft\Windows\CurrentVersion\Explorer\User Shell Folders"
Set-ItemProperty -Path $folders -Name Personal -Value $Documents

function Say($text) { Write-Host "== $text" }

function Get-Installer($Tag) {
    $folder = "C:\smoke\download\$Tag"
    New-Item -ItemType Directory -Force $folder | Out-Null
    gh release download $Tag -R $Repo -p "*-setup.exe" -p "*-setup.exe.sha256" -D $folder --clobber | Out-Host
    $exe = Get-ChildItem $folder -Filter "*-setup.exe" | Select-Object -First 1
    if (-not $exe) { throw "release $Tag has no installer" }
    $want = (Get-Content -Raw "$($exe.FullName).sha256").Trim().Split(" ")[0].ToLower()
    $got = (Get-FileHash $exe.FullName -Algorithm SHA256).Hash.ToLower()
    if ($got -ne $want) { throw "$($exe.Name): SHA-256 $got, expected $want" }
    Say "$($exe.Name): $([math]::Round($exe.Length / 1MB)) MB, SHA-256 checked"
    return $exe.FullName
}

function Install-App($Exe) {
    $name = [IO.Path]::GetFileNameWithoutExtension($Exe)
    $arguments = @("/VERYSILENT", "/SUPPRESSMSGBOXES", "/CURRENTUSER", "/NORESTART", "/DIR=`"$Install`"", "/LOG=`"$Logs\$name.log`"")
    $process = Start-Process -FilePath $Exe -ArgumentList $arguments -Wait -PassThru
    if ($process.ExitCode -ne 0) { throw "$name exited with $($process.ExitCode)" }
    if (-not (Test-Path $Python)) { throw "no Python at $Python after the install" }
    Say "installed $name in $Install"
}

function Start-App {
    $script:Starts += 1
    $script:Port = 0
    $out = "$Logs\launcher-$($script:Starts).txt"
    $script:App = Start-Process -FilePath $Python -ArgumentList @("`"$Launcher`"", "--no-window") -PassThru `
        -WindowStyle Hidden -RedirectStandardOutput $out -RedirectStandardError "$out.err"
    $deadline = (Get-Date).AddSeconds(300)
    while (-not $script:Port) {
        if ((Get-Date) -gt $deadline) { throw "the app did not answer within 300 seconds" }
        if ($script:App.HasExited) { throw "the launcher stopped (exit $($script:App.ExitCode)); see $out" }
        Start-Sleep -Seconds 2
        try {
            $running = Get-Content -Raw "$Data\running.json" | ConvertFrom-Json
            if ($running.pid -eq $script:App.Id) {
                Invoke-WebRequest -UseBasicParsing -TimeoutSec 2 "http://127.0.0.1:$($running.port)/api/health/" | Out-Null
                $script:Port = $running.port
            }
        } catch { }
    }
    Say "the app answers on port $($script:Port)"
    # the Claude Desktop extension finds the app through mcp.json (its token is not printed)
    $mcp = Get-Content -Raw "$Data\mcp.json" | ConvertFrom-Json
    if ($mcp.url -ne "http://127.0.0.1:$($script:Port)" -or -not $mcp.token) { throw "mcp.json does not point at the app: $($mcp.url)" }
}

function Step($Name, [switch] $UpdateBackup) {
    $extra = @()
    if ($UpdateBackup) { $extra += "--update-backup" }
    & $Python $Smoke $Name --port $script:Port --state $State @extra
}

function Stop-AppHard {
    # what Task Manager's End task or a crash does: the launcher gets no chance to clean up. Its Job
    # Object must take the web server and the worker down with it.
    Stop-Process -Id $script:App.Id -Force
    $deadline = (Get-Date).AddSeconds(30)
    do {
        Start-Sleep -Seconds 1
        $left = @(Get-Process python*, pythonw* -ErrorAction SilentlyContinue | Where-Object { $_.Path -and $_.Path.StartsWith($Install) })
        $listening = @(Get-NetTCPConnection -LocalPort 8765 -State Listen -ErrorAction SilentlyContinue)
    } while (($left.Count -or $listening.Count) -and (Get-Date) -lt $deadline)
    if ($left.Count) { throw "still running after the launcher was killed: $($left | ForEach-Object { "$($_.Id) $($_.Path)" })" }
    if ($listening.Count) { throw "port 8765 is still taken after the launcher was killed" }
    Say "killed the launcher: no Python from the install folder is left and port 8765 is free"
}

$script:FakeAi = $null
try {
    $current = Get-Installer $Release
    $older = if ($Previous) { Get-Installer $Previous } else { $null }

    Say "install $Release"
    Install-App $current
    # on the runner's own Python: one from the install folder would hold its files through the upgrade
    $script:FakeAi = Start-Process -FilePath (Get-Command python).Source -ArgumentList @("`"$Smoke`"", "fake-ai", "--ai-port", "8799") -PassThru -WindowStyle Hidden
    Start-App

    foreach ($name in "setup", "signin", "audit", "pdf", "ai-on", "signin", "docx", "search", "backup", "record") {
        Say $name
        Step $name
    }
    $backupFolder = (& $Python $Smoke folder --port $script:Port --state $State | Select-Object -Last 1)
    if (-not $backupFolder.StartsWith($Documents)) { throw "backups go to $backupFolder, not under $Documents" }
    Say "backups follow the moved Documents folder: $backupFolder"

    Say "restore the backup through the running launcher"
    $backup = (Get-Content -Raw $State | ConvertFrom-Json).backup
    & $Python $Launcher --restore $backup
    Step restored

    Say "kill the launcher"
    Stop-AppHard

    if ($older) {
        Say "install $Previous over it, start, stop"
        Install-App $older
        Start-App
        Step kept -UpdateBackup
        Stop-AppHard
    } else {
        Say "no previous release given: the upgrade is tested by installing this one again"
    }
    Say "install $Release again"
    Install-App $current
    Start-App
    if ($older) { Step kept -UpdateBackup } else { Step kept }
    Stop-AppHard

    Say "uninstall, keeping the data (the question's default)"
    $uninstaller = "$Install\unins000.exe"
    $process = Start-Process -FilePath $uninstaller -ArgumentList @("/VERYSILENT", "/SUPPRESSMSGBOXES", "/NORESTART", "/LOG=`"$Logs\uninstall.log`"") -Wait -PassThru
    if ($process.ExitCode -ne 0) { throw "the uninstaller exited with $($process.ExitCode)" }
    $deadline = (Get-Date).AddSeconds(120)
    while ((Test-Path $uninstaller) -and (Get-Date) -lt $deadline) { Start-Sleep -Seconds 2 }  # it finishes from a copy in TEMP
    if (Test-Path $Python) { throw "the program is still at $Install after the uninstall" }
    if (-not (Test-Path "$Data\auditeasepro.sqlite3")) { throw "the uninstall removed the data in $Data" }
    if (-not (Get-ChildItem $backupFolder -Filter "*.zip")) { throw "the uninstall removed the backups in $backupFolder" }
    Say "uninstalled: the program is gone, the data and the backups are kept"

    Say "ALL STEPS PASSED"
} finally {
    if ($script:FakeAi -and -not $script:FakeAi.HasExited) { Stop-Process -Id $script:FakeAi.Id -Force }
    if ($script:App -and -not $script:App.HasExited) { Stop-Process -Id $script:App.Id -Force }
    if (Test-Path "$Data\logs") { Copy-Item -Recurse -Force "$Data\logs" "$Logs\app-logs" }
    Get-ChildItem $Data -Filter "*.log" -ErrorAction SilentlyContinue | Copy-Item -Destination $Logs
}
