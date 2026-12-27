"""Tests for WorkspaceIndex, ImportResolver, and multi-file LSP features."""

from lsprotocol.types import (
    CompletionItemKind,
    DidChangeConfigurationParams,
    DidChangeWatchedFilesParams,
    DidChangeWorkspaceFoldersParams,
    FileChangeType,
    FileEvent,
    InitializeParams,
    Position,
    WorkspaceFolder,
    WorkspaceFoldersChangeEvent,
)

from lark_parser_language_server.server import LarkLanguageServer
from lark_parser_language_server.workspace import WorkspaceIndex


class TestWorkspaceImportResolution:
    def test_stdlib_grammars_resolve(self, tmp_path):
        idx = WorkspaceIndex(workspace_roots=[tmp_path])
        for mod in ("common", "unicode", "python", "lark"):
            resolved = idx.resolver.resolve(mod, tmp_path / "main.lark")
            assert resolved.is_stdlib is True
            assert resolved.target_path is not None
            assert resolved.target_path.name == f"{mod}.lark"
            assert resolved.target_uri is not None

    def test_relative_and_import_paths_resolution(self, tmp_path):
        (tmp_path / "shared").mkdir()
        shared_file = tmp_path / "shared" / "tokens.lark"
        shared_file.write_text('TOK: "t"\n', encoding="utf-8")

        sub_dir = tmp_path / "a" / "b"
        sub_dir.mkdir(parents=True)
        sib_file = sub_dir / "sib.lark"
        sib_file.write_text('SIB: "s"\n', encoding="utf-8")

        main_file = sub_dir / "main.lark"
        main_file.write_text("start: SIB\n", encoding="utf-8")

        idx = WorkspaceIndex(
            workspace_roots=[tmp_path],
            import_paths=[str(tmp_path / "shared")],
        )

        # Single-dot sibling
        sib_res = idx.resolver.resolve(".sib", main_file)
        assert sib_res.is_relative is True
        assert sib_res.target_path == sib_file.resolve()

        # Multi-dot static resolution (..shared.tokens from a/b -> a/shared/tokens)
        parent_shared = tmp_path / "a" / "shared"
        parent_shared.mkdir()
        parent_tokens = parent_shared / "tokens.lark"
        parent_tokens.write_text('PTOK: "p"\n', encoding="utf-8")
        mdot_res = idx.resolver.resolve("..shared.tokens", main_file)
        assert mdot_res.is_relative is True
        assert mdot_res.target_path == parent_tokens.resolve()

        # Configured import_paths resolution
        lib_res = idx.resolver.resolve("tokens", main_file)
        assert lib_res.is_stdlib is False
        assert lib_res.target_path == shared_file.resolve()

    def test_unsaved_open_buffers_satisfy_runtime_validation(self, tmp_path):
        base_file = tmp_path / "base.lark"
        base_file.write_text('ITEM: "old"\n', encoding="utf-8")
        main_file = tmp_path / "main.lark"
        main_src = "%import .base.NEW_ITEM\nstart: NEW_ITEM\n"
        main_file.write_text(main_src, encoding="utf-8")

        idx = WorkspaceIndex(workspace_roots=[tmp_path])
        # Unsaved edit in open buffer introduces NEW_ITEM
        idx.open_document(base_file.as_uri(), 'NEW_ITEM: "unsaved"\n')
        main_doc = idx.open_document(main_file.as_uri(), main_src)

        assert main_doc.get_diagnostics() == []

    def test_import_cycle_does_not_recurse(self, tmp_path):
        a_file = tmp_path / "a.lark"
        b_file = tmp_path / "b.lark"
        a_src = "%import .b.rule_b\nrule_a: rule_b\n"
        b_src = "%import .a.rule_a\nrule_b: rule_a\n"
        a_file.write_text(a_src, encoding="utf-8")
        b_file.write_text(b_src, encoding="utf-8")

        idx = WorkspaceIndex(workspace_roots=[tmp_path])
        doc_a = idx.open_document(a_file.as_uri(), a_src)
        assert idx.resolve_symbol_origin(doc_a, "rule_b") is not None
        refs = idx.find_all_references(doc_a, "rule_a", include_declaration=True)
        assert isinstance(refs, list)


class TestMultiFileNavigationHoverAndCompletion:
    def test_cross_file_definition_hover_and_end_of_word_cursor(self, tmp_path):
        base_file = tmp_path / "base.lark"
        base_src = 'expr: "hello"\n'
        base_file.write_text(base_src, encoding="utf-8")

        main_file = tmp_path / "main.lark"
        main_src = (
            "%import common.WS\n"
            "%import .base.expr -> base_expr\n"
            "start: base_expr\n"
            "%ignore WS\n"
        )
        main_file.write_text(main_src, encoding="utf-8")

        idx = WorkspaceIndex(workspace_roots=[tmp_path])
        main_doc = idx.open_document(main_file.as_uri(), main_src)

        # Go to definition on `common` path segment
        common_def = main_doc.get_definition_location_at(0, 10)
        assert common_def is not None
        assert common_def.uri.endswith("common.lark")

        # Go to definition on `base_expr` at exact end of word (col == len(line))
        expr_def = main_doc.get_definition_location_at(2, len("start: base_expr"))
        assert expr_def is not None
        assert expr_def.uri == base_file.as_uri()
        assert expr_def.range.start == Position(line=0, character=0)

        # Go to definition on original name `expr` inside `%import .base.expr -> base_expr`
        orig_def = main_doc.get_definition_location_at(1, 15)
        assert orig_def is not None
        assert orig_def.uri == base_file.as_uri()

        # Hover on module path `common`
        mod_hover = main_doc.get_hover_info(0, 10)
        assert mod_hover is not None
        assert "Lark standard library grammar" in mod_hover.contents.value

        # Hover on imported aliased symbol shows real CST snippet from base.lark
        sym_hover = main_doc.get_hover_info(2, 10)
        assert sym_hover is not None
        assert 'expr: "hello"' in sym_hover.contents.value
        assert "Imported from `.base`" in sym_hover.contents.value
        assert "Aliased locally from `expr`" in sym_hover.contents.value

        # Hover on stdlib WS shows real regex snippet
        ws_hover = main_doc.get_hover_info(3, 9)
        assert ws_hover is not None
        assert "common.lark" in ws_hover.contents.value

        # Hover on original name `expr` inside `%import .base.expr -> base_expr`
        orig_hover = main_doc.get_hover_info(1, 15)
        assert orig_hover is not None
        assert 'expr: "hello"' in orig_hover.contents.value

    def test_transitive_find_references_with_alias(self, tmp_path):
        base_file = tmp_path / "base.lark"
        base_file.write_text('item: "x"\n', encoding="utf-8")

        mid_file = tmp_path / "mid.lark"
        mid_file.write_text(
            "%import .base.item -> mid_item\nwrap: mid_item\n",
            encoding="utf-8",
        )

        top_file = tmp_path / "top.lark"
        top_src = "%import .mid.wrap\nstart: wrap\n"
        top_file.write_text(top_src, encoding="utf-8")

        idx = WorkspaceIndex(workspace_roots=[tmp_path])
        base_doc = idx.open_document(base_file.as_uri(), base_file.read_text())

        refs = idx.find_all_references(base_doc, "item", include_declaration=True)
        uris = {loc.uri for loc in refs}
        assert base_file.as_uri() in uris
        assert mid_file.as_uri() in uris
        # mid.lark has: import `item`, import alias `mid_item`, usage `mid_item`
        mid_refs = [loc for loc in refs if loc.uri == mid_file.as_uri()]
        assert len(mid_refs) == 3

    def test_contextual_import_and_template_param_completion(self, tmp_path):
        helper = tmp_path / "helper.lark"
        helper.write_text('alpha: "a"\nBETA: "b"\n', encoding="utf-8")

        main = tmp_path / "main.lark"
        src = (
            "%import common.\n"
            "%import common (WS, )\n"
            "%import .\n"
            'pair{p_one}: p_one "," \n'
        )
        main.write_text(src, encoding="utf-8")

        idx = WorkspaceIndex(workspace_roots=[tmp_path])
        doc = idx.open_document(main.as_uri(), src)

        # After `%import common.` -> only symbols from common.lark
        after_dot = doc.get_completions(0, len("%import common."))
        labels_dot = {c.label for c in after_dot}
        assert "WS" in labels_dot
        assert "NUMBER" in labels_dot
        assert "%import" not in labels_dot

        # Inside `%import common (WS, )` -> WS excluded, NUMBER present
        in_list = doc.get_completions(1, len("%import common (WS, "))
        labels_list = {c.label for c in in_list}
        assert "WS" not in labels_list
        assert "NUMBER" in labels_list

        # After `%import .` -> workspace sibling helper
        rel_items = doc.get_completions(2, len("%import ."))
        rel_labels = {c.label for c in rel_items}
        assert ".helper" in rel_labels
        assert all(c.kind == CompletionItemKind.Module for c in rel_items)

        # Inside template rule body (separate valid grammar) -> parameter sorted first
        tpl_file = tmp_path / "tpl.lark"
        tpl_src = 'pair{p_one}: p_one "," p_one\n'
        tpl_doc = idx.open_document(tpl_file.as_uri(), tpl_src)
        in_tpl = tpl_doc.get_completions(0, len('pair{p_one}: p_one "," '))
        assert in_tpl[0].label == "p_one"
        assert in_tpl[0].kind == CompletionItemKind.TypeParameter

    def test_server_workspace_lifecycle_handlers(self, tmp_path):
        server = LarkLanguageServer()

        init_params = InitializeParams(
            capabilities={},  # type: ignore[arg-type]
            root_uri=tmp_path.as_uri(),
            initialization_options={
                "lark": {
                    "grammar": {"importPaths": ["grammars"]},
                    "codeLens": {"references": {"enabled": False}},
                }
            },
        )
        server.initialize_handler()(init_params)
        assert server.workspace_index.workspace_roots == [tmp_path.resolve()]
        assert server.workspace_index.import_paths == ["grammars"]
        assert server.workspace_index.code_lens_references_enabled is False

        other_dir = tmp_path / "other"
        other_dir.mkdir()
        server.did_change_workspace_folders_handler()(
            DidChangeWorkspaceFoldersParams(
                event=WorkspaceFoldersChangeEvent(
                    added=[WorkspaceFolder(uri=other_dir.as_uri(), name="other")],
                    removed=[WorkspaceFolder(uri=tmp_path.as_uri(), name="root")],
                )
            )
        )
        assert server.workspace_index.workspace_roots == [other_dir.resolve()]

        # Flat dotted config format
        server.did_change_configuration_handler()(
            DidChangeConfigurationParams(
                settings={"lark.grammar.importPaths": ["custom_dir"]}
            )
        )
        assert server.workspace_index.import_paths == ["custom_dir"]

        # Watched file invalidation
        target = tmp_path / "a.lark"
        server.did_change_watched_files_handler()(
            DidChangeWatchedFilesParams(
                changes=[FileEvent(uri=target.as_uri(), type=FileChangeType.Changed)]
            )
        )

    def test_workspace_list_modules_invalidate_and_revalidate(self, tmp_path):
        lib_dir = tmp_path / "grammars"
        lib_dir.mkdir()
        custom_mod = lib_dir / "custom_lib.lark"
        custom_mod.write_text('C: "c"\n', encoding="utf-8")
        main_file = tmp_path / "main.lark"
        main_src = "%import custom_lib.C\nstart: C\n"
        main_file.write_text(main_src, encoding="utf-8")

        idx = WorkspaceIndex(workspace_roots=[tmp_path])
        # Non-relative listing includes stdlib and workspace grammars
        mods = dict(idx.list_importable_modules(main_file, relative_only=False))
        assert mods.get("common") is True
        assert mods.get("custom_lib") is False

        # Disk cache hit, invalidate, and revalidate open documents
        loaded = idx.get_document(custom_mod.as_uri())
        assert loaded is not None
        assert idx.get_or_load_by_path(custom_mod) is loaded
        idx.invalidate_path(custom_mod.as_uri())
        reloaded = idx.get_or_load_by_path(custom_mod)
        assert reloaded is not None and reloaded is not loaded

        idx.open_document(main_file.as_uri(), main_src)
        assert idx.revalidate_open_documents() == [main_file.as_uri()]

    def test_workspace_circular_loading_guard_and_missing_paths(self, tmp_path):
        idx = WorkspaceIndex(workspace_roots=[tmp_path])
        missing = tmp_path / "does_not_exist.lark"
        assert idx.get_or_load_by_path(missing) is None
        assert idx.get_document("untitled:memory") is None

        # Simulate re-entrant load of same file on disk -> guard returns None
        g = tmp_path / "guard.lark"
        g.write_text('start: "g"\n', encoding="utf-8")
        idx._loading_paths.add(g.resolve())
        try:
            assert idx.get_or_load_by_path(g) is None
        finally:
            idx._loading_paths.discard(g.resolve())

        # Unrelated importPaths entry doesn't break resolution
        idx.import_paths = [str(tmp_path / "nonexistent_dir")]
        doc_g = idx.open_document(g.as_uri(), 'start: "g"\n')
        assert idx.resolve_import_module(doc_g, "missing_mod")[1] is None
        assert idx.resolve_symbol_origin(doc_g, "nope") is None

        # Closing document removes it from open_documents and returns cleanly
        idx.close_document(g.as_uri())
        assert g.as_uri() not in idx.open_documents
        idx.close_document("file:///never_opened.lark")  # idempotent

    def test_workspace_resolve_origin_through_alias_and_cycle_guard(self, tmp_path):
        base = tmp_path / "wbase.lark"
        mid = tmp_path / "wmid.lark"
        base.write_text('expr: "e"\n', encoding="utf-8")
        mid.write_text("%import .wbase.expr -> base_expr\n", encoding="utf-8")

        idx = WorkspaceIndex(workspace_roots=[tmp_path])
        base_doc = idx.open_document(base.as_uri(), base.read_text())
        mid_doc = idx.open_document(mid.as_uri(), mid.read_text())

        # Resolving original name `expr` on `mid_doc` walks through alias to `base_doc`
        origin = idx.resolve_symbol_origin(mid_doc, "expr")
        assert origin is not None
        assert origin[0].uri == base_doc.uri
        assert origin[1].name == "expr"

        # Pre-seeded visited set terminates immediately on cycle
        assert (
            idx.resolve_symbol_origin(
                mid_doc, "base_expr", visited={(mid_doc.uri, "base_expr")}
            )
            is None
        )
