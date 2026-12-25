# Installs the new installer the way an update does (silent, /RELAUNCH=1) and checks that
# ClassGuard is running afterwards; then removes it again.
$ErrorActionPreference = "Stop"
$setup = Get-ChildItem dist\ClassGuard-Setup-*.exe | Select-Object -First 1
$p = Start-Process $setup.FullName -ArgumentList "/SILENT /NOCANCEL /NORESTART /CLOSEAPPLICATIONS /RELAUNCH=1" -PassThru
if (-not $p.WaitForExit(300000)) { throw "The installer did not finish" }
if ($p.ExitCode -ne 0) { throw "The installer ended with $($p.ExitCode)" }
$app = $null
foreach ($i in 1..60) {
    $app = Get-Process ClassGuard -ErrorAction SilentlyContinue
    if ($app) { break }
    Start-Sleep -Milliseconds 500
}
if (-not $app) { throw "ClassGuard was not started after the update" }
Write-Host "Running after the update: $($app[0].Path)"
# The same again while it runs: a real update meets the program still closing.
$p = Start-Process $setup.FullName -ArgumentList "/SILENT /NOCANCEL /NORESTART /CLOSEAPPLICATIONS /RELAUNCH=1" -PassThru
if (-not $p.WaitForExit(300000)) { throw "The second installer did not finish" }
if ($p.ExitCode -ne 0) { throw "The second installer ended with $($p.ExitCode)" }
Get-Process ClassGuard -ErrorAction SilentlyContinue | Stop-Process -Force
Write-Host "An update over the running program works."
