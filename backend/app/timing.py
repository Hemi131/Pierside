"""PIERSIDE_TIMING=1 (development): how long the backend's start took, from the process's own start.

Lines go to the container log as `timing <ms> <what>`; the app's PIERSIDE_TIMING covers its side.
"""

import logging
import os
import time
from contextlib import asynccontextmanager

ON = bool(os.environ.get("PIERSIDE_TIMING"))
log = logging.getLogger("pierside.timing")

_seen: set[str] = set()


def _process_age_ms() -> float:
    """Milliseconds since this process started (by the kernel's record: includes the interpreter's own start)."""
    try:
        with open("/proc/self/stat", "rb") as f:
            # Field 22 (starttime, clock ticks after boot) comes after the name, which may hold spaces.
            started = int(f.read().rsplit(b")", 1)[1].split()[19]) / os.sysconf("SC_CLK_TCK")
        with open("/proc/uptime", "rb") as f:
            return (float(f.read().split()[0]) - started) * 1000
    except Exception:
        return (time.monotonic() - _FALLBACK) * 1000


_FALLBACK = time.monotonic()


def mark(what: str, once: bool = False) -> None:
    if not ON or (once and what in _seen):
        return
    _seen.add(what)
    log.warning("timing %6.0f ms  %s", _process_age_ms(), what)


@asynccontextmanager
async def step(what: str):
    started = time.monotonic()
    try:
        yield
    finally:
        if ON:
            log.warning("timing %6.0f ms  %s (%.0f ms)", _process_age_ms(), what, (time.monotonic() - started) * 1000)
