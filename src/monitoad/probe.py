"""Build the server-side script and parse its output.

One script per refresh: host metrics plus every HTTP request the modules asked for.
HTTP runs on the server through curl, so services bound to 127.0.0.1 (Syncthing's
default) work without opening a port.
"""

from __future__ import annotations

import json
import re
import secrets
import shlex
from dataclasses import dataclass, field
from typing import Any

from . import backups, usage

MAX_BODY = 65536

_HOST_SCRIPT = r"""
mark host; hostname
mark time; date +%s
mark uptime; cut -d. -f1 /proc/uptime
mark load; cat /proc/loadavg
mark nproc; nproc
mark mem; grep -E '^(MemTotal|MemAvailable):' /proc/meminfo
mark disks; df -PTk 2>/dev/null || df -Pk
mark drives; lsblk -J -b -o NAME,SIZE,TYPE,FSTYPE,LABEL,MOUNTPOINT,MODEL,TRAN 2>/dev/null
mark temp
for h in /sys/class/hwmon/hwmon*; do
  case "$(cat "$h/name" 2>/dev/null)" in
    coretemp|k10temp|zenpower|cpu_thermal) cat "$h"/temp*_input 2>/dev/null;;
  esac
done
cat /sys/class/thermal/thermal_zone0/temp 2>/dev/null
mark gpu
for h in /sys/class/drm/card[0-9]*/device/hwmon/hwmon*; do
  n=$(cat "$h/name" 2>/dev/null)
  case "$n" in
    radeon|amdgpu|nvidia|nouveau|i915|xe)
      card=${h#/sys/class/drm/}; card=${card%%/*}
      dev=${h%/hwmon/*}
      echo "$card|$n|$(cat "$h/temp1_input" 2>/dev/null)|$(cat "$h/temp1_crit" 2>/dev/null)|$(cat "$h/freq1_input" 2>/dev/null)|$(cat "$h/pwm1" 2>/dev/null)|$(cat "$h/pwm1_max" 2>/dev/null)|$(cat "$dev/mem_info_vram_used" 2>/dev/null)|$(cat "$dev/mem_info_vram_total" 2>/dev/null)";;
  esac
done
"""

_SYSTEM_SCRIPT = r"""
mark system
(. /etc/os-release && echo "os=$PRETTY_NAME") 2>/dev/null
echo "kernel=$(uname -r)"
[ -e /run/reboot-required ] && echo reboot=file
ls -1v /boot/vmlinuz-* 2>/dev/null | sed 's/.*vmlinuz-/image=/' | grep -v rescue
if command -v systemctl >/dev/null; then
  echo systemd=yes
  systemctl list-units --failed --no-legend --plain </dev/null 2>/dev/null | awk '{print $1}' | while read -r u; do
    echo "unit=$u"
    systemctl show -p Description,ExecMainStatus -- "$u" </dev/null
  done
fi
"""

_LISTEN_SCRIPT = r"""
mark listen
ss -Hltn 2>/dev/null | awk '{print $4}' || true
netstat -ltn 2>/dev/null | awk '/^tcp/{print $4}' || true
mark curl; command -v curl || true
"""

# Network or throwaway filesystems nobody wants a bar for.
_SKIP_FS = {"tmpfs", "devtmpfs", "overlay", "squashfs", "efivarfs", "vfat", "iso9660", "ramfs"}
_UNIT = re.compile(r"[A-Za-z0-9@_:.-]{1,100}")
_URL = re.compile(r"^https?://[A-Za-z0-9._\-\[\]:]+(/[A-Za-z0-9._~/\-?=&%]*)?$")


@dataclass
class Request:
    path: str
    headers: dict[str, str] = field(default_factory=dict)
    every: int = 0  # seconds to reuse a good answer, for requests that cost the service work
    insecure: bool = False  # accept any certificate; only for the server's own loopback address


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
class Drive:
    """A physical drive, mounted or not."""

    name: str  # sda
    size: int  # bytes
    model: str = ""
    bus: str = ""  # usb, nvme, sata
    parts: list[list] = field(default_factory=list)  # [name, bytes, file system, label, mount point]

    @property
    def idle(self) -> bool:
        """Nothing on it is mounted, nor part of a pool, RAID or encrypted volume that could be in use."""
        return not any(p[4] or p[2].endswith(("_member", "_LUKS", "swap")) for p in self.parts)

    @property
    def label(self) -> str:
        named = [p for p in self.parts if p[3]]
        return max(named, key=lambda p: p[1])[3] if named else ""


@dataclass
class Gpu:
    """One graphics card, as its hwmon chip reports it. All but the name can be missing."""

    name: str  # GPU 1, GPU 2, ... in card order
    chip: str = ""  # the driver that reports it: radeon, amdgpu, nvidia, ...
    temp_c: int | None = None
    crit_c: int | None = None  # the temperature it shuts down at
    mhz: int | None = None  # clock now
    fan_pct: int | None = None  # fan duty cycle
    vram_used: int | None = None  # bytes; amdgpu exposes these, radeon does not
    vram_total: int | None = None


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
    gpus: list[Gpu] | None = None  # None: an older collector that does not read them
    disks: list[Disk] = field(default_factory=list)
    drives: list[Drive] | None = None  # None: an older collector, or no lsblk
    os: str = ""
    kernel: str = ""
    reboot: bool = False  # an update waits for a restart
    failed: list[list[str]] | None = None  # [unit, description]; None: no systemd, or an older collector
    usage: usage.Usage | None = None  # None: an older collector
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
        self._parts.append(_HOST_SCRIPT + _SYSTEM_SCRIPT + usage.SCRIPT + backups.script(backup_timers))

    def units(self, units: list[str]) -> None:
        """State and restarts of systemd units; any user may read them."""
        names = " ".join(shlex.quote(u) for u in units if _UNIT.fullmatch(u))
        self._parts.append(
            "mark units\nsystemctl show -p Id,LoadState,ActiveState,SubState,NRestarts -- "
            f"{names} </dev/null 2>/dev/null\n"
        )

    def listeners(self) -> None:
        self._parts.append(_LISTEN_SCRIPT)

    def http(self, name: str, base_url: str, req: Request, max_time: int = 4) -> None:
        url = base_url.rstrip("/") + req.path
        if not _URL.match(url):
            raise ValueError(f"refusing odd URL {url!r}")
        conf = [f"url = {_quote(url)}"]
        conf += [f"header = {_quote(f'{k}: {v}')}" for k, v in req.headers.items()]
        if req.insecure:
            conf.append("insecure")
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


def parse_host(sections: dict[str, str], known: list[tuple[str, str]]) -> Host:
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
    h.gpus = parse_gpu(sections.get("gpu", ""))
    h.disks = parse_df(sections.get("disks", ""))
    h.drives = _parse_lsblk(sections.get("drives", ""))
    h.backups = backups.parse(sections.get("backups", ""))
    _parse_system(h, sections.get("system", ""))
    h.usage = usage.parse(sections, known)
    return h


def _parse_system(h: Host, text: str) -> None:
    head, *units = re.split(r"^unit=", text, flags=re.M)
    pairs = re.findall(r"^(\w+)=(.*)$", head, re.M)
    facts, images = dict(pairs), [v for k, v in pairs if k == "image"]
    h.os, h.kernel = facts.get("os", ""), facts.get("kernel", "")
    h.reboot = "reboot" in facts or (h.kernel in images and images[-1] != h.kernel)
    if "systemd" not in facts:
        return
    h.failed = []
    known = {b.name for b in h.backups or []}  # these have their own page
    for block in units:
        name, _, rest = block.partition("\n")
        about = dict(re.findall(r"^(\w+)=(.*)$", rest, re.M))
        # 143 is SIGTERM: somebody stopped it, and the program did not answer with success.
        if about.get("ExecMainStatus") != "143" and name.removesuffix(".service") not in known:
            h.failed.append([name.removesuffix(".service"), about.get("Description", "")])


def parse_gpu(text: str) -> list[Gpu]:
    """One entry per graphics card, in card order; empty when the server has none."""
    out: dict[str, Gpu] = {}
    for line in text.splitlines():
        parts = [p.strip() for p in line.split("|")]
        if len(parts) not in (7, 9) or parts[0] in out:  # 9 fields once VRAM is read too
            continue
        card, chip, temp, crit, freq, pwm, pwm_max = parts[:7]
        g = Gpu(f"GPU {len(out) + 1}", chip)
        if re.fullmatch(r"-?\d+", temp):
            g.temp_c = round(int(temp) / 1000)
        if re.fullmatch(r"-?\d+", crit):
            g.crit_c = round(int(crit) / 1000)
        if freq.isdigit():
            g.mhz = round(int(freq) / 1_000_000)
        if pwm.isdigit() and pwm_max.isdigit() and int(pwm_max) > 0:
            g.fan_pct = round(100 * int(pwm) / int(pwm_max))
        if len(parts) == 9:
            if parts[7].isdigit():
                g.vram_used = int(parts[7])
            if parts[8].isdigit():
                g.vram_total = int(parts[8])
        out[card] = g
    return list(out.values())


def parse_units(text: str) -> dict[str, dict[str, str]]:
    """{unit: {property: value}} from systemctl show, which puts a blank line between units."""
    out = {}
    for block in text.strip().split("\n\n"):
        props = dict(line.partition("=")[::2] for line in block.splitlines() if "=" in line)
        if props.get("Id"):
            out[props["Id"]] = props
    return out


def parse_df(text: str) -> list[Disk]:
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


def _parse_lsblk(text: str) -> list[Drive] | None:
    try:
        devices = json.loads(text)["blockdevices"]
    except (ValueError, KeyError, TypeError):
        return None
    out = []
    for d in devices:
        if d.get("type") != "disk" or not int(d.get("size") or 0) or re.match(r"zram|ram|loop|nbd|fd", d["name"]):
            continue
        v = Drive(d["name"], int(d["size"]), (d.get("model") or "").strip(), d.get("tran") or "")
        todo = list(d.get("children") or []) or [d]  # a file system can fill the drive without partitions
        while todo:
            p = todo.pop(0)
            v.parts.append([p["name"], int(p.get("size") or 0), p.get("fstype") or "", p.get("label") or "", p.get("mountpoint") or ""])
            todo += p.get("children") or []
        out.append(v)
    return out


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
