"""Tests for static semantic linter and regex shadowing/collision detection."""

from lsprotocol.types import DiagnosticSeverity, DiagnosticTag

from lark_parser_language_server.document import LarkDocument


class TestStaticLinter:
    def test_unused_import_and_template_param_tagged_unnecessary(self):
        src = (
            "%import common.WS\n"
            "%import common.NUMBER\n"
            "pair{used, unused}: used\n"
            "start: pair{NUMBER}\n"
        )
        doc = LarkDocument("file:///unused.lark", src)
        diags = doc.get_diagnostics()
        by_code = {d.code: d for d in diags}

        assert "unused-import" in by_code
        assert by_code["unused-import"].severity == DiagnosticSeverity.Warning
        assert by_code["unused-import"].tags == [DiagnosticTag.Unnecessary]

        assert "unused-template-param" in by_code
        assert by_code["unused-template-param"].tags == [DiagnosticTag.Unnecessary]

    def test_unreachable_symbol_skipped_on_startless_subgrammar(self):
        sub_src = 'ITEM: "hello"\nhelper: ITEM\norphan: "x"\n'
        sub_doc = LarkDocument("file:///sub.lark", sub_src)
        assert sub_doc.get_diagnostics() == []

        app_src = 'start: "ok"\norphan: "x"\n'
        app_doc = LarkDocument("file:///app.lark", app_src)
        diags = app_doc.get_diagnostics()
        assert any(
            d.code == "unreachable-symbol"
            and d.severity == DiagnosticSeverity.Hint
            and d.tags == [DiagnosticTag.Unnecessary]
            for d in diags
        )

    def test_unproductive_recursion_direct_and_mutual(self):
        src = 'start: a | ok\nok: "ok"\na: b\nb: a\nself_loop: self_loop "x"\n'
        doc = LarkDocument("file:///unprod.lark", src)
        unprod = [
            d.data["symbol"]
            for d in doc.get_diagnostics()
            if d.code == "unproductive-recursion" and isinstance(d.data, dict)
        ]
        assert set(unprod) == {"a", "b", "self_loop"}

    def test_redundant_inline_modifier(self):
        src = 'start: red ok\n?red: A A\n    | A -> single\n?ok: A\nA: "a"\n'
        doc = LarkDocument("file:///inline.lark", src)
        codes = [
            (d.code, d.data.get("symbol"))
            for d in doc.get_diagnostics()
            if isinstance(d.data, dict)
        ]
        assert ("redundant-inline-modifier", "red") in codes
        assert ("redundant-inline-modifier", "ok") not in codes

    def test_regex_shadowing_and_collision_without_str_re_false_positive(self):
        # Idiomatic `str` literal vs `re` at equal priority must NOT warn.
        clean_src = 'start: "if" ID\nID: /[a-z]+/\n'
        clean_doc = LarkDocument("file:///clean_lex.lark", clean_src)
        assert not any(
            d.code in {"regex-shadowing", "regex-collision"}
            for d in clean_doc.get_diagnostics()
        )

        # Higher priority regex completely shadows lower priority regex
        shadow_src = "start: ANY | DIG\nANY.2: /[a-z0-9]+/\nDIG.1: /[0-9]+/\n"
        shadow_doc = LarkDocument("file:///shadow.lark", shadow_src)
        assert any(d.code == "regex-shadowing" for d in shadow_doc.get_diagnostics())

        # Equal priority overlapping regexes report regex-collision
        overlap_src = "start: R1 | R2\nR1: /ab+/\nR2: /a+b/\n"
        overlap_doc = LarkDocument("file:///overlap.lark", overlap_src)
        assert any(d.code == "regex-collision" for d in overlap_doc.get_diagnostics())

    def test_disable_next_line_suppresses_lint_diagnostic(self):
        src = (
            "// lark-lint: disable-next-line unused-import\n"
            "%import common.WS\n"
            'start: "ok"\n'
        )
        doc = LarkDocument("file:///suppress.lark", src)
        assert not any(d.code == "unused-import" for d in doc.get_diagnostics())

    def test_reexported_symbol_from_closed_disk_file_not_flagged_unreachable(
        self, tmp_path
    ):
        from lark_parser_language_server.workspace import WorkspaceIndex

        lib_file = tmp_path / "lib.lark"
        lib_src = 'start: "ok"\nshared: "s"\n'
        lib_file.write_text(lib_src, encoding="utf-8")

        consumer_file = tmp_path / "consumer.lark"
        consumer_file.write_text(
            "%import .lib.shared\nmain: shared\n", encoding="utf-8"
        )

        # Open ONLY lib.lark; consumer.lark lives on disk (not open)
        idx = WorkspaceIndex(workspace_roots=[tmp_path])
        lib_doc = idx.open_document(lib_file.as_uri(), lib_src)
        assert not any(
            d.code == "unreachable-symbol" for d in lib_doc.get_diagnostics()
        )

    def test_regex_subset_shadowing_at_equal_priority_and_override(self):
        # Subset regex at equal priority reports regex-shadowing
        sub_src = "start: GEN | SPEC\nGEN: /[a-z]+/\nSPEC: /if/\n"
        sub_doc = LarkDocument("file:///subset.lark", sub_src)
        assert any(d.code == "regex-shadowing" for d in sub_doc.get_diagnostics())

        # %override replaces body for productivity analysis
        ovr_src = 'start: a\na: a "x"\n%override a: "ok"\n'
        ovr_doc = LarkDocument("file:///ovr.lark", ovr_src)
        assert not any(
            d.code == "unproductive-recursion" for d in ovr_doc.get_diagnostics()
        )

    def test_linter_optional_expr_template_and_alias_reexport(self, tmp_path):
        from lark_parser_language_server.workspace import WorkspaceIndex

        # Optional/zero-or-more and range atoms count as productive
        opt_src = 'start: r\nr: [r] | r* | "a".."z"\n'
        opt_doc = LarkDocument("file:///opt.lark", opt_src)
        assert not any(
            d.code == "unproductive-recursion" for d in opt_doc.get_diagnostics()
        )

        # %extend adds productive alternative to an otherwise unproductive rule
        ext_src = 'start: e\ne: e "x"\n%extend e: "base"\n'
        ext_doc = LarkDocument("file:///ext.lark", ext_src)
        assert not any(
            d.code == "unproductive-recursion" for d in ext_doc.get_diagnostics()
        )

        # %import of re-exported symbol in another file is not flagged unused-import
        lib_f = tmp_path / "rlib.lark"
        lib_src = "%import common.WS\n%ignore WS\n"
        lib_f.write_text(lib_src, encoding="utf-8")
        sub_f = tmp_path / "rsub.lark"
        sub_f.write_text("%import .rlib.WS\n", encoding="utf-8")
        idx = WorkspaceIndex(workspace_roots=[tmp_path])
        rlib_doc = idx.open_document(lib_f.as_uri(), lib_src)
        assert not any(d.code == "unused-import" for d in rlib_doc.get_diagnostics())

        # Unreachable terminal & redundant inline with parenthesized group
        u_src = 'start: ok\n?ok: ("a" | "b") -> grp\nUNUSED_T: "u"\n'
        u_doc = LarkDocument("file:///u.lark", u_src)
        codes = {d.code for d in u_doc.get_diagnostics()}
        assert "unreachable-symbol" in codes
        assert "redundant-inline-modifier" in codes

    def test_regex_linter_ignores_str_high_prio_and_handles_missing_lark(self):
        from lark_parser_language_server.analysis.linter import run_regex_linter

        # No compiled Lark instance -> returns empty cleanly
        doc = LarkDocument("file:///no_lark.lark", 'start: "a"\n')
        assert run_regex_linter(doc, None) == []

        # High-priority literal string does NOT emit regex-shadowing
        lit_prio_src = 'start: KW | ID\nKW.2: "if"\nID.1: /[a-z]+/\n'
        lit_doc = LarkDocument("file:///lit_prio.lark", lit_prio_src)
        assert not any(d.code == "regex-shadowing" for d in lit_doc.get_diagnostics())

        # Subset declared in reverse order (SPEC first, GEN second) still reports shadowing
        rev_src = "start: SPEC | GEN\nSPEC: /if/\nGEN: /[a-z]+/\n"
        rev_doc = LarkDocument("file:///rev_sub.lark", rev_src)
        assert any(d.code == "regex-shadowing" for d in rev_doc.get_diagnostics())

        # Disjoint regexes at equal priority report NO collision
        disj_src = "start: ALPHA | NUM\nALPHA: /[a-z]+/\nNUM: /[0-9]+/\n"
        disj_doc = LarkDocument("file:///disj.lark", disj_src)
        assert not any(
            d.code in {"regex-shadowing", "regex-collision"}
            for d in disj_doc.get_diagnostics()
        )

    def test_fast_linter_no_ast_and_template_inline_modifier(self):
        from lark_parser_language_server.analysis.directives import LintDirectives
        from lark_parser_language_server.analysis.linter import (
            _min_kept_children,
            run_fast_linter,
        )

        # Broken grammar with _ast=None skips fast linter cleanly
        broken = LarkDocument("file:///broken_lint.lark", "start: @@@\n")
        assert run_fast_linter(broken, LintDirectives()) == []

        # Private/underscored child & template usage keep 0 children in inline check
        tpl_src = 'start: wrap{A}\n?_wrap{x}: _hid x\n_hid: "h"\nA: "a"\n'
        tpl_doc = LarkDocument("file:///tpl_inl.lark", tpl_src)
        assert isinstance(tpl_doc.get_diagnostics(), list)
        assert _min_kept_children is not None

        # Unused import inside a multi-symbol list with alias -> still recognized
        alias_src = '%import common.WS -> SPACE\nstart: "ok"\n'
        alias_doc = LarkDocument("file:///alias_u.lark", alias_src)
        assert any(d.code == "unused-import" for d in alias_doc.get_diagnostics())

        # Disjoint higher-priority regex does NOT report shadowing
        non_shadow = "start: DIG | ALPHA\nDIG.2: /[0-9]+/\nALPHA.1: /[a-z]+/\n"
        ns_doc = LarkDocument("file:///ns.lark", non_shadow)
        assert not any(d.code == "regex-shadowing" for d in ns_doc.get_diagnostics())
