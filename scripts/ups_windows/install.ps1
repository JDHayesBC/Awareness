#Requires -Version 5.1
<#
Connect PowerChute events to scripts/ups_power.py. Run once, as administrator:
    powershell -ExecutionPolicy Bypass -File C:\Users\Jeff\Claude_Projects\Awareness\scripts\ups_windows\install.ps1
Creates three on-demand tasks owned by the person running it (they never start by
themselves) and copies three command files into PowerChute's folder. Choosing those files
in PowerChute's Event Configuration is still done by hand. -Remove undoes both.
-DryRun changes nothing and needs no admin.
#>
param([switch]$DryRun, [switch]$Remove)
$ErrorActionPreference = 'Stop'

$dest   = 'C:\Program Files\APC\PowerChute Serial Shutdown\agent\cmdfiles'
$distro = 'Ubuntu-24.04'
$repo   = '/mnt/c/Users/Jeff/Claude_Projects/Awareness'
$events = @(
    @{ Task = 'Awareness-UpsOnBattery'; Cmd = 'on-battery' },
    @{ Task = 'Awareness-UpsPowerBack'; Cmd = 'power-back' },
    @{ Task = 'Awareness-UpsShutdown';  Cmd = 'shutdown' }
)

$me = [Security.Principal.WindowsIdentity]::GetCurrent()
$admin = ([Security.Principal.WindowsPrincipal]$me).IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)
if (-not $DryRun -and -not $admin) { Write-Host 'Please run this from an administrator PowerShell window.'; exit 1 }
if (-not $Remove -and -not (Test-Path -LiteralPath $dest)) { Write-Host "PowerChute folder not found: $dest"; exit 1 }

foreach ($e in $events) {
    $file = "awareness-$($e.Cmd).cmd"
    if ($Remove) {
        Write-Host "remove task $($e.Task) and $file"
        if (-not $DryRun) {
            Unregister-ScheduledTask -TaskName $e.Task -Confirm:$false -ErrorAction SilentlyContinue
            Remove-Item -LiteralPath (Join-Path $dest $file) -ErrorAction SilentlyContinue
        }
        continue
    }
    $wsl = "wsl.exe -d $distro --cd / --exec /usr/bin/python3 $repo/scripts/ups_power.py $($e.Cmd) --go"
    $action = New-ScheduledTaskAction -Execute 'powershell.exe' -Argument "-NoProfile -WindowStyle Hidden -Command `"$wsl`""
    # A new task by default refuses to start on battery and is stopped when power fails.
    $set = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries `
        -ExecutionTimeLimit (New-TimeSpan -Minutes 15) -MultipleInstances IgnoreNew -Priority 4
    $who = New-ScheduledTaskPrincipal -UserId $me.Name -LogonType Interactive -RunLevel Limited
    Write-Host "task $($e.Task) as $($me.Name): $wsl"
    Write-Host "copy $file -> $dest"
    if (-not $DryRun) {
        Register-ScheduledTask -TaskName $e.Task -Action $action -Settings $set -Principal $who -Force | Out-Null
        Copy-Item -LiteralPath (Join-Path $PSScriptRoot $file) -Destination $dest -Force
    }
}
if ($DryRun) { Write-Host 'Dry run: nothing changed.' } else { Write-Host 'Done.' }
