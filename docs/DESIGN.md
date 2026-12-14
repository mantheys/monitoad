# Design

## How data flows

1. **Detect**, at startup and every 15 minutes. One script over SSH lists listening ports.
   Each module's signature request goes to its default ports first. For modules still
   missing, every other port is tried once per start.
2. **Refresh**, every 20 seconds. One script reads host metrics from `/proc` and `/sys` and
   makes every module's HTTP requests with `curl` on the server.
3. **Remember.** Five-minute averages and one disk reading a day go to one small file, on the
   server with the collector, else on the display. It is written every five minutes.
4. **Draw.** Pillow draws the current page, and the raw pixels go to the framebuffer.

## Decisions

| Question | Choice | Why | Cost |
|---|---|---|---|
| How data reaches the display | SSH and a script on stdin | Nothing to install, no new open port, and services bound to localhost work | An SSH key lives on the display; the server needs `curl` |
| How to detect | Listening ports and HTTP answers | Works for containers and plain packages, without root or the Docker socket | Cannot see a service that is stopped |
| Stopped services | Remember found ones in a state file; `expect = true` in the config | A silent gap would be the worst failure for a status screen | The state file is lost on RAM-only systems, so use `expect` there |
| Modules | Python classes in the repository | Easy to review and test | No third-party plugins without a change here |
| Config | One optional TOML file | Python reads it without a dependency | |

An HTTP agent on the server was the main alternative. It would keep the SSH key and the API
keys off the display, which is safer, but each server would need an install, updates
and an open port.

The optional [collector](COLLECTOR.md) gets most of that safety over the same SSH port: a login
that can only run one program, which reads the keys on the server and prints the results.
