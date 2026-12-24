import json
import logging
import os
import queue
import sys
import threading
import time
import tkinter as tk
from datetime import datetime
from tkinter import filedialog, messagebox

import customtkinter as ctk

from commands import ACTION_CATALOG, DESTRUCTIVE_ACTIONS, CommandExecutor, find_phrase_conflicts, match_command_detailed, normalize_text, phrase_similarity, preview_sequence
from config import app_dir, config_path, default_config, load_config, save_config

logger = logging.getLogger("voice_pc")

APP_NAME = "Voice PC Assistant"
MAX_LOG_ENTRIES = 200


def get_input_devices() -> list[dict]:
    devices = []
    try:
        import sounddevice as sd
        all_devs = sd.query_devices()
        hostapis = sd.query_hostapis()
        for i, d in enumerate(all_devs):
            if d.get("max_input_channels", 0) > 0:
                try:
                    hostapi = hostapis[d.get("hostapi", 0)].get("name", "")
                except Exception:
                    hostapi = ""
                devices.append({"index": i, "name": d.get("name", f"Device {i}"), "hostapi": hostapi})
    except Exception:
        logger.exception("Failed to query audio devices")
    return devices


def set_windows_startup(enabled: bool, app_name: str = "VoicePCAssistant"):
    if os.name != "nt":
        return False, "Startup setting is only supported on Windows"
    try:
        import winreg
        key_path = r"Software\Microsoft\Windows\CurrentVersion\Run"
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, key_path, 0, winreg.KEY_SET_VALUE) as key:
            if enabled:
                script = os.path.abspath(sys.argv[0])
                if script.lower().endswith(".py"):
                    pyw = os.path.join(os.path.dirname(sys.executable), "pythonw.exe")
                    exe = pyw if os.path.exists(pyw) else sys.executable
                    cmd = f'"{exe}" "{script}"'
                else:
                    cmd = f'"{script}"'
                winreg.SetValueEx(key, app_name, 0, winreg.REG_SZ, cmd)
            else:
                try:
                    winreg.DeleteValue(key, app_name)
                except FileNotFoundError:
                    pass
        return True, "Startup setting updated"
    except Exception as e:
        logger.exception("Failed to update startup setting")
        return False, str(e)


class CountdownDialog(ctk.CTkToplevel):
    def __init__(self, parent, action_name: str, seconds: int, cancel_callback, get_remaining_callback):
        super().__init__(parent)
        self.title("Confirm Action")
        self.geometry("440x230")
        self.resizable(False, False)
        self.attributes("-topmost", True)
        self.action_name = action_name
        self.cancel_callback = cancel_callback
        self.get_remaining_callback = get_remaining_callback
        self._closed = False

        self.grid_columnconfigure(0, weight=1)
        self.label = ctk.CTkLabel(self, text=f"{action_name.upper()} in {seconds}s", font=ctk.CTkFont(size=22, weight="bold"))
        self.label.grid(row=0, column=0, padx=20, pady=(22, 8))
        ctk.CTkLabel(self, text="Say 'cancel shutdown' or press Cancel to abort.", font=ctk.CTkFont(size=13)).grid(row=1, column=0, padx=20, pady=(0, 8))
        self.progress = ctk.CTkProgressBar(self, width=340)
        self.progress.grid(row=2, column=0, padx=20, pady=8)
        self._total = max(seconds, 1)
        self.progress.set(1.0)
        frame = ctk.CTkFrame(self, fg_color="transparent")
        frame.grid(row=3, column=0, padx=20, pady=(8, 18))
        ctk.CTkButton(frame, text="Cancel", fg_color="#c0392b", hover_color="#a93226", command=self._on_cancel, width=140).grid(row=0, column=0, padx=8)
        ctk.CTkButton(frame, text="Wait / Keep Countdown", command=self._close, width=180).grid(row=0, column=1, padx=8)
        self.protocol("WM_DELETE_WINDOW", self._on_cancel)
        self._tick()

    def _tick(self):
        if self._closed:
            return
        try:
            remaining = int(self.get_remaining_callback())
        except Exception:
            remaining = 0
        if remaining <= 0:
            self._close()
            return
        self.label.configure(text=f"{self.action_name.upper()} in {remaining}s")
        self.progress.set(max(0.0, min(1.0, remaining / self._total)))
        self.after(200, self._tick)

    def _on_cancel(self):
        try:
            self.cancel_callback()
        except Exception:
            pass
        self._close()

    def _close(self):
        if self._closed:
            return
        self._closed = True
        try:
            self.destroy()
        except Exception:
            pass


class ConfirmDialog(ctk.CTkToplevel):
    """Non-blocking spoken/GUI confirmation (does not stop Tk event polling)."""

    def __init__(self, parent, label: str, score: float, seconds: int, on_response):
        super().__init__(parent)
        self.title("Confirm voice command")
        self.geometry("460x210")
        self.resizable(False, False)
        self.attributes("-topmost", True)
        self.on_response = on_response
        self._resolved = False
        self._deadline = time.time() + seconds
        self._total = max(seconds, 1)

        self.grid_columnconfigure(0, weight=1)
        self.title_lbl = ctk.CTkLabel(self, text=f"Did you say '{label}'?",
                                      font=ctk.CTkFont(size=17, weight="bold"))
        self.title_lbl.grid(row=0, column=0, padx=20, pady=(20, 6))
        ctk.CTkLabel(self, text=f"Match score {score:.2f} — say 'yes' or 'no', or click below.",
                     text_color="#aaaaaa").grid(row=1, column=0, padx=20, pady=(0, 10))
        self.progress = ctk.CTkProgressBar(self, width=360)
        self.progress.grid(row=2, column=0, padx=20, pady=8)
        self.progress.set(1.0)
        btns = ctk.CTkFrame(self, fg_color="transparent")
        btns.grid(row=3, column=0, padx=20, pady=(8, 18))
        ctk.CTkButton(btns, text="Yes, execute", fg_color="#2ecc71", text_color="#111111", width=140,
                      command=lambda: self._finish(True)).grid(row=0, column=0, padx=8)
        ctk.CTkButton(btns, text="No, cancel", fg_color="#c0392b", width=140,
                      command=lambda: self._finish(False)).grid(row=0, column=1, padx=8)
        self.protocol("WM_DELETE_WINDOW", lambda: self._finish(False))
        self._tick()

    def _tick(self):
        if self._resolved:
            return
        remaining = max(0.0, self._deadline - time.time())
        self.progress.set(remaining / self._total)
        if remaining <= 0:
            self._finish(False)
            return
        self.after(100, self._tick)

    def _finish(self, approved: bool):
        if self._resolved:
            return
        self._resolved = True
        try:
            self.on_response(approved)
        finally:
            try:
                self.destroy()
            except Exception:
                pass


class MicTestDialog(ctk.CTkToplevel):
    """3-second live mic calibration: RMS/peak readout + suggested noise gate threshold."""

    def __init__(self, parent, device_value):
        super().__init__(parent)
        self.title("Test Microphone")
        self.geometry("460x260")
        self.resizable(False, False)
        self.attributes("-topmost", True)
        self.grid_columnconfigure(0, weight=1)
        self._stop = threading.Event()
        self.suggested_rms = 0.012

        ctk.CTkLabel(self, text="Speak normally for 3 seconds, then stay quiet for 1 second",
                     font=ctk.CTkFont(size=13, weight="bold")).grid(row=0, column=0, padx=20, pady=(18, 8))
        self.bar = ctk.CTkProgressBar(self, width=380, height=14)
        self.bar.set(0)
        self.bar.grid(row=1, column=0, padx=20, pady=8)
        self.readout = ctk.CTkLabel(self, text="Listening...", font=ctk.CTkFont(family="Consolas", size=12),
                                    justify="left", anchor="w")
        self.readout.grid(row=2, column=0, padx=20, pady=(8, 4), sticky="ew")
        self.result = ctk.CTkLabel(self, text="", text_color="#8fd18f", justify="left", wraplength=400)
        self.result.grid(row=3, column=0, padx=20, pady=(4, 8), sticky="ew")
        btns = ctk.CTkFrame(self, fg_color="transparent")
        btns.grid(row=4, column=0, padx=20, pady=(4, 18))
        self.apply_btn = ctk.CTkButton(btns, text="Apply threshold", fg_color="#2ecc71", text_color="#111111",
                                       command=self._apply, state="disabled")
        self.apply_btn.grid(row=0, column=0, padx=(0, 8))
        ctk.CTkButton(btns, text="Close", fg_color="#555555", command=self._close).grid(row=0, column=1, padx=8)
        self.protocol("WM_DELETE_WINDOW", self._close)
        threading.Thread(target=lambda: self._sample(device_value), daemon=True, name="mic-calibration").start()

    def _sample(self, device_value):
        import numpy as np
        import sounddevice as sd
        idx = None
        if device_value and device_value != "default":
            try:
                idx = int(str(device_value).split(":", 1)[0].strip())
            except Exception:
                idx = None
        sr = 16000
        try:
            info = sd.query_devices(kind="input") if idx is None else sd.query_devices(idx, kind="input")
            sr = 16000 if int(info.get("default_samplerate", 16000)) >= 16000 else int(info.get("default_samplerate", 16000))
        except Exception:
            pass

        q = queue.Queue(64)
        def cb(indata, frames, time_info, status):
            try:
                q.put_nowait(bytes(indata))
            except queue.Full:
                pass
        rms_samples, peaks = [], []
        try:
            with sd.RawInputStream(samplerate=sr, blocksize=2000, device=idx, dtype="int16", channels=1, callback=cb):
                end_time = time.time() + 3.0
                while time.time() < end_time and not self._stop.is_set():
                    try:
                        chunk = q.get(timeout=0.15)
                    except queue.Empty:
                        continue
                    arr = np.frombuffer(chunk, dtype=np.int16)
                    rms = float(np.sqrt(np.mean(arr.astype(np.float64) ** 2))) / 32768.0
                    peak = float(np.max(np.abs(arr.astype(np.float64)))) / 32768.0
                    rms_samples.append(rms)
                    peaks.append(peak)
                    self.after(0, lambda r=rms, pk=peak: (self.bar.set(min(1.0, r * 8)),
                                                          self.readout.configure(text=f"Live RMS: {r:.4f}   Peak: {pk:.4f}")))
        except Exception as e:
            self.after(0, lambda: self.result.configure(text=f"Microphone error: {e}", text_color="#e67e73"))
            return
        if not rms_samples:
            self.after(0, lambda: self.result.configure(text="No audio captured. Check mic permissions.", text_color="#e67e73"))
            return
        baseline = sorted(rms_samples)[max(0, int(len(rms_samples) * 0.2))]
        peak_val = max(peaks)
        silence = sum(1 for r in rms_samples if r < 0.005) / len(rms_samples)
        self.suggested_rms = max(0.003, min(0.08, round(baseline * 2.0, 4)))
        advice = "Good input level." if peak_val >= 0.08 else "Quiet mic - speak closer or raise Windows mic gain."
        if silence > 0.75:
            advice += " Mostly silence detected."
        msg = (f"Peak: {peak_val:.3f}  |  Baseline RMS: {baseline:.4f}  |  Silence: {silence * 100:.0f}%\n"
               f"{advice}  Suggested noise gate: {self.suggested_rms:.4f}")
        self.after(0, lambda: (self.result.configure(text=msg),
                               self.apply_btn.configure(state="normal"),
                               self.bar.set(0)))

    def _apply(self):
        self.master.noise_gate_entry.delete(0, "end")
        self.master.noise_gate_entry.insert(0, f"{self.suggested_rms:.4f}")
        self.master.noise_gate_var.set(True)
        self.master._set_settings_status(f"Mic calibration applied: gate {self.suggested_rms:.4f}. Click Save Settings.")
        self._close()

    def _close(self):
        self._stop.set()
        self.destroy()


class AppGUI(ctk.CTk):
    def __init__(self, config: dict, event_queue: "queue.Queue", executor: CommandExecutor, listener,
                 on_quit_app, on_toggle_mute, on_manual_command, on_capture_toggle,
                 on_confirm_response=None, on_status_change=None):
        super().__init__()
        self.config = config
        self.event_queue = event_queue
        self.executor = executor
        self.listener = listener
        self.on_quit_app = on_quit_app
        self.on_toggle_mute = on_toggle_mute
        self.on_manual_command = on_manual_command
        self.on_capture_toggle = on_capture_toggle
        self.on_confirm_response = on_confirm_response or (lambda approved: None)
        self.on_status_change = on_status_change or (lambda status: None)
        self._confirm_dialog: ConfirmDialog | None = None

        self.title(f"{APP_NAME} v3.0")
        self.geometry("1040x740")
        self.minsize(900, 640)
        ctk.set_appearance_mode("dark")
        ctk.set_default_color_theme("blue")
        try:
            ctk.set_widget_scaling(1.1)
            ctk.set_window_scaling(1.1)
        except Exception:
            pass

        self._log_entries: list[tuple[str, str, str]] = []  # (category, heard, action)
        self._quitting = False
        self._log_filter = "All"
        self._capturing = False
        self._workshop_takes: list[str] = []
        self._workshop_take_conf: dict[str, float] = {}
        self._workshop_rejected: set[str] = set()
        self._workshop_alternatives: list[str] = []
        self._workshop_editing_index: int | None = None

        self._build_ui()
        self._load_config_into_ui()
        self._refresh_commands_list()
        self._poll_events()
        self.protocol("WM_DELETE_WINDOW", self.on_close_window)

    # ---------- UI construction ----------

    def _build_ui(self):
        self.grid_columnconfigure(0, weight=1)
        self.grid_rowconfigure(1, weight=1)

        top = ctk.CTkFrame(self)
        top.grid(row=0, column=0, padx=16, pady=(16, 8), sticky="ew")
        top.grid_columnconfigure(1, weight=1)
        ctk.CTkLabel(top, text=APP_NAME, font=ctk.CTkFont(size=24, weight="bold")).grid(row=0, column=0, padx=16, pady=12, sticky="w")

        self.status_badge = ctk.CTkLabel(top, text="Starting...", font=ctk.CTkFont(size=14, weight="bold"),
                                         corner_radius=8, fg_color="#555555", padx=12, pady=6)
        self.status_badge.grid(row=0, column=1, padx=16, pady=12, sticky="w")

        self.level_bar = ctk.CTkProgressBar(top, width=110, height=8)
        self.level_bar.set(0)
        self.level_bar.grid(row=0, column=2, padx=6, pady=12)

        self.mute_btn = ctk.CTkButton(top, text="Mute Mic", width=110, command=self._on_mute_button)
        self.mute_btn.grid(row=0, column=3, padx=6, pady=12)
        self.hide_btn = ctk.CTkButton(top, text="Minimize to Tray", width=145, fg_color="#444444", command=self.hide_to_tray)
        self.hide_btn.grid(row=0, column=4, padx=(6, 16), pady=12)

        self.tabs = ctk.CTkTabview(self)
        self.tabs.grid(row=1, column=0, padx=16, pady=(0, 16), sticky="nsew")
        for name in ("Dashboard", "Workshop", "Commands", "Settings"):
            self.tabs.add(name)

        self._build_dashboard_tab()
        self._build_workshop_tab()
        self._build_commands_tab()
        self._build_settings_tab()

    def _build_dashboard_tab(self):
        tab = self.tabs.tab("Dashboard")
        tab.grid_columnconfigure(0, weight=1)
        tab.grid_rowconfigure(3, weight=1)

        ctk.CTkLabel(tab, text="Live voice command log — say your wake word, then a command (or both in one sentence).",
                     text_color="#bbbbbb").grid(row=0, column=0, padx=12, pady=(12, 6), sticky="w")

        test_frame = ctk.CTkFrame(tab)
        test_frame.grid(row=1, column=0, padx=12, pady=(0, 8), sticky="ew")
        test_frame.grid_columnconfigure(1, weight=1)
        ctk.CTkLabel(test_frame, text="Test phrase:").grid(row=0, column=0, padx=10, pady=10, sticky="w")
        self.test_entry = ctk.CTkEntry(test_frame, placeholder_text="Type a phrase to test matching (e.g. 'it's me shutdown my pc')")
        self.test_entry.grid(row=0, column=1, padx=10, pady=10, sticky="ew")
        self.test_entry.bind("<Return>", lambda e: self._on_test_command())
        ctk.CTkButton(test_frame, text="Dry Run", width=95, command=self._on_test_command).grid(row=0, column=2, padx=10, pady=10)
        ctk.CTkButton(test_frame, text="Execute", width=95, fg_color="#2874a6", command=lambda: self._on_test_command(execute=True)).grid(row=0, column=3, pady=10)

        filt = ctk.CTkFrame(tab, fg_color="transparent")
        filt.grid(row=2, column=0, padx=12, pady=(0, 8), sticky="ew")
        self.filter_var = ctk.StringVar(value="All")
        ctk.CTkOptionMenu(filt, variable=self.filter_var, values=["All", "Heard", "Commands", "System", "Errors"],
                          width=140, command=lambda v: self._render_log()).grid(row=0, column=0, padx=(0, 8))
        self.search_entry = ctk.CTkEntry(filt, placeholder_text="Search log...")
        self.search_entry.grid(row=0, column=1, padx=8, sticky="ew")
        self.search_entry.bind("<KeyRelease>", lambda e: self._render_log())
        filt.grid_columnconfigure(1, weight=1)
        self.last_heard_label = ctk.CTkLabel(filt, text="Last heard: (none)", text_color="#aaaaaa")
        self.last_heard_label.grid(row=0, column=2, padx=8)
        ctk.CTkButton(filt, text="Copy Log", width=85, fg_color="#555555", command=self._copy_log).grid(row=0, column=3, padx=6)
        ctk.CTkButton(filt, text="Clear", width=70, fg_color="#555555", command=self._clear_log).grid(row=0, column=4, padx=6)
        ctk.CTkButton(filt, text="Cancel Action", width=130, fg_color="#c0392b", hover_color="#a93226",
                      command=self._cancel_pending).grid(row=0, column=5, padx=(6, 0))

        self.log_box = ctk.CTkTextbox(tab, wrap="word", font=ctk.CTkFont(family="Consolas", size=12))
        self.log_box.grid(row=3, column=0, padx=12, pady=(0, 12), sticky="nsew")
        self.log_box.configure(state="disabled")

    # ---------- Workshop ----------

    def _build_workshop_tab(self):
        tab = self.tabs.tab("Workshop")
        tab.grid_columnconfigure(0, weight=1)
        tab.grid_columnconfigure(1, weight=1)
        tab.grid_rowconfigure(1, weight=1)

        header = ctk.CTkFrame(tab)
        header.grid(row=0, column=0, columnspan=2, padx=12, pady=(12, 8), sticky="ew")
        ctk.CTkLabel(header, text="Command Creating Workshop",
                     font=ctk.CTkFont(size=18, weight="bold")).grid(row=0, column=0, padx=12, pady=(10, 2), sticky="w")
        ctk.CTkLabel(header, text="1) Record or type phrases  →  2) Pick an action  →  3) Dry-run test  →  4) Save",
                     text_color="#9ad0ff").grid(row=1, column=0, padx=12, pady=(0, 10), sticky="w")
        ctk.CTkButton(header, text="Import Pack", width=110, fg_color="#555555", command=self._import_pack).grid(row=0, column=1, padx=6, pady=6)
        ctk.CTkButton(header, text="Export Pack", width=110, fg_color="#555555", command=self._export_pack).grid(row=0, column=2, padx=6, pady=6)
        header.grid_columnconfigure(0, weight=1)

        # Left column: phrase capture
        left = ctk.CTkFrame(tab)
        left.grid(row=1, column=0, padx=(12, 6), pady=(0, 12), sticky="nsew")
        left.grid_columnconfigure(0, weight=1)
        left.grid_rowconfigure(3, weight=1)

        ctk.CTkLabel(left, text="STEP 1 — Spoken Phrases", font=ctk.CTkFont(size=14, weight="bold")).grid(row=0, column=0, padx=12, pady=(12, 4), sticky="w")
        self.record_btn = ctk.CTkButton(left, text="● Start Recording Phrase", fg_color="#c0392b", hover_color="#a93226", command=self._toggle_capture)
        self.record_btn.grid(row=1, column=0, padx=12, pady=4, sticky="ew")
        ctk.CTkLabel(left, text="Live transcript (partial + takes):", text_color="#aaaaaa").grid(row=2, column=0, padx=12, pady=(8, 2), sticky="w")

        self.capture_box = ctk.CTkTextbox(left, height=130, font=ctk.CTkFont(family="Consolas", size=11))
        self.capture_box.grid(row=3, column=0, padx=12, pady=(0, 6), sticky="nsew")
        self.capture_box.configure(state="disabled")

        ctk.CTkLabel(left, text="Captured takes (auto-merged; accept/skip each):", text_color="#aaaaaa").grid(row=4, column=0, padx=12, pady=(4, 2), sticky="w")
        self.takes_frame = ctk.CTkScrollableFrame(left, height=86, orientation="horizontal")
        self.takes_frame.grid(row=5, column=0, padx=12, pady=(0, 6), sticky="ew")

        ctk.CTkLabel(left, text="Alternative interpretations (click to add as phrase):", text_color="#aaaaaa").grid(row=6, column=0, padx=12, pady=(4, 2), sticky="w")
        self.alt_frame = ctk.CTkScrollableFrame(left, height=54, orientation="horizontal")
        self.alt_frame.grid(row=7, column=0, padx=12, pady=(0, 6), sticky="ew")

        ctk.CTkLabel(left, text="Phrase variants (one per line):", text_color="#aaaaaa").grid(row=8, column=0, padx=12, pady=(4, 2), sticky="w")
        self.ws_phrases = ctk.CTkTextbox(left, height=110, font=ctk.CTkFont(family="Consolas", size=11))
        self.ws_phrases.grid(row=9, column=0, padx=12, pady=(0, 10), sticky="ew")

        # Right column: action + test + save
        right = ctk.CTkFrame(tab)
        right.grid(row=1, column=1, padx=(6, 12), pady=(0, 12), sticky="nsew")
        right.grid_columnconfigure(1, weight=1)

        ctk.CTkLabel(right, text="STEP 2 — Action", font=ctk.CTkFont(size=14, weight="bold")).grid(row=0, column=0, columnspan=2, padx=12, pady=(12, 4), sticky="w")

        ctk.CTkLabel(right, text="Command label:").grid(row=1, column=0, padx=12, pady=6, sticky="w")
        self.ws_label = ctk.CTkEntry(right)
        self.ws_label.grid(row=1, column=1, padx=12, pady=6, sticky="ew")

        ctk.CTkLabel(right, text="Action type:").grid(row=2, column=0, padx=12, pady=6, sticky="w")
        self.ws_action_var = ctk.StringVar(value="open_app")
        self.ws_action_menu = ctk.CTkOptionMenu(right, variable=self.ws_action_var, values=[a["action"] for a in ACTION_CATALOG],
                                                command=lambda v: self._render_ws_params())
        self.ws_action_menu.grid(row=2, column=1, padx=12, pady=6, sticky="ew")

        self.ws_params_frame = ctk.CTkFrame(right, fg_color="transparent")
        self.ws_params_frame.grid(row=3, column=0, columnspan=2, padx=12, pady=(2, 4), sticky="ew")
        self.ws_params_frame.grid_columnconfigure(1, weight=1)
        self._ws_param_entries = {}
        self._render_ws_params()

        ctk.CTkLabel(right, text="Safety:").grid(row=4, column=0, padx=12, pady=6, sticky="w")
        self.ws_safety_var = ctk.StringVar(value="auto")
        ctk.CTkOptionMenu(right, variable=self.ws_safety_var, values=["auto", "none", "destructive", "confirm"], width=160).grid(row=4, column=1, padx=12, pady=6, sticky="w")

        ctk.CTkLabel(right, text="Min confidence (0-1):").grid(row=5, column=0, padx=12, pady=6, sticky="w")
        self.ws_conf = ctk.CTkEntry(right, width=120)
        self.ws_conf.insert(0, "0.0")
        self.ws_conf.grid(row=5, column=1, padx=12, pady=6, sticky="w")

        ctk.CTkLabel(right, text="STEP 3 — Test", font=ctk.CTkFont(size=14, weight="bold")).grid(row=6, column=0, columnspan=2, padx=12, pady=(14, 4), sticky="w")
        test_btns = ctk.CTkFrame(right, fg_color="transparent")
        test_btns.grid(row=7, column=0, columnspan=2, padx=12, pady=(0, 6), sticky="ew")
        ctk.CTkButton(test_btns, text="Dry-Run Recognition", command=self._ws_dry_run).grid(row=0, column=0, padx=(0, 6))
        ctk.CTkButton(test_btns, text="Replay All", fg_color="#8e44ad", command=self._ws_replay_all).grid(row=0, column=1, padx=6)
        ctk.CTkButton(test_btns, text="Test Action Now", fg_color="#2874a6", command=self._ws_test_action).grid(row=0, column=2, padx=6)
        ctk.CTkButton(test_btns, text="Preview Macro", width=110, fg_color="#16a085", command=self._ws_preview_macro).grid(row=0, column=3, padx=6)
        self.ws_test_result = ctk.CTkLabel(right, text="No test run yet.", wraplength=440, justify="left", text_color="#cccccc")
        self.ws_test_result.grid(row=8, column=0, columnspan=2, padx=12, pady=(0, 8), sticky="w")

        ctk.CTkLabel(right, text="STEP 4 — Save", font=ctk.CTkFont(size=14, weight="bold")).grid(row=9, column=0, columnspan=2, padx=12, pady=(8, 4), sticky="w")
        save_btns = ctk.CTkFrame(right, fg_color="transparent")
        save_btns.grid(row=10, column=0, columnspan=2, padx=12, pady=(0, 12), sticky="ew")
        ctk.CTkButton(save_btns, text="Save Command", fg_color="#2ecc71", text_color="#111111", command=self._ws_save).grid(row=0, column=0, padx=(0, 8))
        ctk.CTkButton(save_btns, text="Clear / New", fg_color="#555555", command=self._ws_clear).grid(row=0, column=1, padx=8)
        ctk.CTkButton(save_btns, text="Delete Editing", fg_color="#b03a2e", command=self._ws_delete_editing).grid(row=0, column=2, padx=8)

    def _render_ws_params(self):
        for child in self.ws_params_frame.winfo_children():
            child.destroy()
        self._ws_param_entries = {}
        action = self.ws_action_var.get()
        spec = next((a for a in ACTION_CATALOG if a["action"] == action), None)
        params = spec["params"] if spec else []
        for row, p in enumerate(params):
            ctk.CTkLabel(self.ws_params_frame, text=p["label"] + ":").grid(row=row, column=0, padx=12, pady=4, sticky="w")
            entry = ctk.CTkEntry(self.ws_params_frame)
            entry.insert(0, p["default"])
            entry.grid(row=row, column=1, padx=12, pady=4, sticky="ew")
            self._ws_param_entries[p["key"]] = entry
        if not params:
            ctk.CTkLabel(self.ws_params_frame, text="(no parameters required)", text_color="#888888").grid(row=0, column=0, padx=12, pady=2, sticky="w")

    def _toggle_capture(self):
        self._capturing = self.on_capture_toggle()
        if self._capturing:
            self.record_btn.configure(text="■ Stop Recording", fg_color="#f1c40f", text_color="#111111")
            self._append_capture("● Recording... speak your phrase clearly (2-3 takes recommended)\n")
        else:
            self.record_btn.configure(text="● Start Recording Phrase", fg_color="#c0392b", text_color="#111111")
            self._append_capture("■ Recording stopped\n")

    def _append_capture(self, text: str, tag: str = "final"):
        self.capture_box.configure(state="normal")
        self.capture_box.insert("end", text)
        self.capture_box.see("end")
        self.capture_box.configure(state="disabled")

    def _show_alternatives(self, alts: list[str]):
        for child in self.alt_frame.winfo_children():
            child.destroy()
        for alt in alts[:8]:
            btn = ctk.CTkButton(self.alt_frame, text=alt[:36], width=min(240, max(90, len(alt) * 7 + 20)),
                                command=lambda a=alt: self._add_phrase_variant(a))
            btn.pack(side="left", padx=4, pady=4)

    def _add_phrase_variant(self, phrase: str):
        phrase = " ".join(phrase.strip().lower().split())
        if not phrase:
            return
        cur = [p.strip() for p in self.ws_phrases.get("1.0", "end").splitlines() if p.strip()]
        if phrase not in cur:
            cur.append(phrase)
            self.ws_phrases.delete("1.0", "end")
            self.ws_phrases.insert("1.0", "\n".join(cur))
            self.ws_test_result.configure(text=f"Added phrase variant: '{phrase}'", text_color="#8fd18f")

    def _add_take(self, text: str, confidence: float = 0.0):
        """Auto-merge unique spoken takes into phrase variants, with per-take accept/reject."""
        norm = " ".join((text or "").strip().lower().split())
        if not norm or norm in self._workshop_rejected:
            return
        self._workshop_take_conf[norm] = float(confidence or 0.0)
        self._append_capture(f"  [take {len(self._workshop_takes) + 1}] {text}"
                             + (f" (conf {confidence:.0f})" if confidence else "") + "\n")
        if norm not in self._workshop_takes:
            self._workshop_takes.append(norm)
            self._add_phrase_variant(norm)
        self._refresh_takes_panel()

    def _remove_take(self, text: str):
        norm = " ".join((text or "").strip().lower().split())
        self._workshop_rejected.add(norm)
        if norm in self._workshop_takes:
            self._workshop_takes.remove(norm)
        # remove from phrase variants textbox if present
        cur = [p.strip() for p in self.ws_phrases.get("1.0", "end").splitlines() if p.strip()]
        kept = [p for p in cur if p.lower() != norm]
        if kept != cur:
            self.ws_phrases.delete("1.0", "end")
            self.ws_phrases.insert("1.0", "\n".join(kept))
        self._refresh_takes_panel()
        self.ws_test_result.configure(text=f"Rejected take: '{text}'", text_color="#e67e22")

    def _refresh_takes_panel(self):
        for child in self.takes_frame.winfo_children():
            child.destroy()
        first = self._workshop_takes[0] if self._workshop_takes else ""
        for idx, take in enumerate(self._workshop_takes, 1):
            conf = self._workshop_take_conf.get(take, 0.0)
            sim = phrase_similarity(first, take) if first else 0.0
            chip = ctk.CTkFrame(self.takes_frame, fg_color="#2b3138")
            chip.pack(side="left", padx=4, pady=4)
            meta = f"#{idx}"
            if conf:
                meta += f" conf:{conf:.0f}"
            if idx > 1:
                meta += f" sim:{sim:.0%}"
            ctk.CTkLabel(chip, text=f"{meta}\n{take[:28]}", font=ctk.CTkFont(size=10),
                         justify="left", anchor="w").pack(side="left", padx=(8, 4), pady=4)
            ctk.CTkButton(chip, text="x", width=24, fg_color="#b03a2e",
                          command=lambda x=take: self._remove_take(x)).pack(side="left", padx=(0, 6))

    def _ws_replay_all(self):
        """Replay all current phrase variants against ALL commands to spot hijacking."""
        cmd = self._ws_collect()
        if not cmd:
            return
        phrases = [" ".join(p.strip().lower().split()) for p in self.ws_phrases.get("1.0", "end").splitlines() if p.strip()]
        other_cmds = [c for i, c in enumerate(self.config.get("commands", []))
                      if not (self._workshop_editing_index is not None and i == self._workshop_editing_index)]
        lines, bad = [], 0
        for phrase in phrases[:12]:
            winner = match_command_detailed(phrase, other_cmds)
            if winner:
                lines.append(f"'{phrase}' → hijacked by '{winner.command['label']}' ({winner.tier} {winner.score:.2f})")
                bad += 1
            else:
                lines.append(f"'{phrase}' → clear (no conflict)")
        if len(phrases) > 12:
            lines.append(f"... {len(phrases) - 12} more phrases not shown")
        self.ws_test_result.configure(text="\n".join(lines) if lines else "No phrases to replay.",
                                      text_color="#e67e73" if bad else "#8fd18f")

    def _ws_collect(self) -> dict | None:
        label = self.ws_label.get().strip()
        action = self.ws_action_var.get()
        phrases = [" ".join(p.strip().lower().split()) for p in self.ws_phrases.get("1.0", "end").splitlines() if p.strip()]
        if not label:
            label = next((a["label"] for a in ACTION_CATALOG if a["action"] == action), action)
        if not phrases:
            messagebox.showwarning("Missing phrases", "Record a phrase or type at least one phrase variant.", parent=self)
            return None
        params = {k: e.get().strip() for k, e in self._ws_param_entries.items()}
        try:
            min_conf = max(0.0, min(1.0, float(self.ws_conf.get().strip() or "0")))
        except ValueError:
            messagebox.showerror("Invalid confidence", "Min confidence must be a number between 0 and 1.", parent=self)
            return None
        result = {
            "label": label,
            "action": action,
            "phrases": phrases,
            "params": params,
            "enabled": True,
            "safety": self.ws_safety_var.get(),
            "min_confidence": min_conf,
        }
        if self._workshop_editing_index is not None:
            result["created_at"] = self.config["commands"][self._workshop_editing_index].get("created_at")
        return result

    def _ws_dry_run(self):
        cmd = self._ws_collect()
        if not cmd:
            return
        test_texts = self._workshop_takes[-3:] if self._workshop_takes else cmd["phrases"]
        results = []
        for t in test_texts:
            m = match_command_detailed(t, [cmd])
            if m:
                results.append(f"'{t}' → {m.tier} ({m.score:.2f}) → {cmd['action']}")
            else:
                results.append(f"'{t}' → NO MATCH (try adding this phrase or lowering min confidence)")
        self.ws_test_result.configure(text="\n".join(results), text_color="#8fd18f" if all("NO MATCH" not in r for r in results) else "#e67e73")

    def _ws_preview_macro(self):
        cmd = self._ws_collect()
        if not cmd:
            return
        if cmd["action"] != "sequence":
            self.ws_test_result.configure(text="Macro preview applies to the 'sequence' action.", text_color="#e67e22")
            return
        lines = preview_sequence((cmd.get("params") or {}).get("steps", ""))
        lines.insert(0, "Macro dry-run (variables expanded, nothing executed):")
        self.ws_test_result.configure(text="\n".join(lines), text_color="#8fd18f")

    def _ws_test_action(self):
        cmd = self._ws_collect()
        if not cmd:
            return
        if not messagebox.askyesno("Test action", f"Execute action '{cmd['action']}' now?", parent=self):
            return
        self.on_manual_command(cmd["phrases"][0], cmd=cmd, from_listener=False)

    def _ws_save(self):
        cmd = self._ws_collect()
        if not cmd:
            return
        # Multi-take QOL: conflict detection across all existing commands
        conflicts = find_phrase_conflicts(cmd, self.config.get('commands', []), self._workshop_editing_index)
        if conflicts:
            msg = "Potential conflicts:\n- " + "\n- ".join(conflicts[:6]) + "\n\nSave anyway?"
            if not messagebox.askyesno("Phrase conflicts detected", msg, parent=self):
                return
        cmds = self.config.setdefault("commands", [])
        if self._workshop_editing_index is not None and 0 <= self._workshop_editing_index < len(cmds):
            cmds[self._workshop_editing_index] = cmd
            msg = f"Updated command '{cmd['label']}'"
            self._workshop_editing_index = None
        else:
            cmds.append(cmd)
            msg = f"Added command '{cmd['label']}'"
        save_config(self.config)
        self._refresh_commands_list()
        self.add_log("(workshop)", msg)
        self.ws_test_result.configure(text=msg + " - saved to config.json", text_color="#8fd18f")

    def _ws_clear(self):
        self._workshop_editing_index = None
        self._workshop_takes.clear()
        self._workshop_take_conf.clear()
        self._workshop_rejected.clear()
        self._workshop_alternatives.clear()
        self.ws_label.delete(0, "end")
        self.ws_phrases.delete("1.0", "end")
        self.ws_conf.delete(0, "end")
        self.ws_conf.insert(0, "0.0")
        self.capture_box.configure(state="normal")
        self.capture_box.delete("1.0", "end")
        self.capture_box.configure(state="disabled")
        for child in self.alt_frame.winfo_children():
            child.destroy()
        self._refresh_takes_panel()
        self.ws_test_result.configure(text="Ready for a new command.", text_color="#cccccc")

    def _ws_delete_editing(self):
        if self._workshop_editing_index is None:
            return
        self._delete_command(self._workshop_editing_index)
        self._ws_clear()

    def _import_pack(self):
        path = filedialog.askopenfilename(title="Import command pack", filetypes=[("JSON files", "*.json")], parent=self)
        if not path:
            return
        try:
            with open(path, "r", encoding="utf-8") as f:
                data = json.load(f)
            incoming = data.get("commands", []) if isinstance(data, dict) else data
            if not isinstance(incoming, list):
                raise ValueError("Invalid pack format")
            schema = data.get("schema_version", 1) if isinstance(data, dict) else 1
            if int(schema) > 3:
                raise ValueError(f"Pack schema v{schema} is newer than this app (v3)")
            from config import _sanitize_command
            existing_phrases = {p for c in self.config["commands"] for p in c.get("phrases", [])}
            existing_labels = {c.get("label") for c in self.config["commands"]}
            to_add, skipped = [], []
            for c in incoming:
                if not isinstance(c, dict):
                    continue
                sc = _sanitize_command(c)
                if any(p in existing_phrases for p in sc["phrases"]) or sc["label"] in existing_labels:
                    skipped.append(sc["label"])
                    continue
                to_add.append(sc)
                existing_phrases.update(sc["phrases"])
            if not to_add:
                messagebox.showinfo("Import pack", f"Nothing new to import (skipped {len(skipped)} duplicates).", parent=self)
                return
            preview = "\n".join(f"  + {c['label']} ({c['action']})" for c in to_add[:12])
            if len(to_add) > 12:
                preview += f"\n  ... and {len(to_add) - 12} more"
            if skipped:
                preview += f"\n\nSkipped {len(skipped)} duplicates/conflicts."
            if not messagebox.askyesno("Import pack preview", f"Import {len(to_add)} commands from {os.path.basename(path)} (schema v{schema})?\n\n{preview}", parent=self):
                return
            self.config["commands"].extend(to_add)
            save_config(self.config)
            self._refresh_commands_list()
            self.add_log("(workshop)", f"Imported {len(to_add)} commands from {os.path.basename(path)}")
            self.notify("Command pack imported", f"Added {len(to_add)} commands from {os.path.basename(path)}")
        except Exception as e:
            messagebox.showerror("Import failed", str(e), parent=self)

    def _export_pack(self):
        path = filedialog.asksaveasfilename(title="Export command pack", defaultextension=".json",
                                            filetypes=[("JSON files", "*.json")], initialfile="voice-commands-pack.json", parent=self)
        if not path:
            return
        try:
            from datetime import datetime, timezone
            pack = {
                "schema_version": 3,
                "version": 3,
                "exported_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                "app_version": "3.0.0",
                "commands": self.config["commands"],
            }
            with open(path, "w", encoding="utf-8") as f:
                json.dump(pack, f, indent=2)
            self.add_log("(workshop)", f"Exported command pack to {os.path.basename(path)}")
            self.notify("Command pack exported", f"Saved {len(self.config['commands'])} commands to {os.path.basename(path)}")
        except Exception as e:
            messagebox.showerror("Export failed", str(e), parent=self)

    # ---------- Commands tab ----------

    def _build_commands_tab(self):
        tab = self.tabs.tab("Commands")
        tab.grid_columnconfigure(0, weight=1)
        tab.grid_rowconfigure(2, weight=1)

        hdr = ctk.CTkFrame(tab, fg_color="transparent")
        hdr.grid(row=0, column=0, padx=12, pady=(12, 6), sticky="ew")
        hdr.grid_columnconfigure(1, weight=1)
        ctk.CTkLabel(hdr, text="Command Manager", font=ctk.CTkFont(size=16, weight="bold")).grid(row=0, column=0, padx=(0, 12), sticky="w")
        self.cmd_search = ctk.CTkEntry(hdr, placeholder_text="Search commands or phrases...")
        self.cmd_search.grid(row=0, column=1, padx=8, sticky="ew")
        self.cmd_search.bind("<KeyRelease>", lambda e: self._refresh_commands_list())
        ctk.CTkButton(hdr, text="New in Workshop", fg_color="#2ecc71", text_color="#111111",
                      command=lambda: (self.tabs.set("Workshop"), self._ws_clear())).grid(row=0, column=2, padx=6)
        ctk.CTkButton(hdr, text="Enable All", width=90, fg_color="#1f8f4e", command=lambda: self._bulk_enable(True)).grid(row=0, column=3, padx=6)
        ctk.CTkButton(hdr, text="Disable All", width=90, fg_color="#7f8c8d", command=lambda: self._bulk_enable(False)).grid(row=0, column=4, padx=6)
        ctk.CTkButton(hdr, text="Reset Defaults", fg_color="#555555", command=self._reset_defaults).grid(row=0, column=5, padx=6)

        self.commands_frame = ctk.CTkScrollableFrame(tab)
        self.commands_frame.grid(row=2, column=0, padx=12, pady=(0, 12), sticky="nsew")
        self.commands_frame.grid_columnconfigure(0, weight=1)

    def _refresh_commands_list(self):
        for child in self.commands_frame.winfo_children():
            child.destroy()
        search = normalize_text(self.cmd_search.get()) if hasattr(self, "cmd_search") else ""
        for idx, cmd in enumerate(self.config.get("commands", [])):
            hay = normalize_text(f"{cmd.get('label')} {cmd.get('action')} {' '.join(cmd.get('phrases', []))}")
            if search and search not in hay:
                continue
            row = ctk.CTkFrame(self.commands_frame)
            row.grid(row=len(self.commands_frame.winfo_children()), column=0, padx=6, pady=5, sticky="ew")
            row.grid_columnconfigure(1, weight=1)
            enabled = cmd.get("enabled", True)
            ctk.CTkCheckBox(row, text="", width=28, variable=ctk.BooleanVar(value=enabled),
                            command=lambda i=idx: self._toggle_command_enabled(i)).grid(row=0, column=0, padx=(8, 4), pady=8)
            title = ctk.CTkLabel(row, text=cmd.get("label", ""), font=ctk.CTkFont(size=14, weight="bold"),
                                 text_color="#ffffff" if enabled else "#777777")
            title.grid(row=0, column=1, padx=8, pady=(8, 2), sticky="w")
            safety = cmd.get("safety", "auto")
            safety_txt = " ⚠ countdown" if safety == "destructive" or (safety == "auto" and cmd.get("action") in DESTRUCTIVE_ACTIONS) else ""
            ctk.CTkLabel(row, text=f"Action: {cmd.get('action')}{safety_txt}", text_color="#9ad0ff").grid(row=0, column=2, padx=8, pady=(8, 2), sticky="w")
            params_str = ", ".join(f"{k}={v}" for k, v in (cmd.get("params") or {}).items() if v)
            ctk.CTkLabel(row, text=f"Phrases: {', '.join(cmd.get('phrases', []))}" + (f"   |   {params_str}" if params_str else ""),
                         text_color="#cccccc", wraplength=560, justify="left").grid(row=1, column=1, columnspan=2, padx=8, pady=(0, 8), sticky="w")
            btns = ctk.CTkFrame(row, fg_color="transparent")
            btns.grid(row=0, column=3, rowspan=2, padx=8, pady=8, sticky="e")
            ctk.CTkButton(btns, text="Test", width=60, command=lambda c=cmd: self._ws_test_from_manager(c)).grid(row=0, column=0, padx=3)
            ctk.CTkButton(btns, text="Edit", width=60, command=lambda i=idx: self._edit_command(i)).grid(row=0, column=1, padx=3)
            ctk.CTkButton(btns, text="Delete", width=65, fg_color="#b03a2e", hover_color="#922b21",
                          command=lambda i=idx: self._delete_command(i)).grid(row=0, column=2, padx=3)
            ctk.CTkButton(btns, text="↑", width=30, fg_color="#555555",
                          command=lambda i=idx: self._move_command(i, -1)).grid(row=1, column=0, padx=3, pady=(4, 0))
            ctk.CTkButton(btns, text="↓", width=30, fg_color="#555555",
                          command=lambda i=idx: self._move_command(i, 1)).grid(row=1, column=1, padx=3, pady=(4, 0))

    def _move_command(self, index: int, delta: int):
        """Reorder priority: earlier commands win conflicting fuzzy matches."""
        cmds = self.config.get("commands", [])
        target = index + delta
        if 0 <= index < len(cmds) and 0 <= target < len(cmds):
            cmds[index], cmds[target] = cmds[target], cmds[index]
            save_config(self.config)
            self._refresh_commands_list()
            self.add_log("(settings)", f"Moved command '{cmds[target].get('label')}' to position {target + 1}")

    def _toggle_command_enabled(self, index: int):
        cmds = self.config["commands"]
        if 0 <= index < len(cmds):
            cmds[index]["enabled"] = not cmds[index].get("enabled", True)
            save_config(self.config)
            self.add_log("(settings)", f"{'Enabled' if cmds[index]['enabled'] else 'Disabled'} command: {cmds[index].get('label')}")

    def _ws_test_from_manager(self, cmd: dict):
        self.tabs.set("Workshop")
        self._load_command_into_workshop(cmd)

    def _edit_command(self, index: int):
        cmds = self.config["commands"]
        if 0 <= index < len(cmds):
            self.tabs.set("Workshop")
            self._load_command_into_workshop(cmds[index], editing_index=index)

    def _load_command_into_workshop(self, cmd: dict, editing_index: int | None = None):
        self._ws_clear()
        self._workshop_editing_index = editing_index
        self.ws_label.delete(0, "end")
        self.ws_label.insert(0, cmd.get("label", ""))
        self.ws_action_var.set(cmd.get("action", "run_cmd") if cmd.get("action") in [a["action"] for a in ACTION_CATALOG] else "run_cmd")
        self._render_ws_params()
        for k, v in (cmd.get("params") or {}).items():
            if k in self._ws_param_entries:
                self._ws_param_entries[k].delete(0, "end")
                self._ws_param_entries[k].insert(0, str(v))
        if cmd.get("action", "").startswith("cmd:") and "command" in self._ws_param_entries:
            self._ws_param_entries["command"].delete(0, "end")
            self._ws_param_entries["command"].insert(0, cmd["action"][4:].strip())
        self.ws_phrases.delete("1.0", "end")
        self.ws_phrases.insert("1.0", "\n".join(cmd.get("phrases", [])))
        self.ws_safety_var.set(cmd.get("safety", "auto"))
        self.ws_conf.delete(0, "end")
        self.ws_conf.insert(0, str(cmd.get("min_confidence", 0.0)))
        self.ws_test_result.configure(text=f"Editing '{cmd.get('label')}' — save to update.", text_color="#9ad0ff")

    def _delete_command(self, index: int):
        cmds = self.config.get("commands", [])
        if index < 0 or index >= len(cmds):
            return
        if not messagebox.askyesno("Delete command", f"Delete '{cmds[index].get('label', '')}'?", parent=self):
            return
        removed = cmds.pop(index)
        save_config(self.config)
        self._refresh_commands_list()
        self.add_log("(settings)", f"Deleted command: {removed.get('label')}")

    def _bulk_enable(self, enabled: bool):
        for c in self.config.get("commands", []):
            c["enabled"] = enabled
        save_config(self.config)
        self._refresh_commands_list()
        self.add_log("(settings)", f"{'Enabled' if enabled else 'Disabled'} all commands")

    def _reset_defaults(self):
        if not messagebox.askyesno("Reset commands", "Replace all commands with built-in defaults?", parent=self):
            return
        self.config["commands"] = default_config()["commands"]
        save_config(self.config)
        self._refresh_commands_list()
        self.add_log("(settings)", "Commands reset to defaults")

    # ---------- Settings ----------

    def _build_settings_tab(self):
        tab = self.tabs.tab("Settings")
        tab.grid_columnconfigure(1, weight=1)
        r = 0
        ctk.CTkLabel(tab, text="Microphone:").grid(row=r, column=0, padx=16, pady=(18, 8), sticky="w")
        self.mic_var = ctk.StringVar(value="default")
        self.mic_menu = ctk.CTkOptionMenu(tab, variable=self.mic_var, values=["default"], width=480)
        self.mic_menu.grid(row=r, column=1, padx=16, pady=(18, 8), sticky="w")
        ctk.CTkButton(tab, text="Refresh", width=90, command=self._refresh_mics).grid(row=r, column=2, padx=16, pady=(18, 8))
        ctk.CTkButton(tab, text="Test Mic", width=90, fg_color="#2874a6", command=lambda: MicTestDialog(self, self.mic_var.get())).grid(row=r, column=3, padx=(0, 16), pady=(18, 8))

        r += 1
        ctk.CTkLabel(tab, text="Recognition engine:").grid(row=r, column=0, padx=16, pady=8, sticky="w")
        self.engine_var = ctk.StringVar(value="vosk")
        ctk.CTkOptionMenu(tab, variable=self.engine_var, values=["vosk", "google"], width=200).grid(row=r, column=1, padx=16, pady=8, sticky="w")

        r += 1
        self.grammar_var = ctk.BooleanVar(value=True)
        ctk.CTkCheckBox(tab, text="Restrict Vosk vocabulary to wake word + commands (much better accuracy)", variable=self.grammar_var).grid(row=r, column=1, padx=16, pady=6, sticky="w")

        r += 1
        self.partial_var = ctk.BooleanVar(value=True)
        ctk.CTkCheckBox(tab, text="Early wake word detection from partial speech", variable=self.partial_var).grid(row=r, column=1, padx=16, pady=6, sticky="w")

        r += 1
        ctk.CTkLabel(tab, text="Wake word:").grid(row=r, column=0, padx=16, pady=8, sticky="w")
        self.wake_word_entry = ctk.CTkEntry(tab, width=260)
        self.wake_word_entry.grid(row=r, column=1, padx=16, pady=8, sticky="w")

        r += 1
        ctk.CTkLabel(tab, text="Wake word aliases (comma separated):").grid(row=r, column=0, padx=16, pady=8, sticky="w")
        self.aliases_entry = ctk.CTkEntry(tab, width=360, placeholder_text="e.g. hey jarvis, computer")
        self.aliases_entry.grid(row=r, column=1, padx=16, pady=8, sticky="w")

        r += 1
        self.wake_enabled_var = ctk.BooleanVar(value=True)
        ctk.CTkCheckBox(tab, text="Enable wake word (off = continuous command listening)", variable=self.wake_enabled_var).grid(row=r, column=1, padx=16, pady=6, sticky="w")

        r += 1
        timing = ctk.CTkFrame(tab, fg_color="transparent")
        timing.grid(row=r, column=1, padx=16, pady=6, sticky="w")
        ctk.CTkLabel(timing, text="Command window (s):").grid(row=0, column=0, padx=(0, 6))
        self.awake_entry = ctk.CTkEntry(timing, width=70)
        self.awake_entry.grid(row=0, column=1, padx=6)
        ctk.CTkLabel(timing, text="Cooldown (s):").grid(row=0, column=2, padx=(18, 6))
        self.cooldown_entry = ctk.CTkEntry(timing, width=70)
        self.cooldown_entry.grid(row=0, column=3, padx=6)
        ctk.CTkLabel(timing, text="Alternatives:").grid(row=0, column=4, padx=(18, 6))
        self.alts_entry = ctk.CTkEntry(timing, width=50)
        self.alts_entry.grid(row=0, column=5, padx=6)
        ctk.CTkLabel(timing, text="Grammar min score:").grid(row=1, column=0, padx=(0, 6), pady=(6, 0))
        self.grammar_conf_entry = ctk.CTkEntry(timing, width=70)
        self.grammar_conf_entry.grid(row=1, column=1, padx=6, pady=(6, 0))

        r += 1
        self.start_min_var = ctk.BooleanVar(value=True)
        ctk.CTkCheckBox(tab, text="Start minimized to tray", variable=self.start_min_var).grid(row=r, column=1, padx=16, pady=6, sticky="w")
        r += 1
        self.startup_var = ctk.BooleanVar(value=True)
        ctk.CTkCheckBox(tab, text="Run on Windows startup", variable=self.startup_var).grid(row=r, column=1, padx=16, pady=6, sticky="w")
        r += 1
        self.noise_gate_var = ctk.BooleanVar(value=False)
        ng = ctk.CTkFrame(tab, fg_color="transparent")
        ng.grid(row=r, column=1, padx=16, pady=6, sticky="w")
        ctk.CTkCheckBox(ng, text="Noise gate (ignore very quiet audio)", variable=self.noise_gate_var).grid(row=0, column=0, padx=(0, 10))
        ctk.CTkLabel(ng, text="RMS threshold:").grid(row=0, column=1, padx=(10, 6))
        self.noise_gate_entry = ctk.CTkEntry(ng, width=70)
        self.noise_gate_entry.grid(row=0, column=2, padx=6)
        ctk.CTkButton(ng, text="Use current level", width=120, command=self._use_current_noise_level).grid(row=0, column=3, padx=8)
        r += 1
        self.notify_var = ctk.BooleanVar(value=True)
        ctk.CTkCheckBox(tab, text="Show Windows notifications for actions/errors (QOL)", variable=self.notify_var).grid(row=r, column=1, padx=16, pady=6, sticky="w")

        r += 1
        ctk.CTkLabel(tab, text="Global mute hotkey:").grid(row=r, column=0, padx=16, pady=8, sticky="w")
        self.hotkey_entry = ctk.CTkEntry(tab, width=240)
        self.hotkey_entry.grid(row=r, column=1, padx=16, pady=8, sticky="w")

        r += 1
        ctk.CTkLabel(tab, text="Vosk model path:").grid(row=r, column=0, padx=16, pady=8, sticky="w")
        self.vosk_path_entry = ctk.CTkEntry(tab, width=480)
        self.vosk_path_entry.grid(row=r, column=1, padx=16, pady=8, sticky="w")

        r += 1
        btns = ctk.CTkFrame(tab, fg_color="transparent")
        btns.grid(row=r, column=1, padx=16, pady=(18, 6), sticky="w")
        ctk.CTkButton(btns, text="Save Settings", fg_color="#2ecc71", text_color="#111111", command=self._save_settings).grid(row=0, column=0, padx=(0, 8))
        ctk.CTkButton(btns, text="Reload Config", fg_color="#555555", command=self._reload_config).grid(row=0, column=1, padx=8)
        ctk.CTkButton(btns, text="Restore Defaults", fg_color="#555555", command=self._restore_settings_defaults).grid(row=0, column=2, padx=8)
        r += 1
        self.settings_status = ctk.CTkLabel(tab, text="", text_color="#8fd18f")
        self.settings_status.grid(row=r, column=1, padx=16, pady=(4, 12), sticky="w")

        self._refresh_mics()

    def _load_config_into_ui(self):
        c = self.config
        self.wake_word_entry.delete(0, "end"); self.wake_word_entry.insert(0, c.get("wake_word", "it's me"))
        self.aliases_entry.delete(0, "end"); self.aliases_entry.insert(0, ", ".join(c.get("wake_word_aliases", [])))
        self.wake_enabled_var.set(bool(c.get("wake_word_enabled", True)))
        self.grammar_var.set(bool(c.get("grammar_enabled", True)))
        self.partial_var.set(bool(c.get("partial_wake_word", True)))
        self.engine_var.set(c.get("engine", "vosk"))
        self.start_min_var.set(bool(c.get("start_minimized", True)))
        self.startup_var.set(bool(c.get("run_on_startup", True)))
        self.hotkey_entry.delete(0, "end"); self.hotkey_entry.insert(0, c.get("hotkey", "ctrl+shift+m"))
        self.vosk_path_entry.delete(0, "end"); self.vosk_path_entry.insert(0, c.get("vosk_model_path", "models/vosk-model-small-en-us-0.15"))
        self.awake_entry.delete(0, "end"); self.awake_entry.insert(0, str(c.get("awake_window_seconds", 5.0)))
        self.cooldown_entry.delete(0, "end"); self.cooldown_entry.insert(0, str(c.get("cooldown_seconds", 3.0)))
        self.alts_entry.delete(0, "end"); self.alts_entry.insert(0, str(c.get("max_alternatives", 3)))
        self.grammar_conf_entry.delete(0, "end"); self.grammar_conf_entry.insert(0, str(c.get("grammar_min_conf", 25.0)))
        self.noise_gate_var.set(bool(c.get("noise_gate_enabled", False)))
        self.noise_gate_entry.delete(0, "end"); self.noise_gate_entry.insert(0, str(c.get("noise_gate_rms", 0.012)))
        self.notify_var.set(bool(c.get("notifications_enabled", True)))
        mic = c.get("microphone_device")
        self.mic_var.set("default" if mic in (None, "", "default") else str(mic))

    def _collect_settings(self) -> dict:
        c = dict(self.config)
        c["wake_word"] = self.wake_word_entry.get().strip() or "it's me"
        c["wake_word_aliases"] = [a.strip().lower() for a in self.aliases_entry.get().split(",") if a.strip()]
        c["wake_word_enabled"] = bool(self.wake_enabled_var.get())
        c["grammar_enabled"] = bool(self.grammar_var.get())
        c["partial_wake_word"] = bool(self.partial_var.get())
        c["engine"] = self.engine_var.get().strip().lower()
        c["start_minimized"] = bool(self.start_min_var.get())
        c["run_on_startup"] = bool(self.startup_var.get())
        c["hotkey"] = self.hotkey_entry.get().strip() or "ctrl+shift+m"
        c["vosk_model_path"] = self.vosk_path_entry.get().strip() or "models/vosk-model-small-en-us-0.15"
        for key, widget, default, lo, hi in [
            ("awake_window_seconds", self.awake_entry, 5.0, 1.0, 60.0),
            ("cooldown_seconds", self.cooldown_entry, 3.0, 0.0, 30.0),
        ]:
            try:
                c[key] = max(lo, min(hi, float(widget.get().strip())))
            except ValueError:
                c[key] = default
        try:
            c["max_alternatives"] = max(1, min(5, int(self.alts_entry.get().strip())))
        except ValueError:
            c["max_alternatives"] = 3
        try:
            c["grammar_min_conf"] = max(0.0, min(100.0, float(self.grammar_conf_entry.get().strip())))
        except ValueError:
            c["grammar_min_conf"] = 25.0
        c["noise_gate_enabled"] = bool(self.noise_gate_var.get())
        try:
            c["noise_gate_rms"] = max(0.0, min(0.2, float(self.noise_gate_entry.get().strip())))
        except ValueError:
            c["noise_gate_rms"] = 0.012
        c["notifications_enabled"] = bool(self.notify_var.get())
        c["microphone_device"] = None if self.mic_var.get() == "default" else self.mic_var.get()
        return c


    def _use_current_noise_level(self):
        try:
            level = float(self.level_bar.get())
            suggested = max(0.003, min(0.08, (level / 6.0) * 1.5))
            self.noise_gate_entry.delete(0, "end")
            self.noise_gate_entry.insert(0, f"{suggested:.3f}")
            self.noise_gate_var.set(True)
            self._set_settings_status(f"Noise gate threshold set from current mic level ({suggested:.3f}). Save settings to apply.")
        except Exception as e:
            self._set_settings_status(f"Could not read mic level: {e}", error=True)

    def notify(self, title: str, message: str):
        if not self.config.get("notifications_enabled", True):
            return
        def _show():
            try:
                self._show_toast(title, message)
            except Exception:
                pass
        try:
            self.after(0, _show)
        except Exception:
            pass

    def _is_hidden(self) -> bool:
        try:
            return not bool(self.winfo_viewable())
        except Exception:
            return False

    def _show_toast(self, title: str, message: str):
        try:
            toast = ctk.CTkToplevel(self)
            toast.overrideredirect(True)
            toast.attributes("-topmost", True)
            toast.configure(fg_color="#1f2937")
            w, h = 360, 90
            x = self.winfo_screenwidth() - w - 24
            y = self.winfo_screenheight() - h - 60
            toast.geometry(f"{w}x{h}+{x}+{y}")
            ctk.CTkLabel(toast, text=title, font=ctk.CTkFont(size=13, weight="bold"), text_color="#ffffff").pack(anchor="w", padx=14, pady=(10, 2))
            ctk.CTkLabel(toast, text=message[:160], text_color="#cbd5e1", wraplength=330, justify="left").pack(anchor="w", padx=14, pady=(0, 10))
            toast.after(3500, toast.destroy)
        except Exception:
            pass

    def show_first_run_wizard(self):
        if self.config.get("first_run_complete", False):
            return
        try:
            wiz = ctk.CTkToplevel(self)
            wiz.title("Welcome to Voice PC Assistant")
            wiz.geometry("560x420")
            wiz.attributes("-topmost", True)
            wiz.grab_set()
            wiz.grid_columnconfigure(0, weight=1)
            ctk.CTkLabel(wiz, text="Quick setup (first run)", font=ctk.CTkFont(size=20, weight="bold")).grid(row=0, column=0, padx=24, pady=(22, 6), sticky="w")
            ctk.CTkLabel(wiz, text="Set the basics. You can change everything later in Settings.", text_color="#aaaaaa").grid(row=1, column=0, padx=24, pady=(0, 14), sticky="w")
            frame = ctk.CTkFrame(wiz); frame.grid(row=2, column=0, padx=24, pady=8, sticky="nsew"); frame.grid_columnconfigure(1, weight=1)
            ctk.CTkLabel(frame, text="Wake word:").grid(row=0, column=0, padx=12, pady=10, sticky="w")
            wake = ctk.CTkEntry(frame, width=220); wake.insert(0, self.config.get("wake_word", "it's me")); wake.grid(row=0, column=1, padx=12, pady=10, sticky="w")
            mic_var = ctk.StringVar(value="default")
            ctk.CTkLabel(frame, text="Microphone:").grid(row=1, column=0, padx=12, pady=10, sticky="w")
            mics = ["default"] + [f"{d['index']}: {d['name']}" for d in get_input_devices()]
            ctk.CTkOptionMenu(frame, variable=mic_var, values=mics, width=320).grid(row=1, column=1, padx=12, pady=10, sticky="w")
            grammar_var = ctk.BooleanVar(value=bool(self.config.get("grammar_enabled", True)))
            ctk.CTkCheckBox(frame, text="Use grammar mode (recommended for accuracy)", variable=grammar_var).grid(row=2, column=1, padx=12, pady=8, sticky="w")
            startup_var = ctk.BooleanVar(value=bool(self.config.get("run_on_startup", True)))
            ctk.CTkCheckBox(frame, text="Start automatically with Windows", variable=startup_var).grid(row=3, column=1, padx=12, pady=8, sticky="w")
            minimized_var = ctk.BooleanVar(value=bool(self.config.get("start_minimized", True)))
            ctk.CTkCheckBox(frame, text="Start minimized to tray", variable=minimized_var).grid(row=4, column=1, padx=12, pady=8, sticky="w")
            def finish():
                self.config["wake_word"] = wake.get().strip() or "it's me"
                self.config["microphone_device"] = None if mic_var.get() == "default" else mic_var.get()
                self.config["grammar_enabled"] = bool(grammar_var.get())
                self.config["run_on_startup"] = bool(startup_var.get())
                self.config["start_minimized"] = bool(minimized_var.get())
                self.config["first_run_complete"] = True
                save_config(self.config)
                ok, msg = set_windows_startup(bool(self.config["run_on_startup"]))
                self._load_config_into_ui()
                self.listener.trigger_restart()
                self.add_log("(setup)", "First-run wizard completed")
                if not ok: self.add_log("(setup)", f"Startup setting warning: {msg}")
                wiz.destroy()
                self.notify("Voice PC Assistant ready", f"Wake word: {self.config['wake_word']}")
            btns = ctk.CTkFrame(wiz, fg_color="transparent"); btns.grid(row=4, column=0, padx=24, pady=18, sticky="e")
            ctk.CTkButton(btns, text="Skip", fg_color="#555555", command=lambda: (self.config.update({"first_run_complete": True}), save_config(self.config), wiz.destroy())).grid(row=0, column=0, padx=8)
            ctk.CTkButton(btns, text="Save and Start", fg_color="#2ecc71", text_color="#111111", command=finish).grid(row=0, column=1, padx=8)
        except Exception:
            logger.exception("First-run wizard failed")
    def _refresh_mics(self):
        devices = get_input_devices()
        values = ["default"] + [f"{d['index']}: {d['name']}" for d in devices]
        self.mic_menu.configure(values=values)
        current = self.mic_var.get()
        if current not in values:
            matched = next((v for v in values if current and v.startswith(str(current).split(":")[0] + ":")), None)
            self.mic_var.set(matched or "default")

    def _use_current_noise_level(self):
        # Use the live dashboard level as a rough gate suggestion (scaled RMS).
        try:
            level = float(self.level_bar.get())
            suggested = max(0.003, min(0.08, (level / 6.0) * 1.5))
            self.noise_gate_entry.delete(0, "end")
            self.noise_gate_entry.insert(0, f"{suggested:.3f}")
            self.noise_gate_var.set(True)
            self._set_settings_status(f"Noise gate threshold set from current mic level ({suggested:.3f}). Save settings to apply.")
        except Exception as e:
            self._set_settings_status(f"Could not read mic level: {e}", error=True)

    def _save_settings(self):
        cfg = self._collect_settings()
        self.config.clear()
        self.config.update(cfg)
        save_config(self.config)
        ok, msg = set_windows_startup(bool(self.config["run_on_startup"]))
        self._set_settings_status("Settings saved. Listener applies changes automatically." if ok else f"Saved; startup update failed: {msg}", error=not ok)
        self.add_log("(settings)", "Settings saved")

    def _reload_config(self):
        fresh = load_config()
        self.config.clear()
        self.config.update(fresh)
        self._load_config_into_ui()
        self._refresh_commands_list()
        self.listener.trigger_restart()
        self._set_settings_status("Config reloaded from disk.")
        self.add_log("(settings)", "Config reloaded")

    def _restore_settings_defaults(self):
        if not messagebox.askyesno("Restore defaults", "Restore all settings (wake word, engine, timing) to defaults? Custom commands are kept.", parent=self):
            return
        defaults = default_config()
        for k, v in defaults.items():
            if k != "commands":
                self.config[k] = v
        save_config(self.config)
        self._load_config_into_ui()
        self._set_settings_status("Default settings restored.")
        self.add_log("(settings)", "Settings restored to defaults")

    def _set_settings_status(self, text, error=False):
        self.settings_status.configure(text=text, text_color=("#e67e73" if error else "#8fd18f"))

    # ---------- Actions / status / logging ----------

    def _on_mute_button(self):
        self.on_toggle_mute()

    def _on_test_command(self, execute: bool = False):
        text = self.test_entry.get().strip()
        if not text:
            return
        self.test_entry.delete(0, "end")
        if not execute:
            m = match_command_detailed(text, self.config.get("commands", []))
            if m:
                self.add_log("(dry-run)", f"'{text}' → {m.tier} ({m.score:.2f}) → {m.command.get('action')} [{m.command.get('label')}]")
            else:
                self.add_log("(dry-run)", f"'{text}' → no matching command")
            return
        self.add_log("(manual)", f"Typed: {text}")
        self.on_manual_command(text)

    def _cancel_pending(self):
        cancelled = self.executor.cancel_pending("Cancelled by user")
        self.add_log("(manual)", "Cancel requested for pending/destructive action" if cancelled else "No pending action")

    def set_status(self, status: str):
        color = "#555555"
        s = status.lower()
        if "listening for command" in s: color = "#d68910"
        elif "listening" in s: color = "#1f8f4e"
        elif "paused" in s or "muted" in s: color = "#7f8c8d"
        elif "processing" in s or "confirm" in s: color = "#2874a6"
        elif "executing" in s or "countdown" in s: color = "#c0392b"
        elif "error" in s: color = "#922b21"
        elif "loading" in s: color = "#6c3483"
        self.status_badge.configure(text=status, fg_color=color)
        try:
            self.on_status_change(status)
        except Exception:
            pass

    def add_log(self, heard: str, action: str, category: str = "info"):
        ts = datetime.now().strftime("%H:%M:%S")
        self._log_entries.append((category, ts, f"Heard: {heard} | {action}"))
        if len(self._log_entries) > MAX_LOG_ENTRIES:
            self._log_entries = self._log_entries[-MAX_LOG_ENTRIES:]
        self._render_log()
        logger.info("[%s] Heard: %s | %s", category, heard, action)

    def _render_log(self):
        filt = self.filter_var.get()
        q = normalize_text(self.search_entry.get())
        cat_map = {"Heard": "heard", "Commands": "command", "System": "info", "Errors": "error"}
        lines = []
        for category, ts, text in self._log_entries:
            if filt != "All" and category != cat_map.get(filt):
                continue
            if q and q not in normalize_text(text):
                continue
            lines.append(f"[{ts}] {text}")
        self.log_box.configure(state="normal")
        self.log_box.delete("1.0", "end")
        self.log_box.insert("end", "\n".join(lines) + ("\n" if lines else ""))
        self.log_box.see("end")
        self.log_box.configure(state="disabled")

    def _copy_log(self):
        try:
            text = self.log_box.get("1.0", "end").strip()
            self.clipboard_clear()
            self.clipboard_append(text)
            self.add_log("(system)", "Log copied to clipboard")
        except Exception:
            pass

    def _clear_log(self):
        self._log_entries.clear()
        self._render_log()

    def _poll_events(self):
        try:
            while True:
                self._handle_event(self.event_queue.get_nowait())
        except queue.Empty:
            pass
        except Exception:
            logger.exception("Error handling GUI event")
        finally:
            if not self._quitting:
                self.after(80, self._poll_events)

    def _handle_event(self, event):
        kind = event[0]
        if kind == "status":
            self.set_status(event[1])
        elif kind == "level":
            self.level_bar.set(max(0.0, min(1.0, float(event[1]))))
        elif kind == "heard":
            self.last_heard_label.configure(text=f"Last heard: {event[1]}")
            self.add_log(event[1], "(heard)", category="heard")
        elif kind == "command":
            heard, cmd, match = event[1], event[2], event[3] if len(event) > 3 else None
            detail = f"match={match.tier} ({match.score:.2f}) → {cmd.get('action')}" if match else f"→ {cmd.get('action')}"
            self.add_log(heard, detail, category="command")
            if self._is_hidden():
                self.notify("Voice command executed", f"{cmd.get('label', cmd.get('action'))}: {heard}")
            self.on_manual_command(heard, cmd=cmd, from_listener=True)
        elif kind == "confirm":
            heard, cmd, match = event[1], event[2], event[3]
            self.add_log(heard, f"CONFIRM {cmd.get('label')} ({match.score:.2f}) — say 'yes' or 'no'", category="command")
            try:
                if self._confirm_dialog is not None:
                    self._confirm_dialog.destroy()
            except Exception:
                pass
            def _respond(approved):
                self._confirm_dialog = None
                self.on_confirm_response(approved)
            self._confirm_dialog = ConfirmDialog(self, cmd.get("label", cmd.get("action", "")),
                                                 match.score, 6, _respond)
        elif kind == "capture":
            text, is_partial, alts = event[1], event[2], event[3]
            conf = event[4] if len(event) > 4 else 0.0
            if is_partial:
                self._append_capture(f"  … {text}\r", tag="partial")
            else:
                self._add_take(text, conf)
                self._show_alternatives(alts)
                self._workshop_alternatives = alts
        elif kind == "workshop":
            self.tabs.set("Workshop")
            self._ws_clear()
            self._toggle_capture()
        elif kind == "error":
            self.add_log("(system)", f"ERROR: {event[1]}", category="error")
            self.set_status("Error - retrying...")
            self.notify("Voice PC Assistant error", str(event[1]))
        elif kind == "info":
            self.add_log("(system)", event[1], category="info")
        elif kind == "awake":
            if event[1]:
                threading.Thread(target=self._play_chime, daemon=True).start()
        elif kind == "log":
            self.add_log(event[1], event[2], category="info")

    def _play_chime(self):
        try:
            import winsound
            winsound.Beep(880, 110)
            winsound.Beep(1200, 110)
        except Exception:
            pass

    # ---------- Window / tray ----------

    def show_window(self):
        self.after(0, self._show_window_main)

    def _show_window_main(self):
        try:
            self.deiconify(); self.lift(); self.focus_force()
        except Exception:
            pass

    def hide_to_tray(self):
        try:
            self.withdraw()
        except Exception:
            pass

    def on_close_window(self):
        self.hide_to_tray()
        self.add_log("(system)", "Window hidden to tray (app still running)")

    def quit_app(self):
        self._quitting = True
        if self._capturing:
            self.on_capture_toggle()
        try:
            self.destroy()
        except Exception:
            pass
