from __future__ import annotations

from ..fmt import count, duration, size
from . import UP, WARN, Module, Reading, Request, Response, Row, key_problem


class Syncthing(Module):
    id = "syncthing"
    name = "Syncthing"
    default_ports = (8384,)
    key_hint = "sync progress and connected devices"
    signature = Request("/rest/noauth/health")

    def matches(self, r: Response) -> bool:
        return r.ok and "x-syncthing-version" in r.headers

    def requests(self, key):
        reqs = {"health": self.signature}
        if key:
            # Syncthing has no read-only keys: this one can change its settings too.
            auth = {"X-API-Key": key}
            reqs["status"] = Request("/rest/system/status", auth)
            reqs["completion"] = Request("/rest/db/completion", auth)
            reqs["connections"] = Request("/rest/system/connections", auth)
            reqs["errors"] = Request("/rest/system/error", auth)
        return reqs

    def read(self, r, has_key):
        health = r["health"]
        state = UP if health.obj().get("status") == "OK" else WARN
        rows = []
        if v := health.headers.get("x-syncthing-version"):
            rows.append(Row("Version", v.lstrip("v")))
        summary = ""
        if has_key:
            if c := r["completion"].obj():
                need = c.get("needBytes", 0)
                done = need == 0 and c.get("needItems", 0) == 0
                summary = "in sync" if done else f"{size(need)} to sync"
                rows.append(Row("Sync", summary, UP if done else ""))
                rows.append(Row("Synced data", size(c.get("globalBytes", 0))))
            if c := r["connections"].obj().get("connections"):
                on = sum(1 for d in c.values() if d.get("connected"))
                rows.append(Row("Devices online", f"{on} of {len(c)}"))
            if up := r["status"].obj().get("uptime"):
                rows.append(Row("Running for", duration(up)))
            if errors := r["errors"].obj().get("errors"):
                state, summary = WARN, f"{count(len(errors))} errors"
                rows.append(Row("Errors", count(len(errors)), WARN))
            if bad := key_problem([r["status"], r["completion"]]):
                rows.append(bad)
        return Reading(state, summary, rows)
