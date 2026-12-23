import json
import logging
import queue
import threading
import time
from typing import Optional

import numpy as np
import sounddevice as sd

logger = logging.getLogger("voice_pc")

# Event types pushed to GUI queue:
# ("status", str)
# ("heard", str)                - raw recognized phrase
# ("command", str, dict)        - (heard_text, command_dict)
# ("error", str)
# ("level", float)              - mic level 0..1 (optional, not required)
# ("info", str)


class VoiceListener:
    def __init__(self, config: dict, event_queue: "queue.Queue", get_config_callable):
        """
        config: initial config dict
        event_queue: thread-safe queue for GUI events
        get_config_callable: function returning latest config dict (so settings changes apply)
        """
        self._initial_config = config
        self._q = event_queue
        self._get_config = get_config_callable
        self._stop_event = threading.Event()
        self._pause_event = threading.Event()  # when set, listening is paused/muted
        self._thread: Optional[threading.Thread] = None
        self._vosk_model = None
        self._vosk_model_path_loaded = None
        self._lock = threading.Lock()
        self._listening_for_command = False
        self._command_deadline = 0.0
        self._last_command_time = 0.0
        self._cooldown_seconds = 3.0
        self._awake_window_seconds = 5.0
        self._current_device = None
        self._current_engine = None
        self._samplerate = 16000

    def start(self):
        if self._thread and self._thread.is_alive():
            return
        self._stop_event.clear()
        self._thread = threading.Thread(target=self._run, daemon=True, name="voice-listener")
        self._thread.start()

    def stop(self):
        self._stop_event.set()
        # don't join aggressively; daemon thread will exit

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
        else:
            self.pause()
            return True

    def _emit_status(self, status: str):
        self._q.put(("status", status))

    def _emit_error(self, msg: str):
        self._q.put(("error", msg))

    def _emit_heard(self, text: str):
        self._q.put(("heard", text))

    def _load_vosk_model(self, model_path: str):
        if self._vosk_model is not None and self._vosk_model_path_loaded == model_path:
            return self._vosk_model
        from vosk import Model
        import os
        if not os.path.isdir(model_path):
            raise FileNotFoundError(
                f"Vosk model not found at '{model_path}'. Run setup.ps1 to download it, "
                f"or select the Google engine in Settings."
            )
        self._emit_status("Loading model...")
        model = Model(model_path)
        self._vosk_model = model
        self._vosk_model_path_loaded = model_path
        return model

    def _get_device_samplerate(self, device):
        try:
            if device is None:
                info = sd.query_devices(kind='input')
            else:
                info = sd.query_devices(device, kind='input')
            sr = int(info.get('default_samplerate', 16000))
            # Vosk works well with 16000; prefer 16000 if supported, else use device default
            return 16000 if sr >= 16000 else sr
        except Exception:
            return 16000

    def _resolve_device_index(self, config: dict):
        dev = config.get("microphone_device")
        if dev is None or dev == "" or dev == "default":
            return None
        # stored as "index:name" or just index
        try:
            if isinstance(dev, int):
                return dev
            if isinstance(dev, str) and ":" in dev:
                idx_str = dev.split(":", 1)[0].strip()
                return int(idx_str)
            return int(dev)
        except Exception:
            # try to find by name
            try:
                devices = sd.query_devices()
                for i, d in enumerate(devices):
                    if d.get('max_input_channels', 0) > 0 and str(dev).lower() in d.get('name', '').lower():
                        return i
            except Exception:
                pass
        return None

    def _run(self):
        logger.info("Listener thread started")
        backoff = 1.0
        while not self._stop_event.is_set():
            if self._pause_event.is_set():
                time.sleep(0.2)
                continue

            config = self._get_config()
            engine = (config.get("engine") or "vosk").lower().strip()
            device_index = self._resolve_device_index(config)

            try:
                if engine == "google":
                    self._run_google_loop(config, device_index)
                else:
                    self._run_vosk_loop(config, device_index)
                backoff = 1.0  # reset on clean exit
            except Exception as e:
                if self._stop_event.is_set():
                    break
                logger.exception("Listener loop error")
                self._emit_error(f"Listener error: {e}")
                self._emit_status("Error - retrying...")
                # sleep with backoff but stay responsive to stop/pause
                slept = 0.0
                while slept < backoff and not self._stop_event.is_set():
                    time.sleep(0.2)
                    slept += 0.2
                backoff = min(backoff * 2, 10.0)
        logger.info("Listener thread stopped")

    def _run_vosk_loop(self, config: dict, device_index):
        from vosk import KaldiRecognizer
        model_path = config.get("vosk_model_path") or "models/vosk-model-small-en-us-0.15"
        # Resolve relative to app dir (supports source and PyInstaller-frozen exe)
        import os
        import sys
        if not os.path.isabs(model_path):
            if getattr(sys, "frozen", False):
                base = os.path.dirname(os.path.abspath(sys.executable))
            else:
                base = os.path.dirname(os.path.abspath(__file__))
            model_path_resolved = os.path.join(base, model_path)
        else:
            model_path_resolved = model_path

        model = self._load_vosk_model(model_path_resolved)
        samplerate = self._get_device_samplerate(device_index)
        self._samplerate = samplerate

        rec = KaldiRecognizer(model, samplerate)
        rec.SetWords(False)

        q_audio: "queue.Queue[bytes]" = queue.Queue()

        def callback(indata, frames, time_info, status):
            if status:
                # status can include overflow/underflow warnings; log but don't spam GUI
                logger.debug("Audio status: %s", status)
            try:
                q_audio.put_nowait(bytes(indata))
            except queue.Full:
                pass

        self._emit_status("Listening")
        self._q.put(("info", f"Vosk listening (device={device_index if device_index is not None else 'default'}, {samplerate} Hz)"))

        blocksize = 4000  # ~0.25s at 16kHz
        with sd.RawInputStream(
            samplerate=samplerate,
            blocksize=blocksize,
            device=device_index,
            dtype="int16",
            channels=1,
            callback=callback,
        ):
            while not self._stop_event.is_set():
                if self._pause_event.is_set():
                    # drain audio while paused to avoid backlog
                    try:
                        while True:
                            q_audio.get_nowait()
                    except queue.Empty:
                        pass
                    time.sleep(0.2)
                    # reset recognizer state when resuming later
                    rec = KaldiRecognizer(model, samplerate)
                    continue

                # update status based on awake window
                self._tick_awake_window()

                try:
                    data = q_audio.get(timeout=0.5)
                except queue.Empty:
                    continue

                if rec.AcceptWaveform(data):
                    try:
                        result = json.loads(rec.Result())
                        text = (result.get("text") or "").strip()
                    except Exception:
                        text = ""
                    if text:
                        self._handle_recognized_text(text)
                else:
                    # partial results could be used for faster wake-word detection,
                    # but keep it simple and reliable; final results are enough.
                    pass

                # Check if config changed in ways that require restart of loop
                new_config = self._get_config()
                new_engine = (new_config.get("engine") or "vosk").lower().strip()
                new_device = self._resolve_device_index(new_config)
                new_model_path = new_config.get("vosk_model_path") or "models/vosk-model-small-en-us-0.15"
                if not os.path.isabs(new_model_path):
                    if getattr(sys, "frozen", False):
                        base = os.path.dirname(os.path.abspath(sys.executable))
                    else:
                        base = os.path.dirname(os.path.abspath(__file__))
                    new_model_path = os.path.join(base, new_model_path)
                if new_engine != "vosk" or new_device != device_index or new_model_path != model_path_resolved:
                    self._q.put(("info", "Audio settings changed, restarting listener..."))
                    return

    def _run_google_loop(self, config: dict, device_index):
        """
        Online recognition using SpeechRecognition + Google Web Speech API.
        Uses sounddevice to capture audio and feeds it to speech_recognition.
        """
        try:
            import speech_recognition as sr
        except Exception as e:
            raise RuntimeError(
                "SpeechRecognition package is not installed. Install it or switch to Vosk engine."
            ) from e

        recognizer = sr.Recognizer()
        recognizer.dynamic_energy_threshold = True
        recognizer.pause_threshold = 0.6
        recognizer.non_speaking_duration = 0.4

        samplerate = self._get_device_samplerate(device_index)
        self._samplerate = samplerate
        # SpeechRecognition expects PCM16 bytes
        q_audio: "queue.Queue[bytes]" = queue.Queue()

        def callback(indata, frames, time_info, status):
            if status:
                logger.debug("Audio status: %s", status)
            try:
                q_audio.put_nowait(bytes(indata))
            except queue.Full:
                pass

        self._emit_status("Listening")
        self._q.put(("info", f"Google Speech listening (device={device_index if device_index is not None else 'default'}, {samplerate} Hz)"))

        blocksize = 4000

        # We'll accumulate audio chunks and do periodic recognition.
        # This is a simple approach that avoids PyAudio while keeping dependencies light.
        buffer = bytearray()
        last_recog_time = time.time()
        recog_interval = 3.0  # seconds of audio per recognition attempt
        min_buffer_bytes = samplerate * 2 * 1  # ~1 second of int16 mono

        with sd.RawInputStream(
            samplerate=samplerate,
            blocksize=blocksize,
            device=device_index,
            dtype="int16",
            channels=1,
            callback=callback,
        ):
            while not self._stop_event.is_set():
                if self._pause_event.is_set():
                    try:
                        while True:
                            q_audio.get_nowait()
                    except queue.Empty:
                        pass
                    buffer.clear()
                    time.sleep(0.2)
                    continue

                self._tick_awake_window()

                try:
                    data = q_audio.get(timeout=0.5)
                    buffer.extend(data)
                except queue.Empty:
                    pass

                now = time.time()
                # Recognize when we have enough audio and interval elapsed, or when buffer is large
                if len(buffer) >= min_buffer_bytes and (now - last_recog_time >= recog_interval or len(buffer) > samplerate * 2 * 6):
                    audio_bytes = bytes(buffer)
                    buffer.clear()
                    last_recog_time = now
                    try:
                        audio_data = sr.AudioData(audio_bytes, samplerate, 2)
                        # Use Google Web Speech API (free/default key in SpeechRecognition)
                        text = recognizer.recognize_google(audio_data)
                        if text:
                            self._handle_recognized_text(text.strip())
                    except sr.UnknownValueError:
                        # no speech understood - normal
                        pass
                    except sr.RequestError as e:
                        self._emit_error(f"Google Speech API error: {e}")
                        logger.warning("Google speech request error: %s", e)
                        time.sleep(1.0)
                    except Exception as e:
                        logger.exception("Google recognition error")
                        self._emit_error(f"Recognition error: {e}")
                        time.sleep(0.5)

                # Check for config changes
                new_config = self._get_config()
                new_engine = (new_config.get("engine") or "vosk").lower().strip()
                new_device = self._resolve_device_index(new_config)
                if new_engine != "google" or new_device != device_index:
                    self._q.put(("info", "Audio settings changed, restarting listener..."))
                    return

    def _tick_awake_window(self):
        if self._listening_for_command:
            if time.time() > self._command_deadline:
                self._listening_for_command = False
                self._emit_status("Listening")
                self._q.put(("info", "Wake window timed out. Back to standby."))

    def _handle_recognized_text(self, text: str):
        if not text:
            return
        # Basic noise filtering
        cleaned = " ".join(text.strip().split())
        if not cleaned:
            return

        # Cooldown check (applies to command execution triggers, but we still log heard text)
        config = self._get_config()
        wake_enabled = bool(config.get("wake_word_enabled", True))
        wake_word = (config.get("wake_word") or "it's me").strip().lower()
        norm_text = cleaned.lower()

        self._emit_heard(cleaned)

        now = time.time()
        in_cooldown = (now - self._last_command_time) < self._cooldown_seconds

        # If we're in the "awake" window waiting for a command, treat this as command attempt
        if self._listening_for_command:
            # Allow "cancel/abort" even without wake word
            cmd = self._match_command(cleaned, config)
            if cmd:
                if in_cooldown and not self._is_cancel_command(cmd):
                    self._q.put(("info", "Cooldown active; command ignored."))
                    return
                self._listening_for_command = False
                self._last_command_time = now
                self._q.put(("command", cleaned, cmd))
            else:
                # no command matched; keep window open until timeout
                self._q.put(("info", f"Heard '{cleaned}' but no matching command."))
            return

        if not wake_enabled:
            # Continuous listening mode: every phrase is a potential command
            cmd = self._match_command(cleaned, config)
            if cmd:
                if in_cooldown and not self._is_cancel_command(cmd):
                    self._q.put(("info", "Cooldown active; command ignored."))
                    return
                self._last_command_time = now
                self._q.put(("command", cleaned, cmd))
            return

        # Wake word enabled mode
        if wake_word and wake_word in norm_text:
            # Extract remainder after wake word
            remainder = self._extract_after_wake_word(norm_text, wake_word)
            if remainder:
                # Single-sentence command: "it's me, shutdown my pc"
                cmd = self._match_command(remainder, config)
                if cmd:
                    if in_cooldown and not self._is_cancel_command(cmd):
                        self._q.put(("info", "Cooldown active; command ignored."))
                        return
                    self._last_command_time = now
                    self._q.put(("command", cleaned, cmd))
                    return
                else:
                    # Wake word heard but remainder didn't match; enter command window
                    self._enter_command_window()
                    self._q.put(("info", f"Wake word heard. Waiting for command... (heard: '{remainder}')"))
                    return
            else:
                # Two-step activation
                self._enter_command_window()
                return

        # No wake word detected; ignore in wake-word mode (but still logged as heard)
        return

    def _enter_command_window(self):
        self._listening_for_command = True
        self._command_deadline = time.time() + self._awake_window_seconds
        self._emit_status("Listening for command...")
        self._q.put(("awake", True))
        self._q.put(("info", "Wake word detected. Listening for command..."))

    def _extract_after_wake_word(self, norm_text: str, wake_word: str) -> str:
        # Remove the wake word and common separators
        idx = norm_text.find(wake_word)
        if idx == -1:
            return ""
        remainder = norm_text[idx + len(wake_word):].strip()
        # strip leading punctuation/ fillers
        for sep in [",", ":", "-", "please", "hey", " "]:
            remainder = remainder.strip()
            if sep in [",", ":", "-"]:
                if remainder.startswith(sep):
                    remainder = remainder[len(sep):].strip()
        # also remove leading "please"
        if remainder.startswith("please "):
            remainder = remainder[len("please "):].strip()
        return remainder.strip()

    def _match_command(self, text: str, config: dict):
        from commands import match_command
        commands = config.get("commands", [])
        return match_command(text, commands)

    def _is_cancel_command(self, cmd: dict) -> bool:
        return (cmd.get("action") or "").lower() == "abort_shutdown"
