"""Replace and read small shared files safely on every system.

Windows refuses to replace a file that another program is reading at that moment,
and to read one that is being replaced. Both take a few milliseconds, so waiting
a little is the right answer. Elsewhere the first try works.
"""
from __future__ import annotations

import os
import time
from collections.abc import Callable
from pathlib import Path
from typing import TypeVar

T = TypeVar("T")


def _patiently(action: Callable[[], T], seconds: float) -> T:
    deadline = time.monotonic() + (seconds if os.name == "nt" else 0)
    while True:
        try:
            return action()
        except PermissionError:
            if time.monotonic() >= deadline:
                raise
            time.sleep(0.01)


def replace(source: str | Path, target: str | Path, *, seconds: float = 3.0) -> None:
    _patiently(lambda: os.replace(source, target), seconds)


def read_text(path: Path, *, seconds: float = 1.0) -> str:
    return _patiently(lambda: path.read_text(encoding="utf-8"), seconds)
