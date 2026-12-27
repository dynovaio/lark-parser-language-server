"""Tests for hybrid lexical + AST semantic token highlighting."""

from lsprotocol.types import Position, Range

from lark_parser_language_server.document import LarkDocument
from lark_parser_language_server.semantic_tokens import (
    TOKEN_MODIFIERS,
    TOKEN_TYPES,
    compute_semantic_tokens,
)


def _decode_tokens(
    data: list[int], lines: list[str]
) -> list[tuple[str, str, set[str]]]:
    """Decode delta-encoded LSP SemanticTokens into (text, type, modifiers)."""
    line = 0
    col = 0
    decoded: list[tuple[str, str, set[str]]] = []
    for i in range(0, len(data), 5):
        delta_line, delta_start, length, type_idx, mod_mask = data[i : i + 5]
        line += delta_line
        col = col + delta_start if delta_line == 0 else delta_start
        text = lines[line][col : col + length]
        mods = {
            TOKEN_MODIFIERS[bit]
            for bit in range(len(TOKEN_MODIFIERS))
            if mod_mask & (1 << bit)
        }
        decoded.append((text, TOKEN_TYPES[type_idx], mods))
    return decoded


class TestSemanticTokens:
    def test_empty_document(self):
        doc = LarkDocument("file:///empty.lark", "")
        assert compute_semantic_tokens(doc).data == []

    def test_full_semantic_classification(self):
        source = (
            "%import common.WS\n"
            "%import common.CNAME -> _IDENT\n"
            "%declare ext_rule\n"
            "?pair{x, y}.2: x y -> pair_node\n"
            "    | x ~ 1..3\n"
            "start: pair{_IDENT} ext_rule\n"
            "%ignore WS\n"
        )
        doc = LarkDocument("file:///sem.lark", source)
        tokens = _decode_tokens(doc.get_semantic_tokens().data, doc.lines)

        def find_all(text: str) -> list[tuple[str, set[str]]]:
            return [(t_type, mods) for txt, t_type, mods in tokens if txt == text]

        # Directives
        assert ("keyword", set()) in find_all("%import")
        assert ("keyword", set()) in find_all("%declare")
        assert ("keyword", set()) in find_all("%ignore")

        # Stdlib namespace & symbols
        assert ("namespace", {"defaultLibrary"}) in find_all("common")
        assert ("class", {"declaration", "defaultLibrary"}) in find_all("WS")
        assert ("class", {"defaultLibrary"}) in find_all("WS")
        assert ("class", {"declaration", "defaultLibrary", "readonly"}) in find_all(
            "_IDENT"
        )

        # %declare abstract rule
        assert ("function", {"declaration", "abstract"}) in find_all("ext_rule")
        assert ("function", {"abstract"}) in find_all("ext_rule")

        # ?inlined rule & modifiers
        assert ("function", {"declaration", "definition", "modification"}) in find_all(
            "pair"
        )
        assert ("operator", set()) in find_all("?")
        assert ("number", set()) in find_all("2")

        # Template parameter declaration & usage
        x_tokens = find_all("x")
        assert ("parameter", {"declaration"}) in x_tokens
        assert x_tokens.count(("parameter", set())) == 2

        # Tree alias -> property
        assert ("property", {"declaration"}) in find_all("pair_node")
        assert ("operator", set()) in find_all("->")

        # Repeat bounds
        assert ("operator", set()) in find_all("~")
        assert ("operator", set()) in find_all("..")
        assert ("number", set()) in find_all("1")
        assert ("number", set()) in find_all("3")

    def test_range_filtering(self):
        source = '%import common.WS\nstart: alpha\nalpha: "a"\n%ignore WS\n'
        doc = LarkDocument("file:///range.lark", source)
        rng = Range(
            start=Position(line=1, character=0), end=Position(line=1, character=12)
        )
        tokens = _decode_tokens(doc.get_semantic_tokens(range_=rng).data, doc.lines)
        texts = [txt for txt, _, _ in tokens]

        assert texts == ["start", "alpha"]

    def test_lexical_fallback_on_incomplete_grammar(self):
        source = "%import common.WS\nstart: @@@\n"
        doc = LarkDocument("file:///broken.lark", source)
        tokens = _decode_tokens(doc.get_semantic_tokens().data, doc.lines)
        texts = [txt for txt, _, _ in tokens]

        assert "%import" in texts
        assert "common" in texts
        assert "WS" in texts
        assert "start" in texts

    def test_combined_modifiers_for_imported_and_extended_symbol(self):
        source = "%import common.NUMBER\n%extend NUMBER: /0x[0-9a-f]+/\nstart: NUMBER\n"
        doc = LarkDocument("file:///combo.lark", source)
        tokens = _decode_tokens(doc.get_semantic_tokens().data, doc.lines)
        usage_tokens = [
            (t_type, mods) for txt, t_type, mods in tokens if txt == "NUMBER"
        ]
        # Last usage on line 3 inherits both defaultLibrary and modification
        assert usage_tokens[-1] == ("class", {"defaultLibrary", "modification"})

    def test_template_parameters_and_override_and_alias_tokens(self):
        source = (
            "sep{item, delim}: item (delim item)*\n"
            'start: sep{WORD, ","} -> root\n'
            "WORD: /[a-z]+/\n"
            "%override WORD: /[A-Za-z]+/\n"
            "%import common.WS -> SPACE\n"
            "%ignore SPACE\n"
        )
        doc = LarkDocument("file:///sem_full.lark", source)
        tokens = _decode_tokens(doc.get_semantic_tokens().data, doc.lines)
        by_text = {(txt, t_type) for txt, t_type, _ in tokens}

        assert ("item", "parameter") in by_text
        assert ("delim", "parameter") in by_text
        assert any(txt == "root" for txt, _ in by_text)
        assert ("SPACE", "class") in by_text

        # Empty document produces zero semantic tokens
        empty = LarkDocument("file:///empty_sem.lark", "")
        assert empty.get_semantic_tokens().data == []
