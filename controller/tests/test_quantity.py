from __future__ import annotations

import pytest

from kubecoder_controller.quantity import format_quantity, parse_quantity


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("8Gi", 8 * 2**30),
        ("512Mi", 512 * 2**20),
        ("1Ki", 1024),
        ("64Gi", 64 * 2**30),
        ("1G", 10**9),
        ("500M", 500 * 10**6),
        ("1048576", 1048576),
        (2048, 2048),
    ],
)
def test_parse_quantity(text: str | int, expected: int) -> None:
    assert parse_quantity(text) == expected


@pytest.mark.parametrize(
    ("num_bytes", "expected"),
    [
        (8 * 2**30, "8Gi"),
        (512 * 2**20, "512Mi"),
        (1024, "1Ki"),
        (0, "0"),
        (3, "3"),
    ],
)
def test_format_quantity(num_bytes: int, expected: str) -> None:
    assert format_quantity(num_bytes) == expected


def test_admission_arithmetic_roundtrips() -> None:
    allocatable = parse_quantity("64Gi")
    running = parse_quantity("8Gi") * 7  # 56Gi
    available = allocatable - running
    assert format_quantity(available) == "8Gi"
