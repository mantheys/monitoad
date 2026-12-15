"""Number formatting shared by modules and pages."""


def size(n: float) -> str:
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024:
            return f"{n:.0f} {unit}" if unit in ("B", "KB") else f"{n:.1f} {unit}"
        n /= 1024
    return f"{n:.1f} TB"


def short(n: float, decimals: int = 2) -> str:
    """Three digits are enough to read from a distance: 4.25, 25.1, 251."""
    return f"{n:.{min(decimals, 2 if n < 9.995 else 1 if n < 99.95 else 0)}f}"


def count(n: int) -> str:
    return f"{n:,}"


def duration(seconds: float) -> str:
    d, r = divmod(int(seconds), 86400)
    h, r = divmod(r, 3600)
    if d:
        return f"{d}d {h}h"
    return f"{h}h {r // 60}m" if h else f"{r // 60}m"
