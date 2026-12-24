#!/usr/bin/env python3
"""Generate version index page for GitLab Pages.

This script creates an HTML index page that lists all available documentation
versions (dev, stable, and tagged versions) for GitLab Pages deployment.
"""

import sys
from pathlib import Path


def get_template(name: str) -> str:
    template_path = Path(__file__).parent / "templates" / name
    return template_path.read_text(encoding="utf-8")


def generate_version_link(
    path: str,
    badge_type: str,
    badge_text: str,
    description: str,
) -> str:
    # However the link template puts a / after {path}, we need to handle the root case carefully.

    # We will modify the HTML logic directly here instead of using the template if it's the root path.
    # Actually, we can just use the template, and if path is empty, it outputs /open-source/lark-parser-language-server//
    # Let's fix that.
    href_path_formatted = f"{path}/" if path else ""
    template = get_template("version-link.html")
    return (
        template.replace("{path}", href_path_formatted)
        .replace("{badge_type}", badge_type)
        .replace("{badge_text}", badge_text)
        .replace("{description}", description)
    )


def find_versions(public_dir: Path) -> tuple[bool, bool, list[str]]:
    has_dev = (public_dir / "dev").is_dir()

    has_stable = (public_dir / "stable").is_dir()

    tagged_versions = []
    if public_dir.exists():
        for item in public_dir.iterdir():
            if item.is_dir() and item.name.startswith("v"):
                tagged_versions.append(item.name)

    def version_key(version: str) -> tuple:
        try:
            parts = version[1:].split(".")
            return tuple(int(p) if p.isdigit() else 0 for p in parts)
        except (ValueError, IndexError):
            return (0, 0, 0)

    tagged_versions.sort(key=version_key, reverse=True)
    return has_dev, has_stable, tagged_versions


def generate_index_html(public_dir: Path = Path("public")) -> str:
    has_dev, has_stable, tagged_versions = find_versions(public_dir)
    main_versions_html = []

    if has_stable:
        main_versions_html.append(
            generate_version_link(
                path="stable",
                badge_type="stable",
                badge_text="STABLE",
                description="Current version (stable)",
            )
        )

    if has_dev:
        main_versions_html.append(
            generate_version_link(
                path="dev",
                badge_type="dev",
                badge_text="DEV",
                description="Development (latest unstable features)",
            )
        )

    main_versions = "\n".join(main_versions_html) if main_versions_html else ""

    tagged_versions_section = ""
    if tagged_versions:
        version_links = []
        for version in tagged_versions:
            version_links.append(
                generate_version_link(
                    path=version,
                    badge_type="version",
                    badge_text="TAG",
                    description=version,
                )
            )
        tagged_template = get_template("tagged-section.html")
        tagged_versions_section = tagged_template.replace(
            "<!-- VERSION_LINKS -->", "\n".join(version_links)
        )

    html = get_template("version-index.html")
    html = html.replace("<!-- MAIN_VERSIONS -->", main_versions)
    html = html.replace("<!-- TAGGED_VERSIONS_SECTION -->", tagged_versions_section)
    return html


def main() -> None:
    import argparse

    parser = argparse.ArgumentParser(
        description="Generate version index page for GitLab Pages"
    )
    parser.add_argument(
        "--public-dir",
        type=Path,
        default=Path("public"),
        help="Path to public directory (default: public)",
    )
    parser.add_argument(
        "--output", type=Path, help="Output file path (default: stdout)"
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Show what would be generated without writing",
    )

    args = parser.parse_args()

    try:
        html = generate_index_html(public_dir=args.public_dir)
        if args.dry_run:
            print("Dry run mode - showing preview\n")
            print(html[:500] + "..." if len(html) > 500 else html)
        elif args.output:
            args.output.parent.mkdir(parents=True, exist_ok=True)
            args.output.write_text(html, encoding="utf-8")
            print(f"Generated: {args.output}")
        else:
            print(html)
    except Exception as e:
        print(f"Error: {e}", file=sys.stderr)
        sys.exit(1)


if __name__ == "__main__":
    main()
