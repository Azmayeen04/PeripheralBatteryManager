# Build PBM on Windows 10/11 into one self-contained installer ZIP.
# Persistent build tools live in LocalAppData; only .pbm-build and release are project-local.
$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'

$ProjectRoot = Split-Path -Parent $PSScriptRoot
$BuildRoot = Join-Path $ProjectRoot '.pbm-build'
$DistRoot = Join-Path $BuildRoot 'dist'
$WorkRoot = Join-Path $BuildRoot 'pyinstaller-work'
$ReleaseRootParent = Join-Path $ProjectRoot 'release'
$VersionSource = Get-Content -LiteralPath (Join-Path $ProjectRoot 'peripheral_battery_manager\__init__.py') -Raw
if ($VersionSource -notmatch '__version__\s*=\s*"(?<version>[^"]+)"') {
    throw 'Could not read the version from peripheral_battery_manager.__init__.'
}
$AppVersion = $Matches['version']
$ReleaseName = "PeripheralBatteryManager_v$AppVersion"
$ReleaseRoot = Join-Path $ReleaseRootParent $ReleaseName
$AppExeName = 'PeripheralBatteryManager.exe'

# Check every source file needed by the executable build and release staging
# before preparing Python or starting the comparatively expensive PyInstaller run.
$RequiredBuildFiles = @(
    'main.py',
    'assets\pbm.ico',
    'build\requirements-windows.txt',
    'build\make_version_info.py',
    'build\create_release_zip.py',
    'build\write_build_manifest.py',
    'installer\Install_PBM_Standalone.ps1',
    'installer\Uninstall_PBM_Standalone.ps1',
    'installer\Install_PBM_Standalone.bat',
    'installer\templates\Uninstall_PBM.bat'
)
$MissingBuildFiles = @($RequiredBuildFiles | Where-Object {
    -not (Test-Path -LiteralPath (Join-Path $ProjectRoot $_) -PathType Leaf)
})
if ($MissingBuildFiles.Count -gt 0) {
    throw ("Source kit is incomplete. Missing required build/release file(s): " + ($MissingBuildFiles -join ', '))
}

if ($env:OS -ne 'Windows_NT') {
    throw 'Run this builder on Windows. PyInstaller does not cross-compile Windows executables from Linux.'
}

function Resolve-BasePython {
    $py = Get-Command 'py.exe' -ErrorAction SilentlyContinue
    if ($py) {
        foreach ($minor in @('3.14', '3.13')) {
            $candidate = (& $py.Source ("-" + $minor) -c "import sys; print(sys.executable)" 2>$null | Out-String).Trim()
            if ($LASTEXITCODE -eq 0 -and $candidate -and (Test-Path -LiteralPath $candidate)) {
                $check = (& $candidate -c "import tkinter; print('Tk OK')" 2>$null | Out-String).Trim()
                if ($LASTEXITCODE -eq 0 -and $check -eq 'Tk OK') { return $candidate }
            }
        }
    }
    $python = Get-Command 'python.exe' -ErrorAction SilentlyContinue
    if ($python) {
        $candidate = $python.Source
        $version = (& $candidate -c "import sys; print(f'{sys.version_info.major}.{sys.version_info.minor}')" 2>$null | Out-String).Trim()
        $check = (& $candidate -c "import tkinter; print('Tk OK')" 2>$null | Out-String).Trim()
        if ($LASTEXITCODE -eq 0 -and $check -eq 'Tk OK' -and $version -in @('3.13', '3.14')) {
            return $candidate
        }
    }
    throw 'Python 3.13 or 3.14 with Tk support was not found. Install 64-bit CPython with Tcl/Tk, then rerun this script.'
}

$BasePython = Resolve-BasePython
Write-Host "Using build interpreter: $BasePython"
$PythonMinor = (& $BasePython -c "import sys; print(f'{sys.version_info.major}.{sys.version_info.minor}')" 2>$null | Out-String).Trim()
if ($LASTEXITCODE -ne 0 -or $PythonMinor -notin @('3.13', '3.14')) { throw 'Could not determine a supported Python version for the build cache.' }
$BuildEnv = Join-Path $env:LOCALAPPDATA ("PeripheralBatteryManagerBuild\Python$PythonMinor")
$BuildPython = Join-Path $BuildEnv 'Scripts\python.exe'

if (-not (Test-Path -LiteralPath $BuildPython)) {
    Write-Host 'Creating isolated PBM build environment...'
    & $BasePython -m venv $BuildEnv
    if ($LASTEXITCODE -ne 0) { throw 'Could not create the isolated build environment.' }
}
if (-not (Test-Path -LiteralPath $BuildPython)) { throw 'Build environment is incomplete.' }

$RequirementsFile = Join-Path $PSScriptRoot 'requirements-windows.txt'
$RequirementsHash = (Get-FileHash -LiteralPath $RequirementsFile -Algorithm SHA256).Hash
$RequirementsMarker = Join-Path $BuildEnv '.pbm-requirements.sha256'
$InstalledRequirementsHash = if (Test-Path -LiteralPath $RequirementsMarker) { (Get-Content -LiteralPath $RequirementsMarker -Raw).Trim() } else { '' }
if ($InstalledRequirementsHash -ne $RequirementsHash) {
    Write-Host 'Preparing build dependencies (first build or requirements changed)...'
    & $BuildPython -m pip install --disable-pip-version-check --prefer-binary -r $RequirementsFile
    if ($LASTEXITCODE -ne 0) { throw 'Could not install the build/runtime dependencies.' }
    & $BuildPython -m pip check
    if ($LASTEXITCODE -ne 0) { throw 'The build environment contains incompatible Python packages.' }
    Set-Content -LiteralPath $RequirementsMarker -Value $RequirementsHash -NoNewline
} else {
    Write-Host 'Build dependencies are already prepared; skipping pip installation.'
}

# SMTC is required for the agreed audio/video-as-active Usage behavior. Verify both
# exact PyWinRT packages and imports so an incomplete runtime cannot ship silently.
& $BuildPython -m pip check
if ($LASTEXITCODE -ne 0) { throw 'The build environment contains incompatible Python packages.' }
Write-Host 'Verifying the pinned Windows media playback dependencies...'
& $BuildPython -c "from importlib.metadata import version; assert version('winrt-runtime') == '4.2.1'; assert version('winrt-Windows.Media.Control') == '4!10.0.28000.2957'; from winrt.windows.media.control import GlobalSystemMediaTransportControlsSessionManager, GlobalSystemMediaTransportControlsSessionPlaybackStatus; print('Pinned Windows SMTC dependency OK')"
if ($LASTEXITCODE -ne 0) {
    throw 'Windows SMTC dependency is unavailable. Repair the PBM build environment and retry; media playback tracking would otherwise be disabled.'
}

New-Item -ItemType Directory -Force -Path $BuildRoot | Out-Null
$VersionInfo = Join-Path $BuildRoot 'windows_version_info.txt'
& $BuildPython (Join-Path $PSScriptRoot 'make_version_info.py') --output $VersionInfo
if ($LASTEXITCODE -ne 0) { throw 'Could not generate executable version metadata.' }

if (Test-Path $DistRoot) { Remove-Item -LiteralPath $DistRoot -Recurse -Force }
New-Item -ItemType Directory -Force -Path $DistRoot, $WorkRoot | Out-Null

$BuildArgs = @(
    '-m', 'PyInstaller',
    '--noconfirm', '--onefile', '--windowed',
    '--specpath', $BuildRoot,
    '--name', 'PeripheralBatteryManager',
    '--icon', (Join-Path $ProjectRoot 'assets\pbm.ico'),
    '--version-file', $VersionInfo,
    '--hidden-import', 'hid',
    '--hidden-import', 'pystray._win32',
    '--hidden-import', 'PIL.Image',
    '--hidden-import', 'PIL.ImageDraw',
    '--hidden-import', 'PIL.ImageTk',
    '--hidden-import', 'winrt.windows.media.control',
    '--collect-submodules', 'winrt',
    '--add-data', ((Join-Path $ProjectRoot 'assets') + ';assets'),
    '--distpath', $DistRoot,
    '--workpath', $WorkRoot,
    (Join-Path $ProjectRoot 'main.py')
)
Write-Host 'Building the self-contained Windows application...'
& $BuildPython @BuildArgs
if ($LASTEXITCODE -ne 0) { throw 'PyInstaller failed. Review the build output above.' }

$BuiltExe = Join-Path $DistRoot $AppExeName
if (-not (Test-Path -LiteralPath $BuiltExe)) { throw "Expected executable was not created: $BuiltExe" }

# Verify the version resource embedded in the actual PE file, not only the
# generated version-info source or the surrounding ZIP/manifest filenames.
$EmbeddedVersion = [System.Diagnostics.FileVersionInfo]::GetVersionInfo($BuiltExe)
if ($EmbeddedVersion.FileVersion -ne $AppVersion -or $EmbeddedVersion.ProductVersion -ne $AppVersion) {
    throw "The executable version resource does not match PBM $AppVersion. FileVersion=$($EmbeddedVersion.FileVersion); ProductVersion=$($EmbeddedVersion.ProductVersion)."
}
Write-Host "Verified embedded executable FileVersion and ProductVersion: $AppVersion"

# Run a no-hardware smoke check against the frozen executable. The version
# itself is verified from the embedded Windows file metadata above.
Write-Host 'Running the frozen executable no-hardware smoke check...'
$SmokeData = Join-Path $BuildRoot 'frozen-smoke-data'
if (Test-Path -LiteralPath $SmokeData) { Remove-Item -LiteralPath $SmokeData -Recurse -Force }
$SmokeArgs = '--check --data-dir "' + $SmokeData + '"'
$SmokeProcess = Start-Process -FilePath $BuiltExe -ArgumentList $SmokeArgs -PassThru -Wait -WindowStyle Hidden
if ($SmokeProcess.ExitCode -ne 0) {
    throw "Frozen executable smoke check failed with exit code $($SmokeProcess.ExitCode)."
}
if (Test-Path -LiteralPath $SmokeData) { Remove-Item -LiteralPath $SmokeData -Recurse -Force }

if (Test-Path $ReleaseRoot) { Remove-Item -LiteralPath $ReleaseRoot -Recurse -Force }
New-Item -ItemType Directory -Force -Path $ReleaseRootParent | Out-Null
New-Item -ItemType Directory -Force -Path $ReleaseRoot, (Join-Path $ReleaseRoot 'installer') | Out-Null
Copy-Item -LiteralPath $BuiltExe -Destination (Join-Path $ReleaseRoot $AppExeName) -Force
$RuntimeInstaller = Get-Content -LiteralPath (Join-Path $ProjectRoot 'installer\Install_PBM_Standalone.ps1') -Raw
$UninstallerBytes = [IO.File]::ReadAllBytes((Join-Path $ProjectRoot 'installer\Uninstall_PBM_Standalone.ps1'))
$UninstallerBatchBytes = [IO.File]::ReadAllBytes((Join-Path $ProjectRoot 'installer\templates\Uninstall_PBM.bat'))
$UninstallerScriptBase64 = [Convert]::ToBase64String($UninstallerBytes)
$UninstallerBatchBase64 = [Convert]::ToBase64String($UninstallerBatchBytes)
# Store Base64 as short here-string lines. Windows PowerShell 5.1 can truncate or
# mishandle very long single-line string tokens; the prior 35 KB assignment
# silently left the installer with unusable embedded resources on some builds.
$scriptPayloadLines = [regex]::Matches($UninstallerScriptBase64, '.{1,76}') |
    ForEach-Object { $_.Value }
$batchPayloadLines = [regex]::Matches($UninstallerBatchBase64, '.{1,76}') |
    ForEach-Object { $_.Value }
$RuntimeInstaller = $RuntimeInstaller.Replace('__PBM_UNINSTALLER_SCRIPT_BASE64__', ($scriptPayloadLines -join "`r`n"))
$RuntimeInstaller = $RuntimeInstaller.Replace('__PBM_UNINSTALLER_BATCH_BASE64__', ($batchPayloadLines -join "`r`n"))
if ($RuntimeInstaller.Contains('__PBM_UNINSTALLER_')) {
    throw 'Could not embed all uninstaller resources into the runtime installer.'
}
# Validate the exact staged script before it is archived, including Base64
# round-trip equality against the canonical uninstaller source files.
$scriptPayloadMatch = [regex]::Match($RuntimeInstaller, '(?s)\$EmbeddedUninstallerScriptBase64\s*=\s*@''(?<payload>.*?)''@')
if (-not $scriptPayloadMatch.Success) {
    throw 'The generated installer is missing the embedded PowerShell uninstaller payload.'
}
$stagedScriptPayload = $scriptPayloadMatch.Groups['payload'].Value -replace '\s', ''
if ($stagedScriptPayload -cne $UninstallerScriptBase64) {
    throw 'The embedded PowerShell uninstaller payload does not match the source file.'
}
$batchPayloadMatch = [regex]::Match($RuntimeInstaller, '(?s)\$EmbeddedUninstallerBatchBase64\s*=\s*@''(?<payload>.*?)''@')
if (-not $batchPayloadMatch.Success) {
    throw 'The generated installer is missing the embedded batch uninstaller payload.'
}
$stagedBatchPayload = $batchPayloadMatch.Groups['payload'].Value -replace '\s', ''
if ($stagedBatchPayload -cne $UninstallerBatchBase64) {
    throw 'The embedded batch uninstaller payload does not match the source file.'
}
$utf8NoBom = New-Object System.Text.UTF8Encoding($false)
$RuntimeInstallerPath = Join-Path $ReleaseRoot 'installer\Install_PBM.ps1'
[IO.File]::WriteAllText($RuntimeInstallerPath, $RuntimeInstaller, $utf8NoBom)
$WrittenRuntimeInstaller = [IO.File]::ReadAllText($RuntimeInstallerPath)
if ($WrittenRuntimeInstaller -cne $RuntimeInstaller) {
    throw 'The staged runtime installer changed while it was being written.'
}
Copy-Item -LiteralPath (Join-Path $ProjectRoot 'installer\Install_PBM_Standalone.bat') -Destination (Join-Path $ReleaseRoot 'Install_PBM.bat')

New-Item -ItemType Directory -Force -Path $ReleaseRootParent | Out-Null
$ReleaseZip = Join-Path $ReleaseRootParent "$ReleaseName.zip"
& $BuildPython (Join-Path $PSScriptRoot 'create_release_zip.py') --folder $ReleaseRoot --output $ReleaseZip
if ($LASTEXITCODE -ne 0) { throw 'Could not create or validate the installer release ZIP.' }

# Assert the end-user ZIP is intentionally minimal. The uninstaller is embedded
# in Install_PBM.ps1 and is written into the selected program folder at install.
Add-Type -AssemblyName System.IO.Compression.FileSystem
$releaseArchive = [IO.Compression.ZipFile]::OpenRead($ReleaseZip)
try {
    $actualEntries = @($releaseArchive.Entries | ForEach-Object { $_.FullName } | Sort-Object)
    $expectedEntries = @('Install_PBM.bat', 'PeripheralBatteryManager.exe', 'installer/Install_PBM.ps1')
    [Array]::Sort($expectedEntries)
    if (($actualEntries -join '|') -ne ($expectedEntries -join '|')) {
        throw ('Runtime installer ZIP has unexpected contents. Found: ' + ($actualEntries -join ', '))
    }
    $installerEntry = $releaseArchive.GetEntry('installer/Install_PBM.ps1')
    if ($null -eq $installerEntry) { throw 'Runtime installer ZIP is missing installer/Install_PBM.ps1.' }
    $entryStream = $installerEntry.Open()
    $reader = New-Object System.IO.StreamReader($entryStream, [Text.Encoding]::UTF8)
    try { $archivedInstallerScript = $reader.ReadToEnd() }
    finally { $reader.Dispose(); $entryStream.Dispose() }
    if ($archivedInstallerScript -cne $RuntimeInstaller -or
        $archivedInstallerScript.Contains('__PBM_UNINSTALLER_')) {
        throw 'Runtime installer ZIP does not contain the fully embedded installer script.'
    }
    $archivedScriptMatch = [regex]::Match($archivedInstallerScript, '(?s)\$EmbeddedUninstallerScriptBase64\s*=\s*@''(?<payload>.*?)''@')
    $archivedBatchMatch = [regex]::Match($archivedInstallerScript, '(?s)\$EmbeddedUninstallerBatchBase64\s*=\s*@''(?<payload>.*?)''@')
    if (-not $archivedScriptMatch.Success -or -not $archivedBatchMatch.Success) {
        throw 'Runtime installer ZIP failed embedded uninstaller payload verification.'
    }
    if (($archivedScriptMatch.Groups['payload'].Value -replace '\s', '') -cne $UninstallerScriptBase64 -or
        ($archivedBatchMatch.Groups['payload'].Value -replace '\s', '') -cne $UninstallerBatchBase64) {
        throw 'Runtime installer ZIP contains incomplete or altered uninstaller resources.'
    }
} finally {
    $releaseArchive.Dispose()
}

# Record exact build-environment versions beside (not inside) the end-user ZIP.
# The manifest intentionally excludes host names, user names and absolute paths.
$BuildManifestPath = Join-Path $ReleaseRootParent "$ReleaseName-build-manifest.json"
& $BuildPython (Join-Path $PSScriptRoot 'write_build_manifest.py') `
    --app-version $AppVersion `
    --requirements $RequirementsFile `
    --output $BuildManifestPath
if ($LASTEXITCODE -ne 0 -or -not (Test-Path -LiteralPath $BuildManifestPath -PathType Leaf)) {
    throw 'Could not create the build dependency manifest.'
}

Write-Host 'Verified the runtime installer ZIP contains exactly 3 installation files.'
Write-Host ''
Write-Host "PBM $AppVersion Windows installer build completed."
Write-Host "Installer package: $ReleaseZip"
Write-Host "Build manifest: $BuildManifestPath"
Write-Host 'The installation ZIP contains only the executable, install launcher and installer script; uninstaller files are embedded and written into the selected application folder.'
Write-Host "Ready-to-install folder: $ReleaseRoot"
if (Test-Path -LiteralPath $DistRoot) { Remove-Item -LiteralPath $DistRoot -Recurse -Force }
Write-Host "Incremental build cache: $WorkRoot"
Write-Host "Shared build environment: $BuildEnv"
