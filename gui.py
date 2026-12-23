import json
import logging
import os
import sys
import queue
import threading
import time
import tkinter as tk
from datetime import datetime
from tkinter import messagebox

import customtkinter as ctk

from commands import CommandExecutor, normalize_text

logger = logging.getLogger("voice_pc")

APP_NAME = "Voice PC Assistant"
CONFIG_FILE = "config.json"
MAX_LOG_ENTRIES = 200


def app_dir() -> str:
    # When frozen by PyInstaller, keep config/log next to the exe.
    if getattr(sys, 'frozen', False):
        return os.path.dirname(os.path.abspath(sys.executable))
    return os.path.dirname(os.path.abspath(__file__))


def config_path() -> str:
    return os.path.join(app_dir(), CONFIG_FILE)


def load_config() -> dict:
    path = config_path()
    with open(path, "r", encoding="utf-8") as f:
        return json.load(f)


def save_config(cfg: dict):
    path = config_path()
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(cfg, f, indent=2)
        f.write("\n")
    os.replace(tmp, path)


def get_input_devices() -> list[dict]:
    """Return list of input devices: {index, name, hostapi}."""
    devices = []
    try:
        import sounddevice as sd
        all_devs = sd.query_devices()
        hostapis = sd.query_hostapis()
        for i, d in enumerate(all_devs):
            if d.get("max_input_channels", 0) > 0:
                hostapi_name = ""
                try:
                    hostapi_name = hostapis[d.get("hostapi", 0)].get("name", "")
                except Exception:
                    pass
                devices.append({
                    "index": i,
                    "name": d.get("name", f"Device {i}"),
                    "hostapi": hostapi_name,
                })
    except Exception:
        logger.exception("Failed to query audio devices")
    return devices


def set_windows_startup(enabled: bool, app_name: str = "VoicePCAssistant"):
    """Enable/disable run on startup via HKCU Run registry."""
    import sys
    if os.name != "nt":
        return False, "Startup setting is only supported on Windows"
    try:
        import winreg
        key_path = r"Software\Microsoft\Windows\CurrentVersion\Run"
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, key_path, 0, winreg.KEY_SET_VALUE) as key:
            if enabled:
                # Use pythonw if available to avoid console window
                exe = sys.executable
                # if running as script, use pythonw.exe and quote script path
                script = os.path.abspath(sys.argv[0])
                if script.lower().endswith(".py"):
                    pythonw = os.path.join(os.path.dirname(exe), "pythonw.exe")
                    if os.path.exists(pythonw):
                        exe_to_use = pythonw
                    else:
                        exe_to_use = exe
                    cmd = f'"{exe_to_use}" "{script}"'
                else:
                    # packaged exe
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
        self.geometry("420x220")
        self.resizable(False, False)
        self.attributes("-topmost", True)
        self.cancel_callback = cancel_callback
        self.get_remaining_callback = get_remaining_callback
        self.action_name = action_name
        self._closed = False

        self.grid_columnconfigure(0, weight=1)
        self.label = ctk.CTkLabel(self, text=f"{action_name.upper()} in {seconds}s", font=ctk.CTkFont(size=22, weight="bold"))
        self.label.grid(row=0, column=0, padx=20, pady=(24, 10))

        self.sub = ctk.CTkLabel(self, text="Say 'cancel shutdown' or press Cancel to abort.", font=ctk.CTkFont(size=13))
        self.sub.grid(row=1, column=0, padx=20, pady=(0, 10))

        self.progress = ctk.CTkProgressBar(self, width=320)
        self.progress.grid(row=2, column=0, padx=20, pady=10)
        self._total = max(seconds, 1)
        self.progress.set(1.0)

        btn_frame = ctk.CTkFrame(self, fg_color="transparent")
        btn_frame.grid(row=3, column=0, padx=20, pady=(10, 20))
        self.cancel_btn = ctk.CTkButton(btn_frame, text="Cancel", fg_color="#c0392b", hover_color="#a93226", command=self._on_cancel, width=140)
        self.cancel_btn.grid(row=0, column=0, padx=8)
        self.proceed_btn = ctk.CTkButton(btn_frame, text="Proceed Now", command=self._on_proceed, width=140)
        self.proceed_btn.grid(row=0, column=1, padx=8)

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
            # action may have executed or been cancelled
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

    def _on_proceed(self):
        # Just close dialog; the executor will proceed on its own timer.
        # (We keep it simple and safe; user can wait.)
        self._close()

    def _close(self):
        if self._closed:
            return
        self._closed = True
        try:
            self.destroy()
        except Exception:
            pass


class CommandEditorDialog(ctk.CTkToplevel):
    def __init__(self, parent, title: str, command: dict | None, on_save):
        super().__init__(parent)
        self.title(title)
        self.geometry("520x360")
        self.resizable(False, False)
        self.on_save = on_save
        self.grab_set()

        self.grid_columnconfigure(1, weight=1)

        ctk.CTkLabel(self, text="Label:").grid(row=0, column=0, padx=16, pady=(20, 8), sticky="w")
        self.label_entry = ctk.CTkEntry(self, width=340)
        self.label_entry.grid(row=0, column=1, padx=16, pady=(20, 8), sticky="ew")

        ctk.CTkLabel(self, text="Action:").grid(row=1, column=0, padx=16, pady=8, sticky="w")
        self.action_entry = ctk.CTkEntry(self, width=340)
        self.action_entry.grid(row=1, column=1, padx=16, pady=8, sticky="ew")

        ctk.CTkLabel(self, text="Phrases (one per line):").grid(row=2, column=0, padx=16, pady=8, sticky="nw")
        self.phrases_box = ctk.CTkTextbox(self, width=340, height=150)
        self.phrases_box.grid(row=2, column=1, padx=16, pady=8, sticky="ew")

        hint = ("Actions: shutdown, restart, abort_shutdown, sleep, lock, mute_volume, unmute_volume, toggle_mute, "
                "or cmd:<windows command>")
        ctk.CTkLabel(self, text=hint, wraplength=460, justify="left", text_color="#aaaaaa").grid(
            row=3, column=0, columnspan=2, padx=16, pady=(0, 8), sticky="w"
        )

        btn_frame = ctk.CTkFrame(self, fg_color="transparent")
        btn_frame.grid(row=4, column=0, columnspan=2, padx=16, pady=(0, 16), sticky="e")
        ctk.CTkButton(btn_frame, text="Cancel", fg_color="#666666", command=self.destroy, width=100).grid(row=0, column=0, padx=8)
        ctk.CTkButton(btn_frame, text="Save", command=self._save, width=100).grid(row=0, column=1, padx=8)

        if command:
            self.label_entry.insert(0, command.get("label", ""))
            self.action_entry.insert(0, command.get("action", ""))
            self.phrases_box.insert("1.0", "\n".join(command.get("phrases", [])))

    def _save(self):
        label = self.label_entry.get().strip()
        action = self.action_entry.get().strip()
        phrases_raw = self.phrases_box.get("1.0", "end").strip()
        phrases = [p.strip().lower() for p in phrases_raw.splitlines() if p.strip()]
        if not label or not action or not phrases:
            messagebox.showerror("Invalid command", "Label, action, and at least one phrase are required.", parent=self)
            return
        self.on_save({"label": label, "action": action, "phrases": phrases})
        self.destroy()


class AppGUI(ctk.CTk):
    def __init__(self, config: dict, event_queue: "queue.Queue", executor: CommandExecutor, listener, on_quit_app, on_toggle_mute, on_manual_command):
        super().__init__()
        self.config = config
        self.event_queue = event_queue
        self.executor = executor
        self.listener = listener
        self.on_quit_app = on_quit_app
        self.on_toggle_mute = on_toggle_mute
        self.on_manual_command = on_manual_command

        self.title(APP_NAME)
        self.geometry("980x700")
        self.minsize(860, 620)
        ctk.set_appearance_mode("dark")
        ctk.set_default_color_theme("blue")

        # DPI scaling for high-DPI/2K monitors
        try:
            # customtkinter handles scaling fairly well; allow a bit larger default
            ctk.set_widget_scaling(1.1)
            ctk.set_window_scaling(1.1)
        except Exception:
            pass

        self._log_entries = []
        self._status_text = "Starting..."
        self._muted = False
        self._quitting = False

        self._build_ui()
        self._load_config_into_ui()
        self._refresh_commands_list()
        self._poll_events()

        self.protocol("WM_DELETE_WINDOW", self.on_close_window)

    def _build_ui(self):
        self.grid_columnconfigure(0, weight=1)
        self.grid_rowconfigure(1, weight=1)

        # Top bar
        top = ctk.CTkFrame(self)
        top.grid(row=0, column=0, padx=16, pady=(16, 8), sticky="ew")
        top.grid_columnconfigure(1, weight=1)

        ctk.CTkLabel(top, text=APP_NAME, font=ctk.CTkFont(size=24, weight="bold")).grid(row=0, column=0, padx=16, pady=12, sticky="w")

        self.status_badge = ctk.CTkLabel(top, text="Starting...", font=ctk.CTkFont(size=14, weight="bold"), corner_radius=8,
                                         fg_color="#555555", padx=12, pady=6)
        self.status_badge.grid(row=0, column=1, padx=16, pady=12, sticky="w")

        self.mute_btn = ctk.CTkButton(top, text="Mute Mic", width=120, command=self._on_mute_button)
        self.mute_btn.grid(row=0, column=2, padx=8, pady=12)

        self.listen_toggle_btn = ctk.CTkButton(top, text="Pause Listening", width=140, command=self._on_pause_resume)
        self.listen_toggle_btn.grid(row=0, column=3, padx=8, pady=12)

        self.hide_btn = ctk.CTkButton(top, text="Minimize to Tray", width=140, fg_color="#444444", command=self.hide_to_tray)
        self.hide_btn.grid(row=0, column=4, padx=(8, 16), pady=12)

        # Tabs
        self.tabs = ctk.CTkTabview(self)
        self.tabs.grid(row=1, column=0, padx=16, pady=(0, 16), sticky="nsew")
        self.tabs.add("Dashboard")
        self.tabs.add("Commands")
        self.tabs.add("Settings")

        self._build_dashboard_tab()
        self._build_commands_tab()
        self._build_settings_tab()

    def _build_dashboard_tab(self):
        tab = self.tabs.tab("Dashboard")
        tab.grid_columnconfigure(0, weight=1)
        tab.grid_rowconfigure(2, weight=1)

        info = ctk.CTkLabel(tab, text="Live voice command log. Say the wake word (default: \"it's me\") then a command, or say it in one sentence.",
                            text_color="#bbbbbb")
        info.grid(row=0, column=0, padx=12, pady=(12, 6), sticky="w")

        # Manual test entry
        test_frame = ctk.CTkFrame(tab)
        test_frame.grid(row=1, column=0, padx=12, pady=(0, 8), sticky="ew")
        test_frame.grid_columnconfigure(1, weight=1)
        ctk.CTkLabel(test_frame, text="Test command:").grid(row=0, column=0, padx=10, pady=10, sticky="w")
        self.test_entry = ctk.CTkEntry(test_frame, placeholder_text="Type a phrase, e.g. 'it's me shutdown my pc'")
        self.test_entry.grid(row=0, column=1, padx=10, pady=10, sticky="ew")
        self.test_entry.bind("<Return>", lambda e: self._on_test_command())
        ctk.CTkButton(test_frame, text="Run", width=90, command=self._on_test_command).grid(row=0, column=2, padx=10, pady=10)

        # Log box
        self.log_box = ctk.CTkTextbox(tab, wrap="word", font=ctk.CTkFont(family="Consolas", size=12))
        self.log_box.grid(row=2, column=0, padx=12, pady=(0, 8), sticky="nsew")
        self.log_box.configure(state="disabled")

        # Bottom actions
        bottom = ctk.CTkFrame(tab, fg_color="transparent")
        bottom.grid(row=3, column=0, padx=12, pady=(0, 12), sticky="ew")
        bottom.grid_columnconfigure(0, weight=1)
        self.last_heard_label = ctk.CTkLabel(bottom, text="Last heard: (none)", text_color="#aaaaaa")
        self.last_heard_label.grid(row=0, column=0, sticky="w")
        ctk.CTkButton(bottom, text="Clear Log", width=100, fg_color="#555555", command=self._clear_log).grid(row=0, column=1, padx=8)
        ctk.CTkButton(bottom, text="Cancel Pending Action", width=170, fg_color="#c0392b", hover_color="#a93226",
                      command=self._cancel_pending).grid(row=0, column=2, padx=8)

    def _build_commands_tab(self):
        tab = self.tabs.tab("Commands")
        tab.grid_columnconfigure(0, weight=1)
        tab.grid_rowconfigure(1, weight=1)

        ctk.CTkLabel(tab, text="Map spoken phrases to actions. Changes are saved to config.json.",
                     text_color="#bbbbbb").grid(row=0, column=0, padx=12, pady=(12, 6), sticky="w")

        self.commands_frame = ctk.CTkScrollableFrame(tab)
        self.commands_frame.grid(row=1, column=0, padx=12, pady=8, sticky="nsew")
        self.commands_frame.grid_columnconfigure(0, weight=1)

        btns = ctk.CTkFrame(tab, fg_color="transparent")
        btns.grid(row=2, column=0, padx=12, pady=(0, 12), sticky="ew")
        ctk.CTkButton(btns, text="Add Command", command=self._add_command).grid(row=0, column=0, padx=6)
        ctk.CTkButton(btns, text="Reset to Defaults", fg_color="#555555", command=self._reset_defaults).grid(row=0, column=1, padx=6)

    def _build_settings_tab(self):
        tab = self.tabs.tab("Settings")
        tab.grid_columnconfigure(1, weight=1)

        row = 0
        ctk.CTkLabel(tab, text="Microphone:").grid(row=row, column=0, padx=16, pady=(20, 8), sticky="w")
        self.mic_var = ctk.StringVar(value="default")
        self.mic_menu = ctk.CTkOptionMenu(tab, variable=self.mic_var, values=["default"], width=520)
        self.mic_menu.grid(row=row, column=1, padx=16, pady=(20, 8), sticky="w")
        ctk.CTkButton(tab, text="Refresh", width=90, command=self._refresh_mics).grid(row=row, column=2, padx=16, pady=(20, 8))

        row += 1
        ctk.CTkLabel(tab, text="Recognition engine:").grid(row=row, column=0, padx=16, pady=8, sticky="w")
        self.engine_var = ctk.StringVar(value="vosk")
        self.engine_menu = ctk.CTkOptionMenu(tab, variable=self.engine_var, values=["vosk", "google"], width=220)
        self.engine_menu.grid(row=row, column=1, padx=16, pady=8, sticky="w")

        row += 1
        ctk.CTkLabel(tab, text="Wake word:").grid(row=row, column=0, padx=16, pady=8, sticky="w")
        self.wake_word_entry = ctk.CTkEntry(tab, width=260)
        self.wake_word_entry.grid(row=row, column=1, padx=16, pady=8, sticky="w")

        row += 1
        self.wake_enabled_var = ctk.BooleanVar(value=True)
        ctk.CTkCheckBox(tab, text="Enable wake word (off = continuous command listening)", variable=self.wake_enabled_var).grid(
            row=row, column=1, padx=16, pady=8, sticky="w"
        )

        row += 1
        self.start_min_var = ctk.BooleanVar(value=False)
        ctk.CTkCheckBox(tab, text="Start minimized to tray", variable=self.start_min_var).grid(
            row=row, column=1, padx=16, pady=8, sticky="w"
        )

        row += 1
        self.startup_var = ctk.BooleanVar(value=False)
        ctk.CTkCheckBox(tab, text="Run on Windows startup", variable=self.startup_var).grid(
            row=row, column=1, padx=16, pady=8, sticky="w"
        )

        row += 1
        ctk.CTkLabel(tab, text="Global hotkey:").grid(row=row, column=0, padx=16, pady=8, sticky="w")
        self.hotkey_entry = ctk.CTkEntry(tab, width=260)
        self.hotkey_entry.grid(row=row, column=1, padx=16, pady=8, sticky="w")
        ctk.CTkLabel(tab, text="Default: ctrl+shift+m (mute/unmute mic)", text_color="#aaaaaa").grid(row=row, column=2, padx=8, pady=8, sticky="w")

        row += 1
        ctk.CTkLabel(tab, text="Vosk model path:").grid(row=row, column=0, padx=16, pady=8, sticky="w")
        self.vosk_path_entry = ctk.CTkEntry(tab, width=520)
        self.vosk_path_entry.grid(row=row, column=1, padx=16, pady=8, sticky="w")

        row += 1
        save_frame = ctk.CTkFrame(tab, fg_color="transparent")
        save_frame.grid(row=row, column=1, padx=16, pady=(20, 8), sticky="w")
        ctk.CTkButton(save_frame, text="Save Settings", command=self._save_settings).grid(row=0, column=0, padx=(0, 10))
        ctk.CTkButton(save_frame, text="Apply & Restart Listener", fg_color="#555555", command=self._apply_restart_listener).grid(row=0, column=1, padx=10)

        row += 1
        self.settings_status = ctk.CTkLabel(tab, text="", text_color="#8fd18f")
        self.settings_status.grid(row=row, column=1, padx=16, pady=(4, 8), sticky="w")

        self._refresh_mics()

    # ---------- Config / UI sync ----------

    def _load_config_into_ui(self):
        cfg = self.config
        self.wake_word_entry.delete(0, "end")
        self.wake_word_entry.insert(0, cfg.get("wake_word", "it's me"))
        self.wake_enabled_var.set(bool(cfg.get("wake_word_enabled", True)))
        self.engine_var.set((cfg.get("engine") or "vosk").lower())
        self.start_min_var.set(bool(cfg.get("start_minimized", False)))
        self.startup_var.set(bool(cfg.get("run_on_startup", False)))
        self.hotkey_entry.delete(0, "end")
        self.hotkey_entry.insert(0, cfg.get("hotkey", "ctrl+shift+m"))
        self.vosk_path_entry.delete(0, "end")
        self.vosk_path_entry.insert(0, cfg.get("vosk_model_path", "models/vosk-model-small-en-us-0.15"))

        # mic selection
        mic = cfg.get("microphone_device")
        if mic is None or mic == "" or mic == "default":
            self.mic_var.set("default")
        else:
            # try to find matching entry in menu values
            self.mic_var.set(str(mic))

    def _collect_settings_from_ui(self) -> dict:
        cfg = dict(self.config)
        cfg["wake_word"] = self.wake_word_entry.get().strip() or "it's me"
        cfg["wake_word_enabled"] = bool(self.wake_enabled_var.get())
        cfg["engine"] = self.engine_var.get().strip().lower()
        cfg["start_minimized"] = bool(self.start_min_var.get())
        cfg["run_on_startup"] = bool(self.startup_var.get())
        cfg["hotkey"] = self.hotkey_entry.get().strip() or "ctrl+shift+m"
        cfg["vosk_model_path"] = self.vosk_path_entry.get().strip() or "models/vosk-model-small-en-us-0.15"

        mic_sel = self.mic_var.get()
        if mic_sel == "default":
            cfg["microphone_device"] = None
        else:
            cfg["microphone_device"] = mic_sel
        return cfg

    def _refresh_mics(self):
        devices = get_input_devices()
        values = ["default"]
        for d in devices:
            # store as "index: name"
            label = f"{d['index']}: {d['name']}"
            values.append(label)
        self.mic_menu.configure(values=values)
        # keep current if possible
        current = self.mic_var.get()
        if current not in values:
            # try to match by index prefix
            matched = None
            for v in values:
                if current and v.startswith(str(current).split(":")[0] + ":"):
                    matched = v
                    break
            self.mic_var.set(matched or "default")

    def _save_settings(self):
        cfg = self._collect_settings_from_ui()
        self.config.clear()
        self.config.update(cfg)
        try:
            save_config(self.config)
        except Exception as e:
            logger.exception("Failed to save config")
            messagebox.showerror("Save failed", str(e), parent=self)
            return

        # Apply startup setting
        ok, msg = set_windows_startup(bool(self.config.get("run_on_startup", False)))
        if not ok:
            self._set_settings_status(f"Saved, but startup update failed: {msg}", error=True)
        else:
            self._set_settings_status("Settings saved.")
        self.add_log("(settings)", "Settings saved")

    def _apply_restart_listener(self):
        self._save_settings()
        # The listener loop detects config changes and restarts itself; we also nudge.
        self.add_log("(settings)", "Listener will restart with new settings (automatic).")
        self._set_settings_status("Settings saved. Listener restart will apply automatically.")

    def _set_settings_status(self, text: str, error: bool = False):
        self.settings_status.configure(text=text, text_color=("#e67e73" if error else "#8fd18f"))

    # ---------- Commands tab ----------

    def _refresh_commands_list(self):
        for child in self.commands_frame.winfo_children():
            child.destroy()

        commands = self.config.get("commands", [])
        for idx, cmd in enumerate(commands):
            row = ctk.CTkFrame(self.commands_frame)
            row.grid(row=idx, column=0, padx=6, pady=6, sticky="ew")
            row.grid_columnconfigure(1, weight=1)

            label = cmd.get("label", "(unnamed)")
            action = cmd.get("action", "")
            phrases = ", ".join(cmd.get("phrases", []))

            ctk.CTkLabel(row, text=label, font=ctk.CTkFont(size=14, weight="bold")).grid(row=0, column=0, padx=10, pady=(10, 2), sticky="w")
            ctk.CTkLabel(row, text=f"Action: {action}", text_color="#9ad0ff").grid(row=0, column=1, padx=10, pady=(10, 2), sticky="w")
            ctk.CTkLabel(row, text=f"Phrases: {phrases}", text_color="#cccccc", wraplength=560, justify="left").grid(
                row=1, column=0, columnspan=2, padx=10, pady=(0, 10), sticky="w"
            )

            btns = ctk.CTkFrame(row, fg_color="transparent")
            btns.grid(row=0, column=2, rowspan=2, padx=10, pady=10, sticky="e")
            ctk.CTkButton(btns, text="Edit", width=70, command=lambda i=idx: self._edit_command(i)).grid(row=0, column=0, padx=4)
            ctk.CTkButton(btns, text="Delete", width=70, fg_color="#b03a2e", hover_color="#922b21",
                          command=lambda i=idx: self._delete_command(i)).grid(row=0, column=1, padx=4)

    def _add_command(self):
        def on_save(cmd):
            self.config.setdefault("commands", []).append(cmd)
            save_config(self.config)
            self._refresh_commands_list()
            self.add_log("(settings)", f"Added command: {cmd.get('label')}")
        CommandEditorDialog(self, "Add Command", None, on_save)

    def _edit_command(self, index: int):
        cmds = self.config.get("commands", [])
        if index < 0 or index >= len(cmds):
            return
        original = dict(cmds[index])

        def on_save(cmd):
            cmds[index] = cmd
            save_config(self.config)
            self._refresh_commands_list()
            self.add_log("(settings)", f"Updated command: {cmd.get('label')}")
        CommandEditorDialog(self, "Edit Command", original, on_save)

    def _delete_command(self, index: int):
        cmds = self.config.get("commands", [])
        if index < 0 or index >= len(cmds):
            return
        cmd = cmds[index]
        if not messagebox.askyesno("Delete command", f"Delete command '{cmd.get('label', '')}'?", parent=self):
            return
        del cmds[index]
        save_config(self.config)
        self._refresh_commands_list()
        self.add_log("(settings)", f"Deleted command: {cmd.get('label')}")

    def _reset_defaults(self):
        if not messagebox.askyesno("Reset defaults", "Replace all commands with the default set?", parent=self):
            return
        try:
            # load defaults from bundled config template if present; else hardcode minimal
            defaults = load_config_defaults()
            self.config["commands"] = defaults.get("commands", [])
            save_config(self.config)
            self._refresh_commands_list()
            self.add_log("(settings)", "Commands reset to defaults")
        except Exception as e:
            messagebox.showerror("Reset failed", str(e), parent=self)

    # ---------- Actions ----------

    def _on_mute_button(self):
        self.on_toggle_mute()

    def _on_pause_resume(self):
        # same as mute toggle for the listener
        self.on_toggle_mute()

    def _on_test_command(self):
        text = self.test_entry.get().strip()
        if not text:
            return
        self.test_entry.delete(0, "end")
        self.add_log("(manual)", f"Typed: {text}")
        # Simulate recognition path
        self.on_manual_command(text)

    def _cancel_pending(self):
        cancelled = self.executor.cancel_pending("Cancelled by user")
        if cancelled:
            self.add_log("(manual)", "Cancel requested for pending/destructive action")
        else:
            # Still try OS abort
            from commands import _run_cmd
            ok, _ = _run_cmd(["shutdown", "/a"])
            if ok:
                self.add_log("(manual)", "Shutdown aborted")
            else:
                self.add_log("(manual)", "No pending action to cancel")

    # ---------- Logging / status ----------

    def set_status(self, status: str):
        self._status_text = status
        color = "#555555"
        s = status.lower()
        if "listening for command" in s:
            color = "#d68910"
        elif "listening" in s:
            color = "#1f8f4e"
        elif "paused" in s or "muted" in s:
            color = "#7f8c8d"
        elif "processing" in s:
            color = "#2874a6"
        elif "executing" in s or "countdown" in s:
            color = "#c0392b"
        elif "error" in s:
            color = "#922b21"
        elif "loading" in s:
            color = "#6c3483"
        self.status_badge.configure(text=status, fg_color=color)

    def add_log(self, heard: str, action: str):
        ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        line = f"[{ts}] Heard: {heard} | Action: {action}"
        self._log_entries.append(line)
        if len(self._log_entries) > MAX_LOG_ENTRIES:
            self._log_entries = self._log_entries[-MAX_LOG_ENTRIES:]
        self._render_log()
        # also log to file logger
        logger.info("%s", line)

    def _render_log(self):
        self.log_box.configure(state="normal")
        self.log_box.delete("1.0", "end")
        self.log_box.insert("end", "\n".join(self._log_entries) + ("\n" if self._log_entries else ""))
        self.log_box.see("end")
        self.log_box.configure(state="disabled")

    def _clear_log(self):
        self._log_entries.clear()
        self._render_log()

    # ---------- Event polling ----------

    def _poll_events(self):
        try:
            while True:
                event = self.event_queue.get_nowait()
                self._handle_event(event)
        except queue.Empty:
            pass
        except Exception:
            logger.exception("Error handling GUI event")
        finally:
            if not self._quitting:
                self.after(100, self._poll_events)

    def _handle_event(self, event):
        kind = event[0]
        if kind == "status":
            self.set_status(event[1])
            # keep tray color in sync (main app will also do this, but safe)
        elif kind == "heard":
            text = event[1]
            self.last_heard_label.configure(text=f"Last heard: {text}")
            # Don't add a full log line for every heard phrase to avoid spam; show in status area.
            # But add lightweight log entry for visibility.
            self.add_log(text, "(heard)")
        elif kind == "command":
            heard, cmd = event[1], event[2]
            self.on_manual_command(heard, cmd=cmd, from_listener=True)
        elif kind == "error":
            msg = event[1]
            self.add_log("(system)", f"ERROR: {msg}")
            self.set_status("Error - retrying...")
        elif kind == "info":
            msg = event[1]
            self.add_log("(system)", msg)
        elif kind == "awake":
            # Play a subtle chime on wake word detection
            threading.Thread(target=self._play_chime, daemon=True).start()
        elif kind == "log":
            # ("log", heard, action)
            self.add_log(event[1], event[2])

    def _play_chime(self):
        try:
            import winsound
            # simple subtle beep pattern
            winsound.Beep(880, 120)
            winsound.Beep(1200, 120)
        except Exception:
            # fallback: terminal bell (may do nothing in noconsole)
            try:
                print("\a", end="", flush=True)
            except Exception:
                pass

    # ---------- Window / tray ----------

    def show_window(self):
        self.after(0, self._show_window_main)

    def _show_window_main(self):
        try:
            self.deiconify()
            self.lift()
            self.focus_force()
        except Exception:
            pass

    def hide_to_tray(self):
        try:
            self.withdraw()
        except Exception:
            pass

    def on_close_window(self):
        # Minimize to tray instead of quitting
        self.hide_to_tray()
        self.add_log("(system)", "Window hidden to tray (app still running)")

    def quit_app(self):
        self._quitting = True
        try:
            self.destroy()
        except Exception:
            pass


def load_config_defaults() -> dict:
    # Default config matching the shipped config.json structure
    return {
        "wake_word": "it's me",
        "wake_word_enabled": True,
        "engine": "vosk",
        "microphone_device": None,
        "start_minimized": False,
        "run_on_startup": False,
        "hotkey": "ctrl+shift+m",
        "vosk_model_path": "models/vosk-model-small-en-us-0.15",
        "commands": [
            {"phrases": ["shutdown my pc", "shut down computer", "shutdown computer", "shut down my pc"], "action": "shutdown", "label": "Shutdown PC"},
            {"phrases": ["restart my pc", "restart computer", "reboot my pc", "reboot computer"], "action": "restart", "label": "Restart PC"},
            {"phrases": ["abort shutdown", "cancel shutdown", "stop shutdown"], "action": "abort_shutdown", "label": "Abort Shutdown"},
            {"phrases": ["sleep my pc", "sleep computer", "put pc to sleep"], "action": "sleep", "label": "Sleep PC"},
            {"phrases": ["lock my pc", "lock computer", "lock the pc"], "action": "lock", "label": "Lock PC"},
            {"phrases": ["mute volume", "mute sound", "mute audio"], "action": "mute_volume", "label": "Mute Volume"},
            {"phrases": ["unmute volume", "unmute sound", "unmute audio"], "action": "unmute_volume", "label": "Unmute Volume"},
        ],
    }
