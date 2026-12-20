# Keeping the API keys on the server

By default the display holds the API keys and an SSH login that can run any command its
account can. If the display could be lost or shared, use the collector instead.

`monitoad-collect` is one file on the server. It reads the keys there and prints the numbers
the dashboard shows. The display's SSH login can run it and nothing else.

| | Default | Collector |
|---|---|---|
| Installed on the server | Nothing | One file, one account, one config folder |
| API keys are on | The display | The server |
| A stolen display can | Run commands as the SSH account, use the keys | Read the dashboard's numbers, their history and monitoad's own code, from your network only |

## Set it up

You need Python 3.11+ and curl on the server.

1. On your computer, run `contrib/build-collector.sh`. It makes `dist/monitoad-collect`.
2. Make a new SSH key for the display: `ssh-keygen -t ed25519 -N '' -f display`
3. Put `monitoad-collect`, `contrib/install-collector.sh`, `display.pub`, one file per API
   key (`immich.key`, `paperless.key`, `syncthing.key`) and any `.toml` file with `[groups.*]`
   tables in one folder and copy it to the server.
4. Run as root on the server, with your own network and a free user id:
   `sh install-collector.sh 192.0.2.0/24 5900`
   It prints the services it found and how to remove everything.
5. On the display, set this in the config and remove the `[services]` tables with keys:

```toml
[server]
host = "monitoad@server.example"
collector = true
ssh_options = ["-i", "/etc/monitoad/display"]
```

To name the backup timers to watch, add a line such as `backup_timers = ["nas-backup.timer"]`
under `[server]` in `/etc/monitoad/collector.toml`. Unit groups — your own services made of
systemd units, as in [examples/config.toml](../examples/config.toml) — go in a `.toml` file next
to the installer, for example `game-server.toml` holding a `[groups.game-server]` table. Every
run imports those tables, and one replaces the same table kept in `/etc/monitoad/collector.toml`;
a table no file defines is kept, so to remove a group, delete its table there too. Each file is
checked with the collector before anything changes, and only its `[groups.*]` tables are
imported. An update keeps the `backup_timers` line and the group tables, and nothing else.

## History

The collector keeps the history in `/var/lib/monitoad/state/services.history`, well under 1 MB. Without a
collector, the display keeps it next to its own state file.

## Folder sizes

Add the word `folders` to the install command to fill the page of each drive:
`sh install-collector.sh 192.0.2.0/24 5900 folders`

A systemd timer then measures three levels of folders on every mounted drive, once a day at 07:00
with low priority. Only root can see every folder, so this one job runs as root. It has no
network access and no right to change other accounts' files. Network drives are skipped.

The display, and anyone who takes it, can then read the names of those folders, such as the
folders in each home folder on the system disk. Later updates keep the job without the extra word.

## Let displays update themselves

`monitoad-collect` holds all of monitoad. With `self_update = true` under `[server]`, a display
fetches that file at start and every 15 minutes, checks that it starts with the display's own
config, and runs it. You then update every display by updating the server.

- The version installed on the display stays there. It takes over when the server is away at
  start, or when the fetched version does not start or crashes within a minute.
- It cannot notice a version that runs but hangs or shows nonsense.
- The display runs whatever the server sends, with the rights monitoad has there (often root).
  Whoever is root on the server therefore controls the display, so it is off by default.

## Update

Run the installer again to update the collector. If the two sides no longer match, the
display says that the collector has a different version.
