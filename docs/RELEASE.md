# Release Checklist (Voice PC Assistant)

## 1. Version bump locations
For a new `X.Y.Z` release, update:
- `installer.py` → `VERSION = "X.Y.Z"`
- `build_installer.ps1` → `$Version = "X.Y.Z"`
- `main.py` → `APP_VERSION = "X.Y.Z"` (and GUI title in `gui.py` if major/minor changed)
- `gui.py` → export pack `"app_version": "X.Y.Z"` (if changed)
- `README.md` → version/feature notes

## 2. Verification
From the repo root (PowerShell):
```powershell
python -m py_compile *.py tests/*.py tests/phrase_bank/*.py
.\.venv\Scripts\python.exe -m unittest discover -s tests -v
.\.venv\Scripts\python.exe -m tests.phrase_bank.run
```
All tests and the phrase bank must pass before building.

## 3. Build
```powershell
.\build_exe.ps1
.\build_installer.ps1 -Version "X.Y.Z"
```
Output: `setup\VoicePCAssistant-Setup-vX.Y.Z.exe`

## 4. Commit, tag, push
```powershell
git add -A
git commit -m "chore: release vX.Y.Z setup exe"
git tag vX.Y.Z
git push origin main --tags
```

## 5. GitHub Release
Create a Release for tag `vX.Y.Z` and attach `setup\VoicePCAssistant-Setup-vX.Y.Z.exe`.
Use `gh release create vX.Y.Z setup/VoicePCAssistant-Setup-vX.Y.Z.exe --generate-notes`.

## 6. Post-release smoke test
```powershell
Start-Process -Wait "$env:LOCALAPPDATA\VoicePCAssistant\VoicePCAssistant-Setup-vX.Y.Z.exe" -ArgumentList "--silent"
```
Verify:
- `%LOCALAPPDATA%\VoicePCAssistant\VoicePCAssistant.exe` exists,
- Desktop + Start Menu shortcuts exist,
- HKCU Run autostart entry present,
- first-run wizard / saved config loads without errors,
- `setup.log` shows `Setup vX.Y.Z completed successfully`.
