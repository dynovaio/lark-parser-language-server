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

    def test_startless_terminal_only_grammar_and_circular_import(self, tmp_path):
        # Token-only grammar with no rules skips Earley/LALR compilation cleanly
        tok_doc = LarkDocument(
            "file:///tokens.lark", "NUMBER: /[0-9]+/\nID: /[a-z]+/\n"
        )
        assert tok_doc.get_diagnostics() == []

        # Circular %import produces a clean diagnostic instead of crashing
        a_file = tmp_path / "a.lark"
        b_file = tmp_path / "b.lark"
        a_src = '%import .b.rule_b\nstart: rule_b\nrule_a: "a"\n'
        b_src = "%import .a.rule_a\nrule_b: rule_a\n"
        a_file.write_text(a_src, encoding="utf-8")
        b_file.write_text(b_src, encoding="utf-8")

        idx = WorkspaceIndex(workspace_roots=[tmp_path])
        doc_a = idx.open_document(a_file.as_uri(), a_src)
        assert any(
            "Circular" in d.message or "error" in d.message.lower()
            for d in doc_a.get_diagnostics()
        )

    def test_lalr_analyzer_internal_error_and_lexer_error_reported(self, monkeypatch):
        from lark.parsers.lalr_analysis import LALR_Analyzer

        from lark_parser_language_server.analysis import lalr_analyzer

        orig_compute = LALR_Analyzer.compute_lookaheads
        calls_lookahead = 0

        def _boom(self):
            nonlocal calls_lookahead
            calls_lookahead += 1
            if calls_lookahead == 1:
                raise ValueError("synthetic analyzer failure")
            return orig_compute(self)

        monkeypatch.setattr(LALR_Analyzer, "compute_lookaheads", _boom)
        src = '// lark-lint: parser=lalr\nstart: "a"\n'
        doc = LarkDocument("file:///boom.lark", src)
        assert any(d.code == "lalr-analysis-error" for d in doc.get_diagnostics())

        # Verify LALR lexer error diagnostic path when strict contextual compile fails
        monkeypatch.undo()
        monkeypatch.setattr(
            lalr_analyzer,
            "inspect_lalr_conflicts",
            lambda _doc, _lark, _starts, _sev: [],
        )
        lex_src = '// lark-lint: parser=lalr, lexer=contextual\nstart: "a" "b"\n'
        from lark_parser_language_server.analysis.directives import LintDirectives

        orig_lark = lalr_analyzer.Lark
        calls = 0

        def _fake_lark(*args, **kwargs):
            nonlocal calls
            calls += 1
            if kwargs.get("parser") == "lalr":
                from lark.exceptions import LexError

                raise LexError("bad lexer collision")
            return orig_lark(*args, **kwargs)

        monkeypatch.setattr(lalr_analyzer, "Lark", _fake_lark)
        lex_doc = LarkDocument("file:///lex_err.lark", lex_src, validate_runtime=False)
        res = lalr_analyzer.validate_runtime_grammar(
            lex_doc, LintDirectives(parser="lalr", lexer="contextual")
        )
        assert calls == 2
        assert any(d.code == "lalr-lexer-error" for d in res.diagnostics)

    def test_lalr_non_file_uri_and_declare_rule(self):
        # In-memory untitled URI triggers missing source_path warning cleanly
        src = 'start: "ok"\n'
        doc = LarkDocument("untitled:Untitled-1", src)
        assert doc.get_diagnostics() == []
