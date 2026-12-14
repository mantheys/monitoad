"""Weeks of history in one small file: five-minute averages for 7 days, disk use and
service totals per day for 400.

The collector keeps it on the server and prints it for the SSH command "history". Without a
collector, the display keeps its own.
"""

from __future__ import annotations

import json
import os
import sys
from collections.abc import Iterable
from pathlib import Path

COMMAND = "history"
BUCKET_S = 300
DAY_S = 86400
_KEEP_POINTS_S = 7 * DAY_S
_KEEP_DISK_DAYS = 400
_TREND_DAYS = 30
_MIN_TREND_DAYS = 7

Point = list  # [time, cpu percent, memory percent, temperature], None where unknown
DiskDay = list  # [days since 1970, used KB, size KB]
CountDay = list  # [days since 1970, total]


class History:
    def __init__(self, path: Path) -> None:
        self.path = path
        # The five minutes being collected: start, sums, counts and the latest disk numbers.
        self.bucket: dict | None = None

    def add(self, ts: float, values: Iterable[float | None], disks: dict[str, list[int]], counts: dict[str, int]) -> None:
        start = int(ts // BUCKET_S * BUCKET_S)
        if self.bucket and self.bucket["start"] != start:
            self._store(self.bucket)
            self.bucket = None
        values = list(values)
        b = self.bucket = self.bucket or {"start": start, "sum": [0.0] * len(values), "n": [0] * len(values), "disks": {}, "counts": {}}
        for i, v in enumerate(values):
            if v is not None:
                b["sum"][i] += v
                b["n"][i] += 1
        b["disks"] = disks
        b["counts"] = {**b["counts"], **counts}  # a service that is down now still has today's number

    def read(self) -> dict:
        """{"points": [Point], "disks": {mount: [DiskDay]}, "counts": {service: [CountDay]}}"""
        try:
            return check(json.loads(self.path.read_text()))
        except FileNotFoundError:
            pass
        except ValueError:
            # Keep the damaged file for a look, and start again.
            os.replace(self.path, self.path.with_suffix(".damaged"))
        return {"points": [], "disks": {}, "counts": {}}

    def _store(self, b: dict) -> None:
        try:
            data = self.read()
            if data["points"] and data["points"][-1][0] >= b["start"]:
                return  # the clock went back, as it does at boot on machines without a battery
            points = [p for p in data["points"] if p[0] > b["start"] - _KEEP_POINTS_S]
            points.append([b["start"], *(round(s / n, 1) if n else None for s, n in zip(b["sum"], b["n"]))])
            today, disks = b["start"] // DAY_S, data["disks"]
            for mount, (used, size) in b["disks"].items():
                disks[mount] = [d for d in disks.get(mount, []) if d[0] != today] + [[today, used, size]]
            counts = data["counts"]
            for name, n in b["counts"].items():
                counts[name] = [d for d in counts.get(name, []) if d[0] != today] + [[today, n]]
            disks, counts = _recent_only(disks, today), _recent_only(counts, today)
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.path.with_suffix(f".{os.getpid()}")
            tmp.write_text(json.dumps({"points": points, "disks": disks, "counts": counts}, separators=(",", ":")))
            tmp.replace(self.path)
        except OSError as e:
            print(f"monitoad: cannot save history: {e}", file=sys.stderr)


def _recent_only(series: dict[str, list], today: int) -> dict[str, list]:
    return {k: kept for k, days in series.items() if (kept := [d for d in days if d[0] > today - _KEEP_DISK_DAYS])}


def check(data: object) -> dict:
    """Raises ValueError unless this is history as `read` describes it."""
    number = (int, float)
    try:
        points, disks, counts = data["points"], data["disks"], data["counts"]  # type: ignore[index]
        ok = all(len(p) == 4 and isinstance(p[0], number) and all(v is None or isinstance(v, number) for v in p) for p in points)
        ok = ok and all(len(d) == 3 and all(isinstance(v, int) for v in d) for days in disks.values() for d in days)
        ok = ok and all(len(d) == 2 and all(isinstance(v, int) for v in d) for days in counts.values() for d in days)
    except (TypeError, KeyError, AttributeError) as e:
        raise ValueError("not a history") from e
    if not ok:
        raise ValueError("not a history")
    return {"points": points, "disks": disks, "counts": counts}


def change(days: list[DiskDay], used: int, size: int, now: float) -> tuple[int, int] | None:
    """(KB gained, over how many days), for at most the last 30 days."""
    days = _recent(days, size, now)
    span = int(now // DAY_S) - days[0][0] if days else 0
    return (used - days[0][1], span) if span else None


def added(days: list[CountDay], total: int, now: float) -> tuple[int, int] | None:
    """(how many more, over how many days), for at most the last 30 days."""
    today = int(now // DAY_S)
    days = [d for d in days if today - _TREND_DAYS <= d[0] < today]
    return (total - days[0][1], today - days[0][0]) if days else None


def days_left(days: list[DiskDay], avail: int, size: int, now: float) -> float | None:
    """Days until the disk is full if it keeps growing like this, or None if that says nothing."""
    days = _recent(days, size, now)
    if not days or days[-1][0] - days[0][0] < _MIN_TREND_DAYS:
        return None
    n = len(days)
    mean_x, mean_y = sum(d[0] for d in days) / n, sum(d[1] for d in days) / n
    slope = sum((d[0] - mean_x) * (d[1] - mean_y) for d in days) / sum((d[0] - mean_x) ** 2 for d in days)
    return avail / slope if slope > 0 else None


def _recent(days: list[DiskDay], size: int, now: float) -> list[DiskDay]:
    first = now // DAY_S - _TREND_DAYS
    return [d for d in days if d[0] >= first and d[2] == size]  # a resized disk starts again
