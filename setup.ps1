# Voice PC Assistant - Windows setup script
# Creates a virtual environment, installs dependencies, downloads the Vosk model, and launches the app.

$ErrorActionPreference = "Stop"

$AppDir = Split-Path -Parent $MyInvocation.MyCommand.Path
Set-Location $AppDir

Write-Host "== Voice PC Assistant setup ==" -ForegroundColor Cyan
Write-Host "App directory: $AppDir"

# 1) Create venv if missing
$VenvDir = Join-Path $AppDir ".venv"
$PythonExe = Join-Path $VenvDir "Scripts\python.exe"

if (-not (Test-Path $PythonExe)) {
    Write-Host "`nCreating virtual environment..." -ForegroundColor Yellow
    # Prefer the py launcher if available, else python
    $pyLauncher = Get-Command py -ErrorAction SilentlyContinue
    if ($pyLauncher) {
        & py -3.11 -m venv $VenvDir
        if ($LASTEXITCODE -ne 0) {
            Write-Host "py -3.11 failed, trying default python..." -ForegroundColor DarkYellow
            & python -m venv $VenvDir
        }
    } else {
        & python -m venv $VenvDir
    }
} else {
    Write-Host "`nVirtual environment already exists." -ForegroundColor Green
}

if (-not (Test-Path $PythonExe)) {
    throw "Python venv was not created. Make sure Python 3.11+ is installed and on PATH."
}

# 2) Upgrade pip and install dependencies
Write-Host "`nInstalling dependencies..." -ForegroundColor Yellow
& $PythonExe -m pip install --upgrade pip
& $PythonExe -m pip install -r (Join-Path $AppDir "requirements.txt")

# 3) Download Vosk small English model if missing
$ModelsDir = Join-Path $AppDir "models"
$ModelName = "vosk-model-small-en-us-0.15"
$ModelDir = Join-Path $ModelsDir $ModelName
$ModelZip = Join-Path $ModelsDir ($ModelName + ".zip")
$ModelUrl = "https://alphacephei.com/vosk/models/$ModelName.zip"

if (-not (Test-Path $ModelDir)) {
    Write-Host "`nDownloading Vosk model ($ModelName)..." -ForegroundColor Yellow
    New-Item -ItemType Directory -Force -Path $ModelsDir | Out-Null

    try {
        # Use Invoke-WebRequest (works in Windows PowerShell 5+)
        Invoke-WebRequest -Uri $ModelUrl -OutFile $ModelZip -UseBasicParsing
        Write-Host "Extracting model..." -ForegroundColor Yellow
        Expand-Archive -Path $ModelZip -DestinationPath $ModelsDir -Force
        Remove-Item $ModelZip -Force -ErrorAction SilentlyContinue
        Write-Host "Vosk model installed to $ModelDir" -ForegroundColor Green
    } catch {
        Write-Warning "Could not download the Vosk model automatically: $($_.Exception.Message)"
        Write-Warning "You can download it manually from: $ModelUrl"
        Write-Warning "Extract it so the folder exists at: $ModelDir"
        Write-Warning "Or switch the recognition engine to 'google' in Settings."
    }
} else {
    Write-Host "`nVosk model already present: $ModelDir" -ForegroundColor Green
}

# 4) Launch the app
Write-Host "`nLaunching Voice PC Assistant..." -ForegroundColor Cyan
$MainPy = Join-Path $AppDir "main.py"

# Use pythonw.exe for no console window (tray app). Fall back to python.exe.
$PythonwExe = Join-Path $VenvDir "Scripts\pythonw.exe"
if (Test-Path $PythonwExe) {
    Start-Process -FilePath $PythonwExe -ArgumentList "`"$MainPy`"" -WorkingDirectory $AppDir
    Write-Host "App launched (no console window). Check the system tray." -ForegroundColor Green
} else {
    & $PythonExe $MainPy
}
