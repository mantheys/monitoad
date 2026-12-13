from __future__ import annotations

from ..fmt import count, size
from . import UP, WARN, Module, Reading, Request, Response, Row, key_problem


class Immich(Module):
    id = "immich"
    name = "Immich"
    default_ports = (2283,)
    key_hint = "photo, video and storage counts"
    signature = Request("/api/server/ping")

    def matches(self, r: Response) -> bool:
        return r.obj().get("res") == "pong"

    def requests(self, key):
        reqs = {"ping": self.signature, "version": Request("/api/server/version")}
        if key:
            auth = {"x-api-key": key}
            # Needs an admin user's key with server.statistics and server.storage only.
            reqs["stats"] = Request("/api/server/statistics", auth, every=300)
            reqs["storage"] = Request("/api/server/storage", auth)
        return reqs

    def read(self, r, has_key):
        rows = []
        v = r["version"].obj()
        if "major" in v:
            rows.append(Row("Version", f"{v['major']}.{v.get('minor', 0)}.{v.get('patch', 0)}"))
        state = UP if self.matches(r["ping"]) else WARN
        summary = ""
        if has_key:
            if s := r["stats"].obj():
                photos, videos = s.get("photos", 0), s.get("videos", 0)
                summary = f"{count(photos + videos)} items"
                rows += [
                    Row("Photos", count(photos)),
                    Row("Videos", count(videos)),
                    Row("Library size", size(s.get("usage", 0))),
                ]
            if s := r["storage"].obj():
                pct = s.get("diskUsagePercentage", 0)
                rows.append(
                    Row("Disk used", f"{pct:.0f}% of {size(s.get('diskSizeRaw', 0))}", WARN if pct >= 88 else "")
                )
            if bad := key_problem([r["stats"], r["storage"]]):
                rows.append(bad)
        return Reading(state, summary, rows)
