"""How big the folders on each drive are, two levels deep.

Only root can measure everything, so this is a separate job: a systemd timer runs
`monitoad-collect folders` as root once a day and leaves the result in a file that the
collector's own account can read. It only reads folders, and the dashboard works without it.
"""

from __future__ import annotations

import json
import os
import subprocess
import time
from pathlib import Path

from . import probe

FILE = Path("/var/lib/monitoad/folders.json")
COMMAND = "folders"  # as a program argument, so an SSH login cannot start it
_KEEP = 40  # the biggest folders at each level; the rest are added up
_TIMEOUT_S = 3 * 3600

Folder = list  # [name, KB, [[name, KB], ...]]; the name None stands for the smaller folders together


def scan(mounts: list[str]) -> dict:
    """{"time": start, "mounts": {mount: [Folder]}}"""
    out: dict = {"time": int(time.time()), "mounts": {}}
    for mount in mounts:
        # -x stays on this drive. The exit code is 1 if a file vanished meanwhile, which is normal.
        p = subprocess.run(["du", "-xk0", "-d", "2", "--", mount], stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                           stderr=subprocess.DEVNULL, timeout=_TIMEOUT_S, env={"PATH": os.environ.get("PATH", os.defpath), "LC_ALL": "C"})  # fmt: skip
        out["mounts"][mount] = _tree(mount, p.stdout.decode(errors="replace"))
    return out


def _tree(mount: str, text: str) -> list[Folder]:
    top: dict[str, int] = {}
    below: dict[str, list[list]] = {}
    for entry in text.split("\0"):
        kb, _, path = entry.partition("\t")
        parts = path.removeprefix(mount).strip("/").split("/")
        if not kb.isdigit() or parts == [""]:
            continue
        name = _clean(parts[-1])
        if len(parts) == 1:
            top[name] = int(kb)
        else:
            below.setdefault(_clean(parts[0]), []).append([name, int(kb)])
    return _biggest([[name, kb, _biggest(below.get(name, []))] for name, kb in top.items()])


def _clean(name: str) -> str:
    return "".join(c if c.isprintable() else "?" for c in name)


def _biggest(items: list[list]) -> list[list]:
    items = sorted(items, key=lambda i: -i[1])
    rest = items[_KEEP:]
    if not rest:
        return items
    return [*items[:_KEEP], [None, sum(i[1] for i in rest), *([[]] if len(rest[0]) == 3 else [])]]


def check(data: object) -> dict:
    """Raises ValueError unless this is what `scan` returns."""
    try:
        for mount, top in data["mounts"].items():  # type: ignore[index]
            for name, kb, below in top:
                for n, k in [(name, kb), *below]:
                    if not isinstance(mount, str) or not isinstance(k, int) or not (n is None or isinstance(n, str)):
                        raise ValueError("not a folder list")
        return {"time": int(data["time"]), "mounts": data["mounts"]}  # type: ignore[index]
    except (TypeError, KeyError, AttributeError) as e:
        raise ValueError("not a folder list") from e


def read(path: Path = FILE) -> dict | None:
    try:
        return check(json.loads(path.read_text()))
    except (OSError, ValueError):
        return None


def main(path: Path = FILE) -> int:
    df = subprocess.run(["df", "-PTk"], stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=60).stdout
    # Network drives are left out: reading all of one takes long and wakes another machine.
    mounts = [d.mount for d in probe.parse_df(df) if d.device.startswith("/dev/")]
    data = scan(mounts)
    tmp = path.with_suffix(".new")
    tmp.write_text(json.dumps(data, separators=(",", ":")))
    tmp.chmod(0o640)
    tmp.replace(path)
    for mount, top in data["mounts"].items():
        print(f"{mount}: {len(top)} folders")
    return 0
