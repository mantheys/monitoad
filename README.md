# monitoad

A small dashboard for a Linux server, drawn straight on a screen you already have.
Point it at a server over SSH. It finds the services running there and shows their state.

![Overview page with sample data](docs/overview.png)

*Sample data. Tap a service for its [detail page](docs/detail.png), a number for its own page
([CPU](docs/cpu.png), [memory](docs/memory.png), [GPU](docs/gpu.png) when the server has [a graphics card](docs/overview-gpu.png), [disks](docs/disks.png) and [each drive](docs/drive.png),
[temperature](docs/temperature.png)), the backup line for [backups](docs/backups.png), or the top
for the [system](docs/system.png) and [history](docs/history.png) pages.
The top turns [red](docs/problem.png) when something is wrong.*

It is for anyone who runs services like Immich, Paperless-ngx or Syncthing at home and has an old
screen lying around: a Raspberry Pi with a small display, an old laptop, or a tablet that boots Linux.
The screen becomes a wall monitor for the server, with no browser and almost no memory needed.

**Status: young, and used every day on one setup.** It is tested against one server running Immich,
Paperless-ngx and Syncthing, and on one display, an iPad 2 (2011, 468 MB of RAM) booted into Linux. Drawing
a page takes about 0.1 seconds there. Reports from other hardware are very welcome, see
[CONTRIBUTING.md](CONTRIBUTING.md).

## What it does

- **Finds services by itself.** It lists the server's listening ports and recognises each
  service by its answer, not by container labels or a config file. No login is needed.
- **Installs nothing on the server.** It needs an SSH login and `curl` there. An optional
  [collector](docs/COLLECTOR.md) keeps the API keys off the display.
- **Watches your backups.** It finds systemd timers named like a backup and shows when each last
  ran. One that failed, was skipped or is overdue turns the top of the screen red.
- **Watches graphics cards**, if the server has one: temperature, clock and fan, with 7 days of history.
  This works with the drivers that report through hwmon: amdgpu, radeon, i915, xe and nouveau. NVIDIA's own
  driver does not, so those cards are not shown.
- **Shows what uses the machine.** Memory and processor time for each service or container, every
  sensor, disk speeds, and failed system services. No root or Docker access is needed.
- **Shows what fills a drive.** Three levels of folders with their sizes, if you allow the collector's
  [daily job](docs/COLLECTOR.md#folder-sizes). Drives that are connected but not mounted are listed too.
- **Remembers.** Graphs go back 7 days. Daily disk use is kept for 400 days and gives an estimate of when a
  disk is full.
- **Needs no browser, X or Wayland.** It writes to `/dev/fb0` and reads taps from
  `/dev/input`. It uses Python and Pillow, and about 30 MB of memory.
- **Dims in two steps**, evening and night, at fixed times or following the sun, if the screen has a backlight Linux can control. A tap wakes it.
- **Shows your own services too.** Name a few systemd units as a group, such as a game streaming
  setup, and it is shown with the others: up when every unit runs and its web port answers, with
  stopped units and restart loops called out. See `[groups]` in [examples/config.toml](examples/config.toml).
- **Is modular.** One service is one Python file of about 50 lines. See
  [docs/MODULES.md](docs/MODULES.md).

## What it does not do

- It recognises three services by itself so far; others can be added as unit groups. If you have a browser on the display,
  [Homepage](https://github.com/gethomepage/homepage) supports far more.
- It sends no alerts. Use [Beszel](https://github.com/henrygd/beszel) for that.
- It records history only while a display is reading, so a switched-off display leaves a gap.
- Memory per service needs control groups v2 on the server, as current distributions have.
- A service that was stopped by hand and shows as failed for that reason alone is not reported.
- For Syncthing it reads the overall sync state, not the errors of single folders.
- It sees only backups started by systemd timers, not cron. "OK" means the command reported
  success, so still test restoring. It cannot tell that a timer was removed unless you list it in
  `backup_timers`, or that one is late if it has no `OnCalendar`.
- It shows one server, on 32-bit landscape framebuffers only.
- It finds plain HTTP services. For one that is only reachable through HTTPS, set its `url`.

## Quick start

You need Python 3.11 or newer and the DejaVu fonts (`fonts-dejavu-core` on Debian and Ubuntu,
`font-dejavu` on Alpine). Pillow is installed with monitoad.

**1. Try it without a screen.** On the server itself, or any Linux machine:

```sh
pip install git+https://github.com/mantheys/monitoad
monitoad detect          # which services are running here?
monitoad png out.png     # draw the dashboard to a picture
monitoad png cpu.png --page cpu
```

**2. Show it on a screen.** On the machine with the screen, check that it has a framebuffer:
`ls /dev/fb*` should list `/dev/fb0`. A desktop session draws over it, so stop that first, or boot
to a text console. Then:

```sh
sudo monitoad run
```

**3. Point it at your server.** Create an account on the server for the dashboard, for example
`dashboard`, and give the display an SSH key for it. Connect once by hand, so the host key is known.
Then copy [examples/config.toml](examples/config.toml) to `~/.config/monitoad/config.toml`
(or `/etc/monitoad/config.toml` when it runs as a service) and set `host`.

**4. Start it with the machine.** Service files for systemd and OpenRC are in [contrib/](contrib/).

**5. Optional, recommended:** install the [collector](docs/COLLECTOR.md) on the server. Then API keys
stay on the server, the display's login can run only one read-only program, and you get history graphs,
folder sizes and updates of the display from the server.

### Which screens work

| Works | Does not work yet |
|---|---|
| Any Linux framebuffer with 32-bit colour, in landscape | 16-bit colour, as many small SPI screens for the Raspberry Pi use |
| Raspberry Pi with an HDMI or DSI screen | Portrait screens |
| Old laptops, with the desktop stopped | Screens without a framebuffer, only DRM (`ls /dev/dri`) |
| Tablets and phones that boot mainline Linux | Android or iOS as they come; use a browser dashboard there |

Pages are laid out for 1024x768 and scale to other sizes. At 800x480 the smallest text gets hard to read.
Touch is optional: without it, the overview stays
on screen.

To work on monitoad from a checkout, see [CONTRIBUTING.md](CONTRIBUTING.md). To try changes on a display
while you work, use [contrib/push.sh](contrib/push.sh).

## API keys

Without keys you see up or down, and the version where the service tells. A key adds
counts and health. Put each key in its own file and name it in `api_key_file`.

| Service | Key to use |
|---|---|
| Immich | An admin's key with only `server.statistics` and `server.storage` |
| Paperless-ngx 3 | Token of a separate user with only View on GlobalStatistics, SystemMonitoring and UISettings |
| Syncthing | Its only API key, which **can also change settings** |

## Security

- Use a separate, unprivileged account on the server. monitoad only runs read commands,
  but the SSH key could run anything that account can.
- monitoad checks SSH host keys and has no option to skip that.
- Keys travel inside the SSH connection and stay out of the server's process list.
- Anyone who takes the display has its SSH key and API keys. To keep the keys on the server and
  limit that login to one command, use the [collector](docs/COLLECTOR.md).

With `self_update = true`, whoever is root on the server can run code on the display. It is off by
default. See [SECURITY.md](SECURITY.md), also to report a problem privately.

## Contributing

New services, other screens and reports from your hardware are all welcome. See
[CONTRIBUTING.md](CONTRIBUTING.md) and [docs/MODULES.md](docs/MODULES.md).

## License

MIT, see [LICENSE](LICENSE).
