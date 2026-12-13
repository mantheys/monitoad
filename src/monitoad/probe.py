"""Build the server-side script and parse its output.

One script per refresh: host metrics plus every HTTP request the modules asked for.
HTTP runs on the server through curl, so services bound to 127.0.0.1 (Syncthing's
default) work without opening a port.
"""

from __future__ import annotations

import json
import re
import secrets
from dataclasses import dataclass, field
from typing import Any

from . import backups

MAX_BODY = 65536

_HOST_SCRIPT = r"""
mark host; hostname
mark time; date +%s
mark uptime; cut -d. -f1 /proc/uptime
mark load; cat /proc/loadavg
mark nproc; nproc
mark mem; grep -E '^(MemTotal|MemAvailable):' /proc/meminfo
mark disks; df -PTk 2>/dev/null || df -Pk
mark temp
for h in /sys/class/hwmon/hwmon*; do
  case "$(cat "$h/name" 2>/dev/null)" in
    coretemp|k10temp|zenpower|cpu_thermal) cat "$h"/temp*_input 2>/dev/null;;
  esac
done
cat /sys/class/thermal/thermal_zone0/temp 2>/dev/null
"""

_LISTEN_SCRIPT = r"""
mark listen
ss -Hltn 2>/dev/null | awk '{print $4}' || true
netstat -ltn 2>/dev/null | awk '/^tcp/{print $4}' || true
mark curl; command -v curl || true
"""

# Network or throwaway filesystems nobody wants a bar for.
_SKIP_FS = {"tmpfs", "devtmpfs", "overlay", "squashfs", "efivarfs", "vfat", "iso9660", "ramfs"}
_URL = re.compile(r"^https?://[A-Za-z0-9._\-\[\]:]+(/[A-Za-z0-9._~/\-?=&%]*)?$")


@dataclass
class Request:
    path: str
    headers: dict[str, str] = field(default_factory=dict)
    every: int = 0  # seconds to reuse a good answer, for requests that cost the service work


@dataclass
class Response:
    status: int = 0  # 0: no answer
    headers: dict[str, str] = field(default_factory=dict)
    body: str = ""
    seconds: float | None = None  # how long the service took to answer

    @property
    def ok(self) -> bool:
        return 200 <= self.status < 300

    def json(self) -> Any:
        """The body as JSON, or None. Never raises: services do return HTML errors."""
        try:
            return json.loads(self.body)
        except ValueError:
            return None

    def obj(self) -> dict:
        """The body as a JSON object, or {} for anything else."""
        data = self.json() if self.ok else None
        return data if isinstance(data, dict) else {}


@dataclass
class Disk:
    mount: str
    size_kb: int
    used_kb: int
    pct: int
    avail_kb: int | None = None  # less than size - used: some space is reserved for root
    device: str = ""
    fs: str = ""


@dataclass
class Host:
    name: str = "server"
    time: int | None = None  # server clock, in seconds since 1970
    uptime_s: int | None = None
    load: tuple[float, float, float] | None = None
    nproc: int = 1
    mem_total_kb: int = 0
    mem_available_kb: int = 0
    temp_c: int | None = None
    disks: list[Disk] = field(default_factory=list)
    backups: list[backups.Backup] | None = None  # None: an older collector that does not read them


def _quote(value: str) -> str:
    if any(ord(c) < 32 for c in value):
        raise ValueError("control character in request")
    return '"' + value.replace("\\", "\\\\").replace('"', '\\"') + '"'


class Script:
    """Collects sections and splits the output back into them.

    The marker is random per run, so a service cannot fake another section.
    """

    def __init__(self) -> None:
        self.token = secrets.token_hex(8)
        self.n_http = 0
        self._parts = [f"LC_ALL=C; export LC_ALL\nmark() {{ printf '\\n@@{self.token} %s\\n' \"$1\"; }}\n"]

    def host(self, backup_timers: list[str]) -> None:
        self._parts.append(_HOST_SCRIPT + backups.script(backup_timers))

    def listeners(self) -> None:
        self._parts.append(_LISTEN_SCRIPT)

    def http(self, name: str, base_url: str, req: Request, max_time: int = 4) -> None:
        url = base_url.rstrip("/") + req.path
        if not _URL.match(url):
            raise ValueError(f"refusing odd URL {url!r}")
        conf = [f"url = {_quote(url)}"]
        conf += [f"header = {_quote(f'{k}: {v}')}" for k, v in req.headers.items()]
        # -q ignores ~/.curlrc; -K - keeps headers (API keys) out of argv.
        self._parts.append(
            f"mark 'http {name}'\n"
            f"curl -q -s -i --noproxy '*' --connect-timeout 2 --max-time {max_time} "
            f"-w '\\n%%{self.token} %{{time_total}}\\n' -K - "
            f"<<'{self.token}' 2>/dev/null | head -c {MAX_BODY}\n" + "\n".join(conf) + f"\n{self.token}\n"
        )
        self.n_http += 1

    def text(self) -> str:
        return "".join(self._parts) + "\nmark end\nexit 0\n"

    def split(self, output: str) -> dict[str, str]:
        out: dict[str, str] = {}
        for chunk in output.split(f"\n@@{self.token} ")[1:]:
            name, _, body = chunk.partition("\n")
            out[name] = body
        return out


    def response(self, sections: dict[str, str], name: str) -> Response:
        raw, _, seconds = sections.get(f"http {name}", "").partition(f"\n%{self.token} ")
        r = parse_response(raw)
        if r.status and re.fullmatch(r"[0-9.]+", seconds.strip()):
            r.seconds = float(seconds)
        return r


def parse_response(raw: str) -> Response:
    head, _, body = raw.replace("\r\n", "\n").partition("\n\n")
    lines = head.splitlines()
    m = re.match(r"HTTP/\S+ (\d{3})", lines[0]) if lines else None
    if not m:
        return Response()
    headers = {}
    for line in lines[1:]:
        k, _, v = line.partition(":")
        headers[k.strip().lower()] = v.strip()
    return Response(int(m.group(1)), headers, body.strip())


def parse_host(sections: dict[str, str]) -> Host:
    h = Host()
    h.name = sections.get("host", "").strip() or h.name
    if (now := sections.get("time", "").strip()).isdigit():
        h.time = int(now)
    if (up := sections.get("uptime", "").strip()).isdigit():
        h.uptime_s = int(up)
    load = sections.get("load", "").split()
    if len(load) >= 3:
        h.load = (float(load[0]), float(load[1]), float(load[2]))
    if (n := sections.get("nproc", "").strip()).isdigit():
        h.nproc = max(1, int(n))
    mem = dict(re.findall(r"(\w+):\s+(\d+)", sections.get("mem", "")))
    h.mem_total_kb = int(mem.get("MemTotal", 0))
    h.mem_available_kb = int(mem.get("MemAvailable", 0))
    temps = [int(t) for t in sections.get("temp", "").split() if t.isdigit()]
    if temps:
        h.temp_c = round(max(temps) / 1000)
    h.disks = _parse_df(sections.get("disks", ""))
    h.backups = backups.parse(sections.get("backups", ""))
    return h


def _parse_df(text: str) -> list[Disk]:
    disks, seen = [], set()
    for line in text.splitlines()[1:]:
        m = re.match(r"(\S+)\s+(?:([a-zA-Z]\S*)\s+)?(\d+)\s+(\d+)\s+(\d+)\s+(\d+)%\s+(/.*)$", line)
        if not m:
            continue
        dev, fs, size, used, avail, pct, mount = m.groups()
        if fs in _SKIP_FS or int(size) == 0 or dev in seen or mount.startswith(("/boot", "/snap/")):
            continue
        seen.add(dev)  # bind mounts repeat the same device
        disks.append(Disk(mount, int(size), int(used), int(pct), int(avail), dev, fs or ""))
    return disks


def parse_listeners(text: str) -> dict[int, str]:
    """Map each listening TCP port to one address the server itself can reach."""
    out: dict[int, str] = {}
    for item in text.split():
        addr, _, port = item.rpartition(":")
        addr = addr.split("%")[0].strip("[]")
        if not port.isdigit():
            continue
        if addr in ("0.0.0.0", "*", "::", ""):
            addr = "127.0.0.1"
        if not re.fullmatch(r"[0-9.]+|[0-9a-fA-F:]+", addr):
            continue
        host = f"[{addr}]" if ":" in addr else addr
        p = int(port)
        if p not in out or addr == "127.0.0.1":
            out[p] = host
    return out
