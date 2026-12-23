from __future__ import annotations

import atexit
import contextlib
import contextvars
import ctypes
import logging
import os
import shutil
import struct
import subprocess
import threading
from pathlib import Path
from typing import Callable, Iterator, List, Optional, Set

log = logging.getLogger("macpackager")

POLL = 0.25             # seconds between two looks at a running command


class PackagingError(RuntimeError):
    pass


# -------------------------------------------------------------------- cancel

class Cancelled(PackagingError):
    """The user stopped the work. Not a failure: nothing is wrong with the project."""

    def __init__(self, message: str = "cancelled"):
        super().__init__(message)


class CancelToken:
    """Asks work on another thread to stop.

    The work looks at it between its steps and while a command runs (`run`, `check_cancelled`).
    From `close()` on it is too late: a publish that has begun to change Intune runs to its end.
    """

    def __init__(self, on_close: Optional[Callable[[], None]] = None):
        self._lock = threading.Lock()
        self._on_close = on_close
        self.cancelled = False
        self.closed = False

    def cancel(self) -> bool:
        """False when it is too late."""
        with self._lock:
            if self.closed:
                return False
            self.cancelled = True
            return True

    def check(self) -> None:
        if self.cancelled:
            raise Cancelled()

    def close(self) -> None:
        """The point of no return. Raises if the work was cancelled before it."""
        with self._lock:
            self.check()
            if self.closed:
                return
            self.closed = True
        if self._on_close:
            self._on_close()


# The token of the work this thread does. A context variable, so that `run` finds it without every
# function in between having to pass it on; other threads (web requests) have none.
_token: "contextvars.ContextVar[Optional[CancelToken]]" = contextvars.ContextVar("macpackager_cancel", default=None)


@contextlib.contextmanager
def cancellable(token: CancelToken) -> Iterator[None]:
    reset = _token.set(token)
    try:
        yield
    finally:
        _token.reset(reset)


def check_cancelled() -> None:
    """Raise Cancelled if this thread's work was asked to stop."""
    token = _token.get()
    if token is not None:
        token.check()


def no_longer_cancellable() -> None:
    """From here on the work can't be cancelled any more (raises if it already was)."""
    token = _token.get()
    if token is not None:
        token.close()


# ------------------------------------------------------------ running commands

try:
    _libproc = ctypes.CDLL("/usr/lib/libproc.dylib")
except OSError:  # pragma: no cover
    _libproc = None

_RUSAGE_V2, _BYTES_WRITTEN = 2, 19      # rusage_info_v2.ri_diskio_byteswritten, in 64-bit words
_LIST_FDS, _FD_VNODE, _FD_VNODE_PATH = 1, 1, 2
_FWRITE, _MAXPATHLEN = 2, 1024


def bytes_written(pid: int) -> Optional[int]:
    """What a process has written to disk so far; None if that can't be told.

    Apple's packaging tools say nothing about their progress, and their temporary files are
    unlinked or out of reach, so this is what there is to follow them by.
    """
    if _libproc is None:
        return None
    info = (ctypes.c_uint64 * 64)()
    if _libproc.proc_pid_rusage(pid, _RUSAGE_V2, ctypes.byref(info)) != 0:
        return None
    return info[_BYTES_WRITTEN]


def _temp_dirs(pid: int) -> Set[Path]:
    """The private temporary folders (TemporaryItems/NSIRD_<tool>_xxxxxx) a process writes in."""
    found: Set[Path] = set()
    if _libproc is None:
        return found
    size = _libproc.proc_pidinfo(pid, _LIST_FDS, ctypes.c_uint64(0), None, 0)
    if size <= 0:
        return found
    fds = ctypes.create_string_buffer(size * 2)
    size = _libproc.proc_pidinfo(pid, _LIST_FDS, ctypes.c_uint64(0), fds, len(fds))
    for offset in range(0, max(size, 0) - 7, 8):
        fd, kind = struct.unpack_from("iI", fds.raw, offset)
        if kind != _FD_VNODE:
            continue
        info = ctypes.create_string_buffer(2048)
        got = _libproc.proc_pidfdinfo(pid, fd, _FD_VNODE_PATH, info, len(info))
        if got < _MAXPATHLEN or not struct.unpack_from("I", info.raw)[0] & _FWRITE:
            continue
        folder = Path(os.fsdecode(info.raw[got - _MAXPATHLEN:got].split(b"\0", 1)[0])).parent
        if folder.name.startswith("NSIRD_") and folder.parent.name == "TemporaryItems":
            found.add(folder)
    return found


_running: Set[subprocess.Popen] = set()


def _stop(proc: subprocess.Popen) -> None:
    """End a command, and remove what it leaves behind: a pkgbuild that is stopped keeps the
    payload it has compressed so far, possibly gigabytes, in the system's temporary folder."""
    if proc.poll() is not None:
        return
    leftovers = _temp_dirs(proc.pid)
    proc.terminate()
    try:
        proc.wait(3)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait()
    for folder in leftovers:
        shutil.rmtree(folder, ignore_errors=True)


@atexit.register
def _stop_all() -> None:
    for proc in list(_running):
        _stop(proc)


def run(cmd: List[str], input: Optional[bytes] = None, on_written: Optional[Callable[[int], None]] = None,
        check: bool = True, interruptible: bool = True) -> subprocess.CompletedProcess:
    """Run a command, raising PackagingError with stderr on failure (unless check is False).

    on_written: called every now and then with the bytes the command has written so far.
    interruptible: False for a command that must not be stopped half-way by a cancel (mounting an
    image) or that cleans up after one (unmounting it).
    """
    if interruptible:
        check_cancelled()
    log.debug("$ %s", " ".join(cmd))
    # Its own process group: a Ctrl+C in the terminal reaches only us, and _stop() cleans up.
    proc = subprocess.Popen(cmd, stdin=subprocess.DEVNULL if input is None else subprocess.PIPE,
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE, process_group=0)
    _running.add(proc)
    try:
        while True:
            try:
                stdout, stderr = proc.communicate(input, timeout=POLL)
                break
            except subprocess.TimeoutExpired:
                input = None            # communicate() keeps it, and refuses it a second time
                if interruptible:
                    check_cancelled()
                if on_written:
                    written = bytes_written(proc.pid)
                    if written is not None:
                        on_written(written)
    except BaseException:
        _stop(proc)
        for pipe in (proc.stdin, proc.stdout, proc.stderr):
            if pipe:
                with contextlib.suppress(OSError):
                    pipe.close()
        raise
    finally:
        _running.discard(proc)
    if check and proc.returncode != 0:
        raise PackagingError(
            f"{cmd[0]} failed ({proc.returncode}): "
            f"{stderr.decode(errors='replace').strip() or stdout.decode(errors='replace').strip()}"
        )
    return subprocess.CompletedProcess(cmd, proc.returncode, stdout, stderr)
