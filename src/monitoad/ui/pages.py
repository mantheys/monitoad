"""Draw the overview and the per-service detail page with Pillow.

Laid out on a 1024x768 grid and scaled, so landscape screens of other sizes work.
Each page returns the image and its tap targets.
"""

from __future__ import annotations

import os
import time
from collections.abc import Iterable
from dataclasses import dataclass, field
from functools import lru_cache

from PIL import Image, ImageDraw, ImageFont

from ..backups import status
from ..core import DISK_FULL, Sample, Service, Snapshot, problems
from ..fmt import duration, size
from ..modules import DOWN, UP, WARN, Row

BG, CARD, LINE = (14, 17, 22), (26, 31, 39), (45, 53, 66)
TXT, MUTE = (233, 237, 243), (140, 150, 165)
GREEN, AMBER, RED = (80, 200, 130), (240, 190, 70), (240, 100, 100)
BLUE = (80, 160, 255)
ALARM = (170, 30, 35)
STATE_COLOR = {UP: GREEN, WARN: AMBER, DOWN: RED}

_FONT_DIRS = (
    "/usr/share/fonts/truetype/dejavu",  # Debian, Ubuntu
    "/usr/share/fonts/dejavu",  # Alpine
    "/usr/share/fonts/ttf-dejavu",
    "/usr/share/fonts/TTF",  # Arch
    "/usr/share/fonts/dejavu-sans-fonts",  # Fedora
)

Box = tuple[float, float, float, float]


@dataclass
class Page:
    image: Image.Image
    targets: list[tuple[Box, str]] = field(default_factory=list)  # (box in pixels, page id)

    def hit(self, x: float, y: float) -> str | None:
        for (x0, y0, x1, y1), target in self.targets:
            if x0 <= x < x1 and y0 <= y < y1:
                return target
        return None


@lru_cache(maxsize=32)
def _font(bold: bool, px: int):
    name = "DejaVuSans-Bold.ttf" if bold else "DejaVuSans.ttf"
    for d in _FONT_DIRS:
        if os.path.exists(f"{d}/{name}"):
            return ImageFont.truetype(f"{d}/{name}", px, layout_engine=ImageFont.Layout.BASIC)
    return ImageFont.load_default(px)


class Canvas:
    """Drawing in design units; `w` and `h` are the screen size in those units."""

    def __init__(self, width: int, height: int) -> None:
        self.s = min(width / 1024, height / 768)
        self.w, self.h = width / self.s, height / self.s
        self.image = Image.new("RGB", (width, height), BG)
        self.d = ImageDraw.Draw(self.image)

    def px(self, box: Box) -> Box:
        return tuple(round(v * self.s) for v in box)  # type: ignore[return-value]

    def card(self, x, y, w, h, fill=CARD, r=16) -> None:
        self.d.rounded_rectangle(self.px((x, y, x + w, y + h)), round(r * self.s), fill)

    def text_w(self, s, px, bold=False) -> float:
        return self.d.textlength(s, font=_font(bold, max(8, round(px * self.s)))) / self.s

    def text(self, x, y, s, px, fill=TXT, bold=False, right=False, max_w=None) -> float:
        if max_w is not None and self.text_w(s, px, bold) > max_w:
            while s and self.text_w(s + "…", px, bold) > max_w:
                s = s[:-1]
            s += "…"
        w = self.text_w(s, px, bold)
        x0 = x - w if right else x
        self.d.text((x0 * self.s, y * self.s), s, font=_font(bold, max(8, round(px * self.s))), fill=fill)
        return w

    def bar(self, x, y, w, frac, color, h=14) -> None:
        self.card(x, y, w, h, LINE, h / 2)
        self.card(x, y, max(h, w * min(1.0, max(0.0, frac))), h, color, h / 2)

    def dot(self, x, y, color, d=20) -> None:
        self.d.ellipse(self.px((x, y, x + d, y + d)), fill=color)


def level(pct: float, warn: float = 70, bad: float = DISK_FULL):
    return GREEN if pct < warn else AMBER if pct < bad else RED


def _header(c: Canvas, snap: Snapshot, title: str, sub: str, now: float) -> str | None:
    """Title, clock and, when something is wrong, a red banner. Returns the page about it."""
    t = time.localtime(now)
    wrong = problems(snap, now)
    if wrong:
        c.d.rectangle(c.px((0, 0, c.w, 130)), fill=ALARM)
        sub = wrong[0][0] if len(wrong) == 1 else f"{len(wrong)} problems: " + ", ".join(w for w, _ in wrong)
    c.text(40, 34 if not wrong else 22, title, 44, bold=True, max_w=c.w - 260)
    c.text(40, 92 if not wrong else 84, sub, 18 if not wrong else 26, MUTE if not wrong else TXT, bool(wrong), max_w=c.w - 300)
    c.text(c.w - 40, 40, time.strftime("%H:%M", t), 40, bold=True, right=True)
    c.text(c.w - 40, 92, time.strftime("%a %d %b %Y", t), 18, MUTE if not wrong else TXT, right=True)
    if not wrong:
        c.d.line(c.px((40, 124, c.w - 40, 124)), fill=LINE, width=max(1, round(2 * c.s)))
    return wrong[0][1] if wrong else None


def _footer(c: Canvas, snap: Snapshot, hint: str) -> None:
    if snap.error:
        c.text(40, c.h - 36, f"no connection: {snap.error}", 18, RED, max_w=c.w - 260)
    else:
        c.text(40, c.h - 36, "updated " + time.strftime("%H:%M:%S", time.localtime(snap.ts)), 18, MUTE)
    c.text(c.w - 40, c.h - 36, hint, 18, MUTE, right=True)


def _metric(c: Canvas, x, w, label, value, unit, sub, frac, color) -> None:
    y, h, pad = 146, 190, 22
    c.card(x, y, w, h)
    c.text(x + pad, y + pad, label, 20, MUTE, max_w=w - 2 * pad)
    vw = c.text(x + pad, y + 52, value, 54, bold=True)
    c.text(x + pad + vw + 10, y + 80, unit, 22, MUTE)
    c.text(x + pad, y + h - 72, sub, 18, MUTE, max_w=w - pad - 4)
    if frac is not None:
        c.bar(x + pad, y + h - 42, w - 2 * pad, frac, color)


def _metrics(c: Canvas, snap: Snapshot) -> None:
    h, gap = snap.host, 20
    w = (c.w - 80 - 3 * gap) / 4
    x = [40 + i * (w + gap) for i in range(4)]
    if h.load:
        f = h.load[0] / h.nproc
        _metric(c, x[0], w, "CPU LOAD", f"{h.load[0]:.2f}", f"/ {h.nproc}",
                f"5m {h.load[1]:.2f}  15m {h.load[2]:.2f}", f, level(f * 100))  # fmt: skip
    else:
        _metric(c, x[0], w, "CPU LOAD", "--", "", "", None, MUTE)
    total, free = h.mem_total_kb / 2**20, h.mem_available_kb / 2**20
    f = (total - free) / total if total else 0
    _metric(c, x[1], w, "MEMORY", f"{total - free:.1f}", f"/ {total:.0f} GB",
            f"{free:.1f} GB free", f, level(f * 100))  # fmt: skip
    root = next((d for d in h.disks if d.mount == "/"), None)
    if root:
        _metric(c, x[2], w, "DISK  /", f"{root.pct}", "%",
                f"{size(root.used_kb * 1024)} / {size(root.size_kb * 1024)}", root.pct / 100, level(root.pct))  # fmt: skip
    else:
        _metric(c, x[2], w, "DISK  /", "--", "", "", None, MUTE)
    if h.temp_c is None:
        _metric(c, x[3], w, "CPU TEMP", "--", "", "no sensor", None, MUTE)
    else:
        _metric(c, x[3], w, "CPU TEMP", f"{h.temp_c}", "°C", "", h.temp_c / 90, level(h.temp_c, 65, 80))


def overview(width: int, height: int, snap: Snapshot, now: float) -> Page:
    c = Canvas(width, height)
    page = Page(c.image)
    up = snap.host.uptime_s
    alarm = _header(c, snap, snap.host.name, f"up {duration(up)}" if up is not None else "", now)
    if alarm and alarm != "overview":
        page.targets.append((c.px((0, 0, c.w, 136)), alarm))
    _metrics(c, snap)
    x_disk = 40 + 2 * (c.w - 60) / 4  # the third tile shows the system disk
    page.targets.append((c.px((x_disk, 146, x_disk + (c.w - 140) / 4, 336)), "disks"))
    page.targets.append((c.px((40, 146, c.w - 40, 336)), "history"))

    top, gap = 356, 20
    ch = c.h - top - 60
    cw = (c.w - 80 - gap) / 2
    c.card(40, top, cw, ch)
    c.text(64, top + 22, "SERVICES", 20, MUTE)
    rows = max(1, int((ch - 66) // 54))
    shown = snap.services if len(snap.services) <= rows else snap.services[: rows - 1]
    y = top + 62
    for s in shown:
        col = STATE_COLOR[s.reading.state]
        c.dot(68, y + 9, col)
        note = s.reading.summary or s.reading.state.upper()
        nw = c.text(40 + cw - 24, y + 9, note, 18, col, right=True, max_w=cw * 0.45)
        c.text(104, y + 3, s.module.name, 24, bold=True, max_w=cw - 64 - 34 - nw)
        page.targets.append((c.px((40, y - 8, 40 + cw, y + 46)), s.module.id))
        y += 54
    if len(shown) < len(snap.services):
        c.text(104, y + 6, f"and {len(snap.services) - len(shown)} more", 18, MUTE)
    if not snap.services:
        c.text(64, y, "none found", 20, MUTE)

    x = 40 + cw + gap
    c.card(x, top, cw, ch)
    c.text(x + 24, top + 22, "DISKS", 20, MUTE)
    if jobs := snap.host.backups:
        by = top + ch - 70
        c.d.line(c.px((x + 24, by - 6, x + cw - 24, by - 6)), fill=LINE, width=max(1, round(2 * c.s)))
        states = [status(b, now, snap.host.uptime_s)[1] for b in jobs]
        good = states.count(UP)
        col = RED if DOWN in states else AMBER if WARN in states else GREEN
        c.text(x + 24, by + 18, "BACKUPS", 20, MUTE)
        c.text(x + cw - 24, by + 16, f"{good} of {len(jobs)} OK", 22, col, bold=True, right=True)
        page.targets.append((c.px((x, by - 6, x + cw, top + ch)), "backups"))
    page.targets.append((c.px((x, top, x + cw, top + ch)), "disks"))
    others = [d for d in snap.host.disks if d.mount != "/"]
    y = top + 62
    for d in others[: max(1, int((ch - 62 - (70 if jobs else 0)) // 92))]:
        pw = c.text(x + cw - 24, y + 4, f"{d.pct}%", 18, level(d.pct), right=True)
        c.text(x + 24, y, d.mount, 22, bold=True, max_w=cw - 64 - pw)
        c.text(x + 24, y + 31, f"{size(d.used_kb * 1024)} / {size(d.size_kb * 1024)}", 18, MUTE)
        c.bar(x + 24, y + 60, cw - 48, d.pct / 100, level(d.pct))
        y += 92
    if not others:
        c.text(x + 24, y, "only the system disk", 20, MUTE)
    _footer(c, snap, "tap a box for details")
    return page


def _when(ts: float, now: float) -> str:
    t = time.localtime(ts)
    same_day = t[:3] == time.localtime(now)[:3]
    return time.strftime("%H:%M" if same_day else "%d %b %H:%M", t)


def _watch_rows(s: Service, now: float) -> list[Row]:
    """Rows every service gets, with or without an API key."""
    rows = []
    if s.seconds is not None:
        slow = s.seconds >= 1
        rows.append(Row("Answers in", f"{s.seconds * 1000:.0f} ms", WARN if slow else ""))
    if s.url:
        rows.append(Row("Address on server", s.url.partition("//")[2]))
    if w := s.watch:
        if w.down_since is not None:
            rows.append(Row("Down since", f"{_when(w.down_since, now)} ({duration(now - w.down_since)})", DOWN))
        elif w.last:
            rows.append(Row("Last outage", f"{_when(w.last[0], now)} for {duration(w.last[1] - w.last[0])}", WARN))
        rows.append(Row(f"Outages since {_when(w.since, now)}", str(w.outages) if w.outages else "none"))
    return rows


def _chart(c: Canvas, y: float, h: float, label: str, unit: str, points: list[tuple[float, float | None]],
           top: float, warn: float, bad: float, t0: float, t1: float) -> None:  # fmt: skip
    c.card(40, y, c.w - 80, h)
    values = [v for _, v in points if v is not None]
    c.text(62, y + 16, label, 20, MUTE)
    if not values:
        c.text(62, y + 46, "--", 36, bold=True)
        return
    last = points[-1][1]
    now = "--" if last is None else f"{last:.0f}{unit}"
    c.text(62, y + 44, now, 36, MUTE if last is None else level(last, warn, bad), bold=True)
    c.text(62, y + h - 38, f"max {max(values):.0f}{unit}", 18, MUTE)
    x0, x1, y0, y1 = 240, c.w - 62, y + 18, y + h - 18
    top = max(top, max(values))
    for f in (0, 0.5, 1):
        gy = y1 - f * (y1 - y0)
        c.d.line(c.px((x0, gy, x1, gy)), fill=LINE, width=1)
    line: list[tuple[float, float]] = []
    for ts, v in [*points, (t1, None)]:
        if v is not None:
            px = x0 + (x1 - x0) * (ts - t0) / (t1 - t0)
            line.append((px * c.s, (y1 - (y1 - y0) * max(0.0, v) / top) * c.s))
            continue
        if len(line) > 1:  # a missing value breaks the line instead of hiding the gap
            c.d.line(line, fill=BLUE, width=max(2, round(3 * c.s)))
        line = []


def history(width: int, height: int, snap: Snapshot, samples: Iterable[Sample], now: float) -> Page:
    c = Canvas(width, height)
    samples = list(samples)
    t1 = samples[-1].ts if samples else now
    t0 = min(samples[0].ts, t1 - 600) if samples else now - 600
    _header(c, snap, "History", f"{snap.host.name}, {_when(t0, now)} to {_when(t1, now)}", now)
    h = (c.h - 146 - 60 - 40) / 3
    charts = (("CPU LOAD", "%", "cpu", 100, 70, 88), ("MEMORY", "%", "mem", 100, 70, 88), ("CPU TEMP", "°C", "temp", 90, 65, 80))
    for i, (label, unit, name, top, warn, bad) in enumerate(charts):
        points = [(s.ts, getattr(s, name)) for s in samples]
        _chart(c, 146 + i * (h + 20), h, label, unit, points, top, warn, bad, t0, t1)
    _footer(c, snap, "tap to go back")
    return Page(c.image, [((0, 0, width, height), "overview")])


def disks(width: int, height: int, snap: Snapshot, start: dict[str, tuple[float, int]], now: float) -> Page:
    """Every disk, with how much it grew since monitoad started."""
    c = Canvas(width, height)
    _header(c, snap, "Disks", snap.host.name, now)
    y, step = 146, 138
    room = max(1, int((c.h - y - 50) // step))
    shown = snap.host.disks[:room]
    for d in shown:
        c.card(40, y, c.w - 80, step - 16)
        col = level(d.pct)
        c.text(62, y + 14, d.mount, 24, bold=True, max_w=c.w / 2)
        c.text(c.w - 62, y + 14, f"{d.pct}%", 24, col, bold=True, right=True)
        c.bar(62, y + 52, c.w - 124, d.pct / 100, col)
        parts = [f"{size(d.used_kb * 1024)} of {size(d.size_kb * 1024)} used"]
        if d.avail_kb is not None:
            parts.append(f"{size(d.avail_kb * 1024)} free")
        if d.device:
            parts.append(f"{d.device} {d.fs}".strip())
        since, used = start.get(d.mount, (now, d.used_kb))
        change = (d.used_kb - used) * 1024
        grew = "no change" if abs(change) < 2**20 else f"{'+' if change > 0 else '-'}{size(abs(change))}"
        w = c.text(c.w - 62, y + 82, f"{grew} since {_when(since, now)}", 18, MUTE, right=True)
        c.text(62, y + 82, "   ".join(parts), 18, MUTE, max_w=c.w - 144 - w)
        y += step
    if not shown:
        c.text(62, y + 20, "no disks found", 20, MUTE)
    more = len(snap.host.disks) - len(shown)
    _footer(c, snap, f"and {more} more, tap to go back" if more else "tap to go back")
    return Page(c.image, [((0, 0, width, height), "overview")])


def backups(width: int, height: int, snap: Snapshot, now: float) -> Page:
    c = Canvas(width, height)
    _header(c, snap, "Backups", snap.host.name, now)
    y, step = 146, 138
    room = max(1, int((c.h - y - 50) // step))
    order = {DOWN: 0, WARN: 1, UP: 2}
    jobs = [(b, *status(b, now, snap.host.uptime_s)) for b in snap.host.backups or []]
    jobs.sort(key=lambda j: order[j[2]])  # problems first, in case not all fit
    for b, word, state in jobs[:room]:
        c.card(40, y, c.w - 80, step - 16)
        w = c.text(c.w - 62, y + 14, word.upper(), 24, STATE_COLOR[state], bold=True, right=True)
        c.text(62, y + 14, b.name, 24, bold=True, max_w=c.w - 150 - w)
        c.text(62, y + 50, b.about, 18, MUTE, max_w=c.w - 124)
        parts = []
        if b.start:
            took = f", took {duration(b.end - b.start)}" if b.end and b.end >= b.start else ""
            parts.append(f"last run {_when(b.start, now)}{took}")
        if b.result not in ("", "success"):
            parts.append("a condition was not met" if b.result == "skipped" else f"{b.result} {b.code}")
        w = c.text(c.w - 62, y + 84, f"next {_when(b.next, now)}" if b.next else "", 18, MUTE, right=True)
        c.text(62, y + 84, "   ".join(parts), 18, TXT, max_w=c.w - 150 - w)
        y += step
    if not jobs:
        old = snap.host.backups is None
        c.text(62, y + 20, "update monitoad-collect on the server to see backups" if old else "no backup timers found", 20, MUTE)
    more = len(jobs) - room
    _footer(c, snap, f"and {more} more, tap to go back" if more > 0 else "tap to go back")
    return Page(c.image, [((0, 0, width, height), "overview")])


def detail(width: int, height: int, snap: Snapshot, s: Service, now: float) -> Page:
    c = Canvas(width, height)
    _header(c, snap, s.module.name, snap.host.name, now)
    c.card(40, 146, c.w - 80, c.h - 206)
    col = STATE_COLOR[s.reading.state]
    c.dot(68, 178, col, 24)
    c.text(106, 172, s.reading.state.upper(), 28, col, bold=True)
    if s.reading.summary:
        c.text(c.w - 68, 176, s.reading.summary, 24, right=True, max_w=c.w / 2)
    y = 232
    limit = c.h - 60 - 56
    for row in s.reading.rows + _watch_rows(s, now):
        if y > limit:
            break
        c.text(68, y, row.label, 22, MUTE)
        c.text(c.w - 68, y, row.value, 22, STATE_COLOR.get(row.state, TXT), bold=True, right=True, max_w=c.w / 2)
        y += 44
    if not s.has_key and s.module.key_hint and y <= limit:
        c.text(68, y + 8, f"Add an API key to see {s.module.key_hint}.", 18, MUTE, max_w=c.w - 136)
    _footer(c, snap, "tap to go back")
    return Page(c.image, [((0, 0, width, height), "overview")])


def message(width: int, height: int, title: str, text: str) -> Page:
    c = Canvas(width, height)
    c.text(40, c.h / 2 - 50, title, 36, bold=True, max_w=c.w - 80)
    c.text(40, c.h / 2 + 10, text, 20, MUTE, max_w=c.w - 80)
    return Page(c.image)
