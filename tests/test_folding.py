"""Tests for syntax-aware folding ranges."""

from lsprotocol.types import FoldingRangeKind

from lark_parser_language_server.document import LarkDocument
from lark_parser_language_server.folding import compute_folding_ranges


def _ranges_as_tuples(
    doc: LarkDocument,
) -> list[tuple[int, int, FoldingRangeKind | None]]:
    return [(r.start_line, r.end_line, r.kind) for r in doc.get_folding_ranges()]


class TestFoldingRanges:
    def test_empty_document(self):
        assert compute_folding_ranges(None, []) == []

    def test_multiline_rule_term_override_extend(self):
        source = (
            "start: expr\n"
            "\n"
            'expr: "a"\n'
            '    | "b"\n'
            "\n"
            "NUMBER: /\n"
            "    [0-9]+\n"
            "/x\n"
            "\n"
            '%override expr: "c"\n'
            '    | "d"\n'
            "\n"
            '%extend expr: "e"\n'
            '    | "f"\n'
        )
        doc = LarkDocument("file:///fold.lark", source)
        tuples = _ranges_as_tuples(doc)

        assert (2, 3, None) in tuples
        assert (5, 7, None) in tuples
        assert (9, 10, None) in tuples
        assert (12, 13, None) in tuples

    def test_grouped_and_multiline_imports(self):
        source = (
            "%import common.WS\n"
            "// separator comment\n"
            "%import common.NUMBER\n"
            "%import common ( \\\n"
            "    LETTER, \\\n"
            "    DIGIT \\\n"
            ")\n"
            "start: NUMBER LETTER DIGIT\n"
            "%ignore WS\n"
        )
        doc = LarkDocument("file:///imports.lark", source)
        tuples = _ranges_as_tuples(doc)

        # Single multiline import folds as Imports
        assert (3, 6, FoldingRangeKind.Imports) in tuples
        # Whole consecutive import group folds as Imports
        assert (0, 6, FoldingRangeKind.Imports) in tuples

    def test_comment_blocks_and_nested_regions(self):
        source = (
            "// #region Outer\n"
            "// comment line 1\n"
            "// comment line 2\n"
            "# #region Inner\n"
            "# inner 1\n"
            "# inner 2\n"
            "# #endregion\n"
            "// #endregion\n"
            "// lark-fmt: off\n"
            'raw: "a"   |   "b"\n'
            "// lark-fmt: on\n"
            "// lark-formatter: off\n"
            'raw2: "c"  |   "d"\n'
            "// lark-formatter: on\n"
            "start: raw raw2\n"
        )
        doc = LarkDocument("file:///regions.lark", source)
        tuples = _ranges_as_tuples(doc)

        assert (0, 7, FoldingRangeKind.Region) in tuples
        assert (3, 6, FoldingRangeKind.Region) in tuples
        assert (1, 2, FoldingRangeKind.Comment) in tuples
        assert (4, 5, FoldingRangeKind.Comment) in tuples
        assert (8, 10, FoldingRangeKind.Region) in tuples
        assert (11, 13, FoldingRangeKind.Region) in tuples

    def test_trailing_comments_not_absorbed_into_rule_fold(self):
        source = (
            'expr: "a"\n'
            '    | "b"\n'
            "\n"
            "// header for next rule\n"
            "// second line\n"
            "start: expr\n"
        )
        doc = LarkDocument("file:///trim.lark", source)
        tuples = _ranges_as_tuples(doc)

        assert (0, 1, None) in tuples
        assert (3, 4, FoldingRangeKind.Comment) in tuples

    def test_empty_doc_unclosed_regions_and_disjoint_import_groups(self):
        from lark_parser_language_server.folding import compute_folding_ranges

        assert compute_folding_ranges(None, []) == []

        src = (
            "%import common.WS\n"
            "%import common.NUMBER\n"
            "start: NUMBER\n"
            "%import common.WORD\n"
            "%import common.LETTER\n"
            "// region unclosed\n"
            "// lark-fmt: off\n"
            'raw: "x"\n'
        )
        doc = LarkDocument("file:///disjoint.lark", src)
        tuples = _ranges_as_tuples(doc)
        assert (0, 1, FoldingRangeKind.Imports) in tuples
        assert (3, 4, FoldingRangeKind.Imports) in tuples


def test_folding_imports_separated_by_comments():
    from lark_parser_language_server.document import LarkDocument
    from lark_parser_language_server.folding import compute_folding_ranges

    src = (
        "%import common.NUMBER\n"
        "// comment between imports\n"
        "%import common.WORD\n"
        "start: NUMBER WORD\n"
        "%import common.WS\n"
    )
    doc = LarkDocument("file:///fold_imp.lark", src)
    ranges = compute_folding_ranges(doc._effective_ast(), doc.lines)
    assert any(r.start_line == 0 and r.end_line == 2 for r in ranges)
