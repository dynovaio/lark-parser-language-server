#!/usr/bin/env python3
"""Stamp a temporary PEP 440 pre-release version into project metadata for CI builds."""

from __future__ import annotations

import argparse
import re
from pathlib import Path


def stamp_version(version: str, root: Path = Path(".")) -> None:
    """Update version fields in pyproject.toml and package __init__.py."""
    pyproject = root / "pyproject.toml"
    pyproject_text = pyproject.read_text(encoding="utf-8")
    pyproject_updated = re.sub(
        r'^version\s*=\s*"[^"]+"',
        f'version = "{version}"',
        pyproject_text,
        count=1,
        flags=re.MULTILINE,
    )
    pyproject.write_text(pyproject_updated, encoding="utf-8")

    init_file = root / "src" / "lark_parser_language_server" / "__init__.py"
    init_text = init_file.read_text(encoding="utf-8")
    init_updated = re.sub(
        r'^__version__\s*=\s*"[^"]+"',
        f'__version__ = "{version}"',
        init_text,
        count=1,
        flags=re.MULTILINE,
    )
    init_file.write_text(init_updated, encoding="utf-8")


def main() -> None:
    """CLI entry point."""
    parser = argparse.ArgumentParser(
        description="Stamp a PEP 440 dev version into project files"
    )
    parser.add_argument(
        "version", help="Target PEP 440 version string (e.g. 0.5.0.dev42)"
    )
    args = parser.parse_args()
    stamp_version(args.version)
    print(f"Stamped development version: {args.version}")


if __name__ == "__main__":
    main()
