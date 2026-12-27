"""Shared helpers for visualization and playground serializers."""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from lark_parser_language_server.document import LarkDocument
    from lark_parser_language_server.symbol_table.symbol import Range as SymbolRange


def serialize_symbol_range(rng: SymbolRange) -> dict[str, dict[str, int]]:
    """Serialize a ``SymbolRange`` into an LSP 0-based start/end mapping."""
    return {
        "start": {"line": rng.start.line, "character": rng.start.column},
        "end": {"line": rng.end.line, "character": rng.end.column},
    }


def is_stdlib_document(doc: LarkDocument) -> bool:
    """Return True if ``doc`` originates from Lark's bundled stdlib grammars."""
    if doc._source_path is None:
        return False
    from lark_parser_language_server.workspace import STDLIB_GRAMMARS_DIR

    try:
        doc._source_path.resolve().relative_to(STDLIB_GRAMMARS_DIR)
        return True
    except ValueError:
        return False
