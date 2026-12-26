#!/usr/bin/env python3
"""Compute the target next semantic version being developed on the current branch."""

from __future__ import annotations

import re
import subprocess  # noqa: S404
import sys


def get_current_version() -> str:
    """Return the current version declared in the project configuration."""
    result = subprocess.run(  # noqa: S603
        [sys.executable, "-m", "commitizen", "version", "--project"],
        capture_output=True,
        text=True,
        check=True,
    )
    return result.stdout.strip()


def compute_next_version() -> str:
    """Compute the next semantic version, guaranteeing 0.1.0 from initial 0.0.0."""
    current = get_current_version()
    if current == "0.0.0":
        return "0.1.0"

    result = subprocess.run(  # noqa: S603
        [sys.executable, "-m", "commitizen", "bump", "--dry-run", "--yes"],
        capture_output=True,
        text=True,
        check=False,
    )
    output = f"{result.stdout}\n{result.stderr}"

    match = re.search(r"bump: version \S+ (?:->|→) (\d+\.\d+\.\d+)", output)
    if match:
        return match.group(1)

    parts = [int(p) for p in current.split(".")[:3] if p.isdigit()]
    parts[2] += 1
    return f"{parts[0]}.{parts[1]}.{parts[2]}"


if __name__ == "__main__":
    print(compute_next_version())
