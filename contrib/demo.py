"""Draw the README pictures from made-up data: PYTHONPATH=src python3 contrib/demo.py docs"""

import math
import sys
import time

from monitoad import probe
from monitoad.core import Sample, Service, Snapshot, Watch
from monitoad.modules import ALL, Response
from monitoad.ui import pages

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
    disks=[probe.Disk("/", 244140625, 92773437, 38, 138900000, "/dev/nvme0n1p2", "ext4"),
     probe.Disk("/srv/media", 1953125000, 1425781250, 73, 527300000, "/dev/sda1", "xfs")],
)  # fmt: skip
snap = Snapshot(NOW, host, [
    Service(m, f"http://127.0.0.1:{m.default_ports[0]}", m.read(ANSWERS[m.id], True), 0.024, True, Watch(NOW - 86400)) for m in ALL
])  # fmt: skip
out = sys.argv[1]
pages.overview(1024, 768, snap, NOW).image.save(f"{out}/overview.png")
pages.detail(1024, 768, snap, snap.services[0], NOW).image.save(f"{out}/detail.png")

samples = [
    Sample(NOW - 60 * i, 12 + 9 * math.sin(i / 25) + (45 if 120 < i < 150 else 0), 31 + i / 60, 46 + 4 * math.sin(i / 25))
    for i in range(360, -1, -1)
]
samples[200:212] = [Sample(s.ts) for s in samples[200:212]]
pages.history(1024, 768, snap, samples, NOW).image.save(f"{out}/history.png")
start = {"/": (NOW - 18000, 92773437), "/srv/media": (NOW - 18000, 1423000000)}
pages.disks(1024, 768, snap, start, NOW).image.save(f"{out}/disks.png")
