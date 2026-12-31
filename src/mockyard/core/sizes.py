"""Free space as text: `status`, `doctor` and what Jenkins measured show it alike."""

from __future__ import annotations

MIB = 1024**2
GIB = 1024**3


def human(n: int) -> str:
    return f"{n / GIB:.1f} GiB" if n >= GIB else f"{n // MIB} MiB"
