"""Dependency graph (Tarjan SCC) and LALR(1) automaton graph builders."""

from __future__ import annotations

from collections import deque
from typing import TYPE_CHECKING, Any

from lark import Lark, Token
from lark.common import ParserConf
from lark.exceptions import LarkError
from lark.parsers.lalr_analysis import LALR_Analyzer

from lark_parser_language_server.analysis.directives import parse_lint_directives
from lark_parser_language_server.analysis.lalr_analyzer import (
    _build_earley_kwargs,
    _normalize_source_for_validation,
    _select_start_rules,
    _unmangle_rule_name,
)
from lark_parser_language_server.symbol_table.flags import Directives, Kind
from lark_parser_language_server.symbol_table.symbol import Range as SymbolRange
from lark_parser_language_server.syntax_tree.nodes import (
    Expansion,
    Expr,
    Extend,
    Ignore,
    Import,
    Maybe,
    Override,
    Rule,
    TemplateUsage,
    Term,
)

if TYPE_CHECKING:
    from lark_parser_language_server.document import LarkDocument
    from lark_parser_language_server.workspace import WorkspaceIndex

_MIN_MAX_STATES = 10
_MAX_MAX_STATES = 2000


def _serialize_range(rng: SymbolRange) -> dict[str, dict[str, int]]:
    return {
        "start": {"line": rng.start.line, "character": rng.start.column},
        "end": {"line": rng.end.line, "character": rng.end.column},
    }


def _collect_edges_from_expr(
    expr: Expr,
    source_id: str,
    params: set[str],
    edges: set[tuple[str, str, str]],
    edge_kind: str = "reference",
) -> None:
    atom = expr.atom
    if isinstance(atom, Token):
        if atom.type in {"RULE", "TERMINAL"} and str(atom) not in params:
            edges.add((source_id, str(atom), edge_kind))
    elif isinstance(atom, Maybe):
        _collect_edges_from_expansions(
            atom.expansions, source_id, params, edges, edge_kind
        )
    elif isinstance(atom, TemplateUsage):
        tpl_name = str(atom.rule)
        if tpl_name not in params:
            edges.add((source_id, tpl_name, edge_kind))
        for arg in atom.arguments:
            if (
                isinstance(arg, Token)
                and arg.type in {"RULE", "TERMINAL"}
                and str(arg) not in params
            ):
                edges.add((source_id, str(arg), "template_arg"))
    elif isinstance(atom, list):
        _collect_edges_from_expansions(atom, source_id, params, edges, edge_kind)


def _collect_edges_from_expansions(
    expansions: list[Expansion],
    source_id: str,
    params: set[str],
    edges: set[tuple[str, str, str]],
    edge_kind: str = "reference",
) -> None:
    for exp in expansions:
        for expr in exp.expressions:
            _collect_edges_from_expr(expr, source_id, params, edges, edge_kind)


class _TarjanState:
    def __init__(self, adjacency: dict[str, list[str]]) -> None:
        self.adjacency = adjacency
        self.index_counter = 0
        self.indices: dict[str, int] = {}
        self.lowlink: dict[str, int] = {}
        self.stack: list[str] = []
        self.on_stack: set[str] = set()
        self.sccs: list[list[str]] = []

    def visit(self, v: str) -> None:
        self.indices[v] = self.index_counter
        self.lowlink[v] = self.index_counter
        self.index_counter += 1
        self.stack.append(v)
        self.on_stack.add(v)

        for w in self.adjacency.get(v, ()):
            if w not in self.indices:
                self.visit(w)
                self.lowlink[v] = min(self.lowlink[v], self.lowlink[w])
            elif w in self.on_stack:
                self.lowlink[v] = min(self.lowlink[v], self.indices[w])

        if self.lowlink[v] == self.indices[v]:
            self._pop_component(v)

    def _pop_component(self, root: str) -> None:
        component: list[str] = []
        while True:
            w = self.stack.pop()
            self.on_stack.remove(w)
            component.append(w)
            if w == root:
                break
        if len(component) > 1 or root in self.adjacency.get(root, ()):
            self.sccs.append(sorted(component))


def _tarjan_sccs(
    node_ids: list[str],
    adjacency: dict[str, list[str]],
) -> tuple[list[list[str]], dict[str, int]]:
    """Compute strongly connected components forming cycles using Tarjan's algorithm."""
    state = _TarjanState(adjacency)
    for nid in sorted(node_ids):
        if nid not in state.indices:
            state.visit(nid)

    state.sccs.sort()
    scc_map = {nid: scc_id for scc_id, comp in enumerate(state.sccs) for nid in comp}
    return state.sccs, scc_map


def _is_stdlib_doc(doc: LarkDocument) -> bool:
    if doc._source_path is None:
        return False
    from lark_parser_language_server.workspace import STDLIB_GRAMMARS_DIR

    try:
        doc._source_path.resolve().relative_to(STDLIB_GRAMMARS_DIR)
        return True
    except ValueError:
        return False


def _make_symbol_node(
    workspace_index: WorkspaceIndex,
    doc: LarkDocument,
    name: str,
    definitions: list[Any],
    *,
    include_terminals: bool,
    include_imported: bool,
) -> dict[str, Any] | None:
    primary = definitions[0]
    is_imported = bool(primary.directives & Directives.IMPORTED)
    is_terminal = primary.kind == Kind.TERMINAL
    if is_terminal and not include_terminals:
        return None
    if is_imported and not include_imported:
        return None

    target_uri = doc.uri
    target_range = _serialize_range(primary.range)
    sel_range = _serialize_range(primary.selection_range)
    module_path: str | None = None
    is_stdlib = False

    if is_imported:
        if isinstance(primary.ast_node, Import):
            module_path = primary.ast_node.path
        origin = workspace_index.resolve_symbol_origin(doc, name, prefer_imported=True)
        if origin is not None:
            origin_doc, origin_def = origin
            target_uri = origin_doc.uri
            target_range = _serialize_range(origin_def.range)
            sel_range = _serialize_range(origin_def.selection_range)
            is_stdlib = _is_stdlib_doc(origin_doc)
        kind = "imported_terminal" if is_terminal else "imported_rule"
    else:
        kind = "terminal" if is_terminal else "rule"

    return {
        "id": name,
        "label": name,
        "kind": kind,
        "uri": target_uri,
        "range": target_range,
        "selectionRange": sel_range,
        "modulePath": module_path,
        "isStdlib": is_stdlib,
        "isStart": False,
        "isReachable": True,
        "inCycle": False,
        "sccId": None,
    }


def _collect_ast_edges(
    doc: LarkDocument,
    edges: set[tuple[str, str, str]],
) -> set[str]:
    """Collect directed edges from AST statements and return ignored symbol targets."""
    ast = doc._effective_ast()
    ignored_targets: set[str] = set()
    if ast is None:
        return ignored_targets

    for stmt in ast.statements:
        if isinstance(stmt, Ignore):
            ignore_edges: set[tuple[str, str, str]] = set()
            _collect_edges_from_expansions(
                stmt.expansions, "%ignore", set(), ignore_edges, edge_kind="ignore"
            )
            edges.update(ignore_edges)
            ignored_targets.update(tgt for _, tgt, _ in ignore_edges)
        elif isinstance(stmt, (Rule, Term)):
            params = {str(p) for p in stmt.parameters}
            _collect_edges_from_expansions(
                stmt.expansions, str(stmt.name), params, edges
            )
        elif isinstance(stmt, Override):
            params = {str(p) for p in stmt.definition.parameters}
            name = str(stmt.definition.name)
            _collect_edges_from_expansions(
                stmt.definition.expansions, name, params, edges, edge_kind="override"
            )
        elif isinstance(stmt, Extend):
            params = {str(p) for p in stmt.definition.parameters}
            name = str(stmt.definition.name)
            _collect_edges_from_expansions(
                stmt.definition.expansions, name, params, edges, edge_kind="extend"
            )
    return ignored_targets


def _mark_reachability(
    nodes_by_id: dict[str, dict[str, Any]],
    adjacency: dict[str, list[str]],
    start_roots: list[str],
    ignored_targets: set[str],
) -> None:
    if not start_roots:
        return
    seeds = set(start_roots) | ignored_targets
    reachable: set[str] = set(seeds)
    queue: deque[str] = deque(seeds)
    while queue:
        curr = queue.popleft()
        for nxt in adjacency.get(curr, ()):
            if nxt not in reachable:
                reachable.add(nxt)
                queue.append(nxt)
    for nid, node in nodes_by_id.items():
        node["isStart"] = nid in start_roots
        node["isReachable"] = nid in reachable


def build_dependency_graph(
    workspace_index: WorkspaceIndex,
    doc: LarkDocument,
    *,
    include_terminals: bool = True,
    include_imported: bool = True,
) -> dict[str, Any]:
    """Build a directed symbol dependency graph with Tarjan SCC cycle detection."""
    sym_table = doc._effective_symbol_table()
    nodes_by_id: dict[str, dict[str, Any]] = {}
    for name, defs in sym_table.definitions.items():
        if not defs:
            continue
        node = _make_symbol_node(
            workspace_index,
            doc,
            name,
            defs,
            include_terminals=include_terminals,
            include_imported=include_imported,
        )
        if node is not None:
            nodes_by_id[name] = node

    raw_edges: set[tuple[str, str, str]] = set()
    ignored_targets = _collect_ast_edges(doc, raw_edges)

    filtered_edges: list[dict[str, str]] = []
    adjacency: dict[str, list[str]] = {}
    for src, tgt, kind in sorted(raw_edges):
        if src == "%ignore":
            if tgt in nodes_by_id:
                filtered_edges.append({"source": src, "target": tgt, "kind": kind})
            continue
        if src not in nodes_by_id:
            continue
        if tgt not in nodes_by_id:
            if not include_terminals and tgt.isupper():
                continue
            nodes_by_id[tgt] = {
                "id": tgt,
                "label": tgt,
                "kind": "unresolved",
                "uri": None,
                "range": None,
                "selectionRange": None,
                "modulePath": None,
                "isStdlib": False,
                "isStart": False,
                "isReachable": True,
                "inCycle": False,
                "sccId": None,
            }
        filtered_edges.append({"source": src, "target": tgt, "kind": kind})
        adjacency.setdefault(src, []).append(tgt)

    directives = parse_lint_directives(doc.lines)
    configured_starts = workspace_index.analysis_start_rules
    start_rules, _ = _select_start_rules(doc, directives, configured_starts)
    effective_starts = [s for s in start_rules if s in nodes_by_id]
    _mark_reachability(nodes_by_id, adjacency, effective_starts, ignored_targets)

    cycles, scc_map = _tarjan_sccs(list(nodes_by_id.keys()), adjacency)
    for nid, scc_id in scc_map.items():
        nodes_by_id[nid]["inCycle"] = True
        nodes_by_id[nid]["sccId"] = scc_id

    return {
        "uri": doc.uri,
        "nodes": [nodes_by_id[k] for k in sorted(nodes_by_id.keys())],
        "edges": filtered_edges,
        "cycles": cycles,
    }


def _format_lr_item(item: Any) -> str:
    lhs = _unmangle_rule_name(item.rule.origin.name)
    expansion = [_unmangle_rule_name(str(sym.name)) for sym in item.rule.expansion]
    expansion.insert(item.index, "•")
    return f"{lhs} -> {' '.join(expansion)}"


def _empty_lalr_response(doc_uri: str, error: str) -> dict[str, Any]:
    return {
        "uri": doc_uri,
        "ok": False,
        "error": error,
        "totalStates": 0,
        "truncated": False,
        "states": [],
        "transitions": [],
        "conflicts": [],
    }


def _assign_deterministic_state_ids(
    analyzer: LALR_Analyzer,
    start_rules: list[str],
) -> tuple[dict[Any, int], list[Any], set[int]]:
    state_ids: dict[Any, int] = {}
    ordered: list[Any] = []
    start_ids: set[int] = set()
    queue: deque[Any] = deque()

    for s_rule in start_rules:
        itemset = analyzer.lr0_start_states.get(s_rule)
        if itemset is not None and itemset not in state_ids:
            sid = len(ordered)
            state_ids[itemset] = sid
            ordered.append(itemset)
            start_ids.add(sid)
            queue.append(itemset)

    while queue:
        curr = queue.popleft()
        for sym in sorted(curr.transitions.keys(), key=lambda s: str(s.name)):
            nxt = curr.transitions[sym]
            if nxt not in state_ids:
                state_ids[nxt] = len(ordered)
                ordered.append(nxt)
                queue.append(nxt)

    for itemset in analyzer.lr0_itemsets:
        if itemset not in state_ids:
            state_ids[itemset] = len(ordered)
            ordered.append(itemset)

    return state_ids, ordered, start_ids


def _inspect_itemset_conflicts(
    state_id: int,
    itemset: Any,
) -> tuple[list[dict[str, Any]], list[dict[str, str]]]:
    conflicts: list[dict[str, Any]] = []
    reductions: list[dict[str, str]] = []

    for la in sorted(itemset.lookaheads.keys(), key=lambda s: str(s.name)):
        la_name = str(la.name)
        rules = sorted(
            itemset.lookaheads[la],
            key=lambda r: (-(r.options.priority or 0), r.origin.name),
        )
        for rule in rules:
            reductions.append(
                {"lookahead": la_name, "rule": _unmangle_rule_name(rule.origin.name)}
            )
        if len(rules) >= 2:
            best_prio = rules[0].options.priority or 0
            tied = [r for r in rules if (r.options.priority or 0) == best_prio]
            if len(tied) >= 2:
                conflicts.append(
                    {
                        "stateId": state_id,
                        "kind": "reduce_reduce",
                        "lookahead": la_name,
                        "rules": sorted(
                            {_unmangle_rule_name(r.origin.name) for r in tied}
                        ),
                    }
                )
                continue
        if la in itemset.transitions:
            winner = rules[0]
            shift_rules = sorted(
                {
                    _unmangle_rule_name(it.rule.origin.name)
                    for it in itemset.closure
                    if not it.is_satisfied and it.next == la
                }
            )
            conflicts.append(
                {
                    "stateId": state_id,
                    "kind": "shift_reduce",
                    "lookahead": la_name,
                    "reduceRule": _unmangle_rule_name(winner.origin.name),
                    "shiftRules": shift_rules,
                }
            )
    return conflicts, reductions


def _truncate_states_bfs(
    selected: set[int],
    states_by_id: dict[int, dict[str, Any]],
    transitions: list[dict[str, Any]],
    start_ids: set[int],
    max_states: int,
) -> set[int]:
    seeds = sorted(start_ids & selected) + sorted(
        sid for sid in selected if states_by_id[sid]["hasConflict"]
    )
    adj: dict[int, list[int]] = {}
    for tr in transitions:
        if tr["from"] in selected and tr["to"] in selected:
            adj.setdefault(tr["from"], []).append(tr["to"])

    priority: list[int] = []
    seen: set[int] = set()
    queue: deque[int] = deque()
    for sid in seeds:
        if sid not in seen:
            seen.add(sid)
            priority.append(sid)
            queue.append(sid)
    while queue and len(priority) < max_states:
        curr = queue.popleft()
        for nxt in adj.get(curr, ()):
            if nxt not in seen and len(priority) < max_states:
                seen.add(nxt)
                priority.append(nxt)
                queue.append(nxt)
    for sid in sorted(selected):
        if len(priority) >= max_states:
            break
        if sid not in seen:
            priority.append(sid)
    return set(priority[:max_states])


def _select_state_subset(
    states_by_id: dict[int, dict[str, Any]],
    transitions: list[dict[str, Any]],
    start_ids: set[int],
    rule_filter: str | None,
    max_states: int,
) -> tuple[set[int], bool]:
    selected = set(states_by_id.keys())
    if rule_filter:
        matching = {
            sid
            for sid, st in states_by_id.items()
            if any(rule_filter in item for item in st["closureItems"])
        }
        neighbors = set(matching)
        for tr in transitions:
            if tr["from"] in matching or tr["to"] in matching:
                neighbors.add(tr["from"])
                neighbors.add(tr["to"])
        selected = neighbors

    if len(selected) <= max_states:
        return selected, False
    return (
        _truncate_states_bfs(
            selected, states_by_id, transitions, start_ids, max_states
        ),
        True,
    )


def build_lalr_state_graph(
    workspace_index: WorkspaceIndex,
    doc: LarkDocument,
    *,
    rule_filter: str | None = None,
    max_states: int = 250,
) -> dict[str, Any]:
    """Build a deterministic LALR(1) automaton state graph with conflicts."""
    clamped_max = max(_MIN_MAX_STATES, min(_MAX_MAX_STATES, int(max_states)))
    directives = parse_lint_directives(doc.lines)
    start_rules, _ = _select_start_rules(
        doc, directives, workspace_index.analysis_start_rules
    )
    if not start_rules:
        return _empty_lalr_response(doc.uri, "No start rules found in document.")

    kwargs = _build_earley_kwargs(doc, workspace_index)
    normalized_source = _normalize_source_for_validation(doc)
    try:
        lark_inst = Lark(
            normalized_source, parser="earley", start=start_rules, **kwargs
        )
        parser_conf = ParserConf(lark_inst.rules, {}, start_rules)
        analyzer = LALR_Analyzer(parser_conf, debug=True, strict=False)
        analyzer.compute_lr0_states()
        analyzer.compute_reads_relations()
        analyzer.compute_includes_lookback()
        analyzer.compute_lookaheads()
    except (LarkError, RecursionError, KeyError, ValueError, OSError) as exc:
        return _empty_lalr_response(doc.uri, str(exc))

    state_ids, ordered, start_ids = _assign_deterministic_state_ids(
        analyzer, start_rules
    )
    states_by_id: dict[int, dict[str, Any]] = {}
    all_transitions: list[dict[str, Any]] = []
    all_conflicts: list[dict[str, Any]] = []

    for sid, itemset in enumerate(ordered):
        conflicts, reductions = _inspect_itemset_conflicts(sid, itemset)
        all_conflicts.extend(conflicts)
        states_by_id[sid] = {
            "id": sid,
            "isStart": sid in start_ids,
            "hasConflict": bool(conflicts),
            "kernelItems": sorted(_format_lr_item(it) for it in itemset.kernel),
            "closureItems": sorted(_format_lr_item(it) for it in itemset.closure),
            "reductions": reductions,
        }
        for sym in sorted(itemset.transitions.keys(), key=lambda s: str(s.name)):
            target_id = state_ids[itemset.transitions[sym]]
            all_transitions.append(
                {
                    "from": sid,
                    "to": target_id,
                    "source": sid,
                    "target": target_id,
                    "symbol": _unmangle_rule_name(str(sym.name)),
                    "isTerminal": bool(sym.is_term),
                }
            )

    selected_ids, truncated = _select_state_subset(
        states_by_id, all_transitions, start_ids, rule_filter, clamped_max
    )
    return {
        "uri": doc.uri,
        "ok": True,
        "error": None,
        "totalStates": len(ordered),
        "truncated": truncated,
        "states": [states_by_id[sid] for sid in sorted(selected_ids)],
        "transitions": [
            tr
            for tr in all_transitions
            if tr["from"] in selected_ids and tr["to"] in selected_ids
        ],
        "conflicts": [c for c in all_conflicts if c["stateId"] in selected_ids],
    }
