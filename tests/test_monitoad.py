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

from monitoad import backups, collect, config, night, probe, touch, update
from monitoad.core import Monitor, Snapshot, problems
from monitoad.modules import DOWN, UP, WARN
from monitoad.ui import pages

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
        self.assertEqual(probe._parse_df(text), [probe.Disk("/mnt/my disk", 100, 50, 50, 50, "/dev/sda1")])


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
        self.assertIsNone(page.hit(100, 50))

    def test_one_missed_refresh_raises_no_banner(self):
        snap = Snapshot(T0, probe.Host(), [], "timed out")
        self.assertEqual(problems(snap, T0 + 30), [])
        self.assertEqual(len(problems(snap, T0 + 120)), 1)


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
        self.assertEqual(page.hit(100, 120), "history")
        self.assertEqual(page.hit(450, 120), "disks")
        self.assertEqual(page.hit(700, 120), "history")
        self.assertEqual(page.hit(600, 350), "disks")

    def test_disk_page_with_none_or_many(self):
        from monitoad.core import Snapshot

        for n in (0, 1, 30):
            host = probe.Host(disks=[probe.Disk(f"/mnt/{i}", 100, 50, 50) for i in range(n)])
            page = pages.disks(800, 480, Snapshot(1, host, []), {"/mnt/0": (1, 10**7)}, 1)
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


if __name__ == "__main__":
    unittest.main()
