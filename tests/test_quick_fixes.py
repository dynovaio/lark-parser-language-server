"""Tests for LSP Quick Fixes and CodeAction filtering."""

from lsprotocol.types import (
    CodeActionContext,
    CodeActionKind,
    Position,
    Range,
    TextEdit,
)

from lark_parser_language_server.document import LarkDocument
from lark_parser_language_server.refactoring.quick_fixes import compute_code_actions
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


class TestQuickFixes:
    def test_auto_import_from_common_and_stub_creation(self, tmp_path):
        src = "start: NUMBER missing_rule\n"
        g_file = tmp_path / "auto.lark"
        g_file.write_text(src, encoding="utf-8")
        idx = WorkspaceIndex(workspace_roots=[tmp_path])
        doc = idx.open_document(g_file.as_uri(), src)

        actions = compute_code_actions(
            idx,
            doc,
            Range(Position(0, 7), Position(0, 13)),
            CodeActionContext(diagnostics=doc.get_diagnostics()),
        )
        imp_action = next(
            a for a in actions if a.title == "Import 'NUMBER' from 'common'"
        )
        assert imp_action.is_preferred is True
        assert imp_action.edit is not None and imp_action.edit.changes is not None
        updated = _apply(src, imp_action.edit.changes[doc.uri])
        assert "%import common.NUMBER\n" in updated

        stub_actions = compute_code_actions(
            idx,
            doc,
            Range(Position(0, 14), Position(0, 26)),
            CodeActionContext(diagnostics=doc.get_diagnostics()),
        )
        stub = next(a for a in stub_actions if "Create rule 'missing_rule'" in a.title)
        assert stub.edit is not None and stub.edit.changes is not None
        stub_updated = _apply(src, stub.edit.changes[doc.uri])
        assert 'missing_rule : "TODO"' in stub_updated

    def test_remove_unused_import_in_multi_symbol_list(self, tmp_path):
        src = "%import common (NUMBER, WS, CNAME)\nstart: NUMBER CNAME\n"
        g_file = tmp_path / "rm.lark"
        g_file.write_text(src, encoding="utf-8")
        idx = WorkspaceIndex(workspace_roots=[tmp_path])
        doc = idx.open_document(g_file.as_uri(), src)

        actions = compute_code_actions(
            idx,
            doc,
            Range(Position(0, 24), Position(0, 26)),
            CodeActionContext(diagnostics=doc.get_diagnostics()),
        )
        rm = next(a for a in actions if a.title == "Remove unused import 'WS'")
        assert rm.edit is not None and rm.edit.changes is not None
        updated = _apply(src, rm.edit.changes[doc.uri])
        assert "%import common (NUMBER, CNAME)" in updated
        assert LarkDocument(g_file.as_uri(), updated).get_diagnostics() == []

    def test_remove_unused_param_redundant_inline_and_suppress(self, tmp_path):
        src = 'pair{used, extra}: used\n?red: A A\nstart: pair{A} red\nA: "a"\n'
        g_file = tmp_path / "fixes.lark"
        g_file.write_text(src, encoding="utf-8")
        idx = WorkspaceIndex(workspace_roots=[tmp_path])
        doc = idx.open_document(g_file.as_uri(), src)

        # Remove unused template param
        p_actions = compute_code_actions(
            idx,
            doc,
            Range(Position(0, 11), Position(0, 16)),
            CodeActionContext(diagnostics=[], only=[CodeActionKind.QuickFix]),
        )
        rm_p = next(
            a for a in p_actions if "Remove unused parameter 'extra'" in a.title
        )
        assert rm_p.edit is not None and rm_p.edit.changes is not None
        assert "pair{used}: used" in _apply(src, rm_p.edit.changes[doc.uri])

        # Suppress action present for unused-template-param
        sup = next(
            a for a in p_actions if "Suppress 'unused-template-param'" in a.title
        )
        assert sup.edit is not None and sup.edit.changes is not None
        sup_updated = _apply(src, sup.edit.changes[doc.uri])
        assert "// lark-lint: disable-next-line unused-template-param" in sup_updated
        assert not any(
            d.code == "unused-template-param"
            for d in LarkDocument(g_file.as_uri(), sup_updated).get_diagnostics()
        )

        # Remove redundant `?`
        q_actions = compute_code_actions(
            idx,
            doc,
            Range(Position(1, 1), Position(1, 4)),
            CodeActionContext(diagnostics=[], only=[CodeActionKind.QuickFix]),
        )
        rm_q = next(a for a in q_actions if "Remove redundant '?'" in a.title)
        assert rm_q.edit is not None and rm_q.edit.changes is not None
        assert "\nred: A A\n" in _apply(src, rm_q.edit.changes[doc.uri])
