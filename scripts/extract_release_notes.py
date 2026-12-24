#!/usr/bin/env python3
"""Extract release notes for a specific version from CHANGELOG.md.

This script parses CHANGELOG.md and extracts the section corresponding
to a given version tag, writing the result to an output file.
"""

import argparse
import re
import sys
from pathlib import Path


def extract_release_notes(changelog: str, version: str) -> str:
    pattern = rf"## {re.escape(version)}.*?\n(.*?)(\n## |\Z)"
    match = re.search(pattern, changelog, re.DOTALL)
    return match.group(1).strip() if match else ""


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Extract release notes for a version from CHANGELOG.md"
    )
    parser.add_argument(
        "version",
        help="Version tag to extract (e.g. v0.5.0)",
    )
    parser.add_argument(
        "--changelog",
        type=Path,
        default=Path("CHANGELOG.md"),
        help="Path to CHANGELOG.md (default: CHANGELOG.md)",
    )
    parser.add_argument(
        "--output",
        type=Path,
        default=Path("release_notes.md"),
        help="Output file path (default: release_notes.md)",
    )

    args = parser.parse_args()

    try:
        content = args.changelog.read_text(encoding="utf-8")
    except FileNotFoundError:
        print(f"Error: {args.changelog} not found", file=sys.stderr)
        sys.exit(1)

    notes = extract_release_notes(content, args.version)

    if not notes:
        print(f"Warning: no release notes found for {args.version}", file=sys.stderr)

    args.output.write_text(notes, encoding="utf-8")
    print(f"Extracted release notes for {args.version} to {args.output}")


if __name__ == "__main__":
    main()
