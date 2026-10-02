# Turns the pc-waker agent on or off.
# ON:  a scheduled task starts the agent at login and re-checks every 5 minutes, restarting it if it
#      died (the agent's mutex makes extra starts exit at once). The task, not whoever ran this
#      script, owns the agent process, so closing Claude or a terminal can't take it down.
#      conhost --headless keeps it from flashing a console window.
# OFF: removes the task (and the older Startup-folder shortcut) and stops the agent.
$here = Split-Path -Parent $MyInvocation.MyCommand.Path
$task = 'pc-waker agent'
$oldLnk = Join-Path ([Environment]::GetFolderPath('Startup')) 'pc-waker agent.lnk'
$agent = Join-Path $here 'pc-agent.ps1'

function Stop-Agent {
    Get-CimInstance Win32_Process -Filter "Name='powershell.exe'" |
        Where-Object { $_.CommandLine -like '*pc-agent.ps1*' } |
        ForEach-Object { Stop-Process -Id $_.ProcessId -Force }
}

if (Get-ScheduledTask -TaskName $task -ErrorAction SilentlyContinue) {
    Unregister-ScheduledTask -TaskName $task -Confirm:$false
    if (Test-Path -LiteralPath $oldLnk) { Remove-Item -LiteralPath $oldLnk }
    Stop-Agent
    Write-Host 'pc-waker agent is now OFF (stopped, and will not start again).'
    exit
}

if (-not (Test-Path -LiteralPath (Join-Path $here 'agent.json'))) {
    Write-Host 'agent.json is missing. See README.md, section "PC agent".'
    exit 1
}
$action = New-ScheduledTaskAction -Execute "$env:SystemRoot\System32\conhost.exe" `
    -Argument "--headless `"$env:SystemRoot\System32\WindowsPowerShell\v1.0\powershell.exe`" -NoProfile -ExecutionPolicy Bypass -File `"$agent`"" `
    -WorkingDirectory $here
$every5 = New-ScheduledTaskTrigger -Once -At (Get-Date).AddMinutes(1) -RepetitionInterval (New-TimeSpan -Minutes 5)
$atLogon = New-ScheduledTaskTrigger -AtLogOn -User "$env:USERDOMAIN\$env:USERNAME"
$settings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -StartWhenAvailable `
    -MultipleInstances IgnoreNew -ExecutionTimeLimit ([TimeSpan]::Zero)
try {
    Register-ScheduledTask -TaskName $task -Action $action -Trigger @($atLogon, $every5) -Settings $settings `
        -Description 'Starts the pc-waker status agent and restarts it if it stops.' -ErrorAction Stop | Out-Null
} catch {
    # A logon trigger can need admin rights; the 5-minute check alone still covers login (within 5 min).
    Register-ScheduledTask -TaskName $task -Action $action -Trigger $every5 -Settings $settings `
        -Description 'Starts the pc-waker status agent and restarts it if it stops.' | Out-Null
    Write-Host '(No logon trigger without admin rights: the agent starts within 5 minutes of login.)'
}
if (Test-Path -LiteralPath $oldLnk) { Remove-Item -LiteralPath $oldLnk }   # replaced by the task
Stop-Agent
Start-ScheduledTask -TaskName $task
Write-Host 'pc-waker agent is now ON (started by Task Scheduler, checked every 5 minutes).'
