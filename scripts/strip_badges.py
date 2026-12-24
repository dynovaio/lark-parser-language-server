#!/usr/bin/env python3
"""Strip CI/CD badge lines from README.md for documentation builds.

This script removes badge reference lines that are not needed in the
documentation site (PyPI badges, Codacy badges, GitLab pipeline status).
"""

import re
import sys
from pathlib import Path

BADGE_PATTERNS = [
    re.compile(r"pypi:badge:"),
    re.compile(r"Codacy .* Badge"),
    re.compile(r"Gitlab Pipeline Status"),
]


def strip_badges(content: str) -> str:
    lines = content.splitlines(keepends=True)
    cleaned = [
        line for line in lines if not any(pat.search(line) for pat in BADGE_PATTERNS)
    ]
    return "".join(cleaned)


def main() -> None:
    readme = Path("README.md")
    content = readme.read_text(encoding="utf-8")
    readme.write_text(strip_badges(content), encoding="utf-8")


if __name__ == "__main__":
    main()
