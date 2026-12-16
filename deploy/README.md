# Running the signal monitor as a service

The monitor is a long-running `python -m algotime.monitor …` process. It sleeps outside
09:10–15:35 IST on trading days, so it can run around the clock. It needs: the repo, its
`.venv`, `.env` with Breeze keys plus `TELEGRAM_BOT_TOKEN` / `TELEGRAM_CHAT_ID`, and a
`config.yaml` (copy `config.example.yaml`). Logs rotate at 5 MB × 7 in `logs/monitor.log`;
alerts and decisions are in `data/monitor_journal.sqlite`.

## Windows (Task Scheduler, this PC)

Registered the same way as the dashboard's supervisor task: at logon, no time limit,
restarted by the scheduler if it dies. Run once in an elevated-or-not PowerShell:

```powershell
$repo = "D:\repos\Algotime"
$py   = "$repo\.venv\Scripts\python.exe"
$act  = New-ScheduledTaskAction -Execute $py -WorkingDirectory $repo `
          -Argument "-m algotime.monitor --strategy orbx15 --config config.yaml"
$trg  = New-ScheduledTaskTrigger -AtLogOn -User "$env:USERDOMAIN\$env:USERNAME"
$trg.Delay = "PT60S"
$set  = New-ScheduledTaskSettingsSet -ExecutionTimeLimit ([TimeSpan]::Zero) `
          -RestartCount 10 -RestartInterval (New-TimeSpan -Minutes 1) `
          -MultipleInstances IgnoreNew -StartWhenAvailable -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries
$pri  = New-ScheduledTaskPrincipal -UserId "$env:USERDOMAIN\$env:USERNAME" -LogonType Interactive -RunLevel Limited
Register-ScheduledTask -TaskName "AlgotimeMonitor" -Action $act -Trigger $trg -Settings $set -Principal $pri -Force
Start-ScheduledTask -TaskName "AlgotimeMonitor"
```

Stop / status / remove:

```powershell
Stop-ScheduledTask AlgotimeMonitor
Get-ScheduledTask AlgotimeMonitor | Get-ScheduledTaskInfo
Unregister-ScheduledTask AlgotimeMonitor -Confirm:$false
```

The morning token flow is unchanged: when Breeze rejects the stored session the monitor
sends `SESSION EXPIRED` and retries every 2 minutes, reading `.env` again each time, so the
existing `daily_token.ps1` prompt (or the Algotime Control panel, key T) is all you need.

## Linux VPS (systemd)

```ini
# /etc/systemd/system/algotime-monitor.service
[Unit]
Description=Algotime NIFTY signal monitor (alerts only)
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
User=algotime
WorkingDirectory=/opt/algotime
EnvironmentFile=/opt/algotime/.env
ExecStart=/opt/algotime/.venv/bin/python -m algotime.monitor --strategy orbx15 --config config.yaml
Restart=always
RestartSec=30
TimeZone=Asia/Kolkata
StandardOutput=append:/opt/algotime/logs/monitor.stdout.log
StandardError=append:/opt/algotime/logs/monitor.stdout.log

[Install]
WantedBy=multi-user.target
```

```bash
sudo timedatectl set-timezone Asia/Kolkata      # the monitor uses local time for the session
sudo systemctl daemon-reload && sudo systemctl enable --now algotime-monitor
journalctl -u algotime-monitor -f
```

Log rotation for the stdout file (the monitor's own `logs/monitor.log` rotates itself):

```
# /etc/logrotate.d/algotime-monitor
/opt/algotime/logs/monitor.stdout.log { weekly rotate 8 compress missingok notifempty copytruncate }
```

## Bitcoin monitor (second task)

Same recipe with `-Argument "-m algotime.monitor --config config.btc.yaml"` and
`-TaskName "AlgotimeMonitorBTC"`. It never sleeps (24x7 market), logs to
`logs/monitor_btc.log`, journals to `data/monitor_btc_journal.sqlite`, and needs only
`DELTA_API_KEY` / `DELTA_API_SECRET` (read permission) in `.env`, or nothing at all for public
candles. Check first with `python scripts/delta_check.py`. On Linux copy the unit as
`algotime-monitor-btc.service` with the same argument change.

## Checks after the first start

- `logs/monitor.log` shows `loaded <id> … status=…` for each strategy (a FAILED strategy is
  `REFUSED` and the process exits with code 2 if nothing is left).
- Telegram receives `alive HH:MM, last bar …` every 30 minutes during the session.
- `sqlite3 data/monitor_journal.sqlite 'select count(*) from signals'` grows on signal days.
- `python scripts/replay.py --date <yesterday> --strategy <id>` reproduces yesterday's alerts.
