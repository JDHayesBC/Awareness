# DRAFT, not installed and not called by anything yet.
# Sends a wake-on-LAN packet to the NAS from Windows (a packet from WSL may not reach the LAN).
# Never tested against a NAS that is off.
#
# By default it wakes the NAS ONLY if our own power-cut shutdown turned it off: nas_power.py
# leaves a marker file when it asks DSM to shut down. A NAS that Jeff switched off on purpose
# stays off. -Force wakes it regardless. Start it in the background from the boot path: it can
# wait up to -WaitSeconds and nothing else should wait for it.
#
#   powershell -ExecutionPolicy Bypass -File wake-nas.ps1            wake if the marker is there
#   powershell -ExecutionPolicy Bypass -File wake-nas.ps1 -Force     wake regardless
#   powershell -ExecutionPolicy Bypass -File wake-nas.ps1 -WhatIf    show what would be sent
param(
    [int]$WaitSeconds = 300,
    [switch]$Force,
    [switch]$WhatIf
)
$root = Split-Path (Split-Path $PSScriptRoot)
$envFile = Join-Path $root "secrets\nas.env"
$marker = Join-Path $root "work\ups-shutdown\nas_down_by_us.json"

# The address and hardware address live in secrets\nas.env (gitignored), not in this file.
$cfg = @{}
if (Test-Path $envFile) {
    Get-Content $envFile | Where-Object { $_ -match '^\s*([A-Z_]+)=(.*)$' } |
        ForEach-Object { $cfg[$Matches[1]] = $Matches[2].Trim().Trim('"').Trim("'") }
}
$Mac = $cfg["NAS_MAC"]; $NasIp = $cfg["NAS_HOST"]
$Port = if ($cfg["NAS_PORT"]) { [int]$cfg["NAS_PORT"] } else { 5001 }
if (-not $Mac -or -not $NasIp) { Write-Error "NAS_MAC or NAS_HOST missing from $envFile"; exit 2 }

$bytes = $Mac -split "[-:]" | ForEach-Object { [Convert]::ToByte($_, 16) }
if ($bytes.Count -ne 6) { Write-Error "NAS_MAC is not six bytes"; exit 2 }
$packet = [byte[]](,0xFF * 6) + ($bytes * 16)
$subnet = ($NasIp -replace '\.\d+$', '.255')
$targets = @("255.255.255.255", $subnet)

$wanted = $Force -or (Test-Path $marker)
if ($WhatIf) {
    "marker present: $(Test-Path $marker)   would send: $wanted   ($($packet.Length) bytes to $($targets.Count) broadcast addresses on UDP 9)"
    exit 0
}
if (-not $wanted) { "no marker from our shutdown; leaving the NAS as it is"; exit 0 }

$udp = New-Object System.Net.Sockets.UdpClient
$udp.EnableBroadcast = $true
foreach ($t in $targets) {
    1..3 | ForEach-Object { [void]$udp.Send($packet, $packet.Length, $t, 9); Start-Sleep -Milliseconds 200 }
}
$udp.Close()
"wake packet sent"

$deadline = (Get-Date).AddSeconds($WaitSeconds)
while ((Get-Date) -lt $deadline) {
    if (Test-NetConnection -ComputerName $NasIp -Port $Port -InformationLevel Quiet -WarningAction SilentlyContinue) {
        "NAS answering"
        Remove-Item $marker -ErrorAction SilentlyContinue     # only once it is really back
        exit 0
    }
    Start-Sleep -Seconds 10
}
"NAS did not answer within $WaitSeconds s; marker kept so the next boot tries again"; exit 1
