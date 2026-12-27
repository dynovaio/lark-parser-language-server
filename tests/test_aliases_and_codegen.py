from __future__ import annotations

import ast
import json
import sys
from pathlib import Path
from types import ModuleType

import pytest
from lark import Lark

from lark_parser_language_server.analysis.aliases import compute_document_aliases
from lark_parser_language_server.codegen.transformer_gen import generate_python_stubs
from lark_parser_language_server.server import LarkLanguageServer
from lark_parser_language_server.workspace import WorkspaceIndex


def _open(tmp_path: Path, source: str, name: str = "calc.lark"):
    ws = WorkspaceIndex()
    ws.workspace_roots = [tmp_path]
    path = tmp_path / name
    path.write_text(source, encoding="utf-8")
    doc = ws.open_document(path.as_uri(), source)
    return ws, doc


def _node_map(result: dict) -> dict[str, dict]:
    return {n["name"]: n for n in result["nodes"]}


def test_aliases_inlining_and_conditional_arity(tmp_path: Path) -> None:
    grammar = """
start: expr
?expr: expr "+" term -> add
     | term
?pair_opt: term term?
?single_opt: term?
?always_one: term
_helper: term -> kept_alias
       | term
!kept: "+" term
term: NUMBER
%import common.NUMBER
%ignore " "
"""
    ws, doc = _open(tmp_path, grammar)
    res = compute_document_aliases(ws, doc)
    nodes = _node_map(res)

    assert nodes["add"]["kind"] == "alias"
    assert nodes["add"]["isEmitted"] is True
    assert nodes["add"]["inlining"] == "never"
    assert nodes["add"]["arity"] == {"min": 2, "max": 2, "isVariadic": False}

    assert nodes["expr"]["kind"] == "inlined_rule"
    assert nodes["expr"]["isEmitted"] is False
    assert nodes["expr"]["inlining"] == "always"

    assert nodes["pair_opt"]["kind"] == "rule"
    assert nodes["pair_opt"]["isEmitted"] is True
    assert nodes["pair_opt"]["inlining"] == "conditional"
    assert nodes["pair_opt"]["arity"] == {"min": 2, "max": 2, "isVariadic": False}

    assert nodes["single_opt"]["kind"] == "rule"
    assert nodes["single_opt"]["isEmitted"] is True
    assert nodes["single_opt"]["inlining"] == "conditional"
    assert nodes["single_opt"]["arity"] == {"min": 0, "max": 0, "isVariadic": False}

    assert nodes["always_one"]["kind"] == "inlined_rule"
    assert nodes["always_one"]["isEmitted"] is False

    assert nodes["kept_alias"]["kind"] == "alias"
    assert nodes["kept_alias"]["isEmitted"] is True
    assert nodes["_helper"]["kind"] == "inlined_rule"
    assert nodes["_helper"]["isEmitted"] is False

    assert nodes["kept"]["arity"] == {"min": 2, "max": 2, "isVariadic": False}


def test_aliases_import_override_and_extend(tmp_path: Path) -> None:
    base = tmp_path / "base.lark"
    base.write_text('item: "a" -> old_item\n', encoding="utf-8")
    main_src = """
%import .base.item
start: item
%override item: "b" -> new_item
%extend item: "c" -> ext_item
"""
    ws, doc = _open(tmp_path, main_src, name="main.lark")
    nodes = _node_map(compute_document_aliases(ws, doc, include_imported=True))
    assert "old_item" not in nodes
    assert "new_item" in nodes
    assert "ext_item" in nodes


@pytest.mark.parametrize("style", ["transformer", "v_args_inline", "ast_utils"])
def test_generate_python_stubs_valid_and_executable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, style: str
) -> None:
    grammar = """
start: expr
?expr: expr "+" term -> add
     | term
_hidden: term
term: NUMBER
def: "def"
%import common.NUMBER
%ignore " "
"""
    ws, doc = _open(tmp_path, grammar, name="my_calc.lark")
    res = generate_python_stubs(ws, doc, style=style, include_docstrings=True)

    assert res["ok"] is True
    assert res["error"] is None
    assert res["style"] == style
    code = res["code"]
    assert isinstance(code, str)
    ast.parse(code)
    assert "def _hidden" not in code
    assert "class Hidden" not in code
    assert "Always-inlined rules (omitted):" in code
    assert "def_" in code

    mod = ModuleType(f"generated_{style}")
    monkeypatch.setitem(sys.modules, mod.__name__, mod)
    exec(compile(code, f"<{style}>", "exec"), mod.__dict__)  # noqa: S102
    parser = Lark(grammar, parser="lalr", start="start")
    tree = parser.parse("1 + 2")

    if style in {"transformer", "v_args_inline"}:
        cls = getattr(mod, res["className"])
        transformer = cls()
        transformer.transform(tree)
    else:
        transformer = mod.build_transformer()
        transformer.transform(tree)


def test_server_aliases_and_stubs_deserialize_object(tmp_path: Path) -> None:
    server = LarkLanguageServer()
    path = tmp_path / "srv.lark"
    src = 'start: "x" -> only_x\n'
    path.write_text(src, encoding="utf-8")
    server.workspace_index.open_document(path.as_uri(), src)

    raw_aliases = json.dumps(
        {"textDocument": {"uri": path.as_uri()}, "keepAllTokens": True}
    )
    params_aliases = json.loads(
        raw_aliases, object_hook=server.lsp._deserialize_message
    )
    aliases_res = server.document_aliases_handler()(params_aliases)
    assert aliases_res["uri"] == path.as_uri()
    assert _node_map(aliases_res)["only_x"]["arity"]["min"] == 1

    raw_stubs = json.dumps(
        {
            "textDocument": {"uri": path.as_uri()},
            "style": "v_args_inline",
            "className": "CustomTx",
        }
    )
    params_stubs = json.loads(raw_stubs, object_hook=server.lsp._deserialize_message)
    stubs_res = server.generate_python_stubs_handler()(params_stubs)
    assert stubs_res["ok"] is True
    assert stubs_res["className"] == "CustomTx"


def test_aliases_real_world_json_and_ebnf_constructs(tmp_path: Path) -> None:
    json_grammar = """
start: value
?value: dict
      | list
      | ESCAPED_STRING -> string
      | SIGNED_NUMBER  -> number
      | "true"         -> true
      | "false"        -> false
      | "null"         -> null
list: "[" [value ("," value)*] "]"
dict: "{" [pair ("," pair)*] "}"
pair: ESCAPED_STRING ":" value
%import common.ESCAPED_STRING
%import common.SIGNED_NUMBER
%import common.WS
%ignore WS
"""
    ws, doc = _open(tmp_path, json_grammar, name="json_lang.lark")
    res = compute_document_aliases(ws, doc)
    nodes = _node_map(res)
    assert nodes["string"]["kind"] == "alias"
    assert nodes["dict"]["arity"]["isVariadic"] is True
    assert nodes["list"]["arity"]["isVariadic"] is True
    assert nodes["pair"]["arity"] == {"min": 2, "max": 2, "isVariadic": False}

    for style in ("transformer", "v_args_inline", "ast_utils"):
        stub = generate_python_stubs(ws, doc, style=style, include_docstrings=False)
        assert stub["ok"] is True
        ast.parse(stub["code"])


def test_aliases_templates_ranges_tilde_and_edge_cases(tmp_path: Path) -> None:
    grammar = """
start: sep{item, ","} rng maybe_grp multi
sep{x, s}: x (s x)*
rng: "a".."z"
maybe_grp: ["x" item]
multi: item~2..4
!item: NUMBER | "kw"
empty_rule:
%import common.NUMBER
%ignore " "
"""
    ws, doc = _open(tmp_path, grammar, name="ebnf_edge.lark")
    res = compute_document_aliases(ws, doc, keep_all_tokens=True)
    nodes = _node_map(res)
    assert "sep" not in nodes  # uninstantiated template skipped
    assert nodes["rng"]["arity"] == {"min": 1, "max": 1, "isVariadic": False}
    assert nodes["multi"]["arity"]["min"] >= 2
    assert nodes["empty_rule"]["arity"] == {"min": 0, "max": 0, "isVariadic": False}

    # Test empty-emitted grammar stub & keyword-only/numeric class sanitization
    inlined_only = "_a: NUMBER\n%import common.NUMBER\n"
    ws2, doc2 = _open(tmp_path, inlined_only, name="123-bad.lark")
    for style in ("transformer", "v_args_inline", "ast_utils"):
        stub = generate_python_stubs(
            ws2, doc2, style=style, class_name="class", include_docstrings=True
        )
        assert stub["ok"] is True
        assert stub["className"] == "class_"
        ast.parse(stub["code"])

    # Duplicate PascalCase class names in ast_utils (foo_bar vs fooBar)
    dup_src = 'start: foo_bar | foo_bar_2\nfoo_bar: "a" -> dup_node\nfoo_bar_2: "b" -> dup__node\n'
    ws3, doc3 = _open(tmp_path, dup_src, name="dup.lark")
    dup_stub = generate_python_stubs(ws3, doc3, style="ast_utils")
    assert dup_stub["ok"] is True
    assert "dup_node" in dup_stub["code"]
    ast.parse(dup_stub["code"])


def test_aliases_and_stubs_concurrent_access(tmp_path: Path) -> None:
    from concurrent.futures import ThreadPoolExecutor

    grammar = """
start: expr
?expr: expr "+" term -> add | term
term: NUMBER
%import common.NUMBER
%ignore " "
"""
    ws, doc = _open(tmp_path, grammar, name="conc.lark")

    def _work(idx: int) -> bool:
        aliases = compute_document_aliases(ws, doc)
        style = ("transformer", "v_args_inline", "ast_utils")[idx % 3]
        stub = generate_python_stubs(ws, doc, style=style)
        return len(aliases["nodes"]) > 0 and stub["ok"] is True

    with ThreadPoolExecutor(max_workers=6) as pool:
        results = list(pool.map(_work, range(24)))
    assert all(results)


@pytest.mark.parametrize("style", ["transformer", "v_args_inline", "ast_utils"])
def test_generate_python_stubs_optional_before_required_executes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, style: str
) -> None:
    grammar = """
start: decl
decl: MOD? CNAME TYPE
MOD: "pub"
TYPE: "int" | "str"
%import common.CNAME
%ignore " "
"""
    ws, doc = _open(tmp_path, grammar, name="decl.lark")
    res = generate_python_stubs(ws, doc, style=style)
    assert res["ok"] is True
    code = res["code"]
    assert isinstance(code, str)
    ast.parse(code)

    if style == "v_args_inline":
        assert "def decl(self, *items: Any)" in code
    elif style == "ast_utils":
        assert "class Decl(ast_utils.Ast, ast_utils.AsList):" in code

    mod = ModuleType(f"generated_decl_{style}")
    monkeypatch.setitem(sys.modules, mod.__name__, mod)
    exec(compile(code, f"<decl_{style}>", "exec"), mod.__dict__)  # noqa: S102
    parser = Lark(grammar, parser="lalr", start="start")
    for sample in ("pub x int", "y str"):
        tree = parser.parse(sample)
        if style == "ast_utils":
            mod.build_transformer().transform(tree)
        else:
            getattr(mod, res["className"])().transform(tree)
