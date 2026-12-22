"""The optional server side: read everything once and print it as JSON.

It runs as the forced command of an SSH login, so a display with that login gets the
numbers on the dashboard and nothing else. The API keys stay on the server.
The only input it looks at is the SSH command: "app" prints this program file itself, for
displays with self_update, and "history" prints the stored history and folder sizes. Anything
else is ignored. Root can also run it with the argument "folders", see folders.py.
"""

from __future__ import annotations

import base64
import json
import os
import sys
import time
from dataclasses import asdict, fields
from pathlib import Path

from . import backups, folders, history, modules, probe, update, usage
from .config import ConfigError, load
from .core import Monitor, Service, record
from .modules import DOWN, UP, WARN, Reading, Row
from .transport import TransportError

CONFIG = "/etc/monitoad/collector.toml"
RESCAN_S = 900
FORMAT = 1


def dumps(host: probe.Host, services: list[Service]) -> str:
    return json.dumps({
        "format": FORMAT,
        "host": asdict(host),
        "services": [
            {
                "id": s.module.id,
                "name": s.module.name,
                "url": s.url,
                "state": s.reading.state,
                "summary": s.reading.summary,
                "rows": [[r.label, r.value, r.state] for r in s.reading.rows],
                "seconds": s.seconds,
                "total": s.reading.total,
                "has_key": s.has_key,
            }
            for s in services
        ],
    })  # fmt: skip


def loads(text: str) -> tuple[probe.Host, list[Service]]:
    """The reverse of dumps. Raises TransportError on anything unexpected."""
    try:
        data = json.loads(text)
        if data["format"] != FORMAT:
            raise TransportError("the collector on the server has a different version")
        raw = _known(probe.Host, data["host"])
        raw["disks"] = [probe.Disk(**_known(probe.Disk, d)) for d in raw["disks"]]
        if raw.get("drives") is not None:
            raw["drives"] = [probe.Drive(**_known(probe.Drive, d)) for d in raw["drives"]]
        if raw.get("gpus") is not None:
            raw["gpus"] = [probe.Gpu(**_known(probe.Gpu, g)) for g in raw["gpus"]]
        if raw.get("backups") is not None:
            raw["backups"] = [backups.Backup(**_known(backups.Backup, b)) for b in raw["backups"]]
        if raw.get("usage") is not None:
            raw["usage"] = usage.Usage(**_known(usage.Usage, raw["usage"]))
            raw["usage"].groups = [usage.Group(**_known(usage.Group, g)) for g in raw["usage"].groups]
        return probe.Host(**raw), [_service(s) for s in data["services"]]
    except (ValueError, TypeError, KeyError, AttributeError) as e:
        raise TransportError("the server did not answer like monitoad-collect") from e


def _known(cls: type, values: dict) -> dict:
    """Drop fields from a newer collector that this version does not have."""
    names = {f.name for f in fields(cls)}
    return {k: v for k, v in values.items() if k in names}


def _service(s: dict) -> Service:
    module = next((m for m in modules.ALL if m.id == s["id"]), None)
    if module is None:  # the collector may know services this display does not
        module = modules.Module()
        module.id, module.name = str(s["id"]), str(s["name"])
    state = s["state"] if s["state"] in (UP, WARN, DOWN) else WARN
    rows = [Row(str(label), str(value), str(color)) for label, value, color in s["rows"]]
    seconds = None if s["seconds"] is None else float(s["seconds"])
    total = s.get("total") if isinstance(s.get("total"), int) else None
    url = None if s["url"] is None else str(s["url"])
    return Service(module, url, Reading(state, str(s["summary"]), rows, total), seconds, bool(s["has_key"]))


def _dio(old: dict, host: probe.Host) -> tuple[float, float] | None:
    """Read and write bytes/s of the system disk since the previous run, when both counted it."""
    prev = old.get("dio")
    now = host.time or time.time()
    if not isinstance(prev, dict) or not host.usage or now <= prev.get("ts", 0):
        return None
    root = next((d for d in host.disks if d.mount == "/"), None)
    dev = root.device.removeprefix("/dev/") if root else ""
    before = (prev.get("disks") or {}).get(dev)
    after = host.usage.disks.get(dev)
    if not before or not after or after[0] < before[0] or after[1] < before[1]:
        return None  # no earlier count, or the counters restarted
    seconds = now - prev["ts"]
    return (after[0] - before[0]) / seconds, (after[1] - before[1]) / seconds


def collect(config_path: str) -> str:
    """Each call is a new process, so what Monitor learns is kept in a file."""
    cfg = load(config_path)
    cfg.host, cfg.collector = "local", False
    mon = Monitor(cfg)
    path = Path(cfg.state_file).expanduser().with_suffix(".collector")
    scan_ts = 0.0
    old: dict = {}
    try:
        old = json.loads(path.read_text())
        scan_ts = float(old["scan_ts"])
        mon.scanned = True
        mon.found = {**old["found"], **mon.found}
        mon.cache = {(m, n): (ts, probe.Response(**r)) for m, n, ts, r in old["cache"]}
        mon.restarts = old.get("restarts", {})
    except (OSError, ValueError, TypeError, KeyError):
        pass
    if not 0 <= time.time() - scan_ts < RESCAN_S:
        mon.detect()
        scan_ts = time.time()
    host, services = mon.fetch()
    memory = old.get("backups")
    memory = backups.remember(host.backups or [], memory if isinstance(memory, dict) else {})
    out = dumps(host, services)
    bucket = old.get("bucket")
    mon.store.bucket = bucket if isinstance(bucket, dict) else None
    record(mon.store, host.time or time.time(), host, services, _dio(old, host))
    state = {
        "scan_ts": scan_ts,
        "found": mon.found,
        "bucket": mon.store.bucket,
        "cache": [[m, n, ts, asdict(r)] for (m, n), (ts, r) in mon.cache.items()],
        "restarts": mon.restarts,
        "backups": memory,
        "dio": {"ts": host.time or time.time(), "disks": host.usage.disks if host.usage else {}},
    }
    tmp = path.with_suffix(f".{os.getpid()}")
    try:
        tmp.write_text(json.dumps(state))
        tmp.replace(path)
    except OSError as e:
        print(f"monitoad-collect: cannot save state: {e}", file=sys.stderr)
    return out


def main() -> int:
    if sys.argv[1:] == [folders.COMMAND]:
        return folders.main()
    command = os.environ.get("SSH_ORIGINAL_COMMAND")
    if command == update.COMMAND and (path := update.own_file()):
        print(base64.b64encode(path.read_bytes()).decode())
        return 0
    try:
        if command == history.COMMAND:
            stored = Monitor(load(CONFIG)).store.read()
            print(json.dumps({**stored, "folders": folders.read()}, separators=(",", ":")))
            return 0
        print(collect(CONFIG))
        return 0
    except (ConfigError, TransportError) as e:
        print(f"monitoad-collect: {e}", file=sys.stderr)
        return 1


def cli() -> None:
    sys.exit(main())  # zipapp ignores a returned exit code


if __name__ == "__main__":
    cli()
