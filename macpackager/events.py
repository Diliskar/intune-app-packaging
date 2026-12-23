"""Progress reporting that both the CLI and the web UI can consume.

Engine functions take a `Reporter` (or, for backwards compatibility, a plain
`callable(str)`) and report two kinds of things:

  reporter.log("content version 2")                 a log line
  reporter.warn("group X holds devices only")       a log line the user should read
  with reporter.task("encrypting", total) as t:     a byte-based progress task
      t.advance(n)

`CliReporter` renders these as indented lines and terminal progress bars.
`EventReporter` turns them into structured `Event`s and hands them to a sink
(e.g. the web job queue that streams server-sent events).
"""
from __future__ import annotations

import time
from dataclasses import asdict, dataclass, field
from typing import Callable, Optional, Union

from .progress import ProgressBar, echo


@dataclass
class Event:
    kind: str                       # "log" | "progress" | "stage"
    message: str = ""
    stage: Optional[str] = None     # task label, e.g. "encrypting" / "uploading"
    done: Optional[int] = None      # bytes done (progress events)
    total: Optional[int] = None     # bytes total (progress events)
    status: Optional[str] = None    # stage events: "start" | "done" | "failed" | "cancelled"
    level: Optional[str] = None     # log events: "warning" (default: a plain line)
    ts: float = field(default_factory=time.time)

    def to_dict(self) -> dict:
        return {k: v for k, v in asdict(self).items() if v is not None}


class Task:
    """A byte-based progress task; subclasses render it."""

    def __init__(self, label: str, total: int):
        self.label = label
        self.total = max(int(total), 1)
        self.done = 0

    def advance(self, n: int) -> None:
        self.done = min(self.done + n, self.total)

    def __enter__(self) -> "Task":
        return self

    def __exit__(self, exc_type, *_) -> None:
        pass


class Reporter:
    """Base reporter: ignores everything. Subclass to render or forward."""

    def log(self, message: str) -> None:
        pass

    def warn(self, message: str) -> None:
        """Something the user should read, but that doesn't stop the work."""
        self.log(f"warning: {message}")

    def task(self, label: str, total: int) -> Task:
        return Task(label, total)

    def stage(self, name: str, status: str, message: str = "") -> None:
        """A workflow step started/finished ("build", "upload", ...). Ignored by the CLI."""

    # Reporters are also usable where the old `progress(str)` callback was expected.
    def __call__(self, message: str) -> None:
        self.log(message)


class CallbackReporter(Reporter):
    """Wraps a plain `callable(str)`: log lines go to it, tasks render as terminal bars."""

    def __init__(self, callback: Callable[[str], None]):
        self.callback = callback

    def log(self, message: str) -> None:
        self.callback(message)

    def task(self, label: str, total: int) -> Task:
        return _BarTask(label, total)


class CliReporter(CallbackReporter):
    """Terminal output: indented log lines above a pinned progress bar."""

    def __init__(self, indent: str = "  "):
        super().__init__(lambda m: echo(f"{indent}{m}"))


class _BarTask(Task):
    def __init__(self, label: str, total: int):
        super().__init__(label, total)
        self._bar = ProgressBar(label.ljust(11), self.total)

    def advance(self, n: int) -> None:
        super().advance(n)
        self._bar.advance(n)

    def __enter__(self) -> "_BarTask":
        self._bar.__enter__()
        return self

    def __exit__(self, exc_type, *rest) -> None:
        self._bar.__exit__(exc_type, *rest)


class EventReporter(Reporter):
    """Emits structured `Event`s to `sink`. Progress events are throttled."""

    def __init__(self, sink: Callable[[Event], None], min_interval: float = 0.25):
        self.sink = sink
        self.min_interval = min_interval

    def log(self, message: str) -> None:
        self.sink(Event("log", message))

    def warn(self, message: str) -> None:
        self.sink(Event("log", f"warning: {message}", level="warning"))

    def stage(self, name: str, status: str, message: str = "") -> None:
        self.sink(Event("stage", message, stage=name, status=status))

    def task(self, label: str, total: int) -> Task:
        return _EventTask(self, label, total)


class _EventTask(Task):
    def __init__(self, reporter: EventReporter, label: str, total: int):
        super().__init__(label, total)
        self.reporter = reporter
        self._last = 0.0
        self._last_done: Optional[int] = None

    def _emit(self, force: bool = False) -> None:
        now = time.monotonic()
        if self.done == self._last_done:
            return
        if force or now - self._last >= self.reporter.min_interval:
            self._last, self._last_done = now, self.done
            self.reporter.sink(Event("progress", stage=self.label, done=self.done, total=self.total))

    def advance(self, n: int) -> None:
        super().advance(n)
        self._emit(force=self.done >= self.total)

    def __enter__(self) -> "_EventTask":
        self._emit(force=True)
        return self

    def __exit__(self, exc_type, *_) -> None:
        if exc_type is None:
            self.done = self.total
        self._emit(force=True)  # always flush the final position (also where a failure stopped)


ProgressLike = Union[Reporter, Callable[[str], None], None]


def as_reporter(progress: ProgressLike) -> Reporter:
    """Accept a Reporter, a legacy `callable(str)`, or None (log via logging)."""
    if isinstance(progress, Reporter):
        return progress
    if progress is None:
        from .util import log
        return CallbackReporter(log.info)
    return CallbackReporter(progress)
