# Voice PC Assistant (Windows Tray Voice Commands) — v3.0

A lightweight Windows desktop app that runs in the background (system tray), listens for voice commands, and executes PC actions like shutdown/restart/lock/sleep/volume mute — with offline grammar-boosted Vosk recognition and a guided Command Creating Workshop.

## Download & install (easiest)

Download `VoicePCAssistant-Setup-v3.0.0.exe` from the [Releases](../../releases) page and run it. It installs everything automatically:
- the app (`%LOCALAPPDATA%\VoicePCAssistant\VoicePCAssistant.exe`)
- the offline Vosk speech model
- Desktop and Start Menu shortcuts
- automatic background startup when you sign in (HKCU Run)
- starts minimized to the system tray immediately after install

No administrator rights or Python installation required. Re-running setup migrates/preserves your wake word, custom commands, and settings, with automatic backup and rollback on failure. Setup writes `setup.log` next to the app.

For unattended installs: `VoicePCAssistant-Setup-v3.0.0.exe --silent`

## What's new in v3.0

- **Rock-solid safety & reliability**: fixed countdown popup and non-blocking spoken confirmation, enforced `confirm` safety tier, abort-safe cancel paths, automatic microphone hot-unplug fallback/restore, complete installer rollback and `--uninstall` / `--keep-config` support.
- **Better offline voice understanding**: adaptive Vosk grammar confidence gate (scales by phrase length/mode), RMS noise gate, expanded phonetic wake-word variants, in-place grammar hot-reload (Workshop edits take effect on the next utterance without restarting the mic), and a phrase-bank verification runner (`python -m tests.phrase_bank.run`).
- **Workshop v2**: multi-take learning with confidence/similarity chips and accept/reject, phrase conflict detection and "Replay All" collision test, macro/variable authoring (`{date}`, `{time}`, `{user}`, `{desktop}`, `{documents}`, `{home}`, `%clipboard%`) with step-by-step dry-run preview, versioned command packs with import preview, and command priority reordering.
- **Quality-of-life**: first-run setup wizard, toast notifications for hidden-tray errors and executed commands, tray tooltip with live status + wake word, 3-second microphone calibration dialog ("Test Mic"), bulk enable/disable, copy log, and CI tests.

## What's new in v2.0

- **Vosk Grammar Mode (on by default)**: recognizer vocabulary is dynamically restricted to your wake word and configured phrases. Massive accuracy improvement on the small offline model — no extra downloads or CPU cost. Can be turned off in Settings for free-form dictation.
- **Confidence gate + multiple alternatives**: low-confidence grammar guesses (background chatter, noise) are rejected; Vosk's top alternatives are also checked by the matcher.
- **Partial-result wake word**: reacts to the wake word as you say it, without waiting for a full pause.
- **Configurable wake word aliases, command window, cooldown, grammar threshold** in Settings.
- **Command Creating Workshop** tab: record phrases with live transcript and clickable alternative interpretations, pick from a 17-action catalog, dry-run recognition test, execute-test, save, import/export command packs, and edit/delete commands.
- **New actions**: `open_app`, `open_url`, `run_cmd`, `hotkey`, `media`, `set_volume`, `delay`, `sequence`, `toggle_mute`, `logoff`, plus legacy `cmd:<command>` support.
- **Cancellable countdown**: no dead timer; cancel stays valid until the OS shutdown command actually runs. Ambiguous destructive matches ask for spoken `"yes"`/`"no"` confirmation.
- **Log filters + search** (`All / Heard / Commands / System / Errors`), live mic input level bar, atomic config saves with backup, config reload, and "Restrict vocabulary" / "Early wake word" toggles.

## Features

- **Background tray app**: closing the window hides it to the tray (does not quit). Use tray menu to Show/Quit.
- **Voice listening** in a dedicated background thread (GUI never blocks).
- **Wake word** (default: `it's me`) with two modes:
  - One-shot: `"it's me, shutdown my pc"`
  - Two-step: say `"it's me"` → hear a chime / see status `Listening for command...` → say the command within the configurable window (5s default)
- **Wake word can be disabled** for continuous command listening.
- **Safety for destructive actions** (`shutdown`, `restart`, `log off`): 10-second abortable countdown popup + Cancel button. You can also say `"cancel shutdown"` / `"abort shutdown"`.
- **Cooldown** (3 seconds default) after command execution to avoid repeated triggers from echo.
- **Mic mute/pause toggle** in GUI and tray menu, plus optional global hotkey (`Ctrl+Shift+M` by default).
- **Command manager**: search, enable/disable, test, edit, delete phrase → action mappings (saved to `config.json` atomically).
- **Settings**: mic selection, engine selection (Vosk offline / Google online), grammar options, wake word + aliases, timing, startup/tray options.
- **Robustness**: handles mic errors/reconnects with auto-retry, logs to rotating `app.log`, and uses a single-instance lock.
- **2K/high-DPI friendly**: CustomTkinter scaling enabled.

## Project structure

```
voice-pc-assistant/
  main.py             # App entry point, single-instance lock, wiring
  gui.py              # CustomTkinter GUI (Dashboard, Workshop, Commands, Settings)
  listener.py         # Background mic listener, grammar modes, wake word/command parsing
  commands.py         # Action catalog, execution, confidence matching, countdown/cancel
  grammar.py          # Dynamic Vosk grammar generation
  config.py           # v1->v2 config migration, validation, atomic save
  tray.py             # pystray system tray icon/menu
  config.json         # User config (v2 schema)
  requirements.txt    # Python dependencies
  setup.ps1           # Creates .venv, installs deps, downloads Vosk model, runs app
  build_exe.ps1       # Builds the PyInstaller app .exe (--noconsole --onefile)
  installer.py        # Setup installer GUI (installs app + model + shortcuts + autostart)
  build_installer.ps1 # Builds the standalone setup EXE for GitHub Releases
  tests/test_v2.py    # Unit tests for config, grammar, wake word, matcher
  app.log             # Runtime log (created at runtime)
  models/             # Vosk model folder (downloaded by setup.ps1)
```

## Developer quick start

```powershell
# If script execution is blocked, run this once in the same PowerShell session:
# Set-ExecutionPolicy -Scope Process -ExecutionPolicy Bypass

.\setup.ps1
```

Manual run:

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
.\.venv\Scripts\python.exe -m unittest discover -s tests -v
python main.py
```

For offline recognition, download and extract the Vosk model so this path exists:
`models/vosk-model-small-en-us-0.15/` — https://alphacephei.com/vosk/models/vosk-model-small-en-us-0.15.zip

## Build the setup EXE

```powershell
.\build_exe.ps1 -Icon "assets\app.ico"
.\build_installer.ps1 -Version "3.0.0" -Icon "assets\app.ico"
```

Output: `setup\VoicePCAssistant-Setup-v3.0.0.exe`

## Default voice commands

- `shutdown my pc` / `shut down computer` → shutdown (10s abortable countdown)
- `restart my pc` / `restart computer` → restart (10s abortable countdown)
- `log off my pc` / `sign out` → log off (10s abortable countdown)
- `abort shutdown` / `cancel shutdown` → cancels pending/system shutdown
- `sleep my pc` → sleep
- `lock my pc` → lock workstation
- `mute volume` / `unmute volume` → master mute via `pycaw`

Create custom phrases and actions in the **Workshop** tab (record by voice or type), or import/export a command pack as JSON.

## Configuration (`config.json`)

- `version`: 2 (v1 configs are auto-migrated on load/install)
- `wake_word`, `wake_word_aliases`, `wake_word_enabled`
- `grammar_enabled`, `grammar_min_conf`, `partial_wake_word`, `max_alternatives`
- `awake_window_seconds`, `cooldown_seconds`
- `engine`: `"vosk"` (offline) or `"google"` (online)
- `microphone_device`: selected input device (`null` = default)
- `start_minimized`, `run_on_startup`, `hotkey`
- `vosk_model_path`, `commands`

## Safety

Destructive actions (shutdown/restart/logoff) use an in-app 10-second countdown with a Cancel button and support the `cancel shutdown` voice command. Ambiguous destructive matches additionally require spoken confirmation (`yes`/`no`).
