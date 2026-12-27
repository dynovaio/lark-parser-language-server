from __future__ import annotations

from pathlib import Path

from pygls.uris import from_fs_path

from lark_parser_language_server.playground.runner import PlaygroundRunner
from lark_parser_language_server.workspace import WorkspaceIndex


def _open(tmp_path: Path, name: str, source: str) -> tuple[WorkspaceIndex, str]:
    ws = WorkspaceIndex(workspace_roots=[tmp_path])
    path = tmp_path / name
    path.write_text(source, encoding="utf-8")
    uri = from_fs_path(str(path))
    ws.open_document(uri, source)
    return ws, uri


def test_playground_cache_hit_and_in_memory_import_invalidation(tmp_path: Path) -> None:
    toks_src = 'VAL: "foo"\n'
    main_src = "%import .toks.VAL\nstart: VAL\n"
    ws = WorkspaceIndex(workspace_roots=[tmp_path])
    toks_path = tmp_path / "toks.lark"
    main_path = tmp_path / "main.lark"
    toks_path.write_text(toks_src, encoding="utf-8")
    main_path.write_text(main_src, encoding="utf-8")
    toks_uri = from_fs_path(str(toks_path))
    main_uri = from_fs_path(str(main_path))
    ws.open_document(toks_uri, toks_src)
    ws.open_document(main_uri, main_src)

    runner = PlaygroundRunner()
    first = runner.run(ws, ws.open_documents[main_uri], input_text="foo")
    assert first["ok"] is True
    assert first["cacheHit"] is False
    assert first["tokens"][0]["type"] == "VAL"
    assert first["tokens"][0]["startOffset"] == 0
    assert first["tokens"][0]["endOffset"] == 3
    assert first["tokens"][0]["grammarLocation"]["uri"] == toks_uri

    second = runner.run(ws, ws.open_documents[main_uri], input_text="foo")
    assert second["ok"] is True
    assert second["cacheHit"] is True

    # Modify imported buffer in memory without touching disk.
    ws.open_document(toks_uri, 'VAL: "bar"\n')
    third = runner.run(ws, ws.open_documents[main_uri], input_text="bar")
    assert third["ok"] is True
    assert third["cacheHit"] is False
    assert third["tokens"][0]["value"] == "bar"


def test_playground_ambig_placeholders_alias_and_lalr_warning(tmp_path: Path) -> None:
    source = (
        "start: expr\n"
        'expr: expr "+" expr -> add\n'
        "    | NUMBER\n"
        "NUMBER: /[0-9]+/\n"
        '%ignore " "\n'
    )
    ws, uri = _open(tmp_path, "ambig.lark", source)
    runner = PlaygroundRunner()

    res = runner.run(
        ws,
        ws.open_documents[uri],
        input_text="1 + 2 + 3",
        parser="earley",
        ambiguity="explicit",
    )
    assert res["ok"] is True
    assert res["prettyText"] is not None
    tree = res["parseTree"]
    assert tree is not None

    def _find_kinds(node: dict, target: str) -> list[dict]:
        found = [node] if node.get("kind") == target else []
        for ch in node.get("children", []):
            found.extend(_find_kinds(ch, target))
        return found

    ambig_nodes = _find_kinds(tree, "ambig")
    assert ambig_nodes
    assert ambig_nodes[0]["ambiguityCount"] == 2

    alias_nodes = [n for n in _find_kinds(tree, "rule") if n.get("label") == "add"]
    assert alias_nodes
    assert alias_nodes[0]["isAlias"] is True
    assert alias_nodes[0]["ruleName"] == "expr"
    assert alias_nodes[0]["grammarLocation"] is not None

    # LALR degrades ambiguity="explicit" cleanly with a warning.
    lalr_res = runner.run(
        ws,
        ws.open_documents[uri],
        input_text="1 + 2",
        parser="lalr",
        ambiguity="explicit",
    )
    assert lalr_res["ambiguity"] == "resolve"
    assert lalr_res["warnings"]

    # maybe_placeholders=True produces kind="none" nodes.
    opt_ws, opt_uri = _open(tmp_path, "opt.lark", 'start: [A] B\nA: "a"\nB: "b"\n')
    opt_res = runner.run(
        opt_ws,
        opt_ws.open_documents[opt_uri],
        input_text="b",
        maybe_placeholders=True,
    )
    assert opt_res["ok"] is True
    assert any(c.get("kind") == "none" for c in opt_res["parseTree"]["children"])


def test_playground_error_diagnostics(tmp_path: Path) -> None:
    source = 'start: A B\nA: "a"\nB: "b"\nWS: " "\n%ignore WS\n'
    ws, uri = _open(tmp_path, "err.lark", source)
    runner = PlaygroundRunner()

    # Unexpected characters: expected terminals populated from exc.allowed.
    char_err = runner.run(ws, ws.open_documents[uri], input_text="z", parser="lalr")
    assert char_err["ok"] is False
    assert char_err["error"]["kind"] == "unexpected_characters"
    assert char_err["error"]["expected"]

    # Unexpected EOF: anchored at end of input text.
    eof_err = runner.run(ws, ws.open_documents[uri], input_text="a", parser="lalr")
    assert eof_err["ok"] is False
    assert eof_err["error"]["kind"] == "unexpected_eof"
    assert eof_err["error"]["offset"] == 1
    assert eof_err["error"]["line"] == 0
    assert eof_err["error"]["character"] == 1

    # Unexpected token mid-stream.
    tok_err = runner.run(ws, ws.open_documents[uri], input_text="a a", parser="lalr")
    assert tok_err["ok"] is False
    assert tok_err["error"]["kind"] == "unexpected_token"
    assert tok_err["error"]["character"] == 2
    assert "start" in tok_err["availableStartRules"]


def test_playground_auto_start_rule_and_node_ids(tmp_path: Path) -> None:
    source = (
        "// lark-lint: start=program\n"
        "helper{x}: x\n"
        'program: "ok" | other\n'
        'other: "no"\n'
    )
    ws, uri = _open(tmp_path, "auto_start.lark", source)
    runner = PlaygroundRunner()

    res = runner.run(ws, ws.open_documents[uri], input_text="ok")
    assert res["ok"] is True
    assert res["startRule"] == "program"
    assert res["availableStartRules"] == ["program", "other"]
    assert res["parseTree"]["id"] == "n0"

    def _collect_ids(node: dict) -> list[str]:
        ids = [node["id"]]
        for ch in node.get("children", []):
            ids.extend(_collect_ids(ch))
        return ids

    all_ids = _collect_ids(res["parseTree"])
    assert len(all_ids) == len(set(all_ids))
    assert all(nid.startswith("n") and nid[1:].isdigit() for nid in all_ids)
