"""Tests for dual Earley/LALR(1) validator and exhaustive conflict inspection."""

from lsprotocol.types import DiagnosticSeverity

from lark_parser_language_server.document import LarkDocument
from lark_parser_language_server.workspace import WorkspaceIndex


class TestLALRAnalyzer:
    def test_default_earley_mode_accepts_non_lalr_grammar(self):
        src = 'start: a "x" | b "x"\na: "y"\nb: "y"\n'
        doc = LarkDocument("file:///nonlalr.lark", src)
        assert doc.get_diagnostics() == []

    def test_lalr_mode_reports_reduce_reduce_and_shift_reduce_conflicts(self):
        src = (
            "// lark-lint: parser=lalr\n"
            "start: rr | sr\n"
            'rr: a "x" | b "x"\n'
            'a: "y"\n'
            'b: "y"\n'
            'sr: "z" | sr "+" sr\n'
        )
        doc = LarkDocument("file:///conflicts.lark", src)
        diags = doc.get_diagnostics()
        codes = {d.code for d in diags}

        assert "lalr-reduce-reduce" in codes
        assert "lalr-shift-reduce" in codes
        assert all(d.severity == DiagnosticSeverity.Error for d in diags)
        rr = next(d for d in diags if d.code == "lalr-reduce-reduce")
        assert rr.related_information is not None
        assert len(rr.related_information) >= 2

    def test_both_mode_emits_warnings_for_lalr_conflicts(self):
        src = 'start: a "x" | b "x"\na: "y"\nb: "y"\n'
        idx = WorkspaceIndex()
        idx.analysis_parser = "both"
        doc = idx.open_document("file:///both.lark", src)
        diags = doc.get_diagnostics()

        assert any(d.code == "lalr-reduce-reduce" for d in diags)
        assert all(d.severity == DiagnosticSeverity.Warning for d in diags)

    def test_missing_explicit_lint_start_rule_reports_error(self):
        src = '// lark-lint: start=nonexistent\nstart: "a"\n'
        doc = LarkDocument("file:///missing_start.lark", src)
        diags = doc.get_diagnostics()
        assert any(d.code == "missing-start-rule" for d in diags)
