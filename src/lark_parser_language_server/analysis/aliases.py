"""Semantic tree node and alias API extraction for Lark grammars."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from lark import Token

from lark_parser_language_server.playground.runner import _compute_closure_docs
from lark_parser_language_server.symbol_table.symbol import Range as SymbolRange
from lark_parser_language_server.syntax_tree.nodes import (
    Expansion,
    Expr,
    Extend,
    Ignore,
    Maybe,
    Override,
    Rule,
    TemplateUsage,
)
from lark_parser_language_server.syntax_tree.nodes import Range as AstRange
from lark_parser_language_server.visualization.common import serialize_symbol_range

if TYPE_CHECKING:
    from lark_parser_language_server.document import LarkDocument
    from lark_parser_language_server.workspace import WorkspaceIndex

_TILDE_RANGE_RE = re.compile(r"~\s*(\d+)(?:\s*\.\.\s*(\d+))?")


@dataclass
class _Cardinality:
    """Possible child count bounds (``max_count=None`` means unbounded)."""

    min_count: int = 0
    max_count: int | None = 0

    def add(self, other: _Cardinality) -> _Cardinality:
        hi = (
            None
            if self.max_count is None or other.max_count is None
            else self.max_count + other.max_count
        )
        return _Cardinality(self.min_count + other.min_count, hi)

    def union(self, other: _Cardinality) -> _Cardinality:
        hi = (
            None
            if self.max_count is None or other.max_count is None
            else max(self.max_count, other.max_count)
        )
        return _Cardinality(min(self.min_count, other.min_count), hi)

    def multiply(self, min_rep: int, max_rep: int | None) -> _Cardinality:
        lo = self.min_count * min_rep
        if max_rep is None:
            hi = 0 if self.max_count == 0 else None
        elif self.max_count is None:
            hi = 0 if max_rep == 0 else None
        else:
            hi = self.max_count * max_rep
        return _Cardinality(lo, hi)

    @property
    def is_variadic(self) -> bool:
        return self.max_count is None

    def to_set_excluding_one(self) -> _Cardinality:
        """Restrict a conditional-inline ``[min, max]`` range by excluding ``1``."""
        lo = self.min_count
        hi = self.max_count
        if lo == 1:
            lo = 2 if hi is None or hi >= 2 else 0
        if hi == 1:
            hi = 0
        return _Cardinality(lo, hi)


@dataclass
class _RuleEntry:
    rule_name: str
    modifiers: list[str]
    source_uri: str
    is_imported: bool
    directive: str | None
    rule: Rule
    expansions: list[Expansion] = field(default_factory=list)


@dataclass
class _ChildSummary:
    name: str
    symbol_kind: str
    optional: bool
    repeated: bool

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "symbolKind": self.symbol_kind,
            "optional": self.optional,
            "repeated": self.repeated,
        }


def _collect_ignored_terminals(closure_docs: list[LarkDocument]) -> set[str]:
    ignored: set[str] = set()
    for doc in reversed(closure_docs):
        ast = doc._effective_ast()
        if ast is None:
            continue
        for stmt in ast.statements:
            if not isinstance(stmt, Ignore):
                continue
            for exp in stmt.expansions:
                for expr in exp.expressions:
                    atom = expr.atom
                    if isinstance(atom, Token) and atom.type == "TERMINAL":
                        ignored.add(str(atom))
    return ignored


def _collect_rule_definitions(
    closure_docs: list[LarkDocument],
    root_uri: str,
) -> tuple[dict[str, list[_RuleEntry]], dict[str, _RuleEntry]]:
    """Collect non-template rules across closure applying ``%override``/``%extend``."""
    entries_by_rule: dict[str, list[_RuleEntry]] = {}
    rule_meta: dict[str, _RuleEntry] = {}

    for doc in reversed(closure_docs):
        ast = doc._effective_ast()
        if ast is None:
            continue
        is_imported = doc.uri != root_uri
        for stmt in ast.statements:
            directive: str | None = None
            target = None
            if isinstance(stmt, Rule):
                target = stmt
            elif isinstance(stmt, Override) and isinstance(stmt.definition, Rule):
                target = stmt.definition
                directive = "override"
            elif isinstance(stmt, Extend) and isinstance(stmt.definition, Rule):
                target = stmt.definition
                directive = "extend"
            if target is None or target.parameters:
                continue
            name = str(target.name)
            entry = _RuleEntry(
                rule_name=name,
                modifiers=list(target.modifiers),
                source_uri=doc.uri,
                is_imported=is_imported,
                directive=directive,
                rule=target,
                expansions=list(target.expansions),
            )
            if directive == "override":
                entries_by_rule[name] = [entry]
                rule_meta[name] = entry
            elif directive == "extend":
                entries_by_rule.setdefault(name, []).append(entry)
                rule_meta.setdefault(name, entry)
            else:
                entries_by_rule.setdefault(name, []).append(entry)
                rule_meta.setdefault(name, entry)

    return entries_by_rule, rule_meta


def _parse_operator_bounds(operators: list[Token] | None) -> tuple[int, int | None]:
    if not operators:
        return 1, 1
    if len(operators) >= 2 and str(operators[0]).strip() == "~":
        nums = [int(str(op)) for op in operators[1:] if str(op).isdigit()]
        if len(nums) == 1:
            return nums[0], nums[0]
        if len(nums) >= 2:
            return nums[0], nums[1]
    min_rep = 1
    max_rep: int | None = 1
    for op in operators:
        text = str(op).strip()
        if text == "?":
            min_rep = 0
        elif text == "*":
            min_rep = 0
            max_rep = None
        elif text == "+":
            max_rep = None
        else:
            match = _TILDE_RANGE_RE.fullmatch(text)
            if match:
                lo = int(match.group(1))
                hi = int(match.group(2)) if match.group(2) is not None else lo
                min_rep = min(min_rep, lo) if min_rep != 1 else lo
                max_rep = (
                    None
                    if max_rep is None
                    else (hi if max_rep == 1 else max(max_rep, hi))
                )
    return min_rep, max_rep


def _is_kept_terminal(
    term_name: str,
    ignored_terms: set[str],
    keep_tokens: bool,
) -> bool:
    if term_name in ignored_terms:
        return False
    if keep_tokens:
        return True
    return not term_name.startswith("_")


def _atom_text(atom: Any) -> str:
    if isinstance(atom, Token):
        return str(atom)
    if isinstance(atom, AstRange):
        return f"{atom.start}..{atom.end}"
    if isinstance(atom, TemplateUsage):
        args = ", ".join(_atom_text(a) for a in atom.arguments)
        return f"{atom.rule}{{{args}}}"
    if isinstance(atom, Maybe):
        inner = " | ".join(_format_expansion(e) for e in atom.expansions)
        return f"[{inner}]"
    if isinstance(atom, list):
        inner = " | ".join(_format_expansion(e) for e in atom)
        return f"({inner})"
    return str(atom)


def _format_expansion(exp: Expansion) -> str:
    parts: list[str] = []
    for expr in exp.expressions:
        text = _atom_text(expr.atom)
        if expr.operators:
            text += "".join(str(op) for op in expr.operators)
        parts.append(text)
    result = " ".join(parts)
    if exp.alias is not None:
        result = f"{result} -> {exp.alias}"
    return result


def _analyze_expansions_for_group(
    expansions: list[Expansion],
    ignored_terms: set[str],
    keep_tokens: bool,
) -> tuple[_Cardinality, list[_ChildSummary]]:
    card: _Cardinality | None = None
    children: list[_ChildSummary] = []
    for exp in expansions:
        exp_card, exp_children = _analyze_expansion(exp, ignored_terms, keep_tokens)
        card = exp_card if card is None else card.union(exp_card)
        for ch in exp_children:
            if ch not in children:
                children.append(ch)
    return (card or _Cardinality(0, 0)), children


def _analyze_expr_atom(
    atom: Any,
    ignored_terms: set[str],
    keep_tokens: bool,
) -> tuple[_Cardinality, list[_ChildSummary]]:
    if isinstance(atom, Maybe):
        inner_card, inner_children = _analyze_expansions_for_group(
            atom.expansions, ignored_terms, keep_tokens
        )
        marked = [
            _ChildSummary(c.name, c.symbol_kind, True, c.repeated)
            for c in inner_children
        ]
        return inner_card.union(_Cardinality(0, 0)), marked

    if isinstance(atom, list):
        return _analyze_expansions_for_group(atom, ignored_terms, keep_tokens)

    if isinstance(atom, TemplateUsage):
        return _Cardinality(1, 1), [_ChildSummary(str(atom.rule), "rule", False, False)]

    if isinstance(atom, AstRange):
        if keep_tokens:
            return _Cardinality(1, 1), [
                _ChildSummary(f"{atom.start}..{atom.end}", "literal", False, False)
            ]
        return _Cardinality(0, 0), []

    if isinstance(atom, Token):
        return _analyze_token_atom(atom, ignored_terms, keep_tokens)

    if keep_tokens:
        return _Cardinality(1, 1), [_ChildSummary(str(atom), "literal", False, False)]
    return _Cardinality(0, 0), []


def _analyze_token_atom(
    atom: Token,
    ignored_terms: set[str],
    keep_tokens: bool,
) -> tuple[_Cardinality, list[_ChildSummary]]:
    name = str(atom)
    if atom.type == "RULE":
        return _Cardinality(1, 1), [_ChildSummary(name, "rule", False, False)]
    if atom.type == "TERMINAL":
        if _is_kept_terminal(name, ignored_terms, keep_tokens):
            return _Cardinality(1, 1), [_ChildSummary(name, "terminal", False, False)]
        return _Cardinality(0, 0), []
    if keep_tokens:
        return _Cardinality(1, 1), [_ChildSummary(name, "literal", False, False)]
    return _Cardinality(0, 0), []


def _analyze_expansion(
    exp: Expansion,
    ignored_terms: set[str],
    keep_tokens: bool,
) -> tuple[_Cardinality, list[_ChildSummary]]:
    total = _Cardinality(0, 0)
    children: list[_ChildSummary] = []
    for expr in exp.expressions:
        if not isinstance(expr, Expr):
            continue
        atom_card, atom_children = _analyze_expr_atom(
            expr.atom, ignored_terms, keep_tokens
        )
        min_rep, max_rep = _parse_operator_bounds(expr.operators)
        total = total.add(atom_card.multiply(min_rep, max_rep))
        is_opt = min_rep == 0
        is_rep = max_rep is None or max_rep > 1
        for ch in atom_children:
            children.append(
                _ChildSummary(
                    name=ch.name,
                    symbol_kind=ch.symbol_kind,
                    optional=ch.optional or is_opt,
                    repeated=ch.repeated or is_rep,
                )
            )
    return total, children


def _classify_producer_inlining(
    *,
    has_alias: bool,
    rule_name: str,
    modifiers: list[str],
    raw_card: _Cardinality,
) -> str:
    if has_alias:
        return "never"
    if rule_name.startswith("_") or "_" in modifiers:
        return "always"
    if "?" not in modifiers:
        return "never"
    can_be_one = raw_card.min_count <= 1 and (
        raw_card.max_count is None or raw_card.max_count >= 1
    )
    if not can_be_one:
        return "never"
    if raw_card.min_count == 1 and raw_card.max_count == 1:
        return "always"
    return "conditional"


def _compute_node_arity(
    producer_records: list[tuple[dict[str, Any], _Cardinality]],
    is_emitted: bool,
) -> _Cardinality:
    """Compute node arity over the real emitted image of ``Tree(name, children)``."""
    combined: _Cardinality | None = None
    for prod, raw_card in producer_records:
        inlining = prod["inlining"]
        if is_emitted:
            if inlining == "always":
                continue
            eff = (
                raw_card.to_set_excluding_one()
                if inlining == "conditional"
                else raw_card
            )
        else:
            eff = raw_card
        combined = eff if combined is None else combined.union(eff)
    return combined or _Cardinality(0, 0)


def _format_signature_hint(
    children: list[dict[str, Any]],
    arity: _Cardinality,
) -> str:
    if not children:
        return "(*items)" if arity.is_variadic else "()"
    names = [str(ch["name"]) for ch in children]
    if arity.is_variadic:
        return f"(*items: {', '.join(names[:3])})"
    return f"({', '.join(names)})"


def _build_node_dict(
    name: str,
    is_alias: bool,
    producer_records: list[tuple[dict[str, Any], _Cardinality]],
) -> dict[str, Any]:
    inlining_values = {prod["inlining"] for prod, _ in producer_records}
    if is_alias:
        node_inlining = "never"
        is_emitted = True
        kind = "alias"
    elif inlining_values == {"always"}:
        node_inlining = "always"
        is_emitted = False
        kind = "inlined_rule"
    elif inlining_values == {"never"}:
        node_inlining = "never"
        is_emitted = True
        kind = "rule"
    else:
        node_inlining = "conditional"
        is_emitted = True
        kind = "rule"

    arity = _compute_node_arity(producer_records, is_emitted)
    producers = [prod for prod, _ in producer_records]
    first_children = producers[0]["children"] if producers else []
    return {
        "name": name,
        "kind": kind,
        "isEmitted": is_emitted,
        "inlining": node_inlining,
        "hasMultipleProducers": len(producers) > 1,
        "arity": {
            "min": arity.min_count,
            "max": arity.max_count,
            "isVariadic": arity.is_variadic,
        },
        "signatureHint": _format_signature_hint(first_children, arity),
        "producers": producers,
    }


def _make_producer_record(
    entry: _RuleEntry,
    exp: Expansion,
    ignored_terms: set[str],
    keep_all_tokens: bool,
) -> tuple[str, bool, dict[str, Any], _Cardinality]:
    keep_tokens = keep_all_tokens or ("!" in entry.modifiers)
    raw_card, children = _analyze_expansion(exp, ignored_terms, keep_tokens)
    alias_name = str(exp.alias) if exp.alias is not None else None
    inlining = _classify_producer_inlining(
        has_alias=alias_name is not None,
        rule_name=entry.rule_name,
        modifiers=entry.modifiers,
        raw_card=raw_card,
    )
    range_token = exp.alias if exp.alias is not None else entry.rule.name
    sel_range = serialize_symbol_range(SymbolRange.from_token(range_token))
    full_range = (
        serialize_symbol_range(SymbolRange.from_meta(exp.meta))
        if not exp.meta.empty
        else sel_range
    )
    producer = {
        "ruleName": entry.rule_name,
        "alias": alias_name,
        "sourceUri": entry.source_uri,
        "isImported": entry.is_imported,
        "directive": entry.directive,
        "modifiers": list(entry.modifiers),
        "inlining": inlining,
        "range": full_range,
        "selectionRange": sel_range,
        "expansionText": _format_expansion(exp),
        "children": [ch.to_dict() for ch in children],
    }
    node_name = alias_name if alias_name is not None else entry.rule_name
    return node_name, alias_name is not None, producer, raw_card


def compute_document_aliases(
    workspace_index: WorkspaceIndex,
    doc: LarkDocument,
    *,
    include_imported: bool = True,
    keep_all_tokens: bool = False,
) -> dict[str, Any]:
    """Compute the runtime tree-node and alias API produced by a grammar."""
    closure_docs = (
        _compute_closure_docs(workspace_index, doc) if include_imported else [doc]
    )
    ignored_terms = _collect_ignored_terminals(closure_docs)
    entries_by_rule, _ = _collect_rule_definitions(closure_docs, doc.uri)

    grouped: dict[str, tuple[bool, list[tuple[dict[str, Any], _Cardinality]]]] = {}
    for entries in entries_by_rule.values():
        for entry in entries:
            for exp in entry.expansions:
                node_name, is_alias, producer, raw_card = _make_producer_record(
                    entry, exp, ignored_terms, keep_all_tokens
                )
                if node_name not in grouped:
                    grouped[node_name] = (is_alias, [])
                grouped[node_name][1].append((producer, raw_card))

    nodes = [
        _build_node_dict(name, is_alias, records)
        for name, (is_alias, records) in sorted(grouped.items())
    ]
    return {"uri": doc.uri, "nodes": nodes}
