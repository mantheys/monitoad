"""The pages behind the four tiles: processor, memory and temperature. Disks have their own in pages."""

from __future__ import annotations

from collections.abc import Iterable

from ..core import Sample, Snapshot
from ..fmt import short, size
from ..modules import DOWN, UP, WARN, Row
from ..usage import Rates, warn_at
from .pages import AMBER, BLUE, GREEN, LINE, MUTE, STATE_COLOR, TXT, Canvas, Page, chart_span, draw_chart, footer, gpu_level, header, level, metric_tabs, range_tabs, sensor_heat

Item = tuple[str, str, float, tuple]  # name, value, share of the bar, colour


def _frame(width: int, height: int, snap: Snapshot, title: str, samples: Iterable[Sample], now: float, page_id: str,
           tabs_x: float = 350):
    c = Canvas(width, height)
    samples = list(samples)
    t0, t1, text = chart_span(snap, samples, now)
    header(c, snap, title, text, now)
    c.targets += range_tabs(c, page_id, tabs_x)
    page = Page(c.image, c.targets)
    footer(c, snap)
    return c, page, samples, t0, t1


def _rows(c: Canvas, title: str, rows: list[Row], x: float, y: float, w: float, h: float) -> None:
    c.card(x, y, w, h)
    c.text(x + 22, y + 18, title, 18, MUTE)
    top = y + 52
    for row in rows:
        if top > y + h - 30:
            break
        vw = c.text(x + w - 22, top, row.value, 19, STATE_COLOR.get(row.state, TXT), bold=True, right=True, max_w=w * 0.62)
        c.text(x + 22, top, row.label, 19, MUTE, max_w=w - 60 - vw)
        top += 34


def _bars(c: Canvas, title: str, items: list[Item], x: float, y: float, w: float, h: float, empty: str) -> None:
    c.card(x, y, w, h)
    c.text(x + 22, y + 18, title, 18, MUTE)
    top = y + 50
    for name, value, share, color in items[: max(1, int((h - 60) // 50))]:
        vw = c.text(x + w - 22, top, value, 19, bold=True, right=True)
        c.text(x + 22, top, name, 19, max_w=w - 60 - vw)
        c.bar(x + 22, top + 28, w - 44, share, color, 8)
        top += 50
    if not items:
        c.text(x + 22, top, empty, 18, MUTE, max_w=w - 44)


def _columns(c: Canvas, top: float = 336) -> tuple[float, float, float, float, float]:
    w = (c.w - 100) / 2
    return 40, 60 + w, top, w, c.h - 60 - top


def cpu(width: int, height: int, snap: Snapshot, samples: Iterable[Sample], rates: Rates, now: float,
        page_id: str = "cpu", metric: str = "") -> Page:
    options = [("load", "Load"), ("temp", "Temp")]
    metric = metric or options[0][0]
    c, page, samples, t0, t1 = _frame(width, height, snap, "CPU", samples, now, page_id)
    if metric == "temp":
        draw_chart(c, 146, 208, "CPU TEMP", "°C", [(s.ts, s.temp) for s in samples], 90, 65, 80, t0, t1, pad_top=38)
    else:
        draw_chart(c, 146, 208, "LOAD", "%", [(s.ts, s.cpu) for s in samples], 100, 70, 88, t0, t1, pad_top=38)
    metric_tabs(c, page_id, options, 146)
    h, u = snap.host, snap.host.usage
    left, right, y, w, ch = _columns(c, 374)
    rows = [Row("Busy now", "--" if rates.cpu is None else f"{rates.cpu:.1f}%")]
    if h.load:
        rows.append(Row("Load 1, 5, 15 min", "  ".join(short(v) for v in h.load)))
    if u and u.model:
        rows.append(Row("Model", u.model))
    rows.append(Row("Threads", str(h.nproc)))
    if u and u.mhz:
        rows.append(Row("Fastest clock now", f"{u.mhz / 1000:.1f} GHz"))
    _rows(c, "PROCESSOR", rows, left, y, w, ch)
    if rates.cores and ch > 320:  # one thin bar per thread
        n, x0, span, base, tall = len(rates.cores), left + 22, w - 44, y + ch - 20, 72
        step = span / n
        bar = max(2.0, min(26.0, step * 0.7))
        c.text(x0, base - tall - 28, "EACH THREAD", 16, MUTE)
        for i, v in enumerate(rates.cores):
            x = x0 + i * step
            c.card(x, base - tall, bar, tall, LINE, min(4, bar / 2))
            part = max(3.0, tall * min(100.0, v) / 100)
            c.card(x, base - part, bar, part, level(v), min(4, bar / 2, part / 2))
    top = sorted(rates.groups.items(), key=lambda g: -g[1])
    items = [(name, f"{v:.1f}%", v / max(100.0, top[0][1]), BLUE) for name, v in top]
    _bars(c, "BUSIEST, 100% IS ONE THREAD", items, right, y, w, ch, "known after the next refresh")
    return page


def memory(width: int, height: int, snap: Snapshot, samples: Iterable[Sample], now: float,
           page_id: str = "memory", metric: str = "") -> Page:
    options = [("mem", "Used"), ("swap", "Swap")]
    metric = metric or options[0][0]
    c, page, samples, t0, t1 = _frame(width, height, snap, "Memory", samples, now, page_id)
    if metric == "swap":
        draw_chart(c, 146, 208, "SWAP", "%", [(s.ts, s.swap) for s in samples], 100, 50, 80, t0, t1, pad_top=38)
    else:
        draw_chart(c, 146, 208, "MEMORY", "%", [(s.ts, s.mem) for s in samples], 100, 70, 88, t0, t1, pad_top=38)
    metric_tabs(c, page_id, options, 146)
    h, u = snap.host, snap.host.usage
    left, right, y, w, ch = _columns(c, 374)
    total, free = h.mem_total_kb, h.mem_available_kb
    used = total - free
    rows = [Row("Used by programs", size(used * 1024)), Row("Available", size(free * 1024)), Row("Installed", size(total * 1024))]
    cache = 0
    if u and u.mem and total:
        m = u.mem
        # Cache the kernel gives back when programs need it, so it is part of "available".
        cache = max(0, min(free, m.get("Cached", 0) + m.get("Buffers", 0) + m.get("SReclaimable", 0) - m.get("Shmem", 0)))
        rows.insert(1, Row("File cache, freed on demand", size(cache * 1024)))
        if swap := m.get("SwapTotal", 0):
            out = swap - m.get("SwapFree", 0)
            rows.append(Row("Swap used", f"{size(out * 1024)} of {size(swap * 1024)}", WARN if out > swap / 2 else ""))
        else:
            rows.append(Row("Swap", "none"))
    _rows(c, "MEMORY", rows, left, y, w, ch)
    if total and ch > 300:
        x0, span, base = left + 22, w - 44, y + ch - 46
        c.card(x0, base, span, 22, LINE, 8)
        c.card(x0, base, max(16, span * (used + cache) / total), 22, (70, 95, 130), 8)
        c.card(x0, base, max(16, span * used / total), 22, level(100 * used / total), 8)
        c.text(x0, base - 28, "PROGRAMS", 16, level(100 * used / total))
        c.text(x0 + 110, base - 28, "CACHE", 16, (120, 150, 190))
        c.text(x0 + 180, base - 28, "FREE", 16, MUTE)
    groups = u.groups if u else []
    items = [(g.name, size(g.mem_kb * 1024), g.mem_kb / max(1, groups[0].mem_kb), BLUE) for g in groups]
    _bars(c, "USING THE MOST", items, right, y, w, ch, "needs control groups v2 on the server")
    return page


def gpu(width: int, height: int, snap: Snapshot, samples: Iterable[Sample], now: float,
        page_id: str = "gpu", metric: str = "") -> Page:
    options = [("temp", "Temp"), ("vram", "VRAM")]
    metric = metric or options[0][0]
    c, page, samples, t0, t1 = _frame(width, height, snap, "GPU", samples, now, page_id)
    if metric == "vram":
        draw_chart(c, 146, 208, "VRAM", "%", [(s.ts, s.vram) for s in samples], 100, 85, 95, t0, t1, pad_top=38)
    else:
        draw_chart(c, 146, 208, "GPU TEMP", "°C", [(s.ts, s.gpu) for s in samples], 100, 75, 90, t0, t1, pad_top=38)
    metric_tabs(c, page_id, options, 146)
    h = snap.host
    left, right, y, w, ch = _columns(c, 374)
    gpus = h.gpus or []
    rows = []
    for g in gpus:
        temp = "--" if g.temp_c is None else f"{g.temp_c} °C"
        if g.crit_c:
            temp += f", limit {g.crit_c}"
        hot = g.temp_c is not None and gpu_level(g.temp_c, g.crit_c) != GREEN
        rows.append(Row(f"{g.name} temperature", temp, WARN if hot else UP))
        if g.mhz is not None:
            rows.append(Row(f"{g.name} clock now", f"{g.mhz} MHz"))
        if g.fan_pct is not None:
            rows.append(Row(f"{g.name} fan", f"{g.fan_pct}%"))
        if g.vram_used is not None and g.vram_total:
            rows.append(Row(f"{g.name} VRAM", f"{size(g.vram_used)} of {size(g.vram_total)}"))
    if not rows:
        rows = [Row("No GPU found", "" if h.gpus is not None else "update monitoad-collect on the server")]
    _rows(c, "GRAPHICS CARDS", rows, left, y, w, ch)
    items = [(g.name, f"{g.temp_c} °C", g.temp_c / (g.crit_c or 100), gpu_level(g.temp_c, g.crit_c))
             for g in gpus if g.temp_c is not None]  # fmt: skip
    _bars(c, "TEMPERATURE BY CARD", items, right, y, w, ch, "no GPU found")
    return page


def temperature(width: int, height: int, snap: Snapshot, samples: Iterable[Sample], now: float,
                page_id: str = "temperature", metric: str = "") -> Page:
    options = [("temp", "CPU"), ("gpu", "GPU")]
    metric = metric or options[0][0]
    c, page, samples, t0, t1 = _frame(width, height, snap, "Heat", samples, now, page_id)
    if metric == "gpu":
        draw_chart(c, 146, 208, "GPU TEMP", "°C", [(s.ts, s.gpu) for s in samples], 100, 75, 90, t0, t1, pad_top=38)
    else:
        draw_chart(c, 146, 208, "CPU TEMP", "°C", [(s.ts, s.temp) for s in samples], 90, 65, 80, t0, t1, pad_top=38)
    metric_tabs(c, page_id, options, 146)
    h, u = snap.host, snap.host.usage
    left, right, y, w, ch = _columns(c, 374)
    sensors, fans = (u.sensors, u.fans) if u else ([], [])
    cores = [s for s in sensors if s[0].startswith("Core ")]
    others = [s for s in sensors if s not in cores]
    rows = []
    for name, value, limit in others[:6]:
        text = f"{value} °C" + (f", limit {limit}" if limit else "")
        state = UP if not limit or value < warn_at(name, limit) else WARN if value < limit else DOWN
        rows.append(Row(name, text, state))
    if cores:
        rows.append(Row("Cores", f"{min(s[1] for s in cores)} to {max(s[1] for s in cores)} °C"))
    seen = [s.temp for s in samples if s.temp is not None]
    if seen:
        rows.append(Row("CPU in this graph", f"{min(seen):.0f} to {max(seen):.0f} °C"))
    top = u.fan_max if u else {}
    for name, rpm in fans[:3]:
        speed = f"{rpm:,} / {top[name]:,} rpm" if name in top else f"{rpm:,} rpm"
        rows.append(Row(f"Fan {name}" if not name.startswith("Fan") else name, speed))
    _rows(c, "SENSORS", rows or [Row("No sensors", "")], left, y, w, ch)
    hottest = sorted(cores or others, key=lambda s: -s[1])
    items = [(n, f"{v} °C", v / (lim or 100), sensor_heat(n, v, lim)) for n, v, lim in hottest]
    _bars(c, "HOTTEST CORES" if cores else "HOTTEST", items, right, y, w, ch, "no sensors found")
    return page


