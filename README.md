# monitoad

A small dashboard for a Linux server, drawn straight on a screen you already have.
Point it at a server over SSH. It finds the services running there and shows their state.

![Overview page with sample data](docs/overview.png)

*Sample data. Tap a service for its [detail page](docs/detail.png), a number for its own page
([CPU](docs/cpu.png), [memory](docs/memory.png), [disks](docs/disks.png) and [each drive](docs/drive.png),
[temperature](docs/temperature.png)), the backup line for [backups](docs/backups.png), or the top
for the [system](docs/system.png) and [history](docs/history.png) pages.
The top turns [red](docs/problem.png) when something is wrong.*

**Status: early.** Detection and up/down status work against one real server running Immich,
Paperless-ngx and Syncthing. Counts with an API key are confirmed for all three, on that same server. The only display tested is an iPad 2 (2011, 468 MB of RAM) booted into
Linux: drawing a page takes about 0.1 seconds there, and touch works.

## What it does

- **Finds services by itself.** It lists the server's listening ports and recognises each
  service by its answer, not by container labels or a config file. No login is needed.
- **Installs nothing on the server.** It needs an SSH login and `curl` there. An optional
  [collector](docs/COLLECTOR.md) keeps the API keys off the display.
- **Watches your backups.** It finds systemd timers named like a backup and shows when each last
  ran. One that failed, was skipped or is overdue turns the top of the screen red.
- **Shows what uses the machine.** Memory and processor time for each service or container, every
  sensor, disk speeds, and failed system services. No root or Docker access is needed.
- **Shows what fills a drive.** Three levels of folders with their sizes, if you allow the collector's
  [daily job](docs/COLLECTOR.md#folder-sizes). Drives that are connected but not mounted are listed too.
- **Remembers.** Graphs go back 7 days. Daily disk use is kept for 400 days and gives an estimate of when a
  disk is full.
- **Needs no browser, X or Wayland.** It writes to `/dev/fb0` and reads taps from
  `/dev/input`. It uses Python and Pillow, and about 30 MB of memory.
- **Dims in two steps**, evening and night, at fixed times or following the sun, if the screen has a backlight Linux can control. A tap wakes it.
- **Is modular.** One service is one Python file of about 50 lines. See
  [docs/MODULES.md](docs/MODULES.md).

## What it does not do

- It knows three services so far. If you have a browser on the display,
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

## Try it

You need Python 3.11+, Pillow and the DejaVu fonts. From a checkout:

```sh
export PYTHONPATH=src
python3 -m monitoad detect         # what is running on this machine?
python3 -m monitoad png out.png    # draw the dashboard to a file
sudo -E python3 -m monitoad run    # show it on the framebuffer
```

For a remote server, copy [examples/config.toml](examples/config.toml) to
`~/.config/monitoad/config.toml` and set `host`. SSH must already work without a
prompt, and the host key must already be known: connect once by hand first.

To try changes on a display while you work, use [contrib/push.sh](contrib/push.sh).
Service files for systemd and OpenRC are in [contrib/](contrib/).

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

## License

MIT
