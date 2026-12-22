"""Draw the overview and the per-service detail page with Pillow.

Laid out on a 1024x768 grid and scaled, so landscape screens of other sizes work.
Each page returns the image and its tap targets.
"""

from __future__ import annotations

import os
import time
from bisect import bisect_left
from collections.abc import Iterable
from dataclasses import dataclass, field
from functools import lru_cache

from PIL import Image, ImageDraw, ImageFont

from .. import history as past
from ..backups import status
from ..core import DISK_FULL, Sample, Service, Snapshot, problems
from ..fmt import duration, short, size
from ..modules import DOWN, UP, WARN, Row
from ..probe import Disk, Drive, Host
from ..usage import SMC_WARN, Rates, warn_at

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


@lru_cache(maxsize=96)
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
        self.targets: list[tuple[Box, str]] = []

    def px(self, box: Box) -> Box:
        return tuple(round(v * self.s) for v in box)  # type: ignore[return-value]

    def card(self, x, y, w, h, fill=CARD, r=16) -> None:
        self.d.rounded_rectangle(self.px((x, y, x + w, y + h)), round(r * self.s), fill)

    def text_w(self, s, px, bold=False) -> float:
        return self.d.textlength(s, font=_font(bold, max(8, round(px * self.s)))) / self.s

    def fit(self, s, px, max_w, bold=False, least=14) -> int:
        """The largest size up to px at which s is no wider than max_w."""
        if px <= least or self.text_w(s, px, bold) <= max_w:
            return px
        sizes = range(least, px)
        return sizes[max(0, bisect_left(sizes, True, key=lambda n: self.text_w(s, n, bold) > max_w) - 1)]

    def text(self, x, y, s, px, fill=TXT, bold=False, right=False, max_w=None) -> float:
        """Text wider than max_w is first made up to a quarter smaller, then cut."""
        if max_w is not None and self.text_w(s, px, bold) > max_w:
            small = self.fit(s, px, max_w, bold, least=max(14, round(px * 0.75)))
            y += (px - small) * 0.93  # keeps the baseline
            px = small
        if max_w is not None and self.text_w(s, px, bold) > max_w:
            keep = bisect_left(range(len(s)), True, key=lambda n: self.text_w(s[: n + 1] + "…", px, bold) > max_w)
            s = s[:keep].rstrip() + "…"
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


def gpu_level(temp: float, limit: int | None):
    """One rule for a graphics card: amber from 20 °C below its limit, red from 10 below."""
    limit = limit or 100
    return level(temp, limit - 20, limit - 10)


def sensor_heat(name: str, value: float, limit: int | None) -> str:
    """The Heat page's rule for one sensor: amber near its limit, red at it."""
    cool = (limit or 100) - 20 if name not in SMC_WARN else SMC_WARN[name]
    return GREEN if value < cool else AMBER if not limit or value < limit else RED


def gpu_shown(snap: Snapshot) -> bool:
    """The overview shows a GPU box only when a card reports its heat."""
    return any(g.temp_c is not None for g in snap.host.gpus or [])


def _sensor(h: Host, name: str) -> tuple[int | None, int | None]:
    """(value, limit) of the sensor called `name`, when the server reported it."""
    for n, v, lim in (h.usage.sensors if h.usage else []):
        if n == name:
            return v, lim
    return None, None


def _drive_of(h: Host, d: Disk) -> Drive | None:
    """The physical drive a mounted disk lives on, when lsblk told us."""
    dev = d.device.removeprefix("/dev/")
    return next((dr for dr in h.drives or [] if dev.startswith(dr.name)), None)


def _internal(h: Host, d: Disk) -> bool:
    """Is this mount on an internal drive, so the DRIVE box represents it?"""
    dr = _drive_of(h, d)
    return dr is not None and dr.bus != "usb"


def _worst(*colors: str) -> str:
    """The most alarming of the given colors; MUTE and friends never win."""
    order = {GREEN: 0, AMBER: 1, RED: 2}
    return max(colors, key=lambda c: order.get(c, -1))


def header(c: Canvas, snap: Snapshot, title: str, sub: str, now: float, back: str | None = "overview") -> str | None:
    """Title, clock and, when something is wrong, a red banner. Returns the page about it.

    `back` is the page the back button opens. A tap beside a button does nothing, so that an
    accidental touch does not leave the page.
    """
    t = time.localtime(now)
    wrong = problems(snap, now)
    if wrong:
        c.d.rectangle(c.px((0, 0, c.w, 130)), fill=ALARM)
        sub = wrong[0][0] if len(wrong) == 1 else f"{len(wrong)} problems: " + ", ".join(w for w, _ in wrong)
    x = 40
    if back:
        c.card(40, 30, 64, 64, CARD, 32)
        c.d.line(c.px((78, 46, 62, 62)) + c.px((78, 78)), fill=TXT, width=max(2, round(6 * c.s)), joint="curve")
        c.targets.append((c.px((0, 0, 116, 136)), back))  # larger than it looks, for thumbs
        x = 124
    c.text(x, 34 if not wrong else 22, title, 44, bold=True, max_w=c.w - 220 - x)
    c.text(x, 92 if not wrong else 84, sub, 18 if not wrong else 26, MUTE if not wrong else TXT, bool(wrong), max_w=c.w - 260 - x)
    c.text(c.w - 40, 40, time.strftime("%H:%M", t), 40, bold=True, right=True)
    c.text(c.w - 40, 92, time.strftime("%a %d %b %Y", t), 18, MUTE if not wrong else TXT, right=True)
    if not wrong:
        c.d.line(c.px((40, 124, c.w - 40, 124)), fill=LINE, width=max(1, round(2 * c.s)))
    return wrong[0][1] if wrong else None


def footer(c: Canvas, snap: Snapshot, hint: str = "") -> None:
    if snap.error:
        c.text(40, c.h - 36, f"no connection: {snap.error}", 18, RED, max_w=c.w - 260)
    else:
        c.text(40, c.h - 36, "updated " + time.strftime("%H:%M:%S", time.localtime(snap.ts)), 18, MUTE)
    c.text(c.w - 40, c.h - 36, hint, 18, MUTE, right=True)


def _metric(c: Canvas, x, w, label, value, unit, sub, frac, color, sub_color=MUTE) -> None:
    y, h, pad = 146, 190, 22
    c.card(x, y, w, h)
    c.text(x + pad, y + pad, label, 20, MUTE, max_w=w - 2 * pad)
    room = w - 2 * pad
    big = c.fit(value, 54, room - (c.text_w(unit, 22) + 10 if unit else 0), True, least=30)
    vw = c.text(x + pad, y + 52 + (54 - big) * 0.93, value, big, bold=True, max_w=room)  # keeps the baseline
    c.text(x + pad + vw + 10, y + 80, unit, 22, MUTE, max_w=room - vw - 10)
    c.text(x + pad, y + h - 72, sub, c.fit(sub, 18, room), sub_color, max_w=room)
    if frac is not None:
        c.bar(x + pad, y + h - 42, w - 2 * pad, frac, color)


def _metrics(c: Canvas, snap: Snapshot, rates: Rates | None = None) -> None:
    """One box per physical component: CPU, drive, GPU (or network), memory.

    Each box headlines its load and keeps its own temperature beside it; the bar and the
    sub-line turn amber or red when that component has something to worry about.
    """
    h, gap = snap.host, 20
    rates = rates or Rates()
    w = (c.w - 80 - 3 * gap) / 4
    x = [40 + i * (w + gap) for i in range(4)]

    # CPU: busy now; package temperature and the SMC's Te0T next to it.
    busy, temp = rates.cpu, h.temp_c
    te0t, te0t_lim = _sensor(h, "Te0T")
    tcol = level(temp, 65, 80) if temp is not None else MUTE
    tecol = level(te0t, warn_at("Te0T", te0t_lim), te0t_lim) if te0t is not None and te0t_lim else MUTE
    bcol = level(busy) if busy is not None else MUTE
    sub = " · ".join(p for p in (f"{temp}°C" if temp is not None else "",
                                 f"Te0T {te0t}°" if te0t is not None else "") if p)
    tcol = _worst(tcol, tecol)
    _metric(c, x[0], w, "CPU", f"{busy:.0f}" if busy is not None else "--",
            "%" if busy is not None else "", sub or "no sensor",
            busy / 100 if busy is not None else None, _worst(bcol, tcol),
            tcol if tcol in (AMBER, RED) else MUTE)

    # DRIVE: the physical drive the server is hosted on -- its heat and its I/O, not the
    # filesystems mounted on it; that logical view stays in the list below.
    root = next((d for d in h.disks if d.mount == "/"), None)
    dev = root.device.removeprefix("/dev/") if root else ""
    r = rates.disks.get(dev) if root else None  # the partition's own counters, as on the disks page
    name = "NVMe drive" if dev.startswith("nvme") else ""
    t, lim = _sensor(h, name) if name else (None, None)
    n = sum(1 for d in h.drives or [] if d.bus != "usb")
    io = f"↓ {size(r[0])}/s ↑ {size(r[1])}/s" if r else ""
    many = f"×{n}" if n > 1 else ""
    if t is not None:
        _metric(c, x[1], w, "DRIVE", f"{t}", "°C", " · ".join(p for p in (io, many) if p),
                t / (lim or 100), sensor_heat(name, t, lim))
    elif r:
        total = r[0] + r[1]
        unit, div = ("MB/s", 1e6) if total >= 1e6 else ("KB/s", 1e3) if total >= 1e3 else ("B/s", 1)
        _metric(c, x[1], w, "DRIVE", short(total / div, 1), unit,
                " · ".join(p for p in (io, many) if p), None, BLUE)
    else:
        _metric(c, x[1], w, "DRIVE", "--", "",
                "no system disk" if not root else "no readings yet", None, MUTE)

    # GPU: temperature headline with VRAM and clock beside it; NETWORK where there is no GPU.
    gpus = [g for g in h.gpus or [] if g.temp_c is not None]
    if gpus:
        g = max(gpus, key=lambda g: g.temp_c - (g.crit_c or 100))  # the one closest to its limit
        if g.vram_used is not None and g.vram_total:
            pct = 100 * g.vram_used / g.vram_total
            vram = f"VRAM {pct:.0f}%" if pct >= 10 else f"VRAM {pct:.1f}%"  # 5 MB of 6 GB is 0.1%, not 0%
        else:
            vram = ""
        sub = " · ".join(p for p in (vram, f"{g.mhz} MHz" if g.mhz is not None else "") if p)
        label = f"GPU ×{len(gpus)}" if len(gpus) > 1 else "GPU"
        _metric(c, x[2], w, label, f"{g.temp_c}", "°C", sub, g.temp_c / (g.crit_c or 100),
                gpu_level(g.temp_c, g.crit_c))
    elif rates.net:
        down, up = rates.net
        total = down + up
        unit, div = ("MB/s", 1e6) if total >= 1e6 else ("KB/s", 1e3) if total >= 1e3 else ("B/s", 1)
        _metric(c, x[2], w, "NETWORK", short(total / div, 1), unit,
                f"↓ {size(down)}/s ↑ {size(up)}/s", None, BLUE)
    else:
        _metric(c, x[2], w, "NETWORK", "--", "", "no rates yet", None, MUTE)

    # MEMORY: used; the SMC's TM1a temperature and the swap rule beside it.
    total, free = h.mem_total_kb / 2**20, h.mem_available_kb / 2**20
    f = (total - free) / total if total else 0
    t, _ = _sensor(h, "TM1a")
    mem = h.usage.mem if h.usage else {}
    swap, swapfree = mem.get("SwapTotal", 0), mem.get("SwapFree", 0)
    swapping = bool(swap) and swap - swapfree > swap / 2
    sub = " · ".join(([f"{t}°C"] if t is not None else []) + [f"{free:.1f} GB free"]
                     + ([f"swap {100 * (swap - swapfree) / swap:.0f}%"] if swapping else []))
    hot = _worst(level(f * 100), AMBER if swapping else GREEN)
    _metric(c, x[3], w, "MEMORY", short(total - free, 1), f"/ {total:.0f} GB", sub, f, hot,
            AMBER if swapping else MUTE)


def overview(width: int, height: int, snap: Snapshot, now: float, rates: Rates | None = None) -> Page:
    c = Canvas(width, height)
    page = Page(c.image, c.targets)
    up = snap.host.uptime_s
    alarm = header(c, snap, snap.host.name, f"up {duration(up)}" if up is not None else "", now, back=None)
    if alarm and alarm != "overview":
        page.targets.append((c.px((0, 0, c.w - 260, 136)), alarm))
    page.targets.append((c.px((0, 0, c.w, 136)), "system"))
    _metrics(c, snap, rates)
    for i, target in enumerate(("cpu", "system-disk", "gpu" if gpu_shown(snap) else "system", "memory")):
        x = 40 + i * (c.w - 60) / 4
        page.targets.append((c.px((x, 146, x + (c.w - 140) / 4, 336)), target))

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
    others = [d for d in snap.host.disks if d.mount != "/" and not _internal(snap.host, d)]
    y = top + 62
    room = max(1, int((ch - 62 - (70 if jobs else 0)) // 92))
    for d in others[:room]:
        pw = c.text(x + cw - 24, y + 4, f"{d.pct}%", 18, level(d.pct), right=True)
        c.text(x + 24, y, d.mount, 22, bold=True, max_w=cw - 64 - pw)
        c.text(x + 24, y + 31, f"{size(d.used_kb * 1024)} / {size(d.size_kb * 1024)}", 18, MUTE)
        c.bar(x + 24, y + 60, cw - 48, d.pct / 100, level(d.pct))
        y += 92
    if len(others) > room:
        c.text(x + 24, y - 12, f"and {len(others) - room} more", 18, MUTE)
    if not others:
        c.text(x + 24, y, "no other disks", 20, MUTE)
    footer(c, snap, "tap a box for details")
    return page


def _when(ts: float, now: float) -> str:
    t = time.localtime(ts)
    same_day = t[:3] == time.localtime(now)[:3]
    if now - ts > 300 * 86400:
        return time.strftime("%d %b %Y", t)
    return time.strftime("%H:%M" if same_day else "%d %b %H:%M", t)


def _watch_rows(s: Service, now: float) -> list[Row]:
    """Rows every service gets, with or without an API key."""
    rows = []
    if s.seconds is not None:
        slow = s.seconds >= 1
        rows.append(Row("Answers in", f"{s.seconds * 1000:.0f} ms", WARN if slow else ""))
    if s.url:
        rows.append(Row("Address", s.url.partition("//")[2]))
    if w := s.watch:
        if w.down_since is not None:
            rows.append(Row("Down since", f"{_when(w.down_since, now)} ({duration(now - w.down_since)})", DOWN))
        elif w.last:
            rows.append(Row("Last outage", f"{_when(w.last[0], now)} for {duration(w.last[1] - w.last[0])}", WARN))
        rows.append(Row(f"Outages since {_when(w.since, now)}", str(w.outages) if w.outages else "none"))
    return rows


def metric_tabs(c: Canvas, page_id: str, options: list[tuple[str, str]], y: float) -> None:
    """Pills in the chart card's top row that switch which metric the graph shows.

    Each option is (key, label); the page id carries the choice as "page:key", and the
    range suffix ("-24h") is kept when switching. Targets land in c.targets.
    """
    base, _ = split_range(page_id)
    page, _, current = base.partition(":")
    suffix = page_id[len(base):]
    x = c.w - 62
    for key, label in reversed(options):
        w = c.text_w(label, 16, True) + 28
        x -= w
        on = key == (current or options[0][0])
        c.card(x, y + 8, w, 32, TXT if on else LINE, 16)
        c.text(x + (w - c.text_w(label, 16, True)) / 2, y + 16, label, 16, BG if on else MUTE, bold=True)
        c.targets.append((c.px((x - 4, y, x + w + 4, y + 48)), f"{page}:{key}{suffix}"))
        x -= 8


def draw_chart(c: Canvas, y: float, h: float, label: str, unit: str, points: list[tuple[float, float | None]],
           top: float, warn: float, bad: float, t0: float, t1: float,
           also: list[tuple[float, float | None]] | None = None, legend: tuple[str, str] | None = None,
           fmt=None, pad_top: float = 0) -> None:  # fmt: skip
    """One line, or two when `also` is given; `fmt` formats values (the y labels and the headline).

    `pad_top` lowers the plot inside the card, making room for the metric pills above it."""
    c.card(40, y, c.w - 80, h)
    series = [points] + ([also] if also else [])
    values = [v for pts in series for _, v in pts if v is not None]
    c.text(62, y + 16, label, 20, MUTE)
    if not values:
        c.text(62, y + 46, "--", 36, bold=True)
        return
    if also:  # the headline is the two series together, read + write
        totals = [(r or 0) + (w or 0) for (_, r), (_, w) in zip(points, also) if r is not None or w is not None]
        last, peak = (totals[-1] if totals else None), (max(totals) if totals else max(values))
    else:
        last, peak = points[-1][1], max(values)
    now = "--" if last is None else (fmt(last) if fmt else f"{last:.0f}{unit}")
    c.text(62, y + 44, now, c.fit(now, 36, 160, True), MUTE if last is None else level(last, warn, bad), bold=True)
    peak_text = fmt(peak) if fmt else f"{peak:.0f}{unit}"
    c.text(62, y + h - 38, f"max {peak_text}", 18, MUTE)
    x0, x1, y0, y1 = 240, c.w - 62, y + 18 + pad_top, y + h - 18
    if legend:  # which colour is which series, under the headline, clear of the plot
        lx = 62.0
        for word, color in ((legend[0], BLUE), (legend[1], GREEN)):
            c.text(lx, y + 92, word, 14, color)
            lx += c.text_w(word, 14) + 14
    top = max(top, max(values))
    for f in (0, 0.5, 1):
        gy = y1 - f * (y1 - y0)
        c.d.line(c.px((x0, gy, x1, gy)), fill=LINE, width=1)
    span = t1 - t0  # one clock format for the whole axis, so the labels agree with each other
    clock = ("%H:%M" if span <= 12 * 3600 else "%d %b %H:%M" if span <= 3 * 86400
             else "%d %b" if span <= 300 * 86400 else "%d %b %Y")
    # x axis: end times under the plot; the first is indented, clear of the y axis's 0
    for ts, x, right in ((t0, x0 + 34, False), (t1, x1, True)):
        c.text(x, y1 + 3, time.strftime(clock, time.localtime(ts)), 14, MUTE, right=right)
    mid = time.strftime(clock, time.localtime((t0 + t1) / 2))
    c.text((x0 + x1) / 2 - c.text_w(mid, 14) / 2, y1 + 3, mid, 14, MUTE)

    def line(pts: list[tuple[float, float | None]], color) -> None:
        run: list[tuple[float, float]] = []
        for ts, v in [*pts, (t1, None)]:
            if v is not None:
                px = x0 + (x1 - x0) * (ts - t0) / (t1 - t0)
                run.append((px * c.s, (y1 - (y1 - y0) * max(0.0, v) / top) * c.s))
                continue
            if len(run) > 1:  # a missing value breaks the line instead of hiding the gap
                c.d.line(run, fill=color, width=max(2, round(3 * c.s)))
            run = []

    line(points, BLUE)
    if also:
        line(also, GREEN)
    for f in (0, 0.5, 1):  # y axis: each gridline carries its value; drawn last, on a patch
        gy = y1 - f * (y1 - y0)  # of card colour, so the lines pass behind the text
        s = fmt(f * top) if fmt else f"{f * top:.0f}"
        c.d.rectangle(c.px((x0, gy - 16, x0 + 10 + c.text_w(s, 14), gy - 1)), fill=CARD)
        c.text(x0 + 6, gy - 15, s, 14, MUTE)


RANGES = (("", "6 h", 6 * 3600), ("-24h", "24 h", 86400), ("-7d", "7 days", 7 * 86400))


def split_range(page_id: str) -> tuple[str, int]:
    """("cpu-24h") -> ("cpu", 86400)"""
    for suffix, _, seconds in RANGES[1:]:
        if page_id.endswith(suffix):
            return page_id.removesuffix(suffix), seconds
    return page_id, RANGES[0][2]


def range_tabs(c: Canvas, page_id: str, x: float = 350) -> list[tuple[Box, str]]:
    """Buttons in the header that switch how much time the charts show."""
    base, shown = split_range(page_id)
    targets: list[tuple[Box, str]] = []
    for suffix, label, seconds in RANGES:
        on = seconds == shown
        c.card(x, 28, 106, 48, TXT if on else CARD, 24)
        c.text(x + 53 - c.text_w(label, 20, True) / 2, 40, label, 20, BG if on else TXT, bold=True)
        targets.append((c.px((x - 5, 0, x + 111, 80)), base + suffix))
        x += 116
    return targets


def chart_span(snap: Snapshot, samples: list[Sample], now: float) -> tuple[float, float, str]:
    """Start and end of the charts, and the same as text."""
    t1 = samples[-1].ts if samples else now
    t0 = min(samples[0].ts, t1 - 600) if samples else now - 600
    return t0, t1, f"{snap.host.name}, {_when(t0, now)} to {_when(t1, now)}"


def history(width: int, height: int, snap: Snapshot, samples: Iterable[Sample], now: float, page_id: str = "history") -> Page:
    c = Canvas(width, height)
    samples = list(samples)
    t0, t1, text = chart_span(snap, samples, now)
    header(c, snap, "History", text, now, back="system")
    c.targets += range_tabs(c, page_id)
    h = (c.h - 146 - 60 - 40) / 3
    charts = (("CPU LOAD", "%", "cpu", 100, 70, 88), ("MEMORY", "%", "mem", 100, 70, 88), ("CPU TEMP", "°C", "temp", 90, 65, 80))
    for i, (label, unit, name, top, warn, bad) in enumerate(charts):
        points = [(s.ts, getattr(s, name)) for s in samples]
        draw_chart(c, 146 + i * (h + 20), h, label, unit, points, top, warn, bad, t0, t1)
    footer(c, snap)
    return Page(c.image, c.targets)


def _soon(days: float) -> str:
    if days < 14:
        return f"{max(1, round(days))} days" if days >= 1.5 else "a day"
    return f"{round(days / 7)} weeks" if days < 60 else f"{round(days / 30.4)} months"


def backups(width: int, height: int, snap: Snapshot, now: float) -> Page:
    c = Canvas(width, height)
    header(c, snap, "Backups", snap.host.name, now)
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
        if b.remembered:
            parts.append("result from before a restart")
        if b.result not in ("", "success"):
            parts.append("a condition was not met" if b.result == "skipped" else f"{b.result} {b.code}")
        w = c.text(c.w - 62, y + 84, f"next {_when(b.next, now)}" if b.next else "", 18, MUTE, right=True)
        c.text(62, y + 84, "   ".join(parts), 18, TXT, max_w=c.w - 150 - w)
        y += step
    if not jobs:
        old = snap.host.backups is None
        c.text(62, y + 20, "update monitoad-collect on the server to see backups" if old else "no backup timers found", 20, MUTE)
    more = len(jobs) - room
    footer(c, snap, f"and {more} more" if more > 0 else "")
    return Page(c.image, c.targets)


def system(width: int, height: int, snap: Snapshot, now: float, net: tuple[float, float] | None = None) -> Page:
    c = Canvas(width, height)
    h = snap.host
    header(c, snap, "System", h.name, now)
    c.card(350, 28, 150, 48, CARD, 24)
    c.text(425 - c.text_w("History", 20, True) / 2, 40, "History", 20, bold=True)
    c.card(510, 28, 150, 48, CARD, 24)
    c.text(585 - c.text_w("Sensors", 20, True) / 2, 40, "Sensors", 20, bold=True)
    c.card(40, 146, c.w - 80, c.h - 206)
    rows = [Row("Operating system", h.os or "unknown"), Row("Kernel", h.kernel or "unknown")]
    if h.uptime_s is not None:
        rows.append(Row("Running since", f"{_when(now - h.uptime_s, now)} ({duration(h.uptime_s)})"))
    if net:
        rows.append(Row("Network now", f"{size(net[0])}/s in, {size(net[1])}/s out"))
    rows.append(Row("Restart needed", "yes, for an update" if h.reboot else "no", WARN if h.reboot else ""))
    failed = h.failed or []
    count = "unknown" if h.failed is None else str(len(failed)) if failed else "none"
    rows.append(Row("Failed system services", count, DOWN if failed else ""))
    y = 172
    for row in rows:
        c.text(68, y, row.label, 22, MUTE)
        c.text(c.w - 68, y, row.value, 22, STATE_COLOR.get(row.state, TXT), bold=True, right=True, max_w=c.w / 2)
        y += 44
    room = max(0, int((c.h - 70 - y) // 60))
    for name, about in failed[:room]:
        c.text(68, y, name, 22, RED, bold=True, max_w=c.w - 136)
        c.text(68, y + 28, about, 18, MUTE, max_w=c.w - 136)
        y += 60
    more = len(failed) - room
    footer(c, snap, f"and {more} more" if more > 0 else "")
    c.targets.append((c.px((345, 0, 505, 80)), "history"))
    c.targets.append((c.px((505, 0, 665, 80)), "temperature"))
    return Page(c.image, c.targets)


def detail(width: int, height: int, snap: Snapshot, s: Service, now: float, answers: Iterable[tuple[float, float | None]] = (),
           counts: list | None = None, busy: float | None = None) -> Page:  # fmt: skip
    c = Canvas(width, height)
    header(c, snap, s.module.name, snap.host.name, now)
    col = STATE_COLOR[s.reading.state]
    c.card(40, 146, c.w - 80, 56)
    c.dot(62, 164, col)
    c.text(94, 159, s.reading.state.upper(), 24, col, bold=True)
    if s.reading.summary:
        c.text(c.w - 62, 161, s.reading.summary, 22, right=True, max_w=c.w / 2)

    rows = list(s.reading.rows)
    if s.reading.total is not None and (more := past.added(counts or [], s.reading.total, now)):
        n, days = more
        rows.insert(1, Row(f"Change in {days} days" if days > 1 else "Since yesterday", f"{n:+,}" if n else "none"))
    server = _watch_rows(s, now)
    group = next((g for g in snap.host.usage.groups if g.name == s.module.name), None) if snap.host.usage else None
    if group:
        server.append(Row("Memory", size(group.mem_kb * 1024)))
        server.append(Row("Processor", "--" if busy is None else f"{busy:.1f}% of a thread"))
        if group.age_s is not None:
            server.append(Row("Started", f"{_when(now - group.age_s, now)} ({duration(group.age_s)})"))
    w, top, chart_h = (c.w - 100) / 2, 218, 130
    h = c.h - 60 - top - chart_h - 16
    for x, title, part in ((40, s.module.name.upper(), rows), (60 + w, "ON THE SERVER", server)):
        c.card(x, top, w, h)
        c.text(x + 22, top + 16, title, 18, MUTE)
        y, room = top + 48, max(1, int((h - 52) // 31))
        for row in part if len(part) <= room else part[: room - 1]:
            vw = c.text(x + w - 22, y, row.value, 19, STATE_COLOR.get(row.state, TXT), bold=True, right=True, max_w=w * 0.62)
            c.text(x + 22, y, row.label, 19, MUTE, max_w=w - 56 - vw)
            y += 31
        if len(part) > room:
            c.text(x + 22, y, f"and {len(part) - room + 1} more", 18, MUTE)
        if x == 40 and not s.has_key and s.module.key_hint:
            c.text(x + 22, y + 6, "Add an API key to see", 18, MUTE)
            c.text(x + 22, y + 30, s.module.key_hint + ".", 18, MUTE, max_w=w - 44)
    points = [(ts, None if v is None else v * 1000) for ts, v in answers]
    t1 = points[-1][0] if points else now
    t0 = min(points[0][0], t1 - 600) if points else now - 600
    slowest = max((v for _, v in points if v is not None), default=0)
    draw_chart(c, c.h - 60 - chart_h, chart_h, "ANSWER TIME", " ms", points, max(20, slowest * 1.2), 500, 1000, t0, t1)
    footer(c, snap)
    return Page(c.image, c.targets)


def message(width: int, height: int, title: str, text: str) -> Page:
    c = Canvas(width, height)
    c.text(40, c.h / 2 - 50, title, 36, bold=True, max_w=c.w - 80)
    c.text(40, c.h / 2 + 10, text, 20, MUTE, max_w=c.w - 80)
    return Page(c.image)
