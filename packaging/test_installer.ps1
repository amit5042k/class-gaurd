# Installs ClassGuard like somebody who gets it for the first time, starts it, and then
# updates it with exactly the options that app/core/updater.py uses, while it is running.
# Whatever window the installer waits with is written to the log.
$ErrorActionPreference = "Stop"
Add-Type @"
using System; using System.Collections.Generic; using System.Runtime.InteropServices; using System.Text;
public static class Win {
    delegate bool Each(IntPtr h, IntPtr p);
    [DllImport("user32.dll")] static extern bool EnumWindows(Each f, IntPtr p);
    [DllImport("user32.dll")] static extern bool EnumChildWindows(IntPtr h, Each f, IntPtr p);
    [DllImport("user32.dll", CharSet = CharSet.Unicode)] static extern int GetWindowText(IntPtr h, StringBuilder s, int n);
    [DllImport("user32.dll")] static extern bool IsWindowVisible(IntPtr h);
    [DllImport("user32.dll")] static extern uint GetWindowThreadProcessId(IntPtr h, out uint pid);
    static string Text(IntPtr h) { var s = new StringBuilder(600); GetWindowText(h, s, 600); return s.ToString(); }
    public static string[] Of(uint pid) {
        var found = new List<string>();
        EnumWindows((h, p) => {
            uint owner; GetWindowThreadProcessId(h, out owner);
            if (owner == pid && IsWindowVisible(h)) {
                found.Add("window: " + Text(h));
                EnumChildWindows(h, (c, q) => { if (Text(c) != "") found.Add("    " + Text(c)); return true; }, IntPtr.Zero);
            }
            return true;
        }, IntPtr.Zero);
        return found.ToArray();
    }
}
"@
$setup = (Get-ChildItem dist\ClassGuard-Setup-*.exe | Select-Object -First 1).FullName

function Install([string]$what, [string]$options) {
    $log = Join-Path $env:TEMP "setup-$([guid]::NewGuid()).log"
    $p = Start-Process $setup -ArgumentList "$options /LOG=`"$log`"" -PassThru
    $null = $p.Handle                      # otherwise the exit code is lost
    $ok = $p.WaitForExit(180000)
    if (-not $ok -or $p.ExitCode -ne 0) {
        Get-Process | Where-Object { $_.Name -like "ClassGuard*" } | ForEach-Object {
            Write-Host "process $($_.Name) ($($_.Id))"
            [Win]::Of($_.Id) | ForEach-Object { Write-Host "  $_" }
        }
        if (Test-Path $log) { Get-Content $log -Tail 60 | ForEach-Object { Write-Host "log: $_" } }
        throw $(if ($ok) { "$what ended with $($p.ExitCode)" } else { "$what did not finish" })
    }
    Write-Host "$what finished after $([int]($p.ExitTime - $p.StartTime).TotalSeconds) s"
}

function Find-App([int]$tries) {
    foreach ($i in 1..$tries) {
        $app = Get-Process ClassGuard -ErrorAction SilentlyContinue | Select-Object -First 1
        if ($app) { return $app }
        Start-Sleep -Milliseconds 500
    }
}

$update = (python -c "from app.core.updater import SILENT; print(SILENT if isinstance(SILENT, str) else ' '.join(SILENT))").Trim()
Write-Host "Options of an update: $update"

Install "The first installation" "/SILENT /SUPPRESSMSGBOXES /NORESTART /ALLUSERS"
$exe = Join-Path $env:ProgramFiles "ClassGuard\ClassGuard.exe"
if (-not (Test-Path $exe)) { throw "$exe is missing" }
if (Find-App 4) { throw "A silent installation must not start ClassGuard by itself" }

$first = Start-Process $exe -PassThru
Start-Sleep -Seconds 8
if ($first.HasExited) { throw "ClassGuard ended with $($first.ExitCode)" }
# ClassGuard closes itself when the installer signals that it works (updater.Installer).
$watch = Start-Process python -ArgumentList "-c `"import sys, time; from app.core.updater import Installer; sys.exit(next((0 for _ in range(600) if Installer.working() or time.sleep(0.1)), 1))`"" -PassThru -NoNewWindow
$null = $watch.Handle
Install "The update over the running program" $update
if (-not $watch.WaitForExit(5000)) { throw "The signal of the installer was not seen" }
if ($watch.ExitCode -ne 0) { throw "Looking for the signal failed: $($watch.ExitCode)" }
Write-Host "The signal of the installer was seen."
$app = Find-App 60
if (-not $app) { throw "ClassGuard was not started after the update" }
if ($app.Id -eq $first.Id) { throw "The old program is still running" }
Write-Host "Running after the update: $($app.Path)"

# A copy that somebody installed only for themselves is updated in the same place.
Get-Process ClassGuard -ErrorAction SilentlyContinue | Stop-Process -Force
Start-Sleep -Seconds 1
$remove = Get-ChildItem "$env:ProgramFiles\ClassGuard\unins*.exe" | Select-Object -First 1
(Start-Process $remove.FullName -ArgumentList "/VERYSILENT /SUPPRESSMSGBOXES /NORESTART" -PassThru).WaitForExit(120000) | Out-Null
foreach ($i in 1..60) { if (Test-Path $exe) { Start-Sleep -Seconds 1 } }
if (Test-Path $exe) { throw "ClassGuard is still there after removing it" }
Install "The installation for one user" "/SILENT /SUPPRESSMSGBOXES /NORESTART /CURRENTUSER"
$own = Join-Path $env:LOCALAPPDATA "Programs\ClassGuard\ClassGuard.exe"
if (-not (Test-Path $own)) { throw "$own is missing" }
Install "The update for one user" $update
$app = Find-App 60
if (-not $app) { throw "ClassGuard was not started after the second update" }
if ($app.Path -ne $own) { throw "The update went to $($app.Path)" }
Get-Process ClassGuard -ErrorAction SilentlyContinue | Stop-Process -Force
Write-Host "Updates work for both kinds of installation."
