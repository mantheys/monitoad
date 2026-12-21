"""What uses the machine: processor, disk and network counters, sensors, and memory per service.

The server prints counters that only ever grow. `rates` turns two readings into speeds, so the
server side needs no memory of its own. Services are told apart by their control group, which
systemd and Docker both use and any account may read.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

SCRIPT = r"""
mark cpuinfo; grep -E '^(model name|Model|cpu MHz)' /proc/cpuinfo
mark stat; grep '^cpu' /proc/stat
mark meminfo; cat /proc/meminfo
mark sensors
# Some drivers, such as applesmc on older kernels, keep their files in the device folder.
for h in /sys/class/hwmon/hwmon*; do
  n=$(cat "$h/name" 2>/dev/null || cat "$h/device/name" 2>/dev/null)
  for f in "$h"/temp*_input "$h"/device/temp*_input "$h"/fan*_input "$h"/device/fan*_input; do
    [ -r "$f" ] || continue
    b=${f%_input}
    echo "${b##*/}|$n|$(cat "${b}_label" 2>/dev/null)|$(cat "$f" 2>/dev/null)|$(cat "${b}_max" 2>/dev/null)|$(cat "${b}_crit" 2>/dev/null)"
  done
done
mark diskstats; cat /proc/diskstats 2>/dev/null
mark net
for d in /sys/class/net/*/device; do
  i=${d%/device}
  [ -r "$i/statistics/rx_bytes" ] && echo "${i##*/} $(cat "$i/statistics/rx_bytes") $(cat "$i/statistics/tx_bytes")"
done
mark groups
find /sys/fs/cgroup -mindepth 2 -maxdepth 5 \( -name memory.stat -o -name cpu.stat \) 2>/dev/null |
  grep -E '\.(service|scope)/(memory|cpu)\.stat$' |
  xargs -r awk '$1=="anon" || $1=="shmem" || $1=="usage_usec" {print FILENAME, $1, $2}' 2>/dev/null
mark procs
ps -eo etimes=,cgroup:400=,comm:20=,args= 2>/dev/null | awk '$2 != "0::/"' | tr -s ' ' | cut -c1-500
"""

_SECTOR = 512
# Apple's SMC chip (applesmc) reports a hundred or more sensors under short codes. Only these are kept,
# found by name because the numbering changes between kernels, with the level that is too hot.
# Te0T runs hot on a 2013 Mac Pro (94-95 °C when idle); TM1a is its memory.
APPLE_SMC = {"Te0T": 105, "TM1a": None}
SMC_WARN = {"Te0T": 100}  # where amber starts, when not 10 degrees below the limit


def warn_at(name: str, limit: int) -> int:
    return SMC_WARN.get(name, limit - 10)
# Starters that say nothing about what a container runs.
_WRAPPERS = re.compile(r"^(tini|dumb-init|docker-init|s6-.*|sh|bash|init|start.*|.*entrypoint.*)$")


@dataclass
class Group:
    """One service or container, or several that belong together."""

    name: str
    mem_kb: int = 0
    cpu_us: int = 0  # processor time since it started
    age_s: int | None = None  # since the most recent start among its parts


@dataclass
class Usage:
    model: str = ""
    mhz: int | None = None
    cpus: list[list[int]] = field(default_factory=list)  # [busy, total] ticks; first the whole machine
    mem: dict[str, int] = field(default_factory=dict)  # parts of /proc/meminfo in KB
    sensors: list[list] = field(default_factory=list)  # [name, degrees C, limit or None], CPU first
    fans: list[list] = field(default_factory=list)  # [name, turns per minute]
    fan_max: dict[str, int] = field(default_factory=dict)  # name: highest turns per minute, when known
    disks: dict[str, list[int]] = field(default_factory=dict)  # device: [bytes read, bytes written]
    net: list[int] = field(default_factory=list)  # [bytes in, bytes out], real network cards only
    groups: list[Group] = field(default_factory=list)


@dataclass
class Rates:
    cpu: float | None = None  # percent of the whole machine
    cores: list[float] = field(default_factory=list)
    groups: dict[str, float] = field(default_factory=dict)  # percent of one core
    disks: dict[str, tuple[float, float]] = field(default_factory=dict)  # bytes per second read, written
    net: tuple[float, float] | None = None


def parse(sections: dict[str, str], known: list[tuple[str, str]]) -> Usage:
    """`known` has (name, pattern) pairs: a group with a matching command line gets that name."""
    u = Usage()
    info = sections.get("cpuinfo", "")
    if m := re.search(r"^(?:model name|Model)\s*:\s*(.+)$", info, re.M):
        u.model = re.sub(r"\((R|TM)\)|\bCPU\b|@.*", "", m[1])
        u.model = " ".join(u.model.split())
    if clocks := [float(v) for v in re.findall(r"^cpu MHz\s*:\s*([\d.]+)", info, re.M)]:
        u.mhz = round(max(clocks))
    for line in sections.get("stat", "").splitlines():
        ticks = [int(v) for v in line.split()[1:9]]
        if len(ticks) >= 5:
            u.cpus.append([sum(ticks) - ticks[3] - ticks[4], sum(ticks)])  # idle and waiting for disks
    mem = {k: int(v) for k, v in re.findall(r"^(\w+):\s+(\d+)", sections.get("meminfo", ""), re.M)}
    u.mem = {k: mem[k] for k in ("MemFree", "Cached", "Buffers", "SReclaimable", "Shmem", "SwapTotal", "SwapFree", "Dirty") if k in mem}
    _parse_sensors(u, sections.get("sensors", ""))
    for line in sections.get("diskstats", "").splitlines():
        f = line.split()
        if len(f) >= 10:
            u.disks[f[2]] = [int(f[5]) * _SECTOR, int(f[9]) * _SECTOR]
    cards = [line.split() for line in sections.get("net", "").splitlines() if line.strip()]
    if cards:
        u.net = [sum(int(c[i]) for c in cards) for i in (1, 2)]
    u.groups = _parse_groups(sections.get("groups", ""), sections.get("procs", ""), known)
    return u


def _parse_sensors(u: Usage, text: str) -> None:
    for line in text.splitlines():
        parts = line.split("|")
        if len(parts) != 6 or not re.fullmatch(r"-?\d+", parts[3]):
            continue
        kind, chip, label, value, high, crit = (p.strip() for p in parts)
        name = label or {"k10temp": "Processor", "radeon": "Graphics", "amdgpu": "Graphics"}.get(chip, chip)
        if label == "Composite" or chip == "nvme":
            name = "NVMe drive" if label in ("", "Composite") else f"NVMe {label}"
        if kind.startswith("fan"):
            u.fans.append([name if label else f"Fan {len(u.fans) + 1}", int(value)])
            if high.isdigit() and int(high) > 0:
                u.fan_max[u.fans[-1][0]] = int(high)
        elif chip == "applesmc":
            if label in APPLE_SMC and 0 < int(value) < 150000:
                u.sensors.append([label, round(int(value) / 1000), APPLE_SMC[label]])
        elif 0 < int(value) < 150000:
            limit = next((round(int(v) / 1000) for v in (high, crit) if v.isdigit() and 0 < int(v) < 150000), None)
            u.sensors.append([name.replace("Package id 0", "Processor"), round(int(value) / 1000), limit])


def _unit(path: str) -> str:
    """The outermost service or scope in a control group path."""
    m = re.match(r"(.*?\.(?:service|scope))(?:/|$)", path)
    return m[1] if m else ""


def _parse_groups(stats: str, procs: str, known: list[tuple[str, str]]) -> list[Group]:
    found: dict[str, dict[str, int]] = {}
    for line in stats.splitlines():
        path, _, rest = line.rpartition("/")
        path = path.removeprefix("/sys/fs/cgroup")
        _, _, pair = rest.partition(" ")
        key, _, value = pair.partition(" ")
        if path and _unit(path) == path and value.isdigit():  # inner groups are counted in the outer one
            found.setdefault(path, {})[key] = int(value)
    names: dict[str, str] = {}
    ages: dict[str, int] = {}
    for line in procs.splitlines():
        f = line.split(None, 3)
        if len(f) < 4 or not f[0].isdigit() or not (path := _unit(f[1].rpartition("::")[2])):
            continue
        ages[path] = max(ages.get(path, 0), int(f[0]))
        label = next((n for n, pattern in known if re.search(pattern, f[3])), None)
        if label:
            names[path] = label
        elif path.startswith("/user.slice"):  # includes monitoad's own login
            names.setdefault(path, "login sessions")
        elif path.endswith(".scope") and path not in names and not _WRAPPERS.match(f[2]):
            names[path] = f[2].rstrip(":")
    out: dict[str, Group] = {}
    for path, v in found.items():
        unit = path.rpartition("/")[2].rpartition(".")[0]
        name = names.get(path) or unit.partition("@")[0]
        g = out.setdefault(name, Group(name))
        g.mem_kb += (v.get("anon", 0) + v.get("shmem", 0)) // 1024
        g.cpu_us += v.get("usage_usec", 0)
        if path in ages:
            g.age_s = min(ages[path], g.age_s if g.age_s is not None else ages[path])
    return sorted(out.values(), key=lambda g: -g.mem_kb)


def rates(old: Usage, new: Usage) -> Rates:
    r = Rates()
    if not old.cpus or len(old.cpus) != len(new.cpus):
        return r
    total = new.cpus[0][1] - old.cpus[0][1]
    seconds = total / 100 / max(1, len(new.cpus) - 1)  # ticks are 1/100 s on every common kernel
    if seconds <= 0:
        return r  # the server restarted, or this is the same reading
    shares = [100 * max(0, n[0] - o[0]) / (n[1] - o[1]) if n[1] > o[1] else 0.0 for o, n in zip(old.cpus, new.cpus)]
    r.cpu, r.cores = shares[0], shares[1:]
    before = {g.name: g.cpu_us for g in old.groups}
    r.groups = {g.name: (g.cpu_us - before[g.name]) / 1e4 / seconds for g in new.groups if 0 <= before.get(g.name, -1) <= g.cpu_us}
    for dev, (read, written) in new.disks.items():
        if dev in old.disks and read >= old.disks[dev][0] and written >= old.disks[dev][1]:
            r.disks[dev] = ((read - old.disks[dev][0]) / seconds, (written - old.disks[dev][1]) / seconds)
    if old.net and new.net and new.net[0] >= old.net[0] and new.net[1] >= old.net[1]:
        r.net = ((new.net[0] - old.net[0]) / seconds, (new.net[1] - old.net[1]) / seconds)
    return r
