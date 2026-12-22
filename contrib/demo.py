"""Draw the README pictures from made-up data: PYTHONPATH=src python3 contrib/demo.py docs"""

import math
import sys
import time

from monitoad import backups, probe, usage
from monitoad.core import Sample, Service, Snapshot, Watch
from monitoad.modules import ALL, Response
from monitoad.ui import drives, metrics, pages

NOW = time.mktime((2026, 1, 15, 20, 15, 0, 0, 0, -1))


def ok(body: str, **headers: str) -> Response:
    return Response(200, {k.replace("_", "-"): v for k, v in headers.items()}, body)


ANSWERS = {
    "immich": {
        "ping": ok('{"res":"pong"}'),
        "version": ok('{"major":3,"minor":0,"patch":0}'),
        "stats": ok('{"photos":18250,"videos":940,"usage":322122547200,"usagePhotos":118111600640,"usageVideos":204010946560}'),
        "storage": ok('{"diskUsagePercentage":46,"diskSizeRaw":2000398934016}'),
    },
    "paperless": {
        "login": ok("Paperless-ngx"),
        "stats": ok('{"documents_total":1204,"documents_inbox":3,"tag_count":24,"correspondent_count":61}'),
        "status": ok('{"tasks":{"redis_status":"OK","celery_status":"OK"}}'),
    },
    "syncthing": {
        "health": ok('{"status":"OK"}', x_syncthing_version="v2.0.0"),
        "status": ok('{"uptime":432000}'),
        "completion": ok('{"needBytes":73400320,"needItems":12,"globalBytes":85899345920}'),
        "connections": ok('{"connections":{"a":{"connected":true},"b":{"connected":false}}}'),
        "folders": ok('{"a":{},"b":{},"c":{}}'),
        "devices": ok('[{"deviceID":"a","name":"laptop"},{"deviceID":"b","name":"phone"}]'),
        "seen": ok('{"b":{"lastSeen":"2026-01-14T21:03:00Z"}}'),
        "errors": ok('{"errors":null}'),
    },
}

H = 3600
DAY = 24 * H
JOBS = [
    backups.Backup("photos-backup", "Nightly copy of the photo library", result="success",
                   start=int(NOW - 17 * H), end=int(NOW - 16 * H), next=int(NOW + 7 * H), period=DAY),
    backups.Backup("documents-backup", "Documents to the second disk", result="success",
                   start=int(NOW - 16 * H), end=int(NOW - 16 * H + 240), next=int(NOW + 8 * H), period=DAY),
]  # fmt: skip
FAILED = backups.Backup("offsite-backup", "Weekly copy to another house", result="exit-code", code=1,
                        start=int(NOW - 14 * H), end=int(NOW - 14 * H + 60), next=int(NOW + 6 * DAY), period=7 * DAY)  # fmt: skip

MB = 1024
USE = usage.Usage(
    "Intel Core i5-8250U", 3400, [],
    {"Cached": 8 * 2**20, "Buffers": 200 * MB, "SReclaimable": 400 * MB, "Shmem": 100 * MB, "SwapTotal": 4 * 2**20, "SwapFree": 4 * 2**20 - 90 * MB},
    [["Processor", 47, 100], ["Core 0", 45, 100], ["Core 1", 47, 100], ["Core 2", 44, 100], ["Core 3", 46, 100], ["NVMe drive", 39, 80]],
    [["Fan 1", 1150]], {}, [],
    [usage.Group("Immich", 2150 * MB, 0, 432000), usage.Group("Paperless-ngx", 690 * MB, 0, 90000), usage.Group("postgres", 310 * MB),
     usage.Group("Syncthing", 120 * MB, 0, 432000), usage.Group("docker", 80 * MB), usage.Group("login sessions", 22 * MB)],
)  # fmt: skip
RATES = usage.Rates(
    21.4, [38, 12, 24, 9, 31, 8, 18, 27], {"Immich": 96.0, "Paperless-ngx": 31.5, "Syncthing": 12.2, "postgres": 6.1, "docker": 1.9, "login sessions": 0.8},
    {"nvme0n1p2": (410e3, 2.3e6), "sda1": (38e6, 0)}, (1.2e6, 310e3),
)  # fmt: skip

host = probe.Host(
    name="homeserver", uptime_s=1234567, load=(0.42, 0.38, 0.35), nproc=8, os="Debian GNU/Linux 13 (trixie)", kernel="6.12.0-amd64", failed=[], usage=USE,
    mem_total_kb=16 * 2**20, mem_available_kb=11 * 2**20, temp_c=47,
    gpus=[],  # most home servers have no graphics card that reports its heat; the overview then shows the network
    disks=[probe.Disk("/", 244140625, 92773437, 38, 138900000, "/dev/nvme0n1p2", "ext4"),
     probe.Disk("/srv/media", 1953125000, 1425781250, 73, 527300000, "/dev/sda1", "xfs")],
    drives=[probe.Drive("nvme0n1", 250059350016, "Example NVMe 250GB", "nvme", [["nvme0n1p2", 250000000000, "ext4", "", "/"]]),
            probe.Drive("sda", 2000398934016, "Example SSD 2TB", "usb", [["sda1", 2000397868544, "xfs", "media", "/srv/media"]]),
            probe.Drive("sdb", 750156374016, "Example HDD 750GB", "usb", [["sdb1", 750154416128, "exfat", "SPARE", ""]])],
    backups=JOBS,
)  # fmt: skip
snap = Snapshot(NOW, host, [
    Service(m, f"http://127.0.0.1:{m.default_ports[0]}", m.read(ANSWERS[m.id], True), 0.024, True, Watch(NOW - 86400)) for m in ALL
])  # fmt: skip
out = sys.argv[1]
pages.overview(1024, 768, snap, NOW, RATES).image.save(f"{out}/overview.png")
today = int(NOW // DAY)
answers = [(NOW - 20 * i, 0.022 + 0.008 * math.sin(i / 40) + (0.06 if i % 300 == 7 else 0)) for i in range(1000, -1, -1)]
pages.detail(1024, 768, snap, snap.services[0], NOW, answers, [[today - 30, 18410]], 96.0).image.save(f"{out}/detail.png")

samples = [
    Sample(NOW - 60 * i, 12 + 9 * math.sin(i / 25) + (45 if 120 < i < 150 else 0), 31 + i / 60, 46 + 4 * math.sin(i / 25),
           52 + 6 * math.sin(i / 25),
           (410e3 + 300e3 * math.sin(i / 17), 2.3e6 + 900e3 * math.sin(i / 23 + 1)) if not 200 <= i < 212 else None,
           dtemp=38 + 3 * math.sin(i / 25), vram=30 + 10 * math.sin(i / 30), swap=2.2 + 0.5 * math.sin(i / 50))
    for i in range(360, -1, -1)
]
samples[200:212] = [Sample(s.ts) for s in samples[200:212]]
pages.history(1024, 768, snap, samples, NOW).image.save(f"{out}/history.png")
start = {"/": (NOW - 18000, 92773437), "/srv/media": (NOW - 18000, 1423000000)}
stored = {"/srv/media": [[today - 30 + i, 1425781250 - (30 - i) * 4200000, 1953125000] for i in range(30)]}
drives.disks(1024, 768, snap, start, NOW, stored, RATES.disks).image.save(f"{out}/disks.png")
drives.system_disk(1024, 768, snap, samples, NOW, RATES.disks).image.save(f"{out}/system-disk.png")
G = 2**20
tree = [["photos", 890 * G, [["2025", 310 * G, [["summer", 121 * G, []], ["wedding", 84 * G, []], ["hiking", 52 * G, []], ["phone", 47 * G, []]]], ["2024", 262 * G, []], ["2023", 170 * G, []], ["2022", 96 * G, []], ["albums", 41 * G, []]]],
        ["videos", 356 * G, [["family", 220 * G, []], ["trips", 136 * G, []]]], ["music", 74 * G, []], ["documents", 31 * G, []], ["books", 8 * G, []]]  # fmt: skip
drives.drive(1024, 768, snap, "disk:/srv/media", {"time": NOW - 13 * H, "mounts": {"/srv/media": tree}}, start, NOW, stored,
             RATES.disks).image.save(f"{out}/drive.png")  # fmt: skip
metrics.cpu(1024, 768, snap, samples, RATES, NOW).image.save(f"{out}/cpu.png")
metrics.memory(1024, 768, snap, samples, NOW).image.save(f"{out}/memory.png")
metrics.temperature(1024, 768, snap, samples, NOW).image.save(f"{out}/temperature.png")
host.gpus = [probe.Gpu("GPU 1", "amdgpu", 52, 110, 1150, 31, 3 * 2**30, 8 * 2**30),
             probe.Gpu("GPU 2", "amdgpu", 47, 110, 800, 28, 1 * 2**30, 8 * 2**30)]
metrics.gpu(1024, 768, snap, samples, NOW).image.save(f"{out}/gpu.png")
pages.overview(1024, 768, snap, NOW, RATES).image.save(f"{out}/overview-gpu.png")
host.gpus = []
pages.system(1024, 768, snap, NOW, RATES.net).image.save(f"{out}/system.png")
host.backups = [*JOBS, FAILED]
pages.overview(1024, 768, snap, NOW, RATES).image.save(f"{out}/problem.png")
pages.backups(1024, 768, snap, NOW).image.save(f"{out}/backups.png")
