# The Windows smoke test (windows/README.md). On a clean Windows runner: install the release as a
# person would, check what was installed, use the app through its API, restore a backup, open and
# close its window, kill it, upgrade and uninstall. Any failed step stops the job. smoke.py makes the
# calls; it runs on the app's own Python.
#
#   smoke.ps1 -Current <folder> [-Previous <folder>]   each folder: an installer and its .sha256
#
# The licence keys come in AEP_SMOKE_KEY (the free personal key) and AEP_SMOKE_PRO_KEY (Professional,
# pasted after the personal checks) and are never printed.

param(
    [Parameter(Mandatory = $true)] [string] $Current,
    [string] $Previous = ""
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

function Get-Installer($Folder) {
    $exe = Get-ChildItem $Folder -Filter "*-setup.exe" | Select-Object -First 1
    if (-not $exe) { throw "no installer in $Folder" }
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

function Start-App([switch] $Window) {
    $script:Starts += 1
    $script:Port = 0
    $out = "$Logs\launcher-$($script:Starts).txt"
    $arguments = if ($Window) { @("`"$Launcher`"") } else { @("`"$Launcher`"", "--no-window") }
    $script:App = Start-Process -FilePath $Python -ArgumentList $arguments -PassThru `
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
}

function Test-Installed {
    # What the installer put down: the app as bytecode, no tests or test data, nothing secret.
    $app = "$Install\app\"
    $files = @(Get-ChildItem -Recurse -File $app | ForEach-Object { $_.FullName.Substring($app.Length) })
    $files | Set-Content "$Logs\installed-app-files.txt"
    $source = @($files | Where-Object { $_ -like "*.py" -and $_ -notin @("manage.py", "ai\winjob.py", "ai\sandbox_site\sitecustomize.py") })
    if ($source) { throw "source files were installed: $($source | Select-Object -First 5)" }
    $dev = @($files | Where-Object {
            $_ -match '^(ai\\eval|ai\\fixtures|system\\helpers\\testdata)\\' -or $_ -match '(^|\\)tests\\' -or
            $_ -match '(^|\\)(test_[^\\]*|conftest|tests)\.pyc?$'
        })
    if ($dev) { throw "test or evaluation files were installed: $($dev | Select-Object -First 5)" }
    $secret = @(Get-ChildItem -Recurse -File $Install | Where-Object {
            $_.Name -like ".env*" -or $_.Name -like "*.sqlite3*" -or $_.Name -in @("secret.key", "licence.key", "mcp.json", "ai.json")
        })
    if ($secret) { throw "files that must never ship were installed: $($secret.FullName)" }
    $compiled = @($files | Where-Object { $_ -like "*.pyc" }).Count
    if ($compiled -lt 100) { throw "only $compiled .pyc files in $app" }
    if (-not (Test-Path "$Install\THIRD-PARTY-NOTICES.txt")) { throw "no THIRD-PARTY-NOTICES.txt in $Install" }
    Say "installed: $($files.Count) app files, $compiled of them bytecode, 3 sources; no tests, test data or secrets"
}

function Assert-NothingLeft($Within) {
    $deadline = (Get-Date).AddSeconds($Within)
    do {
        Start-Sleep -Seconds 1
        $left = @(Get-Process python*, pythonw* -ErrorAction SilentlyContinue | Where-Object { $_.Path -and $_.Path.StartsWith($Install) })
        $listening = @(Get-NetTCPConnection -LocalPort 8765 -State Listen -ErrorAction SilentlyContinue)
    } while (($left.Count -or $listening.Count) -and (Get-Date) -lt $deadline)
    if ($left.Count) { throw "still running: $($left | ForEach-Object { "$($_.Id) $($_.Path)" })" }
    if ($listening.Count) { throw "port 8765 is still taken" }
}

function Step($Name, [switch] $UpdateBackup) {
    $extra = @()
    if ($UpdateBackup) { $extra += "--update-backup" }
    if ($Name -eq "mcp") { $extra += @("--mcp", "$Data\mcp.json") }
    & $Python $Smoke $Name --port $script:Port --state $State @extra
}

function Stop-AppHard {
    # what Task Manager's End task or a crash does: the launcher gets no chance to clean up. Its Job
    # Object must take the web server and the worker down with it.
    Stop-Process -Id $script:App.Id -Force
    Assert-NothingLeft 30
    Say "killed the launcher: no Python from the install folder is left and port 8765 is free"
}

function Test-Window {
    # The Start menu's way: the launcher opens Edge in app mode, and closing that window stops the app.
    Start-App -Window
    $deadline = (Get-Date).AddSeconds(60)
    do {
        Start-Sleep -Seconds 1
        $edge = Get-CimInstance Win32_Process -Filter "Name = 'msedge.exe'" | Where-Object { $_.ParentProcessId -eq $script:App.Id } | Select-Object -First 1
    } while (-not $edge -and (Get-Date) -lt $deadline)
    if (-not $edge) { throw "the launcher opened no Edge window" }
    Say "Edge opened the app window (process $($edge.ProcessId)); closing it"
    # Close the window as a person would, once it shows; if it never does in this session, end that
    # Edge (only the one the launcher started) as a crash or Task Manager would.
    $deadline = (Get-Date).AddSeconds(30)
    do {
        Start-Sleep -Seconds 1
        $browser = Get-Process -Id $edge.ProcessId
    } while ($browser.MainWindowHandle -eq 0 -and (Get-Date) -lt $deadline)
    Say "its main window: handle $($browser.MainWindowHandle), title '$($browser.MainWindowTitle)'"
    if ($browser.MainWindowHandle -ne 0 -and $browser.CloseMainWindow()) {
        Say "asked the window to close"
    } else {
        Say "this session shows no window to close: ending that Edge's processes"
        $PSNativeCommandUseErrorActionPreference = $false
        taskkill /F /T /PID $edge.ProcessId | Out-Null
        $PSNativeCommandUseErrorActionPreference = $true
    }
    if (-not $script:App.WaitForExit(20000)) { throw "the launcher still runs 20 seconds after its window closed" }
    Assert-NothingLeft 20
    Say "closing the window stopped the launcher and the app (exit $($script:App.ExitCode))"
}

$script:FakeAi = $null
try {
    $current = Get-Installer $Current
    $older = if ($Previous -and (Test-Path $Previous)) { Get-Installer $Previous } else { $null }

    Say "install $(Split-Path -Leaf $current)"
    Install-App $current
    Test-Installed
    Step runtime
    # on the runner's own Python: one from the install folder would hold its files through the upgrade
    $script:FakeAi = Start-Process -FilePath (Get-Command python).Source -ArgumentList @("`"$Smoke`"", "fake-ai", "--ai-port", "8799") -PassThru -WindowStyle Hidden
    Start-App

    foreach ($name in "setup", "mcp", "signin", "audit", "pdf", "ai-on", "signin", "docx", "search", "word", "pro", "backup", "record") {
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
    Step mcp

    Say "kill the launcher"
    Stop-AppHard

    Say "open the app in its window, then close the window"
    Test-Window

    if ($older) {
        Say "install $(Split-Path -Leaf $older) over it, start, stop"
        Install-App $older
        Start-App
        Step kept -UpdateBackup
        Stop-AppHard
    } else {
        Say "no previous release given: the upgrade is tested by installing this one again"
    }
    Say "install $(Split-Path -Leaf $current) again"
    Install-App $current
    Start-App
    Step mcp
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
