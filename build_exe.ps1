# Build a standalone Windows .exe with PyInstaller (no console window)
# Run this from PowerShell:  .\build_exe.ps1
#
# Notes:
# - The build uses the app's .venv if present.
# - A custom icon can be attached with:  .\build_exe.ps1 -Icon "assets\app.ico"
# - The Vosk model is NOT bundled by default (it's ~50MB). The setup script downloads it next to the app.
#   If you want to bundle it, copy the model folder into the dist folder after build, or add --add-data.

param(
    [string]$Icon = ""
)

$ErrorActionPreference = "Stop"
$AppDir = Split-Path -Parent $MyInvocation.MyCommand.Path
Set-Location $AppDir

$VenvPython = Join-Path $AppDir ".venv\Scripts\python.exe"
if (Test-Path $VenvPython) {
    $PythonExe = $VenvPython
} else {
    $PythonExe = "python"
}

Write-Host "== Building Voice PC Assistant executable ==" -ForegroundColor Cyan
Write-Host "Using Python: $PythonExe"

# Ensure PyInstaller is installed
& $PythonExe -m pip install --upgrade pyinstaller

# Clean previous build artifacts
if (Test-Path (Join-Path $AppDir "build")) { Remove-Item -Recurse -Force (Join-Path $AppDir "build") }
if (Test-Path (Join-Path $AppDir "dist")) { Remove-Item -Recurse -Force (Join-Path $AppDir "dist") }
$spec = Join-Path $AppDir "VoicePCAssistant.spec"
if (Test-Path $spec) { Remove-Item -Force $spec }

$iconArgs = @()
if ($Icon -and (Test-Path $Icon)) {
    Write-Host "Using icon: $Icon" -ForegroundColor Yellow
    $iconArgs = @("--icon", $Icon)
} elseif ($Icon) {
    Write-Warning "Icon file not found: $Icon (building without custom icon)"
}

# Build
# --noconsole: no terminal window (tray app)
# --onefile: single exe
# --name: output name
# --add-data: include config.json as a default template (app also creates config next to exe)
# Note: On Windows, --add-data uses ';' as separator.
$args = @(
    "-m", "PyInstaller",
    "--noconsole",
    "--onefile",
    "--name", "VoicePCAssistant",
    "--clean",
    "--collect-all", "vosk",
    "--collect-all", "sounddevice",
    "--hidden-import", "sounddevice",
    "--hidden-import", "vosk",
    "--hidden-import", "keyboard",
    "--hidden-import", "comtypes",
    "--hidden-import", "pycaw",
    "--add-data", "config.json;."
) + $iconArgs + @("main.py")

Write-Host "`nRunning PyInstaller..." -ForegroundColor Yellow
# PyInstaller can write deprecation warnings to stderr; don't treat native stderr as terminating
$oldEap = $ErrorActionPreference
$ErrorActionPreference = "Continue"
& $PythonExe @args
$ErrorActionPreference = $oldEap

if ($LASTEXITCODE -ne 0) {
    throw "PyInstaller build failed with exit code $LASTEXITCODE"
}

# Copy default config next to the exe for easy editing
$distDir = Join-Path $AppDir "dist"
Copy-Item (Join-Path $AppDir "config.json") (Join-Path $distDir "config.json") -Force

# Copy models folder if it exists (optional but convenient for offline mode)
$modelsDir = Join-Path $AppDir "models"
if (Test-Path $modelsDir) {
    Write-Host "Copying models folder to dist..." -ForegroundColor Yellow
    Copy-Item $modelsDir (Join-Path $distDir "models") -Recurse -Force
}

Write-Host "`nBuild complete!" -ForegroundColor Green
Write-Host "Output: $(Join-Path $distDir 'VoicePCAssistant.exe')"
Write-Host ""
Write-Host "Notes:" -ForegroundColor Cyan
Write-Host "- Place VoicePCAssistant.exe and config.json in the same folder."
Write-Host "- For offline Vosk recognition, keep the 'models' folder next to the exe (or run setup.ps1)."
Write-Host "- To attach a custom icon, re-run: .\build_exe.ps1 -Icon 'assets\app.ico'"
Write-Host "- The app logs to app.log next to the exe when running."
