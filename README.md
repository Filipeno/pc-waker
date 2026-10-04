# pc-waker

A small web page on the Raspberry Pi. Open it on your phone to wake the Windows PC with Wake-on-LAN
and see whether it is on, whether Apollo is up, and which Claude Remote Control sessions are running.

```
phone ──WireGuard (router)──▶ Pi :8765  ── magic packet (UDP broadcast) ──▶ PC NIC
                                  ▲   ── ping + TCP 47990 probe ─────────▶ PC
                                  └──── status report every 15 s ◀──────── PC agent (PowerShell)
```

- **Pi side** (`pi/`): one Python file, standard library only, so there is nothing to install on the
  Pi's 32-bit ARM. It runs as the systemd service `pc-waker`.
- **PC side** (`pc/`): `pc-agent.ps1` pushes a status report to the Pi. The PC therefore needs no open
  inbound port and no firewall rule, and admin rights are not needed.

## Finishing the setup

`finish-setup/` holds the steps that need you: a password you choose, a UAC click, the router login,
and the BIOS. Run them in order: `1 Set password.cmd`, `2 Disable pattern wake.cmd`, then follow
`3 MikroTik and BIOS.txt` (the router is a MikroTik), then `4 Test wake from shutdown.cmd`. Step 4
shuts the PC down, and the result pops up once at your next login.

## Addresses

| | |
|---|---|
| Page | `http://192.168.3.4:8765` (LAN, or over the router's WireGuard VPN) |
| PC | found by MAC, no fixed IP needed (currently `192.168.3.43`). Wired `AA:BB:CC:DD:EE:01`, Wi-Fi `AA:BB:CC:DD:EE:02` |
| Pi | `192.168.3.4` (eth0), deployed in `/home/filip/pc-waker` |
| Apollo web UI | TCP `47990` on the PC |

## What the page shows

- **PC**: ping reply and latency, plus uptime since boot (from the agent).
- **Apollo**: whether the web UI port 47990 accepts a TCP connection, and the `ApolloService` state
  reported by the agent.
- **Claude sessions**: live sessions spawned by `claude remote-control`, with idle/busy state, and the
  number of Remote Control server processes. A live session is a `~/.claude/sessions/*.json` entry with
  `entrypoint = sdk-cli` whose process is still alive. (`remote-sessions/start-remote-sessions.ps1` no longer
  uses this rule: a server can be alive with zero sessions, so it checks the server pid in
  `~/.claude/projects/<folder>/bridge-pointer.json` instead.)
- "Agent not reporting" while the PC answers ping usually means the PC is at the login screen:
  the agent and the sessions only start after you log in.

The page polls every 5 s (every 2 s while waking) and **stops polling while the tab is hidden**.
The Pi only probes the PC while someone has the page open.

## Lights, chats and the phone icon

- **Claude sessions dropdown**: grouped by folder. A folder shows a *Remote Control* badge when a
  `claude remote-control` server runs there. Inside each folder is every live chat: desktop-app chats
  (with their real names) and Remote Control chats (named after their first prompt). Each chat shows
  working/idle, **what it is doing now** (for example "Running: ...", "Editing file.py", "Replied: ..."),
  and when it was last active. Tap a chat for its last 8 messages. Idle Remote Control sessions with
  no messages are the server waiting for a chat and are not listed. The agent reads
  `~/.claude/projects/*/<sessionId>.jsonl` **incrementally** (only bytes added since the last tick).
  A 4 MB transcript costs about 300 ms once, then about 2 ms per tick. Chat previews live only in the
  Pi's memory and are shown only after login.
- **PC lights** (switch on the page): the Pi stores the wanted state in `/var/lib/pc-waker/pc-lights`
  and returns it in its reply to each agent report. The agent then loads the OpenRGB profile `on` or
  `off` with the portable OpenRGB 1.0 in `pc/OpenRGB/` (downloaded from codeberg.org, SHA-256
  `182A52A3...192E90`). Profiles are in `%APPDATA%\OpenRGB\profiles`:
  - `off` = GPU `Off`, motherboard Static black.
  - `on` = GPU `Rainbow`, motherboard `Color Cycle`. To change it, open `OpenRGB.exe`, set the look,
    and save the profile as `on`.
  - Controlled devices: the Gigabyte B650 board (ITE 048D:5702, including its ARGB headers) and the
    MSI GTX 1660 SUPER Gaming X. **Not controlled**: the ROG Harpe Ace Mini mouse (no OpenRGB driver,
    stays with Armoury Crate), and RAM (needs the PawnIO driver; the Kingston part number suggests
    non-RGB modules anyway).
  - After login the agent waits 60 s before applying, so the vendor apps (Gigabyte Control Center,
    MSI Center) have set their own lighting first and don't override it right after. If a vendor
    app still takes the lights back, turn its lighting off in that app.
- **Pi lights** (switch on the page, or `sudo pi-leds on|off` over SSH): the green ACT, red PWR
  and both Ethernet jack LEDs. Board LEDs use `/sys/class/leds`. The jack LEDs use the BCM54213PE
  PHY's LED selector (MII reg 0x1C, shadow 0x0D: `0xEE` = off, `0xAA` = Pi default), so no reboot
  is needed. `pi-leds.service` re-applies the choice at boot. The page can't write `/sys`; it writes
  `on`/`off` to `/var/lib/pc-waker/pi-leds-request`, and the root unit `pi-leds-request.path` applies it.
- **Case front-panel LEDs** (blue power LED, blinking drive-activity LED): wired straight to the
  motherboard's front-panel header, so no software or BIOS setting can turn them off. Cover them with
  tape or an LED-dimming sticker, or unplug the PLED and HDD LED connectors (never the power switch).
- **Phone icon**: `manifest.webmanifest` plus PNG icons (192, 512, 512 maskable), `apple-touch-icon.png`
  and `favicon.ico`, all served without login. The old shortcut showed Portainer's icon (another app on
  the same Pi). Delete the shortcut and add it to the home screen again to pick up the new icon.

## Android app (`android/`)

`PC-Waker.apk` (about 53 KB) wraps the page in a WebView and starts the VPN when needed:

1. On launch it asks the Pi for `/manifest.webmanifest`. If the Pi answers (home Wi-Fi, or the VPN is
   already up), it opens the page straight away.
2. If the Pi doesn't answer, it asks the official WireGuard app to bring the saved tunnel **up**
   (`SET_TUNNEL_UP`). It never sends `SET_TUNNEL_DOWN` any more: WireGuard's remote-control receiver
   starts its VPN service with a plain `startService()`, which Android 8+ refuses while WireGuard is in
   the background ("Not allowed to start service ... app is in background"). So "down" works but "up"
   may not, and the 2026-09-25 "restart" (down, then up) left filip's tunnel off on 2026-09-28.
   - If WireGuard is exempt from battery optimisation (Settings > Apps > WireGuard > Battery >
     Unrestricted), the quiet request is enough.
   - Otherwise, after 5 s, PC Waker opens WireGuard (a foreground app may start its service), sends "up"
     again, waits up to 15 s for the Pi and switches back to itself.
   - If that fails too, it shows a checklist with **Open WireGuard** and **WireGuard battery settings**.
   The tunnel is **left running** (filip's choice).
3. When the app comes back to the foreground it re-checks. While it is open, it probes the Pi every 20 s,
   and after two misses in a row it reconnects the same way.

**Recommended: Android Settings > Network > VPN > WireGuard (gear) > Always-on VPN**. The system then
starts the tunnel itself and restarts it if WireGuard is killed, so PC Waker never has to, and
notifications keep arriving. Leave "Block connections without VPN" off: the tunnel only covers some apps.
The home public IP is static, so the fixed-IP endpoint is fine and no DDNS is needed.

One-time setup on the phone:
- **WireGuard > Settings > Advanced > "Allow remote control apps"**: on. Without it, WireGuard silently
  ignores the request.
- If the tunnel uses split tunnelling ("Applications: N included"), **include PC Waker** in the tunnel's
  application list. Otherwise its traffic bypasses the VPN. The phone tunnel is `klient-3`
  (192.168.33.13, AllowedIPs 192.168.3.0/24 + 192.168.33.0/24).
- On the first remote launch, PC Waker asks for the tunnel name (exactly as it appears in WireGuard) and
  for the "control WireGuard tunnels" permission.
- The login cookie persists, so you log in once.

Download: the page shows **Get the Android app** in Android browsers (hidden inside the app). It
serves `/app/PC-Waker.apk` from `~/pc-waker/downloads/`, login required.

Build (no Gradle, no Android Studio): `android\build.ps1` runs aapt2, javac (with
`core-lambda-stubs.jar`), d8, zipalign and apksigner. It needs JDK 17 and the SDK packages
`platforms;android-35` + `build-tools;35.0.1` in `%LOCALAPPDATA%\Android\Sdk`. **Keep
`android/release.keystore` and `keystore.pass`**: Android only installs an update over the old app when
it is signed with the same key. To ship a build, run `androiduild.ps1 -Release 1.2.0`: it builds that
version and creates the GitHub release `v1.2.0` with `PC-Waker.apk` and `PC-Waker.json` (needs `gh`, logged in
as the repo owner). It also copies both to `~/pc-waker/downloads/` on the Pi for builds older than 1.1.0.

**Auto-update**: every time the app starts, it reads `PC-Waker.json` from the latest GitHub release
(`https://github.com/Filipeno/pc-waker/releases/latest/download/PC-Waker.json`; no VPN or login needed). If
that `versionCode` is higher than the installed one, a small banner at the bottom says "PC Waker 1.2.0 is
available" with **Update** and ✕; it hides itself after 12 s and comes back on the next start. Update
downloads `PC-Waker.apk` from the same release and installs it through Android's PackageInstaller. The
first time, Android asks to allow "install unknown apps" for PC Waker. Android then shows its own "update
this app?" screen. The update replaces the running app, so it closes; open it again. Builds 1.0.261002.x
(before 1.1.0) check the Pi's `/app/version.json` instead and show a dialog; builds older than 1.0.261002
have no updater: install the APK once by hand from the release page.

## Phone notifications

The app shows notifications itself (filip's choice over self-hosted ntfy or Telegram). Nothing goes
through Google/Firebase or any third party, and nothing is published: the phone reaches the Pi over the
WireGuard tunnel like the page does.

```
Claude session file / transcript ──▶ PC agent ──report (≈1 s after a change)──▶ Pi: notify.py
                                                                                 │ event log, dedupe,
phone: NotifyService ◀── long-poll GET /api/events (held up to 240 s) ───────────┘ mute / quiet / away
```

### Claude events (what they are based on)

Checked in the Claude Code 2.1.280 binary and tested live with throwaway headless sessions, not guessed:

| Event | Signal | Test |
|---|---|---|
| **Needs permission / asks you** | `~/.claude/sessions/<pid>.json` has `"status":"waiting"` and `"waitingFor":"permission prompt"` (tool approval) or `"input needed"` (AskUserQuestion, dialogs). Remote Control sessions map their `requires_action` state to this. | Event ~2 s after the prompt |
| **Finished** | status `busy`/`waiting` → `idle`, and the chat has messages. The body is Claude's last reply. | Event ~2 s after the reply |
| **Error** | a transcript line with `"isApiErrorMessage":true` (rate limit, spend limit, bad model, overload...). Only errors < 10 min old count, because the agent re-reads old transcripts after a restart. "Finished" is skipped when an error just ended the turn. | Bad model name; also caught two real spend-limit errors |
| **Session ended while working** | a `busy`/`waiting` session disappears between two reports < 60 s apart (a longer gap means the PC slept). | Killed a busy session: event 8 s later |
| **Stuck** | `busy`, and neither the transcript nor any `<sessionId>/subagents/**.jsonl` was written for *N* min (default 20). Nothing in Claude Code marks "stuck", so this is inferred; the notification shows the last activity (e.g. "Running: npm build") so a long build is easy to recognise. | 5 min threshold, fired on time |

The agent watches `~/.claude/sessions` with queued `FileSystemWatcher` events, so a change is reported
about 1 s later instead of on the next 15 s tick. (`WaitForChanged` alone lost changes made while a report
was being built; the queued events fixed that.)

### No spam

- Each event has a dedupe key (session + kind + the session's `statusUpdatedAt` or the error time) kept in
  `/var/lib/pc-waker/events.json`, so it fires once, also across Pi restarts. On the phone, a newer event of
  the same session replaces the older notification.
- **Mute switch** on the Notifications card: nothing is delivered (events are still listed on the page).
- **Quiet hours** (default 22:00–07:00, Pi time Europe/Prague): events arrive on the "Quiet hours"
  channel, without sound or pop-up.
- **Only when I'm away** (default on): Claude events are held while the PC has had keyboard or mouse
  input in the last 3 min (`GetLastInputInfo`, which also counts input streamed through Apollo).
- The page lists the last 8 events and whether each was sent, sent silently or held (and why).
- After a long disconnect the app gets at most the last 10 events from the last 6 h.

Settings live in `/var/lib/pc-waker/notify-settings.json`. **Send a test notification** on the card
checks the whole path.

### On the phone

`NotifyService` is a foreground service (type `specialUse`) that keeps one request open to
`/api/events?since=<last id>&wait=240`, with the WebView's login cookie. It starts with the app, after a
reboot and after an app update. On a network change (VPN up, Wi-Fi ↔ mobile) it reconnects at once;
otherwise it retries with back-off up to 2 min. Tapping a notification opens the app on
`#s=<sessionId>`: the page expands that chat, scrolls to it and highlights it. Notification buttons (e.g.
**Stay awake**) POST to the Pi with the login cookie; a `cancel` event removes a notification that no longer
applies (e.g. a sleep warning after you touched the PC).

Android requires a visible notification for a service like this: "PC Waker — Connected to the Pi" on the
low "Listening for the Pi" channel (it also says when the Pi is unreachable or you are logged out). Hide it
with a long press > turn off that channel; the service keeps running.

Battery and VPN: the cost is the one open connection, about one small request every 4 min, plus the
tunnel's own keepalive. Notifications only arrive while the tunnel is up; events from while it was down
arrive when it reconnects. On first start the app asks for the notification permission and then for
"run in the background" (battery optimisation exemption). Say yes: without it Doze cuts the connection
and notifications wait until you unlock the phone.

## Automatic sleep

The PC goes to sleep (S3, the only state it can be woken from remotely) when **all** of these hold, for
**N minutes without keyboard or mouse input** (default 30, set on the Auto sleep card):

| Condition | How it is detected (all without admin) |
|---|---|
| No Claude session working **or waiting for you** | session status `busy` / `waiting` (see Phone notifications). Waiting counts too: a Remote Control prompt can't be answered while the PC sleeps. |
| No Apollo stream | the last `CLIENT CONNECTED` / `CLIENT DISCONNECTED` line in `C:\Program Files\Apollo\config\sunshine.log` |
| No Windows update install | `Microsoft.Update.Session` → `CreateUpdateInstaller().IsBusy`, `TiWorker.exe` running (servicing), `MoUsoCoreWorker.exe` running (Update Orchestrator scanning, downloading or installing). `powercfg /requests` would be nicer but needs admin. |
| No big download | receive rate of the physical NICs over the last 1–2 min > 1 MB/s (catches Steam, browsers, Delivery Optimization), plus Steam's `HKCU\Software\Valve\Steam\Apps\*\Updating`, plus browser partial files (`.crdownload`, `.part`...) written in the last 2 min in Downloads |
| Not kept awake | "Keep awake until" on the card, or the notification's **Stay awake 60 min** button |
| Not just woken | a wake counts as activity: after the PC comes back (e.g. woken from the phone), it stays up at least N minutes even though nobody typed |

Two minutes before, the phone gets **"PC goes to sleep in 2 minutes"** with a **Stay awake 60 min** button.
If anything changes in those 2 minutes (input, a session starts working, a download...), the warning is
withdrawn from the phone. The Pi then answers the agent's next report with `sleep: true`; the agent checks
once more that nobody touched the PC in the last minute and calls
`System.Windows.Forms.Application.SetSuspendState(Suspend)`. No Windows power setting is changed:
Windows' own "Sleep after" is and stays **Never**, hibernation stays off. The power plan is
**Ultimate Performance** permanently (filip's choice; gaming mode, which used to switch it, was removed on 2026-09-28).

### Sleep log and savings

The Pi logs every sleep (automatic or not) from the **gap in agent reports**, confirmed by Windows'
"entering sleep" event (Kernel-Power 42, reported by the agent) and a still-growing uptime (same boot, so not a
reboot). The wake time is the first report after the gap; the source is "Wake-on-LAN from the page" when the
Pi sent a packet in between. Windows' resume event (Power-Troubleshooter 1) refines the wake time when it
exists, but it is not written after every wake (missing after the 18:19 sleep on 2026-09-25), so it can't be
the only source. Log: `/var/lib/pc-waker/sleep-log.json`; the card shows the last 8.

"Saved this week" (since Monday 00:00) counts automatic sleeps only:
hours asleep × (awake idle draw − sleep draw).

- **Measured** (by the agent, every report): CPU package power from Windows' RAPL counter
  `\Energy Meter(rapl_package0_pkg)\Power` (no admin needed) and GPU power from `nvidia-smi`. Only samples
  taken while idle (no input 5+ min, no session working, no stream) feed a moving average: about **60 W**
  CPU + GPU on 2026-09-25 (Ryzen 7 7700X ~49 W, GTX 1660 SUPER ~10 W).
- **Estimated**: +20 W for motherboard, RAM, SSDs and fans; 88 % PSU efficiency; 2 W in S3.
  So awake idle ≈ **91 W at the wall**, and each hour asleep saves ≈ **89 Wh**.
  A plug-in power meter would replace the estimates; the constants are at the top of `pi/autosleep.py`.

### Tested (2026-09-25)
- Real cycle with a 5 min limit: warning 19:06:26 → Pi said sleep 19:08:31 → PC asleep 19:08:32 →
  `/api/wake` 19:11:03 → resumed 19:11:06 → logged 19:11:23 as *auto, Wake-on-LAN from the page*.
  After the wake the effective idle restarted from 0 (no immediate re-sleep).
- An earlier unplanned run found that bug: woken at 18:22, re-warned 15 s later because keyboard idle was
  still 143 min. Fixed by the wake grace above.
- Offline simulations: blockers, warning withdrawn on input, stay-awake.
- Right after the resume, "Windows Update is working" (MoUsoCoreWorker) correctly blocked sleep.

## Room sensor (`pi/room.py`)

An ESP32 in the PC room measures Wi-Fi CSI (the firmware and placement guide are in the separate
`room-presence` project) and posts a movement score per second to `POST /api/room`, using
`Authorization: Bearer <ROOM_TOKEN>` (`python3 server.py room-token` creates and prints the token).
The Pi learns the quiet level and decides:

- **Someone is here** (movement in the last 10 min) is an auto-sleep blocker. If the sensor goes
  offline, nothing is blocked and the phone is told after 15 min.
- **Someone came in** (movement after ≥20 min empty), the PC is off (agent not reporting) and it's
  within the wake hours (07:00–23:00): send WoL, at most once per 15 min, with a quiet notification.
  The sleep log then says "Wake-on-LAN from the room sensor".
- The **Room** card (hidden until the first report) has a 5-minute signal graph with the threshold,
  today's timeline, visits/wakes and all settings. State: `/var/lib/pc-waker/room.json` (settings) and
  `room-log.json` (7 days of visits and wakes).

## Security model

Anyone who reaches this page and logs in can turn the PC on, so:

1. **Network**: the page is not published to the internet. Reach it from outside through the
   **WireGuard VPN on the router**. Do not add it to the Pi's Cloudflare tunnel. If you ever do,
   put Cloudflare Access in front of it.
2. **Password**: scrypt-hashed in `pi/pc-waker.env` (mode 0600, never committed).
3. **Sessions**: an HMAC-signed cookie (`HttpOnly`, `SameSite=Strict`) that lasts 30 days. The
   password hash is part of the signing key, so changing the password logs out every device.
   To log out every device without changing the password, replace `SECRET_KEY` and restart.
4. **Brute force**: after 5 failed logins from one address in 15 minutes, that address is locked
   for 15 minutes. Every failure also costs 1 s.
5. **CSRF**: the wake request is a POST that needs the `X-Requested-With: pc-waker` header.
   Browsers can't send that header cross-site without a CORS preflight, and this server never
   answers a preflight.
6. **Wake flood**: at most one magic packet every 10 s.
7. **Agent reports**: need a separate bearer token (`AGENT_TOKEN`). A leaked token can only fake
   status on the page. It cannot wake the PC.
8. **systemd hardening**: `NoNewPrivileges`, `ProtectSystem=strict`, read-only home, and so on.

Plain HTTP is a deliberate trade-off. From outside, traffic is encrypted by WireGuard up to the
router. Only the hop across the home LAN is cleartext. If you ever need HTTPS, put the app behind
Tailscale (`tailscale serve`, which gives a valid `*.ts.net` certificate) or behind a reverse proxy
with a certificate.

### Why the router WireGuard and not the alternatives

| Option | Pros | Cons |
|---|---|---|
| **Router WireGuard (chosen)** | Already running. The router is always on, even while the PC sleeps. No third party. An unauthenticated scan gets no reply at all. | Needs a public IP or DDNS. Won't work if your ISP moves you to CGNAT. Plain HTTP inside the tunnel. |
| Tailscale on the Pi | Works behind CGNAT. Real HTTPS via `tailscale serve`. ACLs per device. | Third-party coordination server and account. A second VPN app on the phone. |
| Cloudflare tunnel (already on the Pi) | No VPN on the phone. | The page becomes public on the internet, and only Cloudflare Access plus the password stand in front of it. Largest attack surface. |
| Router port forward | None worth having. | Exposes a homemade login page directly to the internet. Don't. |

Note: the PC also runs a `WireGuardTunnel$wg_server` service. It is useless for this purpose,
because the PC is exactly the machine that is asleep.

## Wake-on-LAN setup

### Windows (checked 2026-09-25)
Already correct on NIC `Ethernet 8` (Realtek Gaming 2.5GbE):
`Wake on Magic Packet` = on, `Shutdown Wake-On-Lan` = on, and the device is armed for wake
(`powercfg /devicequery wake_armed`). Hibernation is off, so Fast Startup is off too, and a
shutdown is a real S5.

**Wake on pattern match: turned off on 2026-09-25** (`finish-setup/2 Disable pattern wake.cmd`). With it on,
a ping to the sleeping PC (for example, the page's status check) could wake it. Only the magic
packet wakes the PC now. To turn it off again after a driver reinstall, run in an **elevated** PowerShell:

```powershell
Set-NetAdapterAdvancedProperty -Name 'Ethernet 8' -RegistryKeyword '*WakeOnPattern' -RegistryValue 0
```

Or tick *Only allow a magic packet to wake the computer* in Device Manager > the adapter >
Power Management.

### BIOS (Gigabyte B650 GAMING X AX V2, BIOS F31)
Only needed to wake from **shutdown**. Wake from sleep already works without it.
In the BIOS (Del at boot, then F2 for Advanced Mode):

- **Settings > Platform Power > ErP**: `Disabled`. With ErP on, the board cuts standby power to
  the NIC in S5, so WoL from shutdown can't work.
- **Settings > Platform Power > Wake on LAN**: `Enabled`. On some Gigabyte BIOS versions this
  option is under **Settings > IO Ports** instead.

### Finding the PC's IP (no DHCP reservation needed)
The magic packet is a broadcast to the MAC, so waking the PC needs no IP. For the status check,
`pi/locate.py` finds the current IP by MAC. It tries, in order: the IP the agent reports for the
PC's own NICs, the Pi's ARP table, and the last verified IP (kept in `/var/lib/pc-waker/state.json`).
A ping only counts when the ARP table shows one of the PC's MACs for that IP. So if the router gives
the PC's old address to another device, the page never shows "PC is on" by mistake. When nothing
matches, the Pi sweeps `192.168.3.0/24` with one empty UDP datagram per host to fill its ARP table.
It sweeps every 15 s while a wake is in progress, every 60 s while the IP is unknown, and otherwise
every 5 min, and only while the page is open. `ssh pi 'cd ~/pc-waker && python3 server.py find-pc'`
runs the same lookup by hand.
A DHCP reservation on the MikroTik is still a good idea, but it is optional.

### Test results
- **Sleep (S3), 2026-09-25: PASS.** The PC went to sleep at 00:45:14. The Pi sent the packet at
  00:47:04. Windows logged the wake at 00:47:08, and the PC answered ping at 00:47:12. The PC was
  not contacted during the wait. All 4 Remote Control servers then respawned their sessions by themselves.
- **Shutdown (S5): not tested yet.** It needs the BIOS change above. Rerun the test with
  `~/pc-waker/wol_test.sh`: run `ssh pi 'setsid -f ~/pc-waker/wol_test.sh 180 > ~/pc-waker/wol_test.log 2>&1'`,
  shut the PC down within about 30 s, and read the log after the PC boots.
- After a shutdown there is **no auto-logon**, so the PC stops at the login screen: ping
  and Apollo come up, but the Claude sessions stay off until you log in. For remote use, **put
  the PC to sleep instead of shutting it down.**
- Since 2026-09-28 **"Use my sign-in info to automatically finish setting up after an update"** is on (registry
  `Winlogon\UserARSO\<SID>` `OptOut=0`). After a Windows Update restart, Windows signs in and locks the screen by itself,
  so the agent and the Claude sessions start without you. It does not help after a power cut or a manual shutdown.
  Not yet seen in action.

## Install and operations

### Pi
```bash
scp -r pi/server.py pi/notify.py pi/autosleep.py pi/wol.py pi/wol_test.sh pi/pc-waker.service pi/static pi:pc-waker/
ssh -t pi 'cd ~/pc-waker && python3 server.py setup'      # generates secrets, asks for the password
ssh pi 'sudo cp ~/pc-waker/pc-waker.service /etc/systemd/system/ && sudo systemctl daemon-reload && sudo systemctl enable --now pc-waker'
```

| Task | Command |
|---|---|
| Change password (logs out every device) | `ssh -t pi 'cd ~/pc-waker && python3 server.py set-password && sudo systemctl restart pc-waker'` |
| Logs | `ssh pi 'journalctl -u pc-waker -f'` (login attempts and wakes are logged with the client IP) |
| Restart | `ssh pi 'sudo systemctl restart pc-waker'` |
| Send a packet by hand | `ssh pi 'python3 ~/pc-waker/wol.py AA:BB:CC:DD:EE:01 --broadcast 192.168.3.255 --source-ip 192.168.3.4'` |

`WOL_SOURCE_IP` pins the packet to the Pi's eth0, because the Pi also has wlan0 on the same subnet.

### PC agent
1. Create `pc/agent.json`, readable only by you (it holds a secret and is never committed):
   ```json
   { "url": "http://192.168.3.4:8765/api/agent", "token": "<output of: ssh pi 'cd ~/pc-waker && python3 server.py agent-token'>" }
   ```
2. Run `Toggle agent autostart.cmd`. It registers the scheduled task **`pc-waker agent`**, which starts
   the agent at logon and **re-checks every 5 minutes**, restarting it if it died. Extra starts exit at
   once because of the agent's mutex. The agent runs under `conhost --headless` (no window) and is owned
   by Task Scheduler, so closing Claude or a terminal can't take it down. Run the toggle again to remove
   the task and stop the agent.
3. `pc/agent.log` records each agent start, anything that stops it, lights changes, and errors (only when the error changes, so the log stays small).

## Files

```
pi/server.py              web server, auth, probes, CLI (setup / set-password / agent-token)
pi/locate.py              finds the PC's current IP by MAC (ARP table, agent report, subnet sweep)
pi/notify.py              phone notification events: Claude session changes, dedupe, mute/quiet/away, long-poll
pi/autosleep.py           auto-sleep decision (blockers, idle, 2 min warning), sleep log, energy estimate
pi/wol.py                 magic packet sender
pi/pi-leds/               pi-leds tool (/usr/local/sbin) and its systemd units (also usable from the command line)
pi/wol_test.sh            one-shot WoL test that sends no pings while the PC sleeps
pi/static/                index.html, login.html, app.css, app.js, icon.svg
pi/pc-waker.service       systemd unit
pi/pc-waker.env.example   settings template (the real pc-waker.env lives only on the Pi)
pc/pc-agent.ps1           status reporter
pc/toggle-agent-autostart.ps1, pc/Toggle agent autostart.cmd
```
