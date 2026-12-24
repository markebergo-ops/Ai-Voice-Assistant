import json
import logging
import os
import shlex
import subprocess
import threading
import time
from dataclasses import dataclass
from typing import Callable, Optional

logger = logging.getLogger("voice_pc")

DESTRUCTIVE_ACTIONS = {"shutdown", "restart", "logoff"}

# Action catalog used by the Workshop and Command Manager
ACTION_CATALOG = [
    {"action": "shutdown", "label": "Shutdown PC", "safety": "destructive", "params": []},
    {"action": "restart", "label": "Restart PC", "safety": "destructive", "params": []},
    {"action": "logoff", "label": "Log Off", "safety": "destructive", "params": []},
    {"action": "abort_shutdown", "label": "Abort Shutdown", "safety": "none", "params": []},
    {"action": "sleep", "label": "Sleep PC", "safety": "none", "params": []},
    {"action": "lock", "label": "Lock PC", "safety": "none", "params": []},
    {"action": "mute_volume", "label": "Mute Volume", "safety": "none", "params": []},
    {"action": "unmute_volume", "label": "Unmute Volume", "safety": "none", "params": []},
    {"action": "toggle_mute", "label": "Toggle Mute", "safety": "none", "params": []},
    {"action": "set_volume", "label": "Set Volume (%)", "safety": "none", "params": [{"key": "level", "label": "Level 0-100", "default": "50"}]},
    {"action": "open_app", "label": "Open App / File", "safety": "none", "params": [{"key": "path", "label": "Path or executable", "default": ""}]},
    {"action": "open_url", "label": "Open Website", "safety": "none", "params": [{"key": "url", "label": "URL", "default": "https://"}]},
    {"action": "run_cmd", "label": "Run Windows Command", "safety": "medium", "params": [{"key": "command", "label": "Command line", "default": ""}]},
    {"action": "hotkey", "label": "Press Hotkey", "safety": "none", "params": [{"key": "combo", "label": "Hotkey (e.g. ctrl+shift+e)", "default": ""}]},
    {"action": "media", "label": "Media Control", "safety": "none", "params": [{"key": "control", "label": "play/pause, next, prev, volup, voldown, mute", "default": "play/pause"}]},
    {"action": "delay", "label": "Wait (seconds)", "safety": "none", "params": [{"key": "seconds", "label": "Seconds", "default": "1"}]},
    {"action": "sequence", "label": "Action Sequence", "safety": "none", "params": [{"key": "steps", "label": "Actions (one 'action|params_json' per line)", "default": ""}]},
]


def _run_cmd(cmd: list[str]) -> tuple[bool, str]:
    try:
        creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        result = subprocess.run(cmd, capture_output=True, text=True, creationflags=creationflags, timeout=15)
        out = (result.stdout or result.stderr or "").strip()
        return result.returncode == 0, out
    except Exception as e:
        logger.exception("Command failed: %s", cmd)
        return False, str(e)


def phrase_similarity(a: str, b: str) -> float:
    """0..1 similarity between two spoken phrases (for Workshop take chips)."""
    from difflib import SequenceMatcher
    na, nb = normalize_text(a or ""), normalize_text(b or "")
    if not na and not nb:
        return 1.0
    if not na or not nb:
        return 0.0
    return round(SequenceMatcher(None, na, nb).ratio(), 2)


def find_phrase_conflicts(cmd: dict, commands: list[dict], editing_index: int | None = None) -> list[str]:
    """Detect exact or high-overlap phrase collisions with other commands."""
    conflicts = []
    for i, other in enumerate(commands or []):
        if editing_index is not None and i == editing_index:
            continue
        other_phrases = set(normalize_text(x) for x in other.get("phrases", []) if x)
        for phrase in cmd.get("phrases", []):
            np = normalize_text(phrase)
            if np in other_phrases:
                conflicts.append(f"exact phrase '{phrase}' already used by '{other.get('label')}'")
            else:
                mres = match_command_detailed(phrase, [other])
                if mres and mres.score >= 0.9:
                    conflicts.append(f"'{phrase}' is very similar to '{other.get('label')}' ({mres.score:.2f})")
    return conflicts


def _clipboard_text() -> str:
    try:
        import subprocess as _sp
        r = _sp.run(["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", "Get-Clipboard -Raw"],
                    capture_output=True, text=True, creationflags=getattr(_sp, "CREATE_NO_WINDOW", 0), timeout=5)
        return (r.stdout or "").strip()
    except Exception:
        return ""


def expand_params(params: dict) -> dict:
    """Expand {placeholders} and %clipboard% in string params (macro authoring QOL)."""
    import os as _os
    now = time.localtime()
    home = _os.path.expanduser("~")
    repl = {
        "{date}": time.strftime("%Y-%m-%d", now),
        "{time}": time.strftime("%H-%M-%S", now),
        "{user}": _os.environ.get("USERNAME", ""),
        "{desktop}": _os.path.join(home, "Desktop"),
        "{documents}": _os.path.join(home, "Documents"),
        "{home}": home,
    }
    out = {}
    for k, v in (params or {}).items():
        if isinstance(v, str):
            for rk, rv in repl.items():
                v = v.replace(rk, rv)
            if "%clipboard%" in v:
                v = v.replace("%clipboard%", _clipboard_text())
        out[k] = v
    return out


def parse_sequence_steps(steps_raw: str) -> list[tuple[str, dict]]:
    """Parse 'action|params_json' lines into a list of (action, params)."""
    steps = []
    for line in str(steps_raw or "").splitlines():
        line = line.strip()
        if not line:
            continue
        if "|" in line:
            sub_action, sub_params_s = line.split("|", 1)
            try:
                sub_params = json.loads(sub_params_s)
                if not isinstance(sub_params, dict):
                    sub_params = {}
            except Exception:
                sub_params = {}
        else:
            sub_action, sub_params = line, {}
        steps.append((sub_action.strip(), sub_params))
    return steps


def preview_sequence(steps_raw: str) -> list[str]:
    """Dry-run preview of a macro: expanded step actions and params."""
    lines = []
    for idx, (action, params) in enumerate(parse_sequence_steps(steps_raw), 1):
        expanded = expand_params(params)
        summary = ", ".join(f"{k}={str(v)[:40]}" for k, v in expanded.items())
        lines.append(f"Step {idx}: {action}" + (f" ({summary})" if summary else ""))
    if not lines:
        lines.append("(no steps defined)")
    return lines


def get_volume_interface():
    try:
        from comtypes import CLSCTX_ALL
        from pycaw.pycaw import AudioUtilities, IAudioEndpointVolume
        devices = AudioUtilities.GetSpeakers()
        try:
            return devices.EndpointVolume
        except Exception:
            interface = devices.Activate(IAudioEndpointVolume._iid_, CLSCTX_ALL, None)
            return interface.QueryInterface(IAudioEndpointVolume)
    except Exception:
        logger.exception("Failed to get volume interface")
        return None


def mute_volume() -> tuple[bool, str]:
    try:
        vol = get_volume_interface()
        if vol is None:
            return False, "Volume control unavailable (pycaw/comtypes error)"
        vol.SetMute(1, None)
        return True, "Volume muted"
    except Exception as e:
        logger.exception("Mute failed")
        return False, str(e)


def unmute_volume() -> tuple[bool, str]:
    try:
        vol = get_volume_interface()
        if vol is None:
            return False, "Volume control unavailable (pycaw/comtypes error)"
        vol.SetMute(0, None)
        return True, "Volume unmuted"
    except Exception as e:
        logger.exception("Unmute failed")
        return False, str(e)


def toggle_mute() -> tuple[bool, str]:
    try:
        vol = get_volume_interface()
        if vol is None:
            return False, "Volume control unavailable (pycaw/comtypes error)"
        new_state = 0 if vol.GetMute() else 1
        vol.SetMute(new_state, None)
        return True, "Volume muted" if new_state else "Volume unmuted"
    except Exception as e:
        logger.exception("Toggle mute failed")
        return False, str(e)


def set_volume(level: int) -> tuple[bool, str]:
    try:
        level = max(0, min(100, int(level)))
        vol = get_volume_interface()
        if vol is None:
            return False, "Volume control unavailable"
        vol.SetMasterVolumeLevelScalar(level / 100.0, None)
        return True, f"Volume set to {level}%"
    except Exception as e:
        logger.exception("Set volume failed")
        return False, str(e)


@dataclass
class MatchResult:
    command: dict
    score: float          # 0..1 (synthetic high for exact)
    tier: str             # "exact" | "substring" | "fuzzy" | "intent"
    phrase: str = ""
    alternative_text: str = ""


def normalize_text(text: str) -> str:
    t = (text or "").lower().strip()
    for ch in [".", ",", "!", "?", ";", ":", "\n", "\r", "\t", "'", '"', "-", "_"]:
        t = t.replace(ch, " ")
    return " ".join(t.split())


FILLER_WORDS = {"a", "an", "the", "my", "please", "hey", "okay", "ok", "now", "uh", "um"}

CANONICAL_SUBS = [
    (r"\bturn off\b|\bpower off\b|\bshut down\b|\bshutdown\b", "shut down"),
    (r"\bpc\b|\blaptop\b|\bdesktop\b|\bmachine\b|\bcomputer\b", "computer"),
    (r"\breboot\b|\brestart\b", "restart"),
    (r"\blog out\b|\bsign out\b|\blog off\b", "log off"),
    (r"\bsound\b|\baudio\b|\bvolume\b", "volume"),
    (r"\bun mute\b|\bunmute\b", "unmute"),
]


def canonical_text(text: str) -> str:
    import re
    t = normalize_text(text)
    for pat, repl in CANONICAL_SUBS:
        t = re.sub(pat, repl, t)
    return " ".join(t.split())


def _content_tokens(text: str) -> set[str]:
    return {t for t in canonical_text(text).split() if t and t not in FILLER_WORDS}


def _token_overlap_score(heard: str, phrase: str) -> float:
    h = _content_tokens(heard)
    p = _content_tokens(phrase)
    if not h or not p:
        return 0.0
    common = len(h & p)
    if common == 0:
        return 0.0
    # precision/recall blend: penalize random extra words less than missing key words
    recall = common / len(p)
    precision = common / max(len(h), 1)
    return 0.65 * recall + 0.35 * precision


def _keyword_intent_match(norm: str, action: str) -> tuple[bool, float]:
    t = f" {norm} "
    toks = _content_tokens(norm)
    if action == "shutdown":
        has_off = any(k in t for k in [" shutdown ", " shut down ", " turn off ", " power off "])
        has_target = any(k in t for k in [" pc ", " computer ", " system ", " laptop ", " desktop ", " machine "])
        return (has_off and (has_target or len(toks) <= 3)), 0.62
    if action == "restart":
        has = any(k in t for k in [" restart ", " reboot "])
        has_target = any(k in t for k in [" pc ", " computer ", " system ", " laptop ", " desktop ", " machine "])
        return (has and (has_target or len(toks) <= 3)), 0.62
    if action == "logoff":
        return (any(k in t for k in [" log off ", " log out ", " sign out "])), 0.65
    if action == "abort_shutdown":
        return any(k in t for k in [" abort shutdown ", " cancel shutdown ", " stop shutdown ", " cancel that ", " abort that "]), 0.9
    if action == "lock":
        return (" lock " in t) and any(k in t for k in [" pc ", " computer ", " screen ", " system "]), 0.65
    if action == "sleep":
        return (" sleep " in t) and any(k in t for k in [" pc ", " computer ", " system "]), 0.65
    if action == "mute_volume":
        return (" mute " in t) and any(k in t for k in [" volume ", " sound ", " audio "]) and ("unmute" not in t), 0.7
    if action == "unmute_volume":
        return (" unmute " in t) or (" turn on " in t and (" sound " in t or " volume " in t)), 0.7
    return False, 0.0


def match_command_detailed(text: str, commands: list[dict], alternatives: list[str] = None) -> Optional[MatchResult]:
    """Match against configured commands; checks alternatives too. Returns best MatchResult."""
    candidates = [text] + list(alternatives or [])
    best: Optional[MatchResult] = None

    for idx, cand in enumerate(candidates):
        norm = canonical_text(cand)
        if not norm:
            continue
        alt_text = cand if idx > 0 else ""

        for cmd in commands:
            if not cmd.get("enabled", True):
                continue
            cmd_min = float(cmd.get("min_confidence", 0.0) or 0.0)
            action = (cmd.get("action") or "").lower()
            for phrase in cmd.get("phrases", []):
                p = canonical_text(phrase)
                if not p:
                    continue
                if norm == p:
                    score, tier = 1.0, "exact"
                elif p in norm:
                    score, tier = 0.96, "substring"
                elif norm in p and len(norm) >= 5:
                    score, tier = 0.9, "substring"
                else:
                    score, tier = _token_overlap_score(norm, p), "fuzzy"
                    # Strong preference for exact key tokens on short phrases
                    p_toks, h_toks = _content_tokens(p), _content_tokens(norm)
                    if tier == "fuzzy" and not (len(p_toks & h_toks) >= max(1, len(p_toks) - 1)):
                        score = 0.0
                if score <= 0 or score < cmd_min:
                    continue
                # Destructive actions need stronger evidence in fuzzy/intent tiers
                if action in DESTRUCTIVE_ACTIONS and tier != "exact" and score < 0.55:
                    continue
                if best is None or score > best.score:
                    best = MatchResult(command=cmd, score=score, tier=tier, phrase=phrase, alternative_text=alt_text)

        # Intent fallback (only if no fuzzy/exact match found so far)
        if best is None or best.tier == "intent":
            for cmd in commands:
                if not cmd.get("enabled", True):
                    continue
                action = (cmd.get("action") or "").lower()
                ok, score = _keyword_intent_match(norm, action)
                if not ok or score < float(cmd.get("min_confidence", 0.0) or 0.0):
                    continue
                if action in DESTRUCTIVE_ACTIONS and score < 0.6:
                    continue
                if best is None or score > best.score:
                    best = MatchResult(command=cmd, score=score, tier="intent", phrase="", alternative_text=alt_text)

    return best


def match_command(text: str, commands: list[dict], alternatives: list[str] = None) -> Optional[dict]:
    """Backward-compatible helper returning just the command dict."""
    res = match_command_detailed(text, commands, alternatives)
    return res.command if res else None


class CommandExecutor:
    """Executes mapped actions with an abortable countdown for destructive actions."""

    def __init__(self, status_callback=None, log_callback=None, countdown_callback=None):
        self.status_callback = status_callback or (lambda s: None)
        self.log_callback = log_callback or (lambda h, a: None)
        self.countdown_callback = countdown_callback
        self._lock = threading.Lock()
        self._cancel_event = threading.Event()
        self._pending_action: Optional[str] = None
        self._countdown_remaining = 0

    def _set_status(self, text: str):
        try:
            self.status_callback(text)
        except Exception:
            pass

    def _log(self, heard: str, action: str):
        try:
            self.log_callback(heard, action)
        except Exception:
            pass

    def cancel_pending(self, reason: str = "Cancelled by user") -> bool:
        with self._lock:
            pending = self._pending_action
            self._cancel_event.set()
            self._pending_action = None
            self._countdown_remaining = 0
        # Always attempt OS-level abort as a safety net (covers orphaned scheduled shutdowns).
        ok, _ = _run_cmd(["shutdown", "/a"])
        if pending:
            self._log("(cancel)", f"{pending}: {reason}")
            logger.info("Cancelled pending action '%s': %s (os_abort=%s)", pending, reason, ok)
            self._set_status("Listening")
            return True
        if ok:
            self._log("(cancel)", "System shutdown aborted")
            logger.info("Issued OS shutdown /a (no local pending action tracked)")
            self._set_status("Listening")
            return True
        return False

    def has_pending(self) -> bool:
        with self._lock:
            return self._pending_action is not None

    def get_countdown_remaining(self) -> int:
        with self._lock:
            return self._countdown_remaining

    def _schedule_destructive(self, action_name: str, heard: str, exec_fn, seconds: int = 10):
        self.cancel_pending(reason="Replaced by new command")
        self._cancel_event.clear()
        with self._lock:
            self._pending_action = action_name
            self._countdown_remaining = seconds

        def cancel():
            self.cancel_pending(reason="Cancelled by user")

        if self.countdown_callback:
            try:
                self.countdown_callback(action_name, seconds, cancel)
            except Exception:
                logger.exception("Countdown callback failed")

        def countdown():
            for remaining in range(seconds, 0, -1):
                if self._cancel_event.is_set():
                    return
                with self._lock:
                    if self._pending_action != action_name:
                        return
                    self._countdown_remaining = remaining
                self._set_status(f"Executing in {remaining}s (say 'cancel shutdown' or press Cancel)")
                # wait 1s but wake immediately on cancel
                if self._cancel_event.wait(1.0):
                    return
            with self._lock:
                if self._cancel_event.is_set() or self._pending_action != action_name:
                    return
                # Keep pending until exec_fn has actually issued the OS command
            self._set_status("Executing")
            ok, msg = exec_fn()
            self._log(heard, f"{action_name}: {msg or ('OK' if ok else 'Failed')}")
            with self._lock:
                if self._pending_action == action_name:
                    self._pending_action = None
                    self._countdown_remaining = 0
            self._set_status("Listening")

        threading.Thread(target=countdown, daemon=True, name=f"countdown-{action_name}").start()

    def execute(self, action: str, heard: str = "", params: dict = None) -> tuple[bool, str]:
        action = (action or "").strip().lower()
        params = expand_params(params or {})
        if not action:
            return False, "No action"

        # Support legacy "cmd:<command>" actions
        if action.startswith("cmd:"):
            action = "run_cmd"
            params = dict(params)
            params["command"] = action[4:].strip()

        if action == "abort_shutdown":
            self.cancel_pending(reason="Abort command")
            ok, msg = _run_cmd(["shutdown", "/a"])
            message = "Shutdown aborted" if ok else "No shutdown was in progress"
            self._log(heard, message)
            self._set_status("Listening")
            return True, message

        if action == "shutdown":
            self._log(heard, "Shutdown requested (10s abortable countdown)")
            self._schedule_destructive("shutdown", heard, lambda: _run_cmd(["shutdown", "/s", "/t", "0"]), 10)
            return True, "Shutdown scheduled in 10 seconds"

        if action == "restart":
            self._log(heard, "Restart requested (10s abortable countdown)")
            self._schedule_destructive("restart", heard, lambda: _run_cmd(["shutdown", "/r", "/t", "0"]), 10)
            return True, "Restart scheduled in 10 seconds"

        if action == "logoff":
            self._log(heard, "Log off requested (10s abortable countdown)")
            self._schedule_destructive("logoff", heard, lambda: _run_cmd(["shutdown", "/l"]), 10)
            return True, "Log off scheduled in 10 seconds"

        if action == "sleep":
            self._set_status("Executing")
            self._log(heard, "Sleeping PC")
            def do_sleep():
                try:
                    _run_cmd(["rundll32.exe", "powrprof.dll,SetSuspendState", "0,1,0"])
                except Exception:
                    logger.exception("Sleep failed")
                finally:
                    time.sleep(1)
                    self._set_status("Listening")
            threading.Thread(target=do_sleep, daemon=True, name="sleep-action").start()
            return True, "Sleep command sent"

        if action == "lock":
            self._set_status("Executing")
            ok, msg = _run_cmd(["rundll32.exe", "user32.dll,LockWorkStation"])
            self._log(heard, "Locking PC" if ok else f"Lock failed: {msg}")
            self._set_status("Listening")
            return ok, "PC locked" if ok else msg

        if action == "mute_volume":
            self._set_status("Executing")
            ok, msg = mute_volume()
            self._log(heard, msg)
            self._set_status("Listening")
            return ok, msg

        if action == "unmute_volume":
            self._set_status("Executing")
            ok, msg = unmute_volume()
            self._log(heard, msg)
            self._set_status("Listening")
            return ok, msg

        if action == "toggle_mute":
            self._set_status("Executing")
            ok, msg = toggle_mute()
            self._log(heard, msg)
            self._set_status("Listening")
            return ok, msg

        if action == "set_volume":
            self._set_status("Executing")
            ok, msg = set_volume(params.get("level", 50))
            self._log(heard, msg)
            self._set_status("Listening")
            return ok, msg

        if action == "open_app":
            path = str(params.get("path", "")).strip()
            if not path:
                return False, "No path specified"
            self._set_status("Executing")
            try:
                creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
                subprocess.Popen(path, shell=True, creationflags=creationflags)
                self._log(heard, f"Opened: {path}")
                self._set_status("Listening")
                return True, f"Opened: {path}"
            except Exception as e:
                self._log(heard, f"Failed to open {path}: {e}")
                self._set_status("Listening")
                return False, str(e)

        if action == "open_url":
            import webbrowser
            url = str(params.get("url", "")).strip()
            if not url:
                return False, "No URL specified"
            if not url.startswith(("http://", "https://", "file://")):
                url = "https://" + url
            self._set_status("Executing")
            webbrowser.open(url)
            self._log(heard, f"Opened URL: {url}")
            self._set_status("Listening")
            return True, f"Opened: {url}"

        if action == "run_cmd":
            cmd_str = str(params.get("command", "")).strip()
            if not cmd_str:
                return False, "No command specified"
            self._set_status("Executing")
            self._log(heard, f"Running: {cmd_str}")
            def run_custom():
                try:
                    creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
                    subprocess.Popen(cmd_str, shell=True, creationflags=creationflags)
                except Exception:
                    logger.exception("Custom command failed")
                finally:
                    self._set_status("Listening")
            threading.Thread(target=run_custom, daemon=True, name="custom-cmd").start()
            return True, f"Started: {cmd_str}"

        if action == "hotkey":
            combo = str(params.get("combo", "")).strip()
            if not combo:
                return False, "No hotkey specified"
            try:
                import keyboard
                keyboard.send_hotkey(combo)
                self._log(heard, f"Hotkey: {combo}")
                return True, f"Sent hotkey: {combo}"
            except Exception as e:
                logger.exception("Hotkey action failed")
                self._log(heard, f"Hotkey failed: {e}")
                return False, str(e)

        if action == "media":
            control = str(params.get("control", "play/pause")).strip().lower()
            key_map = {
                "play/pause": "play/pause", "play": "play/pause", "pause": "play/pause",
                "next": "next", "prev": "prev", "previous": "prev",
                "volup": "volume up", "volume up": "volume up", "voldown": "volume down", "volume down": "volume down",
                "mute": "volume mute",
            }
            key = key_map.get(control)
            if not key:
                return False, f"Unknown media control: {control}"
            try:
                import keyboard
                keyboard.send(key)
                self._log(heard, f"Media: {control}")
                return True, f"Media: {control}"
            except Exception as e:
                return False, str(e)

        if action == "delay":
            try:
                secs = max(0.0, min(60.0, float(params.get("seconds", 1))))
            except Exception:
                return False, "Invalid delay"
            self._log(heard, f"Waiting {secs}s")
            time.sleep(secs)
            return True, f"Waited {secs}s"

        if action == "sequence":
            steps_raw = str(params.get("steps", "")).strip()
            if not steps_raw:
                return False, "No steps specified"
            steps = parse_sequence_steps(steps_raw)
            if not steps:
                return False, "No valid steps specified"
            def run_sequence():
                for sub_action, sub_params in steps:
                    self.execute(sub_action, heard="(sequence)", params=sub_params)
            threading.Thread(target=run_sequence, daemon=True, name="sequence-action").start()
            self._log(heard, f"Started action sequence ({len(steps)} steps)")
            return True, f"Action sequence started ({len(steps)} steps)"

        self._log(heard, f"Unknown action: {action}")
        return False, f"Unknown action: {action}"
