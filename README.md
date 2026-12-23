# Voice PC Assistant (Windows Tray Voice Commands) — v1.0.0

A lightweight Windows desktop app that runs in the background (system tray), listens for voice commands, and executes PC actions like shutdown/restart/lock/sleep/volume mute.

## Download & install (easiest)

Download `VoicePCAssistant-Setup-v1.0.0.exe` from the [Releases](../../releases) page and run it. It installs everything automatically:
- the app (`%LOCALAPPDATA%\VoicePCAssistant\VoicePCAssistant.exe`)
- the offline Vosk speech model
- Desktop and Start Menu shortcuts
- automatic background startup when you sign in (HKCU Run)
- starts minimized to the system tray immediately after install

No administrator rights or Python installation required on the target PC. Re-running the setup preserves your wake word, custom commands, and settings.

For unattended installs: `VoicePCAssistant-Setup-v1.0.0.exe --silent`

## Features

- **Background tray app**: closing the window hides it to the tray (does not quit). Use tray menu to Show/Quit.
- **Voice listening** in a dedicated background thread (GUI never blocks).
- **Wake word** (default: `it's me`) with two modes:
  - One-shot: `"it's me, shutdown my pc"`
  - Two-step: say `"it's me"` → hear a chime / see status `Listening for command...` → say the command within 5 seconds
- **Wake word can be disabled** for continuous command listening.
- **Safety for destructive actions** (`shutdown`, `restart`, `log off`): 10-second abortable countdown popup + Cancel button. You can also say `"cancel shutdown"` / `"abort shutdown"`.
- **Cooldown** (3 seconds) after command execution to avoid repeated triggers from echo.
- **Mic mute/pause toggle** in GUI and tray menu, plus optional global hotkey (`Ctrl+Shift+M` by default).
- **Command manager**: add/edit/delete phrase → action mappings (saved to `config.json`).
- **Settings**: mic selection, engine selection (Vosk offline / Google online), wake word, startup/tray options.
- **Robustness**: handles mic errors/reconnects with auto-retry, logs to `app.log` (rotating), and uses a single-instance lock.
- **2K/high-DPI friendly**: CustomTkinter scaling enabled.

## Project structure

```
voice-pc-assistant/
  main.py           # App entry point, single-instance lock, wiring
  gui.py            # CustomTkinter GUI, settings, logs, command manager
  listener.py       # Background mic listener + wake-word/command parsing
  commands.py       # Action execution + countdown/cancel logic
  tray.py           # pystray system tray icon/menu
  config.json       # User config (wake word, commands, settings)
  requirements.txt  # Python dependencies
  setup.ps1         # Creates .venv, installs deps, downloads Vosk model, runs app
  build_exe.ps1     # Builds a PyInstaller .exe (--noconsole --onefile)
  installer.py      # Setup installer GUI (installs app + model + shortcuts + autostart)
  build_installer.ps1 # Builds the standalone setup EXE for GitHub Releases
  app.log           # Runtime log (created at runtime)
  models/           # Vosk model folder (downloaded by setup.ps1)
```

## Requirements

- Windows 10/11
- Python 3.11+ (recommended)
- A working microphone

## Quick start (recommended)

Open PowerShell in the project folder and run:

```powershell
# If script execution is blocked, run this once in the same PowerShell session:
# Set-ExecutionPolicy -Scope Process -ExecutionPolicy Bypass

.\setup.ps1
```

What `setup.ps1` does:
1. Creates `.venv` (uses `py -3.11` if available)
2. Installs dependencies from `requirements.txt`
3. Downloads the small Vosk English model to `models/vosk-model-small-en-us-0.15` (if missing)
4. Launches the app (`pythonw.exe main.py`)

## Manual run

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
python main.py
```

For offline recognition, also download and extract the Vosk model so this path exists:

```
models/vosk-model-small-en-us-0.15/
```

Model download: https://alphacephei.com/vosk/models/vosk-model-small-en-us-0.15.zip

## Default voice commands

- `shutdown my pc` / `shut down computer` → shutdown (10s abortable countdown)
- `restart my pc` / `restart computer` → restart (10s abortable countdown)
- `abort shutdown` / `cancel shutdown` → cancels pending/system shutdown
- `sleep my pc` → sleep
- `lock my pc` → lock workstation
- `mute volume` / `unmute volume` → toggles master mute via `pycaw`

You can add custom commands in the **Commands** tab. 
- Built-in actions: `shutdown`, `restart`, `abort_shutdown`, `sleep`, `lock`, `mute_volume`, `unmute_volume`, `toggle_mute`
- Custom shell action: use `cmd:<your command>` (runs via Windows shell)

## Build a standalone .exe

```powershell
.\.venv\Scripts\Activate.ps1
.\build_exe.ps1
```

Attach a custom icon:

```powershell
.\build_exe.ps1 -Icon "assets\app.ico"
```

Notes:
- The build uses PyInstaller with `--noconsole --onefile`.
- `config.json` is copied next to the exe. Keep it alongside the exe to edit settings easily.
- For offline Vosk mode, keep the `models/` folder next to the exe (the build script copies it if present).
- Runtime logs are written to `app.log` next to the app.

## Configuration

`config.json` is created/used in the app folder. Key settings:

- `wake_word`: phrase to activate (default `"it's me"`)
- `wake_word_enabled`: `true`/`false` (false = continuous listening)
- `engine`: `"vosk"` (offline) or `"google"` (online)
- `microphone_device`: selected input device (`null` = default)
- `start_minimized`: start hidden in tray
- `run_on_startup`: adds/removes HKCU Run registry entry
- `hotkey`: global mute/pause hotkey (default `ctrl+shift+m`)
- `commands`: phrase-to-action mappings

## Notes / Troubleshooting

- **No microphone / device errors**: the listener logs the error and retries automatically. Check `app.log`.
- **Vosk model missing**: run `setup.ps1` or switch engine to `google` in Settings.
- **Google engine**: requires internet and uses `SpeechRecognition`'s Google Web Speech API.
- **Global hotkey**: uses the `keyboard` package; on some systems global hooks may require elevated permissions. The app still works without it.
- **Sleep command**: uses `rundll32.exe powrprof.dll,SetSuspendState 0,1,0`. On systems with hibernation enabled, behavior may depend on power settings.
- **Single instance**: a named Windows mutex prevents duplicate listeners.

## Safety

Destructive actions (shutdown/restart/logoff) use an in-app 10-second countdown with a Cancel button and also support the `cancel shutdown` voice command. This is designed to prevent accidental triggers.
