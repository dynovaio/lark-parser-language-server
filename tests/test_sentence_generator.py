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


def test_sentence_generator_deep_precedence_and_subqueries(tmp_path: Path) -> None:
    import time

    grammar = """
// lark-lint: parser=lalr, start=start|query_main|evaluable
?start: query_main?
query_main: query_show | query_select
query_show: "SHOW" "EVENTS"
query_select: "SELECT" evaluable ("FROM" IDENT)?
?evaluable: or_expr
or_expr: and_expr | or_expr "OR" and_expr
and_expr: not_expr | and_expr "AND" not_expr
not_expr: "NOT" not_expr | cmp_expr
cmp_expr: add_expr | add_expr "=" add_expr
add_expr: mul_expr | add_expr "+" mul_expr
mul_expr: pow_expr | mul_expr "*" pow_expr
pow_expr: unary_expr | unary_expr "^" pow_expr
unary_expr: "+" unary_expr | "-" unary_expr | primary_expr
primary_expr: "(" query_select ")" | "(" or_expr ")" | IDENT | NUMBER
IDENT: /[a-z][a-z0-9_]{0,5}/
NUMBER: /[0-9]{1,4}/
%ignore " "
"""
    ws, doc = _open(tmp_path, grammar, name="deep_prec.lark")
    t0 = time.perf_counter()
    res = generate_sample_sentences(
        ws, doc, count=8, max_depth=15, seed=13, verify_parse=True
    )
    elapsed = time.perf_counter() - t0
    assert elapsed < 1.5
    assert res["ok"] is True
    assert res["startRule"] == "start"
    assert len(res["sentences"]) == 8
    assert all(s["valid"] is True for s in res["sentences"])
    assert len(res["availableStartRules"]) >= 12
    assert "or_expr" in res["availableStartRules"]
    assert "unary_expr" in res["availableStartRules"]

    for sub in ("or_expr", "unary_expr"):
        sub_res = generate_sample_sentences(
            ws, doc, start_rule=sub, count=8, max_depth=15, seed=19, verify_parse=True
        )
        assert sub_res["ok"] is True
        assert sub_res["startRule"] == sub
        assert len(sub_res["sentences"]) == 8
        assert all(s["valid"] is True for s in sub_res["sentences"])


def test_sentence_generator_unproductive_cycle_terminates_cleanly(
    tmp_path: Path,
) -> None:
    grammar = """
start: loop
loop: loop "x"
"""
    ws, doc = _open(tmp_path, grammar, name="unprod.lark")
    res = generate_sample_sentences(ws, doc, count=3, max_depth=10, seed=5)
    assert res["ok"] is True
    assert res["availableStartRules"] == ["start", "loop"]
    assert any("unproductive" in w.lower() for w in res["warnings"])


def test_sentence_generator_self_recursive_inline_group_at_max_depth(
    tmp_path: Path,
) -> None:
    grammar = """
start: expr
expr: ( "(" expr ")" | "x" )+
"""
    ws, doc = _open(tmp_path, grammar, name="inline_rec.lark")
    res = generate_sample_sentences(
        ws, doc, count=3, max_depth=1, seed=7, verify_parse=True
    )
    assert res["ok"] is True
    assert res["sentences"]
    assert all(s["valid"] is True for s in res["sentences"])


def test_sentence_generator_recursion_error_guard(tmp_path: Path, monkeypatch) -> None:
    import lark_parser_language_server.tools.sentence_generator as sg

    grammar = """
start: "a" | "b"
"""
    ws, doc = _open(tmp_path, grammar, name="rec_err.lark")

    def _boom(*_args, **_kwargs):
        raise RecursionError("simulated depth overflow")

    monkeypatch.setattr(sg, "_collect_sentences", _boom)
    res = generate_sample_sentences(ws, doc, count=2, seed=1)
    assert res["ok"] is False
    assert "recursion" in res["error"].lower()
    assert res["availableStartRules"] == ["start"]


def test_sentence_generator_template_cost_bounds_and_imported_start(
    tmp_path: Path,
) -> None:
    # Imported rule passed as start_rule is appended to availableStartRules
    base = tmp_path / "base_rules.lark"
    base.write_text('imported_entry: "ok"\n', encoding="utf-8")
    src = """
%import .base_rules.imported_entry
start: imported_entry
"""
    ws, doc = _open(tmp_path, src, name="imp_start.lark")
    res = generate_sample_sentences(
        ws, doc, start_rule="imported_entry", count=2, seed=1, verify_parse=False
    )
    assert res["ok"] is True
    assert "imported_entry" in res["availableStartRules"]

    # Recursive and unknown template cost guards terminate without hanging
    tpl_src = """
start: "ok" | bad_tpl{"x"} | unknown_tpl{"y"}
bad_tpl{x}: bad_tpl{bad_tpl{x}}
"""
    ws2, doc2 = _open(tmp_path, tpl_src, name="tpl_cost.lark")
    res2 = generate_sample_sentences(
        ws2, doc2, count=2, max_depth=3, seed=3, verify_parse=False
    )
    assert res2["ok"] is True
    assert any(s["text"] == "ok" for s in res2["sentences"])


def test_sentence_generator_internal_edge_cases(tmp_path: Path) -> None:
    import random

    import interegular

    import lark_parser_language_server.tools.sentence_generator as sg

    rng = random.Random(1)  # noqa: S311
    assert sg._strip_regex_delimiters("abc") == "abc"
    assert sg._strip_regex_delimiters("/abc") == "abc"
    assert sg._strip_regex_delimiters("/abc/i") == "abc"
    assert sg._pick_fsm_char(frozenset(), rng) is None
    assert sg._unescape_literal('"hi"i') == "hi"
    assert sg._parse_repeat_bounds([], 3) == (1, 1)
    assert sg._parse_repeat_bounds([sg.Token("OP", "~2")], 3) == (2, 2)
    assert sg._parse_repeat_bounds([sg.Token("OP", "~1..5")], 3) == (1, 3)

    # Walk FSM with empty accepting path and non-accepting fallback
    empty_fsm = interegular.parse_pattern("a?").to_fsm()
    assert sg._walk_fsm(empty_fsm, random.Random(0)) is not None  # noqa: S311
    # Sampler terminal/missing/unproductive branches
    model = sg._GrammarModel(
        rules={},
        terms={"T": []},
        declared_terms={"DECL"},
    )
    sampler = sg._SentenceSampler(
        model,
        {},
        {
            "rng": random.Random(1),  # noqa: S311
            "depth": 4,
            "repeat": 2,
            "conv": 0.6,
            "ascii_only": True,
        },
    )
    assert sampler.sample_rule("T", 0) == ["<T>"]
    assert sampler.sample_rule("DECL", 0) == ["<DECL>"]
    assert sampler.sample_rule("MISSING", 0) == []
    from types import SimpleNamespace

    assert sampler._sample_range(SimpleNamespace(start='"z"', end='"a"')) == "z"
    assert sampler._sample_token(sg.Token("OTHER", "raw"), 0, None) == ["raw"]
    assert sampler._sample_atom(123, 0, None) == ["123"]
    assert sg._verify_text(None, "x", "start")[0] is False
    # Regex with empty/unsupported intersection falls back gracefully
    assert isinstance(sg._sample_regex(r"/[a-z]{1,2}/", rng, True), str)
    assert sg._sample_regex(r"/([a-z])\1/", rng, True) == "x"
    # Unrecognized atom & expression cost defaults
    cost_ctx = sg._CostContext(model=model, min_cost={}, max_repeat=2)
    assert sg._atom_min_cost(123, cost_ctx) == sg._LEAF_COST
    empty_exp = SimpleNamespace(
        expressions=[SimpleNamespace(atom=sg.Token("STRING", '"a"'), operators=[])]
    )
    assert sg._exp_min_cost(empty_exp, cost_ctx) == sg._ZERO_COST
    # Empty grammar start rule returns ok=False
    ws, doc = _open(tmp_path, 'T: "a"\n', name="no_rules.lark")
    empty_res = generate_sample_sentences(ws, doc)
    assert empty_res["ok"] is False
    assert empty_res["availableStartRules"] == []
    # Whitespace ignore detection helpers
    assert sg._expansion_ignores_ws(
        SimpleNamespace(expressions=[SimpleNamespace(atom=sg.Token("TERMINAL", "WS"))])
    )
    assert sg._expansion_ignores_ws(
        SimpleNamespace(
            expressions=[SimpleNamespace(atom=sg.Token("REGEXP", r"/\s+/"))]
        )
    )
    # _parse_repeat_bounds unknown operator returns existing bounds
    assert sg._apply_repeat_operator("?", 1, 2, 3) == (0, 2)
    assert sg._apply_repeat_operator("!", 1, 2, 3) == (1, 2)


def test_sentence_generator_quoted_and_prefixed_regex_non_empty_interior(
    tmp_path: Path,
) -> None:
    grammar = r"""
start: val
?val: STRING | REGEX | BACKTICK
STRING: /'(?:\\.|[^'\\\r\n])*'/
REGEX: /r'(?:\\'|[^'\r\n])*'/
BACKTICK: /`(?:\\.|[^`\\\r\n])+`/
"""
    ws, doc = _open(tmp_path, grammar, name="quoted_rx.lark")
    res = generate_sample_sentences(
        ws, doc, count=10, max_depth=8, seed=17, verify_parse=True
    )
    assert res["ok"] is True
    assert len(res["sentences"]) == 10
    rich = 0
    for item in res["sentences"]:
        assert item["valid"] is True
        text = item["text"]
        assert text not in {"''", "r''", "`!`", "r'rrr'"}
        inner = text[2:-1] if text.startswith("r'") else text[1:-1]
        if sum(ch.isalnum() for ch in inner) >= 2:
            rich += 1
    assert rich >= 8


def test_sentence_generator_wrapper_leaf_parity_and_open_ident_priority(
    tmp_path: Path,
) -> None:
    grammar = """
start: atom
?atom: NULL | REGEX | ident | num | str_lit
ident: IDENT | soft_kw
soft_kw: "AUTO" | "SHOW" | "SLIDE"
num: NUMBER
str_lit: STRING
NULL: "NULL"
REGEX: /r'[a-z]{2,4}'/
IDENT: /[a-z][a-z0-9_]{1,5}/
NUMBER: /[1-9][0-9]{0,2}/
STRING: /'[a-z]{2,4}'/
%ignore " "
"""
    ws, doc = _open(tmp_path, grammar, name="leaf_parity.lark")
    res = generate_sample_sentences(
        ws, doc, count=10, max_depth=3, seed=23, verify_parse=True
    )
    assert res["ok"] is True
    texts = [s["text"] for s in res["sentences"]]
    bare_only = [t for t in texts if t == "NULL" or t.startswith("r'")]
    assert len(bare_only) < len(texts)

    id_res = generate_sample_sentences(
        ws,
        doc,
        start_rule="ident",
        count=10,
        max_depth=4,
        seed=29,
        verify_parse=True,
    )
    assert id_res["ok"] is True
    id_texts = [s["text"] for s in id_res["sentences"]]
    open_ids = [t for t in id_texts if t not in {"AUTO", "SHOW", "SLIDE"}]
    assert len(open_ids) >= 6


def test_sentence_generator_smart_join_and_lexer_coalescence_fallback(
    tmp_path: Path,
) -> None:
    import lark_parser_language_server.tools.sentence_generator as sg

    assert sg._smart_join_tokens([]) == ""
    assert (
        sg._smart_join_tokens(
            ["fn", "(", "a", ".", "b", ",", "arr", "[", "0", "]", ")"]
        )
        == "fn(a.b, arr[0])"
    )
    assert sg._smart_join_tokens(["WHERE", ".5"]) == "WHERE .5"
    assert sg._smart_join_tokens(["IN", "(", "1", ",", "2", ")"]) == "IN (1, 2)"
    assert sg._smart_join_tokens(['"key"', ":", "1"]) == '"key": 1'
    assert sg._smart_join_tokens(["$", "macro", "(", "x", ")"]) == "$macro(x)"
    assert sg._smart_join_tokens(["obj", ".0"]) == "obj.0"

    # Coalescence fallback: joining adjacent identifiers without space fails parse
    grammar = """
start: "a" "b"
%ignore " "
"""
    ws, doc = _open(tmp_path, grammar, name="coalesce.lark")
    verifier = sg._compile_verifier(ws, doc, "start")
    opts = {
        "separator": " ",
        "start": "start",
        "verify_parse": True,
        "use_smart_join": True,
    }
    text, valid, _ = sg._join_and_verify(["fn", "(", "a", ")"], opts, verifier)
    assert valid is False
    assert text == "fn(a)"

    # When smart join fails and raw join succeeds, raw join is selected
    fallback_grammar = """
start: WORD "(" ")"
WORD: /[a-z]+/
%ignore " "
"""
    ws2, doc2 = _open(tmp_path, fallback_grammar, name="smart_ok.lark")
    v2 = sg._compile_verifier(ws2, doc2, "start")
    text2, valid2, _ = sg._join_and_verify(["fn", "(", ")"], opts, v2)
    assert valid2 is True
    assert text2 == "fn()"

    # Force fallback via monkeypatched verifier that rejects smart text only
    def _reject_smart(_v, candidate: str, _s: str):
        return (candidate == "fn ( )"), None

    orig_verify = sg._verify_text
    try:
        sg._verify_text = _reject_smart
        text3, valid3, _ = sg._join_and_verify(["fn", "(", ")"], opts, v2)
    finally:
        sg._verify_text = orig_verify
    assert valid3 is True
    assert text3 == "fn ( )"


def test_sentence_generator_subcritical_precedence_conciseness(
    tmp_path: Path,
) -> None:
    import statistics

    grammar = """
start: stmt
stmt: show_stmt | del_stmt | sel_stmt
show_stmt: "SHOW" "ALL"
del_stmt: "DELETE" IDENT
sel_stmt: "SELECT" expr
?expr: or_expr
or_expr: and_expr | or_expr "OR" and_expr
and_expr: not_expr | and_expr "AND" not_expr
not_expr: "NOT" not_expr | cmp_expr
cmp_expr: add_expr | add_expr ("=" | "!=" | "<" | "<=" | ">" | ">=" | "LIKE" | "IN" | "IS") add_expr
add_expr: mul_expr | add_expr ("+" | "-") mul_expr
mul_expr: pow_expr | mul_expr ("*" | "/") pow_expr
pow_expr: unary_expr | unary_expr "^" pow_expr
unary_expr: "+" unary_expr | "-" unary_expr | primary
primary: IDENT | NUMBER | "(" expr ")"
IDENT: /[a-z][a-z0-9_]{1,5}/
NUMBER: /[1-9][0-9]{0,2}/
%ignore " "
"""
    ws, doc = _open(tmp_path, grammar, name="subcrit.lark")
    res = generate_sample_sentences(
        ws, doc, count=10, max_depth=15, seed=31, verify_parse=True
    )
    assert res["ok"] is True
    assert len(res["sentences"]) == 10
    assert all(s["valid"] is True for s in res["sentences"])
    token_counts = [s["tokenCount"] for s in res["sentences"]]
    assert statistics.median(token_counts) <= 18
    prefixes = {s["text"].split()[0] for s in res["sentences"]}
    assert len(prefixes) >= 2


def test_sentence_generator_fsm_finish_and_tier_helpers() -> None:
    import random
    from types import SimpleNamespace

    import interegular

    import lark_parser_language_server.tools.sentence_generator as sg

    rng = random.Random(3)  # noqa: S311
    fsm = interegular.parse_pattern(r"abc").to_fsm()
    dist = sg._fsm_dist_to_final(fsm)
    ctx = sg._FsmWalkCtx(fsm, sg._fsm_inverse_symbols(fsm), dist, rng)
    assert sg._finish_fsm_path(ctx, fsm.initial, []) == "abc"

    # Unreachable state returns None
    dead_ctx = sg._FsmWalkCtx(fsm, sg._fsm_inverse_symbols(fsm), {}, rng)
    assert sg._finish_fsm_path(dead_ctx, fsm.initial, []) is None
    dead_fsm = interegular.fsm.FSM(
        alphabet=fsm.alphabet, states={0}, initial=0, finals=set(), map={}
    )
    assert sg._walk_fsm(dead_fsm, rng) is None

    # No symbol map transition returns None
    empty_sym_ctx = sg._FsmWalkCtx(fsm, {}, dist, rng)
    assert sg._finish_fsm_path(empty_sym_ctx, fsm.initial, []) is None

    # _atom_touches_active on Maybe and TemplateUsage
    active = {"expr": 1}
    tpl = SimpleNamespace(rule="expr", arguments=[])
    assert (
        sg._atom_touches_active(
            SimpleNamespace(
                expansions=[SimpleNamespace(expressions=[SimpleNamespace(atom=tpl)])]
            ),
            active,
            None,
        )
        is False
    )
    # Directly test with real Ast node types
    fake_maybe = sg.Maybe.__new__(sg.Maybe)
    fake_maybe.expansions = []
    assert sg._atom_touches_active(fake_maybe, active, None) is False
    fake_tpl = sg.TemplateUsage.__new__(sg.TemplateUsage)
    fake_tpl.rule = sg.Token("RULE", "expr")
    fake_tpl.arguments = []
    assert sg._atom_touches_active(fake_tpl, active, None) is True

    # _visit_increment on AstRange and multi-expr expansion
    model = sg._GrammarModel()
    fake_range = sg.AstRange.__new__(sg.AstRange)
    fake_expr = sg.Expr.__new__(sg.Expr)
    fake_expr.atom = fake_range
    fake_expr.operators = []
    fake_exp = sg.Expansion.__new__(sg.Expansion)
    fake_exp.expressions = [fake_expr]
    assert sg._visit_increment(model, fake_exp) == 0.2
    fake_exp2 = sg.Expansion.__new__(sg.Expansion)
    fake_exp2.expressions = [fake_expr, fake_expr]
    assert sg._visit_increment(model, fake_exp2) == 1.0
