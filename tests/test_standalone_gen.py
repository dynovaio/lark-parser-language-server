from __future__ import annotations

import json
import sys
from pathlib import Path
from types import ModuleType

import lark
import pytest
from lark import Lark

from lark_parser_language_server.codegen.standalone_gen import (
    generate_standalone_artifact,
)
from lark_parser_language_server.server import LarkLanguageServer
from lark_parser_language_server.workspace import WorkspaceIndex

_CALC_GRAMMAR = """
start: expr
?expr: expr "+" term -> add
     | term
term: NUMBER
%import common.NUMBER
%ignore " "
"""


def _open(tmp_path: Path, source: str, name: str = "calc.lark"):
    ws = WorkspaceIndex()
    ws.workspace_roots = [tmp_path]
    path = tmp_path / name
    path.write_text(source, encoding="utf-8")
    doc = ws.open_document(path.as_uri(), source)
    return ws, doc


@pytest.mark.parametrize("compress", [False, True])
def test_generate_standalone_python_executes_without_lark(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, compress: bool
) -> None:
    ws, doc = _open(tmp_path, _CALC_GRAMMAR)
    res = generate_standalone_artifact(
        ws, doc, output_format="python", start_rules=["start"], compress=compress
    )

    assert res["ok"] is True
    assert res["error"] is None
    assert res["format"] == "python"
    assert res["compressed"] is compress
    assert res["byteLength"] > 0
    assert res["lineCount"] > 0
    code = res["content"]
    assert isinstance(code, str)

    mod = ModuleType(f"standalone_calc_{compress}")
    monkeypatch.setitem(sys.modules, mod.__name__, mod)
    exec(compile(code, "<standalone_calc>", "exec"), mod.__dict__)  # noqa: S102
    standalone_parser = mod.Lark_StandAlone()
    expected = Lark(_CALC_GRAMMAR, parser="lalr", start="start").parse("1 + 2 + 3")
    actual = standalone_parser.parse("1 + 2 + 3")
    assert actual.pretty() == expected.pretty()


def test_generate_standalone_json_format_and_metadata(tmp_path: Path) -> None:
    ws, doc = _open(tmp_path, _CALC_GRAMMAR)
    res = generate_standalone_artifact(
        ws,
        doc,
        output_format="json",
        start_rules=["start"],
        lexer="contextual",
        compress=True,
        keep_all_tokens=True,
        maybe_placeholders=False,
    )

    assert res["ok"] is True
    assert res["format"] == "json"
    assert res["compressed"] is False
    payload = json.loads(res["content"])
    assert payload["format"] == "lark-lalr-v1"
    assert payload["larkVersion"] == lark.__version__
    assert payload["startRules"] == ["start"]
    assert payload["lexer"] == "contextual"
    assert payload["keepAllTokens"] is True
    assert payload["maybePlaceholders"] is False
    assert "compressed" not in payload
    assert "data" in payload
    assert "memo" in payload


def test_generate_standalone_rejects_dynamic_lexer_and_bad_grammar(
    tmp_path: Path,
) -> None:
    ws, doc = _open(tmp_path, _CALC_GRAMMAR)
    bad_lexer = generate_standalone_artifact(ws, doc, lexer="dynamic")
    assert bad_lexer["ok"] is False
    assert "dynamic" in bad_lexer["error"]

    bad_format = generate_standalone_artifact(ws, doc, output_format="pickle")
    assert bad_format["ok"] is False

    conflict_src = 'start: a | b\na: "x"\nb: "x"\n'
    ws2, doc2 = _open(tmp_path, conflict_src, name="conflict.lark")
    conflict = generate_standalone_artifact(ws2, doc2, output_format="python")
    assert conflict["ok"] is False
    assert conflict["content"] is None


def test_server_generate_standalone_deserialize_object(tmp_path: Path) -> None:
    server = LarkLanguageServer()
    path = tmp_path / "srv.lark"
    path.write_text(_CALC_GRAMMAR, encoding="utf-8")
    server.workspace_index.open_document(path.as_uri(), _CALC_GRAMMAR)

    raw = json.dumps(
        {
            "textDocument": {"uri": path.as_uri()},
            "format": "json",
            "startRules": ["start"],
            "lexer": "auto",
        }
    )
    params = json.loads(raw, object_hook=server.lsp._deserialize_message)
    res = server.generate_standalone_handler()(params)
    assert res["ok"] is True
    assert res["lexer"] == "contextual"


def test_generate_standalone_real_world_json_and_basic_lexer(tmp_path: Path) -> None:
    json_grammar = """
start: value
?value: dict | list | ESCAPED_STRING | SIGNED_NUMBER | "true" | "false" | "null"
list: "[" [value ("," value)*] "]"
dict: "{" [pair ("," pair)*] "}"
pair: ESCAPED_STRING ":" value
%import common.ESCAPED_STRING
%import common.SIGNED_NUMBER
%import common.WS
%ignore WS
"""
    ws, doc = _open(tmp_path, json_grammar, name="json_standalone.lark")
    py_res = generate_standalone_artifact(
        ws, doc, output_format="python", lexer="basic", compress=True
    )
    assert py_res["ok"] is True
    assert py_res["lexer"] == "basic"

    # Empty grammar with no start rule
    ws_empty, doc_empty = _open(tmp_path, 'TERM: "a"\n', name="empty.lark")
    empty_res = generate_standalone_artifact(ws_empty, doc_empty, output_format="json")
    assert empty_res["ok"] is False
    assert empty_res["error"]


def test_generate_standalone_concurrent_exports(tmp_path: Path) -> None:
    from concurrent.futures import ThreadPoolExecutor

    ws, doc = _open(tmp_path, _CALC_GRAMMAR, name="conc.lark")

    def _export(i: int) -> bool:
        fmt = "json" if i % 2 == 0 else "python"
        res = generate_standalone_artifact(
            ws, doc, output_format=fmt, compress=(i % 3 == 0)
        )
        return res["ok"] is True

    with ThreadPoolExecutor(max_workers=6) as pool:
        assert all(pool.map(_export, range(12)))
