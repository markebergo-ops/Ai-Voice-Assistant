import json
import logging
import queue
import threading
import time
from typing import Optional

import numpy as np
import sounddevice as sd

from commands import DESTRUCTIVE_ACTIONS, match_command_detailed, normalize_text
from grammar import build_grammar, grammar_signature, wake_word_phrases

logger = logging.getLogger("voice_pc")

# Queue events:
# ("status", str) | ("heard", str) | ("command", heard, cmd, MatchResult)
# ("confirm", heard, cmd, MatchResult) | ("capture", text, is_partial, alternatives, confidence)
# ("error", str) | ("info", str) | ("awake", bool) | ("level", float) | ("log", heard, action)


def _apostrophe_variants(text: str) -> list[str]:
    t = normalize_text(text)
    out = {
        t,
        t.replace("'", ""),
        t.replace(" s ", " is "),
        t.replace(" s ", "s "),
    }
    return [v for v in out if v]


def wake_word_in_text(text: str, wake_word: str, aliases: list[str] = None) -> tuple[bool, str]:
    """Return (matched, remainder_after_wake_word)."""
    norm_variants = _apostrophe_variants(text)
    words = [wake_word] + list(aliases or [])
    for w in words:
        for wv in _apostrophe_variants(w):
            if not wv:
                continue
            for nv in norm_variants:
                idx = nv.find(wv)
                if idx == -1:
                    continue
                remainder = nv[idx + len(wv):].strip(" ,:;-!?. ")
                if remainder.startswith("please "):
                    remainder = remainder[7:].strip()
                return True, remainder
    return False, ""


class VoiceListener:
    def __init__(self, config: dict, event_queue: "queue.Queue", get_config_callable):
        self._q = event_queue
        self._get_config = get_config_callable
        self._stop_event = threading.Event()
        self._pause_event = threading.Event()
        self._capture_event = threading.Event()  # Workshop capture mode
        self._thread: Optional[threading.Thread] = None
        self._lock = threading.Lock()
        self._vosk_model = None
        self._vosk_model_path_loaded = None
        self._listening_for_command = False
        self._command_deadline = 0.0
        self._last_command_time = 0.0
        self._confirm_pending: Optional[dict] = None  # {"cmd", "heard", "match", "deadline"}
        self._last_device_signature = None
        self._partial_wake_fired = False

    # ---- public controls ----

    def start(self):
        if self._thread and self._thread.is_alive():
            return
        self._stop_event.clear()
        self._thread = threading.Thread(target=self._run, daemon=True, name="voice-listener")
        self._thread.start()

    def stop(self):
        self._stop_event.set()

    def pause(self):
        self._pause_event.set()
        self._q.put(("status", "Paused/Muted"))
        self._q.put(("info", "Microphone paused"))

    def resume(self):
        self._pause_event.clear()
        self._q.put(("info", "Microphone resumed"))

    def is_paused(self) -> bool:
        return self._pause_event.is_set()

    def toggle_pause(self) -> bool:
        if self.is_paused():
            self.resume()
            return False
        self.pause()
        return True

    def start_capture(self):
        """Workshop mode: emit live transcripts without executing commands."""
        self._capture_event.set()
        self._emit_status("Listening (Workshop capture)")
        self._q.put(("info", "Workshop capture active — speak your phrase now"))

    def stop_capture(self):
        self._capture_event.clear()
        self._emit_status("Listening")
        self._q.put(("info", "Workshop capture stopped"))

    def is_capturing(self) -> bool:
        return self._capture_event.is_set()

    def resolve_confirmation(self, approved: bool):
        """Resolve a pending confirmation from GUI button or spoken yes/no."""
        pending = self._confirm_pending
        if not pending:
            return
        self._confirm_pending = None
        if approved:
            self._commit_command(pending["heard"], pending["cmd"], pending["match"],
                                 self._get_config(), skip_confirm=True)
        else:
            self._emit_status("Listening")
            self._q.put(("info", "Confirmation denied; command cancelled."))
            logger.info("Confirmation denied by user for command: %s", (pending.get("cmd") or {}).get("label"))

    def trigger_restart(self):
        """Ask listener loop to re-read config / audio device."""
        self._last_device_signature = None

    # ---- helpers ----

    def _emit_status(self, s):
        self._q.put(("status", s))

    def _emit_error(self, s):
        self._q.put(("error", s))

    def _load_vosk_model(self, model_path: str):
        if self._vosk_model is not None and self._vosk_model_path_loaded == model_path:
            return self._vosk_model
        from vosk import Model
        import os
        if not os.path.isdir(model_path):
            raise FileNotFoundError(
                f"Vosk model not found at '{model_path}'. Run setup.ps1 or switch to Google in Settings."
            )
        self._emit_status("Loading model...")
        model = Model(model_path)
        self._vosk_model = model
        self._vosk_model_path_loaded = model_path
        return model

    def _resolve_model_path(self, cfg: dict) -> str:
        import os
        import sys
        mp = cfg.get("vosk_model_path") or "models/vosk-model-small-en-us-0.15"
        if os.path.isabs(mp):
            return mp
        base = os.path.dirname(os.path.abspath(sys.executable)) if getattr(sys, "frozen", False) else os.path.dirname(os.path.abspath(__file__))
        return os.path.join(base, mp)

    def _resolve_device_index(self, cfg: dict):
        dev = cfg.get("microphone_device")
        if dev is None or dev == "" or dev == "default":
            return None
        try:
            if isinstance(dev, int):
                idx = dev
            else:
                s = str(dev)
                if ":" in s:
                    idx = int(s.split(":", 1)[0].strip())
                else:
                    idx = int(s)
            # verify device still exists and is an input device
            devs = sd.query_devices()
            if 0 <= idx < len(devs) and devs[idx].get("max_input_channels", 0) > 0:
                return idx
            return "missing"
        except Exception:
            try:
                for i, d in enumerate(sd.query_devices()):
                    if d.get("max_input_channels", 0) > 0 and str(dev).lower() in d.get("name", "").lower():
                        return i
            except Exception:
                pass
            return "missing"

    def _device_signature(self) -> str:
        try:
            devs = sd.query_devices()
            return "|".join(
                f"{i}:{d.get('name')}:{d.get('max_input_channels')}:{int(d.get('default_samplerate', 0))}"
                for i, d in enumerate(devs) if d.get("max_input_channels", 0) > 0
            )
        except Exception:
            return "unknown"

    def _get_device_samplerate(self, device_index):
        try:
            info = sd.query_devices(kind="input") if device_index is None else sd.query_devices(device_index, kind="input")
            sr = int(info.get("default_samplerate", 16000))
            return 16000 if sr >= 16000 else sr
        except Exception:
            return 16000

    def _make_recognizer(self, model, samplerate, cfg: dict, mode: str):
        from vosk import KaldiRecognizer
        rec = KaldiRecognizer(model, samplerate)
        rec.SetWords(False)
        # Capture mode always uses free-form dictation to learn arbitrary phrases
        grammar = None if mode == "capture" else build_grammar(cfg, mode=mode)
        if grammar:
            try:
                rec.SetGrammar(grammar)
            except Exception:
                logger.exception("Failed to set Vosk grammar; falling back to free-form")
        try:
            n = int(cfg.get("max_alternatives", 3))
            if n > 1:
                rec.SetMaxAlternatives(n)
        except Exception:
            pass
        return rec

    @staticmethod
    def _parse_result(raw: str) -> tuple[str, list[str], float]:
        """Return (best_text, alternatives, confidence_per_word)."""
        try:
            data = json.loads(raw)
        except Exception:
            return "", [], 0.0
        alts = []
        best_conf = None
        for a in data.get("alternatives", []):
            t = (a.get("text") or "").strip()
            if t:
                alts.append(t)
                if best_conf is None:
                    best_conf = float(a.get("confidence", 0.0) or 0.0)
        top = (data.get("text") or "").strip()
        if top and top not in alts:
            alts.insert(0, top)
            if best_conf is None:
                best_conf = float(data.get("confidence", 0.0) or 0.0)
        best = alts[0] if alts else ""
        per_word = (best_conf / max(1, len(best.split()))) if best_conf is not None else 0.0
        return best, alts, per_word

    @staticmethod
    def _parse_partial(raw: str) -> str:
        try:
            data = json.loads(raw)
        except Exception:
            return ""
        if data.get("partial"):
            return data["partial"].strip()
        for a in data.get("alternatives", []):
            if a.get("partial"):
                return a["partial"].strip()
        return ""

    @staticmethod
    def _effective_min_conf(cfg: dict, text: str, mode: str) -> float:
        """Adaptive confidence gate: short phrases are noisier; command window is slightly stricter."""
        base = float(cfg.get("grammar_min_conf", 25.0) or 25.0)
        words = len([w for w in normalize_text(text).split() if w])
        # short utterances (1-2 words) get a small bump to avoid hallucinations
        if words <= 2:
            base += 4.0
        elif words >= 5:
            base -= 2.0
        if mode == "standby":
            base += 1.0
        return max(5.0, min(60.0, base))

    # ---- main loop ----

    def _run(self):
        logger.info("Listener thread started")
        backoff = 1.0
        while not self._stop_event.is_set():
            if self._pause_event.is_set():
                time.sleep(0.2)
                continue
            cfg = self._get_config()
            engine = (cfg.get("engine") or "vosk").lower().strip()
            try:
                if engine == "google":
                    self._run_google_loop(cfg)
                else:
                    self._run_vosk_loop(cfg)
                backoff = 1.0
            except Exception as e:
                if self._stop_event.is_set():
                    break
                logger.exception("Listener loop error")
                self._emit_error(f"Listener error: {e}")
                self._emit_status("Error - retrying...")
                slept = 0.0
                while slept < backoff and not self._stop_event.is_set():
                    time.sleep(0.2)
                    slept += 0.2
                backoff = min(backoff * 2, 10.0)
        logger.info("Listener thread stopped")

    def _config_changed(self, old_key: str, new_key: str, cfg: dict) -> bool:
        return old_key != new_key

    def _run_vosk_loop(self, cfg: dict):
        from vosk import KaldiRecognizer
        model_path = self._resolve_model_path(cfg)
        model = self._load_vosk_model(model_path)
        requested_device = self._resolve_device_index(cfg)
        device_index = requested_device
        fallback_note = None
        if requested_device == "missing":
            device_index = None
            fallback_note = f"Configured microphone not found; using system default. Pick your mic in Settings."
        samplerate = self._get_device_samplerate(device_index)
        mode = "capture" if self.is_capturing() else "standby"
        rec = self._make_recognizer(model, samplerate, cfg, mode)
        self._last_grammar_sig = grammar_signature(cfg)
        self._last_device_signature = self._device_signature()
        q_audio: "queue.Queue[bytes]" = queue.Queue(32)

        def callback(indata, frames, time_info, status):
            if status:
                logger.debug("Audio status: %s", status)
            try:
                q_audio.put_nowait(bytes(indata))
            except queue.Full:
                pass

        self._emit_status("Listening")
        if fallback_note:
            self._q.put(("error", fallback_note))
            logger.warning(fallback_note)
        self._q.put(("info", f"Vosk listening ({'grammar' if cfg.get('grammar_enabled', True) else 'free-form'}, device={device_index if device_index is not None else 'default'}, {samplerate} Hz)"))

        with sd.RawInputStream(samplerate=samplerate, blocksize=4000, device=device_index,
                               dtype="int16", channels=1, callback=callback):
            while not self._stop_event.is_set():
                if self._pause_event.is_set():
                    self._drain(q_audio)
                    time.sleep(0.2)
                    continue

                # Config / device / mode change detection
                new_cfg = self._get_config()
                new_capture = self.is_capturing()
                new_mode = "capture" if new_capture else ("command" if self._listening_for_command else "standby")
                new_device = self._resolve_device_index(new_cfg)
                sig = self._device_signature()
                signature_changed = (sig != self._last_device_signature)
                self._last_device_signature = sig

                # If selected mic disappeared/reappeared, restart to re-resolve (fallback/restoration)
                if new_device == "missing" and requested_device != "missing":
                    self._q.put(("info", "Selected microphone unavailable; switching to default..."))
                    return
                if requested_device == "missing" and new_device != "missing":
                    self._q.put(("info", "Preferred microphone is back; switching to it..."))
                    return

                # Grammar-relevant config changes (Workshop save, wake alias, threshold)
                # rebuild the recognizer in-place without closing the audio stream.
                new_grammar_sig = grammar_signature(new_cfg)
                grammar_changed = new_grammar_sig != getattr(self, "_last_grammar_sig", None)
                settings_changed = (new_cfg.get("engine") != "vosk"
                                    or new_device != requested_device
                                    or self._resolve_model_path(new_cfg) != model_path
                                    or signature_changed
                                    or grammar_changed)

                if settings_changed:
                    same_stream = (new_cfg.get("engine") == "vosk"
                                   and new_device == requested_device
                                   and self._resolve_model_path(new_cfg) == model_path
                                   and not signature_changed)
                    if same_stream:
                        rec = self._make_recognizer(model, samplerate, new_cfg, new_mode)
                        mode = new_mode
                        cfg = new_cfg
                        self._last_grammar_sig = new_grammar_sig
                        if grammar_changed:
                            logger.info("Grammar hot-reloaded from settings/Workshop changes")
                        continue
                    self._q.put(("info", "Audio/settings changed, restarting listener..."))
                    return

                # Mode switch only (standby <-> command <-> capture): rebuild recognizer in-place
                if new_mode != mode:
                    mode = new_mode
                    rec = self._make_recognizer(model, samplerate, new_cfg, mode)
                    logger.info("Recognizer mode -> %s", mode)

                self._tick_windows(new_cfg)
                try:
                    data = q_audio.get(timeout=0.3)
                except queue.Empty:
                    continue

                # RMS level for GUI meter + optional noise gate
                rms = 0.0
                try:
                    arr = np.frombuffer(data, dtype=np.int16)
                    rms = float(np.sqrt(np.mean(arr.astype(np.float64) ** 2))) / 32768.0
                    self._q.put(("level", min(1.0, rms * 6)))
                except Exception:
                    pass

                noise_gate_on = bool(new_cfg.get("noise_gate_enabled", False))
                gate_rms = float(new_cfg.get("noise_gate_rms", 0.012) or 0.012)
                if noise_gate_on and rms < gate_rms and not self._listening_for_command and not self._confirm_pending:
                    # Drop steady-silence frames to reduce grammar hallucinations; keep awake/confirm windows responsive.
                    continue

                if rec.AcceptWaveform(data):
                    text, alternatives, conf_per_word = self._parse_result(rec.Result())
                    if text:
                        # Reject low-confidence grammar hallucinations (random noise / background speech)
                        min_conf = self._effective_min_conf(new_cfg, text, mode)
                        if mode == "capture" or not new_cfg.get("grammar_enabled", True) or conf_per_word >= min_conf:
                            logger.debug("Accepted (conf=%.1f min=%.1f mode=%s): %s", conf_per_word, min_conf, mode, text)
                            self._handle_final(text, alternatives, new_cfg, conf_per_word)
                        else:
                            logger.debug("Grammar confidence rejected: %.1f < %.1f for '%s'", conf_per_word, min_conf, text)
                    self._partial_wake_fired = False
                elif new_cfg.get("partial_wake_word", True) and not new_capture:
                    partial = self._parse_partial(rec.PartialResult())
                    if partial:
                        self._handle_partial(partial, new_cfg)

    def _run_google_loop(self, cfg: dict):
        try:
            import speech_recognition as sr
        except Exception as e:
            raise RuntimeError("SpeechRecognition package missing; install it or select Vosk.") from e

        requested_device = self._resolve_device_index(cfg)
        device_index = None if requested_device == "missing" else requested_device
        samplerate = self._get_device_samplerate(device_index)
        recognizer = sr.Recognizer()
        recognizer.dynamic_energy_threshold = True
        recognizer.pause_threshold = 0.55
        q_audio: "queue.Queue[bytes]" = queue.Queue(32)

        def callback(indata, frames, time_info, status):
            try:
                q_audio.put_nowait(bytes(indata))
            except queue.Full:
                pass

        self._emit_status("Listening")
        if requested_device == "missing":
            self._q.put(("error", "Configured microphone not found; using system default. Pick your mic in Settings."))
        self._q.put(("info", f"Google Speech listening (device={device_index if device_index is not None else 'default'})"))
        buffer = bytearray()
        last_recog = time.time()
        min_bytes = samplerate * 2  # 1s

        with sd.RawInputStream(samplerate=samplerate, blocksize=4000, device=device_index,
                               dtype="int16", channels=1, callback=callback):
            while not self._stop_event.is_set():
                if self._pause_event.is_set():
                    self._drain(q_audio)
                    buffer.clear()
                    time.sleep(0.2)
                    continue
                new_cfg = self._get_config()
                self._tick_windows(new_cfg)
                if new_cfg.get("engine") != "google" or self._resolve_device_index(new_cfg) != device_index:
                    self._q.put(("info", "Audio/settings changed, restarting listener..."))
                    return
                try:
                    buffer.extend(q_audio.get(timeout=0.3))
                except queue.Empty:
                    pass
                now = time.time()
                if len(buffer) >= min_bytes and (now - last_recog >= 2.5 or len(buffer) > samplerate * 2 * 6):
                    audio_bytes = bytes(buffer)
                    buffer.clear()
                    last_recog = now
                    try:
                        audio = sr.AudioData(audio_bytes, samplerate, 2)
                        text = recognizer.recognize_google(audio)
                        if text:
                            self._handle_final(text.strip(), [text.strip()], new_cfg)
                    except sr.UnknownValueError:
                        pass
                    except sr.RequestError as e:
                        self._emit_error(f"Google Speech API error: {e}")
                        time.sleep(1.0)
                    except Exception as e:
                        logger.exception("Google recognition error")
                        self._emit_error(f"Recognition error: {e}")

    @staticmethod
    def _drain(q: "queue.Queue"):
        try:
            while True:
                q.get_nowait()
        except queue.Empty:
            pass

    def _tick_windows(self, cfg: dict):
        now = time.time()
        if self._listening_for_command and now > self._command_deadline:
            self._listening_for_command = False
            self._emit_status("Listening")
            self._q.put(("awake", False))
            self._q.put(("info", "Wake window timed out. Back to standby."))
        if self._confirm_pending and now > self._confirm_pending["deadline"]:
            self._confirm_pending = None
            self._emit_status("Listening")
            self._q.put(("info", "Confirmation timed out; command not executed."))

    # ---- recognition handling ----

    def _handle_partial(self, partial: str, cfg: dict):
        if not cfg.get("wake_word_enabled", True):
            return
        if self._listening_for_command or self._confirm_pending:
            return
        woke, _ = wake_word_in_text(partial, cfg.get("wake_word", "it's me"), cfg.get("wake_word_aliases", []))
        if woke and not self._partial_wake_fired:
            self._partial_wake_fired = True
            self._enter_command_window(cfg, early=True)

    def _handle_final(self, text: str, alternatives: list[str], cfg: dict, confidence: float = 0.0):
        # Workshop capture mode: forward everything, execute nothing
        if self.is_capturing():
            self._q.put(("capture", text, False, alternatives, confidence))
            return

        cleaned = " ".join(text.strip().split())
        if not cleaned:
            return
        self._q.put(("heard", cleaned))
        alts = [a for a in alternatives if a and a != cleaned]

        # Confirmation step for ambiguous destructive commands ("yes" / "no")
        if self._confirm_pending:
            norm = normalize_text(cleaned)
            if norm in ("yes", "yeah", "yep", "confirm", "okay", "ok", "do it"):
                pending = self._confirm_pending
                self._confirm_pending = None
                self._commit_command(cleaned, pending["cmd"], pending["match"], cfg, skip_confirm=True)
                return
            if norm in ("no", "nope", "cancel", "abort", "never mind"):
                self._confirm_pending = None
                self._emit_status("Listening")
                self._q.put(("info", "Confirmation denied; command cancelled."))
                return
            self._confirm_pending = None  # fall through to normal command matching

        now = time.time()
        cooldown = float(cfg.get("cooldown_seconds", 3.0))
        in_cooldown = (now - self._last_command_time) < cooldown
        wake_enabled = bool(cfg.get("wake_word_enabled", True))
        wake_word = cfg.get("wake_word", "it's me")
        aliases = cfg.get("wake_word_aliases", [])
        commands = cfg.get("commands", [])

        # Workshop trigger
        if normalize_text(cleaned) in ("new command", "create command", "teach new command"):
            self._q.put(("workshop", cleaned))
            return

        # If in the awake command window, treat utterance as command
        if self._listening_for_command:
            match = match_command_detailed(cleaned, commands, alts)
            if match:
                if in_cooldown and not self._is_cancel(match.command):
                    self._q.put(("info", "Cooldown active; command ignored."))
                    return
                self._listening_for_command = False
                self._q.put(("awake", False))
                self._commit_command(cleaned, match.command, match, cfg)
            else:
                self._q.put(("info", f"Heard '{cleaned}' but no matching command."))
            return

        if not wake_enabled:
            match = match_command_detailed(cleaned, commands, alts)
            if match:
                if in_cooldown and not self._is_cancel(match.command):
                    self._q.put(("info", "Cooldown active; command ignored."))
                    return
                self._commit_command(cleaned, match.command, match, cfg)
            return

        woke, remainder = wake_word_in_text(cleaned, wake_word, aliases)
        if woke:
            if remainder:
                match = match_command_detailed(remainder, commands, alts)
                if match:
                    if in_cooldown and not self._is_cancel(match.command):
                        self._q.put(("info", "Cooldown active; command ignored."))
                        return
                    self._commit_command(cleaned, match.command, match, cfg)
                    return
            self._enter_command_window(cfg)

    def _enter_command_window(self, cfg: dict, early: bool = False):
        self._listening_for_command = True
        self._command_deadline = time.time() + float(cfg.get("awake_window_seconds", 5.0))
        self._emit_status("Listening for command...")
        self._q.put(("awake", True))
        self._q.put(("info", "Wake word detected. Listening for command..." + (" (early)" if early else "")))

    def _commit_command(self, heard: str, cmd: dict, match, cfg: dict, skip_confirm: bool = False):
        action = (cmd.get("action") or "").lower()
        safety = (cmd.get("safety") or "auto").lower()
        destructive = (safety == "destructive" or (safety == "auto" and action in DESTRUCTIVE_ACTIONS))
        # Confirmation required for explicitly "confirm" commands, or ambiguous destructive auto-matches.
        needs_confirm = False
        if not skip_confirm:
            if safety == "confirm":
                needs_confirm = True
            elif destructive and match.tier in ("fuzzy", "intent") and match.score < 0.8:
                needs_confirm = True
        if needs_confirm:
            self._confirm_pending = {
                "cmd": cmd,
                "heard": heard,
                "match": match,
                "deadline": time.time() + 6.0,
            }
            self._emit_status("Confirm command...")
            self._q.put(("confirm", heard, cmd, match))
            return
        # Any explicit cancel/abort command should also clear a lingering confirmation
        if action == "abort_shutdown":
            self._confirm_pending = None
        self._last_command_time = time.time()
        self._q.put(("command", heard, cmd, match))

    @staticmethod
    def _is_cancel(cmd: dict) -> bool:
        return (cmd.get("action") or "").lower() == "abort_shutdown"
