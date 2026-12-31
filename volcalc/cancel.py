"""Cancelling long jobs.

A job reports progress through a callback, progress(message, fraction). To make it cancellable, the caller wraps
that callback with `cancellable`: once the job is cancelled, the next progress report raises `Cancelled`, which
unwinds the job without leaving half-finished results behind (the caller removes any partly written file)."""

from __future__ import annotations

from typing import Callable, Optional


class Cancelled(Exception):
    """The user cancelled the job."""

    def __init__(self, message: str = "Cancelled"):
        super().__init__(message)


def cancellable(progress: Optional[Callable[[str, float], None]], is_cancelled: Callable[[], bool]):
    """A progress callback that raises Cancelled once is_cancelled() is true, then reports to `progress`."""

    def prog(msg: str, frac: float):
        if is_cancelled():
            raise Cancelled()
        if progress is not None:
            progress(msg, frac)

    return prog
