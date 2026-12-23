import ctypes
import logging
import os
import queue
import sys
import threading
import time
from logging.handlers import RotatingFileHandler

# Ensure working directory is app directory (helps when launched from shortcuts/startup)
if getattr(sys, "frozen", False):
    APP_DIR = os.path.dirname(os.path.abspath(sys.executable))
else:
    APP_DIR = os.path.dirname(os.path.abspath(__file__))
os.chdir(APP_DIR)
if APP_DIR not in sys.path:
    sys.path.insert(0, APP_DIR)

from commands import CommandExecutor, match_command  # noqa: E402
from gui import APP_NAME, AppGUI, config_path, load_config, save_config, load_config_defaults  # noqa: E402
from listener import VoiceListener  # noqa: E402
from tray import TrayController  # noqa: E402


LOG_FILE = os.path.join(APP_DIR, "app.log")
SINGLE_INSTANCE_MUTEX_NAME = "Local\\VoicePCAssistant_SingleInstanceMutex"


def setup_logging():
    logger = logging.getLogger("voice_pc")
    logger.setLevel(logging.INFO)
    formatter = logging.Formatter("%(asctime)s [%(levelname)s] %(name)s: %(message)s")

    # Rotating file handler (1 MB x 3 backups)
    file_handler = RotatingFileHandler(LOG_FILE, maxBytes=1_000_000, backupCount=3, encoding="utf-8")
    file_handler.setFormatter(formatter)
    file_handler.setLevel(logging.INFO)
    logger.addHandler(file_handler)

    # Console handler (useful when running from terminal)
    console = logging.StreamHandler(sys.stdout)
    console.setFormatter(formatter)
    console.setLevel(logging.INFO)
    logger.addHandler(console)

    # Reduce noisy libs
    logging.getLogger("comtypes").setLevel(logging.WARNING)
    return logger


def acquire_single_instance_lock():
    """
    Prevent multiple instances. Returns handle on success, None if already running.
    Uses a Windows named mutex.
    """
    if os.name != "nt":
        # Fallback: lock file
        lock_path = os.path.join(APP_DIR, ".app.lock")
        try:
            fd = os.open(lock_path, os.O_CREAT | os.O_EXCL | os.O_RDWR)
            os.write(fd, str(os.getpid()).encode("utf-8"))
            return ("file", fd, lock_path)
        except FileExistsError:
            # stale lock? check if pid alive is tricky cross-platform; assume running
            return None
        except Exception:
            return ("none", None, None)

    try:
        kernel32 = ctypes.windll.kernel32
        handle = kernel32.CreateMutexW(None, False, SINGLE_INSTANCE_MUTEX_NAME)
        last_error = kernel32.GetLastError()
        ERROR_ALREADY_EXISTS = 183
        if last_error == ERROR_ALREADY_EXISTS:
            # Another instance is running
            try:
                kernel32.CloseHandle(handle)
            except Exception:
                pass
            return None
        return ("mutex", handle, None)
    except Exception as e:
        # If we can't create mutex, don't block startup
        logging.getLogger("voice_pc").warning("Could not create single-instance mutex: %s", e)
        return ("none", None, None)


def release_single_instance_lock(lock):
    if not lock:
        return
    kind = lock[0]
    try:
        if kind == "mutex":
            handle = lock[1]
            if handle:
                ctypes.windll.kernel32.ReleaseMutex(handle)
                ctypes.windll.kernel32.CloseHandle(handle)
        elif kind == "file":
            fd, lock_path = lock[1], lock[2]
            try:
                os.close(fd)
            except Exception:
                pass
            try:
                if lock_path and os.path.exists(lock_path):
                    os.remove(lock_path)
            except Exception:
                pass
    except Exception:
        pass


def ensure_config_exists():
    path = config_path()
    if not os.path.exists(path):
        cfg = load_config_defaults()
        save_config(cfg)
        return cfg
    try:
        return load_config()
    except Exception:
        # If config is corrupted, back it up and recreate
        try:
            backup = path + ".bak"
            if os.path.exists(path):
                os.replace(path, backup)
        except Exception:
            pass
        cfg = load_config_defaults()
        save_config(cfg)
        return cfg


def main():
    logger = setup_logging()
    logger.info("Starting %s", APP_NAME)

    lock = acquire_single_instance_lock()
    if lock is None:
        # Another instance is already running
        logger.warning("Another instance is already running. Exiting.")
        try:
            # Show a simple message box on Windows
            if os.name == "nt":
                ctypes.windll.user32.MessageBoxW(
                    None,
                    "Voice PC Assistant is already running.\nCheck the system tray.",
                    APP_NAME,
                    0x40,  # MB_ICONINFORMATION
                )
        except Exception:
            pass
        sys.exit(0)

    config = ensure_config_exists()
    event_q: "queue.Queue" = queue.Queue()

    # GUI will be created first because we need its callbacks for thread-safe updates
    app = None
    tray = None
    listener = None
    hotkey_manager = {"registered": None}

    def get_config():
        return config

    def gui_log(heard: str, action: str):
        event_q.put(("log", heard, action))

    def gui_status(status: str):
        event_q.put(("status", status))

    # Countdown callback is called from executor thread -> schedule popup on GUI thread
    def countdown_callback(action_name: str, seconds: int, cancel_fn):
        def show():
            try:
                from gui import CountdownDialog
                CountdownDialog(app, action_name, seconds, cancel_fn, executor.get_countdown_remaining)
            except Exception:
                logger.exception("Failed to show countdown dialog")
        try:
            app.after(0, show)
        except Exception:
            logger.exception("Failed to schedule countdown dialog")

    executor = CommandExecutor(
        status_callback=gui_status,
        log_callback=gui_log,
        countdown_callback=countdown_callback,
    )

    def on_manual_command(text: str, cmd: dict = None, from_listener: bool = False):
        """
        Handle a recognized/typed command. Runs matching on GUI thread context when called from GUI,
        but may be scheduled from event handler. Execution itself is safe.
        """
        try:
            if cmd is None:
                cmd = match_command(text, config.get("commands", []))
            if not cmd:
                if not from_listener:
                    event_q.put(("info", f"No matching command for: '{text}'"))
                return
            action = cmd.get("action")
            label = cmd.get("label", action)
            # Log the match (the executor will also log action result)
            event_q.put(("info", f"Matched command: {label} ({action})"))
            # Run execution in a worker thread so GUI never blocks
            def run():
                try:
                    executor.execute(action, heard=text)
                except Exception:
                    logger.exception("Command execution failed")
                    event_q.put(("error", f"Failed to execute action: {action}"))
            threading.Thread(target=run, daemon=True, name="exec-action").start()
        except Exception:
            logger.exception("on_manual_command failed")

    def on_toggle_mute():
        muted = listener.toggle_pause() if listener else False
        # Update GUI status/button
        def update():
            try:
                app._muted = muted
                if muted:
                    app.mute_btn.configure(text="Unmute Mic")
                    app.listen_toggle_btn.configure(text="Resume Listening")
                    app.set_status("Paused/Muted")
                else:
                    app.mute_btn.configure(text="Mute Mic")
                    app.listen_toggle_btn.configure(text="Pause Listening")
                    app.set_status("Listening")
                if tray:
                    tray.update_icon(muted=muted, listening=not muted)
            except Exception:
                pass
        try:
            app.after(0, update)
        except Exception:
            pass

    def on_quit_app():
        logger.info("Quit requested")
        try:
            if listener:
                listener.stop()
        except Exception:
            pass
        try:
            if tray:
                tray.stop()
        except Exception:
            pass
        try:
            unregister_hotkey(hotkey_manager)
        except Exception:
            pass
        try:
            app.after(0, app.quit_app)
        except Exception:
            try:
                app.quit_app()
            except Exception:
                pass

    def on_show_window():
        try:
            app.show_window()
        except Exception:
            pass

    # Create GUI
    # We need a dummy listener placeholder for GUI callbacks; set real listener after.
    class _ListenerProxy:
        def __init__(self):
            self._real = None
        def toggle_pause(self):
            if self._real:
                return self._real.toggle_pause()
            return False
        def pause(self):
            if self._real:
                self._real.pause()
        def resume(self):
            if self._real:
                self._real.resume()
        def is_paused(self):
            return self._real.is_paused() if self._real else False
        def stop(self):
            if self._real:
                self._real.stop()

    listener_proxy = _ListenerProxy()

    app = AppGUI(
        config=config,
        event_queue=event_q,
        executor=executor,
        listener=listener_proxy,
        on_quit_app=on_quit_app,
        on_toggle_mute=on_toggle_mute,
        on_manual_command=on_manual_command,
    )

    # Now create real listener
    listener = VoiceListener(config=config, event_queue=event_q, get_config_callable=get_config)
    listener_proxy._real = listener

    # Tray
    tray = TrayController(
        on_show=on_show_window,
        on_quit=on_quit_app,
        on_toggle_mute=on_toggle_mute,
        get_muted=lambda: listener.is_paused(),
    )
    tray.run_detached()

    # Hotkey registration (optional; don't fail app if unavailable)
    register_hotkey(config.get("hotkey", "ctrl+shift+m"), on_toggle_mute, hotkey_manager, logger)

    # Start listener
    listener.start()

    # Start minimized if configured
    if config.get("start_minimized", False):
        app.after(200, app.hide_to_tray)
        event_q.put(("info", "Started minimized to tray"))
    else:
        event_q.put(("info", "App started"))

    # Periodically sync tray icon with state
    def sync_tray():
        try:
            if tray and listener:
                tray.update_icon(muted=listener.is_paused(), listening=not listener.is_paused())
        except Exception:
            pass
        finally:
            try:
                app.after(2000, sync_tray)
            except Exception:
                pass
    app.after(2000, sync_tray)

    # Watch config for hotkey changes (simple polling via after; cheap)
    def watch_config_changes():
        try:
            desired = (config.get("hotkey") or "ctrl+shift+m").strip().lower()
            current = hotkey_manager.get("registered")
            if desired != current:
                register_hotkey(desired, on_toggle_mute, hotkey_manager, logger)
        except Exception:
            pass
        finally:
            try:
                app.after(3000, watch_config_changes)
            except Exception:
                pass
    app.after(3000, watch_config_changes)

    logger.info("Entering GUI main loop")
    try:
        app.mainloop()
    finally:
        logger.info("Shutting down")
        try:
            listener.stop()
        except Exception:
            pass
        try:
            tray.stop()
        except Exception:
            pass
        try:
            unregister_hotkey(hotkey_manager)
        except Exception:
            pass
        release_single_instance_lock(lock)
        logger.info("Exit complete")


def register_hotkey(hotkey: str, callback, manager: dict, logger: logging.Logger):
    """Register a global hotkey. Best-effort; failures are logged."""
    unregister_hotkey(manager)
    hotkey = (hotkey or "").strip().lower()
    if not hotkey:
        return
    try:
        import keyboard  # type: ignore

        def _cb():
            try:
                callback()
            except Exception:
                logger.exception("Hotkey callback failed")

        keyboard.add_hotkey(hotkey, _cb)
        manager["registered"] = hotkey
        manager["keyboard"] = keyboard
        logger.info("Registered global hotkey: %s", hotkey)
    except Exception as e:
        # Common on systems without admin / restricted environments
        manager["registered"] = None
        logger.warning("Could not register global hotkey '%s': %s", hotkey, e)


def unregister_hotkey(manager: dict):
    try:
        hotkey = manager.get("registered")
        kb = manager.get("keyboard")
        if kb and hotkey:
            try:
                kb.remove_hotkey(hotkey)
            except Exception:
                # fallback: clear all if needed (but avoid clearing others) - just ignore
                pass
    except Exception:
        pass
    manager["registered"] = None


if __name__ == "__main__":
    main()
