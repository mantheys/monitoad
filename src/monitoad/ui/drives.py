"""The disks page, and one page per drive with its folders."""

from __future__ import annotations

from collections.abc import Iterable

from .. import history as past
from ..core import Sample, Snapshot
from ..fmt import size
from ..modules import DOWN, UP, WARN, Row
from ..probe import Disk, Drive
from .metrics import _columns, _frame, _rows
from .pages import AMBER, BLUE, CARD, GREEN, LINE, MUTE, RED, TXT, Box, Canvas, Page, _sensor, _soon, _when, draw_chart, footer, header, level, metric_tabs, sensor_heat

Stored = dict[str, list]
Speeds = dict[str, tuple[float, float]]
_SEP = "\n"  # between mount and folder in a page id: names in the folder list cannot hold it
_OWN = "\0files"  # the entry for files that are not in a folder; no real name can be this
_BUS = {"usb": "USB", "nvme": "NVMe", "sata": "SATA", "ata": "SATA", "sas": "SAS", "mmc": "SD card"}


def _name(d: Disk) -> str:
    return "System disk" if d.mount == "/" else d.mount.rstrip("/").rpartition("/")[2]


def _drive_of(snap: Snapshot, d: Disk) -> Drive | None:
    part = d.device.rpartition("/")[2]
    return next((v for v in snap.host.drives or [] if any(p[0] == part for p in v.parts) or v.name == part), None)


def _about(v: Drive | None) -> str:
    return " ".join(p for p in (v.model, f"({_BUS.get(v.bus, v.bus)})" if v.bus else "") if p) if v else ""


def _growth(d: Disk, start: dict[str, tuple[float, int]], days: list, now: float) -> str:
    since, used = start.get(d.mount, (now, d.used_kb))
    gain, period = d.used_kb - used, f"since {_when(since, now)}"
    if longer := past.change(days, d.used_kb, d.size_kb, now):
        gain, span = longer
        period = f"in {span} days" if span > 1 else "since yesterday"
    grew = "no change" if abs(gain) < 1024 else f"{'+' if gain > 0 else '-'}{size(abs(gain) * 1024)}"
    return f"{grew} {period}"


def _disk(c: Canvas, snap: Snapshot, d: Disk, title: str, y: float, h: float, start: dict, stored: Stored | None,
          speeds: Speeds | None, now: float) -> None:  # fmt: skip
    """One mounted disk: use, growth and, if h allows, speeds."""
    c.card(40, y, c.w - 80, h)
    col = level(d.pct)
    pw = c.text(c.w - 62, y + 12, f"{d.pct}%", 24, col, bold=True, right=True)
    days = (stored or {}).get(d.mount, [])
    left = past.days_left(days, d.avail_kb, d.size_kb, now) if d.avail_kb is not None else None
    fw = 0.0
    if left is not None and left < 3 * 365:
        hue = RED if left < 14 else AMBER if left < 60 else MUTE
        fw = c.text(c.w - 82 - pw, y + 17, f"full in about {_soon(left)}", 18, hue, right=True)
    c.text(62, y + 12, title, 24, bold=True, max_w=c.w - 170 - pw - fw)
    c.bar(62, y + 48, c.w - 124, d.pct / 100, col)
    parts = [f"{size(d.used_kb * 1024)} of {size(d.size_kb * 1024)} used"]
    if d.avail_kb is not None:
        parts.append(f"{size(d.avail_kb * 1024)} free")
    w = c.text(c.w - 62, y + 74, _growth(d, start, days, now), 18, MUTE, right=True)
    c.text(62, y + 74, "   ".join(parts), 18, MUTE, max_w=c.w - 144 - w)
    if h >= 134:
        rw = (speeds or {}).get(d.device.removeprefix("/dev/"))
        w = c.text(c.w - 62, y + 104, " ".join(p for p in (d.device, d.fs) if p), 18, MUTE, right=True, max_w=c.w / 2 - 80)
        text = f"reading {size(rw[0])}/s   writing {size(rw[1])}/s" if rw else "reading --   writing --"
        c.text(62, y + 104, text, 18, TXT, max_w=c.w - 144 - w)


def disks(width: int, height: int, snap: Snapshot, start: dict[str, tuple[float, int]], now: float,
          stored: Stored | None = None, speeds: Speeds | None = None) -> Page:  # fmt: skip
    """Every mounted disk, then the drives that are connected but not mounted. Each opens its own page."""
    c = Canvas(width, height)
    page = Page(c.image, c.targets)
    header(c, snap, "Disks", snap.host.name, now)
    y, bottom, small = 146.0, c.h - 50, 66
    mounted, idle = snap.host.disks, [v for v in snap.host.drives or [] if v.idle]
    space = bottom - y - len(idle) * small
    step = 152 if len(mounted) * 152 <= space else 122
    room = max(1, int((bottom - y) // step))
    shown = mounted[:room]
    for d in shown:
        title = _name(d) if d.mount != "/" else "System disk  /"
        _disk(c, snap, d, title, y, step - 14, start, stored, speeds, now)
        page.targets.append((c.px((40, y, c.w - 40, y + step)), f"disk:{d.mount}"))
        y += step
    fit = idle[: max(0, int((bottom - y) // small))]
    for v in fit:
        c.card(40, y, c.w - 80, small - 12)
        w = c.text(c.w - 62, y + 17, f"{size(v.size)}, not mounted", 18, MUTE, right=True)
        c.text(62, y + 14, v.label or v.model or v.name, 22, bold=True, max_w=c.w - 144 - w)
        page.targets.append((c.px((40, y, c.w - 40, y + small)), f"drive:{v.name}"))
        y += small
    if not shown:
        c.text(62, y + 20, "no disks found", 20, MUTE)
    more = len(mounted) - len(shown) + len(idle) - len(fit)
    footer(c, snap, f"and {more} more, tap a disk for its folders" if more else "tap a disk for its folders")
    return page


def system_disk(width: int, height: int, snap: Snapshot, samples: Iterable[Sample], now: float,
                speeds: Speeds | None = None, page_id: str = "system-disk", metric: str = "") -> Page:
    """The physical drive the server is hosted on: its I/O over time and its heat, not its filesystems."""
    options = [("io", "I/O"), ("temp", "Temp")]
    metric = metric or options[0][0]
    c, page, samples, t0, t1 = _frame(width, height, snap, "System disk", samples, now, page_id, tabs_x=460)
    if metric == "temp":
        draw_chart(c, 146, 208, "DISK TEMP", "°C", [(s.ts, s.dtemp) for s in samples], 90, 65, 80, t0, t1, pad_top=38)
    else:
        read = [(s.ts, s.dio[0] if s.dio else None) for s in samples]
        write = [(s.ts, s.dio[1] if s.dio else None) for s in samples]
        draw_chart(c, 146, 208, "DISK I/O", "B/s", read, 1024, 1e15, 1e16, t0, t1,
                   also=write, legend=("read", "write"), fmt=lambda v: f"{size(v)}/s", pad_top=38)
    metric_tabs(c, page_id, options, 146)
    h = snap.host
    root = next((d for d in h.disks if d.mount == "/"), None)
    if not root:
        c.card(40, 374, c.w - 80, c.h - 60 - 374)
        c.text(62, 404, "No system disk found.", 20, MUTE)
        return page
    v = _drive_of(snap, root)
    dev = root.device.removeprefix("/dev/")
    rw = (speeds or {}).get(dev)
    name = "NVMe drive" if dev.startswith("nvme") else ""
    temp, limit = _sensor(h, name) if name else (None, None)
    heat = sensor_heat(name, temp, limit) if temp is not None else MUTE
    state = {GREEN: UP, AMBER: WARN, RED: DOWN}.get(heat, "")
    ttext = "no sensor" if temp is None else f"{temp} °C" + (f", limit {limit}" if limit else "")
    left, right, y, w, ch = _columns(c, 374)
    _rows(c, "PERFORMANCE NOW", [Row("Temperature", ttext, state),
                                 Row("Reading now", f"{size(rw[0])}/s" if rw else "--"),
                                 Row("Writing now", f"{size(rw[1])}/s" if rw else "--")], left, y, w, ch)
    if temp is not None:  # the same heat bar the overview box shows
        c.bar(left + 22, y + ch - 30, w - 44, temp / (limit or 100), heat)
    _rows(c, "THE DRIVE", [Row("Model", (v.model or "unknown") if v else "unknown"),
                           Row("Connected by", _BUS.get(v.bus, v.bus) if v and v.bus else "unknown"),
                           Row("Capacity", size(v.size) if v else "unknown"),
                           Row("Device", f"/dev/{v.name}" if v else f"/dev/{dev}")], right, y, w, ch)
    return page


def drive(width: int, height: int, snap: Snapshot, page_id: str, folders: dict | None, start: dict[str, tuple[float, int]],
          now: float, stored: Stored | None = None, speeds: Speeds | None = None) -> Page:  # fmt: skip
    kind, _, rest = page_id.partition(":")
    if kind == "drive":
        return _idle(width, height, snap, rest, now)
    mount, *chosen = rest.split(_SEP)
    d = next((d for d in snap.host.disks if d.mount == mount), None)
    c = Canvas(width, height)
    page = Page(c.image, c.targets)
    if d is None:
        header(c, snap, mount, "no longer mounted", now, back="disks")
        footer(c, snap)
        return page
    about = _about(_drive_of(snap, d))
    header(c, snap, _name(d), f"{mount} on {snap.host.name}", now, back="disks")
    _disk(c, snap, d, about or d.mount, 146, 138, start, stored, speeds, now)

    top = (folders or {}).get("mounts", {}).get(mount)
    y = 298.0
    h = c.h - 60 - y
    if not top:
        c.card(40, y, c.w - 80, h)
        if folders is None:
            c.text(62, y + 20, "Folder sizes are not measured on this server.", 20, MUTE)
            c.text(62, y + 52, "See \"Folder sizes\" in docs/COLLECTOR.md.", 20, MUTE)
        else:
            c.text(62, y + 20, "no folders" if top == [] else "measured with the next daily run", 20, MUTE)
    else:
        gap = 14
        w = (c.w - 80 - 2 * gap) / 3
        items: list | None = top
        title, total, path = "FOLDERS", None, f"disk:{mount}"
        for column in range(3):
            real = [f for f in items or [] if f[0] not in (None, _OWN)]
            want = chosen[column] if column < len(chosen) else None
            picked = next((f for f in real if f[0] == want), real[0] if real else None) if column < 2 else None
            boxes = _list(c, title, items, 40 + column * (w + gap), y, w, h, picked, total)
            page.targets += [(box, f"{path}{_SEP}{f[0]}") for box, f in boxes]
            if picked is None:
                title, items, total = "", [], None
                continue
            title, total, path = f"IN {picked[0]}", picked[1], f"{path}{_SEP}{picked[0]}"
            items = _inside(picked)
    footer(c, snap, f"folders measured {_when(folders['time'], now)}, tap one to open it" if top and folders else "")
    return page


def _label(name: str | None) -> str:
    return "smaller folders" if name is None else "loose files" if name == _OWN else name


def _inside(folder: list) -> list | None:
    """What is in a folder, with its own files as one entry. None: not measured that deep yet."""
    if len(folder) < 3:
        return None
    inside = list(folder[2])
    own = folder[1] - sum(f[1] for f in inside)
    if inside and own > max(1024, folder[1] / 100):
        inside.append([_OWN, own])
        inside.sort(key=lambda f: -f[1])
    return inside


def _list(c: Canvas, title: str, items: list | None, x: float, y: float, w: float, h: float, picked: list | None,
          total: int | None = None) -> list[tuple[Box, list]]:  # fmt: skip
    """Folders with bars, biggest first. Returns where the ones that can be tapped are."""
    c.card(x, y, w, h)
    c.text(x + 22, y + 14, title, 18, MUTE, max_w=w - 44)
    if not title:
        return []
    if not items:
        c.text(x + 22, y + 48, "measured with the next daily run" if items is None else "no folders, only files", 18, MUTE, max_w=w - 44)
        return []
    step, top = 44, y + 42
    room = max(1, int((h - 48) // step))
    shown = items if len(items) <= room else items[: room - 1]
    total = total or max(1, sum(i[1] for i in items))
    boxes = []
    for item in shown:
        name, kb = item[0], item[1]
        if picked is item:
            c.card(x + 8, top - 2, w - 16, step - 2, LINE, 10)
        vw = c.text(x + w - 22, top + 3, size(kb * 1024), 19, bold=True, right=True)
        c.text(x + 22, top + 3, _label(name), 19, MUTE if name in (None, _OWN) else TXT, max_w=w - 60 - vw)
        c.card(x + 22, top + 30, w - 44, 6, CARD if picked is item else LINE, 3)
        c.card(x + 22, top + 30, max(6.0, (w - 44) * min(1.0, kb / total)), 6, BLUE, 3)
        if picked is not None and name not in (None, _OWN):
            boxes.append((c.px((x, top - 2, x + w, top + step - 2)), item))
        top += step
    if rest := items[len(shown):]:
        vw = c.text(x + w - 22, top + 8, size(sum(i[1] for i in rest) * 1024), 18, MUTE, right=True)
        more = _label(None) if any(i[0] is None for i in rest) else f"and {len(rest)} more"
        c.text(x + 22, top + 8, more, 18, MUTE, max_w=w - 60 - vw)
    return boxes


def _idle(width: int, height: int, snap: Snapshot, name: str, now: float) -> Page:
    """A drive that is connected but not mounted, so nothing can read its folders."""
    c = Canvas(width, height)
    v = next((v for v in snap.host.drives or [] if v.name == name), None)
    header(c, snap, (v.label or v.model or v.name) if v else name, snap.host.name if v else "no longer connected", now, back="disks")
    if v:
        rows = [("Model", v.model or "unknown"), ("Connected by", _BUS.get(v.bus, v.bus) or "unknown"), ("Size", size(v.size)),
                ("Device", f"/dev/{v.name}"), ("State", "not mounted")]  # fmt: skip
        c.card(40, 146, c.w - 80, 22 + 40 * len(rows))
        y = 164.0
        for label, value in rows:
            c.text(62, y, label, 22, MUTE)
            c.text(c.w - 62, y, value, 22, bold=True, right=True, max_w=c.w * 0.6)
            y += 40
        y += 20
        h = c.h - 60 - y
        c.card(40, y, c.w - 80, h)
        c.text(62, y + 14, "PARTITIONS", 18, MUTE)
        top = y + 46
        for part, bytes_, fs, label, _ in v.parts[: max(0, int((h - 90) // 34))]:
            c.text(62, top, "  ".join(p for p in (label or part, fs or "no file system") if p), 20, max_w=c.w / 2)
            c.text(c.w - 62, top, size(bytes_), 20, bold=True, right=True)
            top += 34
        c.text(62, y + h - 38, "Its folders show up here once the drive is mounted on the server.", 18, MUTE, max_w=c.w - 124)
    footer(c, snap)
    return Page(c.image, c.targets)
