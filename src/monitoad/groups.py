"""Services that monitoad has no module for, made of systemd units the owner names.

A group is shown in the Services box like any other service. It is up when every unit
runs and, if it has an address, that address answers. Configure it with a table such as

    [groups.game-server]
    name = "Game server"
    units = ["xvfb", "sunshine"]
    optional = ["es-de"]               # optional; may be off or failed, only a restart loop counts
    url = "https://127.0.0.1:47990/"   # optional; any answer counts, even an error page
"""

from __future__ import annotations

import re

from .config import GroupConfig
from .modules import DOWN, UP, WARN, Module, Reading, Row
from .probe import Request, Response

LOOP_S = 600  # restarts this close together are a loop
LOOP_N = 3
_LOOPBACK = re.compile(r"^https?://(127\.\d+\.\d+\.\d+|localhost|\[::1\])(:\d+)?(/|$)")


class Group(Module):
    def __init__(self, key: str, cfg: GroupConfig) -> None:
        self.id, self.name = f"group-{key}", cfg.name or key
        self.units = [u if "." in u else f"{u}.service" for u in cfg.units]
        self.optional = [u if "." in u else f"{u}.service" for u in cfg.optional if u not in cfg.units]
        self.url = cfg.url or None
        # A self-signed certificate is normal on the server's own loopback address.
        self.signature = Request("/", insecure=bool(self.url and _LOOPBACK.match(self.url)))

    def reading(self, units: dict[str, dict[str, str]], web: Response | None, restarts: dict[str, list]) -> Reading:
        """`units` as probe.parse_units gives it, `restarts` as track_restarts keeps it."""
        rows, problems, running = [], [], 0
        for unit in self.units:
            u = units.get(unit, {})
            name = unit.removesuffix(".service")
            looping = _loop(restarts.get(unit, []))
            if u.get("LoadState") == "not-found":
                state, text = DOWN, "not installed"
            elif u.get("ActiveState") == "active" and not looping:
                state, text = UP, "running"
                running += 1
            elif looping or u.get("SubState") == "auto-restart" or u.get("ActiveState") == "activating":
                state, text = WARN, "restarting"
            elif u:
                state, text = DOWN, "stopped" if u.get("ActiveState") == "inactive" else u.get("ActiveState", "?")
            else:
                state, text = WARN, "unknown"
            rows.append(Row(name, text, state))
            if state != UP:
                problems.append(f"{name} {text}")
        for unit in self.optional:
            u = units.get(unit, {})
            name = unit.removesuffix(".service")
            if _loop(restarts.get(unit, [])) or u.get("SubState") == "auto-restart":
                rows.append(Row(name, "restarting", WARN))
                problems.append(f"{name} restarting")
            elif u.get("ActiveState") == "active":
                rows.append(Row(name, "running", UP))
            else:  # stopped, failed when it was stopped, or not installed: all normal here
                rows.append(Row(name, "off"))
        n = sum(restarts[u][-1][1] for u in self.units + self.optional if restarts.get(u))
        if n:
            rows.append(Row("Restarts since boot", str(n)))
        if web is not None:
            answered = web.status != 0
            rows.append(Row("Web port", "answers" if answered else "no answer", UP if answered else DOWN))
            if not answered:
                problems.append("web port silent")
        if running == 0 and self.units:
            return Reading(DOWN, "stopped", rows)
        if problems:
            return Reading(WARN, problems[0] if len(problems) == 1 else f"{len(problems)} problems", rows)
        return Reading(UP, "running", rows)


def track_restarts(old: dict[str, list], units: dict[str, dict[str, str]], now: float) -> dict[str, list]:
    """{unit: [[time, restarts since boot], ...]} for the last LOOP_S seconds."""
    out = {}
    for unit, u in units.items():
        if not u.get("NRestarts", "").isdigit():
            continue
        n = int(u["NRestarts"])
        kept = [p for p in old.get(unit, []) if now - LOOP_S <= p[0] < now and p[1] <= n]
        out[unit] = [*kept, [now, n]]
    return out


def _loop(points: list) -> bool:
    return len(points) > 1 and points[-1][1] - points[0][1] >= LOOP_N
