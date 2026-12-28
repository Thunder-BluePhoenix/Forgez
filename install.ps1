# Install ForgeZ on Windows 10 or 11. In PowerShell, without administrator rights:
#   irm https://raw.githubusercontent.com/Thunder-BluePhoenix/Forgez/main/install.ps1 | iex
# ForgeZ needs Linux for its sandbox, its services and its tests, so this makes an Ubuntu of its
# own in WSL, named ForgeZ, and runs install.sh there. It is safe to run again.
# It must work in Windows PowerShell 5.1. Keep it ASCII, and do not use "exit": it closes the window.

function Install-ForgeZ {
    $name = 'ForgeZ'
    $ref = if ($env:FORGEZ_REF) { $env:FORGEZ_REF } else { 'main' }
    $url = "https://raw.githubusercontent.com/Thunder-BluePhoenix/Forgez/$ref/install.sh"
    $env:WSL_UTF8 = '1'

    function Stop-Setup($why) { throw "ForgeZ setup stopped: $why" }

    # Windows PowerShell drops quotes in arguments, so scripts travel as one plain word.
    function Invoke-Guest($script) {
        $bytes = [Text.Encoding]::UTF8.GetBytes($script.Replace("`r", ''))
        $word = [Convert]::ToBase64String($bytes)
        & wsl.exe -d $name -u root --exec bash -c "echo $word | base64 -d > /root/forgez-step.sh; exec bash /root/forgez-step.sh"
    }

    if ([Environment]::OSVersion.Version.Build -lt 19041) {
        Stop-Setup 'it needs Windows 10 version 2004 or newer, or Windows 11'
    }

    $version = $null
    if (Get-Command wsl.exe -ErrorAction SilentlyContinue) {
        $text = (& wsl.exe --version) -join "`n"
        if ($LASTEXITCODE -eq 0 -and $text -match '\d+\.\d+\.\d+') { $version = [version]$Matches[0] }
    }
    if (-not $version) {
        Write-Host 'Windows needs its Linux part (WSL) first. Please allow the change in the next window.'
        try {
            Start-Process wsl.exe -ArgumentList '--install --no-distribution' -Verb RunAs -Wait -ErrorAction Stop
        } catch {
            Stop-Setup "WSL was not installed: $_"
        }
        Write-Host 'Now restart Windows, then run the same command again.'
        Write-Host 'If you see this again after a restart, turn on virtualization in the BIOS and run: wsl --update'
        return
    }
    if ($version -lt [version]'2.4.4') {
        Write-Host 'Updating WSL.'
        & wsl.exe --update
        if ($LASTEXITCODE -ne 0) { Stop-Setup 'WSL could not be updated. Run: wsl --update' }
    }

    $installed = @(& wsl.exe --list --quiet) | ForEach-Object { $_.Trim() }
    if ($installed -notcontains $name) {
        $memory = (Get-CimInstance Win32_ComputerSystem).TotalPhysicalMemory
        if ($memory -lt 15e9) {
            Stop-Setup 'it needs 16 GB of memory, because WSL gets half of it and the tests alone may use 4 GB'
        }
        $drive = Get-PSDrive ($env:LOCALAPPDATA.Substring(0, 1))
        if ($drive.Free -lt 40e9) { Stop-Setup "it needs 40 GB of free disk on drive $($drive.Name)" }
        foreach ($port in 3000, 3001) {
            if (Get-NetTCPConnection -LocalPort $port -State Listen -ErrorAction SilentlyContinue) {
                Stop-Setup "another program uses port $port, which ForgeZ needs"
            }
        }
        Write-Host 'Installing Ubuntu for ForgeZ. This takes a few minutes.'
        & wsl.exe --install Ubuntu-26.04 --name $name --version 2 --no-launch
        if ($LASTEXITCODE -ne 0) { Stop-Setup 'Ubuntu could not be installed in WSL' }
    }

    # Agents write code that runs in there. So it gets no Windows drive and cannot start Windows programs.
    Invoke-Guest @'
set -e
cat > /etc/wsl.conf.new <<END
[boot]
systemd=true
[user]
default=root
[automount]
enabled=false
[interop]
enabled=false
appendWindowsPath=false
END
if cmp -s /etc/wsl.conf.new /etc/wsl.conf; then rm /etc/wsl.conf.new; exit 0; fi
mv /etc/wsl.conf.new /etc/wsl.conf
exit 3
'@
    if ($LASTEXITCODE -eq 3) {
        & wsl.exe --terminate $name | Out-Null
    } elseif ($LASTEXITCODE -ne 0) {
        Stop-Setup 'the new Ubuntu does not start. If WSL is new, restart Windows and try again'
    }

    # WSL stops an Ubuntu that no Windows program uses. This keeps it on, from each sign-in.
    $keep = "conhost.exe --headless wsl.exe -d $name -u root --exec sleep infinity"
    Set-ItemProperty 'HKCU:\Software\Microsoft\Windows\CurrentVersion\Run' -Name $name -Value $keep
    $running = Get-CimInstance Win32_Process -Filter "Name = 'wsl.exe'" |
        Where-Object { $_.CommandLine -like "*-d $name *sleep infinity*" }
    if (-not $running) {
        Start-Process conhost.exe -ArgumentList $keep.Substring(12) -WindowStyle Hidden
    }

    # This folder is on the PATH of every Windows user.
    $command = @"
@echo off
rem Runs ForgeZ in its Ubuntu. Made by install.ps1.
if "%~1"=="stop" (wsl.exe --terminate $name & exit /b)
if "%~1"=="start" (start "" $keep & exit /b)
wsl.exe -d $name -u root --exec env FORGEZ_COMMAND=forgez /usr/local/bin/forgez %*
"@
    $file = Join-Path $env:LOCALAPPDATA 'Microsoft\WindowsApps\forgez.cmd'
    [IO.File]::WriteAllText($file, ($command -replace "`r?`n", "`r`n"), [Text.Encoding]::ASCII)

    $person = $env:USERNAME.ToLower() -replace '[^a-z0-9]', ''
    Invoke-Guest @"
export FORGEZ_COMMAND=forgez FORGEZ_REF='$ref' SUDO_USER='$person'
systemctl is-system-running --wait >/dev/null 2>&1
apt-get -o DPkg::Lock::Timeout=600 update >/dev/null 2>&1
apt-get -o DPkg::Lock::Timeout=600 install -y curl ca-certificates >/dev/null 2>&1
curl -fsSL '$url' > /root/forgez-install.sh && exec bash /root/forgez-install.sh
"@
    if ($LASTEXITCODE -ne 0) { Stop-Setup 'see above. Run the same command again to go on' }
}

try { Install-ForgeZ } catch { Write-Host $_.Exception.Message -ForegroundColor Red }
