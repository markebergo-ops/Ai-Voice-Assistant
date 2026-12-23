import json
import logging
import os
import subprocess
import threading
import time
from typing import Callable, Optional

logger = logging.getLogger("voice_pc")

# Actions that require a destructive-command safeguard
DESTRUCTIVE_ACTIONS = {"shutdown", "restart", "logoff"}


def _run_cmd(cmd: list[str]) -> tuple[bool, str]:
    try:
        # CREATE_NO_WINDOW prevents console flash on Windows
        creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        result = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            creationflags=creationflags,
            timeout=15,
        )
        out = (result.stdout or result.stderr or "").strip()
        ok = result.returncode == 0
        return ok, out
    except Exception as e:
        logger.exception("Command failed: %s", cmd)
        return False, str(e)


def get_volume_interface():
    """Return pycaw volume interface or None."""
    try:
        from comtypes import CLSCTX_ALL
        from pycaw.pycaw import AudioUtilities, IAudioEndpointVolume

        # pycaw API differs slightly across versions; support both
        try:
            devices = AudioUtilities.GetSpeakers()
            # newer pycaw
            interface = devices.EndpointVolume
            return interface
        except Exception:
            devices = AudioUtilities.GetSpeakers()
            interface = devices.Activate(IAudioEndpointVolume._iid_, CLSCTX_ALL, None)
            volume = interface.QueryInterface(IAudioEndpointVolume)
            return volume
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
        current = vol.GetMute()
        new_state = 0 if current else 1
        vol.SetMute(new_state, None)
        return True, "Volume muted" if new_state else "Volume unmuted"
    except Exception as e:
        logger.exception("Toggle mute failed")
        return False, str(e)


class CommandExecutor:
    """
    Executes mapped actions. Destructive actions are scheduled with a countdown
    and can be aborted.
    """

    def __init__(self, status_callback: Optional[Callable[[str], None]] = None,
                 log_callback: Optional[Callable[[str, str], None]] = None,
                 countdown_callback: Optional[Callable[[str, int, Callable[[], None]], None]] = None):
        # status_callback(status_text)
        self.status_callback = status_callback or (lambda s: None)
        # log_callback(heard_text, action_text)
        self.log_callback = log_callback or (lambda h, a: None)
        # countdown_callback(action_name, seconds, cancel_fn)
        self.countdown_callback = countdown_callback
        self._pending_lock = threading.Lock()
        self._pending_timer: Optional[threading.Timer] = None
        self._pending_action: Optional[str] = None
        self._countdown_remaining = 0
        self._countdown_stop = threading.Event()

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
        with self._pending_lock:
            if self._pending_timer is None and not self._pending_action:
                # Also try to abort system shutdown in case it was scheduled externally
                ok, msg = _run_cmd(["shutdown", "/a"])
                if ok:
                    self._log("(manual)", "Shutdown aborted")
                    self._set_status("Listening")
                    return True
                return False
            self._countdown_stop.set()
            if self._pending_timer:
                self._pending_timer.cancel()
            self._pending_timer = None
            action = self._pending_action
            self._pending_action = None
            self._countdown_remaining = 0
        # Also issue system abort in case /t timer was already handed to OS
        _run_cmd(["shutdown", "/a"])
        self._log("(cancel)", f"{action or 'Pending action'}: {reason}")
        self._set_status("Listening")
        return True

    def has_pending(self) -> bool:
        with self._pending_lock:
            return self._pending_action is not None

    def _schedule_destructive(self, action_name: str, heard: str, exec_fn: Callable[[], tuple[bool, str]], seconds: int = 10):
        # Cancel any existing pending action first
        self.cancel_pending(reason="Replaced by new action")

        self._countdown_stop.clear()
        with self._pending_lock:
            self._pending_action = action_name
            self._countdown_remaining = seconds

        def cancel():
            self.cancel_pending(reason="Cancelled by user")

        # Notify GUI to show countdown popup if callback provided
        if self.countdown_callback:
            try:
                self.countdown_callback(action_name, seconds, cancel)
            except Exception:
                logger.exception("Countdown callback failed")

        def countdown_tick():
            # We manage countdown in a loop thread so GUI can poll remaining
            remaining = seconds
            while remaining > 0 and not self._countdown_stop.is_set():
                with self._pending_lock:
                    self._countdown_remaining = remaining
                    if self._pending_action != action_name:
                        return
                self._set_status(f"Executing in {remaining}s (say 'cancel shutdown' or press Cancel)")
                time.sleep(1)
                remaining -= 1
            if self._countdown_stop.is_set():
                return
            with self._pending_lock:
                if self._pending_action != action_name:
                    return
                self._pending_action = None
                self._pending_timer = None
                self._countdown_remaining = 0
            self._set_status("Executing")
            ok, msg = exec_fn()
            self._log(heard, f"{action_name}: {msg if msg else ('OK' if ok else 'Failed')}")
            # If command was issued (e.g. shutdown /s /t 10) we may not come back; but set status anyway
            self._set_status("Listening")

        t = threading.Thread(target=countdown_tick, daemon=True, name=f"countdown-{action_name}")
        with self._pending_lock:
            # store thread as timer placeholder for cancellation logic simplicity
            self._pending_timer = None
        t.start()

    def get_countdown_remaining(self) -> int:
        with self._pending_lock:
            return self._countdown_remaining

    def execute(self, action: str, heard: str = "") -> tuple[bool, str]:
        """Execute an action by name. Returns (ok, message)."""
        action = (action or "").strip().lower()
        if not action:
            return False, "No action"

        # Abort/cancel is always immediate
        if action == "abort_shutdown":
            # Cancel any pending internal countdown too
            self.cancel_pending(reason="Abort command")
            ok, msg = _run_cmd(["shutdown", "/a"])
            # shutdown /a returns error if no shutdown in progress; treat as soft success
            if ok:
                message = "Shutdown aborted"
            else:
                message = "No shutdown was in progress" if msg else "Abort requested"
            self._log(heard, message)
            self._set_status("Listening")
            return True, message

        if action == "shutdown":
            def do_shutdown():
                # Countdown already elapsed in-app; execute immediately.
                return _run_cmd(["shutdown", "/s", "/t", "0"])
            self._log(heard, "Shutdown requested (10s abortable countdown)")
            self._schedule_destructive("shutdown", heard, do_shutdown, seconds=10)
            return True, "Shutdown scheduled in 10 seconds"

        if action == "restart":
            def do_restart():
                # Countdown already elapsed in-app; execute immediately.
                return _run_cmd(["shutdown", "/r", "/t", "0"])
            self._log(heard, "Restart requested (10s abortable countdown)")
            self._schedule_destructive("restart", heard, do_restart, seconds=10)
            return True, "Restart scheduled in 10 seconds"

        if action == "logoff":
            def do_logoff():
                return _run_cmd(["shutdown", "/l"])
            self._log(heard, "Log off requested (10s countdown)")
            self._schedule_destructive("logoff", heard, do_logoff, seconds=10)
            return True, "Log off scheduled in 10 seconds"

        if action == "sleep":
            self._set_status("Executing")
            self._log(heard, "Sleeping PC")
            # Execute sleep in a thread so UI can update; sleep may suspend the process
            def do_sleep():
                try:
                    # This may hibernate on some systems if hibernation is enabled;
                    # it's the commonly requested command. Disable hibernation with powercfg if unwanted.
                    _run_cmd(["rundll32.exe", "powrprof.dll,SetSuspendState", "0,1,0"])
                except Exception:
                    logger.exception("Sleep failed")
                finally:
                    # When we wake up, restore status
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

        # Custom shell command action: "cmd:<command>"
        if action.startswith("cmd:"):
            cmd_str = action[4:].strip()
            if not cmd_str:
                return False, "Empty custom command"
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

        self._log(heard, f"Unknown action: {action}")
        return False, f"Unknown action: {action}"


def normalize_text(text: str) -> str:
    """Normalize recognized text for matching."""
    t = (text or "").lower().strip()
    # remove common punctuation
    for ch in [".", ",", "!", "?", ";", ":", "\n", "\r", "\t", "'", '"', "-", "_"]:
        t = t.replace(ch, " ")
    # collapse whitespace
    t = " ".join(t.split())
    return t


def _token_overlap_score(heard: str, phrase: str) -> float:
    """Loose score for noisy STT: overlap of phrase tokens in heard tokens."""
    h_tokens = [t for t in heard.split() if t]
    p_tokens = [t for t in phrase.split() if t]
    if not h_tokens or not p_tokens:
        return 0.0
    h_set = set(h_tokens)
    p_set = set(p_tokens)
    common = len(h_set & p_set)
    if common == 0:
        return 0.0
    # Require all key phrase tokens to appear for short phrases (e.g. "shutdown computer")
    # but allow one miss for longer phrases.
    needed = len(p_set) if len(p_set) <= 2 else max(2, len(p_set) - 1)
    if common < needed:
        # special-case: "shutdown/shut down/turn off" commands often misheard; accept strong intent pairs
        pass
    score = common / max(len(p_set), 1)
    return score


def _keyword_intent_match(norm: str, action: str) -> bool:
    """Fallback intent matcher for common noisy transcriptions."""
    t = f" {norm} "
    if action == "shutdown":
        has_off = any(k in t for k in [" shutdown ", " shut down ", " turn off ", " power off "])
        has_target = any(k in t for k in [" pc ", " computer ", " system ", " laptop ", " desktop ", " machine ", " pc"])
        # also accept "shutdown now" / "shut down please"
        return has_off and (has_target or len(norm.split()) <= 4)
    if action == "restart":
        has = any(k in t for k in [" restart ", " reboot "])
        has_target = any(k in t for k in [" pc ", " computer ", " system ", " laptop ", " desktop ", " machine ", " pc"])
        return has and (has_target or len(norm.split()) <= 4)
    if action == "abort_shutdown":
        return any(k in t for k in [" abort shutdown ", " cancel shutdown ", " stop shutdown ", " cancel that ", " abort that "])
    if action == "lock":
        return (" lock " in t) and any(k in t for k in [" pc ", " computer ", " screen ", " system "]) 
    if action == "sleep":
        return (" sleep " in t) and any(k in t for k in [" pc ", " computer ", " system "])
    if action == "mute_volume":
        return (" mute " in t) and any(k in t for k in [" volume ", " sound ", " audio ", " pc ", " computer "]) and ("unmute" not in t)
    if action == "unmute_volume":
        return (" unmute " in t) or (("turn on" in t) and ("sound" in t or "volume" in t))
    return False


def match_command(text: str, commands: list[dict]) -> Optional[dict]:
    """
    Match normalized text against configured commands.
    Returns the command dict or None.
    Prefers exact/longer phrase matches, then token-overlap and intent fallbacks.
    """
    norm = normalize_text(text)
    if not norm:
        return None

    best = None
    best_score = -1.0

    # Pass 1: exact/substring phrase match
    for cmd in commands:
        for phrase in cmd.get("phrases", []):
            p = normalize_text(phrase)
            if not p:
                continue
            if norm == p:
                score = 1000 + len(p)
            elif p in norm:
                score = 500 + len(p)
            elif norm in p and len(norm) >= 4:
                score = 200 + len(norm)
            else:
                continue
            if score > best_score:
                best = cmd
                best_score = score
    if best:
        return best

    # Pass 2: token overlap (handles small STT noise/extra words)
    for cmd in commands:
        for phrase in cmd.get("phrases", []):
            p = normalize_text(phrase)
            if not p:
                continue
            overlap = _token_overlap_score(norm, p)
            p_tokens = set(p.split())
            h_tokens = set(norm.split())
            common = len(p_tokens & h_tokens)
            needed = len(p_tokens) if len(p_tokens) <= 2 else max(2, len(p_tokens) - 1)
            if common >= needed and overlap >= 0.5:
                score = 100 * overlap + len(p)
                if score > best_score:
                    best = cmd
                    best_score = score
    if best:
        return best

    # Pass 3: intent fallback for noisy recognition
    for cmd in commands:
        action = (cmd.get("action") or "").strip().lower()
        if action and _keyword_intent_match(norm, action):
            # prefer specific action match; first match is fine
            return cmd

    return None
