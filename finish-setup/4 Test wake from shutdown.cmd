@echo off
rem Run AFTER the BIOS change (ErP = Disabled, Wake on LAN = Enabled).
rem Arms the test on the Pi, then shuts this PC down. The Pi waits 180 s and sends the magic packet.
rem When you log in again, a window shows the result (one time only).
echo This will SHUT DOWN the PC in 20 seconds. Close this window now to cancel.
timeout /t 20 || exit /b
ssh pi "setsid -f ~/pc-waker/wol_test.sh 180 > ~/pc-waker/wol_test.log 2>&1 < /dev/null" || (echo Could not reach the Pi. Test not started. & pause & exit /b 1)
copy /y "%~dp0s5-result-once.cmd" "%APPDATA%\Microsoft\Windows\Start Menu\Programs\Startup\" >nul
shutdown /s /t 5
