# Minimal US-RTH gate for the live probe. Does NOT place orders itself.
# Starts main.py only inside America/New_York 09:30-16:00; stops outside.
# Dexter still presses Ctrl+C / watches $5 day loss manually — engine has no day-loss kill yet.
$ErrorActionPreference = "Stop"
Set-Location -LiteralPath "D:\vibe coding\entropy"
$py = ".\.venv\Scripts\python.exe"
while ($true) {
  $ny = [System.TimeZoneInfo]::ConvertTimeBySystemTimeZoneId([DateTime]::UtcNow, "Eastern Standard Time")
  $start = $ny.Date.AddHours(9).AddMinutes(30)
  $end = $ny.Date.AddHours(16)
  $open = ($ny -ge $start -and $ny -lt $end -and [int]$ny.DayOfWeek -ge 1 -and [int]$ny.DayOfWeek -le 5)
  if (-not $open) {
    Write-Host ("[{0} ET] outside RTH — waiting (BJ approx 21:30-04:00 next day in EDT)" -f $ny.ToString("yyyy-MM-dd HH:mm"))
    Start-Sleep -Seconds 60
    continue
  }
  Write-Host ("[{0} ET] RTH open — starting live probe" -f $ny.ToString("yyyy-MM-dd HH:mm"))
  $p = Start-Process -FilePath $py -ArgumentList @("main.py","--symbol","SNDK","--hedge","lighter","--no-dashboard") -WorkingDirectory (Get-Location) -PassThru -NoNewWindow
  while (-not $p.HasExited) {
    $ny = [System.TimeZoneInfo]::ConvertTimeBySystemTimeZoneId([DateTime]::UtcNow, "Eastern Standard Time")
    $end = $ny.Date.AddHours(16)
    if ($ny -ge $end) {
      Write-Host "RTH end — stopping probe (flat inventory yourself if needed)"
      Stop-Process -Id $p.Id -Force
      break
    }
    Start-Sleep -Seconds 30
  }
  Start-Sleep -Seconds 60
}
