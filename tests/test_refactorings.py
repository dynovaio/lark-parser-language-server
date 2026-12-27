"""Tests for AST-based refactorings and lark/refactoringEdits."""

import pytest
from lark import Lark
from lsprotocol.types import Position, Range, TextDocumentEdit, TextEdit
from pygls.exceptions import JsonRpcInvalidParams

from lark_parser_language_server.refactoring.actions import (
    collapse_module_imports,
    convert_to_template,
    execute_refactoring,
    extract_selection,
    extract_to_imported_file,
    inline_import_directive,
    inline_symbol,
    left_factor_rule,
)
from lark_parser_language_server.server import LarkLanguageServer
from lark_parser_language_server.symbol_table.flags import Kind
from lark_parser_language_server.workspace import WorkspaceIndex


def _apply(source: str, edits: list[TextEdit]) -> str:
    lines = source.splitlines(keepends=True)
    for edit in sorted(
        edits,
        key=lambda e: (e.range.start.line, e.range.start.character),
        reverse=True,
    ):
        s_ln, s_ch = edit.range.start.line, edit.range.start.character
        e_ln, e_ch = edit.range.end.line, edit.range.end.character
        if s_ln == e_ln:
            if s_ln == len(lines):
                lines.append(edit.new_text)
            else:
                lines[s_ln] = lines[s_ln][:s_ch] + edit.new_text + lines[s_ln][e_ch:]
        else:
            lines[s_ln : e_ln + 1] = [
                lines[s_ln][:s_ch] + edit.new_text + lines[e_ln][e_ch:]
            ]
    return "".join(lines)


class TestRefactorings:
    def test_extract_rule_and_reject_lowercase_in_terminal(self, tmp_path):
        src = 'start: item "+"\nitem: "a"\n'
        g_file = tmp_path / "ext.lark"
        g_file.write_text(src, encoding="utf-8")
        idx = WorkspaceIndex(workspace_roots=[tmp_path])
        doc = idx.open_document(g_file.as_uri(), src)

        edit = extract_selection(
            idx,
            doc,
            Range(Position(0, 7), Position(0, 15)),
            kind=Kind.RULE,
            new_name="plus_item",
        )
        assert edit.changes is not None
        updated = _apply(src, edit.changes[doc.uri])
        assert "start: plus_item" in updated
        assert 'plus_item : item "+"' in updated
        Lark(updated, parser="earley", start="start").parse("a+")

        with pytest.raises(JsonRpcInvalidParams, match="lowercase"):
            extract_selection(
                idx,
                doc,
                Range(Position(0, 7), Position(0, 15)),
                kind=Kind.TERMINAL,
                new_name="BAD_TERM",
            )

    def test_inline_symbol_with_parenthesization(self, tmp_path):
        src = 'start: choice+\nchoice: "a" | "b"\n'
        g_file = tmp_path / "in.lark"
        g_file.write_text(src, encoding="utf-8")
        idx = WorkspaceIndex(workspace_roots=[tmp_path])
        doc = idx.open_document(g_file.as_uri(), src)

        edit = inline_symbol(idx, doc, "choice", remove_definition=True)
        assert edit.changes is not None
        updated = _apply(src, edit.changes[doc.uri])
        assert 'start: ("a" | "b")+' in updated
        Lark(updated, parser="earley", start="start").parse("ab")

    def test_left_factor_rule_two_branches_and_optional(self, tmp_path):
        src1 = 'start: "a" "b" | "a" "c"\n'
        f1 = tmp_path / "lf1.lark"
        f1.write_text(src1, encoding="utf-8")
        idx = WorkspaceIndex(workspace_roots=[tmp_path])
        d1 = idx.open_document(f1.as_uri(), src1)
        e1 = left_factor_rule(idx, d1, Range(Position(0, 0), Position(0, 5)))
        assert e1.changes is not None
        u1 = _apply(src1, e1.changes[d1.uri])
        assert '"a" ("b"' in u1
        assert '"c")' in u1
        Lark(u1, parser="earley", start="start").parse("ac")

        src2 = 'start: "a" "b" | "a"\n'
        f2 = tmp_path / "lf2.lark"
        f2.write_text(src2, encoding="utf-8")
        d2 = idx.open_document(f2.as_uri(), src2)
        e2 = left_factor_rule(idx, d2, Range(Position(0, 0), Position(0, 5)))
        assert e2.changes is not None
        u2 = _apply(src2, e2.changes[d2.uri])
        assert '"a" ["b"]' in u2
        Lark(u2, parser="earley", start="start").parse("a")

    def test_inline_import_and_collapse_imports(self, tmp_path):
        helper = tmp_path / "helper.lark"
        helper.write_text('_SEP: ","\nitem: "x" _SEP\n', encoding="utf-8")
        main = tmp_path / "main.lark"
        main_src = "%import .helper.item\nstart: item\n"
        main.write_text(main_src, encoding="utf-8")

        idx = WorkspaceIndex(workspace_roots=[tmp_path])
        doc = idx.open_document(main.as_uri(), main_src)
        imp_edit = inline_import_directive(
            idx, doc, Range(Position(0, 0), Position(0, 10))
        )
        assert imp_edit.changes is not None
        updated = _apply(main_src, imp_edit.changes[doc.uri])
        assert "_SEP" in updated
        assert "item :" in updated
        Lark(updated, parser="earley", start="start").parse("x,")

        col_src = (
            "%import common.WS\n%import common.NUMBER\nstart: NUMBER\n%ignore WS\n"
        )
        col_file = tmp_path / "col.lark"
        col_file.write_text(col_src, encoding="utf-8")
        col_doc = idx.open_document(col_file.as_uri(), col_src)
        col_edit = collapse_module_imports(idx, col_doc, "common")
        assert col_edit.changes is not None
        col_updated = _apply(col_src, col_edit.changes[col_doc.uri])
        assert "%import common (NUMBER, WS)" in col_updated

    def test_extract_to_imported_file(self, tmp_path):
        main = tmp_path / "main.lark"
        main_src = '%import common.NUMBER\nstart: pair\npair: NUMBER "," NUMBER\n'
        main.write_text(main_src, encoding="utf-8")
        shared = tmp_path / "shared.lark"

        idx = WorkspaceIndex(workspace_roots=[tmp_path])
        doc = idx.open_document(main.as_uri(), main_src)
        edit = extract_to_imported_file(idx, doc, shared.as_uri(), ["pair"])
        assert edit.document_changes is not None
        assert len(edit.document_changes) == 3

        target_edit = edit.document_changes[1]
        source_edit = edit.document_changes[2]
        assert isinstance(target_edit, TextDocumentEdit)
        assert isinstance(source_edit, TextDocumentEdit)
        assert "%import common.NUMBER\n\npair :" in target_edit.edits[0].new_text
        main_updated = _apply(main_src, source_edit.edits)
        assert "%import .shared.pair" in main_updated

    def test_convert_to_template_and_server_dispatch(self, tmp_path):
        src = 'start: items\nitems: NUM ("," NUM)*\nNUM: /[0-9]+/\n'
        g_file = tmp_path / "tpl.lark"
        g_file.write_text(src, encoding="utf-8")

        idx = WorkspaceIndex(workspace_roots=[tmp_path])
        doc = idx.open_document(g_file.as_uri(), src)
        edit = convert_to_template(
            idx, doc, Range(Position(1, 0), Position(1, 5)), template_name="sep_list"
        )
        assert edit.changes is not None
        updated = _apply(src, edit.changes[doc.uri])
        assert "sep_list{item, sep} : item (sep item)*" in updated
        assert 'items : sep_list{NUM, ","}' in updated
        Lark(updated, parser="earley", start="start").parse("1,2,3")

        server = LarkLanguageServer()
        server.workspace_index.open_document(g_file.as_uri(), src)
        res = server.refactoring_edits_handler()(
            {
                "textDocument": {"uri": g_file.as_uri()},
                "action": "convert_to_template",
                "range": {
                    "start": {"line": 1, "character": 0},
                    "end": {"line": 1, "character": 5},
                },
                "options": {"templateName": "sep_list"},
            }
        )
        assert res.changes is not None

        with pytest.raises(JsonRpcInvalidParams, match="Unknown refactoring"):
            execute_refactoring(
                idx, doc, "unknown_action", Range(Position(0, 0), Position(0, 0))
            )

    def test_inline_symbol_strips_trailing_comments(self, tmp_path):
        src = 'start: helper "b"\nhelper: "a" // trailing comment\n'
        g_file = tmp_path / "cmt.lark"
        g_file.write_text(src, encoding="utf-8")
        idx = WorkspaceIndex(workspace_roots=[tmp_path])
        doc = idx.open_document(g_file.as_uri(), src)

        edit = inline_symbol(idx, doc, "helper", remove_definition=True)
        assert edit.changes is not None
        updated = _apply(src, edit.changes[doc.uri])
        assert 'start: "a" "b"' in updated
        assert "// trailing comment" not in updated
        Lark(updated, parser="earley", start="start").parse("ab")

    def test_extract_terminal_replace_all_uses_lexer_tokens(self, tmp_path):
        src = '// "foo" in comment must stay untouched\nstart: "foo" "foobar" "foo"\n'
        g_file = tmp_path / "lex.lark"
        g_file.write_text(src, encoding="utf-8")
        idx = WorkspaceIndex(workspace_roots=[tmp_path])
        doc = idx.open_document(g_file.as_uri(), src)

        edit = extract_selection(
            idx,
            doc,
            Range(Position(1, 7), Position(1, 12)),
            kind=Kind.TERMINAL,
            new_name="FOO",
            replace_all=True,
        )
        assert edit.changes is not None
        updated = _apply(src, edit.changes[doc.uri])
        assert '// "foo" in comment must stay untouched\n' in updated
        assert 'start: FOO "foobar" FOO\n' in updated
        Lark(updated, parser="earley", start="start").parse("foofoobarfoo")

    def test_execute_refactoring_dict_occurrence_range_and_inferred_extract_symbols(
        self, tmp_path
    ):
        src = 'start: helper helper\nhelper: "x"\n'
        g_file = tmp_path / "exec.lark"
        g_file.write_text(src, encoding="utf-8")
        idx = WorkspaceIndex(workspace_roots=[tmp_path])
        doc = idx.open_document(g_file.as_uri(), src)

        # inline_symbol with dict occurrenceRange
        edit_one = execute_refactoring(
            idx,
            doc,
            "inline_symbol",
            Range(Position(0, 7), Position(0, 13)),
            options={
                "symbol": "helper",
                "occurrenceRange": {
                    "start": {"line": 0, "character": 7},
                    "end": {"line": 0, "character": 13},
                },
                "removeDefinition": False,
            },
        )
        assert edit_one.changes is not None
        updated = _apply(src, edit_one.changes[doc.uri])
        assert 'start: "x" helper\n' in updated

        # extract_to_file infers symbolNames from range when omitted
        shared = tmp_path / "shared.lark"
        ext_edit = execute_refactoring(
            idx,
            doc,
            "extract_to_file",
            Range(Position(1, 0), Position(1, 11)),
            options={"targetUri": shared.as_uri()},
        )
        assert ext_edit.document_changes is not None
        target_edit = ext_edit.document_changes[1]
        assert isinstance(target_edit, TextDocumentEdit)
        assert "helper" in target_edit.edits[0].new_text

    def test_execute_refactoring_dispatch_branches_and_validation_errors(
        self, tmp_path
    ):
        src = (
            "%import common.WS\n"
            "%import common.NUMBER\n"
            'start: NUMBER "a" "b" | NUMBER "a" "c"\n'
            'rec: rec "x" | "y"\n'
            'aliased: "a" -> al\n'
            "param{p}: p\n"
            "%ignore WS\n"
        )
        g_file = tmp_path / "branches.lark"
        g_file.write_text(src, encoding="utf-8")
        idx = WorkspaceIndex(workspace_roots=[tmp_path])
        doc = idx.open_document(g_file.as_uri(), src)

        # Dispatch extract_rule, extract_terminal, left_factor, collapse_imports
        assert execute_refactoring(
            idx,
            doc,
            "extract_rule",
            Range(Position(2, 14), Position(2, 21)),
            options={"newName": "ab_pair"},
        ).changes
        assert execute_refactoring(
            idx,
            doc,
            "extract_terminal",
            Range(Position(2, 14), Position(2, 17)),
            options={"newName": "KW_A", "replaceAll": False},
        ).changes
        assert execute_refactoring(
            idx,
            doc,
            "left_factor",
            Range(Position(2, 0), Position(2, 5)),
        ).changes
        assert execute_refactoring(
            idx,
            doc,
            "collapse_imports",
            Range(Position(0, 0), Position(0, 5)),
            options={"modulePath": "common"},
        ).changes

        # Validation error guards
        with pytest.raises(JsonRpcInvalidParams, match="empty"):
            extract_selection(
                idx, doc, Range(Position(0, 0), Position(0, 0)), kind=Kind.RULE
            )
        with pytest.raises(JsonRpcInvalidParams, match="lowercase"):
            extract_selection(
                idx,
                doc,
                Range(Position(2, 0), Position(2, 5)),
                kind=Kind.RULE,
                new_name="UPPER",
            )
        with pytest.raises(JsonRpcInvalidParams, match="already defined"):
            extract_selection(
                idx,
                doc,
                Range(Position(2, 14), Position(2, 17)),
                kind=Kind.RULE,
                new_name="rec",
            )
        with pytest.raises(JsonRpcInvalidParams, match="inline"):
            inline_symbol(idx, doc, "rec")
        with pytest.raises(JsonRpcInvalidParams, match="inline"):
            inline_symbol(idx, doc, "aliased")
        with pytest.raises(JsonRpcInvalidParams, match="inline"):
            inline_symbol(idx, doc, "param")
        with pytest.raises(JsonRpcInvalidParams, match="modulePath"):
            execute_refactoring(
                idx, doc, "collapse_imports", Range(Position(0, 0), Position(0, 0))
            )
        with pytest.raises(JsonRpcInvalidParams, match="targetUri"):
            execute_refactoring(
                idx, doc, "extract_to_file", Range(Position(0, 0), Position(0, 0))
            )
        with pytest.raises(JsonRpcInvalidParams, match="No symbol"):
            execute_refactoring(
                idx, doc, "inline_symbol", Range(Position(0, 0), Position(0, 0))
            )
        with pytest.raises(JsonRpcInvalidParams, match="not on an %import"):
            inline_import_directive(idx, doc, Range(Position(2, 0), Position(2, 5)))
        with pytest.raises(JsonRpcInvalidParams, match="No symbols"):
            extract_to_imported_file(idx, doc, (tmp_path / "x.lark").as_uri(), [])
        with pytest.raises(JsonRpcInvalidParams, match=r"item \(sep item\)"):
            convert_to_template(idx, doc, Range(Position(2, 0), Position(2, 5)))

    def test_strip_comments_regex_escapes_and_unique_names(self, tmp_path):
        from types import SimpleNamespace

        from lark_parser_language_server.refactoring.actions import (
            _coerce_lsp_range,
            _strip_comments_from_text,
            _unique_name,
        )

        # Handles escaped quotes, regexes containing //, and # comments
        assert (
            _strip_comments_from_text(r'"a\"b" /x\/y/ # hash comment' + "\n// c\nend")
            == r'"a\"b" /x\/y/ ' + "\n\nend"
        )

        # _coerce_lsp_range handles None, Range, dict, and attribute objects
        assert _coerce_lsp_range(None) is None
        r = Range(Position(1, 2), Position(1, 5))
        assert _coerce_lsp_range(r) is r
        assert (
            _coerce_lsp_range(
                SimpleNamespace(
                    start=SimpleNamespace(line=1, character=2),
                    end=SimpleNamespace(line=1, character=5),
                )
            )
            == r
        )

        # _unique_name appends numeric suffix on collisions
        src = 'start: extracted_rule extracted_rule_1\nextracted_rule: "a"\nextracted_rule_1: "b"\n'
        g_file = tmp_path / "uniq.lark"
        g_file.write_text(src, encoding="utf-8")
        idx = WorkspaceIndex(workspace_roots=[tmp_path])
        doc = idx.open_document(g_file.as_uri(), src)
        assert _unique_name(doc, "extracted_rule") == "extracted_rule_2"

        # Inline refuses symbols referenced externally
        ext_file = tmp_path / "consumer.lark"
        ext_file.write_text("%import .uniq.extracted_rule\n", encoding="utf-8")
        with pytest.raises(JsonRpcInvalidParams, match="other workspace files"):
            inline_symbol(idx, doc, "extracted_rule", remove_definition=True)

    def test_left_factor_alias_empty_suffix_and_import_inline_errors(self, tmp_path):
        from lark_parser_language_server.refactoring.actions import (
            can_inline_symbol,
            collapse_module_imports,
        )

        # Shared alias + empty suffix builds optional tail `[...]` with `-> alias`
        src = (
            "start: item\n"
            'item: "a" -> same\n'
            '    | "a" "b" -> same\n'
            '    | "c" -> other\n'
            'unfactorable: "x" | "y"\n'
            "%import common.WS\n"
            "%ignore WS\n"
        )
        g_file = tmp_path / "lf.lark"
        g_file.write_text(src, encoding="utf-8")
        idx = WorkspaceIndex(workspace_roots=[tmp_path])
        doc = idx.open_document(g_file.as_uri(), src)

        edit = left_factor_rule(idx, doc, Range(Position(1, 0), Position(1, 4)))
        assert edit.changes is not None
        factored = _apply(src, edit.changes[doc.uri])
        assert "-> same" in factored
        assert '"b"' in factored

        # Unfactorable rule raises clean error
        with pytest.raises(JsonRpcInvalidParams, match="no alternatives sharing"):
            left_factor_rule(idx, doc, Range(Position(4, 0), Position(4, 5)))

        # Collapse with < 2 imports raises
        with pytest.raises(JsonRpcInvalidParams, match="Less than 2"):
            collapse_module_imports(idx, doc, "common")

        # Inline %import on unresolvable module raises
        bad_imp = "%import .no_such_module.foo\nstart: foo\n"
        bad_file = tmp_path / "bad_imp.lark"
        bad_file.write_text(bad_imp, encoding="utf-8")
        bad_doc = idx.open_document(bad_file.as_uri(), bad_imp)
        with pytest.raises(JsonRpcInvalidParams, match="Could not resolve"):
            inline_import_directive(idx, bad_doc, Range(Position(0, 0), Position(0, 7)))

        # can_inline_symbol returns False for missing / imported symbols
        assert can_inline_symbol(doc, "does_not_exist") is False
        assert can_inline_symbol(doc, "WS") is False

        # extract_to_imported_file rejects non-file URIs and imported symbols
        with pytest.raises(JsonRpcInvalidParams, match="file://"):
            extract_to_imported_file(idx, doc, "untitled:target", ["item"])
        with pytest.raises(JsonRpcInvalidParams, match="not found"):
            extract_to_imported_file(idx, doc, (tmp_path / "t.lark").as_uri(), ["WS"])

    def test_convert_to_template_validation_and_execute_unknown_action(self, tmp_path):
        src = (
            "start: a | b | c\n"
            'a: "x" "y"\n'
            'b: "x" "y" "z"\n'
            'c: "x" ("y" "z" "w")*\n'
            'good: ITEM ("," ITEM)+\n'
            "ITEM: /[a-z]+/\n"
        )
        g_file = tmp_path / "tpl_val.lark"
        g_file.write_text(src, encoding="utf-8")
        idx = WorkspaceIndex(workspace_roots=[tmp_path])
        doc = idx.open_document(g_file.as_uri(), src)

        for line in (1, 2, 3):
            with pytest.raises(JsonRpcInvalidParams, match="separated-list"):
                convert_to_template(
                    idx, doc, Range(Position(line, 0), Position(line, 1))
                )

        edit = convert_to_template(idx, doc, Range(Position(4, 0), Position(4, 4)))
        assert edit.changes is not None
        assert "sep_list{ITEM" in _apply(src, edit.changes[doc.uri])

        # Unknown refactoring action raises clean JsonRpcInvalidParams
        with pytest.raises(JsonRpcInvalidParams, match="Unknown refactoring"):
            execute_refactoring(
                idx, doc, "not_a_real_action", Range(Position(0, 0), Position(0, 0))
            )

        # Inline with dict occurrenceRange succeeds via execute_refactoring
        in_src = 'start: h h\nh: "ok"\n'
        in_file = tmp_path / "in_dict.lark"
        in_file.write_text(in_src, encoding="utf-8")
        in_doc = idx.open_document(in_file.as_uri(), in_src)
        in_edit = execute_refactoring(
            idx,
            in_doc,
            "inline_symbol",
            Range(Position(0, 7), Position(0, 8)),
            options={
                "symbol": "h",
                "occurrenceRange": {
                    "start": {"line": 0, "character": 7},
                    "end": {"line": 0, "character": 8},
                },
                "removeDefinition": False,
            },
        )
        assert in_edit.changes is not None
        assert 'start: "ok" h\n' in _apply(in_src, in_edit.changes[in_doc.uri])

        # extract_to_file infers symbols from lsp_range when symbolNames omitted
        out_file = tmp_path / "extracted.lark"
        ext_edit = execute_refactoring(
            idx,
            in_doc,
            "extract_to_file",
            Range(Position(1, 0), Position(1, 4)),
            options={"targetUri": out_file.as_uri()},
        )
        assert ext_edit.document_changes is not None
