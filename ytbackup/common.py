"""Errors, progress reporting and small path/format helpers."""

from __future__ import annotations

import os
import re
import threading
from typing import Callable, Optional


class YTBackupError(Exception):
    """A problem the user can read and act on."""


class Unsuitable(YTBackupError):
    """The file (not the encoder) is the problem: trying another encoder is pointless."""


class Cancelled(YTBackupError):
    def __init__(self) -> None:
        super().__init__("cancelled")


class Progress:
    """Progress, log lines and cancellation for one job."""

    def __init__(self, on_progress: Optional[Callable[[int, int, str], None]] = None,
                 on_log: Optional[Callable[[str], None]] = None) -> None:
        self._on_progress = on_progress
        self._on_log = on_log
        self._cancel = threading.Event()

    def report(self, done: int, total: int, stage: str) -> None:
        self.check()
        if self._on_progress:
            self._on_progress(done, total, stage)

    def log(self, line: str) -> None:
        if self._on_log:
            self._on_log(line)

    def cancel(self) -> None:
        self._cancel.set()

    @property
    def cancelled(self) -> bool:
        return self._cancel.is_set()

    def check(self) -> None:
        if self._cancel.is_set():
            raise Cancelled()

    def stage(self, name: str) -> "Progress":
        """A silent child that reports everything under one stage name."""
        child = Progress(lambda d, t, _s: self.report(d, t, name))
        child._cancel = self._cancel
        return child


def fmt_bytes(n: float) -> str:
    n = float(n)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if n < 1024 or unit == "TB":
            return f"{int(n)} B" if unit == "B" else f"{n:.2f} {unit}"
        n /= 1024
    return ""


def fmt_duration(seconds: float) -> str:
    if seconds < 60:
        return f"{seconds:.1f}s"
    s = int(seconds + 0.5)
    h, m, s = s // 3600, s % 3600 // 60, s % 60
    return f"{h}h {m:02d}m {s:02d}s" if h else f"{m}m {s:02d}s"


def remove_quietly(*paths: Optional[str]) -> None:
    for p in paths:
        if p:
            try:
                os.remove(p)
            except OSError:
                pass


def unique_path(path: str, overwrite: bool = False) -> str:
    if overwrite or not os.path.exists(path):
        return path
    stem, ext = os.path.splitext(path)
    i = 1
    while os.path.exists(f"{stem} ({i}){ext}"):
        i += 1
    return f"{stem} ({i}){ext}"


_RESERVED = {"CON", "PRN", "AUX", "NUL", *(f"COM{i}" for i in range(1, 10)), *(f"LPT{i}" for i in range(1, 10))}


def sanitize_file_name(name: str, fallback: str) -> str:
    """The name comes from an arbitrary video, so it is treated as hostile."""
    name = re.sub(r"[\x00-\x1f\x7f]", "", name)
    name = re.sub(r'[<>:"/\\|?*]', "_", name).strip(" \t.")
    if name.split(".")[0].upper() in _RESERVED:
        name = "_" + name
    if len(name) > 200:
        stem, ext = os.path.splitext(name)
        ext = ext if len(ext) <= 16 else ""
        name = stem[: 200 - len(ext)] + ext
    return name or fallback
