"""Draw the README pictures from made-up data: PYTHONPATH=src python3 contrib/demo.py docs"""

import sys
import time

from hostglass import probe
from hostglass.core import Service, Snapshot
from hostglass.modules import ALL, Response
from hostglass.ui import pages

NOW = time.mktime((2026, 1, 15, 20, 15, 0, 0, 0, -1))


def ok(body: str, **headers: str) -> Response:
    return Response(200, {k.replace("_", "-"): v for k, v in headers.items()}, body)


ANSWERS = {
    "immich": {
        "ping": ok('{"res":"pong"}'),
        "version": ok('{"major":3,"minor":0,"patch":0}'),
        "stats": ok('{"photos":18250,"videos":940,"usage":322122547200}'),
        "storage": ok('{"diskUsagePercentage":46,"diskSizeRaw":2000398934016}'),
    },
    "paperless": {
        "login": ok("Paperless-ngx"),
        "stats": ok('{"documents_total":1204,"documents_inbox":3}'),
        "status": ok('{"tasks":{"redis_status":"OK","celery_status":"OK"}}'),
    },
    "syncthing": {
        "health": ok('{"status":"OK"}', x_syncthing_version="v2.0.0"),
        "status": ok('{"uptime":432000}'),
        "completion": ok('{"needBytes":73400320,"needItems":12,"globalBytes":85899345920}'),
        "connections": ok('{"connections":{"a":{"connected":true},"b":{"connected":false}}}'),
        "errors": ok('{"errors":null}'),
    },
}

host = probe.Host(
    name="homeserver", uptime_s=1234567, load=(0.42, 0.38, 0.35), nproc=4,
    mem_total_kb=16 * 2**20, mem_available_kb=11 * 2**20, temp_c=47,
    disks=[probe.Disk("/", 244140625, 92773437, 38), probe.Disk("/srv/media", 1953125000, 1425781250, 73)],
)  # fmt: skip
snap = Snapshot(NOW, host, [Service(m, None, m.read(ANSWERS[m.id], True)) for m in ALL])
out = sys.argv[1]
pages.overview(1024, 768, snap, NOW).image.save(f"{out}/overview.png")
pages.detail(1024, 768, snap, snap.services[0], True, NOW).image.save(f"{out}/detail.png")
