from __future__ import annotations

from pathlib import Path

from pygls.uris import from_fs_path

from lark_parser_language_server.visualization.railroad import build_railroad_model
from lark_parser_language_server.workspace import WorkspaceIndex


def _open(tmp_path: Path, name: str, source: str) -> tuple[WorkspaceIndex, str]:
    ws = WorkspaceIndex(workspace_roots=[tmp_path])
    path = tmp_path / name
    path.write_text(source, encoding="utf-8")
    uri = from_fs_path(str(path))
    ws.open_document(uri, source)
    return ws, uri


def test_railroad_node_types_and_quantifiers(tmp_path: Path) -> None:
    source = (
        "start: a | b | c\n"
        'a: "hello"i /\\d+/im -> greeting\n'
        'b: ["x"] "y"* "z"+\n'
        'c: "a"~2..4 "b"~3 "c"~0..1\n'
        'd: "a".."z"\n'
        "empty_rule:\n"
        "NUMBER: /[0-9]+/\n"
    )
    ws, uri = _open(tmp_path, "grammar.lark", source)
    model = build_railroad_model(ws, ws.open_documents[uri])
    by_name = {d["name"]: d for d in model["diagrams"]}

    assert by_name["start"]["root"]["type"] == "choice"
    assert len(by_name["start"]["root"]["branches"]) == 3

    a_root = by_name["a"]["root"]
    assert a_root["type"] == "alias"
    assert a_root["name"] == "greeting"
    assert a_root["item"]["items"][0] == {
        "type": "literal",
        "value": "hello",
        "caseInsensitive": True,
    }
    assert a_root["item"]["items"][1] == {
        "type": "regex",
        "pattern": r"\d+",
        "flags": "im",
    }

    b_items = by_name["b"]["root"]["items"]
    assert b_items[0]["type"] == "optional"
    assert b_items[1]["type"] == "zero_or_more"
    assert b_items[1]["separator"] is None
    assert b_items[2]["type"] == "one_or_more"

    c_items = by_name["c"]["root"]["items"]
    assert c_items[0]["type"] == "repeat"
    assert (c_items[0]["min"], c_items[0]["max"]) == (2, 4)
    assert c_items[1]["type"] == "repeat"
    assert (c_items[1]["min"], c_items[1]["max"]) == (3, 3)
    assert c_items[2]["type"] == "optional"

    assert by_name["d"]["root"] == {"type": "char_range", "start": '"a"', "end": '"z"'}
    assert by_name["empty_rule"]["root"] == {"type": "empty"}
    assert by_name["NUMBER"]["kind"] == "terminal"


def test_railroad_separator_loop_folding(tmp_path: Path) -> None:
    source = 'one: item ("," item)*\nzero: [item ("," item)*]\nitem: "x"\n'
    ws, uri = _open(tmp_path, "sep.lark", source)
    model = build_railroad_model(ws, ws.open_documents[uri], include_terminals=False)
    by_name = {d["name"]: d for d in model["diagrams"]}

    one_root = by_name["one"]["root"]
    assert one_root["type"] == "one_or_more"
    assert one_root["item"]["name"] == "item"
    assert one_root["separator"] == {
        "type": "literal",
        "value": ",",
        "caseInsensitive": False,
    }

    zero_root = by_name["zero"]["root"]
    assert zero_root["type"] == "zero_or_more"
    assert zero_root["item"]["name"] == "item"
    assert zero_root["separator"]["value"] == ","


def test_railroad_template_expansion_and_cycle_guard(tmp_path: Path) -> None:
    lib_src = "sep{x, s}: x (s x)*\nloop{x}: loop{x} | x\n"
    main_src = (
        '%import .lib (sep, loop)\nstart: sep{item, ","}\nbad: loop{item}\nitem: "v"\n'
    )
    ws = WorkspaceIndex(workspace_roots=[tmp_path])
    lib_path = tmp_path / "lib.lark"
    main_path = tmp_path / "main.lark"
    lib_path.write_text(lib_src, encoding="utf-8")
    main_path.write_text(main_src, encoding="utf-8")
    ws.open_document(from_fs_path(str(lib_path)), lib_src)
    main_uri = from_fs_path(str(main_path))
    ws.open_document(main_uri, main_src)

    model = build_railroad_model(ws, ws.open_documents[main_uri], expand_templates=True)
    by_name = {d["name"]: d for d in model["diagrams"]}

    call = by_name["start"]["root"]
    assert call["type"] == "template_call"
    assert call["template"] == "sep"
    assert call["expanded"] is not None
    assert call["expanded"]["type"] == "one_or_more"
    assert call["expanded"]["separator"]["value"] == ","

    # Recursive template terminates cleanly without RecursionError.
    bad_call = by_name["bad"]["root"]
    assert bad_call["type"] == "template_call"
    assert bad_call["expanded"] is not None

    # Disabling expansion keeps expanded=None.
    compact = build_railroad_model(
        ws, ws.open_documents[main_uri], rule_name="start", expand_templates=False
    )
    assert compact["diagrams"][0]["root"]["expanded"] is None

    # Requesting an imported symbol resolves its canonical sourceUri.
    imported = build_railroad_model(
        ws, ws.open_documents[main_uri], rule_name="sep", include_imported=True
    )
    assert len(imported["diagrams"]) == 1
    assert imported["diagrams"][0]["sourceUri"] == from_fs_path(str(lib_path))


def test_railroad_override_extend_and_fallback_ast(tmp_path: Path) -> None:
    source = 'start: "a"\n%extend start: "b"\nother: "c"\n%override other: "d"\n'
    ws, uri = _open(tmp_path, "mod.lark", source)
    doc = ws.open_documents[uri]
    model = build_railroad_model(ws, doc)
    by_name = {d["name"]: d for d in model["diagrams"]}

    assert by_name["start"]["directive"] == "extend"
    assert by_name["start"]["root"]["type"] == "choice"
    assert len(by_name["start"]["root"]["branches"]) == 2

    assert by_name["other"]["directive"] == "override"
    assert by_name["other"]["root"]["value"] == "d"

    # Simulate transient syntax error while editing: fallback AST keeps diagrams alive.
    ws.open_document(uri, 'start: "a" |\n')
    recovered = build_railroad_model(ws, ws.open_documents[uri])
    assert len(recovered["diagrams"]) >= 1


def test_railroad_include_imported_and_template_arg_variants(tmp_path: Path) -> None:
    from lark_parser_language_server.visualization.railroad import (
        _apply_quantifiers,
        _parse_regex_literal,
        _parse_repeat_bounds,
    )

    lib_src = 'wrap{x}: "(" x ")"\npair{a, b}: a b\nLIB_TOK: "lib"\nlib_rule: LIB_TOK\n'
    main_src = (
        "%import common.NUMBER\n"
        "%import .lib (wrap, pair, LIB_TOK, lib_rule)\n"
        'start: wrap{NUMBER} pair{"a".."z", wrap{lib_rule}} pair{"k", missing_sym}\n'
    )
    ws = WorkspaceIndex(workspace_roots=[tmp_path])
    lib_path = tmp_path / "lib.lark"
    main_path = tmp_path / "main.lark"
    lib_path.write_text(lib_src, encoding="utf-8")
    main_path.write_text(main_src, encoding="utf-8")
    ws.open_document(from_fs_path(str(lib_path)), lib_src)
    main_uri = from_fs_path(str(main_path))
    ws.open_document(main_uri, main_src)

    # include_imported=True without rule_name collects imported rules & terminals.
    full = build_railroad_model(
        ws, ws.open_documents[main_uri], include_imported=True, include_terminals=True
    )
    full_names = {d["name"] for d in full["diagrams"]}
    assert {"start", "lib_rule", "LIB_TOK", "NUMBER", "wrap", "pair"} <= full_names

    # include_imported=True with include_terminals=False excludes imported terminals.
    no_terms = build_railroad_model(
        ws, ws.open_documents[main_uri], include_imported=True, include_terminals=False
    )
    no_term_names = {d["name"] for d in no_terms["diagrams"]}
    assert "lib_rule" in no_term_names
    assert "LIB_TOK" not in no_term_names
    assert "NUMBER" not in no_term_names

    # TemplateUsage argument variants: terminal (stdlib), char_range, nested template_call.
    start_items = {d["name"]: d for d in full["diagrams"]}["start"]["root"]["items"]
    assert start_items[0]["arguments"][0]["type"] == "terminal"
    assert start_items[0]["arguments"][0]["isStdlib"] is True
    assert start_items[1]["arguments"][0]["type"] == "char_range"
    assert start_items[1]["arguments"][1]["type"] == "template_call"
    assert start_items[2]["arguments"][1]["targetUri"] is None

    # Helper edge cases.
    assert _parse_repeat_bounds(["~"]) is None
    assert _parse_repeat_bounds(["~", "x"]) is None
    assert _parse_repeat_bounds(["~", "2", "x"]) == (2, 2)
    assert _parse_repeat_bounds(["~", "2", "..", "5"]) == (2, 5)
    assert _parse_repeat_bounds(["~", "2", "..", "x"]) is None
    assert _parse_regex_literal("plain") == {
        "type": "regex",
        "pattern": "plain",
        "flags": "",
    }
    assert _apply_quantifiers({"type": "empty"}, ["?"]) == {
        "type": "optional",
        "item": {"type": "empty"},
    }
