# Builds the standalone Windows setup EXE (installs app + model + shortcuts + autostart).
# Run: .\build_installer.ps1

param(
    [string]$Version = "3.0.0",
    [string]$Icon = "assets\app.ico"
)

$ErrorActionPreference = "Stop"
$AppDir = Split-Path -Parent $MyInvocation.MyCommand.Path
Set-Location $AppDir

$VenvPython = Join-Path $AppDir ".venv\Scripts\python.exe"
$PythonExe = if (Test-Path $VenvPython) { $VenvPython } else { "python" }
$SetupDir = Join-Path $AppDir "setup"

if (-not (Test-Path (Join-Path $AppDir "dist\VoicePCAssistant.exe"))) {
    throw "dist\VoicePCAssistant.exe missing. Run PyInstaller on main.py first (or see README)."
}

New-Item -ItemType Directory -Force -Path $SetupDir | Out-Null
if (Test-Path (Join-Path $AppDir "build_installer")) { Remove-Item -Recurse -Force (Join-Path $AppDir "build_installer") }
$spec = Join-Path $AppDir "VoicePCAssistantSetup.spec"
if (Test-Path $spec) { Remove-Item -Force $spec }

$iconArgs = @()
if ($Icon -and (Test-Path $Icon)) { $iconArgs = @("--icon", $Icon) }

Write-Host "== Building VoicePCAssistant Setup v$Version ==" -ForegroundColor Cyan

# PyInstaller prints deprecation warnings to stderr; don't treat native stderr as terminating
$oldEap = $ErrorActionPreference
$ErrorActionPreference = "Continue"
& $PythonExe -m PyInstaller `
    --noconsole --onefile --clean `
    --name "VoicePCAssistant-Setup-v$Version" `
    --distpath $SetupDir `
    --workpath (Join-Path $AppDir "build_installer") `
    --specpath $AppDir `
    --add-data "dist\VoicePCAssistant.exe;app" `
    --add-data "config.json;." `
    --add-data "config.py;." `
    --add-data "models;models" `
    @iconArgs `
    installer.py

$ErrorActionPreference = $oldEap
if ($LASTEXITCODE -ne 0) { throw "Installer build failed" }

Write-Host "Setup EXE: $(Join-Path $SetupDir "VoicePCAssistant-Setup-v$Version.exe")" -ForegroundColor Green
