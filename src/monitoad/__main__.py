"""Command line: `monitoad run`, `monitoad detect`, `monitoad png FILE`."""

from __future__ import annotations

import argparse
import select
import signal
import sys
import threading
import time
from pathlib import Path

from . import __version__, config, night, transport, update
from .core import Monitor
from .ui import drives, metrics, pages

RESCAN_S = 900


class App:
    """The screen loop. Fetching runs in a thread so taps answer at once."""

    def __init__(self, cfg: config.Config, verbose: bool = False, config_path: str | None = None) -> None:
        self.cfg = cfg
        self.verbose = verbose
        self.mon = Monitor(cfg)
        self.page_id = "overview"
        self.problem = "looking for services"
        self.ready = False
        self.changed = threading.Event()
        self.updater = update.Updater(cfg, config_path) if cfg.collector and cfg.self_update else None
        self.new_app: Path | None = None

    def fetch_forever(self) -> None:
        next_scan = next_update = 0.0
        while self.new_app is None:
            try:
                if time.monotonic() >= next_scan:
                    self.mon.detect()
                    next_scan = time.monotonic() + RESCAN_S
                self.mon.refresh()
                self.ready = self.ready or not self.mon.last.error
                self.problem = self.mon.last.error
            except (transport.TransportError, config.ConfigError) as e:
                self.problem = self.mon.last.error = str(e)
            self.changed.set()
            # Separate from the reading above, which fails when the versions no longer match.
            if self.updater and time.monotonic() >= next_update:
                try:
                    self.new_app = self.updater.fetch()
                    next_update = time.monotonic() + update.CHECK_S
                except (transport.TransportError, OSError) as e:
                    print(f"monitoad: no update: {e}", file=sys.stderr)
                self.changed.set()
            time.sleep(self.cfg.interval)

    def draw(self, width: int, height: int) -> pages.Page:
        snap = self.mon.last
        if not self.ready:
            return pages.message(width, height, "Connecting to server", self.problem)
        if self.page_id.startswith(("disk:", "drive:")):
            return drives.drive(width, height, snap, self.page_id, self.mon.folders, self.mon.disk_start, self.mon.now(),
                                self.mon.long["disks"], self.mon.rates.disks)  # fmt: skip
        base, seconds = pages.split_range(self.page_id)
        page, _, metric = base.partition(":")
        now = self.mon.now()
        if page == "history":
            return pages.history(width, height, snap, self.mon.samples(seconds), now, self.page_id)
        if page == "cpu":
            return metrics.cpu(width, height, snap, self.mon.samples(seconds), self.mon.rates, now, self.page_id, metric)
        if page == "memory":
            return metrics.memory(width, height, snap, self.mon.samples(seconds), now, self.page_id, metric)
        if page == "temperature":
            return metrics.temperature(width, height, snap, self.mon.samples(seconds), now, self.page_id, metric)
        if page == "gpu":
            return metrics.gpu(width, height, snap, self.mon.samples(seconds), now, self.page_id, metric)
        if page == "system-disk":
            return drives.system_disk(width, height, snap, self.mon.samples(seconds), now,
                                      self.mon.rates.disks, self.page_id, metric)
        if self.page_id == "system":
            return pages.system(width, height, snap, now, self.mon.rates.net)
        if self.page_id == "disks":
            return drives.disks(width, height, snap, self.mon.disk_start, self.mon.now(), self.mon.long["disks"], self.mon.rates.disks)
        if self.page_id == "backups":
            return pages.backups(width, height, snap, self.mon.now())
        for s in snap.services:
            if s.module.id == self.page_id:
                return pages.detail(
                    width, height, snap, s, now, list(self.mon.answers.get(s.module.id, ())),
                    self.mon.long["counts"].get(s.module.id), self.mon.rates.groups.get(s.module.name),
                )  # fmt: skip
        return pages.overview(width, height, snap, self.mon.now(), self.mon.rates)

    def stop(self, *_) -> None:
        if self.updater:
            self.updater.proven()  # stopped on purpose, so not a crash
        sys.exit(0)

    def dimmer(self) -> night.Dimmer | None:
        steps = self.cfg.dim_steps()
        if not steps:
            return None
        try:
            if dev := night.find():
                return night.Dimmer(dev, steps)
            reason = "no backlight found"
        except (OSError, ValueError) as e:
            reason = str(e)
        print(f"no night dimming: {reason}", file=sys.stderr)
        return None

    def run(self) -> None:
        from .display import Framebuffer
        from .touch import Touch, find

        fb = Framebuffer(self.cfg.framebuffer, self.cfg.take_console)
        dev = find() if self.cfg.touch_device == "auto" else self.cfg.touch_device
        touch = Touch(dev) if dev and dev != "none" else None
        dimmer = self.dimmer()
        print(f"screen {fb.width}x{fb.height}, touch {dev or 'not found'}", file=sys.stderr)
        signal.signal(signal.SIGTERM, self.stop)
        threading.Thread(target=self.fetch_forever, daemon=True).start()
        started = time.monotonic()
        try:
            while self.new_app is None:
                self.changed.clear()
                page = self.draw(fb.width, fb.height)
                fb.show(page.image)
                minute = int(self.mon.now() // 60)
                if self.updater and time.monotonic() - started > update.PROVEN_S:
                    self.updater.proven()
                while not self.changed.is_set() and int(self.mon.now() // 60) == minute:
                    if dimmer and self.ready:  # before that our clock may be wrong
                        dimmer.update(self.mon.now())
                    if touch is None:
                        self.changed.wait(1)
                        continue
                    if not select.select([touch.fd], [], [], 0.5)[0]:
                        continue
                    for x, y in touch.taps():
                        if dimmer and dimmer.tap():
                            continue  # this tap only woke the screen
                        target = page.hit(x * fb.width, y * fb.height)
                        if self.verbose:
                            print(f"tap {x * fb.width:.0f},{y * fb.height:.0f} -> {target}", file=sys.stderr, flush=True)
                        if target:
                            self.page_id = target
                            self.changed.set()
        finally:
            if dimmer:
                dimmer.close()
            fb.close()
        self.updater.start(self.new_app)


def _size(text: str) -> tuple[int, int]:
    w, _, h = text.partition("x")
    return int(w), int(h)


def main() -> int:
    ap = argparse.ArgumentParser(prog="monitoad", description=__doc__)
    ap.add_argument("--version", action="version", version=__version__)
    ap.add_argument("-c", "--config", help="default: ~/.config/monitoad/config.toml")
    ap.add_argument("-v", "--verbose", action="store_true", help="log every tap, to check a touchscreen")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("run", help="show the dashboard on the framebuffer")
    sub.add_parser("detect", help="print the services found, then exit")
    png = sub.add_parser("png", help="draw one page to a PNG file")
    png.add_argument("file")
    png.add_argument("--page", default="overview", help="overview, cpu, memory, gpu, disks, disk:/, temperature, history, backups, system or a module id; -24h or -7d for longer graphs")
    png.add_argument("--size", type=_size, default=(1024, 768), metavar="WxH")
    args = ap.parse_args()
    try:
        app = App(config.load(args.config), args.verbose, args.config)
        if args.cmd == "run":
            app.run()
            return 0
        found = app.mon.detect()
        if args.cmd == "detect":
            for mid, url in found.items():
                print(f"{mid}\t{url}")
            if not found:
                print("no known service found", file=sys.stderr)
            return 0
        if app.mon.refresh().error or (not time.sleep(2) and app.mon.refresh().error):  # speeds need two readings
            raise transport.TransportError(app.mon.last.error)
        app.ready, app.page_id = True, args.page
        app.draw(*args.size).image.save(args.file)
        return 0
    except (config.ConfigError, transport.TransportError, OSError) as e:
        print(f"monitoad: {e}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    sys.exit(main())
