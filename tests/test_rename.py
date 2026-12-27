"""Tests for safe single- and multi-file LSP rename."""

import pytest
from lsprotocol.types import PrepareRenameResult_Type1, TextEdit
from pygls.exceptions import JsonRpcInvalidParams

from lark_parser_language_server.rename import prepare_rename, rename_symbol
from lark_parser_language_server.workspace import WorkspaceIndex


def _apply_edits(source: str, edits: list[TextEdit]) -> str:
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


class TestRename:
    def test_multi_file_rename_preserves_importers_and_aliases(self, tmp_path):
        base_file = tmp_path / "base.lark"
        base_src = 'expr: "1"\n'
        base_file.write_text(base_src, encoding="utf-8")

        plain_file = tmp_path / "plain.lark"
        plain_src = "%import .base.expr\nstart: expr\n"
        plain_file.write_text(plain_src, encoding="utf-8")

        alias_file = tmp_path / "aliased.lark"
        alias_src = "%import .base.expr -> local_e\nstart: local_e\n"
        alias_file.write_text(alias_src, encoding="utf-8")

        idx = WorkspaceIndex(workspace_roots=[tmp_path])
        base_doc = idx.open_document(base_file.as_uri(), base_src)
        idx.open_document(plain_file.as_uri(), plain_src)
        idx.open_document(alias_file.as_uri(), alias_src)

        prep = prepare_rename(idx, base_doc, 0, 1)
        assert isinstance(prep, PrepareRenameResult_Type1)
        assert prep.placeholder == "expr"

        ws_edit = rename_symbol(idx, base_doc, 0, 1, "atom")
        assert ws_edit.changes is not None

        assert (
            _apply_edits(base_src, ws_edit.changes[base_file.as_uri()]) == 'atom: "1"\n'
        )
        assert (
            _apply_edits(plain_src, ws_edit.changes[plain_file.as_uri()])
            == "%import .base.atom\nstart: atom\n"
        )
        # Aliased importer updates ONLY the imported origin name, keeping `-> local_e`
        assert (
            _apply_edits(alias_src, ws_edit.changes[alias_file.as_uri()])
            == "%import .base.atom -> local_e\nstart: local_e\n"
        )

    def test_rename_rejects_rule_to_terminal_and_collisions(self, tmp_path):
        src = 'start: expr\nexpr: "a"\nother: "b"\n'
        doc_file = tmp_path / "g.lark"
        doc_file.write_text(src, encoding="utf-8")
        idx = WorkspaceIndex(workspace_roots=[tmp_path])
        doc = idx.open_document(doc_file.as_uri(), src)

        with pytest.raises(JsonRpcInvalidParams, match="lowercase"):
            rename_symbol(idx, doc, 1, 1, "EXPR")

        with pytest.raises(JsonRpcInvalidParams, match="already defined"):
            rename_symbol(idx, doc, 1, 1, "other")

    def test_rename_terminal_rejects_lowercase(self, tmp_path):
        src = "start: NUM\nNUM: /[0-9]+/\n"
        doc_file = tmp_path / "t.lark"
        doc_file.write_text(src, encoding="utf-8")
        idx = WorkspaceIndex(workspace_roots=[tmp_path])
        doc = idx.open_document(doc_file.as_uri(), src)

        with pytest.raises(JsonRpcInvalidParams, match="uppercase"):
            rename_symbol(idx, doc, 1, 1, "num")

    def test_stdlib_protection_and_local_stdlib_alias_rename(self, tmp_path):
        src = (
            "%import common.WS\n"
            "%import common.CNAME -> IDENT\n"
            "start: IDENT\n"
            "%ignore WS\n"
        )
        doc_file = tmp_path / "std.lark"
        doc_file.write_text(src, encoding="utf-8")
        idx = WorkspaceIndex(workspace_roots=[tmp_path])
        doc = idx.open_document(doc_file.as_uri(), src)

        # Direct rename of unaliased stdlib symbol is blocked
        with pytest.raises(JsonRpcInvalidParams, match="standard library"):
            prepare_rename(idx, doc, 3, 9)

        # Local alias of stdlib symbol can be renamed without touching common.lark
        ws_edit = rename_symbol(idx, doc, 2, 8, "MY_ID")
        assert ws_edit.changes is not None
        assert list(ws_edit.changes.keys()) == [doc_file.as_uri()]
        updated = _apply_edits(src, ws_edit.changes[doc_file.as_uri()])
        assert "%import common.CNAME -> MY_ID\n" in updated
        assert "start: MY_ID\n" in updated

    def test_template_param_and_tree_alias_local_rename(self, tmp_path):
        src = (
            'pair{item}: item "," item -> pair_node\n'
            "    | item -> pair_node\n"
            "start: pair{A}\n"
            'A: "a"\n'
            'item: "global_untouched"\n'
        )
        doc_file = tmp_path / "local.lark"
        doc_file.write_text(src, encoding="utf-8")
        idx = WorkspaceIndex(workspace_roots=[tmp_path])
        doc = idx.open_document(doc_file.as_uri(), src)

        # Rename template param `item` inside `pair` without touching global `item`
        p_edit = rename_symbol(idx, doc, 0, 13, "elem")
        assert p_edit.changes is not None
        p_updated = _apply_edits(src, p_edit.changes[doc_file.as_uri()])
        assert 'pair{elem}: elem "," elem -> pair_node\n' in p_updated
        assert 'item: "global_untouched"\n' in p_updated

        # Rename tree alias `pair_node` within `pair`
        a_edit = rename_symbol(idx, doc, 0, 31, "my_pair")
        assert a_edit.changes is not None
        a_updated = _apply_edits(src, a_edit.changes[doc_file.as_uri()])
        assert "-> my_pair" in a_updated
        assert "-> pair_node" not in a_updated

        # Invalid uppercase tree alias rejected
        with pytest.raises(JsonRpcInvalidParams, match="lowercase"):
            rename_symbol(idx, doc, 0, 31, "BAD_ALIAS")

    def test_prepare_rename_rejects_import_module_path(self, tmp_path):
        src = "%import common.WS\n%ignore WS\n"
        doc_file = tmp_path / "m.lark"
        doc_file.write_text(src, encoding="utf-8")
        idx = WorkspaceIndex(workspace_roots=[tmp_path])
        doc = idx.open_document(doc_file.as_uri(), src)

        with pytest.raises(JsonRpcInvalidParams, match="module paths"):
            prepare_rename(idx, doc, 0, 10)

    def test_transitive_rename_stops_at_intermediate_alias_boundary(self, tmp_path):
        base_file = tmp_path / "base.lark"
        base_src = 'expr: "1"\n'
        base_file.write_text(base_src, encoding="utf-8")

        mid_file = tmp_path / "mid.lark"
        mid_src = "%import .base.expr -> base_expr\n"
        mid_file.write_text(mid_src, encoding="utf-8")

        main_file = tmp_path / "main.lark"
        main_src = "%import .mid (base_expr)\nstart: base_expr\n"
        main_file.write_text(main_src, encoding="utf-8")

        idx = WorkspaceIndex(workspace_roots=[tmp_path])
        base_doc = idx.open_document(base_file.as_uri(), base_src)
        idx.open_document(mid_file.as_uri(), mid_src)
        idx.open_document(main_file.as_uri(), main_src)

        ws_edit = rename_symbol(idx, base_doc, 0, 1, "arith_expr")
        assert ws_edit.changes is not None
        assert (
            _apply_edits(base_src, ws_edit.changes[base_file.as_uri()])
            == 'arith_expr: "1"\n'
        )
        assert (
            _apply_edits(mid_src, ws_edit.changes[mid_file.as_uri()])
            == "%import .base.arith_expr -> base_expr\n"
        )
        # main.lark must NOT be broken because mid.lark still exports `base_expr`
        assert main_file.as_uri() not in ws_edit.changes

    def test_rename_from_original_name_in_aliased_import(self, tmp_path):
        base_file = tmp_path / "base.lark"
        base_src = 'expr: "1"\n'
        base_file.write_text(base_src, encoding="utf-8")

        mid_file = tmp_path / "mid.lark"
        mid_src = "%import .base.expr -> base_expr\nstart: base_expr\n"
        mid_file.write_text(mid_src, encoding="utf-8")

        idx = WorkspaceIndex(workspace_roots=[tmp_path])
        idx.open_document(base_file.as_uri(), base_src)
        mid_doc = idx.open_document(mid_file.as_uri(), mid_src)

        # Cursor on `expr` (col 15) inside `%import .base.expr -> base_expr`
        prep = prepare_rename(idx, mid_doc, 0, 15)
        assert isinstance(prep, PrepareRenameResult_Type1)
        assert prep.placeholder == "expr"

        ws_edit = rename_symbol(idx, mid_doc, 0, 15, "arith_expr")
        assert ws_edit.changes is not None
        assert (
            _apply_edits(base_src, ws_edit.changes[base_file.as_uri()])
            == 'arith_expr: "1"\n'
        )
        assert (
            _apply_edits(mid_src, ws_edit.changes[mid_file.as_uri()])
            == "%import .base.arith_expr -> base_expr\nstart: base_expr\n"
        )

    def test_rename_empty_name_and_missing_symbol_guards(self, tmp_path):
        src = 'start: expr\nexpr: "a"\n'
        g_file = tmp_path / "edge.lark"
        g_file.write_text(src, encoding="utf-8")
        idx = WorkspaceIndex(workspace_roots=[tmp_path])
        doc = idx.open_document(g_file.as_uri(), src)

        assert prepare_rename(idx, doc, 1, 8) is None
        assert rename_symbol(idx, doc, 1, 8, "x").changes == {}
        with pytest.raises(JsonRpcInvalidParams, match="empty"):
            rename_symbol(idx, doc, 1, 1, "   ")

        # Parameter shadowing & duplicate param collision
        tpl_src = 'pair{a, b}: a b\nglobal_r: "g"\nstart: pair{global_r, global_r}\n'
        tpl_file = tmp_path / "tpl_e.lark"
        tpl_file.write_text(tpl_src, encoding="utf-8")
        tpl_doc = idx.open_document(tpl_file.as_uri(), tpl_src)
        with pytest.raises(JsonRpcInvalidParams, match="already exists"):
            rename_symbol(idx, tpl_doc, 0, 5, "b")
        with pytest.raises(JsonRpcInvalidParams, match="shadow"):
            rename_symbol(idx, tpl_doc, 0, 5, "global_r")

        # Multi-file collision check against non-aliased importer
        base_f = tmp_path / "b2.lark"
        imp_f = tmp_path / "i2.lark"
        base_f.write_text('foo: "f"\n', encoding="utf-8")
        imp_f.write_text(
            '%import .b2.foo\ntaken: "t"\nstart: foo taken\n', encoding="utf-8"
        )
        base_doc = idx.open_document(base_f.as_uri(), base_f.read_text())
        idx.open_document(imp_f.as_uri(), imp_f.read_text())
        with pytest.raises(JsonRpcInvalidParams, match="collides"):
            rename_symbol(idx, base_doc, 0, 1, "taken")

    def test_rename_same_name_and_invalid_terminal_or_rule_casing(self, tmp_path):
        src = 'start: TERM\nTERM: "t"\n'
        g_file = tmp_path / "casing.lark"
        g_file.write_text(src, encoding="utf-8")
        idx = WorkspaceIndex(workspace_roots=[tmp_path])
        doc = idx.open_document(g_file.as_uri(), src)

        # Renaming a rule to uppercase or terminal to lowercase is rejected
        with pytest.raises(JsonRpcInvalidParams):
            rename_symbol(idx, doc, 0, 1, "START")
        with pytest.raises(JsonRpcInvalidParams):
            rename_symbol(idx, doc, 1, 1, "lower_term")

        # Same-name rename succeeds without raising collision error
        same = rename_symbol(idx, doc, 1, 1, "TERM")
        assert same.changes is not None and g_file.as_uri() in same.changes

        # Colliding with a local definition in the origin file raises
        two_src = 'a: "1"\nb: "2"\nstart: a b\n'
        two_file = tmp_path / "two.lark"
        two_file.write_text(two_src, encoding="utf-8")
        two_doc = idx.open_document(two_file.as_uri(), two_src)
        with pytest.raises(JsonRpcInvalidParams, match="already defined"):
            rename_symbol(idx, two_doc, 0, 0, "b")

    def test_rename_stdlib_alias_with_override_and_collision(self, tmp_path):
        src = (
            "%import common.WS -> SPACE\n"
            "%extend SPACE: /[\\t]+/\n"
            'TAKEN: "x"\n'
            "start: SPACE\n"
            "%ignore SPACE\n"
        )
        g_file = tmp_path / "std_al.lark"
        g_file.write_text(src, encoding="utf-8")
        idx = WorkspaceIndex(workspace_roots=[tmp_path])
        doc = idx.open_document(g_file.as_uri(), src)

        with pytest.raises(JsonRpcInvalidParams, match="already defined"):
            rename_symbol(idx, doc, 0, 22, "TAKEN")

        edit = rename_symbol(idx, doc, 0, 22, "BLANK")
        assert edit.changes is not None
        edits = edit.changes[g_file.as_uri()]
        assert len(edits) >= 3  # alias, %extend, usage(s)

    def test_rename_tree_alias_rejects_uppercase(self, tmp_path):
        src = 'start: "a" -> leaf\n    | "b" -> leaf\n'
        g_file = tmp_path / "al_bad.lark"
        g_file.write_text(src, encoding="utf-8")
        idx = WorkspaceIndex(workspace_roots=[tmp_path])
        doc = idx.open_document(g_file.as_uri(), src)

        with pytest.raises(JsonRpcInvalidParams):
            rename_symbol(idx, doc, 0, 15, "UPPER_ALIAS")
