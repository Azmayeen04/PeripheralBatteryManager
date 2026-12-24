param(
    [switch]$CleanupOnly,
    [switch]$Confirmed,
    [string]$InstallRoot,
    [string]$DataRoot,
    [int]$ParentPid = 0,
    [int]$WaitForPid = 0,
    [switch]$DeleteData
)

$ErrorActionPreference = 'Stop'
$AppName = 'Peripheral Battery Manager'
$script:CleanupWarnings = @()
$LocalAppDataRoot = [Environment]::GetFolderPath('LocalApplicationData')
if ([string]::IsNullOrWhiteSpace($LocalAppDataRoot)) { $LocalAppDataRoot = $env:LOCALAPPDATA }
$RoamingAppDataRoot = [Environment]::GetFolderPath('ApplicationData')
if ([string]::IsNullOrWhiteSpace($RoamingAppDataRoot)) { $RoamingAppDataRoot = $env:APPDATA }
$DesktopRoot = [Environment]::GetFolderPath('Desktop')
$DefaultInstallRoot = [IO.Path]::Combine($LocalAppDataRoot, 'Programs', 'PeripheralBatteryManager')
$DefaultDataRoot = [IO.Path]::Combine($LocalAppDataRoot, 'PeripheralBatteryManager')
$BuildCacheRoot = [IO.Path]::Combine($LocalAppDataRoot, 'PeripheralBatteryManagerBuild')
$StartMenuRoot = [IO.Path]::Combine($RoamingAppDataRoot, 'Microsoft', 'Windows', 'Start Menu', 'Programs', 'Peripheral Battery Manager')
$DesktopShortcut = [IO.Path]::Combine($DesktopRoot, 'Peripheral Battery Manager.lnk')
$RunKeyPath = 'HKCU:\Software\Microsoft\Windows\CurrentVersion\Run'
$UninstallKeyPath = 'HKCU:\Software\Microsoft\Windows\CurrentVersion\Uninstall\PeripheralBatteryManager'

function Get-PbmTempDirectory {
    $candidates = @($env:TEMP, [IO.Path]::GetTempPath(), $LocalAppDataRoot, $env:USERPROFILE)
    foreach ($candidate in $candidates) {
        if ([string]::IsNullOrWhiteSpace([string]$candidate)) { continue }
        try {
            $path = [IO.Path]::GetFullPath([string]$candidate)
            if (-not (Test-Path -LiteralPath $path -PathType Container)) {
                New-Item -ItemType Directory -Path $path -Force -ErrorAction Stop | Out-Null
            }
            return $path
        } catch { continue }
    }
    throw 'Windows did not provide a usable temporary folder for PBM uninstall.'
}

$TempRoot = Get-PbmTempDirectory
# The current working directory itself prevents Windows from removing a folder.
# Always move the uninstaller process into TEMP before launching detached cleanup.
try {
    [Environment]::CurrentDirectory = $TempRoot
    Set-Location -LiteralPath $TempRoot -ErrorAction Stop
} catch { throw "Could not move the uninstaller out of the application folder. $($_.Exception.Message)" }
$InstallLogPath = [IO.Path]::Combine($TempRoot, 'PeripheralBatteryManager_Install.log')
$UninstallLogPath = [IO.Path]::Combine($TempRoot, 'PeripheralBatteryManager_Uninstall.log')

function Write-PbmLog([string]$Message) {
    $line = '[' + (Get-Date -Format 'yyyy-MM-dd HH:mm:ss') + '] ' + $Message
    try { Add-Content -LiteralPath $UninstallLogPath -Value $line -ErrorAction Stop } catch { }
}

function Show-PbmMessage([string]$Message, [string]$Title, [string]$Icon = 'Information') {
    try {
        Add-Type -AssemblyName System.Windows.Forms -ErrorAction Stop
        $messageIcon = [System.Enum]::Parse([System.Windows.Forms.MessageBoxIcon], [string]$Icon, $true)
        [System.Windows.Forms.MessageBox]::Show(
            $Message, $Title, [System.Windows.Forms.MessageBoxButtons]::OK, $messageIcon
        ) | Out-Null
    } catch {
        Write-Host $Message
    }
}

function Get-NormalizedPbmPath([string]$Path, [string]$Label) {
    if ([string]::IsNullOrWhiteSpace($Path)) { throw "$Label is empty; no folders were removed." }
    try { return [IO.Path]::GetFullPath($Path.Trim()) }
    catch { throw "$Label is not a valid Windows path ('$Path'): $($_.Exception.Message)" }
}

function Test-PbmPathEqual([string]$Left, [string]$Right) {
    return [StringComparer]::OrdinalIgnoreCase.Equals(
        $Left.TrimEnd([char[]]@('\','/')), $Right.TrimEnd([char[]]@('\','/'))
    )
}

function Test-PbmPathWithin([string]$Child, [string]$Parent) {
    $childFull = [IO.Path]::GetFullPath($Child).TrimEnd([char[]]@('\','/'))
    $parentFull = [IO.Path]::GetFullPath($Parent).TrimEnd([char[]]@('\','/'))
    if ([StringComparer]::OrdinalIgnoreCase.Equals($childFull, $parentFull)) { return $true }
    $prefix = $parentFull + [IO.Path]::DirectorySeparatorChar
    return $childFull.StartsWith($prefix, [StringComparison]::OrdinalIgnoreCase)
}

function Get-PbmShortcutTarget([string]$ShortcutPath) {
    $shell = $null
    $shortcut = $null
    try {
        $shell = New-Object -ComObject WScript.Shell
        $shortcut = $shell.CreateShortcut($ShortcutPath)
        return [string]$shortcut.TargetPath
    } finally {
        if ($shortcut -and [Runtime.InteropServices.Marshal]::IsComObject($shortcut)) {
            [void][Runtime.InteropServices.Marshal]::ReleaseComObject($shortcut)
        }
        if ($shell -and [Runtime.InteropServices.Marshal]::IsComObject($shell)) {
            [void][Runtime.InteropServices.Marshal]::ReleaseComObject($shell)
        }
    }
}

function Remove-PbmOwnedShortcut([string]$ShortcutPath, [string[]]$ExpectedTargets) {
    if (-not (Test-Path -LiteralPath $ShortcutPath)) { return }
    try { $target = Get-PbmShortcutTarget $ShortcutPath }
    catch {
        # If Windows cannot read the link target, preserve it rather than risk
        # deleting a user's replacement shortcut.
        $warning = "Could not verify shortcut ownership; preserved $ShortcutPath. $($_.Exception.Message)"
        $script:CleanupWarnings += $warning
        Write-PbmLog "WARNING: $warning"
        return
    }
    if ([string]::IsNullOrWhiteSpace($target)) {
        $warning = "Shortcut target was empty; preserved $ShortcutPath"
        $script:CleanupWarnings += $warning
        Write-PbmLog "WARNING: $warning"
        return
    }
    $targetFull = [IO.Path]::GetFullPath($target)
    foreach ($expected in $ExpectedTargets) {
        if ([StringComparer]::OrdinalIgnoreCase.Equals($targetFull, [IO.Path]::GetFullPath($expected))) {
            Remove-Item -LiteralPath $ShortcutPath -Force -ErrorAction Stop
            if (Test-Path -LiteralPath $ShortcutPath) { throw "PBM shortcut remains after deletion: $ShortcutPath" }
            Write-PbmLog "Removed PBM shortcut: $ShortcutPath"
            return
        }
    }
    Write-PbmLog "Preserved same-named shortcut because it points elsewhere: $ShortcutPath -> $target"
}

function Test-PbmRunValueExists {
    if (-not (Test-Path -LiteralPath $RunKeyPath)) { return $false }
    $run = Get-ItemProperty -LiteralPath $RunKeyPath -ErrorAction SilentlyContinue
    return ($null -ne $run -and $run.PSObject.Properties.Name -contains 'PeripheralBatteryManager')
}

function Wait-ForProcessExit([int]$ProcessId, [int]$TimeoutSeconds = 600) {
    if ($ProcessId -le 0 -or $ProcessId -eq $PID) { return }
    $deadline = (Get-Date).AddSeconds($TimeoutSeconds)
    while ((Get-Date) -lt $deadline) {
        if (-not (Get-Process -Id $ProcessId -ErrorAction SilentlyContinue)) { return }
        Start-Sleep -Milliseconds 300
    }
    if (Get-Process -Id $ProcessId -ErrorAction SilentlyContinue) {
        throw "Process $ProcessId did not exit within $TimeoutSeconds seconds. PBM files were not deliberately removed while it was still running."
    }
}

function Remove-PbmDirectory([string]$Path, [string]$Description) {
    if (-not (Test-Path -LiteralPath $Path)) { Write-PbmLog "$Description already absent: $Path"; return }
    Write-PbmLog "Removing $Description; PowerShell location=$((Get-Location).Path); process current directory=$([Environment]::CurrentDirectory)"
    $directoryItem = Get-Item -LiteralPath $Path -Force -ErrorAction Stop
    if (($directoryItem.Attributes -band [IO.FileAttributes]::ReparsePoint) -ne 0) {
        throw "Refusing to recursively delete a reparse point for ${Description}: $Path"
    }
    $lastError = $null
    for ($attempt = 1; $attempt -le 8; $attempt++) {
        try {
            Remove-Item -LiteralPath $Path -Recurse -Force -ErrorAction Stop
            if (-not (Test-Path -LiteralPath $Path)) {
                Write-PbmLog "Removed ${Description}: $Path"
                return
            }
            throw "Windows still reports the folder exists after removal: $Path"
        } catch {
            $lastError = $_.Exception.Message
            Write-PbmLog "Attempt $attempt/8 to remove $Description failed: $lastError"
            Start-Sleep -Milliseconds (500 * [Math]::Min($attempt, 4))
        }
    }
    throw "Could not completely remove $Description at '$Path'. $lastError"
}

function Get-PbmProcessSnapshot {
    try { return @(Get-CimInstance Win32_Process -ErrorAction Stop) }
    catch { throw "Windows could not verify running PBM processes. No folders or Windows integration were removed. Close PBM and retry. Details: $($_.Exception.Message)" }
}

function Test-IsPbmProcess($Process) {
    return (($Process.Name -eq 'PeripheralBatteryManager.exe') -or
        (($Process.Name -in @('python.exe','pythonw.exe')) -and $Process.CommandLine -and
         $Process.CommandLine -match 'PeripheralBatteryManager' -and $Process.CommandLine -match 'main\.py'))
}

function Test-IsInstalledPbmProcess($Process, [string]$NormalizedInstallRoot, [string]$InstalledExe) {
    if (-not (Test-IsPbmProcess $Process)) { return $false }
    $exePath = [string]$Process.ExecutablePath
    if (-not [string]::IsNullOrWhiteSpace($exePath)) {
        try {
            $normalizedExePath = [IO.Path]::GetFullPath($exePath)
            if ([StringComparer]::OrdinalIgnoreCase.Equals($normalizedExePath, $InstalledExe)) { return $true }
        } catch { }
    }
    $commandLine = [string]$Process.CommandLine
    if (-not [string]::IsNullOrWhiteSpace($commandLine) -and
        $commandLine.IndexOf($NormalizedInstallRoot, [StringComparison]::OrdinalIgnoreCase) -ge 0) {
        return $true
    }
    # An exact PBM executable with neither path nor command line exposed cannot
    # be proven to be a portable copy. Fail safe rather than delete a live EXE.
    if ($Process.Name -eq 'PeripheralBatteryManager.exe' -and
        [string]::IsNullOrWhiteSpace($exePath) -and [string]::IsNullOrWhiteSpace($commandLine)) { return $true }
    return $false
}

function Remove-PbmWindowsIntegration([string]$InstalledExe, [string]$InstalledUninstallerBat) {
    if (Test-Path -LiteralPath $RunKeyPath) {
        Remove-ItemProperty -LiteralPath $RunKeyPath -Name 'PeripheralBatteryManager' -ErrorAction SilentlyContinue
    }
    if (Test-PbmRunValueExists) {
        throw 'The PBM startup entry could not be removed from the current-user Run registry key.'
    }

    # Remove only shortcuts whose targets still point to this PBM installation.
    # Preserve any user-created replacement with the same filename.
    $expectedTargets = @($InstalledExe, $InstalledUninstallerBat)
    Remove-PbmOwnedShortcut $DesktopShortcut $expectedTargets
    $appLink = [IO.Path]::Combine($StartMenuRoot, 'Peripheral Battery Manager.lnk')
    $uninstallLink = [IO.Path]::Combine($StartMenuRoot, 'Uninstall Peripheral Battery Manager.lnk')
    Remove-PbmOwnedShortcut $appLink $expectedTargets
    Remove-PbmOwnedShortcut $uninstallLink $expectedTargets

    if (Test-Path -LiteralPath $StartMenuRoot -PathType Container) {
        $remaining = @(Get-ChildItem -LiteralPath $StartMenuRoot -Force -ErrorAction Stop)
        if ($remaining.Count -eq 0) { Remove-Item -LiteralPath $StartMenuRoot -Force -ErrorAction Stop }
    }
    if (Test-Path -LiteralPath $UninstallKeyPath) {
        Remove-Item -LiteralPath $UninstallKeyPath -Recurse -Force -ErrorAction Stop
    }
    if (Test-Path -LiteralPath $UninstallKeyPath) {
        throw 'The PBM uninstall registration could not be removed.'
    }
}


# Resolve the registered custom location before doing anything destructive.
if ([string]::IsNullOrWhiteSpace($InstallRoot)) {
    try {
        $registered = Get-ItemProperty -LiteralPath $UninstallKeyPath -ErrorAction Stop
        if (-not [string]::IsNullOrWhiteSpace([string]$registered.InstallLocation)) {
            $InstallRoot = [string]$registered.InstallLocation
        }
    } catch { }
}
if ([string]::IsNullOrWhiteSpace($InstallRoot)) {
    $localUninstaller = [IO.Path]::Combine($PSScriptRoot, 'Uninstall_PBM.ps1')
    $localExe = [IO.Path]::Combine($PSScriptRoot, 'PeripheralBatteryManager.exe')
    $bundleExe = [IO.Path]::Combine((Split-Path -Parent $PSScriptRoot), 'PeripheralBatteryManager.exe')
    if ((Test-Path -LiteralPath $localExe) -and (Test-Path -LiteralPath $localUninstaller)) {
        # Legacy/custom installed folder without an ARP key.
        $InstallRoot = $PSScriptRoot
    } elseif ((Split-Path -Leaf $PSScriptRoot) -ieq 'installer' -and (Test-Path -LiteralPath $bundleExe)) {
        Show-PbmMessage 'This is a standalone PBM release folder, not the registered installation. No files were removed. Downloaded or portable copies are intentionally left untouched.' $AppName 'Information'
        exit 0
    } else {
        $InstallRoot = $DefaultInstallRoot
    }
}
if ([string]::IsNullOrWhiteSpace($DataRoot)) { $DataRoot = $DefaultDataRoot }

try {
    Write-PbmLog "Uninstaller started: PID=$PID; PowerShell location=$((Get-Location).Path); process current directory=$([Environment]::CurrentDirectory); script=$PSCommandPath"
    $InstallRoot = Get-NormalizedPbmPath $InstallRoot 'PBM installation folder'
    $DataRoot = Get-NormalizedPbmPath $DataRoot 'PBM data folder'
    $DefaultDataRoot = Get-NormalizedPbmPath $DefaultDataRoot 'Default PBM data folder'
    $BuildCacheRoot = Get-NormalizedPbmPath $BuildCacheRoot 'PBM build cache folder'
    $installedExe = [IO.Path]::Combine($InstallRoot, 'PeripheralBatteryManager.exe')
    $installedUninstaller = [IO.Path]::Combine($InstallRoot, 'Uninstall_PBM.ps1')
    $driveRoot = [IO.Path]::GetPathRoot($InstallRoot)
    if (Test-PbmPathEqual $InstallRoot $driveRoot) { throw 'The registered installation path is a drive root; no files were removed.' }
    if ((Test-PbmPathEqual $InstallRoot $LocalAppDataRoot) -or
        (Test-PbmPathEqual $InstallRoot $DefaultDataRoot) -or
        (Test-PbmPathEqual $InstallRoot $BuildCacheRoot)) {
        throw 'The registered installation path overlaps a PBM data/cache root; no files were removed.'
    }
    $protectedRoots = @(
        $LocalAppDataRoot, $DefaultDataRoot, $BuildCacheRoot,
        $RoamingAppDataRoot, $StartMenuRoot, $DesktopRoot, $env:USERPROFILE
    ) | Where-Object { -not [string]::IsNullOrWhiteSpace([string]$_) }
    foreach ($protectedRoot in $protectedRoots) {
        if (Test-PbmPathWithin ([string]$protectedRoot) $InstallRoot) {
            throw "The registered installation folder is a parent of protected user data or Windows folders ('$protectedRoot'). No files were removed."
        }
    }
    if ((Test-PbmPathWithin $InstallRoot $DefaultDataRoot) -or
        (Test-PbmPathWithin $InstallRoot $BuildCacheRoot) -or
        (Test-PbmPathWithin $InstallRoot $RoamingAppDataRoot) -or
        (Test-PbmPathWithin $InstallRoot $StartMenuRoot) -or
        (Test-PbmPathWithin $InstallRoot $DesktopRoot)) {
        throw 'The registered installation folder is inside a protected PBM data/cache or Windows integration folder. No files were removed.'
    }
    $containerRoots = @(
        [IO.Path]::Combine($LocalAppDataRoot, 'Programs'),
        [Environment]::GetFolderPath('MyDocuments'),
        [Environment]::GetFolderPath('MyPictures'),
        [Environment]::GetFolderPath('MyMusic'),
        [Environment]::GetFolderPath('MyVideos'),
        [IO.Path]::Combine([Environment]::GetFolderPath('UserProfile'), 'Downloads'),
        $env:ProgramFiles,
        ${env:ProgramFiles(x86)}
    ) | Where-Object { -not [string]::IsNullOrWhiteSpace([string]$_) }
    foreach ($containerRoot in $containerRoots) {
        if (Test-PbmPathWithin ([string]$containerRoot) $InstallRoot) {
            throw "The registered install path is a standard application/user folder, not a dedicated PBM folder ('$containerRoot'). No files were removed."
        }
    }
    if (-not (Test-PbmPathEqual $DataRoot $DefaultDataRoot)) {
        throw "The requested data folder is not PBM's known per-user data folder ('$DefaultDataRoot'). No files were removed."
    }
    if (-not (Test-Path -LiteralPath $installedExe) -and -not (Test-Path -LiteralPath $installedUninstaller)) {
        throw "The selected folder does not contain PBM's installed executable or uninstaller: $InstallRoot. No files were removed."
    }

    if ($CleanupOnly) {
        Write-PbmLog "Cleanup started for install folder: $InstallRoot"
        # The detached helper must never have the directory being deleted as
        # either its PowerShell location or its Win32 current directory.
        [Environment]::CurrentDirectory = $TempRoot
        Set-Location -LiteralPath $TempRoot -ErrorAction Stop
        Write-PbmLog "Cleanup worker directory check: PID=$PID; PowerShell location=$((Get-Location).Path); process current directory=$([Environment]::CurrentDirectory); target=$InstallRoot"
        Write-PbmLog "Waiting for parent PID=$ParentPid and PBM PID=$WaitForPid to exit before deletion."
        Wait-ForProcessExit $ParentPid
        Wait-ForProcessExit $WaitForPid

        # Remove independent caches first. Keep the installed folder and its
        # uninstaller available until all earlier cleanup steps have succeeded.
        Remove-PbmDirectory $BuildCacheRoot 'PBM build cache'
        if ($DeleteData) {
            Remove-PbmDirectory $DataRoot 'PBM settings/history folder'
        } elseif (Test-Path -LiteralPath $DataRoot) {
            Write-PbmLog "Preserved user settings/history as requested: $DataRoot"
        }

        # Clean only crash-left staging/backup directories carrying PBM's own
        # marker files. This avoids touching similarly named user folders.
        $programsRoot = Split-Path -Parent $InstallRoot
        $installLeaf = Split-Path -Leaf $InstallRoot
        if (Test-Path -LiteralPath $programsRoot -PathType Container) {
            foreach ($candidate in @(Get-ChildItem -LiteralPath $programsRoot -Directory -Force -ErrorAction Stop)) {
                $stageMarker = Join-Path $candidate.FullName '.pbm-install-staging'
                $backupMarker = Join-Path $candidate.FullName '.pbm-install-backup'
                $stageIsStale = (Test-Path -LiteralPath $stageMarker) -and
                    ((Get-Item -LiteralPath $stageMarker).LastWriteTime -lt (Get-Date).AddHours(-1))
                $backupIsStale = (Test-Path -LiteralPath $backupMarker) -and
                    ((Get-Item -LiteralPath $backupMarker).LastWriteTime -lt (Get-Date).AddHours(-1))
                $isStage = ($candidate.Name -like 'PBM-Install-*') -and $stageIsStale
                $isBackup = ($candidate.Name -like ($installLeaf + '.backup-*')) -and $backupIsStale
                if ($isStage -or $isBackup) { Remove-PbmDirectory $candidate.FullName 'PBM staging/rollback folder' }
            }
        }

        # This is deliberately last among program/data directories so a cache
        # or data failure cannot erase the installed retry path.
        Remove-PbmDirectory $InstallRoot 'PBM application folder'
        Remove-PbmWindowsIntegration $installedExe ([IO.Path]::Combine($InstallRoot, 'Uninstall_PBM.bat'))
        if (Test-Path -LiteralPath $InstallRoot) { throw "PBM application folder remains after cleanup: $InstallRoot" }
        if (Test-Path -LiteralPath $BuildCacheRoot) { throw "PBM build cache remains after cleanup: $BuildCacheRoot" }
        if ($DeleteData -and (Test-Path -LiteralPath $DataRoot)) { throw "PBM data folder remains after cleanup: $DataRoot" }
        $successMessage = if ($DeleteData) {
            'Peripheral Battery Manager has been fully uninstalled. Its program files, settings, battery history, build cache, shortcuts and startup entry have been removed. Downloaded build kits and standalone copies were left untouched.'
        } else {
            'Peripheral Battery Manager has been uninstalled. Its program files, build cache, shortcuts and startup entry have been removed. Your settings and battery history were preserved. Downloaded build kits and standalone copies were left untouched.'
        }
        if ($script:CleanupWarnings.Count -gt 0) {
            $successMessage += "`n`nSome same-named shortcuts were preserved because Windows could not verify that they belonged to PBM:"
            $successMessage += "`n" + ($script:CleanupWarnings -join "`n")
        }
        Write-PbmLog 'Uninstall completed successfully.'
        # Best-effort removal of diagnostic logs and the detached helper. The
        # app/data/registry/shortcut cleanup has already been verified above.
        foreach ($logFile in @($InstallLogPath, $UninstallLogPath)) {
            try {
                if (Test-Path -LiteralPath $logFile) {
                    Remove-Item -LiteralPath $logFile -Force -ErrorAction Stop
                    if (Test-Path -LiteralPath $logFile) { throw "Log file remains: $logFile" }
                }
            } catch {
                $successMessage += "`n`nNote: Windows could not remove a temporary diagnostic log: $logFile"
            }
        }
        try { Remove-Item -LiteralPath $PSCommandPath -Force -ErrorAction SilentlyContinue } catch { }
        Show-PbmMessage $successMessage $AppName 'Information'
        exit 0
    }

    try { Add-Type -AssemblyName System.Windows.Forms -ErrorAction Stop }
    catch { throw 'Windows Forms is unavailable, so PBM cannot display the uninstall confirmation. No files were removed.' }

    if ($Confirmed) {
        $RemoveData = [bool]$DeleteData
    } else {
        $choice = [System.Windows.Forms.MessageBox]::Show(
            "Remove Peripheral Battery Manager?`n`nYes = remove the app, settings, battery history, caches and PBM logs.`nNo = remove the app and build cache, but keep settings and battery history.`nCancel = do nothing.`n`nDownloaded build kits, release ZIPs and standalone copies outside the install folder are not removed.",
            $AppName, [System.Windows.Forms.MessageBoxButtons]::YesNoCancel,
            [System.Windows.Forms.MessageBoxIcon]::Question
        )
        if ($choice -eq [System.Windows.Forms.DialogResult]::Cancel) { exit 0 }
        $RemoveData = ($choice -eq [System.Windows.Forms.DialogResult]::Yes)
    }

    $processSnapshot = Get-PbmProcessSnapshot
    $installedExeFull = [IO.Path]::GetFullPath($installedExe)
    $installedProcesses = @($processSnapshot | Where-Object {
        if ([int]$_.ProcessId -eq $WaitForPid) { return $false }
        Test-IsInstalledPbmProcess $_ $InstallRoot $installedExeFull
    })
    if ($installedProcesses.Count -gt 0) {
        $locations = @($installedProcesses | ForEach-Object {
            if ($_.ExecutablePath) { "PID $($_.ProcessId): $($_.ExecutablePath)" }
            else { "PID $($_.ProcessId) ($($_.Name)); path unavailable" }
        }) -join "`n"
        Show-PbmMessage "The installed PBM application is still running:`n$locations`n`nExit the installed copy from its notification-area icon, then run uninstall again. Downloaded standalone copies elsewhere do not block removal." $AppName 'Warning'
        exit 1
    }

    $otherPbmProcesses = @($processSnapshot | Where-Object {
        if ([int]$_.ProcessId -eq $WaitForPid) { return $false }
        if (-not (Test-IsPbmProcess $_)) { return $false }
        return -not (Test-IsInstalledPbmProcess $_ $InstallRoot $installedExeFull)
    })
    if ($RemoveData -and $otherPbmProcesses.Count -gt 0) {
        $locations = @($otherPbmProcesses | ForEach-Object {
            if ($_.ExecutablePath) { "PID $($_.ProcessId): $($_.ExecutablePath)" }
            else { "PID $($_.ProcessId) ($($_.Name)); location unavailable" }
        }) -join "`n"
        Show-PbmMessage "A separate PBM copy is still running:`n$locations`n`nIt may be using the same settings/history database. Exit that copy before complete data removal. To uninstall the installed program while preserving data, run uninstall again and choose No." $AppName 'Warning'
        exit 1
    }

    # Copy the uninstaller to TEMP before starting detached cleanup. The child
    # waits for this PowerShell process and the PBM process (when launched in-app)
    # to exit, then removes the program safely without deleting a live script.
    $tempScript = [IO.Path]::Combine($TempRoot, 'PBM-Uninstall-' + [Guid]::NewGuid().ToString('N') + '.ps1')
    Copy-Item -LiteralPath $PSCommandPath -Destination $tempScript -Force
    $arguments = @(
        '-NoLogo', '-NoProfile', '-ExecutionPolicy', 'Bypass', '-WindowStyle', 'Hidden',
        '-File', ('"' + $tempScript + '"'),
        '-CleanupOnly', '-InstallRoot', ('"' + $InstallRoot + '"'),
        '-DataRoot', ('"' + $DataRoot + '"'),
        '-ParentPid', ([string]$PID), '-WaitForPid', ([string]$WaitForPid)
    )
    if ($RemoveData) { $arguments += '-DeleteData' }
    try {
        $cleanup = Start-Process -FilePath 'powershell.exe' -ArgumentList $arguments -WorkingDirectory $TempRoot -WindowStyle Hidden -PassThru -ErrorAction Stop
        if (-not $cleanup) { throw 'Windows did not start the PBM cleanup process.' }
    } catch {
        Remove-Item -LiteralPath $tempScript -Force -ErrorAction SilentlyContinue
        throw "The uninstall cleanup could not be started. PBM remains installed and registered. $($_.Exception.Message)"
    }
    Write-PbmLog "Detached cleanup process started (PID $($cleanup.Id)); waiting for installer and PBM to exit."
    Show-PbmMessage 'PBM cleanup has started. A second confirmation will appear only after removal has been verified. Do not restart PBM while cleanup is running.' $AppName 'Information'
    exit 0

} catch {
    $details = $_.Exception.Message
    Write-PbmLog "ERROR: $details"
    if ($_.InvocationInfo -and $_.InvocationInfo.PositionMessage) { Write-PbmLog $_.InvocationInfo.PositionMessage.Trim() }
    Show-PbmMessage "PBM could not be completely uninstalled. No success was reported. Check the log at:`n$UninstallLogPath`n`nError: $details" $AppName 'Error'
    exit 1
}
