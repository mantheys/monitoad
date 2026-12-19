"""Let a display run the version of monitoad that its server carries.

monitoad-collect is one file that holds all of monitoad. A display with self_update fetches
that file over its collector login, checks it and starts it. The installed version stays as
it is and takes over again when the fetched one crashes.
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

from . import transport
from .config import Config

CHECK_S = 900
PROVEN_S = 60  # a fetched version that runs this long is good
COMMAND = "app"  # the one word monitoad-collect listens to
_ENV = "MONITOAD_APP"
_TRY = """
import sys
import monitoad
if not monitoad.__file__.startswith(sys.argv[2] + "/"):
    sys.exit(f"not a monitoad file; Python found the one in {monitoad.__file__}")
from monitoad import __main__, config, display, touch
from monitoad.ui import drives, metrics, pages
config.load(sys.argv[1] or None)
pages.message(320, 240, "a", "b")
"""


def own_file() -> Path | None:
    """The single file this code runs from, or None for a normal folder."""
    path = Path(__file__).parents[1]
    return path if path.is_file() else None


def _id(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


class Updater:
    def __init__(self, cfg: Config, config_path: str | None) -> None:
        self.cfg, self.config_path = cfg, config_path
        self.running = os.environ.get(_ENV, "")  # "" for the installed version
        state = Path(cfg.state_file).expanduser()
        self.folder, self.note = state.parent, state.with_suffix(".update")
        self.trying, self.bad = "", []
        try:
            old = json.loads(self.note.read_text())
            self.trying, self.bad = str(old["trying"]), [str(b) for b in old["bad"]]
        except (OSError, ValueError, TypeError, KeyError):
            pass
        if not self.running and self.trying:  # it never came as far as proven() or stopped()
            print(f"monitoad: version {self.trying[:12]} from the server crashed, not using it", file=sys.stderr)
            self.bad.append(self.trying)
            self._save("")

    def _save(self, trying: str) -> None:
        self.trying = trying
        self.folder.mkdir(parents=True, exist_ok=True)
        self.note.write_text(json.dumps({"trying": trying, "bad": self.bad[-20:]}))

    def proven(self) -> None:
        """The fetched version works, or was stopped on purpose."""
        if self.running and self.trying == self.running:
            self._save("")

    def fetch(self) -> Path | None:
        """Get the server's version. None if there is nothing new that works."""
        try:
            data = base64.b64decode(transport.run(self.cfg, "", 60, COMMAND).strip(), validate=True)
        except ValueError:
            return None  # a collector from before self_update prints its readings instead
        new = _id(data)
        if not data or new == self.running or new in self.bad:
            return None
        self.folder.mkdir(parents=True, exist_ok=True)
        fd, name = tempfile.mkstemp(dir=self.folder, prefix="monitoad-new-")  # readable by us only
        with os.fdopen(fd, "wb") as f:
            f.write(data)
        path = self.folder / "monitoad-app"
        if problem := self._problem(name):
            os.unlink(name)
            self.bad.append(new)
            self._save("")
            print(f"monitoad: version {new[:12]} from the server does not start: {problem}", file=sys.stderr)
            return None
        os.replace(name, path)
        return path

    def _env(self, path: str) -> dict[str, str]:
        # PYTHONSAFEPATH: the current folder may hold the installed version.
        return {**os.environ, "PYTHONPATH": path, "PYTHONSAFEPATH": "1"}

    def _problem(self, path: str) -> str:
        """Why this file cannot run here with our config, or ""."""
        cmd = [sys.executable, "-c", _TRY, self.config_path or "", path]
        try:
            p = subprocess.run(cmd, env=self._env(path), capture_output=True, timeout=120)
        except (OSError, subprocess.TimeoutExpired) as e:
            return str(e)
        lines = p.stderr.decode(errors="replace").strip().splitlines()
        return "" if p.returncode == 0 else lines[-1] if lines else f"exit code {p.returncode}"

    def start(self, path: Path) -> None:
        """Replace this process with the fetched version."""
        new = _id(path.read_bytes())
        self._save(new)
        print(f"monitoad: starting version {new[:12]} from the server", file=sys.stderr, flush=True)
        os.execve(sys.executable, ["python3", "-m", "monitoad", *sys.argv[1:]], {**self._env(str(path)), _ENV: new})
