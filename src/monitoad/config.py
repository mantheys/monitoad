"""Configuration: one optional TOML file. Every key has a default except server.host."""

from __future__ import annotations

import os
import re
import tomllib
from dataclasses import dataclass, field
from pathlib import Path

from . import backups, night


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
class GroupConfig:
    """Systemd units shown together as one service. See groups.py."""

    name: str = ""
    units: list[str] = field(default_factory=list)
    url: str = ""  # optional: an address on the server that must answer
    optional: list[str] = field(default_factory=list)  # units that may be off; only a restart loop counts


_GROUP = re.compile(r"[a-z0-9][a-z0-9-]{0,40}")
_UNIT = re.compile(r"[A-Za-z0-9@_:.-]{1,100}")


@dataclass
class Config:
    host: str = "local"  # "local", or anything ssh accepts: "user@host" or an ssh_config alias
    collector: bool = False  # the SSH login runs monitoad-collect, see docs/COLLECTOR.md
    self_update: bool = False  # with collector: run the monitoad version the server carries
    ssh_options: list[str] = field(default_factory=list)
    interval: int = 20
    scan_other_ports: bool = True
    backup_timers: list[str] = field(default_factory=list)  # empty: every timer named like a backup
    backup_names: dict[str, str] = field(default_factory=dict)  # timer name: name on the display
    ignore_units: list[str] = field(default_factory=list)  # failed system services not to report
    framebuffer: str = "/dev/fb0"
    take_console: bool = False
    touch_device: str = "auto"  # "auto", "none", or /dev/input/eventN
    night: str = ""  # "23:00-07:00" or "sunset-sunrise" dims the screen between these times
    evening: str = ""  # the same for a lighter step; `night` wins where both apply
    evening_brightness: int = 30
    location: list[float] = field(default_factory=list)  # [latitude, longitude], for sunset and sunrise
    night_brightness: int = 5  # percent
    state_file: str = "~/.local/state/monitoad/services.json"
    services: dict[str, ServiceConfig] = field(default_factory=dict)
    groups: dict[str, GroupConfig] = field(default_factory=dict)

    def dim_steps(self) -> list[tuple[night.Span, int]]:
        steps = ((self.night, self.night_brightness), (self.evening, self.evening_brightness))
        return [(night.Span(text, self.location), percent) for text, percent in steps if text]

    def service(self, module_id: str) -> ServiceConfig:
        return self.services.get(module_id) or ServiceConfig()


def _build(cls, data: dict, where: str):
    """Make a dataclass from a table, rejecting unknown keys and wrong types."""
    kwargs = {}
    for key, value in data.items():
        if key not in cls.__dataclass_fields__ or key in ("services", "groups"):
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
    groups = raw.pop("groups", {})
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
    if not isinstance(cfg.ignore_units, list) or not all(isinstance(u, str) for u in cfg.ignore_units):
        raise ConfigError("ignore_units must be a list of names")
    names = cfg.backup_names
    if not isinstance(names, dict) or not all(isinstance(v, str) and v for v in names.values()):
        raise ConfigError('backup_names must look like { "my-backup" = "a better name" }')
    if not (0 <= cfg.night_brightness <= 100 and 0 <= cfg.evening_brightness <= 100):
        raise ConfigError("night_brightness and evening_brightness must be 0 to 100")
    place = cfg.location
    if place and not (
        isinstance(place, list) and len(place) == 2 and all(type(v) in (int, float) for v in place)
        and -90 < place[0] < 90 and -180 <= place[1] <= 180
    ):  # fmt: skip
        raise ConfigError("location must be [latitude, longitude] in degrees, north and east positive")
    try:
        cfg.dim_steps()
    except ValueError as e:
        raise ConfigError(f"night or evening: {e}") from e
    cfg.services = {k: _build(ServiceConfig, v, f"services.{k}") for k, v in services.items()}
    cfg.groups = {k: _build(GroupConfig, v, f"groups.{k}") for k, v in groups.items()}
    for k, g in cfg.groups.items():
        if not _GROUP.fullmatch(k):
            raise ConfigError(f"groups.{k}: use lowercase letters, digits and hyphens")
        if not g.units or not isinstance(g.units, list) or not all(isinstance(u, str) and _UNIT.fullmatch(u) for u in g.units):
            raise ConfigError(f'groups.{k}.units must be a list of unit names such as "nginx" or "nginx.service"')
        if not isinstance(g.optional, list) or not all(isinstance(u, str) and _UNIT.fullmatch(u) for u in g.optional):
            raise ConfigError(f"groups.{k}.optional must be a list of unit names, like units")
        if g.url and not g.url.startswith(("http://", "https://")):
            raise ConfigError(f"groups.{k}.url must start with http:// or https://")
    return cfg
