@echo off
rem Stops pings and other network traffic from waking the sleeping PC. Only the magic packet will wake it.
rem Asks for administrator rights (UAC).
powershell -NoProfile -Command "Start-Process powershell -Verb RunAs -Wait -ArgumentList '-NoProfile','-Command','Set-NetAdapterAdvancedProperty -Name ''Ethernet 8'' -RegistryKeyword ''*WakeOnPattern'' -RegistryValue 0; Get-NetAdapterAdvancedProperty -Name ''Ethernet 8'' -RegistryKeyword ''*WakeOnPattern'',''*WakeOnMagicPacket'' | Format-Table DisplayName,DisplayValue; Start-Sleep 5'"
pause
