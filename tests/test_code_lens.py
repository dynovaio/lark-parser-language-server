"""Tests for CodeLens provider and lark/documentImports."""

from types import SimpleNamespace

from lark_parser_language_server.code_lens import compute_code_lenses
from lark_parser_language_server.server import LarkLanguageServer
from lark_parser_language_server.workspace import WorkspaceIndex


class TestCodeLens:
    def test_reference_count_single_lens_for_local_extend(self, tmp_path):
        src = 'start: expr expr\nexpr: "a"\n%extend expr: "b"\n'
        doc_file = tmp_path / "main.lark"
        doc_file.write_text(src, encoding="utf-8")
        idx = WorkspaceIndex(workspace_roots=[tmp_path])
        doc = idx.open_document(doc_file.as_uri(), src)

        lenses = compute_code_lenses(idx, doc)
        expr_ref_lenses = [
            cl
            for cl in lenses
            if cl.command is not None
            and cl.command.command == "lark-parser.showReferences"
            and cl.range.start.line in {1, 2}
        ]
        # Only ONE reference-count lens emitted on the local primary rule (line 1)
        assert len(expr_ref_lenses) == 1
        assert expr_ref_lenses[0].range.start.line == 1
        # References = 2 usages in `start` + 1 `%extend` header = 3 references
        assert expr_ref_lenses[0].command.title == "3 references"

    def test_override_and_extend_emit_base_navigation_lens(self, tmp_path):
        base_file = tmp_path / "base.lark"
        base_file.write_text('expr: "a"\nTERM: "t"\n', encoding="utf-8")

        main_file = tmp_path / "main.lark"
        main_src = (
            "%import .base (expr, TERM)\n"
            '%override expr: "b"\n'
            '%extend TERM: "u"\n'
            "start: expr TERM\n"
        )
        main_file.write_text(main_src, encoding="utf-8")

        idx = WorkspaceIndex(workspace_roots=[tmp_path])
        main_doc = idx.open_document(main_file.as_uri(), main_src)

        lenses = compute_code_lenses(idx, main_doc)
        titles = [cl.command.title for cl in lenses if cl.command is not None]
        assert "overrides base.expr" in titles
        assert "extends base.TERM" in titles

        # Toggle off via config flag
        idx.code_lens_references_enabled = False
        assert compute_code_lenses(idx, main_doc) == []

    def test_playground_code_lens_disabled_by_default_and_toggleable(self, tmp_path):
        src = '%declare ext_rule\nstart: sep{item}\nsep{x}: x+\nitem: "a"\n'
        doc_file = tmp_path / "play.lark"
        doc_file.write_text(src, encoding="utf-8")
        idx = WorkspaceIndex(workspace_roots=[tmp_path])
        doc = idx.open_document(doc_file.as_uri(), src)

        default_lenses = compute_code_lenses(idx, doc)
        assert not any(
            cl.command is not None
            and cl.command.command == "lark-parser.openPlayground"
            for cl in default_lenses
        )

        idx.code_lens_playground_enabled = True
        enabled_lenses = [
            cl
            for cl in compute_code_lenses(idx, doc)
            if cl.command is not None
            and cl.command.command == "lark-parser.openPlayground"
        ]
        names = [cl.command.arguments[1] for cl in enabled_lenses if cl.command]
        assert names == ["start", "item"]
        assert all(
            cl.command.title == "▶ Test Rule" for cl in enabled_lenses if cl.command
        )


class TestDocumentImportsEndpoint:
    def test_document_imports_with_pygls_object_and_dict(self, tmp_path):
        base_file = tmp_path / "base.lark"
        base_file.write_text('expr: "a"\n', encoding="utf-8")

        main_file = tmp_path / "main.lark"
        main_src = (
            "%import common.WS\n"
            "%import .base.expr -> base_expr\n"
            "start: base_expr\n"
            "%ignore WS\n"
        )
        main_file.write_text(main_src, encoding="utf-8")

        server = LarkLanguageServer()
        server.workspace_index.workspace_roots = [tmp_path]
        server.workspace_index.open_document(main_file.as_uri(), main_src)

        handler = server.document_imports_handler()

        # Dict payload
        res_dict = handler({"textDocument": {"uri": main_file.as_uri()}})
        assert len(res_dict) == 2
        assert res_dict[0]["path"] == "common"
        assert res_dict[0]["isStdlib"] is True
        assert res_dict[0]["symbols"][0]["name"] == "WS"
        assert res_dict[0]["symbols"][0]["kind"] == "terminal"

        assert res_dict[1]["path"] == ".base"
        assert res_dict[1]["isRelative"] is True
        assert res_dict[1]["resolvedUri"] == base_file.as_uri()
        assert res_dict[1]["symbols"][0]["name"] == "expr"
        assert res_dict[1]["symbols"][0]["alias"] == "base_expr"
        assert res_dict[1]["symbols"][0]["kind"] == "rule"
        assert res_dict[1]["symbols"][0]["targetRange"]["start"]["line"] == 0

        # Attribute-style object payload (camelCase JSON-RPC deserialization)
        obj_params = SimpleNamespace(
            textDocument=SimpleNamespace(uri=main_file.as_uri())
        )
        res_obj = handler(obj_params)
        assert res_obj == res_dict

        # Unknown document returns []
        assert handler({"textDocument": {"uri": "file:///missing.lark"}}) == []

    def test_document_imports_reexport_target_uri_matches_target_range(self, tmp_path):
        base_file = tmp_path / "base.lark"
        base_file.write_text('\n\nexpr: "a"\n', encoding="utf-8")

        mid_file = tmp_path / "mid.lark"
        mid_file.write_text("%import .base.expr\n", encoding="utf-8")

        main_file = tmp_path / "main.lark"
        main_src = "%import .mid.expr\nstart: expr\n"
        main_file.write_text(main_src, encoding="utf-8")

        server = LarkLanguageServer()
        server.workspace_index.workspace_roots = [tmp_path]
        server.workspace_index.open_document(main_file.as_uri(), main_src)

        res = server.document_imports_handler()(
            {"textDocument": {"uri": main_file.as_uri()}}
        )
        assert len(res) == 1
        assert res[0]["resolvedUri"] == mid_file.as_uri()
        sym = res[0]["symbols"][0]
        assert sym["targetUri"] == base_file.as_uri()
        assert sym["targetRange"]["start"]["line"] == 2
