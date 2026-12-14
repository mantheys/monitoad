"""Service modules.

A module is one file in this package with a subclass of Module named after it and
listed in ALL. See docs/MODULES.md.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from ..probe import Request, Response

UP, WARN, DOWN = "up", "warn", "down"


@dataclass
class Row:
    """One line on the detail page."""

    label: str
    value: str
    state: str = ""  # "", UP, WARN or DOWN: only colours the value


@dataclass
class Reading:
    state: str
    summary: str = ""  # short text on the overview
    rows: list[Row] = field(default_factory=list)
    total: int | None = None  # what the service holds, such as documents: its growth is shown


class Module:
    id: str
    name: str
    default_ports: tuple[int, ...] = ()
    processes: str = ""  # pattern for command lines that belong to it, for its memory and CPU use
    key_hint: str = ""  # what an API key would add, shown on the detail page

    #: A request that needs no login and that only this service answers in a known way.
    signature: Request

    def matches(self, r: Response) -> bool:
        """Is the answer to `signature` from this service?"""
        raise NotImplementedError

    def requests(self, key: str | None) -> dict[str, Request]:
        """GET requests to make on each refresh. Add the keyed ones only if key is set."""
        raise NotImplementedError

    def read(self, r: dict[str, Response], has_key: bool) -> Reading:
        """Turn the answers into a Reading. Only called when the service answered."""
        raise NotImplementedError


def key_problem(responses: list[Response]) -> Row | None:
    """A row that explains why keyed data is missing, if it is."""
    if any(r.status == 401 for r in responses):
        return Row("API key", "rejected", WARN)
    if any(r.status == 403 for r in responses):
        return Row("API key", "lacks permission", WARN)
    return None


from .immich import Immich  # noqa: E402
from .paperless import Paperless  # noqa: E402
from .syncthing import Syncthing  # noqa: E402

ALL: tuple[Module, ...] = (Immich(), Paperless(), Syncthing())
