"""Parse/format Kubernetes memory quantities (the admission gate's arithmetic).

Supports the binary suffixes (Ki/Mi/Gi/Ti/Pi/Ei), the decimal SI suffixes (k/M/G/T/P/E),
and plain byte integers — the forms node ``allocatable`` and container ``limits.memory``
actually use. Formatting prefers the largest binary unit that divides evenly so a value
round-trips to a human-friendly string (``8Gi``, not ``8589934592``).
"""

from __future__ import annotations

_BINARY = {"Ki": 2**10, "Mi": 2**20, "Gi": 2**30, "Ti": 2**40, "Pi": 2**50, "Ei": 2**60}
_DECIMAL = {"k": 10**3, "M": 10**6, "G": 10**9, "T": 10**12, "P": 10**15, "E": 10**18}
_BINARY_ORDER = ("Ei", "Pi", "Ti", "Gi", "Mi", "Ki")


def parse_quantity(value: str | int) -> int:
    """Parse a k8s memory quantity to an integer number of bytes."""
    if isinstance(value, int):
        return value
    text = value.strip()
    if not text:
        raise ValueError("empty quantity")
    for suffix, factor in _BINARY.items():
        if text.endswith(suffix):
            return int(float(text[: -len(suffix)]) * factor)
    if text[-1] in _DECIMAL and not text[-1].isdigit():
        return int(float(text[:-1]) * _DECIMAL[text[-1]])
    return int(float(text))


def parse_cpu(value: str | int | float) -> int:
    """Parse a k8s cpu quantity to an integer number of **millicores**.

    Handles the millicore ``m`` suffix (``"500m"`` → 500) and whole/fractional cores
    (``"1"`` → 1000, ``"0.5"`` → 500). Used to compare resource quantities by **value**,
    not raw string (D2) — real k8s canonicalizes ``"1000m"`` back to ``"1"``."""
    if isinstance(value, str):
        text = value.strip()
        if not text:
            raise ValueError("empty cpu quantity")
        if text.endswith("m"):
            return int(text[:-1])
        return int(float(text) * 1000)
    return int(value * 1000)


def format_quantity(num_bytes: int) -> str:
    """Format bytes back to the largest binary unit that divides evenly (else bytes)."""
    for suffix in _BINARY_ORDER:
        factor = _BINARY[suffix]
        if num_bytes >= factor and num_bytes % factor == 0:
            return f"{num_bytes // factor}{suffix}"
    return str(num_bytes)
