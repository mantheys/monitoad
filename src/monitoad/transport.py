"""Run one POSIX shell script on the server and return what it printed.

Nothing is installed on the server. The script goes over stdin, so API keys in it
never show up in the server's process list.
"""

from __future__ import annotations

import os
import subprocess

from .config import Config


class TransportError(Exception):
    pass


def _command(cfg: Config, command: str) -> list[str]:
    if cfg.host == "local":
        return ["sh", "-s"]
    runtime = os.environ.get("XDG_RUNTIME_DIR") or os.path.expanduser("~/.ssh")
    return [
        "ssh", "-T",
        "-o", "BatchMode=yes",
        "-o", "ConnectTimeout=8",
        # Reuse one connection: the key exchange is the slow part on old CPUs.
        "-o", "ControlMaster=auto",
        "-o", f"ControlPath={runtime}/monitoad-%C",
        "-o", "ControlPersist=120",
        *cfg.ssh_options,
        "--", cfg.host,
        # A collector login always runs monitoad-collect, which only looks for the word "app".
        *([command] if command else []),
    ]  # fmt: skip


def run(cfg: Config, script: str, timeout: float, command: str = "") -> str:
    command = command if cfg.collector else "sh -s"
    try:
        p = subprocess.run(
            _command(cfg, command), input=script.encode(), capture_output=True, timeout=timeout
        )
    except subprocess.TimeoutExpired as e:
        raise TransportError("server did not answer in time") from e
    except OSError as e:
        raise TransportError(str(e)) from e
    if p.returncode != 0:
        lines = p.stderr.decode(errors="replace").strip().splitlines()
        raise TransportError(lines[-1] if lines else f"exit code {p.returncode}")
    return p.stdout.decode(errors="replace")
