# Reports Claude Remote Control sessions (with a short preview of each chat) and Apollo's service
# state to pc-waker on the Pi, and applies the PC lights state the page asks for.
# It pushes a report every 15 s (and about 1 s after any Claude session changes state), so the PC
# needs no open inbound port and no firewall rule. Runs as the scheduled task 'pc-waker agent'.
$here = Split-Path -Parent $MyInvocation.MyCommand.Path
$cfg = Get-Content -LiteralPath (Join-Path $here 'agent.json') -Raw | ConvertFrom-Json
$log = Join-Path $here 'agent.log'
$sessionsDir = Join-Path $env:USERPROFILE '.claude\sessions'
$projectsDir = Join-Path $env:USERPROFILE '.claude\projects'
$openrgb = Join-Path $here 'OpenRGB\OpenRGB Windows 64-bit\OpenRGB.exe'
$headers = @{ Authorization = "Bearer $($cfg.token)" }
$bootTime = (Get-CimInstance Win32_OperatingSystem).LastBootUpTime
$started = Get-Date

# One agent at a time, even if started twice.
$mutex = New-Object System.Threading.Mutex($false, 'Local\pc-waker-agent')
if (-not $mutex.WaitOne(0)) { exit }

function Write-Log($msg) { Add-Content -LiteralPath $log "$(Get-Date -Format s) $msg" }
Write-Log "agent started (pid $PID)"
# Leave a trace if something ever kills the loop with a terminating error.
trap { Write-Log "agent stopped by error: $_"; break }

# Seconds since the last keyboard/mouse input in this Windows session (includes input streamed
# through Apollo). The Pi uses it to hold Claude notifications while someone is at the PC.
Add-Type -Namespace PcWaker -Name Input -MemberDefinition @'
[StructLayout(LayoutKind.Sequential)] struct LASTINPUTINFO { public uint cbSize; public uint dwTime; }
[DllImport("user32.dll")] static extern bool GetLastInputInfo(ref LASTINPUTINFO info);
public static uint IdleMs() {
    var i = new LASTINPUTINFO(); i.cbSize = (uint)Marshal.SizeOf(i);
    if (!GetLastInputInfo(ref i)) return 0;
    return unchecked((uint)Environment.TickCount - i.dwTime);
}
'@

# ---- chats: name, what it is doing now, last few messages ---------------------------------
# Each transcript keeps a running summary plus how far it has been read, so a growing
# multi-MB transcript only costs its new lines on each 15 s tick.
$chatState = @{}   # sessionId -> state

function Limit-Text($text, $max) {
    $text = ($text -replace '\s+', ' ').Trim()
    if ($text.Length -gt $max) { $text.Substring(0, $max) + '...' } else { $text }
}

function Get-MessageText($entry) {
    if ($entry.isMeta) { return $null }
    $content = $entry.message.content
    $text = if ($content -is [string]) { $content } else {
        (@($content) | Where-Object { $_.type -eq 'text' } | ForEach-Object { $_.text }) -join "`n"
    }
    # Skip injected blocks such as <command-name> or <system-reminder>.
    if (-not $text -or -not $text.Trim() -or $text.TrimStart().StartsWith('<')) { return $null }
    return $text
}

function Get-ToolActivity($block) {
    $in = $block.input
    $name = $block.name -replace '^mcp__[^_]+(_[^_]+)*?__', ''
    $leaf = { param($path) if ($path) { Split-Path $path -Leaf } else { '' } }
    switch -Regex ($block.name) {
        '^(Bash|PowerShell)$'        { if ($in.description) { return "Running: $($in.description)" }; return "Running: $(Limit-Text $in.command 70)" }
        '^Read$'                     { return "Reading $(& $leaf $in.file_path)" }
        '^(Edit|Write|NotebookEdit)$' { return "Editing $(& $leaf $in.file_path)" }
        '^(Grep|Glob)$'              { return "Searching for $(Limit-Text $in.pattern 50)" }
        '^(Agent|Task)$'             { return "Subagent: $($in.description)" }
        '^WebSearch$'                { return "Searching the web: $(Limit-Text $in.query 60)" }
        '^WebFetch$'                 { return "Reading a web page" }
        '^AskUserQuestion$'          { return 'Waiting for your answer' }
        'Browser|chrome'             { return 'Using the browser' }
        default                      { return "Using $name" }
    }
}

function Add-ChatLine($st, $line) {
    if ($line -notmatch '"type":"(user|assistant)"') { return }
    # Tool results are often huge and never shown, so don't even parse them.
    if ($line -match '^\{"type":"user"' -and $line -match '"tool_result"') { return }
    try { $entry = $line | ConvertFrom-Json } catch { return }
    if ($entry.type -eq 'assistant' -and $entry.isApiErrorMessage) {
        # API errors (rate limit, overload, ...) are written as synthetic assistant messages.
        $text = (@($entry.message.content) | Where-Object { $_.type -eq 'text' } | ForEach-Object { $_.text }) -join ' '
        $st.error = Limit-Text $(if ($text) { $text } else { $entry.error }) 180
        try { $st.errorAt = [DateTimeOffset]::Parse($entry.timestamp).ToUnixTimeSeconds() } catch { $st.errorAt = 0 }
    }
    if ($entry.type -eq 'assistant') {
        foreach ($b in @($entry.message.content)) {
            if ($b.type -eq 'tool_use') { $st.activity = Get-ToolActivity $b }
            elseif ($b.type -eq 'text' -and $b.text -and $b.text.Trim()) { $st.activity = 'Replied: ' + (Limit-Text $b.text 110) }
        }
    }
    $text = Get-MessageText $entry
    if ($text) {
        if ($entry.type -eq 'user') {
            if (-not $st.title) { $st.title = Limit-Text $text 100 }
            $st.activity = 'Working on: ' + (Limit-Text $text 100)
        }
        $st.count++
        $st.messages.Add([pscustomobject]@{ role = $entry.type; text = (Limit-Text $text 300) })
        while ($st.messages.Count -gt 8) { $st.messages.RemoveAt(0) }
    }
}

function Update-Chat($sessionId) {
    $st = $chatState[$sessionId]
    if (-not $st) {
        $file = Get-ChildItem (Join-Path $projectsDir "*\$sessionId.jsonl") -ErrorAction SilentlyContinue | Select-Object -First 1
        if (-not $file) { return $null }
        $st = @{ path = $file.FullName; offset = [long]0; title = ''; count = 0; activity = ''; error = ''; errorAt = 0
                 messages = New-Object System.Collections.Generic.List[object] }
        $chatState[$sessionId] = $st
    }
    try { $len = (Get-Item -LiteralPath $st.path).Length } catch { $chatState.Remove($sessionId); return $null }
    if ($len -lt $st.offset) { $chatState.Remove($sessionId); return (Update-Chat $sessionId) }   # rewritten: start over
    if ($len -gt $st.offset) {
        $fs = [IO.File]::Open($st.path, 'Open', 'Read', 'ReadWrite')
        try {
            [void]$fs.Seek($st.offset, 'Begin')
            $buf = New-Object byte[] ($len - $st.offset)
            $n = 0
            while ($n -lt $buf.Length) { $r = $fs.Read($buf, $n, $buf.Length - $n); if ($r -le 0) { break }; $n += $r }
        } finally { $fs.Dispose() }
        # Only complete lines; a half-written last line is read on the next tick.
        $end = if ($n -gt 0) { [Array]::LastIndexOf($buf, [byte]10, $n - 1) } else { -1 }
        if ($end -ge 0) {
            $st.offset += $end + 1
            foreach ($line in [Text.Encoding]::UTF8.GetString($buf, 0, $end).Split("`n")) { Add-ChatLine $st $line }
        }
    }
    return $st
}

# Newest write to the transcript or to any of its subagents' transcripts, as Unix seconds.
# The Pi calls a working session "stuck" when this stops moving.
function Get-LastWrite($st, $sessionId) {
    $t = (Get-Item -LiteralPath $st.path).LastWriteTimeUtc
    $sub = Join-Path (Split-Path $st.path) "$sessionId\subagents"
    if (Test-Path -LiteralPath $sub) {
        $newest = Get-ChildItem -LiteralPath $sub -Recurse -File -Filter *.jsonl -ErrorAction SilentlyContinue |
            Sort-Object LastWriteTimeUtc -Descending | Select-Object -First 1
        if ($newest -and $newest.LastWriteTimeUtc -gt $t) { $t = $newest.LastWriteTimeUtc }
    }
    return ([DateTimeOffset]$t).ToUnixTimeSeconds()
}

# ---- auto-sleep inputs: what would make sleeping a bad idea, and the power draw ---------------
# The Pi decides; the agent only reports facts and sleeps when the reply says so.
$apolloLog = 'C:\Program Files\Apollo\config\sunshine.log'
$downloadsDir = try {
    [Environment]::ExpandEnvironmentVariables((Get-ItemProperty 'HKCU:\Software\Microsoft\Windows\CurrentVersion\Explorer\User Shell Folders').'{374DE290-123F-4565-9164-39C4925E467B}')
} catch { Join-Path $env:USERPROFILE 'Downloads' }
$rapl = try { New-Object Diagnostics.PerformanceCounter 'Energy Meter', 'Power', 'rapl_package0_pkg' } catch { $null }
$nvidiaSmi = (Get-Command nvidia-smi -ErrorAction SilentlyContinue).Source
$rxSamples = New-Object System.Collections.Generic.Queue[object]
$sleepLog = @()
$lastSleepAt = $null
$sleepLogAt = [datetime]::MinValue

# Stream state from Apollo's log: the last "CLIENT CONNECTED" / "CLIENT DISCONNECTED" line decides.
function Get-ApolloStream {
    $r = @{ active = $false; last_end = $null }
    if (-not (Get-Process sunshine -ErrorAction SilentlyContinue)) { return $r }
    $stamp = { param($text) ([DateTimeOffset][datetime]::ParseExact($text, 'yyyy-MM-dd HH:mm:ss', $null)).ToUnixTimeSeconds() }
    try {
        $fs = [IO.File]::Open($apolloLog, 'Open', 'Read', 'ReadWrite')
        try {
            $head = New-Object byte[] 64; [void]$fs.Read($head, 0, 64)
            $n = [Math]::Min($fs.Length, 65536); [void]$fs.Seek(-$n, 'End')
            $buf = New-Object byte[] $n; [void]$fs.Read($buf, 0, $n)
        } finally { $fs.Dispose() }
        # Apollo starts a new log when it starts: with no stream since, count from its first line.
        $first = [regex]::Match([Text.Encoding]::UTF8.GetString($head), '^\W*\[(\d{4}-\d\d-\d\d \d\d:\d\d:\d\d)')
        if ($first.Success) { $r.last_end = & $stamp $first.Groups[1].Value }
        $pattern = '\[(\d{4}-\d\d-\d\d \d\d:\d\d:\d\d)\.\d+\]: Info: CLIENT (CONNECTED|DISCONNECTED)'
        $ms = [regex]::Matches([Text.Encoding]::UTF8.GetString($buf), $pattern)
        # A long stream logs more than the tail after CONNECTED: then read the whole log.
        if (-not $ms.Count -and $n -eq 65536) {
            $fs = [IO.File]::Open($apolloLog, 'Open', 'Read', 'ReadWrite')
            try { $all = (New-Object IO.StreamReader($fs)).ReadToEnd() } finally { $fs.Dispose() }
            $ms = [regex]::Matches($all, $pattern)
        }
        foreach ($m in $ms) {
            if ($m.Groups[2].Value -eq 'DISCONNECTED') {
                $r.last_end = & $stamp $m.Groups[1].Value
            }
        }
        if ($ms.Count) { $r.active = $ms[$ms.Count - 1].Groups[2].Value -eq 'CONNECTED' }
    } catch {}
    return $r
}

# Bytes per second received by the physical NICs, averaged over the last 1-2 minutes.
function Get-ReceiveRate {
    $total = 0
    foreach ($nic in [Net.NetworkInformation.NetworkInterface]::GetAllNetworkInterfaces()) {
        if ($nic.OperationalStatus -ne 'Up' -or $nic.NetworkInterfaceType -notin 'Ethernet', 'Wireless80211', 'GigabitEthernet') { continue }
        if ($nic.Description -match 'WireGuard|Virtual|Hyper-V|VPN|TAP|Loopback') { continue }
        try { $total += $nic.GetIPStatistics().BytesReceived } catch {}
    }
    $now = Get-Date
    $rxSamples.Enqueue(@($now, $total))
    while ($rxSamples.Count -gt 1 -and ($now - $rxSamples.Peek()[0]).TotalSeconds -gt 120) { [void]$rxSamples.Dequeue() }
    $first = $rxSamples.Peek()
    $secs = ($now - $first[0]).TotalSeconds
    if ($secs -lt 45 -or $total -lt $first[1]) { return $null }
    return [int](($total - $first[1]) / $secs)
}

function Get-UpdateActivity {
    $why = @()
    try { if ((New-Object -ComObject Microsoft.Update.Session).CreateUpdateInstaller().IsBusy) { $why += 'installing Windows updates' } } catch {}
    if (-not $why -and (Get-Process TiWorker -ErrorAction SilentlyContinue)) { $why += 'Windows is installing updates' }
    if (Get-Process MoUsoCoreWorker -ErrorAction SilentlyContinue) { $why += 'Windows Update is working' }
    return $why
}

function Get-DownloadActivity {
    $why = @()
    Get-ChildItem 'HKCU:\Software\Valve\Steam\Apps' -ErrorAction SilentlyContinue | ForEach-Object {
        $a = Get-ItemProperty $_.PSPath -ErrorAction SilentlyContinue
        if ($a.Updating -eq 1) { $why += "Steam is downloading $(if ($a.Name) { $a.Name } else { 'app ' + $_.PSChildName })" }
    }
    # Browser downloads in progress: partial files that are still being written.
    $recent = (Get-Date).AddMinutes(-2)
    $partial = Get-ChildItem -LiteralPath $downloadsDir -File -ErrorAction SilentlyContinue |
        Where-Object { $_.Extension -in '.crdownload', '.part', '.partial', '.download', '.opdownload' -and $_.LastWriteTime -gt $recent }
    if ($partial) { $why += "downloading $(@($partial)[0].Name -replace '\.(crdownload|part|partial|download|opdownload)$', '')" }
    return $why
}

# AI mode (D:\ai-hub\bin\pc-mode.ps1) keeps the PC awake: blocks only while the state says ai AND the model server runs,
# so a crashed script or a stale state can never hold the PC awake.
function Get-AiModeActivity {
    $why = @()
    $dir = if ($env:AIHUB_STATE) { $env:AIHUB_STATE } else { 'D:\ai-hub\state' }
    try {
        $m = (Get-Content -LiteralPath (Join-Path $dir 'pc-mode.json') -Raw -ErrorAction Stop | ConvertFrom-Json).mode
        if ($m -eq 'ai' -and (Get-Process llama-server -ErrorAction SilentlyContinue)) { $why += 'AI mode is on (ai-mode)' }
    } catch {}
    return $why
}

function Get-SleepInputs {
    $stream = Get-ApolloStream
    $gpu = $null
    if ($nvidiaSmi) { try { $gpu = [double]((& $nvidiaSmi --query-gpu=power.draw --format=csv,noheader,nounits) | Select-Object -First 1) } catch {} }
    return @{
        apollo_stream = $stream.active; apollo_last_end = $stream.last_end
        updates = @(Get-UpdateActivity) + @(Get-AiModeActivity); downloads = @(Get-DownloadActivity); rx_bps = Get-ReceiveRate
        cpu_w = if ($rapl) { try { [Math]::Round($rapl.NextValue() / 1000, 1) } catch { $null } } else { $null }
        gpu_w = $gpu
    }
}

# Every sleep and wake from Windows' own resume events (Power-Troubleshooter 1), last 8 days.
function Get-SleepLog {
    @(Get-WinEvent -FilterHashtable @{ LogName = 'System'; ProviderName = 'Microsoft-Windows-Power-Troubleshooter'; Id = 1; StartTime = (Get-Date).AddDays(-8) } -MaxEvents 50 -ErrorAction SilentlyContinue | ForEach-Object {
        $d = @{}; ([xml]$_.ToXml()).Event.EventData.Data | ForEach-Object { $d[$_.Name] = $_.'#text' }
        try {
            [pscustomobject]@{ sleep = [DateTimeOffset]::Parse($d.SleepTime).ToUnixTimeSeconds()
                               wake = [DateTimeOffset]::Parse($d.WakeTime).ToUnixTimeSeconds(); source = $d.WakeSourceText }
        } catch {}
    })
}

# When Windows last entered sleep (Kernel-Power 42), as Unix seconds. The Pi pairs it with the gap
# in reports to log each sleep; the resume event above is not written after every wake.
function Get-LastSleepEntered {
    $e = Get-WinEvent -FilterHashtable @{ LogName = 'System'; ProviderName = 'Microsoft-Windows-Kernel-Power'; Id = 42 } -MaxEvents 1 -ErrorAction SilentlyContinue
    if ($e) { ([DateTimeOffset]$e.TimeCreated).ToUnixTimeSeconds() } else { $null }
}

# ---- PC lights through OpenRGB profiles "on" / "off" (%APPDATA%\OpenRGB\profiles) ----------
$lightsApplied = $null
function Set-PcLights($want) {
    if (-not (Test-Path -LiteralPath $openrgb)) { return $false }
    $p = Start-Process $openrgb -ArgumentList '--noautoconnect', '--profile', $want -WindowStyle Hidden -PassThru
    if (-not $p.WaitForExit(60000)) { $p.Kill(); Write-Log "OpenRGB timed out applying '$want'"; return $false }
    Write-Log "PC lights $want"
    return $true
}

# Session file changes are queued as PowerShell events, so a change made while a report is being
# built is not lost (FileSystemWatcher.WaitForChanged only sees changes during the wait itself).
$watcher = New-Object IO.FileSystemWatcher $sessionsDir, '*.json'
$watcher.NotifyFilter = [IO.NotifyFilters]'FileName, LastWrite'
foreach ($evt in 'Changed', 'Created', 'Deleted', 'Renamed') {
    Register-ObjectEvent $watcher $evt -SourceIdentifier "pcw-sessions-$evt" | Out-Null
}
$watcher.EnableRaisingEvents = $true
$lastError = $null
$lastTick = Get-Date
while ($true) {
    Get-Event | Remove-Event   # changes from now on trigger the next report
    # Re-read the sleep log every 10 min, and right after a resume (the loop was frozen).
    if (((Get-Date) - $sleepLogAt).TotalMinutes -ge 10 -or ((Get-Date) - $lastTick).TotalSeconds -gt 60) {
        $sleepLog = @(Get-SleepLog); $lastSleepAt = Get-LastSleepEntered; $sleepLogAt = Get-Date
    }
    $lastTick = Get-Date
    try {
        # Every live Claude Code session: Remote Control ones and desktop/CLI chats.
        $sessions = @(Get-ChildItem (Join-Path $sessionsDir '*.json') -ErrorAction SilentlyContinue | ForEach-Object {
            try {
                $s = Get-Content -LiteralPath $_.FullName -Raw -Encoding UTF8 | ConvertFrom-Json
                $p = Get-Process -Id $s.pid -ErrorAction SilentlyContinue
                if ($p -and $p.ProcessName -eq 'claude') {
                    $st = Update-Chat $s.sessionId
                    # Desktop chats carry a real title; Remote Control ones only a derived "folder-xx" name.
                    $title = if ($s.nameSource -ne 'derived' -and $s.name) { $s.name } elseif ($st -and $st.title) { $st.title } else { $s.name }
                    [pscustomobject]@{
                        id = $s.sessionId; name = $s.name; title = $title; cwd = $s.cwd; status = $s.status
                        waiting_for = $s.waitingFor; status_at = $s.statusUpdatedAt
                        last_write = if ($st -and $s.status -eq 'busy') { Get-LastWrite $st $s.sessionId } else { $null }
                        error = if ($st) { $st.error } else { '' }; error_at = if ($st) { $st.errorAt } else { 0 }
                        started = $s.startedAt; updated = $s.updatedAt
                        kind = switch ($s.entrypoint) { 'sdk-cli' { 'remote' } 'claude-desktop' { 'desktop' } default { 'cli' } }
                        activity = if ($st) { $st.activity } else { '' }
                        chat = @{ count = $(if ($st) { $st.count } else { 0 }); messages = @(if ($st) { $st.messages }) }
                    }
                }
            } catch {}
        })
        $servers = @(Get-CimInstance Win32_Process -Filter "Name='claude.exe'" |
            Where-Object { $_.CommandLine -match '\s(rc|remote-control)(\s|$)' }).Count
        $apollo = Get-Service ApolloService -ErrorAction SilentlyContinue
        # The PC's own addresses, so the Pi knows the current DHCP IP without a reservation.
        $nics = @(Get-NetAdapter -Physical -ErrorAction SilentlyContinue | Where-Object Status -eq 'Up' | ForEach-Object {
            $ip = Get-NetIPAddress -InterfaceIndex $_.ifIndex -AddressFamily IPv4 -ErrorAction SilentlyContinue |
                Where-Object { $_.PrefixOrigin -ne 'WellKnown' } | Select-Object -First 1
            if ($ip) { [pscustomobject]@{ mac = $_.MacAddress; ip = $ip.IPAddress } }
        })

        $report = @{
            sessions       = $sessions
            nics           = $nics
            rc_servers     = $servers
            apollo_service = if ($apollo) { $apollo.Status.ToString() } else { 'missing' }
            uptime_s       = [int]((Get-Date) - $bootTime).TotalSeconds
            pc_lights      = $lightsApplied
            input_idle_s   = [int]([PcWaker.Input]::IdleMs() / 1000)
            sleep_inputs   = Get-SleepInputs
            sleeps         = $sleepLog
            last_sleep_at  = $lastSleepAt
        }
        $json = ConvertTo-Json -InputObject $report -Depth 6 -Compress
        $reply = Invoke-RestMethod -Uri $cfg.url -Method Post -Headers $headers -TimeoutSec 5 `
            -ContentType 'application/json; charset=utf-8' -Body ([Text.Encoding]::UTF8.GetBytes($json))
        if ($lastError) { Write-Log 'reporting again'; $lastError = $null }

        # Auto-sleep: the Pi has checked everything and warned the phone 2 minutes ago.
        # Last local guard: nobody touched the PC in the meantime.
        if ($reply.sleep -eq $true) {
            $idleNow = [PcWaker.Input]::IdleMs() / 1000
            if ($idleNow -ge 60) {
                Write-Log "auto-sleep: sleeping (no input for $([int]($idleNow / 60)) min)"
                Add-Type -AssemblyName System.Windows.Forms
                [void][System.Windows.Forms.Application]::SetSuspendState([System.Windows.Forms.PowerState]::Suspend, $false, $false)
                Write-Log 'auto-sleep: resumed'
                $sleepLogAt = [datetime]::MinValue
            } else {
                Write-Log "auto-sleep: skipped, the PC was used $([int]$idleNow) s ago"
            }
        }

        # Apply the lights state the page asked for. Wait 60 s after start (login), so the vendor
        # RGB apps have applied their own lighting first and don't override ours right after.
        $want = $reply.pc_lights
        if ($want -in 'on', 'off' -and $want -ne $lightsApplied -and ((Get-Date) - $started).TotalSeconds -ge 60) {
            if (Set-PcLights $want) { $lightsApplied = $want }
        }
    } catch {
        # Log only when the error changes, so a Pi outage doesn't fill the disk.
        $msg = $_.Exception.Message
        if ($msg -ne $lastError) { Write-Log $msg; $lastError = $msg }
    }
    # Report again after 15 s, or about 1 s after any session file changes (a session started
    # working, finished or is waiting for permission), so phone notifications are near-instant.
    if (Wait-Event -Timeout 15) { Start-Sleep -Milliseconds 800 }   # let a burst of writes settle
}
