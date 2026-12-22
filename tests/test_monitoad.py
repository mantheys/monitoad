"""Run with: PYTHONPATH=src python3 -m unittest discover tests"""

import base64
import contextlib
import io
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import zipfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import mock

from PIL import Image

from monitoad import backups, collect, config, folders, groups, history, night, probe, touch, update, usage
from monitoad.core import Monitor, Sample, Service, Snapshot, problems
from monitoad.modules import ALL, DOWN, UP, WARN, Reading, Row
from monitoad.ui import drives, metrics, pages

KEY = "test-key"


class Fake(BaseHTTPRequestHandler):
    """One fake service per server; `routes` maps path to (needs key, headers, body)."""

    def do_GET(self):
        entry = self.server.routes.get(self.path)
        sent = [self.headers.get(h) for h in ("x-api-key", "Authorization")]
        if entry is None:
            status, headers, body = 404, {}, "nope"
        elif entry[0] and KEY not in str(sent):
            status, headers, body = 401, {}, "{}"
        else:
            status, (_, headers, body) = 200, entry
        data = (body if isinstance(body, str) else json.dumps(body)).encode()
        self.send_response(status)
        for k, v in headers.items():
            self.send_header(k, v)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, *a):
        pass


IMMICH = {
    "/api/server/ping": (False, {}, {"res": "pong"}),
    "/api/server/version": (False, {}, {"major": 3, "minor": 1, "patch": 2}),
    "/api/server/statistics": (True, {}, {"photos": 1200, "videos": 34, "usage": 5 * 2**30}),
    "/api/server/storage": (True, {}, {"diskUsagePercentage": 41.5, "diskSizeRaw": 2**40}),
}
PAPERLESS = {
    "/accounts/login/": (False, {}, "<title>Paperless-ngx sign in</title>"),
    "/api/statistics/": (True, {}, {"documents_total": 321, "documents_inbox": 4}),
    "/api/status/": (True, {}, {"pngx_version": "9.9", "tasks": {"redis_status": "OK", "celery_status": "ERROR"}}),
}
SYNCTHING = {
    "/rest/noauth/health": (False, {"X-Syncthing-Version": "v1.2.3"}, {"status": "OK"}),
    "/rest/system/status": (True, {}, {"uptime": 7200}),
    "/rest/db/completion": (True, {}, {"needBytes": 0, "needItems": 0, "globalBytes": 2**30}),
    "/rest/system/connections": (True, {}, {"connections": {"A": {"connected": True}, "B": {"connected": False}}}),
    "/rest/system/error": (True, {}, {"errors": None}),
}


class EndToEnd(unittest.TestCase):
    """Real shell, real curl, fake services on random ports."""

    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.servers = {}
        for name, routes in (("immich", IMMICH), ("paperless", PAPERLESS), ("syncthing", SYNCTHING)):
            s = ThreadingHTTPServer(("127.0.0.1", 0), Fake)
            s.routes = routes
            threading.Thread(target=s.serve_forever, daemon=True).start()
            self.servers[name] = s

    def tearDown(self):
        for s in self.servers.values():
            s.shutdown()
            s.server_close()
        self.dir.cleanup()

    def monitor(self, key=False, pinned=True):
        cfg = config.Config(state_file=f"{self.dir.name}/state.json")
        if key:
            Path(self.dir.name, "key").write_text(KEY + "\n")
        for n, s in self.servers.items():
            cfg.services[n] = config.ServiceConfig(
                url=f"http://127.0.0.1:{s.server_port}" if pinned else None,
                api_key_file=f"{self.dir.name}/key" if key else None,
            )
        return Monitor(cfg)

    def test_detects_on_unusual_ports(self):
        mon = self.monitor(pinned=False)
        for m in mon.mods:  # ignore real services on the machine running the tests
            m.default_ports = ()
        ports = {s.server_port: "127.0.0.1" for s in self.servers.values()}
        mon._try([(m, p) for m in mon.mods for p in ports], ports)
        self.assertEqual(
            mon.found, {n: f"http://127.0.0.1:{s.server_port}" for n, s in self.servers.items()}
        )

    def test_without_keys(self):
        snap = self.monitor().refresh()
        self.assertEqual(snap.error, "")
        self.assertEqual([s.reading.state for s in snap.services], [UP, UP, UP])
        self.assertEqual(snap.services[0].reading.rows[0].value, "3.1.2")
        self.assertGreater(snap.host.mem_total_kb, 0)

    def test_with_keys(self):
        immich, paperless, syncthing = (s.reading for s in self.monitor(key=True).refresh().services)
        self.assertEqual(immich.summary, "1,234 items")
        self.assertEqual((paperless.state, paperless.summary), (WARN, "worker problem"))
        self.assertEqual((syncthing.state, syncthing.summary), (UP, "in sync"))
        self.assertIn("1 of 2", [r.value for r in syncthing.rows])

    def test_outage_and_answer_time_are_recorded(self):
        mon = self.monitor()
        first = mon.refresh().services[0]
        self.assertGreater(first.seconds, 0)
        self.assertEqual(first.watch.outages, 0)
        url, mon.found["immich"] = mon.found["immich"], "http://127.0.0.1:1"
        self.assertIsNone(mon.refresh().services[0].seconds)
        self.assertIsNotNone(first.watch.down_since)
        mon.found["immich"] = url
        mon.refresh()
        self.assertEqual((first.watch.outages, first.watch.down_since), (1, None))
        self.assertEqual(len(mon.history), 3)

    def test_costly_answers_are_reused_but_do_not_hide_an_outage(self):
        mon = self.monitor(key=True)
        mon.refresh()
        changed = {**IMMICH, "/api/server/statistics": (True, {}, {"photos": 1, "videos": 1})}
        self.servers["immich"].routes = changed
        self.assertEqual(mon.refresh().services[0].reading.summary, "1,234 items")
        mon.found["immich"] = "http://127.0.0.1:1"
        self.assertEqual(mon.refresh().services[0].reading.state, DOWN)

    def collector_config(self):
        lines = [f'[server]\nstate_file = "{self.dir.name}/state.json"']
        Path(self.dir.name, "key").write_text(KEY)
        for n, s in self.servers.items():
            lines.append(
                f'[services.{n}]\nurl = "http://127.0.0.1:{s.server_port}"\napi_key_file = "{self.dir.name}/key"'
            )
        path = Path(self.dir.name, "collector.toml")
        path.write_text("\n".join(lines))
        return str(path)

    def test_collector_gives_the_display_the_same_reading_without_keys(self):
        path = self.collector_config()
        text = collect.collect(path)
        self.assertNotIn(KEY, text)
        self.assertNotIn(KEY, "".join(p.read_text() for p in Path(self.dir.name).glob("state*")))
        host, services = collect.loads(text)
        self.assertGreater(host.mem_total_kb, 0)
        direct = self.monitor(key=True).refresh().services
        self.assertEqual([s.reading for s in services], [s.reading for s in direct])
        self.assertTrue(all(s.has_key for s in services))
        self.servers["immich"].routes = {**IMMICH, "/api/server/statistics": (True, {}, {"photos": 1})}
        newer = json.loads(text)
        newer["host"]["disks"] = [{"mount": "/", "size_kb": 9, "used_kb": 1, "pct": 11, "smart": "ok"}]
        self.assertEqual(collect.loads(json.dumps(newer))[0].disks[0].mount, "/")
        self.assertEqual(collect.loads(collect.collect(path))[1][0].reading.summary, "1,234 items")

    def test_display_reads_from_a_collector(self):
        text = collect.collect(self.collector_config())
        mon = Monitor(config.Config(host="x", collector=True))
        with mock.patch("monitoad.transport.run", lambda *a: text):
            self.assertEqual(set(mon.detect()), {"immich", "paperless", "syncthing"})
            self.assertEqual(mon.refresh().services[0].watch.outages, 0)
        for bad in ("", "Welcome to Debian", "[]", '{"format": 2}', '{"format": 1, "host": {}, "services": []}'):
            with mock.patch("monitoad.transport.run", lambda *a, bad=bad: bad):
                self.assertNotEqual(mon.refresh().error, "")

    def test_wrong_display_clock_is_corrected(self):
        mon = self.monitor()
        with mock.patch("monitoad.core.time.time", lambda: 1000.0):
            snap = mon.refresh()
        self.assertEqual(snap.ts, snap.host.time)

    def test_rejected_key_is_reported(self):
        mon = self.monitor(key=True)
        Path(self.dir.name, "key").write_text("wrong")
        self.assertIn("rejected", [r.value for r in mon.refresh().services[0].reading.rows])

    def test_stopped_service_is_down_and_remembered(self):
        mon = self.monitor()
        mon._remember()
        s = self.servers.pop("immich")
        s.shutdown()
        s.server_close()
        self.assertEqual(mon.refresh().services[0].reading.state, DOWN)
        again = self.monitor(pinned=False)
        again._remember()
        self.assertIn("immich", again.found)


class Parsing(unittest.TestCase):
    def test_listeners(self):
        got = probe.parse_listeners("0.0.0.0:22 127.0.0.1:8384 192.0.2.5:80 [::]:81 198.51.100.7%eth0:90 x;rm:9")
        self.assertEqual(
            got, {22: "127.0.0.1", 8384: "127.0.0.1", 80: "192.0.2.5", 81: "127.0.0.1", 90: "198.51.100.7"}
        )

    def test_body_cannot_fake_a_section(self):
        s = probe.Script()
        out = s.split(f"\n@@{s.token} a\nhello\n@@0000 host\nevil\n@@{s.token} end\n")
        self.assertEqual(set(out), {"a", "end"})

    def test_odd_urls_and_headers_are_refused(self):
        s = probe.Script()
        for url, headers in (('http://h/"\nurl', {}), ("file:///etc", {}), ("http://h", {"k": "a\nb"})):
            with self.assertRaises(ValueError):
                s.http("x", url, probe.Request("/", headers))

    def test_df_without_type_column(self):
        text = "Filesystem 1024-blocks Used Available Capacity Mounted on\n/dev/sda1 100 50 50 50% /mnt/my disk\n"
        self.assertEqual(probe.parse_df(text), [probe.Disk("/mnt/my disk", 100, 50, 50, 50, "/dev/sda1")])

    def test_gpu(self):
        text = ("card0|radeon|67000|95000|300000000|81|255||\n"
                "card1|amdgpu|66000||1200000000|||5509120|6442450944\n"
                "card0|radeon|1|2|3|4|5\njunk\n")  # fmt: skip
        gpus = probe.parse_gpu(text)
        self.assertEqual([(g.name, g.chip, g.temp_c, g.crit_c, g.mhz, g.fan_pct, g.vram_used, g.vram_total) for g in gpus],
                         [("GPU 1", "radeon", 67, 95, 300, 32, None, None),
                          ("GPU 2", "amdgpu", 66, None, 1200, None, 5509120, 6442450944)])
        old = probe.parse_gpu("card0|radeon|67000|95000|300000000|81|255\n")  # before VRAM was read
        self.assertEqual((old[0].vram_used, old[0].vram_total), (None, None))
        self.assertEqual(probe.parse_gpu(""), [])
        host, _ = collect.loads(collect.dumps(probe.Host(gpus=gpus), []))
        self.assertEqual(host.gpus, gpus)
        old = json.loads(collect.dumps(probe.Host(), []))
        del old["host"]["gpus"]
        host, _ = collect.loads(json.dumps(old))
        self.assertIsNone(host.gpus)


DAY = 86400
T0 = 1768456800  # 2026-01-15 06:00 UTC


def unit(name="nas-backup", timer="", service="", calendar=True):
    """What the script prints for one timer that ran fine at T0."""
    text = (
        f"timer {name}.timer\nLoadState=loaded\nActiveState=active\n"
        f"NextElapseUSecRealtime=Fri 2026-01-16 06:00:00 UTC\nLastTriggerUSec=Thu 2026-01-15 06:00:00 UTC\n{timer}\n"
        "service\nDescription=Copy a=b\nSubState=dead\nResult=success\nExecMainStatus=0\nConditionResult=yes\n"
        "ConditionTimestamp=Thu 2026-01-15 06:00:00 UTC\nAssertResult=no\nAssertTimestamp=\n"
        "ExecMainStartTimestamp=Thu 2026-01-15 06:00:00 UTC\nExecMainExitTimestamp=Thu 2026-01-15 06:10:00 UTC\n"
        f"{service}\n"
    )
    if calendar:
        text += (
            "calendar\nNormalized form: *-*-* 06:00:00\n    Next elapse: Fri 2026-01-16 06:00:00 UTC\n"
            "       From now: 8h left\n   Iteration #2: Sat 2026-01-17 06:00:00 UTC\n"
        )
    return text


class Backups(unittest.TestCase):
    def status(self, now=T0 + 3600, uptime=30 * DAY, **kw):
        (b,) = backups.parse(unit(**kw))
        return backups.status(b, now, uptime)[0]

    def test_parse(self):
        (b,) = backups.parse(unit())
        self.assertEqual((b.name, b.about, b.start, b.end - b.start, b.period), ("nas-backup", "Copy a=b", T0, 600, DAY))
        self.assertEqual(len(backups.parse(unit("a") + unit("b"))), 2)
        self.assertEqual(backups.parse(""), [])

    def test_status(self):
        never = "ExecMainStartTimestamp=\nExecMainExitTimestamp="
        self.assertEqual(self.status(), "ok")
        self.assertEqual(self.status(service="Result=exit-code\nExecMainStatus=1"), "failed")
        self.assertEqual(self.status(service="SubState=start\nResult=success"), "running")
        self.assertEqual(self.status(service="ConditionResult=no"), "skipped")
        self.assertEqual(self.status(timer="ActiveState=inactive"), "timer is off")
        self.assertEqual(self.status(timer="LoadState=not-found"), "not found")
        self.assertEqual(self.status(service=never, uptime=60), "result unknown")  # ran before a restart
        self.assertEqual(self.status(service=never, timer="LastTriggerUSec=", uptime=60), "not run yet")
        self.assertEqual(self.status(service=never, timer="LastTriggerUSec="), "overdue")

    def test_results_kept_across_a_restart(self):
        never = "ExecMainStartTimestamp=\nExecMainExitTimestamp="
        memory = backups.remember(backups.parse(unit()), {})
        self.assertEqual(memory["nas-backup"]["result"], "success")
        (b,) = backups.parse(unit(service=never))  # the server restarted after that run
        memory = backups.remember([b], json.loads(json.dumps(memory)))
        self.assertEqual((b.result, b.end - b.start, b.remembered), ("success", 600, True))
        self.assertEqual(backups.status(b, T0 + 3600, 60)[0], "ok")
        self.assertIn("nas-backup", memory)  # still kept for the next poll
        later = unit(service=never, timer="LastTriggerUSec=Fri 2026-01-16 06:00:00 UTC")
        (b,) = backups.parse(later)  # a newer run, cut short by a restart: its result is unknown
        backups.remember([b], memory)
        self.assertEqual((b.result, b.remembered), ("", False))
        (b,) = backups.parse(unit(service=never))
        backups.remember([b], {"nas-backup": {"start": "x"}})  # a damaged state file changes nothing
        self.assertEqual(b.result, "")
        host = probe.Host(backups=backups.parse(unit(service=never)))
        backups.remember(host.backups, backups.remember(backups.parse(unit()), {}))
        host, _ = collect.loads(collect.dumps(host, []))
        self.assertTrue(host.backups[0].remembered)
        pages.backups(1024, 768, Snapshot(T0, host, []), T0 + 3600)

    def test_overdue(self):
        self.assertEqual(self.status(now=T0 + DAY + 3600), "ok")
        self.assertEqual(self.status(now=T0 + DAY + 7 * 3600), "overdue")
        self.assertEqual(self.status(now=T0 + 90 * DAY, calendar=False), "ok")  # no calendar: cannot tell

    def test_weekend_gap_is_not_late(self):
        days = ["Fri 2026-01-16", "Mon 2026-01-19", "Tue 2026-01-20"]
        lines = [f"   Iteration #{i}: {d} 06:00:00 UTC" for i, d in enumerate(days, 2)]
        self.assertEqual(backups._period("\n".join(lines)), 3 * DAY)

    def test_script_finds_backup_timers_only(self):
        with tempfile.TemporaryDirectory() as d:
            fake = Path(d, "systemctl")
            fake.write_text(
                "#!/bin/sh\ncase \"$*\" in\n"
                "list-units*) printf '%s x\\n' nas-backup.timer dpkg-db-backup.timer restic-prune.timer fstrim.timer;;\n"
                "*LoadState*) echo LoadState=loaded; echo ActiveState=active;;\n"
                "*'-p Unit '*) echo Unit=nas.service;;\n*Description*) echo Description=Nightly;;\nesac\n"
            )
            fake.chmod(0o755)
            env = {"PATH": f"{d}:{os.environ['PATH']}"}
            for timers, names in (([], ["nas-backup"]), (["x.timer", "y.timer"], ["x", "y"])):
                script = "mark() { :; }\n" + backups.script(timers)
                out = subprocess.run(["sh", "-s"], input=script, env=env, capture_output=True, text=True).stdout
                found = backups.parse(out)
                self.assertEqual([b.name for b in found], names)
                self.assertEqual(found[0].about, "Nightly")

    def test_odd_timer_names_are_refused(self):
        with self.assertRaises(ValueError):
            backups.script(["a.timer'; id; '.timer"])

    def test_banner_and_collector(self):
        host = probe.Host(uptime_s=30 * DAY, disks=[probe.Disk("/", 100, 95, 95)])
        host.backups = backups.parse(unit() + unit("bad-backup", service="Result=timeout"))
        host, _ = collect.loads(collect.dumps(host, []))
        snap = Snapshot(T0, host, [])
        self.assertEqual([w for w, _ in problems(snap, T0)], ["/ is 95% full", "bad-backup failed"])
        page = pages.overview(1024, 768, snap, T0)
        self.assertEqual(page.hit(100, 50), "disks")
        self.assertEqual(page.image.getpixel((5, 5)), pages.ALARM)
        self.assertEqual(page.hit(700, 690), "backups")
        pages.backups(1024, 768, snap, T0)

    def test_older_collector_without_backups(self):
        old = json.loads(collect.dumps(probe.Host(), []))
        del old["host"]["backups"]
        host, _ = collect.loads(json.dumps(old))
        self.assertIsNone(host.backups)
        page = pages.overview(1024, 768, Snapshot(T0, host, []), T0)
        self.assertEqual(page.hit(100, 50), "system")
        self.assertEqual(host.usage, None)

    def test_one_missed_refresh_raises_no_banner(self):
        snap = Snapshot(T0, probe.Host(), [], "timed out")
        self.assertEqual(problems(snap, T0 + 30), [])
        self.assertEqual(len(problems(snap, T0 + 120)), 1)


class History(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name, "s", "x.history")
        self.store = history.History(self.path)

    def add(self, ts, cpu=10.0, used=100, total=5):
        self.store.add(ts, (cpu, 50.0, None), {"/": [used, 1000]}, {"immich": total})

    def test_averages_and_daily_numbers(self):
        day = 20000 * 86400
        self.add(day, 10)
        self.add(day + 20, 20)
        self.assertFalse(self.path.exists())
        self.add(day + 300, 30, used=110)
        self.add(day + 600, 30, used=120, total=7)
        self.add(day + 86400)
        data = self.store.read()
        self.assertEqual(data["points"], [[day, 15.0, 50.0, None], [day + 300, 30.0, 50.0, None], [day + 600, 30.0, 50.0, None]])
        self.assertEqual(data["disks"], {"/": [[20000, 120, 1000]]})
        self.assertEqual(data["counts"], {"immich": [[20000, 7]]})

    def test_old_points_go_and_days_stay(self):
        day = 20000 * 86400
        for d in (0, 5, 8, 9):
            self.add(day + d * 86400)
        data = self.store.read()
        self.assertEqual([p[0] for p in data["points"]], [day + 5 * 86400, day + 8 * 86400])
        self.assertEqual([d[0] for d in data["disks"]["/"]], [20000, 20005, 20008])

    def test_clock_going_back_loses_nothing(self):
        for ts in (900000, 900300, 0, 300):
            self.add(ts)
        self.assertEqual([p[0] for p in self.store.read()["points"]], [900000, 900300])

    def test_damaged_file_is_set_aside(self):
        self.path.parent.mkdir()
        self.path.write_text('{"points": [[1, 2]]}')
        self.assertEqual(self.store.read()["points"], [])
        self.assertTrue(self.path.with_suffix(".damaged").exists())

    def test_gpu_temperature_is_kept_beside_the_points(self):
        day = 20000 * 86400
        self.store.add(day, (10.0, 50.0, None), {}, {})  # a server without a graphics card
        self.store.add(day + 300, (10.0, 50.0, None, 60.0), {}, {})
        self.store.add(day + 600, (10.0, 50.0, None, None), {}, {})
        self.store.add(day + 900, (1.0, 1.0, 1.0, 1.0), {}, {})
        data = json.loads(self.path.read_text())
        self.assertEqual([len(p) for p in data["points"]], [4, 4, 4])  # what older displays accept
        self.assertEqual(data["gpu"], [[day + 300, 60.0]])
        self.assertEqual(self.store.read()["gpu"], [[day + 300, 60.0]])

    def test_disk_io_is_kept_beside_the_points(self):
        day = 20000 * 86400
        self.store.add(day, (10.0, 50.0, None, None, 100.0, 200.0), {}, {})
        self.store.add(day + 300, (10.0, 50.0, None, None, 300.0, 400.0), {}, {})
        self.assertEqual(self.store.read()["dio"], [[day, 100.0, 200.0]])
        self.store.add(day + 600, (10.0, 50.0, None), {}, {})  # an older collector records no disk io
        self.assertEqual(self.store.read()["dio"], [[day, 100.0, 200.0], [day + 300, 300.0, 400.0]])

    def test_extra_metrics_are_kept_beside_the_points(self):
        day = 20000 * 86400
        self.store.add(day, (10.0, 50.0, None, None, None, None, 41.0, 25.0, 2.0), {}, {})
        self.store.add(day + 300, (10.0, 50.0, None), {}, {})  # an older collector records no extras
        self.assertEqual(self.store.read()["extra"], [[day, 41.0, 25.0, 2.0]])

    def test_points_with_a_fifth_value_are_read(self):
        day = 20000 * 86400
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_text(json.dumps({"points": [[day, 1, 2, 3, 61.5], [day + 300, 1, 2, 3, None], [day + 600, 1, 2, 3]],
                                         "disks": {}, "counts": {}}))  # fmt: skip
        data = self.store.read()
        self.assertEqual(data["points"], [[day, 1, 2, 3], [day + 300, 1, 2, 3], [day + 600, 1, 2, 3]])
        self.assertEqual(data["gpu"], [[day, 61.5]])
        self.store.add(day + 900, (1.0, 1.0, 1.0, 62.0), {}, {})
        self.store.add(day + 1200, (1.0, 1.0, 1.0, 62.0), {}, {})
        self.assertEqual(self.store.read()["gpu"], [[day, 61.5], [day + 900, 62.0]])
        for bad in ([[day]], [[day, "hot"]], [[day, 1, 2]]):
            with self.assertRaises(ValueError):
                history.check({"points": [], "gpu": bad, "disks": {}, "counts": {}})

    def test_when_a_disk_is_full(self):
        now = 20010 * 86400 + 50
        days = [[20000 + i, 100 + 10 * i, 1000] for i in range(10)]
        self.assertAlmostEqual(history.days_left(days, 300, 1000, now), 30)
        self.assertEqual(history.change(days, 200, 1000, now), (100, 10))
        self.assertIsNone(history.days_left(days[:6], 300, 1000, now))  # too short
        self.assertIsNone(history.days_left([[d, 900 - u, s] for d, u, s in days], 300, 1000, now))  # shrinks
        self.assertIsNone(history.days_left(days, 300, 2000, now))  # another size
        self.assertEqual(history.added([[20000, 5], [20010, 9]], 12, now), (7, 10))
        self.assertIsNone(history.added([[20010, 9]], 12, now))

    def test_collector_keeps_it_and_display_merges_it(self):
        conf = self.path.parent.parent / "c.toml"
        conf.write_text(f'[server]\nstate_file = "{self.path.with_suffix(".json")}"\n[services.immich]\nenabled = false\n'
                        "[services.paperless]\nenabled = false\n[services.syncthing]\nenabled = false\n")  # fmt: skip
        collect.collect(str(conf))
        state = self.path.with_suffix(".collector")
        old = json.loads(state.read_text())
        old["bucket"]["start"] -= 1200
        state.write_text(json.dumps(old))
        collect.collect(str(conf))
        with mock.patch.object(collect, "CONFIG", str(conf)), mock.patch.dict(os.environ, {"SSH_ORIGINAL_COMMAND": "history"}):
            with contextlib.redirect_stdout(io.StringIO()) as out:
                self.assertEqual(collect.main(), 0)
        answer = out.getvalue()
        self.assertEqual(len(history.check(json.loads(answer))["points"]), 1)
        cfg = config.load(str(conf))
        cfg.collector = True
        mon = Monitor(cfg)
        with mock.patch("monitoad.transport.run", return_value=answer):
            mon._read_long()
        ts = mon.long["points"][0][0]
        mon.history.append(Sample(ts + 1000, 1, 1, 1))
        with mock.patch.object(mon, "now", return_value=ts + 1001):
            self.assertEqual([s.cpu is None for s in mon.samples(86400)], [False, True, False])  # a gap between them
        with mock.patch("monitoad.transport.run", return_value=collect.dumps(probe.Host(), [])):
            mon._read_long()  # an older collector: keep what we have
        self.assertEqual(len(mon.long["points"]), 1)


SECTIONS = {
    "cpuinfo": "model name\t: Intel(R) Xeon(R) CPU E5 @ 2.70GHz\ncpu MHz\t: 1200.0\ncpu MHz\t: 2300.4\n",
    "stat": "cpu  100 0 100 800 0 0 0 0 0 0\ncpu0 100 0 0 400 0 0 0 0 0 0\ncpu1 0 0 100 400 0 0 0 0 0 0\n",
    "meminfo": "MemTotal: 1000 kB\nCached: 300 kB\nSwapTotal: 50 kB\nSwapFree: 40 kB\n",
    "sensors": "temp1|coretemp|Package id 0|51000|79000|99000\ntemp2|coretemp|Core 0|48000|79000|\n"
               "temp1|radeon||55000||120000\ntemp9|x||garbage||\nfan1|applesmc|Main|790||\n",
    "diskstats": " 8 1 sda1 10 0 2000 5 10 0 4000 5 0 0 0\n",
    "net": "eth0 1000 2000\neth1 1 2\n",
    "groups": "/sys/fs/cgroup/system.slice/docker-aa.scope/memory.stat anon 1048576\n"
              "/sys/fs/cgroup/system.slice/docker-aa.scope/memory.stat shmem 1048576\n"
              "/sys/fs/cgroup/system.slice/docker-aa.scope/cpu.stat usage_usec 5000000\n"
              "/sys/fs/cgroup/system.slice/docker-bb.scope/memory.stat anon 1048576\n"
              "/sys/fs/cgroup/system.slice/docker-cc.scope/memory.stat anon 2048\n"
              "/sys/fs/cgroup/system.slice/ssh.service/memory.stat anon 4096\n"
              "/sys/fs/cgroup/user.slice/user-1.slice/session-1.scope/memory.stat anon 1024\n"
              "/sys/fs/cgroup/user.slice/user-1.slice/user@1.service/app.slice/in.service/memory.stat anon 999999999\n",
    "procs": "500 0::/system.slice/docker-aa.scope immich immich\n90 0::/system.slice/docker-bb.scope python python -m immich_ml\n"
             "70 0::/system.slice/docker-cc.scope tini tini -- java\n70 0::/system.slice/docker-cc.scope java java -jar x\n"
             "5 0::/user.slice/user-1.slice/session-1.scope bash bash\n",
}  # fmt: skip


class Usage(unittest.TestCase):
    known = [(m.name, m.processes) for m in ALL]

    def test_parse(self):
        u = usage.parse(SECTIONS, self.known)
        self.assertEqual((u.model, u.mhz, u.cpus[0], u.net), ("Intel Xeon E5", 2300, [200, 1000], [1001, 2002]))
        self.assertEqual(u.sensors, [["Processor", 51, 79], ["Core 0", 48, 79], ["Graphics", 55, 120]])
        self.assertEqual((u.fans, u.disks), ([["Main", 790]], {"sda1": [1024000, 2048000]}))
        self.assertEqual([g.name for g in u.groups], ["Immich", "ssh", "java", "login sessions"])
        self.assertEqual((u.groups[0].mem_kb, u.groups[0].age_s), (3072, 90))

    def test_apple_smc_keeps_only_chosen_sensors(self):
        smc = ("temp1|applesmc|TA0P|31000||\ntemp98|applesmc|Te0T|101250||\ntemp99|applesmc|Te0t|101250||\n"
               "temp74|applesmc|TM1a|62250||\nfan1|applesmc|Main |926|1900|\n")  # fmt: skip
        u = usage.parse({"sensors": SECTIONS["sensors"] + smc}, [])
        smc_rows = [x for x in u.sensors if x[0] in ("Te0T", "TM1a", "TA0P", "Te0t")]
        self.assertEqual(smc_rows, [["Te0T", 101, 105], ["TM1a", 62, None]])
        self.assertEqual((u.fans[-1], u.fan_max), (["Main", 926], {"Main": 1900}))
        host = probe.Host(usage=u, temp_c=58)
        host, _ = collect.loads(collect.dumps(host, []))
        snap = Snapshot(T0, host, [])
        for value, color in ((95, pages.MUTE), (99, pages.MUTE), (100, pages.AMBER), (105, pages.RED)):
            host.usage.sensors[-2][1] = value
            page = pages.overview(1024, 768, snap, T0)
            colors = [c for _, c in page.image.crop((55, 255, 260, 285)).getcolors(10000)]  # the CPU box sub-line
            self.assertIn(color, colors, value)
            self.assertTrue(color == pages.AMBER or pages.AMBER not in colors, value)
            self.assertEqual(problems(snap, T0), [], value)  # Te0T is information only, never the banner
        metrics.temperature(1024, 768, snap, [], T0)

    def test_sensor_files_in_both_places(self):
        """applesmc keeps its files in hwmonN on newer kernels and in the device folder on older ones."""
        files = {"name": "applesmc", "temp98_label": "Te0T", "temp98_input": "70250", "temp74_label": "TM1a",
                 "temp74_input": "53500", "temp1_label": "TA0P", "temp1_input": "31000",
                 "fan1_label": "Main ", "fan1_input": "1899", "fan1_max": "1900"}  # fmt: skip
        part = usage.SCRIPT.split("mark sensors\n")[1].split("mark diskstats")[0]
        for new in (True, False):
            with self.subTest(new=new), tempfile.TemporaryDirectory() as d:
                device, chip = Path(d, "applesmc.768"), Path(d, "hwmon", "hwmon1")
                device.mkdir()
                chip.mkdir(parents=True)
                (chip / "device").symlink_to(device)
                for name, text in files.items():
                    (chip if new else device).joinpath(name).write_text(text + "\n")
                script = part.replace("/sys/class/hwmon", f"{d}/hwmon")
                out = subprocess.run(["sh", "-s"], input=script, capture_output=True, text=True).stdout
                u = usage.parse({"sensors": out}, [])
                self.assertEqual(sorted(u.sensors), [["TM1a", 54, None], ["Te0T", 70, 105]])
                self.assertEqual((u.fans, u.fan_max), ([["Main", 1899]], {"Main": 1900}))

    def test_nothing_readable(self):
        self.assertEqual(usage.parse({}, self.known), usage.Usage())
        self.assertEqual(usage.rates(usage.Usage(), usage.Usage()), usage.Rates())

    def test_rates(self):
        later = dict(SECTIONS, net="eth0 5000 2000\neth1 1 2\n", diskstats=" 8 1 sda1 10 0 2000 5 10 0 4008 5 0 0 0\n")
        later["stat"] = "cpu  200 0 100 1100 0 0 0 0 0 0\ncpu0 200 0 0 500 0 0 0 0 0 0\ncpu1 0 0 100 600 0 0 0 0 0 0\n"
        later["groups"] = SECTIONS["groups"].replace("usage_usec 5000000", "usage_usec 6000000")
        old, new = usage.parse(SECTIONS, self.known), usage.parse(later, self.known)
        r = usage.rates(old, new)  # 400 ticks on 2 threads: 2 seconds
        self.assertEqual((r.cpu, r.cores, r.net), (25.0, [50.0, 0.0], (2000.0, 0.0)))
        self.assertEqual((r.groups["Immich"], r.disks["sda1"]), (50.0, (0.0, 2048.0)))
        self.assertEqual(usage.rates(new, old), usage.Rates())  # the server restarted

    def test_script_runs_here(self):
        out = subprocess.run(["sh", "-s"], input='mark() { echo "@$1"; }\n' + usage.SCRIPT, capture_output=True, text=True).stdout
        for name in ("cpuinfo", "stat", "meminfo", "sensors", "diskstats", "net", "groups", "procs"):
            self.assertIn(f"@{name}\n", out)

    def test_failed_units(self):
        host = probe.parse_host({"backups": "", "system": "os=Debian\nkernel=6.1\nimage=6.1\nimage=6.2\nsystemd=yes\n"
            "unit=a.service\nDescription=A thing\nExecMainStatus=1\nunit=b.service\nDescription=B\nExecMainStatus=143\n"}, [])  # fmt: skip
        self.assertEqual((host.failed, host.reboot, host.os), ([["a", "A thing"]], True, "Debian"))
        self.assertEqual(problems(Snapshot(T0, host, []), T0), [("a failed", "system")])
        self.assertIsNone(probe.parse_host({}, []).failed)

    def test_pages(self):
        host = probe.Host(name="x", nproc=2, load=(1, 1, 1), mem_total_kb=1000, mem_available_kb=600, failed=[["a", "b"]] * 30,
                          gpus=probe.parse_gpu("card0|radeon|67000|95000|300000000|81|255\ncard1|radeon|66000|||86|255\n"))  # fmt: skip
        host.usage = usage.parse(SECTIONS, self.known)
        services = [Service(m, None, Reading(UP, total=9)) for m in ALL]
        host, services = collect.loads(collect.dumps(host, services))
        self.assertEqual(host.usage.groups[0].name, "Immich")
        self.assertEqual(services[0].reading.total, 9)
        self.assertEqual([g.name for g in host.gpus], ["GPU 1", "GPU 2"])
        for h in (host, probe.Host()):
            snap, rates = Snapshot(T0, h, services), usage.Rates(5.0, [1.0, 99.0], {"Immich": 130.0})
            samples = [Sample(T0 - 60, 5, 6, 7, 55), Sample(T0, 5, 6, 7, 65)]
            for size in ((1024, 768), (800, 480)):
                drawn = [
                    metrics.cpu(*size, snap, samples, rates, T0, "cpu-24h"),
                    metrics.cpu(*size, snap, [], usage.Rates(), T0),
                    metrics.memory(*size, snap, samples, T0),
                    metrics.temperature(*size, snap, samples, T0),
                    metrics.gpu(*size, snap, samples, T0),
                    metrics.gpu(*size, snap, [], T0, "gpu-7d"),
                    pages.system(*size, snap, T0, (1.0, 2.0)),
                    pages.detail(*size, snap, services[0], T0, [(T0 - 20, 0.1), (T0, None)], [[1, 2]], 3.0),
                ]
                self.assertEqual({p.image.size for p in drawn}, {size})
        self.assertEqual(drawn[0].hit(230, 40), "cpu")
        self.assertEqual(drawn[0].hit(370, 40), "cpu-7d")
        self.assertEqual(drawn[0].hit(420, 400), None)
        self.assertEqual([p.hit(30, 40) for p in drawn], ["overview"] * 8)
        self.assertEqual(pages.split_range("cpu-7d"), ("cpu", 7 * 86400))


LSBLK = json.dumps({"blockdevices": [
    {"name": "sda", "size": 2000, "type": "disk", "model": "Fast SSD ", "tran": "usb", "children": [
        {"name": "sda1", "size": 1990, "type": "part", "fstype": "ext4", "label": "b1", "mountpoint": "/mnt/b1"}]},
    {"name": "sdb", "size": 900, "type": "disk", "model": None, "tran": "usb", "children": [
        {"name": "sdb1", "size": 10, "type": "part", "fstype": "vfat", "label": "EFI", "mountpoint": None},
        {"name": "sdb2", "size": 890, "type": "part", "fstype": "exfat", "label": "SPARE", "mountpoint": None}]},
    {"name": "sdc", "size": 900, "type": "disk", "children": [{"name": "sdc1", "size": 9, "type": "part", "fstype": "zfs_member"}]},
    {"name": "sdd", "size": 900, "type": "disk", "fstype": "ext4", "mountpoint": "/mnt/whole"},
    {"name": "zram0", "size": 900, "type": "disk"}, {"name": "sr0", "size": 900, "type": "rom"},
]})  # fmt: skip


class Folders(unittest.TestCase):
    def test_drives(self):
        drives_ = probe._parse_lsblk(LSBLK)
        self.assertEqual([(d.name, d.idle) for d in drives_], [("sda", False), ("sdb", True), ("sdc", False), ("sdd", False)])
        self.assertEqual((drives_[0].model, drives_[1].label), ("Fast SSD", "SPARE"))
        self.assertIsNone(probe._parse_lsblk(""))

    def test_scan(self):
        with tempfile.TemporaryDirectory() as d:
            for name, kb in (("big/one", 300), ("big/two\nlines", 100), ("big/one/deep", 50), ("small", 20)):
                Path(d, name).mkdir(parents=True, exist_ok=True)
                Path(d, name, "f").write_bytes(os.urandom(kb * 1024))
            data = folders.check(json.loads(json.dumps(folders.scan([d]))))
            top = data["mounts"][d]
            self.assertEqual([f[0] for f in top], ["big", "small"])
            self.assertEqual([f[0] for f in top[0][2]], ["one", "two?lines"])  # no line breaks
            self.assertGreaterEqual(top[0][2][0][1], 350)
            self.assertEqual(top[1][2], [])
            self.assertEqual([f[0] for f in top[0][2][0][2]], ["deep"])  # three levels

    def test_root_mount_and_many_folders(self):
        text = "".join(f"{i}\t/d{i}\0" for i in range(1, 51)) + "2\t/d50/x/y/\0".replace("y/", "y") + "7\t/d50/x\0" + "999\t/\0"
        top = folders._tree("/", text)
        self.assertEqual((len(top), top[0], top[-1]), (41, ["d50", 50, [["x", 7, [["y", 2, []]]]]], [None, 55, []]))
        folders.check({"time": 1, "mounts": {"/": top}})

    def test_bad_file(self):
        for bad in ("[]", '{"time": 1}', '{"time": 1, "mounts": {"/": [["a", "b", []]]}}'):
            with self.assertRaises(ValueError):
                folders.check(json.loads(bad))
        self.assertIsNone(folders.read(Path("/nonexistent")))

    def test_ssh_login_cannot_start_a_scan(self):
        with mock.patch.dict(os.environ, {"SSH_ORIGINAL_COMMAND": "folders"}), mock.patch.object(sys, "argv", ["x"]):
            with mock.patch.object(folders, "main") as scan, mock.patch.object(collect, "collect", return_value=""):
                with contextlib.redirect_stdout(io.StringIO()):
                    collect.main()
        scan.assert_not_called()

    def test_pages(self):
        host = probe.Host(disks=[probe.Disk("/mnt/b1", 10**7, 10**6, 10, 9 * 10**6, "/dev/sda1", "ext4"),
                                 probe.Disk("/mnt/x-7d", 10**7, 10**6, 10)], drives=probe._parse_lsblk(LSBLK))  # fmt: skip
        host, _ = collect.loads(collect.dumps(host, []))
        snap = Snapshot(T0, host, [])
        tree = [["data", 900, [["s", 99, [["t", 9, []]]], *[[f"s{i}", 25] for i in range(30)]]], ["b|c", 50, []], [None, 5, []]]
        found = {"time": T0, "mounts": {"/mnt/b1": tree}}
        page = drives.disks(1024, 768, snap, {}, T0)
        self.assertEqual([t for _, t in page.targets], ["overview", "disk:/mnt/b1", "disk:/mnt/x-7d", "drive:sdb"])
        page = drives.drive(1024, 768, snap, "disk:/mnt/b1", found, {}, T0)
        self.assertEqual([t for _, t in page.targets], ["disks", "disk:/mnt/b1\ndata", "disk:/mnt/b1\nb|c", *[f"disk:/mnt/b1\ndata\n{n}" for n in ("s", "s0", "s1", "s2", "s3", "s4", "s5")]])
        self.assertEqual((page.hit(100, 50), page.hit(900, 500), page.hit(400, 50)), ("disks", None, None))
        for size in ((1024, 768), (800, 480)):
            for target in ("disk:/mnt/b1\nb|c", "disk:/mnt/b1\ndata\ns", "disk:/mnt/b1\ndata\ns3", "disk:/mnt/b1\ngone", "disk:/mnt/x-7d", "disk:/gone", "drive:sdb", "drive:gone"):
                for f in (found, None):
                    page = drives.drive(*size, snap, target, f, {}, T0)
                    self.assertEqual(page.hit(5, 5), "disks")


class Night(unittest.TestCase):
    def at(self, hour, minute=0):
        return time.mktime((2026, 1, 15, hour, minute, 0, 0, 0, -1))

    def test_span(self):
        over, inside = night.Span("23:00-07:00", []), night.Span("13:30-14:00", [])
        self.assertEqual([over.contains(self.at(*t)) for t in ((22, 59), (23, 0), (3,), (7, 0))], [False, True, True, False])
        self.assertEqual([inside.contains(self.at(13, m)) for m in (29, 30)], [False, True])
        for bad in ("23-7", "24:00-07:00", "07:00-07:00", "", "sunset", "dusk-07:00"):
            with self.assertRaises(ValueError):
                night.Span(bad, [1, 1])
        with self.assertRaises(ValueError):
            night.Span("sunset-07:00", [])

    @contextlib.contextmanager
    def zone(self, name):
        with mock.patch.dict(os.environ, {"TZ": name}):
            time.tzset()
            yield
        time.tzset()

    def test_sun(self):
        # Greenwich, 2026, approximate almanac times: 21 June 04:43 and 21:21 BST, 21 December 08:04 and 15:53 GMT.
        with self.zone("GMT0BST,M3.5.0/1,M10.5.0"):
            for day, rise, down in ((1782039600, 283, 1281), (1797854400, 484, 953)):
                got = night.sun_minutes(day, 51.48, 0)
                self.assertAlmostEqual(got[0], rise, delta=4)
                self.assertAlmostEqual(got[1], down, delta=4)
            dark = night.Span("sunset-sunrise", [51.48, 0])
            self.assertEqual([dark.contains(self.at(h)) for h in (3, 12, 15, 17, 23)], [True, False, False, True, True])
            mixed = night.Span("sunset-07:00", [51.48, 0])
            self.assertEqual([mixed.contains(self.at(h)) for h in (3, 7, 17)], [True, False, True])

    def test_polar_day_and_night(self):
        dark = night.Span("sunset-sunrise", [78.2, 15.6])
        with self.zone("UTC0"):
            for day, want in ((1782039600, False), (1797854400, True)):
                self.assertEqual({dark.contains(day + h * 3600) for h in range(24)}, {want})

    def test_dims_wakes_and_restores(self):
        with tempfile.TemporaryDirectory() as d:
            dev = Path(d, "panel")
            dev.mkdir()
            level = dev / "brightness"
            level.write_text("150\n")
            (dev / "max_brightness").write_text("200\n")
            self.assertEqual(night.find(d), dev)
            dim = night.Dimmer(dev, [(night.Span("23:00-07:00", []), 5)])
            dim.update(self.at(12))
            self.assertFalse(dim.tap())  # by day a tap is a normal tap
            dim.awake_until = 0
            dim.update(self.at(23))
            self.assertEqual(level.read_text(), "10")
            self.assertTrue(dim.tap())
            self.assertEqual(level.read_text().strip(), "150")
            dim.update(self.at(23, 1))
            self.assertIsNone(dim.step)  # still awake after the tap
            dim.awake_until = 0
            dim.update(self.at(23, 2))
            self.assertEqual(level.read_text(), "10")
            # Killed while dim: the next run must not take the dim level for the normal one.
            night.Dimmer(dev, [(night.Span("00:00-00:01", []), 5)])
            self.assertEqual(level.read_text(), "200")
            dim.close()
            self.assertEqual(level.read_text().strip(), "150")

    def test_evening_then_night(self):
        with tempfile.TemporaryDirectory() as d:
            level = Path(d, "brightness")
            level.write_text("190")
            Path(d, "max_brightness").write_text("200")
            steps = [(night.Span("23:00-07:00", []), 5), (night.Span("18:00-08:30", []), 30)]
            dim = night.Dimmer(Path(d), steps)
            for (hour, minute), want in (((17, 0), 190), ((18, 0), 60), ((23, 0), 10), ((7, 0), 60), ((8, 30), 190)):
                dim.update(self.at(hour, minute))
                self.assertEqual(int(level.read_text()), want, hour)
            dim.update(self.at(19))
            self.assertFalse(dim.tap())  # readable at 30 percent, so the tap also opens what was tapped
            self.assertEqual(int(level.read_text()), 190)
            level.write_text("40")  # turned down by hand: the evening step must not brighten it
            dim.awake_until = 0
            dim.update(self.at(19))
            self.assertEqual(int(level.read_text()), 40)


class Update(unittest.TestCase):
    """A fake ssh runs the built monitoad-collect the way the server would."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        self.app = self.dir / "collect"
        self.root = Path(__file__).parent.parent
        with zipfile.ZipFile(self.app, "w") as z:
            for f in (self.root / "src").rglob("*.py"):
                z.write(f, f.relative_to(self.root / "src"))
        self.ssh = self.dir / "ssh"
        self.serve(
            'for last; do :; done\nSSH_ORIGINAL_COMMAND="$last" exec '
            f"{sys.executable} -I -c 'import sys; sys.path.insert(0, \"{self.app}\");"
            " from monitoad import collect; sys.exit(collect.main())'"
        )
        path = mock.patch.dict(os.environ, {"PATH": f"{self.dir}:{os.environ['PATH']}"})
        path.start()
        self.addCleanup(path.stop)
        self.conf = self.dir / "config.toml"
        self.conf.write_text(f'[server]\nhost="x"\ncollector=true\nself_update=true\nstate_file="{self.dir}/s/s.json"\n')

    def serve(self, script):
        self.ssh.write_text("#!/bin/sh\n" + script + "\n")
        self.ssh.chmod(0o755)

    def updater(self):
        return update.Updater(config.load(str(self.conf)), str(self.conf))

    def quiet(self):
        return contextlib.redirect_stderr(io.StringIO())

    def test_fetch_and_start(self):
        u = self.updater()
        path = u.fetch()
        self.assertEqual(path.read_bytes(), self.app.read_bytes())
        self.assertEqual(path.stat().st_mode & 0o77, 0)
        # start() replaces the process, so do it in another one, from a folder with another monitoad.
        (self.dir / "monitoad").mkdir()
        (self.dir / "monitoad" / "__init__.py").write_text("raise SystemExit('wrong version')")
        code = (
            f"import sys; sys.path.insert(0, {str(self.root / 'src')!r}); sys.argv = ['x', '--version'];"
            f"from monitoad import config, update; from pathlib import Path; c = {str(self.conf)!r};"
            f"update.Updater(config.load(c), c).start(Path({str(path)!r}))"
        )
        p = subprocess.run([sys.executable, "-c", code], cwd=self.dir, capture_output=True, text=True)
        self.assertEqual((p.returncode, p.stdout.strip()), (0, __import__("monitoad").__version__), p.stderr)

    def test_same_version_is_not_fetched_again(self):
        with mock.patch.dict(os.environ, {"MONITOAD_APP": update._id(self.app.read_bytes())}):
            self.assertIsNone(self.updater().fetch())

    def test_crashed_version_is_not_used_again(self):
        u = self.updater()
        with mock.patch.object(os, "execve"), self.quiet():
            u.start(u.fetch())
        with self.quiet():
            again = self.updater()  # the installed version is back, so the fetched one crashed
        self.assertIsNone(again.fetch())
        self.assertIsNone(self.updater().fetch())

    def test_stopped_version_is_used_again(self):
        u = self.updater()
        with mock.patch.object(os, "execve"), self.quiet():
            u.start(u.fetch())
        with mock.patch.dict(os.environ, {"MONITOAD_APP": u.trying}):
            self.updater().proven()
        self.assertIsNotNone(self.updater().fetch())

    def test_bad_answers_change_nothing(self):
        broken = base64.b64encode(b"not a zip file").decode()
        for script in ('echo \'{"format": 1}\'', "true", f"echo {broken}"):
            self.serve(script)
            with self.quiet():
                self.assertIsNone(self.updater().fetch(), script)
        self.assertEqual([f.name for f in (self.dir / "s").iterdir()], ["s.update"])
        self.serve("exit 255")
        with self.assertRaises(update.transport.TransportError):
            self.updater().fetch()

    def test_version_that_rejects_our_config_is_refused(self):
        u = self.updater()
        self.conf.write_text(self.conf.read_text() + "made_up = 1\n")
        with self.quiet():
            self.assertIsNone(u.fetch())

    def test_only_the_word_app_gives_the_file(self):
        for command in ("", "app; id", "app ", "cat /etc/passwd"):
            with mock.patch.dict(os.environ, {"SSH_ORIGINAL_COMMAND": command}):
                with mock.patch.object(collect, "collect", return_value="reading"), contextlib.redirect_stdout(io.StringIO()) as out:
                    collect.main()
            self.assertEqual(out.getvalue(), "reading\n")


class Screen(unittest.TestCase):
    def test_tap_is_reported_once_per_touch(self):
        d = touch.TapDecoder((0, 1000), (0, 500))
        events = [(3, 0x39, 5), (3, 0x35, 500), (3, 0x36, 250), (1, 0x14A, 1), (0, 0, 0),
                  (3, 0x39, -1), (1, 0x14A, 0), (0, 0, 0)]  # fmt: skip
        self.assertEqual([t for e in events if (t := d.feed(*e))], [(0.5, 0.5)])

    def test_overview_targets(self):
        from monitoad.core import Service, Snapshot
        from monitoad.modules import ALL, Reading

        snap = Snapshot(1, probe.Host(), [Service(m, None, Reading(UP)) for m in ALL])
        page = pages.overview(800, 480, snap, 1)
        self.assertEqual(page.image.size, (800, 480))
        (x0, y0, x1, y1), target = next(t for t in page.targets if t[1] == "paperless")
        self.assertEqual(page.hit((x0 + x1) / 2, (y0 + y1) / 2), "paperless")
        self.assertEqual(target, "paperless")
        self.assertEqual(page.hit(100, 120), "cpu")
        self.assertEqual(page.hit(450, 120), "system")  # no graphics card: the network box
        snap.host.gpus = [probe.Gpu("GPU 1", "radeon", 60, 100)]
        page = pages.overview(800, 480, snap, 1)
        self.assertEqual(page.hit(450, 120), "gpu")
        self.assertEqual(page.hit(700, 120), "memory")
        self.assertEqual(page.hit(600, 350), "disks")

    def test_component_boxes(self):
        """Each box shows one physical component with its own load and temperature."""
        from dataclasses import replace

        host = probe.Host(name="x", load=(1, 1, 1), nproc=4, mem_total_kb=8 * 2**20, mem_available_kb=6 * 2**20,
                          temp_c=61, disks=[probe.Disk("/", 100, 72, 72, 28, "/dev/nvme0n1p2", "ext4"),
                                            probe.Disk("/mnt/usb", 100, 10, 10, 90, "/dev/sda1", "ext4")],
                          drives=[probe.Drive("nvme0n1", 10**12, "SSD", "nvme"), probe.Drive("sda", 10**12, "SSD", "usb")],
                          gpus=[probe.Gpu("GPU 1", "amdgpu", 48, 120, 300, 20, 2 * 2**30, 8 * 2**30)])  # fmt: skip
        host.usage = usage.Usage(sensors=[["NVMe drive", 34, 77], ["Te0T", 79, 105], ["TM1a", 56, None]],
                                 mem={"SwapTotal": 100, "SwapFree": 40})
        rates = usage.Rates(cpu=12.5, disks={"nvme0n1p2": (1024, 2048)}, net=(1000, 2000))
        snap = Snapshot(T0, host, [])
        page = pages.overview(1024, 768, snap, T0, rates)
        self.assertEqual(page.image.size, (1024, 768))
        self.assertEqual(page.hit(100, 200), "cpu")
        self.assertEqual(page.hit(350, 200), "system-disk")
        self.assertEqual(page.hit(600, 200), "gpu")
        self.assertEqual(page.hit(850, 200), "memory")
        # the attached USB disk stays in the lower list, the internal one does not repeat there
        mounts = [t for t in page.targets if t[1] == "disks"]
        self.assertTrue(mounts)
        # no GPU: the third box is the network, tapping the system page
        page = pages.overview(1024, 768, Snapshot(T0, replace(host, gpus=[]), []), T0, rates)
        self.assertEqual(page.hit(600, 200), "system")
        # the DRIVE box shows the I/O rate of the system partition, like the disks page does
        def drive_sub(r: usage.Rates) -> bytes:
            return pages.overview(1024, 768, snap, T0, r).image.crop((303, 258, 480, 292)).tobytes()
        with_rate = drive_sub(usage.Rates(cpu=12.5, disks={"nvme0n1p2": (1024, 2048)}, net=(1000, 2000)))
        without = drive_sub(usage.Rates(cpu=12.5, net=(1000, 2000)))
        self.assertNotEqual(with_rate, without)
        # the DRIVE box shows the drive's own readings, not the filesystem's fullness:
        # how full / is changes nothing inside the box
        def drive_box(h) -> bytes:
            return pages.overview(1024, 768, Snapshot(T0, h, []), T0, rates).image.crop((281, 146, 502, 336)).tobytes()
        fuller = replace(host, disks=[replace(host.disks[0], pct=95), host.disks[1]])
        self.assertEqual(drive_box(host), drive_box(fuller))
        # ...but the drive's temperature does show, next to its I/O
        no_sensor = replace(host, usage=usage.Usage(sensors=[["Te0T", 79, 105]], mem=host.usage.mem))
        self.assertNotEqual(drive_box(host), drive_box(no_sensor))
        # no rates and no sensors: the boxes degrade to -- instead of crashing
        pages.overview(1024, 768, Snapshot(T0, probe.Host(), []), T0)

    def test_metric_tabs_switch_the_graph(self):
        """The pills on a chart switch its metric, keeping the chosen time range."""
        host = probe.Host(name="x", load=(1, 1, 1), nproc=4, mem_total_kb=8 * 2**20, mem_available_kb=6 * 2**20)
        snap = Snapshot(T0, host, [])
        samples = [Sample(T0 - 60, 10, 20, 30, 40, (1.0, 2.0), 35, 25, 2), Sample(T0, 12, 22, 32, 42, (2.0, 3.0), 36, 26, 3)]
        page = metrics.cpu(1024, 768, snap, samples, usage.Rates(), T0, "cpu")
        self.assertIn("cpu:load", [t[1] for t in page.targets])
        box = next(b for b, i in page.targets if i == "cpu:temp")
        self.assertEqual(page.hit((box[0] + box[2]) / 2, (box[1] + box[3]) / 2), "cpu:temp")
        page = metrics.cpu(1024, 768, snap, samples, usage.Rates(), T0, "cpu:temp-24h")
        self.assertIn("cpu:load-24h", [t[1] for t in page.targets])  # the range survives the switch
        for draw, options in ((metrics.memory, ("mem", "swap")), (metrics.gpu, ("temp", "vram")),
                              (metrics.temperature, ("temp", "gpu"))):
            for m in options:  # every page renders every one of its metrics
                draw(1024, 768, snap, samples, T0, f"x:{m}", m)
        for m in ("io", "temp"):
            drives.system_disk(1024, 768, snap, samples, T0, None, f"system-disk:{m}", m)

    def test_sample_carries_disk_temp_vram_and_swap(self):
        from monitoad.core import _sample
        host = probe.Host(name="x", load=(2, 2, 2), nproc=4, mem_total_kb=8 * 2**20, mem_available_kb=4 * 2**20,
                          disks=[probe.Disk("/", 100, 50, 50, 50, "/dev/nvme0n1p2", "ext4")],
                          gpus=[probe.Gpu("GPU 1", "amdgpu", 50, 120, 300, 20, 2 * 2**30, 8 * 2**30)])
        host.usage = usage.Usage(sensors=[["NVMe drive", 41, 77]], mem={"SwapTotal": 100, "SwapFree": 75})
        s = _sample(T0, host)
        self.assertEqual((s.dtemp, s.vram, s.swap), (41, 25.0, 25.0))
        s = _sample(T0, probe.Host())  # nothing to read: all None, no crash
        self.assertEqual((s.dtemp, s.vram, s.swap), (None, None, None))

    def test_system_disk_page(self):
        """The system disk page shows the drive's performance, not its filesystems."""
        host = probe.Host(name="x", disks=[probe.Disk("/", 100, 72, 72, 28, "/dev/nvme0n1p2", "ext4")],
                          drives=[probe.Drive("nvme0n1", 10**12, "SSD", "nvme")])
        host.usage = usage.Usage(sensors=[["NVMe drive", 34, 77]])
        snap = Snapshot(T0, host, [])
        samples = [Sample(T0 - 60, dio=(1024.0, 2048.0)), Sample(T0, dio=(2048.0, 4096.0))]
        page = drives.system_disk(1024, 768, snap, samples, T0, {"nvme0n1p2": (1024, 2048)})
        self.assertEqual(page.image.size, (1024, 768))
        self.assertEqual(page.hit(600, 40), "system-disk-24h")  # the range tabs work
        # a drive without a sensor or rates shows placeholders, and no disk at all degrades
        host.usage = usage.Usage(sensors=[])
        drives.system_disk(800, 480, snap, samples, T0)
        drives.system_disk(1024, 768, Snapshot(T0, probe.Host(), []), [], T0)

    def test_text_stays_in_its_box(self):
        """Draw every page with very large numbers and long names, and measure each text."""
        long = "a-very-long-name-that-nobody-would-choose-but-somebody-has"
        use = usage.parse(SECTIONS, [])
        use.model, use.mhz = long, 12345
        use.mem = {"Cached": 10**9, "SwapTotal": 10**9, "SwapFree": 10**8}
        use.sensors = [[long, 120, 125], ["Te0T", 101, 100]] + [[f"Core {i}", 101, 105] for i in range(64)]
        use.fans = [[long, 12345]]
        use.fan_max = {long: 123456}
        use.groups = [usage.Group(long + str(i), 10**9, 1, 10**8) for i in range(9)]
        parts = [["sdz1", 10**15, "ext4", long, ""]]
        mounts = [probe.Disk(m, 2 * 10**12, 19 * 10**11, 100, 10**9, "/dev/mapper/" + long, "ext4") for m in ("/", "/mnt/" + long)]
        job = backups.parse(unit("nas-backup", service="Result=exit-code"))[0]
        job.name = job.about = long
        rows = [Row(long, long), Row("Photos", "123,456,789 (999.9 GB)")] * 8
        found = set()
        for load, total in ((25.05, 64), (251.37, 2048)):
            host = probe.Host(name=long, uptime_s=10**8, load=(load,) * 3, nproc=256, mem_total_kb=total * 2**20, temp_c=101,
                              disks=mounts, drives=[probe.Drive("sdz", 10**15, long, "usb", parts)], os=long, kernel=long,
                              failed=[[long, long]], usage=use, backups=[job],
                              gpus=[probe.Gpu(long, "radeon", 101, 120, 12345, 100), probe.Gpu("GPU 2", "amdgpu", 99)])  # fmt: skip
            services = [Service(m, "http://" + long, Reading(WARN, long, rows, 10**9), 12.345, True) for m in ALL]
            snap = Snapshot(T0, host, services)
            samples = [Sample(T0 - 60, 100, 100, 101, 101), Sample(T0, 100, 100, 101, 105)]
            rates = usage.Rates(100.0, [100.0] * 256, {g.name: 25600.0 for g in use.groups}, {}, (10**10, 10**10))
            tree = {"time": T0, "mounts": {m.mount: [[long, 10**12, [[long, 10**12, [[long, 10**12, []]] * 12]] * 12]] * 12 for m in mounts}}
            for size in ((1024, 768), (800, 480)):
                for n, draw in enumerate((
                    lambda: pages.overview(*size, snap, T0),
                    lambda: pages.history(*size, snap, samples, T0),
                    lambda: pages.backups(*size, snap, T0),
                    lambda: pages.system(*size, snap, T0, (10**10, 10**10)),
                    lambda: pages.detail(*size, snap, services[0], T0, [(T0 - 20, 12.3), (T0, 12.3)], [[1, 2]], 25600.0),
                    lambda: metrics.cpu(*size, snap, samples, rates, T0),
                    lambda: metrics.memory(*size, snap, samples, T0),
                    lambda: metrics.temperature(*size, snap, samples, T0),
                    lambda: metrics.gpu(*size, snap, samples, T0),
                    lambda: drives.disks(*size, snap, {}, T0),
                    lambda: drives.system_disk(*size, snap, samples, T0, {"mapper/" + long: (10**9, 10**9)}),
                    lambda: drives.drive(*size, snap, "disk:" + mounts[1].mount, tree, {}, T0),
                    lambda: drives.drive(*size, snap, "drive:sdz", tree, {}, T0),
                )):  # fmt: skip
                    found |= {f"page {n}: {b}" for b in self.measure(draw)}
            for s in (Snapshot(T0, host, services, long), Snapshot(T0, probe.Host(), [], long), Snapshot(T0, probe.Host(), [])):
                for n, draw in enumerate((
                    lambda: pages.overview(1024, 768, s, T0 + 500), lambda: pages.history(1024, 768, s, [], T0),
                    lambda: pages.backups(1024, 768, s, T0), lambda: pages.system(1024, 768, s, T0),
                    lambda: metrics.cpu(1024, 768, s, [], usage.Rates(), T0), lambda: metrics.memory(1024, 768, s, [], T0),
                    lambda: metrics.temperature(1024, 768, s, [], T0), lambda: metrics.gpu(1024, 768, s, [], T0),
                    lambda: drives.disks(1024, 768, s, {}, T0),
                    lambda: drives.system_disk(1024, 768, s, [], T0),
                    lambda: drives.drive(1024, 768, s, "disk:/", None, {}, T0), lambda: pages.message(1024, 768, long, long),
                )):  # fmt: skip
                    found |= {f"empty page {n}: {b}" for b in self.measure(draw)}
        self.assertEqual(sorted(found), [])

    def measure(self, draw):
        cards, texts, bad = [], [], []
        card, text = pages.Canvas.card, pages.Canvas.text

        def note_card(c, x, y, w, h, *a, **k):
            if h > 40:
                cards.append((x, y, x + w, y + h))
            return card(c, x, y, w, h, *a, **k)

        def note_text(c, x, y, s, px, fill=pages.TXT, bold=False, right=False, max_w=None):
            w = text(c, x, y, s, px, fill, bold, right, max_w)
            texts.append((x - w if right else x, y, x if right else x + w, s, right))
            return w

        with mock.patch.object(pages.Canvas, "card", note_card), mock.patch.object(pages.Canvas, "text", note_text):
            page = draw()
        page_w = page.image.width / min(page.image.width / 1024, page.image.height / 768)
        for x0, y, x1, s, right in texts:
            anchor = x1 if right else x0
            around = [b for b in cards if b[0] <= anchor <= b[2] and b[1] <= y <= b[3]]
            if around:
                box = min(around, key=lambda b: (b[2] - b[0]) * (b[3] - b[1]))
                if not (box[0] <= x0 and x1 <= box[2] + 0.5 and y + 12 <= box[3]):
                    bad.append(f"{s[:40]!r} at {x0:.0f} to {x1:.0f}, {y:.0f} leaves {[round(v) for v in box]}")
            elif x0 < 0 or x1 > page_w:
                bad.append(f"{s[:40]!r} leaves the screen")
        for i, a in enumerate(texts):
            for b in texts[i + 1 :]:
                if abs(a[1] - b[1]) < 10 and a[3] and b[3]:
                    if a[2] > b[0] + 1 and b[2] > a[0] + 1:
                        bad.append(f"{a[3][:40]!r} and {b[3][:40]!r} overlap at {a[1]:.0f}")
        return bad

    def test_disk_page_with_none_or_many(self):
        from monitoad.core import Snapshot

        for n in (0, 1, 30):
            host = probe.Host(disks=[probe.Disk(f"/mnt/{i}", 100, 50, 50) for i in range(n)])
            page = drives.disks(800, 480, Snapshot(1, host, []), {"/mnt/0": (1, 10**7)}, 1)
            self.assertEqual(page.hit(5, 5), "overview")

    def test_history_with_gaps_or_nothing(self):
        from monitoad.core import Sample, Snapshot

        snap = Snapshot(1, probe.Host(), [])
        for samples in ([], [Sample(100.0)], [Sample(100.0, 5, 5, None), Sample(120.0), Sample(140.0, 900, 5, 50)]):
            self.assertEqual(pages.history(1024, 768, snap, samples, 200.0).image.size, (1024, 768))

    def test_padded_stride(self):
        data = Image.new("RGB", (10, 2), (1, 2, 3)).tobytes("raw", "BGRX", 64)
        self.assertEqual((len(data), data[64:67]), (128, b"\x03\x02\x01"))


class Config(unittest.TestCase):
    def load(self, text):
        with tempfile.NamedTemporaryFile("w", suffix=".toml") as f:
            f.write(text)
            f.flush()
            return config.load(f.name)

    def test_example_is_valid(self):
        cfg = config.load(str(Path(__file__).parent.parent / "examples" / "config.toml"))
        self.assertEqual(cfg.host, "dashboard@server.example")

    def test_rejects_mistakes(self):
        for text in ("[server]\nhots='x'", "[server]\ninterval='20'", "[server]\nhost='-oProxyCommand=x'", "[x]\na=1",
                     "[display]\nnight='23-7'", "[display]\nnight='sunset-07:00'", "[display]\nlocation=[91, 0]", "[display]\nnight_brightness=101", "[server]\nbackup_names={a=1}"):  # fmt: skip
            with self.assertRaises(config.ConfigError):
                self.load(text)


class Groups(unittest.TestCase):
    """Own services made of systemd units."""

    def group(self, url=""):
        return groups.Group("game", config.GroupConfig("Game server", ["xvfb", "sunshine.service"], url))

    def units(self, xvfb="active", sunshine="active", sub="running", restarts="0"):
        text = (f"Id=xvfb.service\nLoadState=loaded\nActiveState={xvfb}\nSubState={sub}\nNRestarts=0\n\n"
                f"Id=sunshine.service\nLoadState=loaded\nActiveState={sunshine}\nSubState={sub}\nNRestarts={restarts}\n")  # fmt: skip
        return probe.parse_units(text)

    def test_config(self):
        text = '[groups.game]\nname = "Game server"\nunits = ["xvfb", "sunshine.service"]\nurl = "https://127.0.0.1:47990/"\n'
        cfg = Config.load(self, text)
        self.assertEqual(cfg.groups["game"].units, ["xvfb", "sunshine.service"])
        for bad in ('[groups.Game]\nunits=["a"]', "[groups.a]\nunits=[]", '[groups.a]\nunits=["a b"]',
                    '[groups.a]\nunits=["a"]\nurl="file:///etc"', '[groups.a]\nunits=["a"]\nport=1'):  # fmt: skip
            with self.assertRaises(config.ConfigError, msg=bad):
                Config.load(self, bad)

    def test_states(self):
        g = self.group()
        self.assertEqual(g.units, ["xvfb.service", "sunshine.service"])
        self.assertEqual(g.reading(self.units(), None, {}).state, UP)
        one = g.reading(self.units(sunshine="inactive"), None, {})
        self.assertEqual((one.state, one.summary), (WARN, "sunshine stopped"))
        self.assertEqual(g.reading(self.units("inactive", "failed"), None, {}).state, DOWN)
        self.assertEqual(g.reading({}, None, {}).summary, "stopped")
        gone = probe.parse_units("Id=xvfb.service\nLoadState=not-found\nActiveState=inactive\n")
        self.assertIn(Row("xvfb", "not installed", DOWN), g.reading(gone, None, {}).rows)
        self.assertEqual(g.reading(self.units(sunshine="activating", sub="auto-restart"), None, {}).summary, "sunshine restarting")

    def test_optional_units(self):
        text = '[groups.game]\nunits = ["xvfb", "sunshine"]\noptional = ["es-de", "esde-watchdog.service"]\n'
        g = groups.Group("game", Config.load(self, text).groups["game"])
        self.assertEqual(g.optional, ["es-de.service", "esde-watchdog.service"])
        with self.assertRaises(config.ConfigError):
            Config.load(self, '[groups.a]\nunits=["a"]\noptional="b"')
        state = "Id=es-de.service\nLoadState=loaded\nActiveState={0}\nSubState={0}\nNRestarts=0\n"
        failed = probe.parse_units(state.format("failed"))
        both = {**self.units(), **failed}  # esde-watchdog is not installed at all
        ok = g.reading(both, None, {})
        self.assertEqual((ok.state, ok.summary), (UP, "running"))
        self.assertIn(Row("es-de", "off"), ok.rows)
        self.assertIn(Row("esde-watchdog", "off"), ok.rows)
        on = probe.parse_units(state.format("active"))
        self.assertIn(Row("es-de", "running", UP), g.reading({**self.units(), **on}, None, {}).rows)
        seen = {}
        for i, n in enumerate((1, 2, 3, 4)):
            seen = groups.track_restarts(seen, {"es-de.service": {"NRestarts": str(n)}}, T0 + 60 * i)
        loop = g.reading({**self.units(), **on}, None, seen)
        self.assertEqual((loop.state, loop.summary), (WARN, "es-de restarting"))
        self.assertEqual(g.reading(failed, None, {}).summary, "stopped")  # the required units decide that

    def test_web_port(self):
        g = self.group("https://127.0.0.1:47990/")
        self.assertTrue(g.signature.insecure)
        self.assertFalse(self.group("https://example.org/").signature.insecure)
        self.assertEqual(g.reading(self.units(), probe.Response(401), {}).state, UP)  # any answer counts
        silent = g.reading(self.units(), probe.Response(), {})
        self.assertEqual((silent.state, silent.summary), (WARN, "web port silent"))

    def test_restart_loop(self):
        g, seen = self.group(), {}
        for i, n in enumerate((10, 11, 12, 13)):
            seen = groups.track_restarts(seen, self.units(restarts=str(n)), T0 + 60 * i)
        loop = g.reading(self.units(restarts="13"), None, seen)
        self.assertEqual((loop.state, loop.summary), (WARN, "sunshine restarting"))
        self.assertIn(Row("Restarts since boot", "13"), loop.rows)
        later = groups.track_restarts(seen, self.units(restarts="13"), T0 + 3600)
        self.assertEqual(g.reading(self.units(restarts="13"), None, later).state, UP)

    def test_script_and_collector(self):
        script = probe.Script()
        script.units(["xvfb.service", "a;b", "-x"])
        self.assertIn("-- xvfb.service -x", script.text())
        self.assertNotIn("a;b", script.text())
        script.http("g web", "https://127.0.0.1:1/", probe.Request("/", insecure=True))
        self.assertIn("\ninsecure\n", script.text())
        s = Service(self.group(), None, self.group().reading(self.units(), None, {}))
        _, back = collect.loads(collect.dumps(probe.Host(), [s]))
        self.assertEqual((back[0].module.id, back[0].module.name, back[0].reading.state), ("group-game", "Game server", UP))


if __name__ == "__main__":
    unittest.main()
