"""Tests for structural improvement suggestions and lark/documentImprovements."""

from types import SimpleNamespace

from lark_parser_language_server.code_lens import compute_code_lenses
from lark_parser_language_server.server import LarkLanguageServer
from lark_parser_language_server.workspace import WorkspaceIndex


class TestImprovements:
    def test_detects_all_improvement_kinds(self, tmp_path):
        src = (
            "%import common.WS\n"
            "%import common.NUMBER\n"
            "start: bridge expr list_rule\n"
            "bridge: expr\n"
            'expr: NUMBER "return" "=="\n'
            '    | NUMBER "return" "!="\n'
            '    | "return"\n'
            'list_rule: NUMBER ("," NUMBER)*\n'
            "%ignore WS\n"
        )
        g_file = tmp_path / "imp.lark"
        g_file.write_text(src, encoding="utf-8")

        idx = WorkspaceIndex(workspace_roots=[tmp_path])
        doc = idx.open_document(g_file.as_uri(), src)
        kinds = {imp["kind"] for imp in doc.get_document_improvements()}

        assert "left-factor" in kinds
        assert "extract-literal" in kinds
        assert "inline-bridge" in kinds
        assert "collapse-imports" in kinds
        assert "template-candidate" in kinds

        # Improvement CodeLenses are disabled by default for backward compatibility
        default_lenses = compute_code_lenses(idx, doc)
        assert not any(
            cl.command is not None
            and cl.command.command == "lark-parser.applyImprovement"
            for cl in default_lenses
        )

        # CodeLens emits improvement lenses when explicitly enabled and honors dismissed IDs
        idx.code_lens_improvements_enabled = True
        lenses_all = compute_code_lenses(idx, doc)
        imp_lenses = [
            cl
            for cl in lenses_all
            if cl.command is not None
            and cl.command.command == "lark-parser.applyImprovement"
        ]
        assert len(imp_lenses) == len(doc.get_document_improvements())

        idx.dismissed_improvements[g_file.as_uri()] = {"left-factor:expr"}
        lenses_filtered = compute_code_lenses(idx, doc)
        titles = [cl.command.title for cl in lenses_filtered if cl.command is not None]
        assert not any("Left-factor" in t for t in titles)

    def test_document_improvements_endpoint(self, tmp_path):
        src = "%import common.WS\n%import common.NUMBER\nstart: NUMBER\n%ignore WS\n"
        g_file = tmp_path / "ep.lark"
        g_file.write_text(src, encoding="utf-8")

        server = LarkLanguageServer()
        server.workspace_index.open_document(g_file.as_uri(), src)

        handler = server.document_improvements_handler()
        res_dict = handler({"textDocument": {"uri": g_file.as_uri()}})
        res_obj = handler(
            SimpleNamespace(textDocument=SimpleNamespace(uri=g_file.as_uri()))
        )
        assert res_dict == res_obj
        assert any(i["kind"] == "collapse-imports" for i in res_dict)
        assert handler({"textDocument": {"uri": "file:///missing.lark"}}) == []
