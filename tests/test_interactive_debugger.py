from __future__ import annotations

import json
from pathlib import Path

from lark_parser_language_server.debugger.interactive_session import (
    InteractiveDebugManager,
)
from lark_parser_language_server.server import LarkLanguageServer
from lark_parser_language_server.workspace import WorkspaceIndex

_CALC_GRAMMAR = """start: expr
?expr: expr "+" term -> add
     | term
term: NUMBER
%import common.NUMBER
%ignore " "
"""


def _open(tmp_path: Path, source: str = _CALC_GRAMMAR, name: str = "calc.lark"):
    ws = WorkspaceIndex()
    ws.workspace_roots = [tmp_path]
    path = tmp_path / name
    path.write_text(source, encoding="utf-8")
    doc = ws.open_document(path.as_uri(), source)
    return ws, doc


def test_debugger_micro_token_reduction_and_complete(tmp_path: Path) -> None:
    ws, doc = _open(tmp_path)
    mgr = InteractiveDebugManager()
    snap = mgr.start(ws, doc, input_text="1 + 2", start_rule="start")

    assert snap["sessionId"] is not None
    assert snap["status"] == "paused"
    assert snap["reason"] == "entry"
    assert snap["lookaheadToken"]["type"] == "NUMBER"
    assert snap["stateStack"]
    assert "kernelItems" in snap["stateStack"][0]
    assert "items" in snap["stateStack"][0]

    sid = snap["sessionId"]
    saw_shift = False
    saw_reduce = False
    for _ in range(30):
        snap = mgr.step(sid, granularity="micro")
        action = snap["lastAction"]
        if action and action["kind"] == "shift":
            saw_shift = True
        elif action and action["kind"] == "reduce":
            saw_reduce = True
        if snap["status"] == "completed":
            break

    assert saw_shift is True
    assert saw_reduce is True
    assert snap["status"] == "completed"
    assert snap["reason"] == "eof"
    assert snap["resultTree"] is not None
    assert "add" in (snap["prettyText"] or "")

    stopped = mgr.stop(sid)
    assert stopped == {"stopped": True, "sessionId": sid}


def test_debugger_breakpoints_by_alias_and_line(tmp_path: Path) -> None:
    ws, doc = _open(tmp_path)
    mgr = InteractiveDebugManager()
    # Line 1 (0-based) is `?expr: expr "+" term -> add`
    snap = mgr.start(
        ws,
        doc,
        input_text="1 + 2",
        breakpoints=[{"uri": doc.uri, "line": 1}],
    )
    sid = snap["sessionId"]
    res = mgr.step(sid, granularity="continue")
    assert res["status"] == "paused"
    assert res["reason"] == "breakpoint"
    assert res["lastAction"]["kind"] == "reduce"
    assert res["lastAction"]["alias"] == "add"

    # Continue with terminal breakpoint
    res2 = mgr.step(sid, granularity="continue", breakpoints=["NUMBER"])
    assert res2["status"] == "completed"


def test_debugger_rejects_earley_and_dynamic_lexer(tmp_path: Path) -> None:
    ws, doc = _open(tmp_path)
    mgr = InteractiveDebugManager()

    earley = mgr.start(ws, doc, input_text="1", parser="earley")
    assert earley["sessionId"] is None
    assert earley["status"] == "error"
    assert earley["error"]["kind"] == "grammar_error"

    dyn = mgr.start(ws, doc, input_text="1", lexer="dynamic")
    assert dyn["sessionId"] is None
    assert dyn["status"] == "error"
    assert dyn["error"]["kind"] == "grammar_error"


def test_debugger_parse_error_and_lru_eviction(tmp_path: Path) -> None:
    ws, doc = _open(tmp_path)
    mgr = InteractiveDebugManager(max_sessions=2)
    s1 = mgr.start(ws, doc, input_text="1 + + 2")
    err_snap = mgr.step(s1["sessionId"], granularity="continue")
    assert err_snap["status"] == "error"
    assert err_snap["reason"] == "error"

    s2 = mgr.start(ws, doc, input_text="1")
    s3 = mgr.start(ws, doc, input_text="2")
    assert s2["sessionId"] is not None
    assert s3["sessionId"] is not None
    evicted = mgr.state(s1["sessionId"])
    assert evicted["status"] == "error"


def test_server_debug_handlers_deserialize_object(tmp_path: Path) -> None:
    server = LarkLanguageServer()
    path = tmp_path / "srv.lark"
    path.write_text(_CALC_GRAMMAR, encoding="utf-8")
    server.workspace_index.open_document(path.as_uri(), _CALC_GRAMMAR)

    raw_start = json.dumps(
        {
            "textDocument": {"uri": path.as_uri()},
            "input": "1 + 2",
            "breakpoints": ["add"],
        }
    )
    start_params = json.loads(raw_start, object_hook=server.lsp._deserialize_message)
    snap = server.debug_start_handler()(start_params)
    assert snap["status"] == "paused"
    sid = snap["sessionId"]

    raw_step = json.dumps({"sessionId": sid, "granularity": "continue"})
    step_params = json.loads(raw_step, object_hook=server.lsp._deserialize_message)
    step_snap = server.debug_step_handler()(step_params)
    assert step_snap["reason"] == "breakpoint"

    raw_state = json.dumps({"sessionId": sid})
    state_params = json.loads(raw_state, object_hook=server.lsp._deserialize_message)
    state_snap = server.debug_state_handler()(state_params)
    assert state_snap["sessionId"] == sid

    raw_stop = json.dumps({"sessionId": sid})
    stop_params = json.loads(raw_stop, object_hook=server.lsp._deserialize_message)
    stop_res = server.debug_stop_handler()(stop_params)
    assert stop_res["stopped"] is True


def test_debugger_state_stack_has_kernel_items_and_line_breakpoints(
    tmp_path: Path,
) -> None:
    grammar = """start: expr
?expr: expr "+" term -> add
     | term
term: NUMBER
NUMBER: /[0-9]+/
%ignore " "
"""
    ws, doc = _open(tmp_path, grammar, name="items.lark")
    mgr = InteractiveDebugManager()
    # Line 4 (0-based) is `NUMBER: /[0-9]+/`
    snap = mgr.start(
        ws,
        doc,
        input_text="10 + 20",
        lexer="basic",
        breakpoints=[{"uri": doc.uri, "line": 4}],
    )
    assert snap["status"] == "paused"
    assert snap["stateStack"][0]["label"] == f"State {snap['stateStack'][0]['stateId']}"
    assert snap["stateStack"][0]["kernelItems"]
    assert snap["stateStack"][0]["items"]
    assert snap["activeBreakpoints"]

    hit = mgr.step(snap["sessionId"], granularity="token")
    assert hit["reason"] == "breakpoint"
    assert hit["lastAction"]["kind"] == "shift"

    red = mgr.step(snap["sessionId"], granularity="reduction")
    assert red["lastAction"]["kind"] == "reduce"
    assert red["stateStack"][-1]["kernelItems"]

    # Continue hits the second NUMBER breakpoint, then finishes on next continue
    hit2 = mgr.step(snap["sessionId"], granularity="continue")
    assert hit2["reason"] == "breakpoint"
    done = mgr.step(snap["sessionId"], granularity="continue")
    assert done["status"] == "completed"
    done2 = mgr.step(snap["sessionId"], granularity="micro")
    assert done2["status"] == "completed"


def test_debugger_errors_close_document_and_missing_session(tmp_path: Path) -> None:
    ws, doc = _open(tmp_path)
    mgr = InteractiveDebugManager()

    # Lexical error on start
    bad_lex = mgr.start(ws, doc, input_text="@@@")
    assert bad_lex["status"] == "error"
    assert bad_lex["sessionId"] is None

    # LALR conflict grammar
    ws2, doc2 = _open(tmp_path, 'start: a | b\na: "x"\nb: "x"\n', name="conf.lark")
    conflict = mgr.start(ws2, doc2, input_text="x")
    assert conflict["status"] == "error"
    assert conflict["error"]["kind"] == "grammar_error"

    # Unknown session
    assert mgr.step("missing")["status"] == "error"
    assert mgr.state("missing")["status"] == "error"
    assert mgr.stop("missing") == {"stopped": False, "sessionId": "missing"}

    # close_document removes all sessions for that URI
    s = mgr.start(ws, doc, input_text="1 + 2", lexer="auto")
    sid = s["sessionId"]
    mgr.close_document(doc.uri)
    assert mgr.state(sid)["status"] == "error"


def test_debugger_concurrent_race_conditions(tmp_path: Path) -> None:
    from concurrent.futures import ThreadPoolExecutor

    ws, doc = _open(tmp_path)
    mgr = InteractiveDebugManager(max_sessions=4)

    def _worker(idx: int) -> None:
        snap = mgr.start(ws, doc, input_text="1 + 2 + 3", breakpoints=["add"])
        sid = snap.get("sessionId")
        if not sid:
            return
        mgr.step(sid, granularity=("micro", "token", "reduction", "continue")[idx % 4])
        mgr.state(sid)
        if idx % 5 == 0:
            mgr.close_document(doc.uri)
        else:
            mgr.stop(sid)

    with ThreadPoolExecutor(max_workers=8) as pool:
        list(pool.map(_worker, range(40)))
