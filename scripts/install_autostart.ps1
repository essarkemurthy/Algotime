# scripts/install_autostart.ps1
# Make the dashboard run from Windows logon and stay up:
#   1. task "AlgotimeSupervisor": at logon, runs scripts/supervisor.ps1 hidden,
#      no time limit, restarted by Task Scheduler if it dies; started now too.
#   2. task "AlgoTradeDailyToken": re-pointed at THIS repo (it was registered
#      from d:\repos\algo-trade and failed every morning); 08:00 daily prompt.
#   3. desktop shortcuts, both with the Algotime logo: "Algotime" (one click
#      starts the app when it is down, offers to stop it when it is up) and
#      "Algotime Control" (full menu). The older separate Start/Stop
#      shortcuts are removed.
#
#   powershell -ExecutionPolicy Bypass -File scripts\install_autostart.ps1
#   powershell -ExecutionPolicy Bypass -File scripts\install_autostart.ps1 -Remove
#   powershell -ExecutionPolicy Bypass -File scripts\install_autostart.ps1 -NoStart   (register only)

param(
    [switch] $Remove,
    [switch] $NoStart,
    [string] $TokenAt = "08:00"
)

$ErrorActionPreference = "Stop"
. (Join-Path $PSScriptRoot "algotime_lib.ps1")

$desktop = [Environment]::GetFolderPath("Desktop")
$icon = Join-Path $script:Repo "static\img\algotime.ico"
if (-not (Test-Path $icon)) { $icon = "%SystemRoot%\System32\shell32.dll,137" }
$shortcuts = @(
    @{ name = "Algotime";         args = "-Action toggle";   icon = $icon; desc = "Algotime dashboard: start when down, stop when up" },
    @{ name = "Algotime Control"; args = "";                 icon = $icon; desc = "Algotime dashboard: control panel (status, token, gap fill)" }
)
$retired = @("Algotime Start", "Algotime Stop")

if ($Remove) {
    foreach ($n in $script:SupervisorTask) {
        $t = Get-ScheduledTask -TaskName $n -ErrorAction SilentlyContinue
        if ($t) {
            if ($t.State -eq "Running") { Stop-ScheduledTask -TaskName $n }
            Unregister-ScheduledTask -TaskName $n -Confirm:$false
            Write-Host "  removed task $n"
        }
    }
    foreach ($n in ($shortcuts.name + $retired)) {
        $p = Join-Path $desktop ($n + ".lnk")
        if (Test-Path $p) { Remove-Item $p; Write-Host "  removed $p" }
    }
    Write-Host "  autostart removed (the app itself was not stopped; use Algotime Control > Stop)."
    exit 0
}

# ── 1. supervisor at logon ----------------------------------------------------
$sup = Join-Path $script:Repo "scripts\supervisor.ps1"
$action = New-ScheduledTaskAction -Execute "powershell.exe" `
    -Argument "-NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden -File `"$sup`"" `
    -WorkingDirectory $script:Repo
$trigger = New-ScheduledTaskTrigger -AtLogOn -User "$env:USERDOMAIN\$env:USERNAME"
$trigger.Delay = "PT30S"      # let the network and PostgreSQL come up first
$principal = New-ScheduledTaskPrincipal -UserId "$env:USERDOMAIN\$env:USERNAME" `
    -LogonType Interactive -RunLevel Limited
$settings = New-ScheduledTaskSettingsSet `
    -ExecutionTimeLimit ([TimeSpan]::Zero) `
    -RestartCount 3 -RestartInterval (New-TimeSpan -Minutes 1) `
    -MultipleInstances IgnoreNew `
    -StartWhenAvailable `
    -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries `
    -DontStopOnIdleEnd

$existing = Get-ScheduledTask -TaskName $script:SupervisorTask -ErrorAction SilentlyContinue
if ($existing -and $existing.State -eq "Running") { Stop-ScheduledTask -TaskName $script:SupervisorTask }
Register-ScheduledTask -TaskName $script:SupervisorTask -Action $action -Trigger $trigger `
    -Principal $principal -Settings $settings -Force `
    -Description "Keeps the Algotime dashboard (app.py :8000) running; prompts for the Breeze token on trading mornings; fills candle gaps." | Out-Null
Write-Host "  task $($script:SupervisorTask): at logon (+30 s), no time limit, auto-restart"

# ── 2. daily token prompt pointed at this repo -------------------------------
$tokSetup = Join-Path $script:Repo "scripts\setup_token_task.ps1"
if (Test-Path $tokSetup) {
    & powershell -NoProfile -ExecutionPolicy Bypass -File $tokSetup -At $TokenAt | Out-Null
    Write-Host "  task $($script:TokenTask): daily $TokenAt, now runs $script:Repo\scripts\daily_token.ps1"
}

# ── 3. desktop shortcuts ------------------------------------------------------
$panel = Join-Path $script:Repo "scripts\control_panel.ps1"
$wsh = New-Object -ComObject WScript.Shell
foreach ($s in $shortcuts) {
    $lnk = $wsh.CreateShortcut((Join-Path $desktop ($s.name + ".lnk")))
    $lnk.TargetPath = "powershell.exe"
    $lnk.Arguments = "-NoProfile -ExecutionPolicy Bypass -File `"$panel`" " + $s.args
    $lnk.WorkingDirectory = $script:Repo
    $lnk.IconLocation = $s.icon
    $lnk.Description = $s.desc
    $lnk.Save()
    Write-Host ("  shortcut {0}\{1}.lnk" -f $desktop, $s.name)
}
foreach ($n in $retired) {
    $p = Join-Path $desktop ($n + ".lnk")
    if (Test-Path $p) { Remove-Item $p -ErrorAction SilentlyContinue; Write-Host "  removed retired shortcut $p" }
}
# The old "Algo Trade" shortcut points at d:\repos\algo-trade\start_app.bat, which
# no longer exists. Report it; remove it by hand if you like.
$old = Join-Path $desktop "Algo Trade.lnk"
if (Test-Path $old) {
    $t = $wsh.CreateShortcut($old)
    if (-not $t.TargetPath -or -not (Test-Path $t.TargetPath)) {
        Write-Host ("  note: old shortcut '{0}' points at a missing target ({1}); safe to delete" -f $old, $t.TargetPath)
    }
}

# ── 4. start now ---------------------------------------------------------------
if (-not $NoStart) {
    Start-ScheduledTask -TaskName $script:SupervisorTask
    Start-Sleep -Seconds 3
    Write-Host ("  supervisor: " + (Get-TaskSummary $script:SupervisorTask))
}
Write-Host ""
Write-Host "  Done. Open 'Algotime Control' on the desktop for status / start / stop / token / gap fill."
