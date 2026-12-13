"""Dim the screen at night through /sys/class/backlight. A tap wakes it for a while."""

from __future__ import annotations

import math
import re
import time
from pathlib import Path

WAKE_S = 60
_READABLE = 0.15  # of the normal level; a tap on a darker screen only wakes it
_CLOCK = re.compile(r"([01]\d|2[0-3]):([0-5]\d)")


class Span:
    """ "23:00-07:00", "sunset-sunrise" or a mix such as "sunset-07:00"."""

    def __init__(self, text: str, location: list[float]) -> None:
        self.ends = text.split("-")
        if len(self.ends) != 2 or self.ends[0] == self.ends[1]:
            raise ValueError(f'{text!r} is not a time span such as "23:00-07:00" or "sunset-sunrise"')
        for end in self.ends:
            if end not in ("sunset", "sunrise") and not _CLOCK.fullmatch(end):
                raise ValueError(f'{end!r} is not "sunset", "sunrise" or a time such as "07:00"')
        self.location = location
        if not location and {"sunset", "sunrise"} & set(self.ends):
            raise ValueError("sunset and sunrise need location = [latitude, longitude]")

    def contains(self, now: float) -> bool:
        t = time.localtime(now)
        minute = t.tm_hour * 60 + t.tm_min
        sun = dict(zip(("sunrise", "sunset"), sun_minutes(now, *self.location))) if self.location else {}
        start, end = (sun[e] if e in sun else int(e[:2]) * 60 + int(e[3:]) for e in self.ends)
        return start <= minute < end if start < end else minute >= start or minute < end


def sun_minutes(now: float, lat: float, lon: float) -> tuple[float, float]:
    """Sunrise and sunset as minutes of the local day, good to a few minutes (NOAA's short formula).

    (0, 1440) when the sun stays up all day, (1440, 0) when it does not rise.
    """
    t = time.localtime(now)
    g = 2 * math.pi / 365 * (t.tm_yday - 0.5)
    equation = 229.18 * (0.000075 + 0.001868 * math.cos(g) - 0.032077 * math.sin(g)
                         - 0.014615 * math.cos(2 * g) - 0.040849 * math.sin(2 * g))  # fmt: skip
    tilt = (0.006918 - 0.399912 * math.cos(g) + 0.070257 * math.sin(g) - 0.006758 * math.cos(2 * g)
            + 0.000907 * math.sin(2 * g) - 0.002697 * math.cos(3 * g) + 0.00148 * math.sin(3 * g))  # fmt: skip
    phi = math.radians(lat)
    x = (math.cos(math.radians(90.833)) - math.sin(phi) * math.sin(tilt)) / (math.cos(phi) * math.cos(tilt))
    if x <= -1:
        return 0, 1440
    if x >= 1:
        return 1440, 0
    half = 4 * math.degrees(math.acos(x))
    noon = 720 - 4 * lon - equation + t.tm_gmtoff / 60
    return (noon - half) % 1440, (noon + half) % 1440


def find(root: str = "/sys/class/backlight") -> Path | None:
    return next((d for d in sorted(Path(root).glob("*")) if (d / "brightness").exists()), None)


class Dimmer:
    """`steps` are (span, percent); the first span that contains the time wins."""

    def __init__(self, device: Path, steps: list[tuple[Span, int]]) -> None:
        self.file = device / "brightness"
        top = int((device / "max_brightness").read_text())
        self.steps = [(span, round(top * percent / 100)) for span, percent in steps]
        self.day = int(self.file.read_text())
        levels = [level for _, level in self.steps]
        if self.day in levels or self.day <= min(levels):  # left dim by a run that was killed
            self.day = top
        self.file.write_text(str(self.day))  # fails here, at the start, when we may not write
        self.step: int | None = None  # None: normal brightness
        self.awake_until = 0.0

    def tap(self) -> bool:
        """Back to normal for a while. True if the screen was too dark to aim, so this tap should do nothing else."""
        self.awake_until = time.monotonic() + WAKE_S
        was_dark = self.step is not None and self.steps[self.step][1] < _READABLE * self.day
        self._set(None)
        return was_dark

    def update(self, now: float) -> None:
        if time.monotonic() >= self.awake_until:
            self._set(next((i for i, (span, _) in enumerate(self.steps) if span.contains(now)), None))

    def _set(self, step: int | None) -> None:
        if step == self.step:
            return
        if self.step is None:  # remember the level, which other programs or buttons may have changed
            self.day = int(self.file.read_text())
        level = self.day if step is None else min(self.day, self.steps[step][1])
        self.file.write_text(str(level))
        self.step = step

    def close(self) -> None:
        self._set(None)
