"""Syntax-aware folding ranges for Lark grammar documents."""

from __future__ import annotations

import re

from lsprotocol.types import FoldingRange, FoldingRangeKind

from lark_parser_language_server.syntax_tree.nodes import (
    Ast,
    Extend,
    Import,
    Override,
    Rule,
    Term,
)

_REGION_START_RE = re.compile(r"^\s*(?://|#)\s*#?region\b", re.IGNORECASE)
_REGION_END_RE = re.compile(r"^\s*(?://|#)\s*#?endregion\b", re.IGNORECASE)
_FMT_OFF_RE = re.compile(
    r"^\s*(?://|#)\s*lark-(?:fmt|formatter)\s*:\s*off\b", re.IGNORECASE
)
_FMT_ON_RE = re.compile(
    r"^\s*(?://|#)\s*lark-(?:fmt|formatter)\s*:\s*on\b", re.IGNORECASE
)
_COMMENT_LINE_RE = re.compile(r"^\s*(?://|#)")


def _is_standalone_comment(line: str) -> bool:
    return bool(_COMMENT_LINE_RE.match(line))


def _is_region_marker(line: str) -> bool:
    return bool(
        _REGION_START_RE.match(line)
        or _REGION_END_RE.match(line)
        or _FMT_OFF_RE.match(line)
        or _FMT_ON_RE.match(line)
    )


def _trimmed_ast_end_line(start_line: int, raw_end_line: int, lines: list[str]) -> int:
    """Trim trailing blank lines and standalone comments absorbed by ``_NL``."""
    if not lines:
        return start_line

    end_line = min(max(raw_end_line, start_line), len(lines) - 1)
    while end_line > start_line:
        text = lines[end_line].strip()
        if not text or _is_standalone_comment(text):
            end_line -= 1
        else:
            break
    return end_line


def _collect_region_and_comment_ranges(lines: list[str]) -> list[FoldingRange]:
    """Scan lines for ``#region``/``#endregion``, ``lark-fmt: off/on``, and comment blocks."""
    ranges: list[FoldingRange] = []
    region_stack: list[int] = []
    fmt_stack: list[int] = []
    comment_start: int | None = None
    comment_end: int | None = None

    def _flush_comment_block() -> None:
        nonlocal comment_start, comment_end
        if (
            comment_start is not None
            and comment_end is not None
            and comment_end > comment_start
        ):
            ranges.append(
                FoldingRange(
                    start_line=comment_start,
                    end_line=comment_end,
                    kind=FoldingRangeKind.Comment,
                )
            )
        comment_start = None
        comment_end = None

    for idx, line in enumerate(lines):
        if _REGION_START_RE.match(line):
            _flush_comment_block()
            region_stack.append(idx)
            continue
        if _REGION_END_RE.match(line):
            _flush_comment_block()
            if region_stack:
                open_ln = region_stack.pop()
                if idx > open_ln:
                    ranges.append(
                        FoldingRange(
                            start_line=open_ln,
                            end_line=idx,
                            kind=FoldingRangeKind.Region,
                        )
                    )
            continue

        if _FMT_OFF_RE.match(line):
            _flush_comment_block()
            fmt_stack.append(idx)
            continue
        if _FMT_ON_RE.match(line):
            _flush_comment_block()
            if fmt_stack:
                open_ln = fmt_stack.pop()
                if idx > open_ln:
                    ranges.append(
                        FoldingRange(
                            start_line=open_ln,
                            end_line=idx,
                            kind=FoldingRangeKind.Region,
                        )
                    )
            continue

        if _is_standalone_comment(line) and not _is_region_marker(line):
            if comment_start is None:
                comment_start = idx
            comment_end = idx
        else:
            _flush_comment_block()

    _flush_comment_block()
    return ranges


def _are_lines_only_comments(
    start_exclusive: int, end_exclusive: int, lines: list[str]
) -> bool:
    """Return True if all lines strictly between two imports are standalone comments."""
    for idx in range(start_exclusive, end_exclusive):
        if idx < 0 or idx >= len(lines):
            return False
        stripped = lines[idx].strip()
        if (
            not stripped
            or not _is_standalone_comment(stripped)
            or _is_region_marker(stripped)
        ):
            return False
    return True


def _collect_ast_ranges(ast: Ast, lines: list[str]) -> list[FoldingRange]:
    """Collect folding ranges for multiline rules, terminals, overrides, extends, and imports."""
    ranges: list[FoldingRange] = []
    import_group_start: int | None = None
    import_group_end: int | None = None
    import_group_count = 0

    def _flush_import_group() -> None:
        nonlocal import_group_start, import_group_end, import_group_count
        if (
            import_group_count >= 2
            and import_group_start is not None
            and import_group_end is not None
            and import_group_end > import_group_start
        ):
            ranges.append(
                FoldingRange(
                    start_line=import_group_start,
                    end_line=import_group_end,
                    kind=FoldingRangeKind.Imports,
                )
            )
        import_group_start = None
        import_group_end = None
        import_group_count = 0

    for stmt in ast.statements:
        start_line = max(0, (getattr(stmt.meta, "line", 1) or 1) - 1)
        raw_end_line = max(
            start_line,
            (getattr(stmt.meta, "end_line", start_line + 1) or (start_line + 1)) - 1,
        )
        end_line = _trimmed_ast_end_line(start_line, raw_end_line, lines)

        if isinstance(stmt, Import):
            if end_line > start_line:
                ranges.append(
                    FoldingRange(
                        start_line=start_line,
                        end_line=end_line,
                        kind=FoldingRangeKind.Imports,
                    )
                )

            if import_group_end is None:
                import_group_start = start_line
                import_group_end = end_line
                import_group_count = 1
            elif start_line == import_group_end + 1 or (
                start_line > import_group_end + 1
                and _are_lines_only_comments(import_group_end + 1, start_line, lines)
            ):
                import_group_end = end_line
                import_group_count += 1
            else:
                _flush_import_group()
                import_group_start = start_line
                import_group_end = end_line
                import_group_count = 1
            continue

        _flush_import_group()

        if isinstance(stmt, (Rule, Term, Override, Extend)) and end_line > start_line:
            ranges.append(FoldingRange(start_line=start_line, end_line=end_line))

    _flush_import_group()
    return ranges


def compute_folding_ranges(ast: Ast | None, lines: list[str]) -> list[FoldingRange]:
    """Compute deduplicated, sorted folding ranges for a Lark document."""
    if not lines:
        return []

    raw_ranges = _collect_region_and_comment_ranges(lines)
    if ast is not None:
        raw_ranges.extend(_collect_ast_ranges(ast, lines))

    seen: set[tuple[int, int]] = set()
    unique: list[FoldingRange] = []
    for item in sorted(raw_ranges, key=lambda r: (r.start_line, r.end_line)):
        key = (item.start_line, item.end_line)
        if key not in seen and item.end_line > item.start_line:
            seen.add(key)
            unique.append(item)

    return unique
