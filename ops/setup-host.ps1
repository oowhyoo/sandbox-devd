# Build and install devd.exe + devctl.exe + cross-compiled devctl-linux-amd64 on Windows 10/11,
# register an auto-start Scheduled Task, and optionally export a Linux client bundle.
param(
    [string]$BaseUrl = "",
    [string]$FallbackUrls = "",
    [string]$ClientOS = "linux",
    [string]$ClientArch = "amd64",
    [string]$BundleOut = ""
)

$ErrorActionPreference = "Stop"
$RepoDir = Split-Path -Parent $PSScriptRoot
Push-Location $RepoDir
try {
    $BinDir = Join-Path $HOME ".local\bin"
    $CfgDir = Join-Path $HOME ".config\devd"
    New-Item -ItemType Directory -Force -Path $BinDir, $CfgDir | Out-Null

    Write-Host "[1/4] Building Windows devd.exe, devctl.exe, and client devctl-$ClientOS-$ClientArch..."
    $TmpDevd = Join-Path $BinDir "devd.exe.new"
    $TmpDevctl = Join-Path $BinDir "devctl.exe.new"
    $ClientExt = if ($ClientOS -eq "windows") { ".exe" } else { "" }
    $ClientTarget = Join-Path $BinDir ("devctl-{0}-{1}{2}" -f $ClientOS, $ClientArch, $ClientExt)

    $BuildSha = (& git rev-parse --short HEAD 2>$null)
    if (-not $BuildSha) { $BuildSha = "unknown" }
    $BuildDirty = (& git status --porcelain 2>$null | Select-Object -First 1)
    $BuildVer = if ($BuildDirty) { "0.3.0+$BuildSha-dirty" } else { "0.3.0+$BuildSha" }
    $BuildLdflags = "-s -w -X devd/internal/clientembed.ServerVersion=$BuildVer -X main.clientVersion=$BuildVer"

    & go build -trimpath -ldflags="$BuildLdflags" -o $TmpDevd .\cmd\devd
    if ($LASTEXITCODE -ne 0) { throw "go build devd failed" }
    & go build -trimpath -ldflags="$BuildLdflags" -o $TmpDevctl .\cmd\devctl
    if ($LASTEXITCODE -ne 0) { throw "go build devctl failed" }

    $prevOS, $prevArch, $prevCgo = $env:GOOS, $env:GOARCH, $env:CGO_ENABLED
    try {
        $env:GOOS = $ClientOS
        $env:GOARCH = $ClientArch
        $env:CGO_ENABLED = "0"
        & go build -trimpath -ldflags="$BuildLdflags" -o ($ClientTarget + ".new") .\cmd\devctl
        if ($LASTEXITCODE -ne 0) { throw "cross-build devctl-$ClientOS-$ClientArch failed" }
    } finally {
        $env:GOOS, $env:GOARCH, $env:CGO_ENABLED = $prevOS, $prevArch, $prevCgo
    }

    Stop-ScheduledTask -TaskName "devd" -ErrorAction SilentlyContinue
    Get-Process -Name "devd" -ErrorAction SilentlyContinue | Stop-Process -Force -ErrorAction SilentlyContinue
    Start-Sleep -Milliseconds 300

    Move-Item -Force -Path $TmpDevd -Destination (Join-Path $BinDir "devd.exe")
    Move-Item -Force -Path $TmpDevctl -Destination (Join-Path $BinDir "devctl.exe")
    Move-Item -Force -Path ($ClientTarget + ".new") -Destination $ClientTarget

    Write-Host "[2/4] Initializing ~/.config/devd/config.json and restricting NTFS ACLs..."
    $CfgFile = Join-Path $CfgDir "config.json"
    if (-not (Test-Path $CfgFile)) {
        & (Join-Path $BinDir "devd.exe") init | Out-Null
    }
    & icacls.exe $CfgDir /inheritance:r /grant:r "${env:USERNAME}:(OI)(CI)F" /grant:r "SYSTEM:(OI)(CI)F" | Out-Null

    Write-Host "[3/4] Registering and starting background Scheduled Task 'devd'..."
    $IsAdmin = ([Security.Principal.WindowsPrincipal][Security.Principal.WindowsIdentity]::GetCurrent()).IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)
    $Action = New-ScheduledTaskAction -Execute (Join-Path $BinDir "devd.exe") -Argument "serve" -WorkingDirectory $HOME
    $Triggers = @(New-ScheduledTaskTrigger -AtLogOn -User $env:USERNAME)
    if ($IsAdmin) { $Triggers += New-ScheduledTaskTrigger -AtStartup }
    $LogonType = if ($IsAdmin) { "S4U" } else { "Interactive" }
    $Principal = New-ScheduledTaskPrincipal -UserId $env:USERNAME -LogonType $LogonType -RunLevel Limited
    $Settings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries `
        -RestartCount 999 -RestartInterval (New-TimeSpan -Minutes 1) -ExecutionTimeLimit ([TimeSpan]::Zero)
    Register-ScheduledTask -TaskName "devd" -Action $Action -Trigger $Triggers -Principal $Principal -Settings $Settings -Force | Out-Null
    Start-ScheduledTask -TaskName "devd"

    if ($BaseUrl) {
        $OutFile = if ($BundleOut) { $BundleOut } else { Join-Path $HOME "devctl-bundle.tar.gz" }
        Write-Host "[4/4] Exporting client bundle ($ClientOS/$ClientArch) to $OutFile..."
        $BundleArgs = @("bundle", "--base-url", $BaseUrl, "--client-os", $ClientOS, "--client-arch", $ClientArch, "--out", $OutFile)
        if ($FallbackUrls) { $BundleArgs += @("--fallback-urls", $FallbackUrls) }
        & (Join-Path $BinDir "devd.exe") @BundleArgs
        if ($LASTEXITCODE -ne 0) { throw "devd bundle failed" }
        & icacls.exe $OutFile /inheritance:r /grant:r "${env:USERNAME}:F" | Out-Null
        Write-Host "Done. Client bundle: $OutFile | Skill template: $(Join-Path $RepoDir 'skill\SKILL.md')"
    } else {
        Write-Host "[4/4] Skipping bundle export (pass -BaseUrl <https-url> to generate devctl-bundle.tar.gz)."
    }
} finally {
    Pop-Location
}
