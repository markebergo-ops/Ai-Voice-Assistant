import os
import sys


def get_app_dir() -> str:
    """Return the directory where config/logs/models should live.

    - When running as a PyInstaller-frozen exe, this is the exe's folder.
    - When running as source, this is the project folder.
    """
    if getattr(sys, "frozen", False):
        return os.path.dirname(os.path.abspath(sys.executable))
    return os.path.dirname(os.path.abspath(__file__))


def resource_path(relative_path: str) -> str:
    """Resolve a resource path bundled by PyInstaller (if any), else app dir."""
    # For onefile, bundled data is extracted to _MEIPASS
    base = getattr(sys, "_MEIPASS", get_app_dir())
    return os.path.join(base, relative_path)
