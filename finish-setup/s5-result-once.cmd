@echo off
rem Copied into the Startup folder by "4 Test wake from shutdown.cmd". Shows the Pi's test log once, then removes itself.
echo Wake-from-shutdown test result (from the Pi):
echo.
for /l %%i in (1,1,12) do (
  ssh -o ConnectTimeout=5 pi "cat ~/pc-waker/wol_test.log" && goto done
  timeout /t 5 >nul
)
echo Could not reach the Pi. Read it later: ssh pi cat ~/pc-waker/wol_test.log
:done
echo.
echo "PC answered ping" = PASS.  "FAIL" = no wake; check the BIOS settings.
pause
del "%APPDATA%\Microsoft\Windows\Start Menu\Programs\Startup\s5-result-once.cmd"
