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
