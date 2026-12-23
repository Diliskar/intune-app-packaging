"""Progress of the slow steps of a build: copying, unpacking, compressing, assembling.

Each is one command of Apple's, followed by what it writes (`util.bytes_written`), against what it
will have written at its end. That is known for a copy and estimated for a compression.
"""
from __future__ import annotations

import bisect
import os
import random
import shutil
import zlib
from pathlib import Path
from typing import Callable, List, Optional, Tuple

from .events import Reporter
from .util import check_cancelled, run

MIN_BYTES = 10 * 1000 * 1000        # below this a step is over before a bar could be read
_CHUNK = 4 * 1024 * 1024
_SAMPLES, _SAMPLE = 96, 64 * 1024
_COMPRESSING = 0.9                  # share of pkgbuild's time; the rest is putting the pkg together


def _files(path: Path) -> List[Tuple[str, int]]:
    """(path, size) of every regular file at or below path; links are not followed."""
    if path.is_symlink():
        return []
    if not path.is_dir():
        return [(str(path), path.stat().st_size)]
    found = []
    for folder, _, names in os.walk(path):
        for name in names:
            p = os.path.join(folder, name)
            if not os.path.islink(p):
                found.append((p, os.lstat(p).st_size))
    return found


def tree_size(path: Path) -> int:
    return sum(size for _, size in _files(path))


def compression_ratio(files: List[Tuple[str, int]]) -> float:
    """Compressed / original size, estimated from samples spread evenly over all the bytes."""
    ends, total = [], 0
    for _, size in files:
        total += size
        ends.append(total)
    if not total:
        return 1.0
    rnd, before, after = random.Random(0), 0, 0
    for i in range(_SAMPLES):
        at = min(int((i + rnd.random()) / _SAMPLES * total), total - 1)
        n = bisect.bisect_right(ends, at)
        path, size = files[n]
        try:
            with open(path, "rb") as fh:
                fh.seek(at - (ends[n] - size))
                data = fh.read(_SAMPLE)
        except OSError:
            continue
        before += len(data)
        after += len(zlib.compress(data, 6))
    return min(max(after / before, 0.01), 1.0) if before else 1.0


def tracked_run(cmd: List[str], reporter: Reporter, label: str, total: int,
                share: Callable[[int], float]) -> None:
    """Run cmd under a progress task of `total` bytes. share: bytes written so far -> part done (0-1)."""
    if total < MIN_BYTES:
        run(cmd)
        return
    with reporter.task(label, total) as task:
        def on_written(written: int) -> None:
            # Full only when the command has ended: what it writes is not exactly foreseeable.
            now = int(min(share(written), 0.99) * total)
            # Not before 1 %: a rate taken from the first few bytes promises hours.
            if now > task.done and now >= total / 100:
                task.advance(now - task.done)
        run(cmd, on_written=on_written)


def ditto(src: Path, dest: Path, reporter: Reporter) -> None:
    # ditto preserves symlinks, xattrs, resource forks and code signatures.
    total = tree_size(src)
    tracked_run(["/usr/bin/ditto", str(src), str(dest)], reporter, "copying", total, lambda w: w / max(total, 1))


def pkgbuild(cmd: List[str], root: Optional[Path], reporter: Reporter) -> None:
    """pkgbuild compresses the payload into a temporary file, then writes it twice more (archive, pkg)."""
    files = _files(root) if root else []
    total = sum(size for _, size in files)
    if total < MIN_BYTES:
        run(cmd)
        return
    expected = max(total * compression_ratio(files), 1)

    def share(written: int) -> float:
        done = written / expected
        return _COMPRESSING * min(done, 1) + (1 - _COMPRESSING) * min(max(done - 1, 0) / 2, 1)
    tracked_run(cmd, reporter, "compressing", total, share)


def assemble(cmd: List[str], total: int, reporter: Reporter) -> None:
    """productbuild and `pkgutil --flatten` write what they are given twice (archive, pkg)."""
    tracked_run(cmd, reporter, "assembling", total, lambda w: w / (2 * max(total, 1)))


def copy_file(src: Path, dest: Path, reporter: Reporter) -> None:
    """shutil.copy2, with progress and a way to stop it."""
    total = src.stat().st_size
    task = (reporter if total >= MIN_BYTES else Reporter()).task("copying", total)
    with src.open("rb") as fin, dest.open("wb") as fout, task:
        for chunk in iter(lambda: fin.read(_CHUNK), b""):
            check_cancelled()
            fout.write(chunk)
            task.advance(len(chunk))
    shutil.copystat(src, dest)


def deliver(built: Path, dest: Path, reporter: Reporter) -> None:
    """Move a finished file to its place. What was there stays until the new one is complete."""
    check_cancelled()
    if built.stat().st_dev == dest.parent.stat().st_dev:
        os.replace(built, dest)
        return
    partial = dest.with_name(f".{dest.name}.partial")
    try:
        copy_file(built, partial, reporter)
        os.replace(partial, dest)
    finally:
        partial.unlink(missing_ok=True)
