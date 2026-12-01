"""Small helpers: safe file names, sizes, folders, logging."""

import logging
import os
import re
import shutil
import subprocess
import sys
import tempfile
import unicodedata
from pathlib import Path

_INVALID = re.compile(r'[<>:"/\\|?*\x00-\x1f]')
_RESERVED = {"CON", "PRN", "AUX", "NUL"} | {f"COM{i}" for i in range(1, 10)} | {f"LPT{i}" for i in range(1, 10)}


def safe_name(text, max_len=80, fallback="untitled"):
    """Make a string safe to use as a file or folder name on Mac and Windows."""
    text = unicodedata.normalize("NFC", str(text or "")).strip()
    text = _INVALID.sub("-", text)
    text = re.sub(r"\s+", " ", text).strip(" .")
    if len(text) > max_len:
        text = text[:max_len].rstrip(" .-")
    if not text:
        text = fallback
    if text.split(".")[0].upper() in _RESERVED:
        text = "_" + text
    return text


def unique_path(path: Path) -> Path:
    """Return path, or 'name (2).ext' etc. if it already exists."""
    if not path.exists():
        return path
    stem, suffix = path.stem, path.suffix
    n = 2
    while True:
        candidate = path.with_name(f"{stem} ({n}){suffix}")
        if not candidate.exists():
            return candidate
        n += 1


def human_size(num_bytes):
    if num_bytes is None:
        return "unknown size"
    size = float(num_bytes)
    for unit in ("bytes", "KB", "MB", "GB", "TB"):
        if size < 1024 or unit == "TB":
            if unit == "bytes":
                return f"{int(size)} bytes"
            return f"{size:.1f} {unit}"
        size /= 1024
    return f"{size:.1f} TB"


def default_backup_dir() -> Path:
    # Downloads is used rather than Documents because Documents is often synced
    # to iCloud or OneDrive, which is a poor home for multi-gigabyte files.
    downloads = Path.home() / "Downloads"
    base = downloads if downloads.is_dir() else Path.home()
    return base / "Canvas Course Backups"


def free_space(path: Path):
    p = Path(path)
    while not p.exists() and p != p.parent:
        p = p.parent
    try:
        return shutil.disk_usage(p).free
    except OSError:
        return None


def open_in_file_manager(path: Path):
    path = str(path)
    if sys.platform == "darwin":
        subprocess.Popen(["open", path])
    elif os.name == "nt":
        os.startfile(path)  # noqa: S606 - opening a folder the user chose
    else:
        subprocess.Popen(["xdg-open", path])


def open_url(url):
    """Open a web address in the default browser."""
    if sys.platform == "darwin":
        # `open` avoids the AppleScript route Python's webbrowser module uses on macOS.
        subprocess.Popen(["open", url])
    else:
        import webbrowser

        webbrowser.open(url)


def log_file_path() -> Path:
    return Path(tempfile.gettempdir()) / "canvas-course-backup-log.txt"


def setup_logging():
    handlers = [logging.StreamHandler(sys.stderr)] if sys.stderr else []
    try:
        handlers.append(logging.FileHandler(log_file_path(), encoding="utf-8"))
    except OSError:
        pass
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
        handlers=handlers,
        force=True,
    )


def resource_dir() -> Path:
    """Folder holding bundled static files, in development and when frozen."""
    if getattr(sys, "frozen", False) and hasattr(sys, "_MEIPASS"):
        return Path(sys._MEIPASS) / "canvas_backup"
    return Path(__file__).resolve().parent
