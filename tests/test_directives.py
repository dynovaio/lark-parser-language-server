"""Tests for per-file // lark-lint: directives and suppressions."""

from lsprotocol.types import Diagnostic, DiagnosticSeverity, Position, Range

from lark_parser_language_server.analysis.directives import parse_lint_directives


def _diag(code: str, line: int) -> Diagnostic:
    return Diagnostic(
        range=Range(
            start=Position(line=line, character=0),
            end=Position(line=line, character=4),
        ),
        message=f"msg {code}",
        severity=DiagnosticSeverity.Warning,
        source="lark-parser-language-server",
        code=code,
    )


class TestLintDirectives:
    def test_parse_header_options(self):
        lines = [
            "// lark-lint: parser=lalr, start=program|expr, lexer=contextual",
            "# lark-lint: ignore=unreachable-symbol|regex-shadowing",
            "",
            'program: "a"',
        ]
        d = parse_lint_directives(lines)
        assert d.parser == "lalr"
        assert d.start_rules == ["program", "expr"]
        assert d.lexer == "contextual"
        assert d.ignored_codes == {"unreachable-symbol", "regex-shadowing"}

    def test_header_stops_at_first_statement(self):
        lines = [
            'start: "a"',
            "// lark-lint: parser=lalr",
        ]
        d = parse_lint_directives(lines)
        assert d.parser is None

    def test_disable_next_line_and_disable_line(self):
        lines = [
            "// lark-lint: disable-next-line unused-import",
            "%import common.WS",
            'a: "x" // lark-lint: disable-line unreachable-symbol',
            "// lark-lint: disable-next-line",
            'b: "y"',
        ]
        d = parse_lint_directives(lines)
        assert d.is_suppressed("unused-import", 1) is True
        assert d.is_suppressed("other-code", 1) is False
        assert d.is_suppressed("unreachable-symbol", 2) is True
        assert d.is_suppressed("any-code", 4) is True

        diags = [
            _diag("unused-import", 1),
            _diag("unreachable-symbol", 2),
            _diag("other", 4),
            _diag("kept", 3),
        ]
        kept = d.filter_diagnostics(diags)
        assert [x.code for x in kept] == ["kept"]

    def test_all_parser_modes_and_edge_cases(self):
        lines = [
            "// lark-lint: parser=earley, lexer=basic, ignore=all",
            "# lark-lint: parser=both, start=root",
            "// lark-lint: parser=invalid, lexer=unknown",
            "// lark-lint: disable-next-line [   ]",
            'root: "x"',
        ]
        d = parse_lint_directives(lines)
        assert d.parser == "both"
        assert d.lexer == "basic"
        assert d.start_rules == ["root"]
        assert "*" in d.ignored_codes
        assert d.is_suppressed(None, 0) is False
        assert d.is_suppressed("any-code", 0) is True
        assert d.is_suppressed("any-code", 4) is True

        # Empty code list on header ignore also resolves to wildcard '*'
        d_empty_ignore = parse_lint_directives(["// lark-lint: ignore=[]", 'a: "x"'])
        assert "*" in d_empty_ignore.ignored_codes

        # Negative line suppression is safely ignored
        d_empty_ignore._add_suppression(-1, frozenset({"foo"}))
        assert -1 not in d_empty_ignore.suppressed_lines

        # Diagnostic with code=None is preserved by filter_diagnostics
        no_code_diag = _diag("tmp", 0)
        no_code_diag.code = None
        assert d_empty_ignore.filter_diagnostics([no_code_diag]) == [no_code_diag]

    def test_header_empty_start_and_non_suppressed_line(self):
        d = parse_lint_directives(
            [
                "// lark-lint: start=   , parser=earley",
                "// regular comment",
                'a: "x"',
            ]
        )
        assert d.parser == "earley"
        assert d.start_rules is None
        assert d.is_suppressed("unused-import", 2) is False
