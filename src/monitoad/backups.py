"""Backup jobs run by systemd timers: when they last ran, whether they worked, what is late.

systemd tells any account this, so no extra rights are needed. "Worked" means that the
command reported success. It does not prove that the backup can be restored.
"""

from __future__ import annotations

import calendar
import re
import time
from dataclasses import dataclass

from .fmt import duration
from .modules import DOWN, UP, WARN

TIMER = re.compile(r"[A-Za-z0-9@:_.\\-]+\.timer")
_NAMES = "backup|restic|borg|kopia|duplicati|duplicity|rsnapshot"
_NOT_BACKUPS = "^dpkg-db-backup|prune|forget|check|verify|clean"  # upkeep of backups, or of the system

_SCRIPT = r"""
mark backups
if command -v systemctl >/dev/null; then
  %s | while read -r t; do
    echo "timer $t"
    TZ=UTC systemctl show -p LoadState,ActiveState,LastTriggerUSec,NextElapseUSecRealtime -- "$t" </dev/null
    s=$(systemctl show -p Unit -- "$t" </dev/null)
    echo "service"
    TZ=UTC systemctl show -p Description,SubState,Result,ExecMainStatus,ExecMainStartTimestamp \
      -p ExecMainExitTimestamp,ConditionResult,ConditionTimestamp,AssertResult,AssertTimestamp -- "${s#Unit=}" </dev/null
    systemctl show -p TimersCalendar -- "$t" </dev/null |
      sed -n 's/.*OnCalendar=\(.*\) ; next_elapse=.*/\1/p' | while read -r spec; do
        echo "calendar"
        TZ=UTC systemd-analyze calendar --iterations=8 "$spec" </dev/null 2>/dev/null
      done
  done
fi
"""
_FIND = (
    "systemctl list-units --type=timer --all --no-legend --plain </dev/null 2>/dev/null"
    f" | awk '{{print $1}}' | grep -iE '{_NAMES}' | grep -viE '{_NOT_BACKUPS}'"
)
_RUNNING = {"condition", "start-pre", "start", "start-post", "running", "reload", "stop", "stop-post"}


@dataclass
class Backup:
    name: str
    about: str = ""
    found: bool = True
    active: bool = True  # the timer is switched on
    running: bool = False
    result: str = ""  # "success", systemd's word for the failure, or "" when systemd does not know
    code: int = 0
    start: int | None = None
    end: int | None = None
    next: int | None = None
    period: int | None = None  # longest normal time between two runs
    remembered: bool = False  # result kept by the collector from before a server restart


def script(timers: list[str]) -> str:
    """Shell code that prints the state of these timers, or of all that look like backups."""
    for t in timers:
        if not TIMER.fullmatch(t):
            raise ValueError(f"odd timer name {t!r}")
    return _SCRIPT % ("printf '%s\\n' " + " ".join(f"'{t}'" for t in timers) if timers else _FIND)


def _ts(text: str) -> int | None:
    m = re.search(r"\d{4}-\d\d-\d\d \d\d:\d\d:\d\d(?= UTC)", text)
    return calendar.timegm(time.strptime(m.group(), "%Y-%m-%d %H:%M:%S")) if m else None


def _period(text: str) -> int | None:
    """The longest gap in the coming runs, so a job that skips weekends is not late on Monday."""
    runs = [_ts(line) for line in text.splitlines() if re.match(r"\s*(Next elapse|Iteration #\d+):", line)]
    gaps = [b - a for a, b in zip(runs, runs[1:]) if a and b]
    return max(gaps, default=None)


def parse(text: str) -> list[Backup]:
    out = []
    for block in re.split(r"^timer (?=\S+\.timer$)", text, flags=re.M)[1:]:
        timer, *specs = re.split(r"^calendar$", block, flags=re.M)
        timer, _, service = timer.partition("\nservice\n")
        name, _, timer = timer.partition("\n")
        t, s = (dict(re.findall(r"^(\w+)=(.*)$", part, re.M)) for part in (timer, service))
        b = Backup(name.removesuffix(".timer"), s.get("Description", ""))
        b.found = t.get("LoadState") == "loaded"
        b.active = t.get("ActiveState") == "active"
        b.running = s.get("SubState") in _RUNNING or s.get("SubState", "").startswith("stop-")
        trigger, b.start = _ts(t.get("LastTriggerUSec", "")), _ts(s.get("ExecMainStartTimestamp", ""))
        b.end = _ts(s.get("ExecMainExitTimestamp", ""))
        if b.start:
            b.result = s.get("Result", "")
            b.code = int(s.get("ExecMainStatus") or 0)
        for check in ("Condition", "Assert"):
            # A run that systemd skipped, for example because the backup disk is not mounted,
            # still counts as "success" there. Before the first run the answer is "no" without a time.
            if s.get(f"{check}Result") == "no" and _ts(s.get(f"{check}Timestamp", "")):
                b.result = "skipped"
        if b.result != "skipped" and trigger and (b.start is None or b.start < trigger - 60):
            # The server restarted since the last run, and systemd only remembers when it was.
            b.start, b.end, b.result = trigger, None, b.result if b.start else ""
        b.next = _ts(t.get("NextElapseUSecRealtime", ""))
        b.period = min((p for spec in specs if (p := _period(spec))), default=None)
        out.append(b)
    return out


def remember(jobs: list[Backup], memory: dict) -> dict:
    """Put back results that systemd forgot at a restart, and return what to keep for next time.

    After a restart systemd still knows when a timer last fired, but not how that run ended.
    A result is kept only when systemd reported it, and put back only for the same run.
    """
    keep = {}
    for b in jobs:
        old = memory.get(b.name)
        if b.start and b.result and not b.running:
            keep[b.name] = {"start": b.start, "end": b.end, "result": b.result, "code": b.code}
            continue
        if isinstance(old, dict):
            keep[b.name] = old
            try:
                start, end, result = int(old["start"]), old.get("end"), str(old["result"])
                end = None if end is None else int(end)
                same_run = b.start is not None and abs(start - b.start) <= 600
                if same_run and result and not b.result and not b.running:
                    b.start, b.end, b.result = start, end, result
                    b.code = int(old.get("code") or 0)
                    b.remembered = True
            except (KeyError, TypeError, ValueError):
                del keep[b.name]
    return keep


def status(b: Backup, now: float, uptime: float | None) -> tuple[str, str]:
    """A word for the display and UP, WARN or DOWN."""
    if not b.found:
        return "not found", DOWN
    if b.result == "skipped":
        return "skipped", DOWN
    if not b.running and b.result not in ("", "success"):
        return "failed", DOWN
    if not b.active:
        return "timer is off", DOWN
    since = b.start if b.start else now - uptime if uptime is not None else now
    if b.period and now - since > b.period + min(86400, max(3600, b.period / 4)):
        return "overdue", DOWN
    if b.running:
        return "running", UP
    if b.start is None:
        return "not run yet", WARN
    return ("ok", UP) if b.result else ("result unknown", WARN)


def problem(b: Backup, now: float, uptime: float | None) -> str:
    """One line for the banner, or "" when nothing is wrong."""
    word, state = status(b, now, uptime)
    if state != DOWN:
        return ""
    if word == "overdue":
        return f"{b.name} overdue, last ran {duration(now - b.start)} ago" if b.start else f"{b.name} never ran"
    return f"{b.name} {word}"
