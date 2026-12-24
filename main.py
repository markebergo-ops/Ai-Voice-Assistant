import ctypes
import logging
import os
import queue
import sys
import threading
from logging.handlers import RotatingFileHandler

if getattr(sys, "frozen", False):
    APP_DIR = os.path.dirname(os.path.abspath(sys.executable))
else:
    APP_DIR = os.path.dirname(os.path.abspath(__file__))
os.chdir(APP_DIR)
if APP_DIR not in sys.path:
    sys.path.insert(0, APP_DIR)

from commands import CommandExecutor  # noqa: E402
from config import load_config  # noqa: E402
from gui import APP_NAME, AppGUI, CountdownDialog  # noqa: E402
from listener import VoiceListener  # noqa: E402
from tray import TrayController  # noqa: E402


LOG_FILE = os.path.join(APP_DIR, "app.log")
SINGLE_INSTANCE_MUTEX_NAME = "Local\\VoicePCAssistant_SingleInstanceMutex"


def setup_logging():
    logger = logging.getLogger("voice_pc")
    logger.setLevel(logging.INFO)
    formatter = logging.Formatter("%(asctime)s [%(levelname)s] %(name)s: %(message)s")
    file_handler = RotatingFileHandler(LOG_FILE, maxBytes=1_000_000, backupCount=3, encoding="utf-8")
    file_handler.setFormatter(formatter)
    logger.addHandler(file_handler)
    console = logging.StreamHandler(sys.stdout)
    console.setFormatter(formatter)
    logger.addHandler(console)
    logging.getLogger("comtypes").setLevel(logging.WARNING)
    return logger


def acquire_single_instance_lock():
    if os.name != "nt":
        lock_path = os.path.join(APP_DIR, ".app.lock")
        try:
            fd = os.open(lock_path, os.O_CREAT | os.O_EXCL | os.O_RDWR)
            os.write(fd, str(os.getpid()).encode("utf-8"))
            return ("file", fd, lock_path)
        except FileExistsError:
            return None
        except Exception:
            return ("none", None, None)
    try:
        kernel32 = ctypes.windll.kernel32
        handle = kernel32.CreateMutexW(None, False, SINGLE_INSTANCE_MUTEX_NAME)
        if kernel32.GetLastError() == 183:  # ERROR_ALREADY_EXISTS
            kernel32.CloseHandle(handle)
            return None
        return ("mutex", handle, None)
    except Exception as e:
        logging.getLogger("voice_pc").warning("Could not create single-instance mutex: %s", e)
        return ("none", None, None)


def release_single_instance_lock(lock):
    if not lock:
        return
    try:
        if lock[0] == "mutex" and lock[1]:
            ctypes.windll.kernel32.ReleaseMutex(lock[1])
            ctypes.windll.kernel32.CloseHandle(lock[1])
        elif lock[0] == "file":
            try:
                os.close(lock[1])
            except Exception:
                pass
            if lock[2] and os.path.exists(lock[2]):
                os.remove(lock[2])
    except Exception:
        pass


def register_hotkey(hotkey: str, callback, manager: dict, logger: logging.Logger):
    unregister_hotkey(manager)
    hotkey = (hotkey or "").strip().lower()
    if not hotkey:
        return
    try:
        import keyboard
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
        manager["registered"] = None
        logger.warning("Could not register global hotkey '%s': %s", hotkey, e)


def unregister_hotkey(manager: dict):
    try:
        if manager.get("keyboard") and manager.get("registered"):
            manager["keyboard"].remove_hotkey(manager["registered"])
    except Exception:
        pass
    manager["registered"] = None


APP_VERSION = "3.0.0"


def main():
    logger = setup_logging()
    logger.info("Starting %s v%s", APP_NAME, APP_VERSION)

    lock = acquire_single_instance_lock()
    if lock is None:
        logger.warning("Another instance is already running. Exiting.")
        if os.name == "nt":
            try:
                ctypes.windll.user32.MessageBoxW(None, "Voice PC Assistant is already running.\nCheck the system tray.",
                                                 APP_NAME, 0x40)
            except Exception:
                pass
        sys.exit(0)

    config = load_config()
    event_q: "queue.Queue" = queue.Queue()
    app = None
    tray = None
    listener = None
    hotkey_manager = {"registered": None}

    def get_config():
        return config

    def gui_log(heard, action):
        event_q.put(("log", heard, action))

    def gui_status(status):
        event_q.put(("status", status))

    def countdown_callback(action_name, seconds, cancel_fn):
        def show():
            try:
                CountdownDialog(app, action_name, seconds, cancel_fn, executor.get_countdown_remaining)
            except Exception:
                logger.exception("Failed to show countdown dialog")
        try:
            app.after(0, show)
        except Exception:
            pass

    executor = CommandExecutor(status_callback=gui_status, log_callback=gui_log, countdown_callback=countdown_callback)

    def on_manual_command(text: str, cmd: dict = None, from_listener: bool = False):
        try:
            if cmd is None:
                from commands import match_command
                cmd = match_command(text, config.get("commands", []))
            if not cmd:
                if not from_listener:
                    event_q.put(("info", f"No matching command for: '{text}'"))
                return
            def run():
                try:
                    executor.execute(cmd.get("action", ""), heard=text, params=cmd.get("params"))
                except Exception:
                    logger.exception("Command execution failed")
                    event_q.put(("error", f"Failed to execute action: {cmd.get('action')}"))
            threading.Thread(target=run, daemon=True, name="exec-action").start()
        except Exception:
            logger.exception("on_manual_command failed")

    def on_toggle_mute():
        muted = listener.toggle_pause() if listener else False
        def update():
            try:
                if muted:
                    app.mute_btn.configure(text="Unmute Mic")
                    app.set_status("Paused/Muted")
                else:
                    app.mute_btn.configure(text="Mute Mic")
                    app.set_status("Listening")
                if tray:
                    tray.update_icon(muted=muted, listening=not muted)
            except Exception:
                pass
        try:
            app.after(0, update)
        except Exception:
            pass

    def on_capture_toggle() -> bool:
        if not listener:
            return False
        capturing = not listener.is_capturing()
        if capturing:
            listener.start_capture()
        else:
            listener.stop_capture()
        return capturing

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

    class _ListenerProxy:
        def __init__(self):
            self._real = None
        def toggle_pause(self):
            return self._real.toggle_pause() if self._real else False
        def pause(self):
            if self._real: self._real.pause()
        def resume(self):
            if self._real: self._real.resume()
        def is_paused(self):
            return self._real.is_paused() if self._real else False
        def stop(self):
            if self._real: self._real.stop()
        def start_capture(self):
            if self._real: self._real.start_capture()
        def stop_capture(self):
            if self._real: self._real.stop_capture()
        def is_capturing(self):
            return self._real.is_capturing() if self._real else False
        def trigger_restart(self):
            if self._real: self._real.trigger_restart()
        def resolve_confirmation(self, approved):
            if self._real: self._real.resolve_confirmation(approved)
        def update_config(self, new_config):
            config.clear(); config.update(new_config)

    proxy = _ListenerProxy()

    def on_status_change(status: str):
        try:
            if tray:
                tray.update_state(status, wake_word=config.get("wake_word", ""))
        except Exception:
            pass

    app = AppGUI(config=config, event_queue=event_q, executor=executor, listener=proxy,
                 on_quit_app=on_quit_app, on_toggle_mute=on_toggle_mute,
                 on_manual_command=on_manual_command, on_capture_toggle=on_capture_toggle,
                 on_confirm_response=lambda approved: listener and listener.resolve_confirmation(approved),
                 on_status_change=on_status_change)

    listener = VoiceListener(config=config, event_queue=event_q, get_config_callable=get_config)
    proxy._real = listener

    tray = TrayController(on_show=on_show_window, on_quit=on_quit_app,
                          on_toggle_mute=on_toggle_mute, get_muted=lambda: listener.is_paused())
    tray.run_detached()
    register_hotkey(config.get("hotkey", "ctrl+shift+m"), on_toggle_mute, hotkey_manager, logger)
    listener.start()

    if not config.get("first_run_complete", False):
        app.after(350, app.show_first_run_wizard)

    if config.get("start_minimized", False):
        app.after(200, app.hide_to_tray)
        event_q.put(("info", f"Started minimized to tray (v{APP_VERSION})"))
    else:
        event_q.put(("info", f"App started (v{APP_VERSION})"))

    def sync_tray():
        # Keep tray in sync with mute state as a safety net (status events also update it).
        try:
            if tray and listener and listener.is_paused():
                tray.update_state("Paused/Muted", wake_word=config.get("wake_word", ""))
        except Exception:
            pass
        finally:
            try:
                app.after(3000, sync_tray)
            except Exception:
                pass
    app.after(3000, sync_tray)

    def watch_hotkey():
        try:
            desired = (config.get("hotkey") or "ctrl+shift+m").strip().lower()
            if desired != hotkey_manager.get("registered"):
                register_hotkey(desired, on_toggle_mute, hotkey_manager, logger)
        except Exception:
            pass
        finally:
            try:
                app.after(3000, watch_hotkey)
            except Exception:
                pass
    app.after(3000, watch_hotkey)

    logger.info("Entering GUI main loop")
    try:
        app.mainloop()
    finally:
        logger.info("Shutting down")
        try: listener.stop()
        except Exception: pass
        try: tray.stop()
        except Exception: pass
        try: unregister_hotkey(hotkey_manager)
        except Exception: pass
        release_single_instance_lock(lock)
        logger.info("Exit complete")


if __name__ == "__main__":
    main()
