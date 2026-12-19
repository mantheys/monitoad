# Contributing

Thank you for helping. monitoad is small on purpose, so please open an issue before a large change.

## Set up

You need Python 3.11 or newer, Pillow and the DejaVu fonts. No server or screen is needed to work on it.

```sh
git clone https://github.com/mantheys/monitoad
cd monitoad
PYTHONPATH=src python3 -m unittest discover tests   # about 20 seconds
PYTHONPATH=src python3 contrib/demo.py docs          # redraws the pictures in docs/ from made-up data
PYTHONPATH=src python3 -m monitoad png out.png       # draws this machine's dashboard
```

To see a change on a real screen while you work, use `contrib/push.sh`.

## Good first contributions

- **A new service.** One file in `src/monitoad/modules/`, explained in [docs/MODULES.md](docs/MODULES.md).
  Please add fake answers for it to `tests/test_monitoad.py` and say which version of the service you tried.
- **Another kind of screen.** Only 32-bit landscape framebuffers work today. 16-bit colour, as many small
  SPI screens use, and portrait screens are both wanted. See `src/monitoad/display.py`.
- **A report from your hardware.** Which display, which server, what worked and what did not.

## Rules for changes

- Standard library and Pillow only. Every new dependency has to be installed on small, old machines.
- Nothing may change the server. monitoad only reads, and the collector's login can run nothing else.
- Show no personal data on the screen: counts and sizes, not user names, titles or file names.
- Every text must fit its box. `test_text_stays_in_its_box` draws every page with extreme values; keep it passing.
- Keep the README's "What it does not do" honest when you add or remove a limit.

## Pull requests

Run the tests, and redraw the pictures if a page changed. Describe what you tested on real hardware, if anything.
GitHub runs the tests on Python 3.11 to 3.13 for every pull request.
