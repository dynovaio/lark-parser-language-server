"""Per-file ``// lark-lint:`` header directives and inline suppression comments."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Literal

from lsprotocol.types import Diagnostic

ParserMode = Literal["earley", "lalr", "both"]

_VALID_LEXERS: frozenset[str] = frozenset(
    {"auto", "basic", "contextual", "dynamic", "dynamic_complete"}
)
_ALL_CODES_TOKENS: frozenset[str] = frozenset({"*", "all"})

_HEADER_DIRECTIVE_RE = re.compile(
    r"^\s*(?://|#)\s*lark-lint\s*:\s*(.+)$", re.IGNORECASE
)
_DISABLE_NEXT_RE = re.compile(
    r"^\s*(?://|#)\s*lark-lint\s*:\s*disable-next-line\b(.*)$", re.IGNORECASE
)
_DISABLE_INLINE_RE = re.compile(
    r"(?://|#)\s*lark-lint\s*:\s*disable-line\b(.*)$", re.IGNORECASE
)
_CODE_LIST_SPLIT_RE = re.compile(r"[,\s]+")
_KV_RE = re.compile(r"([a-zA-Z_][a-zA-Z0-9_-]*)\s*=\s*([^,]+)")
_STANDALONE_COMMENT_RE = re.compile(r"^\s*(?://|#)")


def _parse_code_set(raw: str) -> frozenset[str]:
    cleaned = raw.strip().strip("[]")
    if not cleaned:
        return frozenset({"*"})
    tokens = [tok.strip().lower() for tok in _CODE_LIST_SPLIT_RE.split(cleaned)]
    codes = {tok for tok in tokens if tok}
    if not codes or (codes & _ALL_CODES_TOKENS):
        return frozenset({"*"})
    return frozenset(codes)


def _apply_header_kv(directives: LintDirectives, key: str, value: str) -> None:
    norm_key = key.strip().lower()
    norm_val = value.strip()
    if norm_key == "parser":
        lower_val = norm_val.lower()
        if lower_val == "earley":
            directives.parser = "earley"
        elif lower_val == "lalr":
            directives.parser = "lalr"
        elif lower_val == "both":
            directives.parser = "both"
    elif norm_key == "lexer":
        lower_val = norm_val.lower()
        if lower_val in _VALID_LEXERS:
            directives.lexer = lower_val
    elif norm_key == "start":
        starts = [s.strip() for s in re.split(r"[|\s]+", norm_val) if s.strip()]
        if starts:
            directives.start_rules = starts
    elif norm_key == "ignore":
        codes = _parse_code_set(re.sub(r"\|", ",", norm_val))
        directives.ignored_codes.update(codes)


@dataclass
class LintDirectives:
    """Parsed per-file ``// lark-lint:`` configuration and line suppressions."""

    parser: ParserMode | None = None
    start_rules: list[str] | None = None
    lexer: str | None = None
    ignored_codes: set[str] = field(default_factory=set)
    suppressed_lines: dict[int, set[str]] = field(default_factory=dict)

    def _add_suppression(self, line: int, codes: frozenset[str]) -> None:
        if line < 0:
            return
        bucket = self.suppressed_lines.setdefault(line, set())
        bucket.update(codes)

    def is_suppressed(self, code: str | None, line: int) -> bool:
        """Return True if ``code`` at 0-based ``line`` is suppressed."""
        if not code:
            return False
        norm_code = code.lower()
        if "*" in self.ignored_codes or norm_code in self.ignored_codes:
            return True
        line_codes = self.suppressed_lines.get(line)
        if not line_codes:
            return False
        return "*" in line_codes or norm_code in line_codes

    def filter_diagnostics(self, diagnostics: list[Diagnostic]) -> list[Diagnostic]:
        """Filter out diagnostics suppressed by file or line directives."""
        result: list[Diagnostic] = []
        for diag in diagnostics:
            code_str = str(diag.code) if diag.code is not None else None
            if self.is_suppressed(code_str, diag.range.start.line):
                continue
            result.append(diag)
        return result


def parse_lint_directives(lines: list[str]) -> LintDirectives:
    """Parse header ``// lark-lint:`` options and inline suppression comments."""
    directives = LintDirectives()
    in_header = True

    for idx, line in enumerate(lines):
        stripped = line.strip()

        next_match = _DISABLE_NEXT_RE.match(line)
        if next_match:
            directives._add_suppression(idx + 1, _parse_code_set(next_match.group(1)))
            continue

        inline_match = _DISABLE_INLINE_RE.search(line)
        if inline_match and not _STANDALONE_COMMENT_RE.match(line):
            directives._add_suppression(idx, _parse_code_set(inline_match.group(1)))

        if in_header:
            if not stripped:
                continue
            if _STANDALONE_COMMENT_RE.match(line):
                hdr_match = _HEADER_DIRECTIVE_RE.match(line)
                if hdr_match:
                    for key, val in _KV_RE.findall(hdr_match.group(1)):
                        _apply_header_kv(directives, key, val)
                continue
            in_header = False

    return directives
