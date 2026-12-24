import logging
import threading
from typing import Callable, Optional

from PIL import Image, ImageDraw

logger = logging.getLogger("voice_pc")


def create_tray_image(color: str = "#2ecc71", size: int = 64) -> Image.Image:
    """Create a simple microphone-like tray icon image."""
    img = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    pad = size * 0.12
    # outer circle
    d.ellipse((pad, pad, size - pad, size - pad), fill=(30, 30, 30, 255), outline=(80, 80, 80, 255), width=2)
    # mic body
    mic_w = size * 0.22
    mic_h = size * 0.34
    mic_x = (size - mic_w) / 2
    mic_y = size * 0.22
    d.rounded_rectangle((mic_x, mic_y, mic_x + mic_w, mic_y + mic_h), radius=mic_w / 2, fill=color)
    # mic arc
    arc_pad_x = size * 0.30
    arc_top = size * 0.34
    arc_bottom = size * 0.68
    d.arc((arc_pad_x, arc_top, size - arc_pad_x, arc_bottom), start=0, end=180, fill=color, width=3)
    # stand
    cx = size / 2
    d.line((cx, arc_bottom - 2, cx, size * 0.78), fill=color, width=3)
    d.line((cx - size * 0.12, size * 0.78, cx + size * 0.12, size * 0.78), fill=color, width=3)
    return img


class TrayController:
    def __init__(
        self,
        on_show: Callable[[], None],
        on_quit: Callable[[], None],
        on_toggle_mute: Callable[[], None],
        get_muted: Callable[[], bool],
    ):
        self.on_show = on_show
        self.on_quit = on_quit
        self.on_toggle_mute = on_toggle_mute
        self.get_muted = get_muted
        self._icon = None
        self._thread: Optional[threading.Thread] = None
        self._last_state = None
        self._status_text = "Voice PC Assistant"

    def _build_menu(self):
        import pystray

        def show(_icon, _item):
            self.on_show()

        def toggle_mute(_icon, _item):
            self.on_toggle_mute()

        def quit_app(_icon, _item):
            self.on_quit()

        def mute_label(item):
            return "Unmute Mic" if self.get_muted() else "Mute Mic"

        return pystray.Menu(
            pystray.MenuItem("Show Window", show, default=True),
            pystray.MenuItem(mute_label, toggle_mute),
            pystray.Menu.SEPARATOR,
            pystray.MenuItem("Quit", quit_app),
        )

    def run_detached(self):
        if self._thread and self._thread.is_alive():
            return
        self._thread = threading.Thread(target=self._run, daemon=True, name="tray")
        self._thread.start()

    def _run(self):
        try:
            import pystray
            self._icon = pystray.Icon(
                "voice_pc_assistant",
                create_tray_image(),
                "Voice PC Assistant",
                self._build_menu(),
            )
            self._icon.run()
        except Exception:
            logger.exception("Tray icon failed")

    def update_icon(self, muted: bool = False, listening: bool = True):
        self.update_state("Paused/Muted" if muted else ("Listening" if listening else "Idle"))

    def update_state(self, status: str = "Listening", wake_word: str = ""):
        """Update icon color and tooltip from app status (no-op when unchanged)."""
        if not self._icon:
            return
        s = (status or "").lower()
        muted = ("muted" in s) or ("paused" in s)
        error = "error" in s
        warn = any(k in s for k in ("confirm", "countdown", "executing", "awake", "loading", "starting"))
        color = "#e74c3c" if muted else ("#e67e22" if error else ("#f1c40f" if warn else "#2ecc71"))
        label = f"Voice PC Assistant — {status}"
        if wake_word:
            label += f" (wake: {wake_word})"
        state = (color, label, muted)
        if state == self._last_state:
            return
        self._last_state = state
        try:
            self._icon.icon = create_tray_image(color=color)
            self._icon.title = label[:127]
            self._icon.menu = self._build_menu()
            self._icon.update_menu()
        except Exception:
            pass

    def stop(self):
        try:
            if self._icon:
                self._icon.stop()
        except Exception:
            pass
