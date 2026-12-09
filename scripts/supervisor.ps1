# scripts/supervisor.ps1
# Keeps the dashboard (app.py on :8000) running all the time.
#
# Loop every 20 s:
#   - app process missing            -> start it (throttled: 60 s between starts,
#                                       then 5 min after 3 failures in a row)
#   - process alive but port silent  -> after 4 min of that, kill and restart
#   - broker not connected, weekday 07:30-15:30 -> check the saved token; if it
#     is dead, open ONE visible prompt window (scripts/daily_token.ps1 -NoRestart)
#     and, once a token is saved, hand it to the running app (no restart). The
#     app then runs its own once-a-day gap fill. Re-prompts at most every 30 min.
#   - connected for 10 min and no data/.gapfill_<today> marker -> run the gap
#     fill from here (covers the case where the app was down for days).
#
# Installed as the at-logon task "AlgotimeSupervisor" by scripts/install_autostart.ps1.
# Log: logs/supervisor.log.  Stop it with the control panel ("Stop"), not by
# killing app.py - the supervisor would just start it again.

param(
    [int] $IntervalSec = 20
)

$ErrorActionPreference = "Continue"
. (Join-Path $PSScriptRoot "algotime_lib.ps1")

$pidFile = Join-Path $script:DataDir ".supervisor.pid"
# One supervisor at a time.
if (Test-Path $pidFile) {
    $old = Get-Content $pidFile -ErrorAction SilentlyContinue
    if ($old -and (Get-Process -Id $old -ErrorAction SilentlyContinue)) {
        Write-AlgoLog "supervisor.log" "another supervisor (pid $old) is running; exiting" | Out-Null
        exit 0
    }
}
Set-Content $pidFile $PID
Write-AlgoLog "supervisor.log" "=== supervisor started pid=$PID interval=${IntervalSec}s ===" | Out-Null

$lastStart      = [datetime]::MinValue
$failStreak     = 0
$silentSince    = $null
$connectedSince = $null
$lastPrompt     = [datetime]::MinValue
$promptProc     = $null
$fillDoneDay    = ""
$lastDeadNote   = [datetime]::MinValue

function Start-TokenPrompt {
    $script_ = Join-Path $script:Repo "scripts\daily_token.ps1"
    if (-not (Test-Path $script_)) { return $null }
    Write-AlgoLog "supervisor.log" "token dead - opening the prompt window" | Out-Null
    Start-Process -FilePath "powershell.exe" -WorkingDirectory $script:Repo -WindowStyle Normal -PassThru `
        -ArgumentList "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", "`"$script_`"", "-NoRestart"
}

try {
while ($true) {
    try {
        $proc = Get-AppProcess
        $now  = Get-Date

        # ── 1. process ---------------------------------------------------------
        if (-not $proc) {
            $silentSince = $null; $connectedSince = $null
            $wait = if ($failStreak -ge 3) { 300 } else { 60 }
            if (($now - $lastStart).TotalSeconds -ge $wait) {
                $lastStart = $now
                try {
                    $newPid = Start-App -Reason ("down; streak=" + $failStreak)
                    if (Wait-AppUp -Seconds 240) {
                        $failStreak = 0
                        Write-AlgoLog "supervisor.log" "app is answering on :$($script:Port) (pid $newPid)" | Out-Null
                    } else {
                        $failStreak++
                        Write-AlgoLog "supervisor.log" "app did not answer within 240 s (streak $failStreak)" | Out-Null
                    }
                } catch {
                    $failStreak++
                    Write-AlgoLog "supervisor.log" ("start failed: " + $_.Exception.Message) | Out-Null
                }
            }
            Start-Sleep -Seconds $IntervalSec
            continue
        }

        # ── 2. port silent while the process lives ----------------------------
        $status = Get-AppStatus
        if (-not $status) {
            $age = ($now - $proc.CreationDate).TotalSeconds
            if (-not $silentSince) { $silentSince = $now }
            if ($age -gt 240 -and ($now - $silentSince).TotalSeconds -gt 240) {
                Write-AlgoLog "supervisor.log" "pid $($proc.ProcessId) alive but :$($script:Port) silent for 4 min - restarting" | Out-Null
                Stop-App | Out-Null
                $silentSince = $null
            }
            Start-Sleep -Seconds $IntervalSec
            continue
        }
        $silentSince = $null

        # ── 3. broker session -------------------------------------------------
        if ($status.connected) {
            if (-not $connectedSince) {
                $connectedSince = $now
                Write-AlgoLog "supervisor.log" ("broker connected" + $(if ($status.account_name) { " (" + $status.account_name + ")" })) | Out-Null
            }
            # fallback gap fill: the app does its own on connect; if the marker is
            # still missing 10 min later, do it from here.
            $today  = (Get-Date -Format "yyyy-MM-dd")
            $marker = Join-Path $script:DataDir ".gapfill_$today"
            if ($fillDoneDay -ne $today -and -not (Test-Path $marker) -and
                ($now - $connectedSince).TotalMinutes -ge 10) {
                $fillDoneDay = $today
                $r = Invoke-GapFill -Days 7 -Reason "no marker 10 min after connect"
                if ($r.rc -eq 0) { Set-Content $marker "ok" }
            }
        } else {
            $connectedSince = $null
            # the prompt window, if any, is still open?
            if ($promptProc -and -not $promptProc.HasExited) {
                Start-Sleep -Seconds $IntervalSec; continue
            }
            if ($promptProc -and $promptProc.HasExited) {
                $promptProc = $null
                if (Test-TokenValid) {
                    $ok = Push-TokenToApp
                    Write-AlgoLog "supervisor.log" ("token saved by the prompt; handed to app -> connected=" + $ok) | Out-Null
                    Start-Sleep -Seconds $IntervalSec; continue
                }
            }
            if (Test-TradingWindow) {
                if (($now - $lastPrompt).TotalMinutes -ge 30) {
                    $lastPrompt = $now
                    if (Test-TokenValid) {
                        # token is fine, the app just has not picked it up (e.g. pasted into .env)
                        $ok = Push-TokenToApp
                        Write-AlgoLog "supervisor.log" ("saved token is valid; handed to app -> connected=" + $ok) | Out-Null
                    } else {
                        $promptProc = Start-TokenPrompt
                    }
                }
            } elseif (($now - $lastDeadNote).TotalHours -ge 6) {
                $lastDeadNote = $now
                Write-AlgoLog "supervisor.log" "broker not connected; outside 07:30-15:30 weekdays, not prompting" | Out-Null
            }
        }
    } catch {
        Write-AlgoLog "supervisor.log" ("loop error: " + $_.Exception.Message) | Out-Null
    }
    Start-Sleep -Seconds $IntervalSec
}
} finally {
    Remove-Item $pidFile -ErrorAction SilentlyContinue
    Write-AlgoLog "supervisor.log" "=== supervisor exiting pid=$PID ===" | Out-Null
}
