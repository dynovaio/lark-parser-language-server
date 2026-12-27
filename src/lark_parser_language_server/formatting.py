"""Formatter configuration resolution with LSP fallback settings."""

from __future__ import annotations

import re
import tomllib
from collections import Counter
from collections.abc import Mapping
from pathlib import Path
from typing import TYPE_CHECKING, Any

from lark_parser_formatter import FormatterConfig
from lsprotocol.types import FormattingOptions

if TYPE_CHECKING:
    from lark_parser_language_server.document import LarkDocument

_FORMAT_KEY_MAP: dict[str, str] = {
    "alignColons": "align_colons",
    "indentWidth": "indent_width",
    "useTab": "use_tab",
    "tabWidth": "tab_width",
    "maxEmptyLinesToKeep": "max_empty_lines_to_keep",
    "minEmptyLines": "min_empty_lines",
    "columnLimit": "column_limit",
    "groupedAlignments": "grouped_alignments",
    "commentStyle": "comment_style",
    "alignLabels": "align_labels",
    "alignFirstTokens": "align_first_tokens",
    "alignPipesWithColon": "align_pipes_with_colon",
    "allowShortRulesOnASingleLine": "allow_short_rules_on_a_single_line",
    "singleLineOverrulesHangingColon": "single_line_overrules_hanging_colon",
    "allowShortBlocksOnASingleLine": "allow_short_blocks_on_a_single_line",
    "alignTrailingComments": "align_trailing_comments",
    "liftInlineComments": "lift_inline_comments",
    "groupImports": "group_imports",
    "collapseImports": "collapse_imports",
    "groupIgnores": "group_ignores",
    "wrapLongLines": "wrap_long_lines",
    "reflowComments": "reflow_comments",
}
_VALID_SNAKE_KEYS: frozenset[str] = frozenset(_FORMAT_KEY_MAP.values())
_COLON_LINE_RE = re.compile(
    r"^\s*(?:%(?:override|extend)\s+)?[!?]*[A-Za-z_][A-Za-z0-9_]*(?:\{[^}]*\})?(?:\.-?\d+)?(\s*):"
)


def _has_pyproject_format_table(pyproject_path: Path) -> bool:
    """Return True if ``pyproject.toml`` defines ``[tool.lark.format]``."""
    try:
        data = tomllib.loads(pyproject_path.read_text(encoding="utf-8"))
    except (OSError, tomllib.TOMLDecodeError):
        return False
    tool = data.get("tool")
    if not isinstance(tool, dict):
        return False
    lark_tbl = tool.get("lark")
    if not isinstance(lark_tbl, dict):
        return False
    return isinstance(lark_tbl.get("format"), dict)


def has_project_formatter_config(start_path: Path | None) -> bool:
    """Return True if ``start_path`` or any ancestor has project formatter config."""
    if start_path is None:
        return False

    current = start_path.resolve()
    if current.is_file() or not current.exists():
        current = current.parent

    for directory in (current, *current.parents):
        if (directory / ".lark-formatter.toml").is_file():
            return True
        pyproject = directory / "pyproject.toml"
        if pyproject.is_file() and _has_pyproject_format_table(pyproject):
            return True
    return False


def normalize_format_settings(raw: Mapping[str, Any] | None) -> dict[str, Any]:
    """Convert camelCase or snake_case LSP ``lark.format`` settings for ``FormatterConfig``."""
    if not raw:
        return {}
    normalized: dict[str, Any] = {}
    for key, value in raw.items():
        if value is None:
            continue
        target_key = _FORMAT_KEY_MAP.get(key, key)
        if target_key in _VALID_SNAKE_KEYS:
            normalized[target_key] = value
    return normalized


def resolve_formatter_config(
    source_path: Path | None,
    fallback_settings: Mapping[str, Any] | None = None,
    options: FormattingOptions | None = None,
) -> FormatterConfig:
    """Resolve ``FormatterConfig`` honoring project files over LSP fallback settings."""
    if has_project_formatter_config(source_path):
        cfg = FormatterConfig.discover(source_path)
    else:
        normalized = normalize_format_settings(fallback_settings)
        if normalized:
            try:
                cfg = FormatterConfig.from_dict(normalized)
            except (TypeError, ValueError):
                cfg = FormatterConfig()
        else:
            cfg = FormatterConfig()

    if options is not None:
        cfg = cfg.with_lsp_options(
            tab_size=options.tab_size,
            insert_spaces=options.insert_spaces,
        )
    return cfg


def infer_document_colon_column(
    doc: LarkDocument,
    config: FormatterConfig,
) -> int | None:
    """Infer the predominant 0-based ``:`` column for trailing-aligned snippets."""
    if config.align_colons != "trailing":
        return None

    columns: Counter[int] = Counter()
    for line in doc.lines:
        match = _COLON_LINE_RE.match(line)
        if match:
            columns[match.end() - 1] += 1

    if not columns:
        return None
    most_common_col, _ = columns.most_common(1)[0]
    return most_common_col
