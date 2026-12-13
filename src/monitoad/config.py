"""Configuration: one optional TOML file. Every key has a default except server.host."""

from __future__ import annotations

import os
import tomllib
from dataclasses import dataclass, field
from pathlib import Path

from . import backups


class ConfigError(Exception):
    pass


@dataclass
class ServiceConfig:
    url: str | None = None  # skip detection and use this address (as seen from the server)
    api_key_file: str | None = None  # file holding the key; keys never go in the config itself
    expect: bool = False  # show it as missing if it is not detected
    enabled: bool = True

    def api_key(self) -> str | None:
        if not self.api_key_file:
            return None
        try:
            key = Path(self.api_key_file).expanduser().read_text().strip()
        except OSError as e:
            raise ConfigError(f"cannot read api_key_file: {e}") from e
        if not key.isprintable() or " " in key:
            raise ConfigError(f"{self.api_key_file} does not look like a single key")
        return key or None


@dataclass
class Config:
    host: str = "local"  # "local", or anything ssh accepts: "user@host" or an ssh_config alias
    collector: bool = False  # the SSH login runs monitoad-collect, see docs/COLLECTOR.md
    ssh_options: list[str] = field(default_factory=list)
    interval: int = 20
    scan_other_ports: bool = True
    backup_timers: list[str] = field(default_factory=list)  # empty: every timer named like a backup
    framebuffer: str = "/dev/fb0"
    take_console: bool = False
    touch_device: str = "auto"  # "auto", "none", or /dev/input/eventN
    state_file: str = "~/.local/state/monitoad/services.json"
    services: dict[str, ServiceConfig] = field(default_factory=dict)

    def service(self, module_id: str) -> ServiceConfig:
        return self.services.get(module_id) or ServiceConfig()


def _build(cls, data: dict, where: str):
    """Make a dataclass from a table, rejecting unknown keys and wrong types."""
    kwargs = {}
    for key, value in data.items():
        if key not in cls.__dataclass_fields__ or key == "services":
            raise ConfigError(f"unknown setting {where}.{key}")
        default = cls.__dataclass_fields__[key].default
        if isinstance(default, bool) != isinstance(value, bool) or (
            isinstance(default, (int, str)) and not isinstance(value, type(default))
        ):
            raise ConfigError(f"wrong type for {where}.{key}")
        kwargs[key] = value
    return cls(**kwargs)


def load(path: str | None) -> Config:
    if path is None:
        default = Path(os.environ.get("XDG_CONFIG_HOME", "~/.config")).expanduser()
        default = default / "monitoad" / "config.toml"
        if not default.exists():
            return Config()
        path = str(default)
    try:
        with open(path, "rb") as f:
            raw = tomllib.load(f)
    except (OSError, tomllib.TOMLDecodeError) as e:
        raise ConfigError(f"{path}: {e}") from e

    services = raw.pop("services", {})
    flat: dict = {}
    for section in ("server", "display"):
        flat.update(raw.pop(section, {}))
    if raw:
        raise ConfigError(f"unknown section: {', '.join(raw)}")
    cfg = _build(Config, flat, "config")
    if cfg.interval < 5:
        raise ConfigError("interval must be at least 5 seconds")
    if cfg.host.startswith("-"):
        raise ConfigError("server.host must not start with '-'")
    timers = cfg.backup_timers
    if not isinstance(timers, list) or not all(isinstance(t, str) and backups.TIMER.fullmatch(t) for t in timers):
        raise ConfigError('backup_timers must be a list of names such as "my-backup.timer"')
    cfg.services = {k: _build(ServiceConfig, v, f"services.{k}") for k, v in services.items()}
    return cfg
