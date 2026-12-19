# Security

Please report a security problem privately, through GitHub's "Report a vulnerability" button on the
Security tab, not in a public issue. You should get an answer within a week.

## What monitoad protects

- **The server.** The display logs in over SSH. With the [collector](docs/COLLECTOR.md), that login can run
  one program, which only reads, from the network you name.
- **API keys.** With the collector, keys stay on the server. Without it, they are on the display.

## What it does not protect

- Anyone who holds the display can read what the dashboard shows, and with the collector also folder names
  and history. Without the collector, they also have its SSH key and API keys.
- With `self_update = true`, the display runs the program the server hands out, with the rights monitoad has
  on the display. Whoever is root on the server therefore controls the display. It is off by default.
- The optional folder job runs as root on the server, without network access and without the right to change
  other accounts' files.
