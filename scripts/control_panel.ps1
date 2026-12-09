# scripts/control_panel.ps1
# Desktop control panel for the Algotime dashboard.
#
#   powershell -ExecutionPolicy Bypass -File scripts\control_panel.ps1            # menu
#   powershell -ExecutionPolicy Bypass -File scripts\control_panel.ps1 -Action start|stop|toggle|restart|status|token|fill|open
#
# "Start" starts the supervisor task (which starts and then keeps the app
# alive); "Stop" stops the supervisor first and then the app, so it stays down.
# "Toggle" is what the single "Algotime" desktop shortcut runs: it starts the
# app when it is down and offers to stop it when it is up.
# Secrets are shown masked (last 4 characters only).

param(
    [ValidateSet("", "menu", "start", "stop", "toggle", "restart", "status", "token", "fill", "open", "autostart-on", "autostart-off")]
    [string] $Action = ""
)

$ErrorActionPreference = "Continue"
. (Join-Path $PSScriptRoot "algotime_lib.ps1")
$Host.UI.RawUI.WindowTitle = "Algotime control"

function Line { param([string] $t = "") Write-Host $t }
function Head { param([string] $t) Write-Host ""; Write-Host ("  " + $t) -ForegroundColor Cyan; Write-Host ("  " + ("-" * $t.Length)) -ForegroundColor DarkCyan }
function Row  { param([string] $k, $v, [string] $color = "Gray") Write-Host ("  {0,-24} " -f $k) -NoNewline; Write-Host $v -ForegroundColor $color }
function Good { param([string] $k, $v) Row $k $v "Green" }
function Bad  { param([string] $k, $v) Row $k $v "Red" }
function Warn { param([string] $k, $v) Row $k $v "Yellow" }

function Show-Status {
    Clear-Host
    Line ""
    Write-Host "  ALGOTIME  -  $(Get-Date -Format 'ddd dd MMM yyyy HH:mm:ss')" -ForegroundColor White
    Write-Host "  repo $script:Repo" -ForegroundColor DarkGray

    # ── app ------------------------------------------------------------------
    Head "Dashboard (app.py on :$($script:Port))"
    $proc = Get-AppProcess
    $st   = Get-AppStatus
    if ($proc) {
        $up = (Get-Date) - $proc.CreationDate
        Good "process" ("running, pid {0}, up {1:d}d {2:hh\:mm\:ss}" -f $proc.ProcessId, $up.Days, $up)
    } else { Bad "process" "not running" }
    if ($st) {
        Good "http" "answering  ->  $script:Base"
        if ($st.connected) { Good "broker feed" ("connected" + $(if ($st.account_name) { " as " + $st.account_name })) }
        else               { Bad  "broker feed" "NOT connected (token dead or not yet saved)" }
        Row "algo loop" $(if ($st.algo_running) { "running" } else { "stopped" })
        Row "ws clients / feeds" ("{0} / {1}" -f $st.ws_clients, @($st.subscriptions).Count)
        $cs = $st.candle_sync
        if ($cs) { Row "candle sync" ("last {0}  ->  {1}" -f $cs.last_run, $cs.last_result) }
    } elseif ($proc) { Warn "http" "process alive but :$($script:Port) not answering yet (startup takes ~30-60 s)" }
    else { Row "http" "-" }

    $algo = Get-Json "/api/algo/paper"
    if ($algo) {
        $en = ($algo.strategies | Where-Object enabled | ForEach-Object strategy) -join ","
        Row "paper algo" ("intraday={0} options={1} underlyings={2} enabled={3}" -f `
            $algo.config.trade_intraday, $algo.config.trade_options, ($algo.config.option_underlyings -join ","), $en)
        $o = [int]$algo.open_count
        if ($o -gt 0) { Warn "open paper positions" ("{0}  (do not restart until flat)" -f $o) } else { Row "open paper positions" "0" }
        Row "realised today" ("Rs {0:n0}" -f [double]$algo.realised_pnl)
    }
    $live = Get-Json "/api/live"
    if ($live) {
        $armed = if ($live.armed) { "ARMED" + $(if ($live.dry_run) { " (dry-run)" } else { " (REAL ORDERS)" }) } else { "disarmed" }
        if ($live.armed -and -not $live.dry_run) { Bad "live order bridge" $armed } else { Row "live order bridge" ("{0}; env_enabled={1}" -f $armed, $live.env_enabled) }
    }

    # ── broker ---------------------------------------------------------------
    Head "Broker API (ICICI Breeze)"
    $e = Read-DotEnv
    $setup = $null
    $sf = Join-Path $script:DataDir "setup.json"
    if (Test-Path $sf) { try { $setup = Get-Content $sf -Raw | ConvertFrom-Json } catch {} }
    $key   = $e["BREEZE_API_KEY"];       if (-not $key)   { $key   = $setup.broker.api_key }
    $sec   = $e["BREEZE_API_SECRET"];    if (-not $sec)   { $sec   = $setup.broker.api_secret }
    $tok   = $e["BREEZE_SESSION_TOKEN"]; if (-not $tok)   { $tok   = $setup.broker.session_token }
    Row "api key"        (Get-Masked $key)
    Row "api secret"     (Get-Masked $sec)
    Row "session token"  (Get-Masked $tok)
    if ($setup) {
        Row "account"      ("{0} ({1})" -f $setup.account_name, $setup.account_user_id)
        Row "last login"   $setup.account_last_login
        Row "segments"     ($setup.account_segments -join ", ")
    }
    $envFile = Join-Path $script:Repo ".env"
    if (Test-Path $envFile) { Row "token file" (".env  (modified {0})" -f (Get-Item $envFile).LastWriteTime) }
    Row "login portal"   "https://api.icicidirect.com/apiuser/home  (copy 'apisession')"
    Row "token lifetime" "expires every night around 00:00; refresh each trading morning"
    if ($st -and -not $st.connected) { Warn "check" "press T to validate / refresh the token" }
    Row "chat (Claude) key" $(if ($e["ANTHROPIC_API_KEY"]) { Get-Masked $e["ANTHROPIC_API_KEY"] } else { "(not set - Ask widget disabled)" })

    # ── database -------------------------------------------------------------
    Head "Database (PostgreSQL)"
    $svc = Get-Service | Where-Object { $_.Name -like "postgresql*" } | Select-Object -First 1
    if ($svc) { if ($svc.Status -eq "Running") { Good "service" ("{0}: Running ({1})" -f $svc.Name, $svc.StartType) } else { Bad "service" ("{0}: {1}" -f $svc.Name, $svc.Status) } }
    else { Warn "service" "no postgresql service found (remote DB?)" }
    $dbh = $null
    try { $dbh = (& $script:Py (Join-Path $script:Repo "scripts\db_health.py") 2>$null | ConvertFrom-Json) } catch {}
    if ($dbh) {
        Row "url" ("{0}://{1}:{2}@{3}:{4}/{5}" -f "postgresql", $dbh.user, $dbh.password, $dbh.host, $dbh.port, $dbh.database)
        if ($dbh.ok) {
            Good "connection" ("OK  ({0}, {1})" -f $dbh.server, $dbh.size)
            Row "candles" ("{0:n0} rows, {1} symbols" -f [long]$dbh.candles_rows, $dbh.candles_symbols)
            foreach ($p in $dbh.last_bar.PSObject.Properties) { Row ("  last " + $p.Name) $(if ($p.Value) { $p.Value } else { "-" }) }
            if ($dbh.PSObject.Properties["last_tick"]) { Row "last spot tick" $dbh.last_tick }
            if ($dbh.PSObject.Properties["paper_trades_rows"]) { Row "paper trades" ("{0:n0}" -f [long]$dbh.paper_trades_rows) }
        } else { Bad "connection" $dbh.error }
    } else { Bad "connection" "db_health.py did not run" }

    # ── automation -----------------------------------------------------------
    Head "Automation (Task Scheduler)"
    Row "supervisor (at logon)" (Get-TaskSummary $script:SupervisorTask)
    Row "daily token prompt"    (Get-TaskSummary $script:TokenTask)
    Row "morning start 09:05"   (Get-TaskSummary "AlgoMorningStart")
    Row "EOD evaluation 15:45"  (Get-TaskSummary "AlgoEODEval")
    $sl = Join-Path $script:LogDir "supervisor.log"
    if (Test-Path $sl) { Row "supervisor log" ((Get-Content $sl -Tail 1)) }
    Line ""
}

function Do-Start {
    if (Get-ScheduledTask -TaskName $script:SupervisorTask -ErrorAction SilentlyContinue) {
        Start-ScheduledTask -TaskName $script:SupervisorTask
        Line "  supervisor task started; it brings the app up and keeps it up."
    } else {
        Line "  (autostart not installed - starting app.py directly)"
        $p = Start-App -Reason "control panel"
        Line "  app.py pid $p"
    }
    Line "  waiting for :$($script:Port) ..."
    if (Wait-AppUp -Seconds 240) { Line "  dashboard is up: $script:Base" } else { Line "  not answering after 240 s - see logs\app_*.log" }
}

function Do-Stop {
    $t = Get-ScheduledTask -TaskName $script:SupervisorTask -ErrorAction SilentlyContinue
    if ($t -and $t.State -eq "Running") { Stop-ScheduledTask -TaskName $script:SupervisorTask; Line "  supervisor stopped" }
    $pidFile = Join-Path $script:DataDir ".supervisor.pid"
    if (Test-Path $pidFile) {
        $sp = Get-Content $pidFile -ErrorAction SilentlyContinue
        if ($sp) { Stop-Process -Id $sp -Force -ErrorAction SilentlyContinue }
        Remove-Item $pidFile -ErrorAction SilentlyContinue
    }
    $algo = Get-Json "/api/algo/paper" 5
    if ($algo -and [int]$algo.open_count -gt 0) {
        Line ("  WARNING: {0} paper positions are open; stopping drops them without an exit record." -f $algo.open_count)
        if ($Action -eq "toggle") { }   # Do-Toggle already showed the count and asked
        elseif ($Action) { Line "  (non-interactive: stopping anyway)" }
        else { $a = Read-Host "  Type YES to stop anyway"; if ($a -ne "YES") { Line "  left running"; return } }
    }
    $s = Stop-App
    Line ("  app stopped" + $(if ($s.Count) { " (pid " + ($s -join ",") + ")" } else { " (was not running)" }))
}

function Do-Restart { Do-Stop; Start-Sleep -Seconds 2; Do-Start }

function Do-Toggle {
    # One shortcut for both directions. Starting is harmless, so it just goes;
    # stopping asks, because a stray double-click during the session would
    # drop the feed and any open paper positions.
    $running = (Get-AppProcess) -or (Test-PortListening)
    if (-not $running) {
        Write-Host "  Dashboard is NOT running  ->  starting it." -ForegroundColor Green
        Do-Start
        return
    }
    Write-Host "  Dashboard is RUNNING." -ForegroundColor Yellow
    $algo = Get-Json "/api/algo/paper" 5
    if ($algo -and [int]$algo.open_count -gt 0) {
        Write-Host ("  {0} paper positions are open - stopping now drops them." -f $algo.open_count) -ForegroundColor Red
    }
    $a = ("" + (Read-Host "  Stop it?  [Y] yes   [O] open dashboard instead   [Enter] leave it running")).Trim().ToUpper()
    switch ($a) {
        "Y" { Do-Stop }
        "O" { Do-Open; Line "  left running" }
        default { Line "  left running" }
    }
}

function Do-Token {
    $pre = Join-Path $script:Repo "scripts\preflight_token.py"
    & $script:Py $pre
    if ($LASTEXITCODE -eq 0) {
        if (Get-AppStatus) {
            Line "  handing the token to the running app (no restart) ..."
            $ok = Push-TokenToApp
            Line ("  connected = {0}" -f $ok)
        } else { Line "  app is not running; it will read the token when started." }
    }
}

function Do-Fill {
    $st = Get-AppStatus
    if (-not ($st -and $st.connected)) { Line "  broker not connected - the fill needs a live session. Refresh the token first (T)."; return }
    $d = Read-Host "  look-back days [7]"; if (-not $d) { $d = 7 }
    Line "  running update_all.py --days $d --no-futures  (minutes; output in logs\supervisor.log)"
    $r = Invoke-GapFill -Days ([int]$d) -Reason "control panel"
    Line ("  rc={0}  {1}" -f $r.rc, $r.last)
}

function Do-Open { Start-Process $script:Base }

function Do-Autostart {
    param([bool] $On)
    $inst = Join-Path $script:Repo "scripts\install_autostart.ps1"
    if ($On) { & powershell -NoProfile -ExecutionPolicy Bypass -File $inst }
    else     { & powershell -NoProfile -ExecutionPolicy Bypass -File $inst -Remove }
}

switch ($Action) {
    "start"         { Show-Status; Do-Start;   Start-Sleep 3; exit }
    "stop"          { Show-Status; Do-Stop;    Start-Sleep 3; exit }
    "toggle"        { Show-Status; Do-Toggle;  Start-Sleep 3; exit }
    "restart"       { Show-Status; Do-Restart; Start-Sleep 3; exit }
    "status"        { Show-Status; Read-Host "  Enter to close" | Out-Null; exit }
    "token"         { Do-Token;   Start-Sleep 3; exit }
    "fill"          { Do-Fill;    Read-Host "  Enter to close" | Out-Null; exit }
    "open"          { Do-Open; exit }
    "autostart-on"  { Do-Autostart $true;  Read-Host "  Enter to close" | Out-Null; exit }
    "autostart-off" { Do-Autostart $false; Read-Host "  Enter to close" | Out-Null; exit }
}

while ($true) {
    Show-Status
    Write-Host "  [S] start   [X] stop   [R] restart   [T] token check/refresh   [F] fill data gaps" -ForegroundColor White
    Write-Host "  [O] open dashboard   [A] autostart on   [D] autostart off   [Enter] refresh   [Q] quit" -ForegroundColor White
    $k = (Read-Host "  choice").Trim().ToUpper()
    switch ($k) {
        "S" { Do-Start;   Read-Host "  Enter" | Out-Null }
        "X" { Do-Stop;    Read-Host "  Enter" | Out-Null }
        "R" { Do-Restart; Read-Host "  Enter" | Out-Null }
        "T" { Do-Token;   Read-Host "  Enter" | Out-Null }
        "F" { Do-Fill;    Read-Host "  Enter" | Out-Null }
        "O" { Do-Open }
        "A" { Do-Autostart $true;  Read-Host "  Enter" | Out-Null }
        "D" { Do-Autostart $false; Read-Host "  Enter" | Out-Null }
        "Q" { exit }
        default { }
    }
}
