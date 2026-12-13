"""Dim the screen at night through /sys/class/backlight. A tap wakes it for a while."""

from __future__ import annotations

import re
import time
from pathlib import Path

WAKE_S = 60
_SPAN = re.compile(r"([01]\d|2[0-3]):([0-5]\d)-([01]\d|2[0-3]):([0-5]\d)")


def parse_span(text: str) -> tuple[int, int]:
    """ "23:00-07:00" as minutes of the day. Raises ValueError."""
    m = _SPAN.fullmatch(text)
    if not m or m[1] + m[2] == m[3] + m[4]:
        raise ValueError(f'{text!r} is not a time span such as "23:00-07:00"')
    h0, m0, h1, m1 = map(int, m.groups())
    return h0 * 60 + m0, h1 * 60 + m1


def is_night(span: tuple[int, int], now: float) -> bool:
    t = time.localtime(now)
    start, end = span
    minute = t.tm_hour * 60 + t.tm_min
    return start <= minute < end if start < end else minute >= start or minute < end


def find(root: str = "/sys/class/backlight") -> Path | None:
    return next((d for d in sorted(Path(root).glob("*")) if (d / "brightness").exists()), None)


class Dimmer:
    def __init__(self, device: Path, span: tuple[int, int], percent: int) -> None:
        self.file = device / "brightness"
        self.span = span
        top = int((device / "max_brightness").read_text())
        self.low = round(top * percent / 100)
        self.day = int(self.file.read_text())
        if self.day <= self.low:  # left dim by a run that was killed
            self.day = top
        self.file.write_text(str(self.day))  # fails here, at the start, when we may not write
        self.dim = False
        self.awake_until = 0.0

    def tap(self) -> bool:
        """Keep the screen awake. True if it was dim, so this tap should do nothing else."""
        self.awake_until = time.monotonic() + WAKE_S
        was_dim = self.dim
        self._set(False)
        return was_dim

    def update(self, now: float) -> None:
        self._set(is_night(self.span, now) and time.monotonic() >= self.awake_until)

    def _set(self, dim: bool) -> None:
        if dim == self.dim:
            return
        if dim:  # remember the level, which other programs or buttons may have changed
            self.day = max(int(self.file.read_text()), self.low)
        self.file.write_text(str(self.low if dim else self.day))
        self.dim = dim

    def close(self) -> None:
        self._set(False)
