from __future__ import annotations

import logging
import subprocess
from typing import List, Optional

log = logging.getLogger("macpackager")


class PackagingError(RuntimeError):
    pass


def run(cmd: List[str], input: Optional[bytes] = None) -> subprocess.CompletedProcess:
    """Run a command, raising PackagingError with stderr on failure."""
    log.debug("$ %s", " ".join(cmd))
    proc = subprocess.run(cmd, input=input, capture_output=True)
    if proc.returncode != 0:
        raise PackagingError(
            f"{cmd[0]} failed ({proc.returncode}): "
            f"{proc.stderr.decode(errors='replace').strip() or proc.stdout.decode(errors='replace').strip()}"
        )
    return proc
