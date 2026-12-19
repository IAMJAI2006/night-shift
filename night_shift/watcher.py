"""Tails the shop's JSON-lines log and reports new ERROR entries."""

from __future__ import annotations

import json
import os
import re
import threading
import time
from pathlib import Path
from typing import Callable, Optional, Tuple

FRAME_RE = re.compile(r'File "([^"]+)", line (\d+), in (\S+)')
LIBRARY_MARKERS = ("site-packages", "dist-packages", "/lib/python", "\\lib\\python", "<frozen")


def error_signature(entry: dict, shop_dir: Path) -> Tuple[str, str, str]:
    """Return (signature, location, function) for an ERROR entry.

    The location is the deepest stack frame inside the app's own code, so the
    same bug hit by many customers always gets the same signature.
    """
    error_type = entry.get("error_type") or entry.get("event") or "Error"
    frames = FRAME_RE.findall(entry.get("traceback") or "")
    app_frames = [f for f in frames if not any(marker in f[0] for marker in LIBRARY_MARKERS)]
    chosen = (app_frames or frames or [("unknown", "0", "?")])[-1]
    file_name, line, func = chosen
    try:
        rel = os.path.relpath(file_name, shop_dir)
        if rel.startswith(".."):
            rel = Path(file_name).name
    except ValueError:
        rel = Path(file_name).name
    location = f"{rel.replace(os.sep, '/')}:{line}"
    return f"{error_type}@{location}", location, func


class LogWatcher(threading.Thread):
    def __init__(self, path: Path, on_error: Callable[[dict, str], None], interval: float = 2.0,
                 from_start: bool = False):
        super().__init__(daemon=True, name="log-watcher")
        self.path = Path(path)
        self.on_error = on_error
        self.interval = interval
        self.from_start = from_start
        self.offset: Optional[int] = None
        self.last_poll: Optional[float] = None
        self.lines_seen = 0
        self.errors_seen = 0
        self._stop_event = threading.Event()

    def stop(self) -> None:
        self._stop_event.set()

    def run(self) -> None:
        while not self._stop_event.is_set():
            try:
                self.poll()
            except Exception as exc:  # keep watching no matter what
                print(f"[watcher] poll failed: {exc!r}", flush=True)
            self._stop_event.wait(self.interval)

    def poll(self) -> None:
        self.last_poll = time.time()
        if not self.path.exists():
            if self.offset is None:
                self.offset = 0  # file will be created later: read it from the start
            return
        size = self.path.stat().st_size
        if self.offset is None:
            # On startup, skip history: only errors that happen from now on count.
            self.offset = 0 if self.from_start else size
            return
        if size < self.offset:
            self.offset = 0  # the log was truncated or rotated
        if size == self.offset:
            return
        with self.path.open("rb") as fh:
            fh.seek(self.offset)
            chunk = fh.read(size - self.offset)
        end = chunk.rfind(b"\n")
        if end == -1:
            return  # wait until the line is complete
        complete = chunk[: end + 1]
        self.offset += len(complete)
        for raw in complete.decode("utf-8", errors="replace").splitlines():
            raw = raw.strip()
            if not raw:
                continue
            self.lines_seen += 1
            try:
                entry = json.loads(raw)
            except json.JSONDecodeError:
                continue
            if str(entry.get("level", "")).upper() == "ERROR":
                self.errors_seen += 1
                self.on_error(entry, raw)

    def info(self) -> dict:
        return {
            "path": str(self.path), "alive": self.is_alive(), "last_poll": self.last_poll,
            "lines_seen": self.lines_seen, "errors_seen": self.errors_seen, "interval": self.interval,
        }
