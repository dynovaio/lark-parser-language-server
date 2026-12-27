"""In-memory standalone Python parser and JSON LALR table generator."""

from __future__ import annotations

import io
import json
from typing import TYPE_CHECKING, Any

import lark
from lark import Lark
from lark.exceptions import LarkError
from lark.grammar import Rule
from lark.lexer import TerminalDef
from lark.tools import standalone as lark_standalone

from lark_parser_language_server.analysis.directives import parse_lint_directives
from lark_parser_language_server.analysis.lalr_analyzer import (
    _build_earley_kwargs,
    _normalize_source_for_validation,
    _select_start_rules,
)

if TYPE_CHECKING:
    from lark_parser_language_server.document import LarkDocument
    from lark_parser_language_server.workspace import WorkspaceIndex

_VALID_FORMATS = {"python", "json"}
_SUPPORTED_LEXERS = {"auto", "contextual", "basic"}


def _error_response(
    *,
    uri: str,
    output_format: str,
    start_rules: list[str],
    lexer: str,
    compress: bool,
    error: str,
) -> dict[str, Any]:
    return {
        "uri": uri,
        "ok": False,
        "error": error,
        "format": output_format,
        "startRules": start_rules,
        "lexer": lexer,
        "compressed": compress,
        "byteLength": 0,
        "lineCount": 0,
        "content": None,
    }


def _validate_options(
    doc: LarkDocument,
    output_format: str,
    lexer: str,
    compress: bool,
) -> tuple[str, str, bool] | dict[str, Any]:
    fmt = output_format.lower() if isinstance(output_format, str) else "python"
    if fmt not in _VALID_FORMATS:
        return _error_response(
            uri=doc.uri,
            output_format=fmt,
            start_rules=[],
            lexer=lexer,
            compress=bool(compress),
            error=(
                f"Unsupported output format {output_format!r}. "
                "Expected 'python' or 'json'."
            ),
        )
    req_lexer = lexer.lower() if isinstance(lexer, str) else "contextual"
    if req_lexer not in _SUPPORTED_LEXERS:
        return _error_response(
            uri=doc.uri,
            output_format=fmt,
            start_rules=[],
            lexer=req_lexer,
            compress=bool(compress),
            error=(
                f"Lexer {lexer!r} is not supported for standalone LALR(1) export. "
                "Use 'contextual', 'basic', or 'auto'."
            ),
        )
    eff_lexer = "contextual" if req_lexer == "auto" else req_lexer
    eff_compress = bool(compress) if fmt == "python" else False
    return fmt, eff_lexer, eff_compress


def _serialize_artifact(
    lark_inst: Lark,
    *,
    fmt: str,
    effective_starts: list[str],
    effective_lexer: str,
    effective_compress: bool,
    keep_all_tokens: bool,
    maybe_placeholders: bool,
) -> str:
    if fmt == "python":
        buf = io.StringIO()
        lark_standalone.gen_standalone(lark_inst, out=buf, compress=effective_compress)
        content = buf.getvalue()
        compile(content, "<lark_standalone>", "exec")
        return content
    data, memo = lark_inst.memo_serialize([TerminalDef, Rule])
    payload = {
        "format": "lark-lalr-v1",
        "larkVersion": lark.__version__,
        "startRules": effective_starts,
        "lexer": effective_lexer,
        "keepAllTokens": bool(keep_all_tokens),
        "maybePlaceholders": bool(maybe_placeholders),
        "data": data,
        "memo": memo,
    }
    return json.dumps(payload, indent=2)


def _compile_and_serialize(
    workspace_index: WorkspaceIndex,
    doc: LarkDocument,
    *,
    fmt: str,
    effective_starts: list[str],
    effective_lexer: str,
    effective_compress: bool,
    keep_all_tokens: bool,
    maybe_placeholders: bool,
) -> dict[str, Any]:
    try:
        lark_inst = Lark(
            _normalize_source_for_validation(doc),
            parser="lalr",
            lexer=effective_lexer,
            start=effective_starts,
            keep_all_tokens=bool(keep_all_tokens),
            maybe_placeholders=bool(maybe_placeholders),
            propagate_positions=False,
            **_build_earley_kwargs(doc, workspace_index),
        )
        if hasattr(lark_inst, "options") and hasattr(lark_inst.options, "import_paths"):
            lark_inst.options.import_paths = []
        content = _serialize_artifact(
            lark_inst,
            fmt=fmt,
            effective_starts=effective_starts,
            effective_lexer=effective_lexer,
            effective_compress=effective_compress,
            keep_all_tokens=keep_all_tokens,
            maybe_placeholders=maybe_placeholders,
        )
    except (LarkError, SyntaxError, TypeError, ValueError) as exc:
        return _error_response(
            uri=doc.uri,
            output_format=fmt,
            start_rules=effective_starts,
            lexer=effective_lexer,
            compress=effective_compress,
            error=str(exc),
        )
    return {
        "uri": doc.uri,
        "ok": True,
        "error": None,
        "format": fmt,
        "startRules": effective_starts,
        "lexer": effective_lexer,
        "compressed": effective_compress,
        "byteLength": len(content.encode("utf-8")),
        "lineCount": content.count("\n") + (1 if content else 0),
        "content": content,
    }


def generate_standalone_artifact(
    workspace_index: WorkspaceIndex,
    doc: LarkDocument,
    *,
    output_format: str = "python",
    start_rules: list[str] | None = None,
    lexer: str = "contextual",
    compress: bool = False,
    keep_all_tokens: bool = False,
    maybe_placeholders: bool = False,
) -> dict[str, Any]:
    """Generate a standalone Python parser or pure JSON LALR(1) table."""
    validated = _validate_options(doc, output_format, lexer, compress)
    if isinstance(validated, dict):
        return validated
    fmt, effective_lexer, effective_compress = validated
    directives = parse_lint_directives(doc.source.splitlines())
    configured_starts = [s for s in (start_rules or []) if isinstance(s, str) and s]
    effective_starts = (
        configured_starts
        or _select_start_rules(doc, directives, workspace_index.analysis_start_rules)[0]
    )
    if not effective_starts:
        return _error_response(
            uri=doc.uri,
            output_format=fmt,
            start_rules=[],
            lexer=effective_lexer,
            compress=effective_compress,
            error="No start rule could be determined for the grammar.",
        )
    return _compile_and_serialize(
        workspace_index,
        doc,
        fmt=fmt,
        effective_starts=effective_starts,
        effective_lexer=effective_lexer,
        effective_compress=effective_compress,
        keep_all_tokens=keep_all_tokens,
        maybe_placeholders=maybe_placeholders,
    )
