# PBM per-user standalone installer (Windows PowerShell 5.1+; no Python required).
$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'
$BundleRoot = Split-Path -Parent $PSScriptRoot
# Replaced by the Windows build step. The runtime installer ZIP deliberately
# contains no separate uninstaller files; these are materialized in the
# installed application folder after the user selects the destination.
$EmbeddedUninstallerScriptBase64 = @'
__PBM_UNINSTALLER_SCRIPT_BASE64__
'@
$EmbeddedUninstallerBatchBase64 = @'
__PBM_UNINSTALLER_BATCH_BASE64__
'@
$AppName = 'Peripheral Battery Manager'
$TranscriptStarted = $false
$LogPath = $null
$logCandidates = @($env:TEMP, [IO.Path]::GetTempPath(), $env:LOCALAPPDATA, $env:USERPROFILE)
foreach ($candidate in $logCandidates) {
    if ([string]::IsNullOrWhiteSpace([string]$candidate)) { continue }
    try {
        $logDirectory = [IO.Path]::GetFullPath([string]$candidate)
        if (-not (Test-Path -LiteralPath $logDirectory -PathType Container)) {
            New-Item -ItemType Directory -Path $logDirectory -Force -ErrorAction Stop | Out-Null
        }
        $probe = [IO.Path]::Combine($logDirectory, '.pbm-log-probe-' + [Guid]::NewGuid().ToString('N'))
        [IO.File]::WriteAllText($probe, 'PBM')
        [IO.File]::Delete($probe)
        $LogPath = [IO.Path]::Combine($logDirectory, 'PeripheralBatteryManager_Install.log')
        break
    } catch { continue }
}
if ([string]::IsNullOrWhiteSpace($LogPath)) { throw 'Could not find a writable location for the PBM installer log.' }
try {
    Start-Transcript -Path $LogPath -Force -ErrorAction Stop | Out-Null
    $TranscriptStarted = $true
} catch {
    try { Add-Content -LiteralPath $LogPath -Value ('Transcript startup failed: ' + $_.Exception.Message) -ErrorAction Stop } catch { }
}
Add-Type -AssemblyName System.Windows.Forms
$DefaultInstallRoot = Join-Path $env:LOCALAPPDATA 'Programs\PeripheralBatteryManager'
$DataRoot = Join-Path $env:LOCALAPPDATA 'PeripheralBatteryManager'
$StartMenuRoot = Join-Path $env:APPDATA 'Microsoft\Windows\Start Menu\Programs\Peripheral Battery Manager'
$DesktopShortcut = Join-Path ([Environment]::GetFolderPath('Desktop')) 'Peripheral Battery Manager.lnk'
$RunKeyPath = 'HKCU:\Software\Microsoft\Windows\CurrentVersion\Run'
$RunValueName = 'PeripheralBatteryManager'
$AppUserModelId = 'PeripheralBatteryManager.Desktop'
$UninstallKeyPath = 'HKCU:\Software\Microsoft\Windows\CurrentVersion\Uninstall\PeripheralBatteryManager'
$ExistingInstallProperties = Get-ItemProperty -LiteralPath $UninstallKeyPath -ErrorAction SilentlyContinue
$PreviousInstallRoot = $DefaultInstallRoot
if ($ExistingInstallProperties -and $ExistingInstallProperties.InstallLocation) {
    try { $PreviousInstallRoot = [IO.Path]::GetFullPath([string]$ExistingInstallProperties.InstallLocation) } catch { }
}
$InstallRoot = $PreviousInstallRoot
$ProgramsRoot = Split-Path -Parent $InstallRoot
$StageRoot = $null
$BackupRoot = $null
$OldMoved = $false
$PreviousStartupCommand = $null
$PreviousStartupExisted = $false
$PreviousUninstallProperties = $ExistingInstallProperties
$PreviousUninstallExisted = $null -ne $PreviousUninstallProperties
$HadExistingInstall = Test-Path -LiteralPath (Join-Path $InstallRoot 'PeripheralBatteryManager.exe')
$HadRegisteredInstall = $PreviousUninstallExisted -and (Test-Path -LiteralPath (Join-Path $PreviousInstallRoot 'PeripheralBatteryManager.exe'))
$HadTargetDirectoryBeforeInstall = $false
$ShortcutShell = $null

function Ensure-PbmRegistryKey([string]$Path) {
    # Never use New-Item -Force on a registry key: the Registry provider
    # recreates an existing key and clears all its values. CreateSubKey opens
    # an existing key intact and creates it only when missing.
    $prefix = 'HKCU:\'
    if (-not $Path.StartsWith($prefix, [StringComparison]::OrdinalIgnoreCase)) {
        throw "Refusing to create a registry key outside HKCU: $Path"
    }
    $subKey = $Path.Substring($prefix.Length).Replace('/', '\')
    $key = [Microsoft.Win32.Registry]::CurrentUser.CreateSubKey($subKey)
    if ($null -eq $key) { throw "Could not open or create registry key: $Path" }
    $key.Dispose()
}

function Write-Step([string]$Message) {
    $line = '[' + (Get-Date -Format 'HH:mm:ss') + '] ' + $Message
    Write-Host $line
    if (-not $script:TranscriptStarted -and $script:LogPath) {
        try { Add-Content -LiteralPath $script:LogPath -Value $line -ErrorAction Stop } catch { }
    }
}
function New-PbmShortcut([string]$Path, [string]$Target, [string]$WorkingDirectory, [string]$Icon) {
    $shell = New-Object -ComObject WScript.Shell
    $shortcut = $shell.CreateShortcut($Path)
    $shortcut.TargetPath = $Target
    $shortcut.WorkingDirectory = $WorkingDirectory
    $shortcut.IconLocation = $Icon
    $shortcut.Save()
}

function Remove-PbmShortcutIfTargetMatches([string]$Path, [string]$ExpectedTarget) {
    if (-not (Test-Path -LiteralPath $Path)) { return }
    $shell = $null
    $shortcut = $null
    try {
        $shell = New-Object -ComObject WScript.Shell
        $shortcut = $shell.CreateShortcut($Path)
        $actual = [string]$shortcut.TargetPath
        if (-not [string]::IsNullOrWhiteSpace($actual)) {
            $actualFull = [IO.Path]::GetFullPath($actual)
            $expectedFull = [IO.Path]::GetFullPath($ExpectedTarget)
            if ([StringComparer]::OrdinalIgnoreCase.Equals($actualFull, $expectedFull)) {
                Remove-Item -LiteralPath $Path -Force -ErrorAction Stop
            }
        }
    } catch {
        Write-Step "WARNING: Could not safely remove rollback shortcut $Path. $($_.Exception.Message)"
    } finally {
        if ($shortcut -and [Runtime.InteropServices.Marshal]::IsComObject($shortcut)) {
            [void][Runtime.InteropServices.Marshal]::ReleaseComObject($shortcut)
        }
        if ($shell -and [Runtime.InteropServices.Marshal]::IsComObject($shell)) {
            [void][Runtime.InteropServices.Marshal]::ReleaseComObject($shell)
        }
    }
}

function Set-PbmShortcutIdentity([string]$Path, [string]$RelaunchCommand, [string]$IconPath) {
    try {
        # The process/window AppUserModelID must match the Start Menu shortcut's
        # PKEY_AppUserModel_ID. Otherwise Windows can group the pythonw.exe host
        # under a generic host identity even when the Tk HWND has the PBM feather HICON.
        if (-not ('PBM.ShortcutProperties' -as [type])) {
            Add-Type -TypeDefinition @'
    using System;
    using System.Runtime.InteropServices;

    namespace PBM {
        [StructLayout(LayoutKind.Sequential, Pack = 4)]
        public struct PropertyKey {
            public Guid FormatId;
            public uint PropertyId;
        }

        [StructLayout(LayoutKind.Explicit, Size = 16)]
        public struct PropVariant {
            [FieldOffset(0)] public ushort VariantType;
            [FieldOffset(8)] public IntPtr StringValue;
        }

        [ComImport]
        [Guid("886D8EEB-8CF2-4446-8D02-CDBA1DBDCF99")]
        [InterfaceType(ComInterfaceType.InterfaceIsIUnknown)]
        public interface IPropertyStore {
            void GetCount(out uint count);
            void GetAt(uint index, out PropertyKey key);
            void GetValue(ref PropertyKey key, out PropVariant value);
            void SetValue(ref PropertyKey key, ref PropVariant value);
            void Commit();
        }

        public static class ShortcutProperties {
            [DllImport("shell32.dll", CharSet = CharSet.Unicode, PreserveSig = true)]
            private static extern int SHGetPropertyStoreFromParsingName(
                string path, IntPtr bindContext, uint flags, ref Guid interfaceId,
                [MarshalAs(UnmanagedType.Interface)] out IPropertyStore propertyStore);

            [DllImport("ole32.dll", PreserveSig = true)]
            private static extern int PropVariantClear(ref PropVariant value);

            private static void SetString(IPropertyStore store, Guid formatId, uint propertyId, string text) {
                var key = new PropertyKey { FormatId = formatId, PropertyId = propertyId };
                var value = new PropVariant { VariantType = 31, StringValue = Marshal.StringToCoTaskMemUni(text) };
                try { store.SetValue(ref key, ref value); }
                finally { PropVariantClear(ref value); }
            }

            public static void SetApplicationIdentity(string linkPath, string appId,
                    string relaunchCommand, string relaunchIcon, string displayName) {
                Guid iid = typeof(IPropertyStore).GUID;
                IPropertyStore store;
                int result = SHGetPropertyStoreFromParsingName(linkPath, IntPtr.Zero, 0x2, ref iid, out store);
                Marshal.ThrowExceptionForHR(result);
                try {
                    Guid formatId = new Guid("9F4C2855-9F79-4B39-A8D0-E1D42DE1D5F3");
                    SetString(store, formatId, 5, appId);             // PKEY_AppUserModel_ID
                    SetString(store, formatId, 2, relaunchCommand);  // RelaunchCommand
                    SetString(store, formatId, 3, relaunchIcon);     // PKEY_AppUserModel_RelaunchIconResource
                    SetString(store, formatId, 4, displayName);     // RelaunchDisplayNameResource
                    store.Commit();
                }
                finally { Marshal.ReleaseComObject(store); }
            }
        }
    }
'@ -Language CSharp
        }
        $relaunchIcon = $IconPath + ',0'
        [PBM.ShortcutProperties]::SetApplicationIdentity(
            $Path, $AppUserModelId, $RelaunchCommand, $relaunchIcon, $AppName
        )
    } catch {
        # Shortcut metadata is a shell enhancement, not an installation
        # prerequisite. Keep the shortcut/icon and report if the shell API is
        # unavailable so a metadata failure cannot roll back a valid upgrade.
        Write-Step ("WARNING: Could not stamp PBM's Windows app identity on shortcut $Path : $($_.Exception.Message)")
    }
}

function Get-PbmInstallLocation([string]$InitialPath) {
    # One compact form combines the install confirmation with the location choice.
    # No extra setup questions are shown after the user clicks Install.
    $form = New-Object System.Windows.Forms.Form
    $form.Text = 'Install Peripheral Battery Manager'
    $form.StartPosition = 'CenterScreen'
    $form.FormBorderStyle = [System.Windows.Forms.FormBorderStyle]::FixedDialog
    $form.MaximizeBox = $false
    $form.MinimizeBox = $false
    $form.ShowInTaskbar = $true
    $form.TopMost = $true
    $form.ClientSize = New-Object System.Drawing.Size(650, 176)

    $label = New-Object System.Windows.Forms.Label
    $label.Text = 'Choose where Peripheral Battery Manager will be installed:'
    $label.AutoSize = $true
    $label.Location = New-Object System.Drawing.Point(18, 18)
    $form.Controls.Add($label)

    $pathBox = New-Object System.Windows.Forms.TextBox
    $pathBox.Location = New-Object System.Drawing.Point(18, 48)
    $pathBox.Size = New-Object System.Drawing.Size(500, 25)
    $pathBox.Anchor = 'Top,Left,Right'
    $pathBox.Text = $InitialPath
    $form.Controls.Add($pathBox)

    $browseButton = New-Object System.Windows.Forms.Button
    $browseButton.Text = 'Browse...'
    $browseButton.Location = New-Object System.Drawing.Point(530, 46)
    $browseButton.Size = New-Object System.Drawing.Size(100, 28)
    $browseButton.Anchor = 'Top,Right'
    $browseButton.Add_Click({
        $dialog = New-Object System.Windows.Forms.FolderBrowserDialog
        $dialog.Description = 'Choose the destination folder for Peripheral Battery Manager.'
        $dialog.ShowNewFolderButton = $true
        $initial = [string]$pathBox.Text
        $initial = $initial.Trim()
        if (-not [string]::IsNullOrWhiteSpace($initial)) {
            try {
                $initialFull = [IO.Path]::GetFullPath([Environment]::ExpandEnvironmentVariables($initial))
                if (Test-Path -LiteralPath $initialFull -PathType Container) {
                    $dialog.SelectedPath = $initialFull
                } else {
                    $initialParent = Split-Path -Parent $initialFull
                    if (-not [string]::IsNullOrWhiteSpace($initialParent) -and
                        (Test-Path -LiteralPath $initialParent -PathType Container)) {
                        $dialog.SelectedPath = $initialParent
                    }
                }
            } catch {
                # The folder picker still opens at its normal default. Invalid
                # text remains visible and is reported by the main validator.
            }
        }
        try {
            if ($dialog.ShowDialog($form) -eq [System.Windows.Forms.DialogResult]::OK) {
                if ([string]::IsNullOrWhiteSpace([string]$dialog.SelectedPath)) {
                    throw 'Windows did not return a folder from the folder picker.'
                }
                $selected = [IO.Path]::GetFullPath([string]$dialog.SelectedPath)
                if ((Split-Path -Leaf $selected) -ieq 'PeripheralBatteryManager') {
                    $pathBox.Text = $selected
                } else {
                    $pathBox.Text = Join-Path $selected 'PeripheralBatteryManager'
                }
            }
        } catch {
            [System.Windows.Forms.MessageBox]::Show(
                ('Could not use that installation folder. ' + $_.Exception.Message),
                'Peripheral Battery Manager',
                [System.Windows.Forms.MessageBoxButtons]::OK,
                [System.Windows.Forms.MessageBoxIcon]::Warning
            ) | Out-Null
            Write-Step ('Folder picker error: ' + $_.Exception.Message)
        } finally {
            $dialog.Dispose()
        }
    })
    $form.Controls.Add($browseButton)

    $hint = New-Object System.Windows.Forms.Label
    $hint.Text = 'Settings and battery history remain in your Windows user profile. Administrator access is normally not required.'
    $hint.AutoSize = $false
    $hint.Size = New-Object System.Drawing.Size(610, 34)
    $hint.Location = New-Object System.Drawing.Point(18, 82)
    $form.Controls.Add($hint)

    $installButton = New-Object System.Windows.Forms.Button
    $installButton.Text = 'Install'
    $installButton.DialogResult = [System.Windows.Forms.DialogResult]::OK
    $installButton.Location = New-Object System.Drawing.Point(440, 130)
    $installButton.Size = New-Object System.Drawing.Size(90, 30)
    $form.Controls.Add($installButton)

    $cancelButton = New-Object System.Windows.Forms.Button
    $cancelButton.Text = 'Cancel'
    $cancelButton.DialogResult = [System.Windows.Forms.DialogResult]::Cancel
    $cancelButton.Location = New-Object System.Drawing.Point(538, 130)
    $cancelButton.Size = New-Object System.Drawing.Size(90, 30)
    $form.Controls.Add($cancelButton)

    $form.AcceptButton = $installButton
    $form.CancelButton = $cancelButton
    $dialogResult = $form.ShowDialog()
    $selectedPath = if ($dialogResult -eq [System.Windows.Forms.DialogResult]::OK) { [string]$pathBox.Text.Trim() } else { $null }
    $form.Dispose()
    return $selectedPath
}

function Get-NormalizedPath([string]$Path) {
    if ([string]::IsNullOrWhiteSpace($Path)) {
        throw 'The installation folder is empty. Enter or choose a valid folder, then click Install.'
    }
    $expandedPath = [Environment]::ExpandEnvironmentVariables($Path.Trim())
    Write-Step ("Validating installation path: [" + [string]$expandedPath + "]")
    if ([string]::IsNullOrWhiteSpace($expandedPath)) {
        throw 'The installation folder is empty. Enter or choose a valid folder, then click Install.'
    }
    try { $fullPath = [IO.Path]::GetFullPath($expandedPath) }
    catch { throw "The installation folder is not a valid Windows path: '$Path'. $($_.Exception.Message)" }
    $rootPath = [IO.Path]::GetPathRoot($fullPath)
    if ([string]::IsNullOrWhiteSpace($rootPath)) {
        throw "The installation path does not identify a valid Windows drive or volume: '$Path'."
    }
    if ($fullPath.Length -gt $rootPath.Length) {
        $fullPath = $fullPath.TrimEnd([char[]]@([IO.Path]::DirectorySeparatorChar, [IO.Path]::AltDirectorySeparatorChar))
    }
    return $fullPath
}

function Test-PbmProcessAtPath($Process, [string[]]$CandidateExePaths) {
    $isPbm = ($Process.Name -eq 'PeripheralBatteryManager.exe') -or
        (($Process.Name -in @('python.exe','pythonw.exe')) -and $Process.CommandLine -and
         $Process.CommandLine -match 'PeripheralBatteryManager' -and $Process.CommandLine -match 'main\.py')
    if (-not $isPbm) { return $false }
    if (-not [string]::IsNullOrWhiteSpace([string]$Process.ExecutablePath)) {
        try {
            $processPath = Get-NormalizedPath ([string]$Process.ExecutablePath)
            foreach ($candidate in $CandidateExePaths) {
                if ([StringComparer]::OrdinalIgnoreCase.Equals($processPath, (Get-NormalizedPath $candidate))) { return $true }
            }
            return $false
        } catch { return $false }
    }
    # When Windows does not expose ExecutablePath, only block if the command line
    # explicitly identifies one of the managed install locations. Unknown standalone
    # copies must not block an install/upgrade.
    $commandLine = [string]$Process.CommandLine
    foreach ($candidate in $CandidateExePaths) {
        if ($commandLine -and $commandLine.IndexOf($candidate, [StringComparison]::OrdinalIgnoreCase) -ge 0) { return $true }
    }
    return $false
}

try {
    $selectedInstallRoot = Get-PbmInstallLocation $InstallRoot
    if ($null -eq $selectedInstallRoot) { Write-Step 'Installation cancelled by the user.'; exit 0 }
    Write-Step ("Raw install dialog result: [" + [string]$selectedInstallRoot + "]")
    if ([string]::IsNullOrWhiteSpace([string]$selectedInstallRoot)) { throw 'The install dialog returned an empty folder. Choose a valid folder and try again.' }
    $selectedInstallRoot = [Environment]::ExpandEnvironmentVariables($selectedInstallRoot)
    $InstallRoot = Get-NormalizedPath $selectedInstallRoot
    $PreviousInstallRoot = Get-NormalizedPath $PreviousInstallRoot
    if (Test-Path -LiteralPath $InstallRoot -PathType Leaf) {
        throw 'The selected installation path is an existing file. Choose a folder instead.'
    }
    $driveRoot = [IO.Path]::GetPathRoot($InstallRoot)
    if ([string]::IsNullOrWhiteSpace($InstallRoot) -or
        [StringComparer]::OrdinalIgnoreCase.Equals($InstallRoot, $driveRoot)) {
        throw 'Choose a folder below a drive root, not the drive root itself.'
    }
    # Derive the parent with .NET path normalization. Split-Path can return a
    # drive-relative value such as 'D:' for a destination directly below a drive
    # root; that is not a safe filesystem path for New-Item.
    try { $ProgramsRoot = [IO.Path]::GetFullPath([IO.Path]::Combine($InstallRoot, '..')) }
    catch { throw "Could not resolve the parent folder for the selected destination '$InstallRoot'. $($_.Exception.Message)" }
    if ([string]::IsNullOrWhiteSpace($ProgramsRoot)) { throw 'The selected installation folder is not valid.' }
    $protectedRoots = @(
        (Join-Path $env:LOCALAPPDATA 'PeripheralBatteryManager'),
        (Join-Path $env:LOCALAPPDATA 'PeripheralBatteryManagerBuild'),
        (Join-Path $env:APPDATA 'Microsoft\Windows\Start Menu\Programs\Peripheral Battery Manager')
    )
    foreach ($protectedRoot in $protectedRoots) {
        $protectedFull = Get-NormalizedPath $protectedRoot
        $installPrefix = $InstallRoot.TrimEnd([char[]]@('\','/')) + [IO.Path]::DirectorySeparatorChar
        $protectedPrefix = $protectedFull.TrimEnd([char[]]@('\','/')) + [IO.Path]::DirectorySeparatorChar
        $overlaps = [StringComparer]::OrdinalIgnoreCase.Equals($InstallRoot, $protectedFull) -or
            $protectedFull.StartsWith($installPrefix, [StringComparison]::OrdinalIgnoreCase) -or
            $InstallRoot.StartsWith($protectedPrefix, [StringComparison]::OrdinalIgnoreCase)
        if ($overlaps) {
            throw "The selected installation folder would overlap PBM data, build cache, or Windows integration: $protectedRoot"
        }
    }
    # These are application containers, not valid app-specific install targets.
    # Descendant folders remain allowed (e.g. Programs\PeripheralBatteryManager).
    $containerRoots = @(
        (Join-Path $env:LOCALAPPDATA 'Programs'),
        [Environment]::GetFolderPath('Desktop'),
        [Environment]::GetFolderPath('MyDocuments'),
        [Environment]::GetFolderPath('MyPictures'),
        [Environment]::GetFolderPath('MyMusic'),
        [Environment]::GetFolderPath('MyVideos'),
        [IO.Path]::Combine([Environment]::GetFolderPath('UserProfile'), 'Downloads'),
        $env:ProgramFiles,
        ${env:ProgramFiles(x86)}
    ) | Where-Object { -not [string]::IsNullOrWhiteSpace([string]$_) }
    foreach ($containerRoot in $containerRoots) {
        $containerFull = Get-NormalizedPath ([string]$containerRoot)
        $installPrefix = $InstallRoot.TrimEnd([char[]]@('\','/')) + [IO.Path]::DirectorySeparatorChar
        if ([StringComparer]::OrdinalIgnoreCase.Equals($InstallRoot, $containerFull) -or
            $containerFull.StartsWith($installPrefix, [StringComparison]::OrdinalIgnoreCase)) {
            throw "Choose a dedicated PBM folder inside the application container, not the container itself: $containerRoot"
        }
    }
    $StageRoot = Join-Path $ProgramsRoot ('PBM-Install-' + [Guid]::NewGuid().ToString('N'))
    $BackupRoot = $InstallRoot + '.backup-' + [Guid]::NewGuid().ToString('N')
    $HadExistingInstall = Test-Path -LiteralPath (Join-Path $InstallRoot 'PeripheralBatteryManager.exe')

    if (-not [Environment]::Is64BitOperatingSystem) { throw 'PBM standalone currently supports 64-bit Windows 10 and Windows 11.' }
    $SourceExe = Join-Path $BundleRoot 'PeripheralBatteryManager.exe'
    if (-not (Test-Path -LiteralPath $SourceExe)) {
        throw 'The application files are missing. Extract the complete installer ZIP, then run Install_PBM.bat.'
    }
    $VersionInfo = [Diagnostics.FileVersionInfo]::GetVersionInfo($SourceExe)
    $AppVersion = [string]$VersionInfo.ProductVersion
    if ([string]::IsNullOrWhiteSpace($AppVersion)) { $AppVersion = [string]$VersionInfo.FileVersion }
    if ([string]::IsNullOrWhiteSpace($AppVersion)) { throw 'Could not read PBM version metadata from the executable.' }

    Write-Step "Resolved installation parent: [$ProgramsRoot]"
    # Directory.CreateDirectory accepts drive roots and creates missing parents
    # without PowerShell provider parsing of drive-relative strings.
    if (-not [IO.Directory]::Exists($ProgramsRoot)) {
        [void][IO.Directory]::CreateDirectory($ProgramsRoot)
    }
    if (-not [IO.Directory]::Exists($ProgramsRoot)) {
        throw "Could not create the parent directory for the selected installation folder: $ProgramsRoot"
    }
    Write-Step "Installer log: $LogPath"

    # Only a copy from the current installed location or selected destination can
    # block this install. A standalone copy in Downloads is independent.
    $managedExePaths = @((Join-Path $PreviousInstallRoot 'PeripheralBatteryManager.exe'),
                         (Join-Path $InstallRoot 'PeripheralBatteryManager.exe'))
    try {
        $processSnapshot = @(Get-CimInstance Win32_Process -ErrorAction Stop)
    } catch {
        throw "Windows could not verify whether the installed PBM process is running. Close PBM and retry. Details: $($_.Exception.Message)"
    }
    $allPbmProcesses = @($processSnapshot | Where-Object {
        ($_.Name -eq 'PeripheralBatteryManager.exe') -or
        (($_.Name -in @('python.exe','pythonw.exe')) -and $_.CommandLine -and
         $_.CommandLine -match 'PeripheralBatteryManager' -and $_.CommandLine -match 'main\.py')
    })
    $Running = @($allPbmProcesses | Where-Object { Test-PbmProcessAtPath $_ $managedExePaths })
    $StandaloneCopiesRunning = @($allPbmProcesses | Where-Object { -not (Test-PbmProcessAtPath $_ $managedExePaths) })
    if ($Running.Count -gt 0) {
        $RunningPaths = @($Running | ForEach-Object {
            if ($_.ExecutablePath) { "PID $($_.ProcessId): $($_.ExecutablePath)" } else { "PID $($_.ProcessId) ($($_.Name))" }
        }) -join "`n"
        throw "The installed PBM copy is still running:`n$RunningPaths`nExit that installed copy from its notification-area icon, then run the installer again. Standalone copies elsewhere do not block installation."
    }

    $PreviousUninstallProperties = $ExistingInstallProperties
    $PreviousUninstallExisted = $null -ne $PreviousUninstallProperties

    # Never overwrite an unrelated non-empty folder. It is a managed PBM
    # destination only when it contains the executable at the registered path.
    $HadTargetDirectoryBeforeInstall = Test-Path -LiteralPath $InstallRoot -PathType Container
    $isManagedTarget = [StringComparer]::OrdinalIgnoreCase.Equals($InstallRoot, $PreviousInstallRoot) -and
        (Test-Path -LiteralPath (Join-Path $InstallRoot 'PeripheralBatteryManager.exe'))
    if ($HadTargetDirectoryBeforeInstall -and -not $isManagedTarget) {
        $otherItems = @(Get-ChildItem -LiteralPath $InstallRoot -Force -ErrorAction SilentlyContinue)
        if ($otherItems.Count -gt 0) {
            throw "The selected folder is not an empty PBM folder: $InstallRoot`nChoose an empty folder or the currently installed PBM folder."
        }
    }
    # Create the target before probing it. Testing only its parent can reject a
    # pre-existing writable destination, and can report a confusing drive-root
    # path. This remains per-user: there is no elevation or ACL weakening.
    if (-not (Test-Path -LiteralPath $InstallRoot -PathType Container)) {
        try { [IO.Directory]::CreateDirectory($InstallRoot) | Out-Null }
        catch {
            throw "Windows would not let this user create the selected PBM folder: $InstallRoot. Choose the default per-user Programs location or another folder you can write to. $($_.Exception.Message)"
        }
    }
    $probeFile = Join-Path $InstallRoot ('.pbm-write-check-' + [Guid]::NewGuid().ToString('N') + '.tmp')
    try {
        [IO.File]::WriteAllText($probeFile, 'PBM')
        [IO.File]::Delete($probeFile)
    } catch {
        throw "PBM cannot write inside the selected location: $InstallRoot. Choose the default per-user Programs location or another folder you can write to. $($_.Exception.Message)"
    }

    if (Test-Path -LiteralPath $RunKeyPath) {
        $runKey = Get-ItemProperty -LiteralPath $RunKeyPath -ErrorAction SilentlyContinue
        $PreviousStartupExisted = $null -ne $runKey -and $runKey.PSObject.Properties.Name -contains $RunValueName
        if ($PreviousStartupExisted) { $PreviousStartupCommand = [string]$runKey.$RunValueName }
    }
    $SettingsPath = Join-Path $DataRoot 'settings.json'
    $StartupEnabled = $PreviousStartupExisted
    if (Test-Path -LiteralPath $SettingsPath) {
        try {
            $settings = Get-Content -LiteralPath $SettingsPath -Raw | ConvertFrom-Json
            $startupProperty = $settings.PSObject.Properties['start_with_windows']
            if ($null -ne $startupProperty) { $StartupEnabled = [bool]$startupProperty.Value }
        } catch { Write-Step 'WARNING: Existing settings could not be read for startup preference; preserving registry state.' }
    }

    Write-Step "Preparing PBM $AppVersion as a self-contained application."
    New-Item -ItemType Directory -Force -Path $StageRoot | Out-Null
    Set-Content -LiteralPath (Join-Path $StageRoot '.pbm-install-staging') -Value 'PBM staging folder' -NoNewline
    $StagedExe = Join-Path $StageRoot 'PeripheralBatteryManager.exe'
    Copy-Item -LiteralPath $SourceExe -Destination $StagedExe -Force
    if (-not (Test-Path -LiteralPath $StagedExe)) { throw 'The copied standalone application is incomplete.' }

    if (Test-Path -LiteralPath $InstallRoot) {
        if (Test-Path -LiteralPath (Join-Path $InstallRoot 'PeripheralBatteryManager.exe')) {
            Write-Step 'Backing up the previous application folder for rollback.'
            Move-Item -LiteralPath $InstallRoot -Destination $BackupRoot
            $OldMoved = $true
            Set-Content -LiteralPath (Join-Path $BackupRoot '.pbm-install-backup') -Value 'PBM rollback folder' -NoNewline
        } else {
            # Windows Move-Item nests a source directory inside an existing
            # destination directory. Remove only a validated empty folder so
            # the executable lands at the exact selected install path.
            $remaining = @(Get-ChildItem -LiteralPath $InstallRoot -Force -ErrorAction SilentlyContinue)
            if ($remaining.Count -gt 0) { throw 'The selected destination is no longer empty; installation was cancelled safely.' }
            Remove-Item -LiteralPath $InstallRoot -Force
        }
    }
    # Keep the marker inside the staged folder while moving it, so a crash
    # between the move and marker removal is recoverable by the uninstaller.
    Move-Item -LiteralPath $StageRoot -Destination $InstallRoot
    Remove-Item -LiteralPath (Join-Path $InstallRoot '.pbm-install-staging') -Force
    $InstalledExe = Join-Path $InstallRoot 'PeripheralBatteryManager.exe'
    $IconPath = $InstalledExe

    # Materialize the uninstaller beside the executable before creating any
    # shortcuts. This also makes a partial install easier to roll back safely.
    if ([string]::IsNullOrWhiteSpace($EmbeddedUninstallerScriptBase64) -or
        [string]::IsNullOrWhiteSpace($EmbeddedUninstallerBatchBase64)) {
        throw 'The install package is missing its embedded uninstall resources. Rebuild the installer package and try again.'
    }
    try {
        $uninstallerScriptBytes = [Convert]::FromBase64String($EmbeddedUninstallerScriptBase64)
        $uninstallerBatchBytes = [Convert]::FromBase64String($EmbeddedUninstallerBatchBase64)
    } catch {
        throw "The embedded uninstaller resources are damaged or incomplete. $($_.Exception.Message)"
    }
    if ($uninstallerScriptBytes.Length -lt 1000 -or $uninstallerBatchBytes.Length -lt 100) {
        throw 'The embedded uninstaller resources failed their size check.'
    }
    $UninstallerScriptPath = Join-Path $InstallRoot 'Uninstall_PBM.ps1'
    $UninstallerLauncherPath = Join-Path $InstallRoot 'Uninstall_PBM.bat'
    [IO.File]::WriteAllBytes($UninstallerScriptPath, $uninstallerScriptBytes)
    [IO.File]::WriteAllBytes($UninstallerLauncherPath, $uninstallerBatchBytes)
    if (-not (Test-Path -LiteralPath $UninstallerScriptPath -PathType Leaf) -or
        -not (Test-Path -LiteralPath $UninstallerLauncherPath -PathType Leaf)) {
        throw 'The uninstall files could not be installed beside the PBM executable.'
    }
    # The batch file is the only user-facing uninstaller. Keep the PowerShell
    # implementation as a hidden runtime dependency so the install folder stays
    # understandable without removing a file the launcher requires.
    $uninstallerAttributes = [IO.File]::GetAttributes($UninstallerScriptPath)
    [IO.File]::SetAttributes(
        $UninstallerScriptPath,
        ($uninstallerAttributes -bor [IO.FileAttributes]::Hidden)
    )

    # Create standard Start Menu entries and the default Desktop shortcut.
    Write-Step 'Creating Start Menu shortcut.'
    New-Item -ItemType Directory -Force -Path $StartMenuRoot | Out-Null
    $StartMenuShortcut = Join-Path $StartMenuRoot 'Peripheral Battery Manager.lnk'
    New-PbmShortcut $StartMenuShortcut $InstalledExe $InstallRoot ($IconPath + ',0')
    Set-PbmShortcutIdentity $StartMenuShortcut ('"' + $InstalledExe + '"') $IconPath
    New-PbmShortcut (Join-Path $StartMenuRoot 'Uninstall Peripheral Battery Manager.lnk') (Join-Path $InstallRoot 'Uninstall_PBM.bat') $InstallRoot ($IconPath + ',0')

    # Create a Desktop shortcut by default; no extra installation questions.
    New-PbmShortcut $DesktopShortcut $InstalledExe $InstallRoot ($IconPath + ',0')

    # Keep the existing opt-in startup choice, but point it at the new EXE.
    if ($StartupEnabled) {
        Ensure-PbmRegistryKey $RunKeyPath
        Set-ItemProperty -LiteralPath $RunKeyPath -Name $RunValueName -Value ('"' + $InstalledExe + '"')
    } elseif ($PreviousStartupExisted) {
        # An old registry entry can be stale even when settings say off; remove only PBM's own value.
        Remove-ItemProperty -LiteralPath $RunKeyPath -Name $RunValueName -ErrorAction SilentlyContinue
    }

    $installedEntryNames = @(Get-ChildItem -LiteralPath $InstallRoot -Force -ErrorAction Stop | ForEach-Object { $_.Name } | Sort-Object)
    $expectedInstalledEntryNames = @('PeripheralBatteryManager.exe', 'Uninstall_PBM.bat', 'Uninstall_PBM.ps1')
    [Array]::Sort($expectedInstalledEntryNames)
    if (($installedEntryNames -join '|') -ne ($expectedInstalledEntryNames -join '|')) {
        throw ('The PBM installation folder contains unexpected or missing files: ' + ($installedEntryNames -join ', '))
    }

    Ensure-PbmRegistryKey $UninstallKeyPath
    Set-ItemProperty -LiteralPath $UninstallKeyPath -Name 'DisplayName' -Value $AppName
    Set-ItemProperty -LiteralPath $UninstallKeyPath -Name 'DisplayVersion' -Value $AppVersion
    Set-ItemProperty -LiteralPath $UninstallKeyPath -Name 'Publisher' -Value 'Peripheral Battery Manager'
    Set-ItemProperty -LiteralPath $UninstallKeyPath -Name 'InstallLocation' -Value $InstallRoot
    Set-ItemProperty -LiteralPath $UninstallKeyPath -Name 'DisplayIcon' -Value ($IconPath + ',0')
    Set-ItemProperty -LiteralPath $UninstallKeyPath -Name 'InstallDate' -Value (Get-Date -Format 'yyyyMMdd')
    $UninstallCommand = '"' + (Join-Path $InstallRoot 'Uninstall_PBM.bat') + '"'
    Set-ItemProperty -LiteralPath $UninstallKeyPath -Name 'UninstallString' -Value $UninstallCommand
    New-ItemProperty -LiteralPath $UninstallKeyPath -Name 'NoModify' -Value 1 -PropertyType DWord -Force | Out-Null
    New-ItemProperty -LiteralPath $UninstallKeyPath -Name 'NoRepair' -Value 1 -PropertyType DWord -Force | Out-Null

    if ($OldMoved -and (Test-Path -LiteralPath $BackupRoot)) { Remove-Item -LiteralPath $BackupRoot -Recurse -Force -ErrorAction SilentlyContinue }
    if (-not [StringComparer]::OrdinalIgnoreCase.Equals($PreviousInstallRoot, $InstallRoot) -and
        (Test-Path -LiteralPath (Join-Path $PreviousInstallRoot 'PeripheralBatteryManager.exe')) -and
        (Test-Path -LiteralPath (Join-Path $PreviousInstallRoot 'Uninstall_PBM.ps1'))) {
        try {
            Remove-Item -LiteralPath $PreviousInstallRoot -Recurse -Force
            Write-Step "Removed the previous PBM program folder: $PreviousInstallRoot"
        } catch {
            Write-Step "WARNING: PBM was installed at the new location, but the previous program folder could not be removed: $PreviousInstallRoot"
        }
    }
    Write-Step "PBM $AppVersion installed successfully. Settings and battery history remain in %LOCALAPPDATA%\PeripheralBatteryManager."
    if ($StandaloneCopiesRunning.Count -gt 0) {
        Write-Step 'A separate standalone PBM copy is still running. Installation is complete; exit that copy, then launch the installed PBM from the Start Menu.'
    } else {
        try {
            Start-Process -FilePath $InstalledExe -WorkingDirectory $InstallRoot
        } catch {
            Write-Step "WARNING: PBM installed successfully, but automatic launch failed. Open it from the Start Menu. $($_.Exception.Message)"
        }
    }

} catch {
    Write-Step ('ERROR: ' + $_.Exception.Message)
    if ($_.InvocationInfo -and $_.InvocationInfo.PositionMessage) { Write-Step ($_.InvocationInfo.PositionMessage.Trim()) }
    if ($OldMoved) {
        if (Test-Path -LiteralPath $InstallRoot) {
            Remove-Item -LiteralPath $InstallRoot -Recurse -Force -ErrorAction SilentlyContinue
        }
        if (Test-Path -LiteralPath $BackupRoot) {
            Move-Item -LiteralPath $BackupRoot -Destination $InstallRoot -ErrorAction SilentlyContinue
            $restoredMarker = Join-Path $InstallRoot '.pbm-install-backup'
            if (Test-Path -LiteralPath $restoredMarker) {
                Remove-Item -LiteralPath $restoredMarker -Force -ErrorAction SilentlyContinue
            }
        }
    } elseif (-not $HadExistingInstall) {
        Remove-Item -LiteralPath $InstallRoot -Recurse -Force -ErrorAction SilentlyContinue
        # A failed move to a new location must not remove shortcuts belonging
        # to a previously registered PBM installation at the old location.
        if (-not $HadRegisteredInstall) {
            $newAppLink = Join-Path $StartMenuRoot 'Peripheral Battery Manager.lnk'
            $newUninstallLink = Join-Path $StartMenuRoot 'Uninstall Peripheral Battery Manager.lnk'
            Remove-PbmShortcutIfTargetMatches $newAppLink (Join-Path $InstallRoot 'PeripheralBatteryManager.exe')
            Remove-PbmShortcutIfTargetMatches $newUninstallLink (Join-Path $InstallRoot 'Uninstall_PBM.bat')
            if (Test-Path -LiteralPath $StartMenuRoot -PathType Container) {
                $remainingLinks = @(Get-ChildItem -LiteralPath $StartMenuRoot -Force -ErrorAction SilentlyContinue)
                if ($remainingLinks.Count -eq 0) { Remove-Item -LiteralPath $StartMenuRoot -Force -ErrorAction SilentlyContinue }
            }
            Remove-PbmShortcutIfTargetMatches $DesktopShortcut (Join-Path $InstallRoot 'PeripheralBatteryManager.exe')
        }
        if ($HadTargetDirectoryBeforeInstall -and -not (Test-Path -LiteralPath $InstallRoot)) {
            New-Item -ItemType Directory -Path $InstallRoot -Force | Out-Null
        }
    }
    if ($PreviousUninstallExisted) {
        Ensure-PbmRegistryKey $UninstallKeyPath
        foreach ($name in @('DisplayName','DisplayVersion','Publisher','InstallLocation','DisplayIcon','InstallDate','UninstallString','NoModify','NoRepair')) {
            $property = $PreviousUninstallProperties.PSObject.Properties[$name]
            if ($null -ne $property) {
                New-ItemProperty -LiteralPath $UninstallKeyPath -Name $name -Value $property.Value -Force | Out-Null
            }
        }
    } else {
        Remove-Item -LiteralPath $UninstallKeyPath -Recurse -Force -ErrorAction SilentlyContinue
    }
    if ($PreviousStartupExisted) {
        Ensure-PbmRegistryKey $RunKeyPath
        Set-ItemProperty -LiteralPath $RunKeyPath -Name $RunValueName -Value $PreviousStartupCommand -ErrorAction SilentlyContinue
    } elseif (Test-Path -LiteralPath $RunKeyPath) {
        Remove-ItemProperty -LiteralPath $RunKeyPath -Name $RunValueName -ErrorAction SilentlyContinue
    }
    if ($HadRegisteredInstall -and (Test-Path -LiteralPath (Join-Path $PreviousInstallRoot 'PeripheralBatteryManager.exe'))) {
        try {
            $oldExe = Join-Path $PreviousInstallRoot 'PeripheralBatteryManager.exe'
            $oldIcon = $oldExe + ',0'
            New-Item -ItemType Directory -Force -Path $StartMenuRoot | Out-Null
            New-PbmShortcut (Join-Path $StartMenuRoot 'Peripheral Battery Manager.lnk') $oldExe $PreviousInstallRoot $oldIcon
            New-PbmShortcut (Join-Path $StartMenuRoot 'Uninstall Peripheral Battery Manager.lnk') (Join-Path $PreviousInstallRoot 'Uninstall_PBM.bat') $PreviousInstallRoot $oldIcon
            New-PbmShortcut $DesktopShortcut $oldExe $PreviousInstallRoot $oldIcon
        } catch { Write-Step 'WARNING: Could not restore the previous PBM shortcuts automatically.' }
    }
    Write-Host "Installation did not complete. Review: $LogPath" -ForegroundColor Red
    exit 1
} finally {
    if (Test-Path -LiteralPath $StageRoot) { Remove-Item -LiteralPath $StageRoot -Recurse -Force -ErrorAction SilentlyContinue }
    if ($TranscriptStarted) { Stop-Transcript | Out-Null }
}
