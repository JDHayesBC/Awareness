#Requires -Version 5.1
<#
Backstop for on-battery and power-back. Needs NO administrator: run it as Jeff.

    powershell -ExecutionPolicy Bypass -File ...\scripts\ups_windows\add_event_triggers.ps1

Creates two tasks of Jeff's own that start by themselves when PowerChute writes its
notice to the Windows Application log, so these two events no longer depend on a command
file being chosen by hand in PowerChute's Event Configuration:

  Awareness-UpsOnBattery-Event   <- APCPBEAgent event 2000  "UPS On Battery"
  Awareness-UpsPowerBack-Event   <- APCPBEAgent event 1003  "Utility Power Restored"

They are new tasks because the three made by install.ps1 were registered from an
administrator window and a normal session may not change them. Those three are left as
they are. Shutdown is NOT covered here on purpose: PowerChute owns it and its timing.
If the command files are attached one day as well, each event reaches ups_power.py twice
and it ignores the repeat. -Remove deletes the two tasks. -DryRun changes nothing.
#>
param([switch]$DryRun, [switch]$Remove)
$ErrorActionPreference = 'Stop'

$distro = 'Ubuntu-24.04'
$repo   = '/mnt/c/Users/Jeff/Claude_Projects/Awareness'
$events = @(
    @{ Task = 'Awareness-UpsOnBattery-Event'; Cmd = 'on-battery'; Id = 2000 },
    @{ Task = 'Awareness-UpsPowerBack-Event'; Cmd = 'power-back'; Id = 1003 }
)
$me    = [Security.Principal.WindowsIdentity]::GetCurrent()
$class = Get-CimClass -ClassName MSFT_TaskEventTrigger -Namespace Root/Microsoft/Windows/TaskScheduler

foreach ($e in $events) {
    if ($Remove) {
        Write-Host "remove task $($e.Task)"
        if (-not $DryRun) { Unregister-ScheduledTask -TaskName $e.Task -Confirm:$false -ErrorAction SilentlyContinue }
        continue
    }
    $wsl = "wsl.exe -d $distro --cd / --exec /usr/bin/python3 $repo/scripts/ups_power.py $($e.Cmd) --go"
    $action = New-ScheduledTaskAction -Execute 'powershell.exe' -Argument "-NoProfile -WindowStyle Hidden -Command `"$wsl`""
    # A new task by default refuses to start on battery and is stopped when power fails.
    $set = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries `
        -ExecutionTimeLimit (New-TimeSpan -Minutes 15) -MultipleInstances IgnoreNew
    $who = New-ScheduledTaskPrincipal -UserId $me.Name -LogonType Interactive -RunLevel Limited
    $trigger = New-CimInstance -CimClass $class -ClientOnly
    $trigger.Enabled = $true
    $trigger.Subscription = "<QueryList><Query Id=`"0`" Path=`"Application`"><Select Path=`"Application`">" +
        "*[System[Provider[@Name='APCPBEAgent'] and EventID=$($e.Id)]]</Select></Query></QueryList>"
    Write-Host "task $($e.Task) as $($me.Name), on APCPBEAgent event $($e.Id): $wsl"
    if (-not $DryRun) {
        Register-ScheduledTask -TaskName $e.Task -Action $action -Settings $set -Principal $who -Trigger $trigger -Force | Out-Null
    }
}
if ($DryRun) { Write-Host 'Dry run: nothing changed.' } else { Write-Host 'Done.' }
