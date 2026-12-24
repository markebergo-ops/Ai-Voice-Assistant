"""Config loading, migration, validation and atomic persistence for v2.0."""

import copy
import json
import logging
import os
import sys
from datetime import datetime, timezone

logger = logging.getLogger("voice_pc")

CONFIG_FILENAME = "config.json"

DEFAULT_COMMANDS = [
    {"label": "Shutdown PC", "action": "shutdown", "phrases": ["shutdown my pc", "shut down computer", "shutdown computer", "shut down my pc"], "enabled": True, "safety": "destructive"},
    {"label": "Restart PC", "action": "restart", "phrases": ["restart my pc", "restart computer", "reboot my pc", "reboot computer"], "enabled": True, "safety": "destructive"},
    {"label": "Log Off", "action": "logoff", "phrases": ["log off my pc", "log off computer", "sign out"], "enabled": True, "safety": "destructive"},
    {"label": "Abort Shutdown", "action": "abort_shutdown", "phrases": ["abort shutdown", "cancel shutdown", "stop shutdown"], "enabled": True, "safety": "none"},
    {"label": "Sleep PC", "action": "sleep", "phrases": ["sleep my pc", "sleep computer", "put pc to sleep"], "enabled": True, "safety": "none"},
    {"label": "Lock PC", "action": "lock", "phrases": ["lock my pc", "lock computer", "lock the pc"], "enabled": True, "safety": "none"},
    {"label": "Mute Volume", "action": "mute_volume", "phrases": ["mute volume", "mute sound", "mute audio"], "enabled": True, "safety": "none"},
    {"label": "Unmute Volume", "action": "unmute_volume", "phrases": ["unmute volume", "unmute sound", "unmute audio"], "enabled": True, "safety": "none"},
]

DEFAULT_CONFIG = {
    "version": 3,
    "wake_word": "it's me",
    "wake_word_aliases": [],
    "wake_word_enabled": True,
    "grammar_enabled": True,
    "grammar_min_conf": 25.0,
    "partial_wake_word": True,
    "max_alternatives": 3,
    "awake_window_seconds": 5.0,
    "cooldown_seconds": 3.0,
    "engine": "vosk",
    "microphone_device": None,
    "start_minimized": True,
    "run_on_startup": True,
    "hotkey": "ctrl+shift+m",
    "vosk_model_path": "models/vosk-model-small-en-us-0.15",
    "noise_gate_enabled": False,
    "noise_gate_rms": 0.012,
    "notifications_enabled": True,
    "first_run_complete": False,
    "commands": DEFAULT_COMMANDS,
}


def app_dir() -> str:
    if getattr(sys, "frozen", False):
        return os.path.dirname(os.path.abspath(sys.executable))
    return os.path.dirname(os.path.abspath(__file__))


def config_path() -> str:
    return os.path.join(app_dir(), CONFIG_FILENAME)


def default_config() -> dict:
    return copy.deepcopy(DEFAULT_CONFIG)


def _sanitize_command(cmd: dict) -> dict:
    out = {
        "label": str(cmd.get("label") or "Untitled").strip() or "Untitled",
        "action": str(cmd.get("action") or "").strip().lower(),
        "phrases": [],
        "enabled": bool(cmd.get("enabled", True)),
        "safety": str(cmd.get("safety") or "auto").strip().lower(),
        "params": cmd.get("params") if isinstance(cmd.get("params"), dict) else {},
        "min_confidence": float(cmd.get("min_confidence", 0.0) or 0.0),
        "created_at": cmd.get("created_at") or datetime.now(timezone.utc).isoformat(timespec="seconds"),
    }
    phrases = cmd.get("phrases", [])
    if isinstance(phrases, str):
        phrases = [p.strip() for p in phrases.splitlines() if p.strip()]
    for p in phrases:
        p = str(p).strip().lower()
        if p and p not in out["phrases"]:
            out["phrases"].append(p)
    if not out["action"]:
        out["action"] = f"cmd:{out['label']}"
    if out["safety"] not in ("auto", "none", "destructive", "confirm"):
        out["safety"] = "auto"
    return out


def migrate_config(raw: dict) -> dict:
    """Fill missing keys from defaults and normalize commands (v1 -> v2 compatible)."""
    cfg = default_config()
    if not isinstance(raw, dict):
        return cfg
    for key, val in raw.items():
        if key == "commands":
            continue
        if key in cfg:
            cfg[key] = val
    # Normalize types
    cfg["wake_word_aliases"] = [str(a).strip().lower() for a in (cfg.get("wake_word_aliases") or []) if str(a).strip()]
    for k in ("awake_window_seconds", "cooldown_seconds", "grammar_min_conf", "noise_gate_rms"):
        try:
            cfg[k] = float(cfg[k])
        except Exception:
            cfg[k] = float(DEFAULT_CONFIG.get(k, 0))
    for k in ("wake_word_enabled", "grammar_enabled", "partial_wake_word", "start_minimized", "run_on_startup", "noise_gate_enabled", "notifications_enabled", "first_run_complete"):
        cfg[k] = bool(cfg.get(k, DEFAULT_CONFIG.get(k, False)))
    try:
        cfg["max_alternatives"] = max(1, min(5, int(cfg.get("max_alternatives", 3))))
    except Exception:
        cfg["max_alternatives"] = 3
    cfg["engine"] = str(cfg.get("engine") or "vosk").strip().lower()
    if cfg["engine"] not in ("vosk", "google"):
        cfg["engine"] = "vosk"
    cfg["noise_gate_rms"] = max(0.0, min(0.2, float(cfg.get("noise_gate_rms", 0.012))))
    cfg["grammar_min_conf"] = max(0.0, min(200.0, float(cfg.get("grammar_min_conf", 25.0))))

    if isinstance(raw.get("commands"), list):
        cfg["commands"] = [_sanitize_command(c) for c in raw["commands"] if isinstance(c, dict)]
    else:
        cfg["commands"] = copy.deepcopy(DEFAULT_COMMANDS)
    cfg["version"] = 3
    return cfg


def load_config(path: str = None) -> dict:
    path = path or config_path()
    if not os.path.exists(path):
        cfg = default_config()
        save_config(cfg, path)
        return cfg
    try:
        with open(path, "r", encoding="utf-8") as f:
            raw = json.load(f)
        cfg = migrate_config(raw)
        # Write back if migration changed anything so the file has the new schema
        if raw != cfg:
            save_config(cfg, path)
        return cfg
    except Exception:
        logger.exception("Failed to load config from %s", path)
        backup = path + ".corrupt." + datetime.now().strftime("%Y%m%d%H%M%S")
        try:
            os.replace(path, backup)
        except Exception:
            pass
        cfg = default_config()
        save_config(cfg, path)
        return cfg


def save_config(cfg: dict, path: str = None, make_backup: bool = True):
    """Atomic save with optional backup of previous file."""
    path = path or config_path()
    cfg = migrate_config(cfg)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(cfg, f, indent=2)
        f.write("\n")
    if make_backup and os.path.exists(path):
        try:
            bak = path + ".bak"
            import shutil
            shutil.copy2(path, bak)
        except Exception:
            logger.warning("Could not create config backup", exc_info=True)
    os.replace(tmp, path)
