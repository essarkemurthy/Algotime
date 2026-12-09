# scripts/algotime_lib.ps1
# Shared helpers for the supervisor, the control panel and the installer.
# Dot-source it:   . (Join-Path $PSScriptRoot "algotime_lib.ps1")
#
# Nothing here prints secrets: credentials are masked to their last 4 characters.

$script:Repo    = Split-Path -Parent $PSScriptRoot
$script:Py      = Join-Path $script:Repo ".venv\Scripts\python.exe"
$script:LogDir  = Join-Path $script:Repo "logs"
$script:DataDir = Join-Path $script:Repo "data"
$script:Port    = 8000
$script:Base    = "http://127.0.0.1:$script:Port"
$script:SupervisorTask = "AlgotimeSupervisor"
$script:TokenTask      = "AlgoTradeDailyToken"

if (-not (Test-Path $script:LogDir))  { New-Item -ItemType Directory $script:LogDir  | Out-Null }
if (-not (Test-Path $script:DataDir)) { New-Item -ItemType Directory $script:DataDir | Out-Null }

function Write-AlgoLog {
    param([string] $File, [string] $Message)
    $line = "{0}  {1}" -f (Get-Date -Format "yyyy-MM-dd HH:mm:ss"), $Message
    Add-Content -Path (Join-Path $script:LogDir $File) -Value $line -Encoding utf8
    return $line
}

function Get-Masked {
    param([string] $Value, [int] $Keep = 4)
    if (-not $Value) { return "(not set)" }
    if ($Value.Length -le $Keep) { return ("*" * $Value.Length) }
    return ("*" * 6) + $Value.Substring($Value.Length - $Keep)
}

function Read-DotEnv {
    # .env -> hashtable. Values stay in memory only; callers mask before printing.
    $out = @{}
    $f = Join-Path $script:Repo ".env"
    if (-not (Test-Path $f)) { return $out }
    foreach ($line in Get-Content $f -Encoding utf8) {
        $s = $line.Trim()
        if (-not $s -or $s.StartsWith("#") -or -not $s.Contains("=")) { continue }
        $k, $v = $s.Split("=", 2)
        $out[$k.Trim()] = $v.Trim()
    }
    return $out
}

function Get-DbUrlParts {
    # postgresql://user:pass@host:port/db -> parts with the password masked
    param([string] $Url)
    if (-not $Url) { return $null }
    try {
        $u = [System.Uri] $Url
        $user, $pass = ($u.UserInfo -split ":", 2)
        return [pscustomobject]@{
            scheme = $u.Scheme; host = $u.Host; port = $u.Port
            database = $u.AbsolutePath.TrimStart("/"); user = $user
            password = (Get-Masked $pass)
        }
    } catch { return $null }
}

function Get-AppProcesses {
    # Every python from this repo's venv that belongs to the dashboard: app.py
    # itself (it spawns one child with the same command line) and the gap-fill
    # helpers it launches.
    param([string] $Pattern = 'app\.py|update_all\.py|derive_15m\.py')
    $venv = $script:Py.ToLower()
    @(Get-CimInstance Win32_Process -Filter "Name = 'python.exe'" -ErrorAction SilentlyContinue |
        Where-Object {
            $_.CommandLine -and $_.CommandLine -match $Pattern -and
            $_.ExecutablePath -and $_.ExecutablePath.ToLower() -eq $venv
        })
}

function Get-AppProcess {
    # The main dashboard process: the oldest app.py (its child has the same command line).
    Get-AppProcesses -Pattern 'app\.py' | Sort-Object CreationDate | Select-Object -First 1
}

function Test-PortListening {
    [bool](Get-NetTCPConnection -LocalPort $script:Port -State Listen -ErrorAction SilentlyContinue)
}

function Get-AppStatus {
    # /api/status or $null when the app does not answer.
    try { Invoke-RestMethod "$script:Base/api/status" -TimeoutSec 8 } catch { $null }
}

function Get-Json {
    param([string] $Path, [int] $Timeout = 15)
    try { Invoke-RestMethod "$script:Base$Path" -TimeoutSec $Timeout } catch { $null }
}

function Start-App {
    # Detached so it outlives the caller. Returns the new process id or $null.
    param([string] $Reason = "manual")
    if (Get-AppProcess) { return (Get-AppProcess).ProcessId }
    if (-not (Test-Path $script:Py)) { throw "venv python missing at $script:Py" }
    $stamp  = Get-Date -Format "yyyyMMdd_HHmmss"
    $appLog = Join-Path $script:LogDir "app_$stamp.log"
    $p = Start-Process -FilePath $script:Py -ArgumentList "app.py" -WorkingDirectory $script:Repo `
            -WindowStyle Hidden -PassThru `
            -RedirectStandardOutput $appLog `
            -RedirectStandardError ($appLog -replace '\.log$', '.err.log')
    Write-AlgoLog "supervisor.log" ("started app.py pid={0} reason={1} log={2}" -f $p.Id, $Reason, $appLog) | Out-Null
    return $p.Id
}

function Stop-App {
    # Stop whatever holds the port, then the app process if it is still there.
    $stopped = @()
    $conns = Get-NetTCPConnection -LocalPort $script:Port -State Listen -ErrorAction SilentlyContinue
    foreach ($procId in ($conns.OwningProcess | Select-Object -Unique)) {
        Stop-Process -Id $procId -Force -ErrorAction SilentlyContinue; $stopped += $procId
    }
    foreach ($p in (Get-AppProcesses)) {
        Stop-Process -Id $p.ProcessId -Force -ErrorAction SilentlyContinue; $stopped += $p.ProcessId
    }
    for ($i = 0; $i -lt 20; $i++) {
        if (-not (Test-PortListening) -and -not (Get-AppProcess)) { break }
        Start-Sleep -Milliseconds 500
    }
    if ($stopped.Count) { Write-AlgoLog "supervisor.log" ("stopped app pid(s) {0}" -f ($stopped -join ",")) | Out-Null }
    return $stopped
}

function Wait-AppUp {
    # True once /api/status answers (connected or not), within $Seconds.
    param([int] $Seconds = 180)
    $deadline = (Get-Date).AddSeconds($Seconds)
    while ((Get-Date) -lt $deadline) {
        if (Get-AppStatus) { return $true }
        Start-Sleep -Seconds 3
    }
    return $false
}

function Test-TokenValid {
    # preflight_token.py --check: exit 0 = usable session. Never prompts.
    $pre = Join-Path $script:Repo "scripts\preflight_token.py"
    if (-not (Test-Path $pre)) { return $false }
    $out = & $script:Py $pre "--check" 2>&1
    return ($LASTEXITCODE -eq 0)
}

function Push-TokenToApp {
    # Hand the credentials in .env / data/setup.json to the running app so it
    # reconnects without a restart (same call morning_start.py makes).
    $env_ = Read-DotEnv
    $setup = @{}
    $sf = Join-Path $script:DataDir "setup.json"
    if (Test-Path $sf) { try { $setup = (Get-Content $sf -Raw | ConvertFrom-Json).broker } catch {} }
    $key    = $env_["BREEZE_API_KEY"];       if (-not $key)    { $key    = $setup.api_key }
    $secret = $env_["BREEZE_API_SECRET"];    if (-not $secret) { $secret = $setup.api_secret }
    $token  = $env_["BREEZE_SESSION_TOKEN"]; if (-not $token)  { $token  = $setup.session_token }
    if (-not ($key -and $secret -and $token)) { return $false }
    $body = @{ type = "icici"; api_key = $key; api_secret = $secret; session_token = $token } | ConvertTo-Json
    try {
        $r = Invoke-RestMethod "$script:Base/api/setup/broker/save" -Method Post -ContentType "application/json" `
                -Body $body -TimeoutSec 120
        # app.py answers {ok, connected[, error]} and, once connected, runs its
        # own once-a-day gap fill.
        return [bool]$r.connected
    } catch { return $false }
}

function Invoke-GapFill {
    # Forward gap-fill of every stored symbol/interval, then rebuild 15m locally.
    param([int] $Days = 7, [string] $Reason = "manual")
    $ua  = Join-Path $script:Repo "scripts\update_all.py"
    $d15 = Join-Path $script:Repo "scripts\derive_15m.py"
    Write-AlgoLog "supervisor.log" ("gap fill start days={0} reason={1}" -f $Days, $Reason) | Out-Null
    $out = & $script:Py $ua "--days" $Days "--no-futures" 2>&1
    $rc = $LASTEXITCODE
    $last = ($out | Select-Object -Last 1)
    if ($rc -eq 0 -and (Test-Path $d15)) { & $script:Py $d15 "--days" 7 2>&1 | Out-Null }
    Write-AlgoLog "supervisor.log" ("gap fill rc={0} {1}" -f $rc, $last) | Out-Null
    return [pscustomobject]@{ rc = $rc; last = $last }
}

function Get-TaskSummary {
    param([string] $Name)
    $t = Get-ScheduledTask -TaskName $Name -ErrorAction SilentlyContinue
    if (-not $t) { return "not installed" }
    $i = $t | Get-ScheduledTaskInfo
    return ("{0}; next {1}; last {2} (rc {3})" -f $t.State, $i.NextRunTime, $i.LastRunTime, $i.LastTaskResult)
}

function Test-TradingWindow {
    # Weekday, 07:30-15:30 local: the only time a token prompt is worth raising.
    $n = Get-Date
    if ($n.DayOfWeek -in 'Saturday', 'Sunday') { return $false }
    $m = $n.Hour * 60 + $n.Minute
    return ($m -ge 450 -and $m -le 930)
}
