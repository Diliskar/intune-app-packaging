"""Terminal progress bar that stays below the log output.

While a bar is active, every log line (including `logging` output in -v mode)
goes through `echo()`, which clears the bar, prints the line and redraws the
bar underneath. Without a TTY (pipes, CI logs) it prints a line every 10%.
"""
from __future__ import annotations

import logging
import shutil
import sys
import threading
import time
from typing import Optional, TextIO

_lock = threading.RLock()
_active: Optional["ProgressBar"] = None
STATS_WIDTH = 52  # "100%  300.0 MB / 300.0 MB  387.8 MB/s  ETA 0:00:00"
NON_TTY_MIN_BYTES = 20 * 1024 * 1024  # without a TTY, only report progress for big files


def _fmt_bytes(n: float) -> str:
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024 or unit == "GB":
            return f"{n:.1f} {unit}" if unit != "B" else f"{int(n)} B"
        n /= 1024
    return f"{n:.1f} GB"


def _fmt_eta(seconds: float) -> str:
    seconds = int(seconds)
    return f"{seconds // 3600}:{seconds // 60 % 60:02d}:{seconds % 60:02d}" if seconds >= 3600 \
        else f"{seconds // 60}:{seconds % 60:02d}"


class ProgressBar:
    def __init__(self, label: str, total: int, stream: TextIO = sys.stderr, tty: Optional[bool] = None):
        self.label = label
        self.total = max(total, 1)
        self.done = 0
        self.stream = stream
        self.tty = stream.isatty() if tty is None else tty
        self.start = time.monotonic()
        self._last_draw = 0.0
        self._last_pct_logged = -1

    # -- context manager: registers itself as the active bar
    def __enter__(self) -> "ProgressBar":
        global _active
        with _lock:
            _active = self
            self._draw(force=True)
        return self

    def __exit__(self, exc_type, *_):
        global _active
        with _lock:
            if exc_type is None:
                self.done = self.total
                self._draw(force=True)
            if self.tty:
                self.stream.write("\n")
                self.stream.flush()
            _active = None

    def advance(self, n: int) -> None:
        with _lock:
            self.done = min(self.done + n, self.total)
            self._draw()

    # -- rendering
    def line(self) -> str:
        elapsed = max(time.monotonic() - self.start, 1e-6)
        rate = self.done / elapsed
        pct = self.done / self.total
        stats = f"{pct:4.0%}  {_fmt_bytes(self.done)} / {_fmt_bytes(self.total)}"
        if self.done and self.done < self.total:
            stats += f"  {_fmt_bytes(rate)}/s  ETA {_fmt_eta((self.total - self.done) / rate)}"
        elif self.done >= self.total:
            stats += f"  {_fmt_bytes(rate)}/s  {_fmt_eta(elapsed)}"
        if self.tty:
            # Reserve a fixed width for the stats so the bar doesn't jump around.
            cols = shutil.get_terminal_size((80, 20)).columns
            width = max(10, min(30, cols - len(self.label) - STATS_WIDTH - 6))
        else:
            cols, width = 10_000, 30
        filled = int(width * pct)
        return f"{self.label}  [{'█' * filled}{'░' * (width - filled)}]  {stats}"[: cols - 1]

    def _draw(self, force: bool = False) -> None:
        if self.tty:
            now = time.monotonic()
            if not force and now - self._last_draw < 0.1 and self.done < self.total:
                return
            self._last_draw = now
            self.stream.write("\r\033[2K" + self.line())
            self.stream.flush()
        elif self.total >= NON_TTY_MIN_BYTES:
            pct10 = int(self.done * 10 / self.total) * 10
            if pct10 != self._last_pct_logged:
                self._last_pct_logged = pct10
                self.stream.write(self.line() + "\n")
                self.stream.flush()

    def clear(self) -> None:
        if self.tty:
            self.stream.write("\r\033[2K")
            self.stream.flush()


def echo(msg: str, stream: Optional[TextIO] = None) -> None:
    """Print a log line above the active progress bar (or normally if none)."""
    with _lock:
        bar = _active
        if bar is not None and bar.tty:
            bar.clear()
            bar.stream.write(msg + "\n")
            bar._draw(force=True)
        else:
            out = stream or sys.stdout
            out.write(msg + "\n")
            out.flush()


class BarAwareHandler(logging.Handler):
    """logging handler that keeps log records from overwriting the bar."""

    def emit(self, record: logging.LogRecord) -> None:
        try:
            echo(self.format(record), stream=sys.stderr)
        except Exception:  # pragma: no cover
            self.handleError(record)
