"""How big the folders on each drive are, three levels deep.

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
_KEEP = (40, 20, 10)  # the biggest folders at each level; the rest are added up
_TIMEOUT_S = 3 * 3600

Folder = list  # [name, KB, [Folder, ...]]; the name None stands for the smaller folders together


def scan(mounts: list[str]) -> dict:
    """{"time": start, "mounts": {mount: [Folder]}}"""
    out: dict = {"time": int(time.time()), "mounts": {}}
    for mount in mounts:
        # -x stays on this drive. The exit code is 1 if a file vanished meanwhile, which is normal.
        p = subprocess.run(["du", "-xk0", "-d", "3", "--", mount], stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                           stderr=subprocess.DEVNULL, timeout=_TIMEOUT_S, env={"PATH": os.environ.get("PATH", os.defpath), "LC_ALL": "C"})  # fmt: skip
        out["mounts"][mount] = _tree(mount, p.stdout.decode(errors="replace"))
    return out


def _tree(mount: str, text: str) -> list[Folder]:
    root: dict = {}  # name: [KB, the same again for what is inside]
    for entry in text.split("\0"):
        kb, _, path = entry.partition("\t")
        parts = [_clean(p) for p in path.removeprefix(mount).strip("/").split("/")]
        if not kb.isdigit() or parts == [""]:
            continue
        level = root
        for p in parts[:-1]:  # du prints what is inside a folder before the folder itself
            level = level.setdefault(p, [0, {}])[1]
        level.setdefault(parts[-1], [0, {}])[0] = int(kb)
    return _biggest(root, _KEEP)


def _clean(name: str) -> str:
    return "".join(c if c.isprintable() else "?" for c in name)


def _biggest(level: dict, keep: tuple[int, ...]) -> list[Folder]:
    items = sorted(level.items(), key=lambda i: -i[1][0])
    out = [[name, kb, _biggest(inside, keep[1:]) if inside else []] for name, (kb, inside) in items[: keep[0]]]
    if rest := items[keep[0] :]:
        out.append([None, sum(kb for _, (kb, _) in rest), []])
    return out


def check(data: object) -> dict:
    """Raises ValueError unless this is what `scan` returns."""
    try:
        for mount, top in data["mounts"].items():  # type: ignore[index]
            if not isinstance(mount, str):
                raise ValueError("not a folder list")
            _check(top)
        return {"time": int(data["time"]), "mounts": data["mounts"]}  # type: ignore[index]
    except (TypeError, KeyError, AttributeError, RecursionError) as e:
        raise ValueError("not a folder list") from e


def _check(items: list) -> None:
    for name, kb, *inside in items:  # a list from before the third level has nothing inside the second
        if not isinstance(kb, int) or not (name is None or isinstance(name, str)) or len(inside) > 1:
            raise ValueError("not a folder list")
        if inside:
            _check(inside[0])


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
