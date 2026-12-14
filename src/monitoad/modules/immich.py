from __future__ import annotations

from ..fmt import count, size
from . import UP, WARN, Module, Reading, Request, Response, Row, key_problem


class Immich(Module):
    id = "immich"
    name = "Immich"
    default_ports = (2283,)
    processes = r"^immich|immich_ml|^postgres: \S+ immich "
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
        summary, total = "", None
        if has_key:
            if s := r["stats"].obj():
                photos, videos = s.get("photos", 0), s.get("videos", 0)
                total = photos + videos
                summary = f"{count(total)} items"
                rows += [
                    Row("Photos", _with_size(photos, s.get("usagePhotos"))),
                    Row("Videos", _with_size(videos, s.get("usageVideos"))),
                    Row("Library size", size(s.get("usage", 0))),
                ]
                users = s.get("usageByUser") or []
                if len(users) > 1:
                    rows.append(Row("Users", count(len(users))))
            if s := r["storage"].obj():
                pct = s.get("diskUsagePercentage", 0)
                rows.append(
                    Row("Disk used", f"{pct:.0f}% of {size(s.get('diskSizeRaw', 0))}", WARN if pct >= 88 else "")
                )
            if bad := key_problem([r["stats"], r["storage"]]):
                rows.append(bad)
        return Reading(state, summary, rows, total)


def _with_size(n: int, used: int | None) -> str:
    return f"{count(n)} ({size(used)})" if used else count(n)
