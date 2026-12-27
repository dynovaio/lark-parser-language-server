"""Interactive LALR(1) shift/reduce stepping debugger backed by Lark."""

from __future__ import annotations

import threading
import uuid
from collections import OrderedDict
from collections.abc import Iterator
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from lark import Lark, Token, Tree
from lark.exceptions import (
    LarkError,
    UnexpectedCharacters,
    UnexpectedEOF,
    UnexpectedToken,
)
from lark.parsers.lalr_analysis import Reduce, Shift

from lark_parser_language_server.analysis.directives import parse_lint_directives
from lark_parser_language_server.analysis.lalr_analyzer import (
    _build_earley_kwargs,
    _normalize_source_for_validation,
    _select_start_rules,
    _unmangle_rule_name,
)
from lark_parser_language_server.playground.runner import (
    _build_origin_index,
    _compute_closure_docs,
    _format_grammar_location,
    _OriginInfo,
    _serialize_parse_error,
    _TreeSerializer,
)
from lark_parser_language_server.syntax_tree.nodes import (
    Expansion,
    Extend,
    Override,
    Rule,
    Term,
)

if TYPE_CHECKING:
    from lark_parser_language_server.document import LarkDocument
    from lark_parser_language_server.workspace import WorkspaceIndex

_DEFAULT_MAX_SESSIONS = 16
_MAX_CONTINUE_STEPS = 50_000
_SUPPORTED_LEXERS = {"auto", "contextual", "basic"}
_VALID_GRANULARITIES = {"micro", "token", "reduction", "continue"}
_EOF_TOKEN = Token("$END", "")


@dataclass
class _ResolvedBreakpoints:
    names: set[str] = field(default_factory=set)
    rule_names: set[str] = field(default_factory=set)
    alias_names: set[str] = field(default_factory=set)
    term_names: set[str] = field(default_factory=set)
    raw: list[Any] = field(default_factory=list)

    def matches_reduce(self, rule_name: str, alias: str | None) -> bool:
        if rule_name in self.rule_names or rule_name in self.names:
            return True
        if alias and (alias in self.alias_names or alias in self.names):
            return True
        return False

    def matches_shift(self, token_type: str) -> bool:
        return token_type in self.term_names or token_type in self.names

    def to_list(self) -> list[Any]:
        return list(self.raw)


@dataclass
class _DebugSession:
    session_id: str
    uri: str
    start_rule: str
    lexer: str
    input_text: str
    closure_docs: list[LarkDocument]
    origin_index: dict[str, _OriginInfo]
    lark_inst: Lark
    interactive: Any
    lex_iter: Iterator[Token]
    lookahead: Token
    state_items_by_id: dict[int, tuple[list[str], list[dict[str, Any]]]]
    breakpoints: _ResolvedBreakpoints = field(default_factory=_ResolvedBreakpoints)
    consumed_tokens: list[dict[str, Any]] = field(default_factory=list)
    status: str = "paused"
    reason: str = "entry"
    step_count: int = 0
    last_action: dict[str, Any] | None = None
    result_tree: Any = None
    error: dict[str, Any] | None = None


def _grammar_error_snapshot(
    *,
    uri: str,
    start_rule: str | None,
    lexer: str,
    message: str,
) -> dict[str, Any]:
    return {
        "sessionId": None,
        "uri": uri,
        "startRule": start_rule,
        "lexer": lexer,
        "status": "error",
        "reason": "error",
        "stepCount": 0,
        "lastAction": None,
        "lookaheadToken": None,
        "consumedTokens": [],
        "stateStack": [],
        "valueStack": [],
        "accepts": [],
        "activeBreakpoints": [],
        "resultTree": None,
        "prettyText": None,
        "error": {
            "kind": "grammar_error",
            "message": message,
            "line": 0,
            "character": 0,
            "offset": 0,
            "length": 0,
            "expected": [],
            "unexpected": None,
            "context": "",
        },
    }


def _serialize_token_info(
    tok: Token,
    origin_index: dict[str, _OriginInfo],
) -> dict[str, Any]:
    start_line = (tok.line or 1) - 1
    start_col = (tok.column or 1) - 1
    end_line = (tok.end_line or tok.line or 1) - 1
    end_col = (
        (tok.end_column - 1) if tok.end_column is not None else start_col + len(tok)
    )
    lookup = _unmangle_rule_name(tok.type)
    return {
        "type": tok.type,
        "value": str(tok),
        "range": {
            "start": {"line": start_line, "character": start_col},
            "end": {"line": end_line, "character": max(start_col, end_col)},
        },
        "startOffset": tok.start_pos if tok.start_pos is not None else 0,
        "endOffset": tok.end_pos if tok.end_pos is not None else 0,
        "grammarLocation": _format_grammar_location(origin_index.get(lookup)),
    }


def _item_range_contains(meta: Any, line_0: int) -> bool:
    if meta is None or meta.empty:
        return False
    return (meta.line - 1) <= line_0 <= (meta.end_line - 1)


def _match_expansion_line(
    rule_name: str,
    expansions: list[Expansion],
    line_0: int,
    resolved: _ResolvedBreakpoints,
) -> bool:
    for exp in expansions:
        if exp.alias is not None and _item_range_contains(exp.meta, line_0):
            resolved.alias_names.add(str(exp.alias))
            return True
    resolved.rule_names.add(rule_name)
    return True


def _resolve_line_breakpoint(
    closure_docs: list[LarkDocument],
    target_uri: str,
    line_0: int,
    resolved: _ResolvedBreakpoints,
) -> None:
    doc = next((d for d in closure_docs if d.uri == target_uri), None)
    if doc is None:
        return
    ast = doc._effective_ast()
    if ast is None:
        return
    for stmt in ast.statements:
        target = stmt.definition if isinstance(stmt, (Override, Extend)) else stmt
        if isinstance(target, Term) and _item_range_contains(target.meta, line_0):
            resolved.term_names.add(str(target.name))
            return
        if isinstance(target, Rule) and _item_range_contains(target.meta, line_0):
            _match_expansion_line(str(target.name), target.expansions, line_0, resolved)
            return


def _resolve_breakpoints(
    raw_breakpoints: list[Any] | None,
    closure_docs: list[LarkDocument],
    default_uri: str,
) -> _ResolvedBreakpoints:
    resolved = _ResolvedBreakpoints()
    if not raw_breakpoints:
        return resolved
    for bp in raw_breakpoints:
        if isinstance(bp, str) and bp:
            resolved.names.add(bp)
            resolved.raw.append(bp)
        elif isinstance(bp, dict) and isinstance(bp.get("line"), int):
            uri = str(bp.get("uri") or default_uri)
            line_0 = int(bp["line"])
            _resolve_line_breakpoint(closure_docs, uri, line_0, resolved)
            resolved.raw.append({"uri": uri, "line": line_0})
    return resolved


def _build_state_items_index(
    lark_inst: Lark,
) -> dict[int, tuple[list[str], list[dict[str, Any]]]]:
    """Precompute formatted LR kernel items for each parser state id."""
    result: dict[int, tuple[list[str], list[dict[str, Any]]]] = {}
    parser_obj = getattr(lark_inst, "parser", None)
    lalr_parser = getattr(parser_obj, "parser", None)
    parse_table = getattr(lalr_parser, "_parse_table", None) or getattr(
        lalr_parser, "parse_table", None
    )
    states = getattr(parse_table, "states", {}) if parse_table is not None else {}

    for state_id, actions in states.items():
        kernel_strings: list[str] = []
        items: list[dict[str, Any]] = []
        seen: set[str] = set()
        for tok_name, (action, arg) in actions.items():
            if action is Reduce:
                origin = _unmangle_rule_name(str(arg.origin.name))
                alias = str(arg.alias) if arg.alias is not None else None
                before = [str(s.name) for s in arg.expansion]
                key = f"{origin}:{' '.join(before)}:{alias}"
                if key not in seen:
                    seen.add(key)
                    rhs = " ".join(before)
                    label = f"{origin} -> {rhs} •" if rhs else f"{origin} -> •"
                    kernel_strings.append(label)
                    items.append(
                        {
                            "rule": origin,
                            "alias": alias,
                            "beforeDot": before,
                            "afterDot": [],
                            "isComplete": True,
                            "lookaheads": [str(tok_name)],
                        }
                    )
            elif action is Shift:
                label = f"shift • {tok_name} -> s{arg}"
                if label not in seen:
                    seen.add(label)
                    kernel_strings.append(label)
                    items.append(
                        {
                            "rule": "shift",
                            "alias": None,
                            "beforeDot": [],
                            "afterDot": [str(tok_name)],
                            "isComplete": False,
                            "lookaheads": [str(tok_name)],
                            "targetState": int(arg),
                        }
                    )
        result[int(state_id)] = (sorted(kernel_strings), items)
    return result


def _serialize_state_stack(session: _DebugSession) -> list[dict[str, Any]]:
    ps = session.interactive.parser_state
    stack: list[dict[str, Any]] = []
    for state_id in ps.state_stack:
        sid = int(state_id)
        kernel_strings, items = session.state_items_by_id.get(sid, ([], []))
        stack.append(
            {
                "stateId": sid,
                "label": f"State {sid}",
                "kernelItems": kernel_strings,
                "items": items,
            }
        )
    return stack


def _serialize_snapshot(session: _DebugSession) -> dict[str, Any]:
    ps = session.interactive.parser_state
    serializer = _TreeSerializer(session.origin_index)
    value_stack = [serializer.serialize(v) for v in ps.value_stack]
    result_tree = None
    pretty_text = None
    if session.result_tree is not None:
        result_tree = serializer.serialize(session.result_tree)
        if isinstance(session.result_tree, Tree):
            pretty_text = session.result_tree.pretty()
    try:
        accepts = sorted(session.interactive.accepts())
    except (KeyError, AttributeError, TypeError):
        accepts = []
    return {
        "sessionId": session.session_id,
        "uri": session.uri,
        "startRule": session.start_rule,
        "lexer": session.lexer,
        "status": session.status,
        "reason": session.reason,
        "stepCount": session.step_count,
        "lastAction": session.last_action,
        "lookaheadToken": (
            _serialize_token_info(session.lookahead, session.origin_index)
            if session.status != "completed"
            else None
        ),
        "consumedTokens": list(session.consumed_tokens),
        "stateStack": _serialize_state_stack(session),
        "valueStack": value_stack,
        "accepts": accepts,
        "activeBreakpoints": session.breakpoints.to_list(),
        "resultTree": result_tree,
        "prettyText": pretty_text,
        "error": session.error,
    }


def _apply_shift(
    session: _DebugSession,
    ps: Any,
    callbacks: dict[Any, Any],
    tok: Token,
    target_state: int,
) -> tuple[str, bool]:
    ps.state_stack.append(target_state)
    val = callbacks[tok.type](tok) if tok.type in callbacks else tok
    ps.value_stack.append(val)
    tok_info = _serialize_token_info(tok, session.origin_index)
    session.consumed_tokens.append(tok_info)
    session.last_action = {
        "kind": "shift",
        "token": tok_info,
        "toState": int(target_state),
    }
    session.lookahead = next(session.lex_iter, _EOF_TOKEN)
    return "shift", session.breakpoints.matches_shift(tok.type)


def _apply_reduce(
    session: _DebugSession,
    ps: Any,
    states: dict[Any, Any],
    callbacks: dict[Any, Any],
    tok: Token,
    rule: Any,
) -> tuple[str, bool]:
    size = len(rule.expansion)
    if size:
        popped = ps.value_stack[-size:]
        del ps.state_stack[-size:]
        del ps.value_stack[-size:]
    else:
        popped = []
    ps.value_stack.append(callbacks[rule](popped))
    _goto_action, new_state = states[ps.state_stack[-1]][rule.origin.name]
    ps.state_stack.append(new_state)
    rule_name = _unmangle_rule_name(str(rule.origin.name))
    alias_name = str(rule.alias) if rule.alias is not None else None
    lookup_key = alias_name if alias_name is not None else rule_name
    session.last_action = {
        "kind": "reduce",
        "rule": rule_name,
        "alias": alias_name,
        "poppedCount": size,
        "toState": int(new_state),
        "grammarLocation": _format_grammar_location(
            session.origin_index.get(lookup_key)
        ),
    }
    if tok.type == "$END" and ps.state_stack[-1] == ps.parse_conf.end_state:
        session.status = "completed"
        session.reason = "eof"
        session.result_tree = ps.value_stack[-1] if ps.value_stack else None
        return "reduce", False
    return "reduce", session.breakpoints.matches_reduce(rule_name, alias_name)


def _advance_micro_step(session: _DebugSession) -> tuple[str | None, bool]:
    """Execute one Shift or Reduce micro-step. Returns ``(kind, hit_breakpoint)``."""
    ps = session.interactive.parser_state
    states = ps.parse_conf.states
    callbacks = ps.parse_conf.callbacks
    tok = session.lookahead
    state_actions = states[ps.state_stack[-1]]
    if tok.type not in state_actions:
        if tok.type == "$END":
            raise UnexpectedEOF(expected=state_actions.keys(), state=ps.state_stack[-1])
        raise UnexpectedToken(
            tok, expected=state_actions.keys(), state=ps.state_stack[-1]
        )
    action, arg = state_actions[tok.type]
    session.step_count += 1
    if action is Shift:
        return _apply_shift(session, ps, callbacks, tok, arg)
    return _apply_reduce(session, ps, states, callbacks, tok, arg)


class InteractiveDebugManager:
    """LRU-bounded manager for interactive LALR(1) debug sessions."""

    def __init__(self, max_sessions: int = _DEFAULT_MAX_SESSIONS) -> None:
        self._max_sessions = max(1, max_sessions)
        self._sessions: OrderedDict[str, _DebugSession] = OrderedDict()
        self._lock = threading.RLock()

    def _evict_if_needed(self) -> None:
        while len(self._sessions) >= self._max_sessions:
            self._sessions.popitem(last=False)

    def _get_session(self, session_id: str) -> _DebugSession | None:
        session = self._sessions.get(session_id)
        if session is not None:
            self._sessions.move_to_end(session_id)
        return session

    def _missing_session_response(self, session_id: str) -> dict[str, Any]:
        return _grammar_error_snapshot(
            uri="",
            start_rule=None,
            lexer="contextual",
            message=f"Unknown or expired debug session: {session_id!r}.",
        )

    def _validate_start(
        self,
        workspace_index: WorkspaceIndex,
        doc: LarkDocument,
        start_rule: str | None,
        parser: str,
        lexer: str,
    ) -> tuple[str, str] | dict[str, Any]:
        if parser.lower() != "lalr":
            return _grammar_error_snapshot(
                uri=doc.uri,
                start_rule=start_rule,
                lexer=lexer,
                message=f"Interactive stepping only supports parser='lalr', got {parser!r}.",
            )
        req_lexer = lexer.lower() if lexer else "contextual"
        if req_lexer not in _SUPPORTED_LEXERS:
            return _grammar_error_snapshot(
                uri=doc.uri,
                start_rule=start_rule,
                lexer=req_lexer,
                message=(
                    f"Lexer {lexer!r} is not supported for interactive LALR(1) debugging. "
                    "Use 'contextual', 'basic', or 'auto'."
                ),
            )
        effective_lexer = "contextual" if req_lexer == "auto" else req_lexer
        directives = parse_lint_directives(doc.source.splitlines())
        starts, _ = _select_start_rules(
            doc, directives, workspace_index.analysis_start_rules
        )
        effective_start = (
            start_rule
            if start_rule and start_rule in starts
            else (start_rule or (starts[0] if starts else None))
        )
        if not effective_start:
            return _grammar_error_snapshot(
                uri=doc.uri,
                start_rule=None,
                lexer=effective_lexer,
                message="No start rule found in grammar.",
            )
        return effective_start, effective_lexer

    def _compile_interactive(
        self,
        workspace_index: WorkspaceIndex,
        doc: LarkDocument,
        *,
        input_text: str,
        effective_start: str,
        effective_lexer: str,
        keep_all_tokens: bool,
    ) -> tuple[Lark, Any, Any, Token] | dict[str, Any]:
        try:
            lark_inst = Lark(
                _normalize_source_for_validation(doc),
                parser="lalr",
                lexer=effective_lexer,
                start=effective_start,
                strict=True,
                keep_all_tokens=bool(keep_all_tokens),
                propagate_positions=True,
                **_build_earley_kwargs(doc, workspace_index),
            )
            ip = lark_inst.parse_interactive(input_text, start=effective_start)
            lex_iter = iter(ip.lexer_thread.lex(ip.parser_state))
            lookahead = next(lex_iter, _EOF_TOKEN)
            return lark_inst, ip, lex_iter, lookahead
        except (LarkError, ValueError, TypeError) as exc:
            if isinstance(exc, (UnexpectedCharacters, UnexpectedToken, UnexpectedEOF)):
                err = _serialize_parse_error(exc, input_text)
                snap = _grammar_error_snapshot(
                    uri=doc.uri,
                    start_rule=effective_start,
                    lexer=effective_lexer,
                    message=err["message"],
                )
                snap["error"] = err
                return snap
            return _grammar_error_snapshot(
                uri=doc.uri,
                start_rule=effective_start,
                lexer=effective_lexer,
                message=str(exc),
            )

    def _store_session(
        self,
        workspace_index: WorkspaceIndex,
        doc: LarkDocument,
        *,
        input_text: str,
        effective_start: str,
        effective_lexer: str,
        compiled: tuple[Lark, Any, Any, Token],
        breakpoints: list[Any] | None,
    ) -> dict[str, Any]:
        lark_inst, ip, lex_iter, lookahead = compiled
        closure_docs = _compute_closure_docs(workspace_index, doc)
        origin_index = _build_origin_index(closure_docs)
        resolved_bps = _resolve_breakpoints(breakpoints, closure_docs, doc.uri)
        state_items = _build_state_items_index(lark_inst)
        with self._lock:
            self._evict_if_needed()
            sid = uuid.uuid4().hex
            session = _DebugSession(
                session_id=sid,
                uri=doc.uri,
                start_rule=effective_start,
                lexer=effective_lexer,
                input_text=input_text,
                closure_docs=closure_docs,
                origin_index=origin_index,
                lark_inst=lark_inst,
                interactive=ip,
                lex_iter=lex_iter,
                lookahead=lookahead,
                state_items_by_id=state_items,
                breakpoints=resolved_bps,
            )
            self._sessions[sid] = session
            return _serialize_snapshot(session)

    def start(
        self,
        workspace_index: WorkspaceIndex,
        doc: LarkDocument,
        *,
        input_text: str,
        start_rule: str | None = None,
        parser: str = "lalr",
        lexer: str = "contextual",
        keep_all_tokens: bool = False,
        breakpoints: list[Any] | None = None,
    ) -> dict[str, Any]:
        """Compile grammar as LALR(1) and create a paused debug session."""
        validated = self._validate_start(
            workspace_index, doc, start_rule, parser, lexer
        )
        if isinstance(validated, dict):
            return validated
        effective_start, effective_lexer = validated
        compiled = self._compile_interactive(
            workspace_index,
            doc,
            input_text=input_text,
            effective_start=effective_start,
            effective_lexer=effective_lexer,
            keep_all_tokens=keep_all_tokens,
        )
        if isinstance(compiled, dict):
            return compiled
        return self._store_session(
            workspace_index,
            doc,
            input_text=input_text,
            effective_start=effective_start,
            effective_lexer=effective_lexer,
            compiled=compiled,
            breakpoints=breakpoints,
        )

    def step(
        self,
        session_id: str,
        *,
        granularity: str = "micro",
        breakpoints: list[Any] | None = None,
    ) -> dict[str, Any]:
        """Advance a debug session according to ``granularity``."""
        with self._lock:
            session = self._get_session(session_id)
            if session is None:
                return self._missing_session_response(session_id)
            if breakpoints is not None:
                session.breakpoints = _resolve_breakpoints(
                    breakpoints, session.closure_docs, session.uri
                )
            if session.status != "paused":
                return _serialize_snapshot(session)

            eff_gran = granularity if granularity in _VALID_GRANULARITIES else "micro"
            limit = _MAX_CONTINUE_STEPS
            steps_done = 0
            try:
                while steps_done < limit and session.status == "paused":
                    kind, hit_bp = _advance_micro_step(session)
                    steps_done += 1
                    if session.status != "paused":
                        break
                    if hit_bp:
                        session.reason = "breakpoint"
                        break
                    if eff_gran == "micro":
                        session.reason = "step"
                        break
                    if eff_gran == "token" and kind == "shift":
                        session.reason = "step"
                        break
                    if eff_gran == "reduction" and kind == "reduce":
                        session.reason = "step"
                        break
            except (LarkError, ValueError, TypeError) as exc:
                session.status = "error"
                session.reason = "error"
                session.error = _serialize_parse_error(exc, session.input_text)

            return _serialize_snapshot(session)

    def state(
        self,
        session_id: str,
        *,
        breakpoints: list[Any] | None = None,
    ) -> dict[str, Any]:
        """Return the current snapshot for ``session_id``."""
        with self._lock:
            session = self._get_session(session_id)
            if session is None:
                return self._missing_session_response(session_id)
            if breakpoints is not None:
                session.breakpoints = _resolve_breakpoints(
                    breakpoints, session.closure_docs, session.uri
                )
            return _serialize_snapshot(session)

    def stop(self, session_id: str) -> dict[str, Any]:
        """Terminate and remove a debug session."""
        with self._lock:
            removed = self._sessions.pop(session_id, None) is not None
        return {"stopped": removed, "sessionId": session_id}

    def close_document(self, uri: str) -> None:
        """Remove any active debug sessions associated with ``uri``."""
        with self._lock:
            stale = [sid for sid, sess in self._sessions.items() if sess.uri == uri]
            for sid in stale:
                self._sessions.pop(sid, None)
