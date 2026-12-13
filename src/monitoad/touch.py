"""Read taps from a Linux input device, without python-evdev."""

from __future__ import annotations

import fcntl
import glob
import os
import struct

_EVENT = struct.Struct("llHHi")
_EV_SYN, _EV_KEY, _EV_ABS = 0, 1, 3
_BTN_TOUCH = 0x14A
_ABS_X, _ABS_Y, _MT_X, _MT_Y, _MT_ID = 0x00, 0x01, 0x35, 0x36, 0x39


def _bits(path: str) -> int:
    """Decode a sysfs capability bitmap: hex words, most significant first."""
    word = struct.calcsize("l") * 8
    n = 0
    with open(path) as f:
        for part in f.read().split():
            n = (n << word) | int(part, 16)
    return n


def find() -> str | None:
    for d in sorted(glob.glob("/sys/class/input/event*/device/capabilities")):
        try:
            absolute, keys = _bits(f"{d}/abs"), _bits(f"{d}/key")
        except (OSError, ValueError):
            continue
        if absolute >> _MT_X & 1 or (absolute & 1 and keys >> _BTN_TOUCH & 1):
            return "/dev/input/" + d.split("/")[4]
    return None


class TapDecoder:
    """Turn input events into taps: one (x, y) in 0..1 each time a finger lifts."""

    def __init__(self, range_x: tuple[int, int], range_y: tuple[int, int]) -> None:
        self.rx, self.ry = range_x, range_y
        self.x = self.y = 0
        self.down = self.lifted = False

    def feed(self, etype: int, code: int, value: int) -> tuple[float, float] | None:
        if etype == _EV_ABS:
            if code in (_ABS_X, _MT_X):
                self.x = value
            elif code in (_ABS_Y, _MT_Y):
                self.y = value
            elif code == _MT_ID:
                self._contact(value >= 0)
        elif etype == _EV_KEY and code == _BTN_TOUCH:
            self._contact(value != 0)
        elif etype == _EV_SYN and self.lifted:
            self.lifted = False
            return _scale(self.x, self.rx), _scale(self.y, self.ry)
        return None

    def _contact(self, down: bool) -> None:
        # Devices may report a lift twice (BTN_TOUCH and tracking id): count it once.
        if self.down and not down:
            self.lifted = True
        self.down = down


def _scale(v: int, r: tuple[int, int]) -> float:
    lo, hi = r
    return min(1.0, max(0.0, (v - lo) / (hi - lo))) if hi > lo else 0.0


class Touch:
    def __init__(self, path: str) -> None:
        self.fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK)
        self.decoder = TapDecoder(self._range(_MT_X, _ABS_X), self._range(_MT_Y, _ABS_Y))

    def _range(self, *codes: int) -> tuple[int, int]:
        for code in codes:
            try:
                raw = fcntl.ioctl(self.fd, 0x80184540 + code, bytes(24))  # EVIOCGABS
            except OSError:
                continue
            _, lo, hi, *_ = struct.unpack("6i", raw)
            if hi > lo:
                return lo, hi
        raise OSError("touch device reports no usable range")

    def taps(self) -> list[tuple[float, float]]:
        try:
            data = os.read(self.fd, _EVENT.size * 64)
        except BlockingIOError:
            return []
        out = []
        for _, _, etype, code, value in _EVENT.iter_unpack(data[: len(data) // _EVENT.size * _EVENT.size]):
            if tap := self.decoder.feed(etype, code, value):
                out.append(tap)
        return out
