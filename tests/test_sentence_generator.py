from __future__ import annotations

import json
from pathlib import Path

from lark_parser_language_server.server import LarkLanguageServer
from lark_parser_language_server.tools.sentence_generator import (
    generate_sample_sentences,
)
from lark_parser_language_server.workspace import WorkspaceIndex


def _open(tmp_path: Path, source: str, name: str = "sample.lark"):
    ws = WorkspaceIndex()
    ws.workspace_roots = [tmp_path]
    path = tmp_path / name
    path.write_text(source, encoding="utf-8")
    doc = ws.open_document(path.as_uri(), source)
    return ws, doc


def test_sentence_generator_deterministic_and_valid(tmp_path: Path) -> None:
    grammar = """
start: expr
expr: expr "+" term | term
term: NUMBER
NUMBER: /[0-9]+/
%ignore " "
"""
    ws, doc = _open(tmp_path, grammar)
    r1 = generate_sample_sentences(ws, doc, count=5, seed=42, verify_parse=True)
    r2 = generate_sample_sentences(ws, doc, count=5, seed=42, verify_parse=True)

    assert r1["ok"] is True
    assert r1["separator"] == " "
    assert r1["hasDeclaredTerminals"] is False
    assert r1["sentences"] == r2["sentences"]
    assert len(r1["sentences"]) >= 1
    assert all(s["valid"] is True for s in r1["sentences"])


def test_sentence_generator_open_regex_prefers_readable_ascii(tmp_path: Path) -> None:
    grammar = """
start: WORD
WORD: /.+/
"""
    ws, doc = _open(tmp_path, grammar)
    res = generate_sample_sentences(ws, doc, count=5, seed=7, verify_parse=True)
    assert res["ok"] is True
    assert res["sentences"]
    for item in res["sentences"]:
        assert item["text"].strip() != ""
        assert all(32 <= ord(ch) <= 126 for ch in item["text"])


def test_sentence_generator_handles_declared_terminals(tmp_path: Path) -> None:
    grammar = """
%declare INDENT DEDENT
start: "pass" | INDENT "x" DEDENT
"""
    ws, doc = _open(tmp_path, grammar)
    res = generate_sample_sentences(ws, doc, count=3, seed=1, verify_parse=True)
    assert res["ok"] is True
    assert res["hasDeclaredTerminals"] is True
    assert res["warnings"]
    assert any(s["text"] == "pass" for s in res["sentences"])


def test_server_generate_sentences_deserialize_object(tmp_path: Path) -> None:
    server = LarkLanguageServer()
    path = tmp_path / "srv.lark"
    src = 'start: "a" "b"\n%ignore " "\n'
    path.write_text(src, encoding="utf-8")
    server.workspace_index.open_document(path.as_uri(), src)

    raw = json.dumps(
        {
            "textDocument": {"uri": path.as_uri()},
            "count": 2,
            "seed": 12,
            "verifyParse": True,
        }
    )
    params = json.loads(raw, object_hook=server.lsp._deserialize_message)
    res = server.generate_sentences_handler()(params)
    assert res["ok"] is True
    assert res["sentences"][0]["text"] == "a b"


def test_sentence_generator_real_world_json_and_ebnf(tmp_path: Path) -> None:
    json_grammar = """
start: value
?value: dict | list | STRING | NUMBER | "true"i | "false"i | "null"
list: "[" [value ("," value)*] "]"
dict: "{" [pair ("," pair)*] "}"
pair: STRING ":" value
STRING: /"[a-z]{1,4}"/
NUMBER: /[0-9]+/
%ignore /\\s+/
"""
    ws, doc = _open(tmp_path, json_grammar, name="json_gen.lark")
    res = generate_sample_sentences(
        ws, doc, count=10, max_depth=6, max_repeat=2, seed=99, verify_parse=True
    )
    assert res["ok"] is True
    assert res["separator"] == " "
    assert len(res["sentences"]) > 0
    assert all(s["valid"] is True for s in res["sentences"])


def test_sentence_generator_templates_ranges_regex_and_errors(tmp_path: Path) -> None:
    grammar = """
start: sep{item, ","} rng opt_part rep_part pcre_tok ws_tok
sep{x, s}: x (s x)*
rng: "a".."z"
opt_part: ["ok"]
rep_part: "r"~2..3
item: "i"
pcre_tok: /(?<=a)b/
ws_tok: /\\r?\\n/
%override item: "j"
%extend item: "k"
"""
    ws, doc = _open(tmp_path, grammar, name="ebnf_gen.lark")
    res = generate_sample_sentences(
        ws,
        doc,
        count=4,
        seed=7,
        ascii_only=False,
        join_with=" ",
        verify_parse=True,
        include_invalid=True,
    )
    assert res["ok"] is True
    assert res["separator"] == " "
    assert len(res["sentences"]) >= 1

    # No rules available
    ws_empty, doc_empty = _open(tmp_path, 'TERM: "a"\n', name="norule.lark")
    err = generate_sample_sentences(ws_empty, doc_empty)
    assert err["ok"] is False
    assert err["error"]


def test_sentence_generator_concurrent_determinism(tmp_path: Path) -> None:
    from concurrent.futures import ThreadPoolExecutor

    grammar = """
start: expr
expr: expr "+" term | term
term: NUMBER
%import common.NUMBER
%ignore " "
"""
    ws, doc = _open(tmp_path, grammar, name="conc.lark")

    def _run(seed: int) -> list[str]:
        res = generate_sample_sentences(ws, doc, count=5, seed=seed, verify_parse=True)
        return [s["text"] for s in res["sentences"]]

    with ThreadPoolExecutor(max_workers=6) as pool:
        batch_a = list(pool.map(_run, [1, 2, 3, 4, 5, 6]))
        batch_b = list(pool.map(_run, [1, 2, 3, 4, 5, 6]))
    assert batch_a == batch_b


def test_sentence_generator_imports_overrides_and_edge_cases(tmp_path: Path) -> None:
    base = tmp_path / "terms.lark"
    base.write_text(
        'IDENT: /[a-z]+/\nWS: /[ \\t]+/\nfrag: "x"\n',
        encoding="utf-8",
    )
    src = """
%import .terms (IDENT, WS, frag)
start: stmt+
stmt: frag (IDENT | "kw")~2
%override frag: "y"
%extend frag: "z"
%ignore WS
%ignore " "
"""
    ws, doc = _open(tmp_path, src, name="imp_gen.lark")
    res = generate_sample_sentences(
        ws,
        doc,
        count=6,
        max_depth=5,
        max_repeat=2,
        convergence_factor=0.5,
        seed=12,
        verify_parse=True,
        include_invalid=False,
    )
    assert res["ok"] is True
    assert res["separator"] == " "
    assert all(s["valid"] is True for s in res["sentences"])

    # Invalid start rule fallback + uncompilable verifier + declared-only fallback
    bad_src = """
%declare EXT
start: EXT | ( "a" | "b" ) [ "c" ]
"""
    ws2, doc2 = _open(tmp_path, bad_src, name="decl_only.lark")
    res2 = generate_sample_sentences(
        ws2,
        doc2,
        start_rule="nonexistent",
        count=3,
        seed=3,
        verify_parse=True,
        include_invalid=True,
    )
    assert res2["ok"] is True
    assert res2["hasDeclaredTerminals"] is True
    assert res2["startRule"] == "nonexistent"
    assert res2["warnings"]

    # Grammar with terminal referencing an undefined token / complex regex
    regex_src = """
start: opt_empty space_only any_char
opt_empty: /a?/
space_only: / +/
any_char: /[\\x09\\n]+/
"""
    ws3, doc3 = _open(tmp_path, regex_src, name="regex_edge.lark")
    res3 = generate_sample_sentences(ws3, doc3, count=3, seed=5, verify_parse=False)
    assert res3["ok"] is True
    assert res3["sentences"]


def test_sentence_generator_declared_and_empty_branches(tmp_path: Path) -> None:
    # Exercise %declare skipping, range reversal, nested repeats, and term override/extend
    src = """
%declare SECRET
start: choice+
choice: (SECRET | "a")
      | opt_tok rng_rev
opt_tok: "t"?
rng_rev: "z".."a"
MYTERM: "m"
%override MYTERM: "n"
%extend MYTERM: "o"
%ignore " "
"""
    ws, doc = _open(tmp_path, src, name="decl_more.lark")
    res = generate_sample_sentences(
        ws,
        doc,
        start_rule="start",
        count=8,
        max_depth=4,
        max_repeat=2,
        convergence_factor=0.4,
        seed=21,
        verify_parse=True,
        include_invalid=False,
    )
    assert res["ok"] is True
    assert res["hasDeclaredTerminals"] is True
    assert len(res["sentences"]) > 0

    # Exercise regex with only whitespace / fallback, and invalid %declare-only start
    src2 = """
%declare ONLY_DECL
start: ONLY_DECL
"""
    ws2, doc2 = _open(tmp_path, src2, name="only_decl.lark")
    res2 = generate_sample_sentences(
        ws2, doc2, count=2, seed=1, verify_parse=True, include_invalid=False
    )
    assert res2["ok"] is True
    assert res2["warnings"]

    res3 = generate_sample_sentences(
        ws2, doc2, count=2, seed=1, verify_parse=True, include_invalid=True
    )
    assert res3["ok"] is True
    assert any(s["valid"] is False for s in res3["sentences"])

    # Deep recursion forcing convergence cutoff
    rec_src = """
start: expr
expr: "(" expr ")" | "x"
"""
    ws3, doc3 = _open(tmp_path, rec_src, name="rec_cut.lark")
    res4 = generate_sample_sentences(
        ws3, doc3, count=5, max_depth=2, convergence_factor=0.2, seed=11
    )
    assert res4["ok"] is True
    assert res4["sentences"]


def test_sentence_generator_bounds_and_unparseable_verifier(tmp_path: Path) -> None:
    # Exercise clamping, invalid regex fallback, and single-count tilde operator (~2)
    src = """
start: single_rep bad_re
single_rep: "a"~2
bad_re: /([a-z]+)/
"""
    ws, doc = _open(tmp_path, src, name="bounds.lark")
    res = generate_sample_sentences(
        ws,
        doc,
        count=0,
        max_depth=0,
        max_repeat=0,
        convergence_factor=0.0,
        seed=42,
        verify_parse=True,
    )
    assert res["ok"] is True
    assert len(res["sentences"]) <= 1
