"""Background jobs for the web UI (build, publish, sign-in).

One worker thread runs one job at a time: builds mount DMGs and use shared
temp/state, and Intune uploads are bandwidth-bound anyway. Every job keeps its
full event list in memory, so a client can (re)connect to the SSE stream at any
time and replay from the start or from the last event id it saw.
"""
from __future__ import annotations

import contextlib
import logging
import queue
import threading
import time
import traceback
import uuid
from typing import Any, Callable, Dict, List, Optional, Tuple

from ..events import Event, EventReporter
from ..util import Cancelled, CancelToken, PackagingError, cancellable, log

TERMINAL = ("succeeded", "failed", "cancelled")


class Job:
    def __init__(self, kind: str, title: str, project: Optional[str] = None,
                 can_cancel: bool = False):
        self.id = uuid.uuid4().hex[:12]
        self.kind = kind
        self.title = title
        self.project = project
        self.status = "queued"            # queued | running | succeeded | failed | cancelled
        self.result: Any = None
        self.error: Optional[str] = None
        self.created = time.time()
        self.started: Optional[float] = None
        self.finished: Optional[float] = None
        self._events: List[dict] = []
        self._cond = threading.Condition()
        # The page shows Cancel as long as it still works: "cancellable" tells it when that ends.
        self.token = CancelToken(on_close=lambda: self.emit("cancellable", value=False)) if can_cancel else None

    # -- events ---------------------------------------------------------------
    def emit(self, kind: str, **data) -> None:
        with self._cond:
            self._events.append({"seq": len(self._events), "kind": kind, "ts": time.time(), **data})
            self._cond.notify_all()

    def emit_event(self, event: Event) -> None:
        d = event.to_dict()
        kind = d.pop("kind")
        d.pop("ts", None)
        self.emit(kind, **d)

    def events_since(self, seq: int) -> Tuple[List[dict], bool]:
        """Events with seq >= `seq`, and whether the job has finished."""
        with self._cond:
            return self._events[seq:], self.status in TERMINAL

    def wait(self, timeout: Optional[float] = None) -> bool:
        """Block until the job has finished (for tests and the CLI)."""
        with self._cond:
            return self._cond.wait_for(lambda: self.status in TERMINAL, timeout)

    def _set_status(self, status: str, **data) -> None:
        with self._cond:
            self.status = status
            if status == "running":
                self.started = time.time()
            if status in TERMINAL:
                self.finished = time.time()
            self._events.append({"seq": len(self._events), "kind": "status", "ts": time.time(),
                                 "status": status, **data})
            self._cond.notify_all()

    @property
    def can_cancel(self) -> bool:
        return self.token is not None and not self.token.closed and self.status not in TERMINAL

    def summary(self) -> dict:
        return {"id": self.id, "kind": self.kind, "title": self.title, "project": self.project,
                "status": self.status, "result": self.result, "error": self.error,
                "created": self.created, "started": self.started, "finished": self.finished,
                "cancellable": self.can_cancel, "cancelling": self.can_cancel and self.token.cancelled}


class JobReporter(EventReporter):
    """EventReporter writing into a job; `emit` allows extra event kinds (e.g. device_code, browser_signin)."""

    def __init__(self, job: Job):
        super().__init__(job.emit_event)
        self.job = job

    def emit(self, kind: str, **data) -> None:
        self.job.emit(kind, **data)


JobFn = Callable[[JobReporter], Any]


class _LogToJob(logging.Handler):
    """Routes `macpackager` log records from the worker thread into the running job."""

    def __init__(self, manager: "JobManager"):
        super().__init__(logging.INFO)
        self.manager = manager

    def emit(self, record: logging.LogRecord) -> None:
        job = self.manager.current()
        if job is not None and record.thread == self.manager.worker_ident:
            try:
                job.emit("log", message=record.getMessage(), level=record.levelname.lower())
            except Exception:  # pragma: no cover
                self.handleError(record)


class JobManager:
    def __init__(self, history: int = 100):
        self.history = history
        self._jobs: Dict[str, Job] = {}
        self._order: List[str] = []
        self._queue: "queue.Queue[Tuple[Job, JobFn]]" = queue.Queue()
        self._current: Optional[Job] = None
        self._lock = threading.Lock()
        self._thread = threading.Thread(target=self._worker, name="macpackager-jobs", daemon=True)
        self._thread.start()
        self.worker_ident = self._thread.ident
        self._handler = _LogToJob(self)
        log.addHandler(self._handler)
        if log.getEffectiveLevel() > logging.INFO:
            log.setLevel(logging.INFO)

    def close(self) -> None:
        log.removeHandler(self._handler)

    def submit(self, kind: str, title: str, fn: JobFn, project: Optional[str] = None,
               can_cancel: bool = False) -> Job:
        """can_cancel: the work looks at util.check_cancelled(), so cancel() can stop it."""
        job = Job(kind, title, project, can_cancel)
        with self._lock:
            self._jobs[job.id] = job
            self._order.append(job.id)
            for old in self._order[:-self.history]:
                if self._jobs[old].status in TERMINAL:
                    self._order.remove(old)
                    del self._jobs[old]
        job._set_status("queued")
        self._queue.put((job, fn))
        return job

    def get(self, job_id: str) -> Optional[Job]:
        with self._lock:
            return self._jobs.get(job_id)

    def list(self) -> List[Job]:
        with self._lock:
            return [self._jobs[i] for i in reversed(self._order)]

    def current(self) -> Optional[Job]:
        return self._current

    def active(self, kind: Optional[str] = None, project: Optional[str] = None) -> Optional[Job]:
        """The queued/running job of this kind (and project), if any."""
        for job in self.list():
            if job.status not in TERMINAL and (kind is None or job.kind == kind) \
                    and (project is None or job.project == project):
                return job
        return None

    def cancel(self, job: Job) -> bool:
        """Stop a queued job at once, a running one as soon as it notices. False if it is too late."""
        with self._lock:                    # not while the worker is taking it from the queue
            if not job.can_cancel or not job.token.cancel():
                return False
            if job.status == "queued":
                job._set_status("cancelled")
            else:
                job.emit("cancelling")
            return True

    def _worker(self) -> None:
        while True:
            job, fn = self._queue.get()
            with self._lock:
                if job.status in TERMINAL:      # cancelled while it was waiting
                    continue
                self._current = job
                job._set_status("running")
            cancelled = False
            try:
                with cancellable(job.token) if job.token else contextlib.nullcontext():
                    job.result = fn(JobReporter(job))
            except Cancelled:
                cancelled = True
            except PackagingError as exc:
                if job.token and job.token.cancelled:       # e.g. the sign-in it was waiting for
                    cancelled = True
                    job.emit("log", message=str(exc))
                else:
                    job.error = str(exc)
            except Exception as exc:  # unexpected: keep the traceback for the log panel
                job.error = f"{type(exc).__name__}: {exc}"
                job.emit("log", message=traceback.format_exc(), level="error")
            finally:
                self._current = None
            if cancelled:
                job._set_status("cancelled")
            elif job.error:
                job._set_status("failed", error=job.error)
            else:
                job._set_status("succeeded", result=job.result)
