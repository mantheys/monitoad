"""Find services, then read them on every refresh."""

from __future__ import annotations

import json
import time
from collections import deque
from dataclasses import dataclass, field
from pathlib import Path

from . import backups, folders, groups, history, modules, probe, transport, usage
from .config import Config
from .modules import DOWN, Module, Reading

# Ports that are never one of our web services; an HTTP request would only fill their logs.
_NOT_HTTP = {21, 22, 23, 25, 53, 110, 139, 143, 445, 465, 587, 993, 995, 1883, 2049, 3306, 5432, 6379, 22000, 27017}
_MAX_SCAN = 40
_HISTORY_S = 6 * 3600
_GAP_S = 900


@dataclass
class Service:
    module: Module
    url: str | None
    reading: Reading = field(default_factory=lambda: Reading(DOWN, "waiting"))
    seconds: float | None = None  # how long the signature request took in the last refresh
    has_key: bool = False
    watch: Watch | None = None


@dataclass
class Watch:
    """What this run has seen of one service. It starts again when monitoad restarts."""

    since: float
    outages: int = 0
    down_since: float | None = None
    last: tuple[float, float] | None = None  # start and end of the last finished outage

    def update(self, down: bool, now: float) -> None:
        if down and self.down_since is None:
            self.down_since = now
            self.outages += 1
        elif not down and self.down_since is not None:
            self.last = (self.down_since, now)
            self.down_since = None


@dataclass
class Sample:
    """One refresh in the history; the values are None when the server did not answer."""

    ts: float
    cpu: float | None = None  # load per core, percent
    mem: float | None = None  # percent
    temp: float | None = None  # degrees C
    gpu: float | None = None  # degrees C, the hottest graphics card
    dio: tuple[float, float] | None = None  # read and write bytes/s of the system disk
    dtemp: float | None = None  # degrees C, the system disk
    vram: float | None = None  # percent of the hottest graphics card's memory used
    swap: float | None = None  # percent of swap used


@dataclass
class Snapshot:
    ts: float
    host: probe.Host
    services: list[Service]
    error: str = ""


DISK_FULL = 88  # percent
STALE_S = 90


def problems(snap: Snapshot, now: float) -> list[tuple[str, str]]:
    """What needs attention, most urgent first, as (text, page that shows it)."""
    out = []
    if snap.error and now - snap.ts > STALE_S:  # one missed refresh is not worth a banner
        out.append(("No connection to the server", "overview"))
    out += [(f"{s.module.name} is down", s.module.id) for s in snap.services if s.reading.state == DOWN]
    out += [(f"{d.mount} is {d.pct}% full", "disks") for d in snap.host.disks if d.pct >= DISK_FULL]
    for b in snap.host.backups or []:
        if text := backups.problem(b, now, snap.host.uptime_s):
            out.append((text, "backups"))
    out += [(f"{name} failed", "system") for name, _ in snap.host.failed or []]
    return out


class Monitor:
    def __init__(self, cfg: Config) -> None:
        self.cfg = cfg
        self.mods = [m for m in modules.ALL if cfg.service(m.id).enabled]
        self.groups = [groups.Group(k, g) for k, g in cfg.groups.items()]
        self.restarts: dict[str, list] = {}  # unit: [[time, restarts since boot], ...], for restart loops
        self.found: dict[str, str] = {m.id: u for m in self.mods if (u := cfg.service(m.id).url)}
        self.scanned = False
        self.cache: dict[tuple[str, str], tuple[float, probe.Response]] = {}
        self.watches: dict[str, Watch] = {}
        self.history: deque[Sample] = deque(maxlen=_HISTORY_S // cfg.interval)
        self.disk_start: dict[str, tuple[float, int]] = {}  # mount: first time and used KB seen
        self.store = history.History(Path(cfg.state_file).expanduser().with_suffix(".history"))
        self.long: dict = {"points": [], "gpu": [], "dio": [], "extra": [], "disks": {}, "counts": {}}
        self.long_read = 0.0
        self.folders: dict | None = None
        self.rates = usage.Rates()
        self.answers: dict[str, deque[tuple[float, float | None]]] = {}  # service: time, seconds it took
        self.clock_offset = 0.0  # server time minus ours: old displays often have no working clock
        self.last = Snapshot(0, probe.Host(), [])

    # --- detection ---------------------------------------------------------

    def detect(self) -> dict[str, str]:
        """Return {module id: url}. Raises TransportError if the server is unreachable."""
        if self.cfg.collector:
            self.found = {s.module.id: s.url or "" for s in self.fetch()[1]}
            return self.found
        script = probe.Script()
        script.listeners()
        sections = script.split(transport.run(self.cfg, script.text(), 20))
        if not sections.get("curl", "").strip():
            raise transport.TransportError("curl is not installed on the server")
        ports = probe.parse_listeners(sections.get("listen", ""))

        missing = [m for m in self.mods if m.id not in self.found]
        self._try([(m, p) for m in missing for p in m.default_ports if p in ports], ports)

        missing = [m for m in self.mods if m.id not in self.found]
        # Once per start: asking every web port for every module is noisy in their logs.
        if missing and self.cfg.scan_other_ports and not self.scanned:
            others = [p for p in sorted(ports) if p not in _NOT_HTTP][:_MAX_SCAN]
            self._try([(m, p) for m in missing for p in others if p not in m.default_ports], ports)
            self.scanned = True
        self._remember()
        return self.found

    def _try(self, pairs: list[tuple[Module, int]], ports: dict[int, str]) -> None:
        if not pairs:
            return
        script = probe.Script()
        for m, p in pairs:
            script.http(f"{m.id} {p}", f"http://{ports[p]}:{p}", m.signature, max_time=2)
        sections = script.split(transport.run(self.cfg, script.text(), 15 + 2 * len(pairs)))
        for m, p in pairs:
            r = script.response(sections, f"{m.id} {p}")
            if m.id not in self.found and m.matches(r):
                self.found[m.id] = f"http://{ports[p]}:{p}"

    def _remember(self) -> None:
        """Keep found services on disk, so one that is stopped at startup shows as down."""
        path = Path(self.cfg.state_file).expanduser()
        try:
            saved = json.loads(path.read_text())
            old = dict(saved[self.cfg.host])
        except (OSError, ValueError, TypeError, KeyError):
            saved, old = {}, {}
        for m in self.mods:
            if m.id not in self.found and isinstance(old.get(m.id), str):
                self.found[m.id] = old[m.id]
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(json.dumps({**saved, self.cfg.host: self.found}))
        except OSError:
            pass  # read-only system: detection still works, memory does not

    # --- refresh -----------------------------------------------------------

    def refresh(self) -> Snapshot:
        """Read everything once. On failure keep the old data and set `error`."""
        try:
            host, services = self.fetch()
        except transport.TransportError as e:
            self.last.error = str(e)
            self.history.append(Sample(self.now()))
            return self.last
        if host.time is not None:
            offset = host.time - time.time()
            # The server reports whole seconds, so ignore small differences.
            self.clock_offset = offset if abs(offset) > 5 else 0.0
        for b in host.backups or []:
            b.name = self.cfg.backup_names.get(b.name, b.name)
        if host.failed:
            ignored = {u.removesuffix(".service") for u in self.cfg.ignore_units}
            host.failed = [u for u in host.failed if u[0] not in ignored]
        now = self.now()
        for s in services:
            s.watch = self.watches.setdefault(s.module.id, Watch(now))
            s.watch.update(s.reading.state == DOWN, now)
            log = self.answers.setdefault(s.module.id, deque(maxlen=_HISTORY_S // self.cfg.interval))
            log.append((now, None if s.reading.state == DOWN else s.seconds))
        if host.usage and self.last.host.usage:
            self.rates = usage.rates(self.last.host.usage, host.usage)
        dio = _system_dio(host, self.rates)
        for d in host.disks:
            self.disk_start.setdefault(d.mount, (now, d.used_kb))
        self.history.append(_sample(now, host, dio))
        self.last = Snapshot(now, host, services)
        if not self.cfg.collector:
            record(self.store, now, host, services, dio)
        if not self.long_read or time.monotonic() - self.long_read > history.BUCKET_S:
            self._read_long()
        return self.last

    def _read_long(self) -> None:
        try:
            if self.cfg.collector:
                data = json.loads(transport.run(self.cfg, "", 45, history.COMMAND))
                self.long = history.check(data)
                self.folders = folders.check(data["folders"]) if data.get("folders") else None
            else:
                self.long = self.store.read()
                self.folders = folders.read() if self.cfg.host == "local" else None
        except (transport.TransportError, ValueError, OSError):
            return  # keep what we have; an older collector answers with a reading
        finally:
            self.long_read = time.monotonic()

    def samples(self, seconds: float) -> list[Sample]:
        """Our own fine samples, with the stored ones before them and gaps marked."""
        recent = list(self.history)
        first = recent[0].ts if recent else float("inf")
        since = self.now() - seconds
        gpu = dict(map(tuple, self.long.get("gpu", [])))
        dio = {p[0]: (p[1], p[2]) for p in self.long.get("dio", [])}
        extra = {p[0]: tuple(p[1:]) for p in self.long.get("extra", [])}
        old = [Sample(*p, gpu.get(p[0]), dio.get(p[0]), *extra.get(p[0], (None, None, None)))
               for p in self.long["points"] if p[0] < first]
        out: list[Sample] = []
        for s in (s for s in old + recent if s.ts >= since):
            if out and s.ts - out[-1].ts > _GAP_S:
                out.append(Sample((s.ts + out[-1].ts) / 2))
            out.append(s)
        return out

    def fetch(self) -> tuple[probe.Host, list[Service]]:
        """One reading of the server, without history."""
        if self.cfg.collector:
            from . import collect

            return collect.loads(transport.run(self.cfg, "", 45))
        script = probe.Script()
        script.host(self.cfg.backup_timers)
        active = []
        for m in self.mods:
            if url := self.found.get(m.id):
                key = self.cfg.service(m.id).api_key()
                reqs = m.requests(key)
                kept = {}
                for name, req in reqs.items():
                    when, r = self.cache.get((m.id, name), (0.0, None))
                    if r and 0 <= time.time() - when < req.every:
                        kept[name] = r
                    else:
                        script.http(f"{m.id} {name}", url, req)
                active.append((m, url, reqs, kept, key is not None))
        if self.groups:
            script.units([u for g in self.groups for u in g.units + g.optional])
        for g in self.groups:
            if g.url:
                script.http(f"{g.id} web", g.url, g.signature)
        sections = script.split(transport.run(self.cfg, script.text(), 15 + 4 * script.n_http))

        services = []
        for m, url, reqs, kept, has_key in active:
            live = {n: script.response(sections, f"{m.id} {n}") for n in reqs if n not in kept}
            for n, r in live.items():
                if r.ok and reqs[n].every:
                    self.cache[m.id, n] = (time.time(), r)
            if all(r.status == 0 for r in live.values()):
                reading = Reading(DOWN, "no answer")
            else:
                reading = _read(m, live | kept, has_key)
            s = Service(m, url, reading, has_key=has_key)
            s.seconds = next((r.seconds for n, r in live.items() if reqs[n] == m.signature), None)
            services.append(s)
        if self.groups:
            units = probe.parse_units(sections.get("units", ""))
            self.restarts = groups.track_restarts(self.restarts, units, time.time())
            for g in self.groups:
                web = script.response(sections, f"{g.id} web") if g.url else None
                s = Service(g, g.url, g.reading(units, web, self.restarts))
                s.seconds = web.seconds if web else None
                services.append(s)
        for m in self.mods:
            if m.id not in self.found and self.cfg.service(m.id).expect:
                services.append(Service(m, None, Reading(DOWN, "not found")))
        known = [(m.name, m.processes) for m in modules.ALL if m.processes]
        return probe.parse_host(sections, known), services

    def now(self) -> float:
        return time.time() + self.clock_offset


def _sample(ts: float, h: probe.Host, dio: tuple[float, float] | None = None) -> Sample:
    temps = [g.temp_c for g in h.gpus or [] if g.temp_c is not None]
    cards = [g for g in h.gpus or [] if g.temp_c is not None]
    g = max(cards, key=lambda g: g.temp_c - (g.crit_c or 100)) if cards else None  # the one closest to its limit
    sensors = h.usage.sensors if h.usage else []
    root = next((d for d in h.disks if d.mount == "/"), None)
    dev = root.device.removeprefix("/dev/") if root else ""
    mem = h.usage.mem if h.usage else {}
    swap_total, swap_free = mem.get("SwapTotal", 0), mem.get("SwapFree", 0)
    return Sample(
        ts,
        100 * h.load[0] / h.nproc if h.load else None,
        100 * (1 - h.mem_available_kb / h.mem_total_kb) if h.mem_total_kb else None,
        h.temp_c,
        max(temps) if temps else None,
        dio,
        next((v for n, v, _ in sensors if n == "NVMe drive"), None) if dev.startswith("nvme") else None,
        100 * g.vram_used / g.vram_total if g and g.vram_used is not None and g.vram_total else None,
        100 * (swap_total - swap_free) / swap_total if swap_total else None,
    )


def _system_dio(h: probe.Host, rates: usage.Rates) -> tuple[float, float] | None:
    """Read and write bytes/s of the drive the server is hosted on, when known."""
    root = next((d for d in h.disks if d.mount == "/"), None)
    return rates.disks.get(root.device.removeprefix("/dev/")) if root else None


def record(store: history.History, now: float, h: probe.Host, services: list[Service],
           dio: tuple[float, float] | None = None) -> None:
    s = _sample(now, h)
    disks = {d.mount: [d.used_kb, d.size_kb] for d in h.disks}
    counts = {s.module.id: s.reading.total for s in services if s.reading.total is not None}
    store.add(now, (s.cpu, s.mem, s.temp, s.gpu, *(dio or (None, None)), s.dtemp, s.vram, s.swap), disks, counts)


def _read(m: Module, rs: dict[str, probe.Response], has_key: bool) -> Reading:
    try:
        return m.read(rs, has_key)
    except (TypeError, ValueError, KeyError, AttributeError) as e:
        # A service changed its API. Say so instead of taking the dashboard down.
        return Reading(modules.WARN, "unexpected answer", [modules.Row("Module error", type(e).__name__)])
