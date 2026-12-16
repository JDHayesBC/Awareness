@echo off
rem Run by PowerChute (as SYSTEM). Our WSL belongs to Jeff's login, so only start his task.
rem The work is in scripts/ups_power.py. Installed by scripts/ups_windows/install.ps1.
"%SystemRoot%\System32\schtasks.exe" /run /tn "\Awareness-UpsOnBattery"
