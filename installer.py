"""Voice PC Assistant - Windows setup installer.

Bundled into a single setup EXE by build_installer.ps1.
Installs the app, Vosk offline model, config, desktop/Start Menu shortcuts,
and configures background autostart on Windows login (per-user, no admin needed).
"""

import json
import os
import queue
import shutil
import subprocess
import sys
import threading
import tkinter as tk
from tkinter import messagebox, ttk

VERSION = "2.0.0"
APP_NAME = "VoicePCAssistant"
REG_RUN_PATH = r"Software\Microsoft\Windows\CurrentVersion\Run"
LOG_PATH = os.path.join(os.environ.get("LOCALAPPDATA") or os.path.expanduser("~"), APP_NAME, "setup.log")


def setup_log(msg: str):
    try:
        os.makedirs(os.path.dirname(LOG_PATH), exist_ok=True)
        from datetime import datetime
        with open(LOG_PATH, "a", encoding="utf-8") as f:
            f.write(f"[{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}] {msg}\n")
    except Exception:
        pass


def payload_root() -> str:
    """Root containing app/VoicePCAssistant.exe, config.json, models/."""
    if getattr(sys, "frozen", False):
        return getattr(sys, "_MEIPASS", os.path.dirname(os.path.abspath(sys.executable)))
    return os.path.dirname(os.path.abspath(__file__))


def local_appdata() -> str:
    return os.environ.get("LOCALAPPDATA") or os.path.join(os.path.expanduser("~"), "AppData", "Local")


def create_shortcut(lnk_path: str, target: str, workdir: str, description: str) -> bool:
    ps = (
        "$w=New-Object -ComObject WScript.Shell; "
        f"$s=$w.CreateShortcut('{lnk_path}'); "
        f"$s.TargetPath='{target}'; "
        f"$s.WorkingDirectory='{workdir}'; "
        f"$s.IconLocation='{target},0'; "
        f"$s.Description='{description}'; "
        "$s.Save()"
    )
    result = subprocess.run(
        ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", ps],
        capture_output=True,
        text=True,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    if result.returncode != 0:
        raise RuntimeError(f"Shortcut creation failed: {result.stderr.strip()}")
    return True


def stop_running_app():
    subprocess.run(
        ["taskkill.exe", "/IM", f"{APP_NAME}.exe", "/F"],
        capture_output=True,
        text=True,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )


def install_app(q: "queue.Queue", install_dir: str, launch_after: bool):
    root = payload_root()
    bundled_exe = os.path.join(root, "app", f"{APP_NAME}.exe")
    bundled_config = os.path.join(root, "config.json")
    bundled_models = os.path.join(root, "models")
    exe_dst = os.path.join(install_dir, f"{APP_NAME}.exe")
    config_dst = os.path.join(install_dir, "config.json")
    models_dst = os.path.join(install_dir, "models")

    try:
        setup_log(f"Starting setup v{VERSION}")
        q.put(("status", "Preparing..."))
        if not os.path.isfile(bundled_exe):
            raise FileNotFoundError(f"Bundled app not found: {bundled_exe}")

        q.put(("log", "Closing any running Voice PC Assistant instance..."))
        stop_running_app()

        q.put(("status", "Creating install folder..."))
        os.makedirs(install_dir, exist_ok=True)

        # Backup existing app/config so a failed install can be rolled back
        backup_dir = os.path.join(install_dir, ".setup-backup")
        if os.path.isfile(exe_dst) or os.path.isfile(config_dst):
            try:
                if os.path.isdir(backup_dir):
                    shutil.rmtree(backup_dir, ignore_errors=True)
                os.makedirs(backup_dir, exist_ok=True)
                if os.path.isfile(exe_dst):
                    shutil.copy2(exe_dst, os.path.join(backup_dir, f"{APP_NAME}.exe"))
                if os.path.isfile(config_dst):
                    shutil.copy2(config_dst, os.path.join(backup_dir, "config.json"))
            except Exception:
                pass

        try:
            q.put(("status", "Copying application..."))
            shutil.copy2(bundled_exe, exe_dst)
            q.put(("log", f"Installed app: {exe_dst}"))

            q.put(("status", "Configuring settings..."))
            # Load defaults from bundled v2 config; migrate existing user config if present
            try:
                from config import migrate_config
            except Exception:
                migrate_config = None
            with open(bundled_config, "r", encoding="utf-8") as f:
                defaults = json.load(f)
            if os.path.isfile(config_dst):
                try:
                    with open(config_dst, "r", encoding="utf-8") as f:
                        existing = json.load(f)
                    if migrate_config:
                        cfg = migrate_config(existing)
                    else:
                        cfg = dict(defaults)
                        for k, v in existing.items():
                            if k in defaults or k == "commands":
                                cfg[k] = v
                    q.put(("log", "Preserved your wake word, commands, and settings"))
                except Exception:
                    cfg = defaults
                    q.put(("log", "Existing config could not be read; using defaults"))
            else:
                cfg = defaults
            cfg["start_minimized"] = True
            cfg["run_on_startup"] = True
            with open(config_dst, "w", encoding="utf-8") as f:
                json.dump(cfg, f, indent=2)
                f.write("\n")
            q.put(("log", "Background startup enabled (start minimized to tray)"))

            q.put(("status", "Installing offline speech model..."))
            if os.path.isdir(bundled_models):
                # Only copy if missing or older to keep reinstall fast
                if os.path.isdir(models_dst):
                    for src_root, dirs, files in os.walk(bundled_models):
                        rel = os.path.relpath(src_root, bundled_models)
                        dst_root = os.path.join(models_dst, rel) if rel != "." else models_dst
                        os.makedirs(dst_root, exist_ok=True)
                        for fn in files:
                            src_f = os.path.join(src_root, fn)
                            dst_f = os.path.join(dst_root, fn)
                            if not os.path.exists(dst_f) or os.path.getsize(dst_f) != os.path.getsize(src_f):
                                shutil.copy2(src_f, dst_f)
                else:
                    shutil.copytree(bundled_models, models_dst)
                q.put(("log", "Offline Vosk model installed"))
            else:
                q.put(("log", "WARNING: bundled model not found; switch engine to Google in Settings or run setup.ps1"))

            q.put(("status", "Creating shortcuts..."))
            desktop = os.path.join(os.path.expanduser("~"), "Desktop")
            if not os.path.isdir(desktop):
                desktop = os.path.join(os.environ.get("PUBLIC", "C:\\Users\\Public"), "Desktop")
            create_shortcut(os.path.join(desktop, f"{APP_NAME}.lnk"), exe_dst, install_dir, "Voice PC Assistant")
            q.put(("log", f"Desktop shortcut: {os.path.join(desktop, f'{APP_NAME}.lnk')}"))

            start_menu = os.environ.get("APPDATA")
            if start_menu:
                sm_dir = os.path.join(start_menu, "Microsoft", "Windows", "Start Menu", "Programs")
                if os.path.isdir(sm_dir):
                    create_shortcut(os.path.join(sm_dir, f"{APP_NAME}.lnk"), exe_dst, install_dir, "Voice PC Assistant")

            q.put(("status", "Enabling autostart..."))
            import winreg
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, REG_RUN_PATH, 0, winreg.KEY_SET_VALUE) as key:
                winreg.SetValueEx(key, APP_NAME, 0, winreg.REG_SZ, f'"{exe_dst}"')
            q.put(("log", "Autostart on Windows login enabled (HKCU Run)"))

            if launch_after:
                q.put(("status", "Launching app..."))
                subprocess.Popen([exe_dst], cwd=install_dir, close_fds=True)
                q.put(("log", "App launched in background (system tray)"))

            if os.path.isdir(backup_dir):
                shutil.rmtree(backup_dir, ignore_errors=True)
            setup_log(f"Setup v{VERSION} completed successfully")
            q.put(("done", "Installation complete!"))
        except Exception:
            # Roll back app and config to their pre-install state
            try:
                if os.path.isfile(os.path.join(backup_dir, f"{APP_NAME}.exe")):
                    shutil.copy2(os.path.join(backup_dir, f"{APP_NAME}.exe"), exe_dst)
                elif os.path.isfile(exe_dst):
                    os.remove(exe_dst)
                if os.path.isfile(os.path.join(backup_dir, "config.json")):
                    shutil.copy2(os.path.join(backup_dir, "config.json"), config_dst)
                elif os.path.isfile(config_dst):
                    os.remove(config_dst)
            except Exception:
                pass
            raise
    except Exception as e:
        setup_log(f"Setup v{VERSION} FAILED: {e}")
        q.put(("error", str(e)))


class InstallerUI(tk.Tk):
    def __init__(self):
        super().__init__()
        self.title(f"Voice PC Assistant Setup v{VERSION}")
        self.geometry("640x430")
        self.resizable(False, False)
        self.configure(bg="#1e1e1e")

        style = ttk.Style(self)
        try:
            style.theme_use("clam")
        except Exception:
            pass
        style.configure("TProgressbar", troughcolor="#2b2b2b", background="#2ecc71", borderwidth=0)
        style.configure("TButton", padding=6)

        tk.Label(self, text="Voice PC Assistant", bg="#1e1e1e", fg="#ffffff",
                 font=("Segoe UI", 20, "bold")).pack(anchor="w", padx=24, pady=(22, 2))
        tk.Label(self, text=f"Setup v{VERSION}  •  Background voice commands for Windows",
                 bg="#1e1e1e", fg="#9ad0ff").pack(anchor="w", padx=24, pady=(0, 14))

        info = (
            "This will install:\n"
            "  • Voice PC Assistant application\n"
            "  • Offline Vosk speech recognition model\n"
            "  • Desktop & Start Menu shortcuts\n"
            "  • Automatic background startup when you sign in\n\n"
            f"Install location: {os.path.join(local_appdata(), APP_NAME)}"
        )
        tk.Label(self, text=info, bg="#1e1e1e", fg="#cccccc", justify="left",
                 font=("Segoe UI", 10)).pack(anchor="w", padx=24, pady=(0, 14))

        self.status_var = tk.StringVar(value="Ready to install")
        tk.Label(self, textvariable=self.status_var, bg="#1e1e1e", fg="#2ecc71",
                 font=("Segoe UI", 11, "bold")).pack(anchor="w", padx=24, pady=(0, 6))

        self.progress = ttk.Progressbar(self, mode="indeterminate", length=590)
        self.progress.pack(padx=24, pady=(0, 12))

        self.log = tk.Text(self, bg="#141414", fg="#dddddd", height=8, wrap="word",
                           font=("Consolas", 9), relief="flat", padx=10, pady=8)
        self.log.pack(padx=24, pady=(0, 14), fill="both", expand=True)
        self.log.insert("end", "Click 'Install' to begin.\n")
        self.log.configure(state="disabled")

        btn_frame = tk.Frame(self, bg="#1e1e1e")
        btn_frame.pack(anchor="e", padx=24, pady=(0, 20))
        self.install_btn = tk.Button(btn_frame, text="Install", width=14,
                                     bg="#2ecc71", fg="#111111", relief="flat",
                                     font=("Segoe UI", 10, "bold"), command=lambda: self.start_install(True))
        self.install_btn.pack(side="right", padx=(8, 0))
        tk.Button(btn_frame, text="Close", width=10, bg="#444444", fg="#ffffff",
                  relief="flat", command=self.destroy).pack(side="right")

        self.q: "queue.Queue" = queue.Queue()
        self.after(80, self._poll)

    def _append(self, msg: str):
        self.log.configure(state="normal")
        self.log.insert("end", msg + "\n")
        self.log.see("end")
        self.log.configure(state="disabled")

    def start_install(self, launch_after: bool):
        self.install_btn.configure(state="disabled")
        self.progress.start(12)
        self.status_var.set("Installing...")
        install_dir = os.path.join(local_appdata(), APP_NAME)
        t = threading.Thread(target=install_app, args=(self.q, install_dir, launch_after), daemon=True)
        t.start()

    def _poll(self):
        try:
            while True:
                kind, msg = self.q.get_nowait()
                if kind == "status":
                    self.status_var.set(msg)
                elif kind == "log":
                    self._append(msg)
                elif kind == "done":
                    self.progress.stop()
                    self.status_var.set(msg)
                    self._append(msg)
                    messagebox.showinfo("Installation complete",
                                        "Voice PC Assistant is installed and will start automatically when you sign in.\n"
                                        "It is running in the system tray.", parent=self)
                    self.install_btn.configure(state="normal", text="Reinstall")
                elif kind == "error":
                    self.progress.stop()
                    self.status_var.set("Installation failed")
                    self._append("ERROR: " + msg)
                    messagebox.showerror("Installation failed", msg, parent=self)
                    self.install_btn.configure(state="normal")
        except queue.Empty:
            pass
        finally:
            self.after(80, self._poll)


def main():
    if "--silent" in sys.argv:
        q: "queue.Queue" = queue.Queue()
        install_dir = os.path.join(local_appdata(), APP_NAME)
        t = threading.Thread(target=install_app, args=(q, install_dir, True), daemon=True)
        t.start()
        while True:
            try:
                kind, msg = q.get(timeout=0.2)
            except queue.Empty:
                if not t.is_alive():
                    break
                continue
            print(f"[{kind}] {msg}", flush=True)
            if kind in ("done", "error"):
                break
        return
    app = InstallerUI()
    app.mainloop()


if __name__ == "__main__":
    main()
