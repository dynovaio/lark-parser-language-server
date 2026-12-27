from __future__ import annotations

from pathlib import Path

from lark_parser_language_server.visualization.graphs import (
    build_dependency_graph,
    build_lalr_state_graph,
)
from tests.fixtures import open_workspace_doc, open_workspace_docs


def test_dependency_graph_cycles_imports_and_reachability(tmp_path: Path) -> None:
    base_src = 'helper: "h"\n'
    main_src = (
        "%import common.WS\n"
        "%import .base.helper\n"
        "start: expr\n"
        'expr: expr "+" atom | atom\n'
        'atom: "(" expr ")" | helper | sep{missing_ref}\n'
        "sep{x}: x\n"
        'orphan: "z"\n'
        "%ignore WS\n"
    )
    ws, uris = open_workspace_docs(
        tmp_path, {"base.lark": base_src, "main.lark": main_src}
    )
    main_uri = uris["main.lark"]

    graph = build_dependency_graph(ws, ws.open_documents[main_uri])
    nodes = {n["id"]: n for n in graph["nodes"]}

    assert nodes["start"]["isStart"] is True
    assert nodes["start"]["isReachable"] is True
    assert nodes["orphan"]["isReachable"] is False
    assert nodes["WS"]["kind"] == "imported_terminal"
    assert nodes["WS"]["isStdlib"] is True
    assert nodes["helper"]["kind"] == "imported_rule"
    assert nodes["missing_ref"]["kind"] == "unresolved"

    # Mutual recursion expr <-> atom detected by Tarjan.
    assert nodes["expr"]["inCycle"] is True
    assert nodes["atom"]["inCycle"] is True
    assert nodes["expr"]["sccId"] == nodes["atom"]["sccId"]
    assert any(set(c) == {"expr", "atom"} for c in graph["cycles"])

    edge_kinds = {(e["source"], e["target"], e["kind"]) for e in graph["edges"]}
    assert ("atom", "missing_ref", "template_arg") in edge_kinds
    assert ("%ignore", "WS", "ignore") in edge_kinds


def test_lalr_state_graph_determinism_conflicts_filter_and_truncation(
    tmp_path: Path,
) -> None:
    sr_src = 'start: expr\nexpr: expr "+" expr | "a"\n'
    ws, uri = open_workspace_doc(tmp_path, "sr.lark", sr_src)
    first = build_lalr_state_graph(ws, ws.open_documents[uri])
    second = build_lalr_state_graph(ws, ws.open_documents[uri])

    assert first["ok"] is True
    assert first["error"] is None
    assert first["truncated"] is False
    assert first == second
    assert any(c["kind"] == "shift_reduce" for c in first["conflicts"])
    assert any(s["hasConflict"] for s in first["states"])
    assert first["transitions"]
    assert all(
        tr["source"] == tr["from"] and tr["target"] == tr["to"]
        for tr in first["transitions"]
    )

    # Rule filter keeps matching states + 1-hop neighbors.
    filtered = build_lalr_state_graph(ws, ws.open_documents[uri], rule_filter="expr")
    assert filtered["ok"] is True
    assert len(filtered["states"]) >= 1

    # Reduce/Reduce conflict detection.
    rr_src = 'start: a | b\na: "x"\nb: "x"\n'
    ws_rr, uri_rr = open_workspace_doc(tmp_path, "rr.lark", rr_src)
    rr_graph = build_lalr_state_graph(ws_rr, ws_rr.open_documents[uri_rr])
    assert rr_graph["ok"] is True
    assert any(c["kind"] == "reduce_reduce" for c in rr_graph["conflicts"])

    # Truncation clamps to minimum 10, so test on grammar with > 10 states or small limit.
    big_src = (
        "start: s1\n"
        's1: "a" s2\ns2: "b" s3\ns3: "c" s4\ns4: "d" s5\n'
        's5: "e" s6\ns6: "f" s7\ns7: "g" s8\ns8: "h" s9\n'
        's9: "i" s10\ns10: "j" s11\ns11: "k"\n'
    )
    ws_big, uri_big = open_workspace_doc(tmp_path, "big.lark", big_src)
    truncated = build_lalr_state_graph(
        ws_big, ws_big.open_documents[uri_big], max_states=10
    )
    assert truncated["ok"] is True
    assert truncated["totalStates"] > 10
    assert truncated["truncated"] is True
    assert len(truncated["states"]) == 10


def test_lalr_state_graph_broken_grammar(tmp_path: Path) -> None:
    ws, uri = open_workspace_doc(tmp_path, "broken.lark", "start: UNDEFINED_SYM\n")
    graph = build_lalr_state_graph(ws, ws.open_documents[uri])
    assert graph["ok"] is False
    assert graph["error"] is not None
    assert graph["totalStates"] == 0
    assert graph["states"] == []


def test_visualization_common_and_empty_lalr_graph():
    from lark_parser_language_server.document import LarkDocument
    from lark_parser_language_server.visualization.common import is_stdlib_document
    from lark_parser_language_server.visualization.graphs import build_lalr_state_graph
    from lark_parser_language_server.workspace import WorkspaceIndex

    ws = WorkspaceIndex()
    doc = LarkDocument("untitled:empty.lark", 'TERM: "a"\n')
    assert is_stdlib_document(doc) is False
    res = build_lalr_state_graph(ws, doc)
    assert res["states"] == []
