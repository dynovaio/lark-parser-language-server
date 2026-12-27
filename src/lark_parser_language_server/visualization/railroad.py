"""Normalized EBNF railroad diagram model serializer for Lark grammars."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from lark import Token

from lark_parser_language_server.symbol_table.flags import Directives
from lark_parser_language_server.symbol_table.symbol import Range as SymbolRange
from lark_parser_language_server.syntax_tree.nodes import (
    Expansion,
    Expr,
    Extend,
    Maybe,
    Override,
    Rule,
    TemplateUsage,
    Term,
)
from lark_parser_language_server.syntax_tree.nodes import Range as CharRangeNode

if TYPE_CHECKING:
    from lark_parser_language_server.document import LarkDocument
    from lark_parser_language_server.workspace import WorkspaceIndex

_MAX_TEMPLATE_DEPTH = 4
_REGEX_SPLIT_RE = re.compile(r"^/(.*)/([imslux]*)$", re.DOTALL)


def _serialize_symbol_range(rng: SymbolRange) -> dict[str, dict[str, int]]:
    return {
        "start": {"line": rng.start.line, "character": rng.start.column},
        "end": {"line": rng.end.line, "character": rng.end.column},
    }


def _parse_string_literal(raw: str) -> dict[str, Any]:
    case_insensitive = raw.endswith("i") and len(raw) >= 3 and raw[-2] == '"'
    body = raw[:-1] if case_insensitive else raw
    if len(body) >= 2 and body[0] == '"' and body[-1] == '"':
        body = body[1:-1]
    body = body.replace('\\"', '"').replace("\\\\", "\\")
    return {"type": "literal", "value": body, "caseInsensitive": case_insensitive}


def _parse_regex_literal(raw: str) -> dict[str, Any]:
    match = _REGEX_SPLIT_RE.match(raw)
    if match:
        return {"type": "regex", "pattern": match.group(1), "flags": match.group(2)}
    return {"type": "regex", "pattern": raw.strip("/"), "flags": ""}


def _parse_repeat_bounds(ops: list[str]) -> tuple[int, int | None] | None:
    if "~" not in ops:
        return None
    idx = ops.index("~")
    rest = ops[idx + 1 :]
    if not rest:
        return None
    try:
        min_val = int(rest[0])
    except ValueError:
        return None
    if len(rest) >= 2 and rest[1] != "..":
        try:
            max_val = int(rest[1])
        except ValueError:
            return (min_val, min_val)
        return (min_val, max_val)
    if len(rest) >= 3 and rest[1] == "..":
        try:
            max_val = int(rest[2])
        except ValueError:
            return None
        return (min_val, max_val)
    return (min_val, min_val)


def _apply_quantifiers(node: dict[str, Any], ops: list[str]) -> dict[str, Any]:
    if not ops:
        return node
    bounds = _parse_repeat_bounds(ops)
    if bounds is not None:
        min_val, max_val = bounds
        if min_val == 0 and max_val == 1:
            return {"type": "optional", "item": node}
        return {"type": "repeat", "item": node, "min": min_val, "max": max_val}

    result = node
    for op in ops:
        if op == "?":
            result = {"type": "optional", "item": result}
        elif op == "*":
            result = {"type": "zero_or_more", "item": result, "separator": None}
        elif op == "+":
            result = {"type": "one_or_more", "item": result, "separator": None}
    return result


def _fold_separator_loop(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Fold idiomatic ``X (SEP X)*`` sequences into ``one_or_more`` with separator."""
    if len(items) < 2:
        return items
    folded: list[dict[str, Any]] = []
    idx = 0
    while idx < len(items):
        curr = items[idx]
        if idx + 1 < len(items):
            nxt = items[idx + 1]
            if (
                nxt.get("type") == "zero_or_more"
                and nxt.get("separator") is None
                and isinstance(nxt.get("item"), dict)
            ):
                inner = nxt["item"]
                if (
                    inner.get("type") == "sequence"
                    and isinstance(inner.get("items"), list)
                    and len(inner["items"]) == 2
                    and inner["items"][1] == curr
                ):
                    folded.append(
                        {
                            "type": "one_or_more",
                            "item": curr,
                            "separator": inner["items"][0],
                        }
                    )
                    idx += 2
                    continue
        folded.append(curr)
        idx += 1
    return folded


def _promote_optional_separator_loop(node: dict[str, Any]) -> dict[str, Any]:
    """Promote ``[X (SEP X)*]`` into ``zero_or_more`` with ``separator``."""
    if node.get("type") == "optional":
        inner = node.get("item")
        if (
            isinstance(inner, dict)
            and inner.get("type") == "one_or_more"
            and inner.get("separator") is not None
        ):
            return {
                "type": "zero_or_more",
                "item": inner["item"],
                "separator": inner["separator"],
            }
    return node


def _resolve_symbol_target(
    workspace_index: WorkspaceIndex,
    doc: LarkDocument,
    name: str,
) -> tuple[bool, str | None, dict[str, dict[str, int]] | None]:
    origin = workspace_index.resolve_symbol_origin(doc, name, prefer_imported=False)
    if origin is None:
        return False, None, None
    origin_doc, origin_def = origin
    is_stdlib = False
    if origin_doc._source_path is not None:
        from lark_parser_language_server.workspace import STDLIB_GRAMMARS_DIR

        try:
            origin_doc._source_path.resolve().relative_to(STDLIB_GRAMMARS_DIR)
            is_stdlib = True
        except ValueError:
            is_stdlib = False
    return (
        is_stdlib,
        origin_doc.uri,
        _serialize_symbol_range(origin_def.selection_range),
    )


@dataclass
class _ConsolidatedDef:
    name: str
    kind: str
    modifiers: list[str]
    parameters: list[str]
    priority: int
    directive: str | None
    source_uri: str
    doc: LarkDocument
    node: Rule | Term
    expansions: list[Expansion] = field(default_factory=list)


def _consolidate_statements(doc: LarkDocument) -> list[_ConsolidatedDef]:
    ast = doc._effective_ast()
    if ast is None:
        return []
    ordered: list[str] = []
    defs_map: dict[str, _ConsolidatedDef] = {}

    for stmt in ast.statements:
        directive: str | None = None
        target: Rule | Term | None = None
        if isinstance(stmt, (Rule, Term)):
            target = stmt
        elif isinstance(stmt, Override):
            target = stmt.definition
            directive = "override"
        elif isinstance(stmt, Extend):
            target = stmt.definition
            directive = "extend"
        if target is None:
            continue

        name = str(target.name)
        kind = "rule" if isinstance(target, Rule) else "terminal"
        if directive == "extend" and name in defs_map:
            defs_map[name].expansions.extend(target.expansions)
            defs_map[name].directive = "extend"
            continue

        entry = _ConsolidatedDef(
            name=name,
            kind=kind,
            modifiers=list(target.modifiers),
            parameters=[str(p) for p in target.parameters],
            priority=int(target.priority or 0),
            directive=directive,
            source_uri=doc.uri,
            doc=doc,
            node=target,
            expansions=list(target.expansions),
        )
        if name not in defs_map:
            ordered.append(name)
        defs_map[name] = entry

    return [defs_map[n] for n in ordered]


def _find_template_def(
    workspace_index: WorkspaceIndex,
    doc: LarkDocument,
    template_name: str,
) -> _ConsolidatedDef | None:
    for entry in _consolidate_statements(doc):
        if entry.name == template_name and entry.parameters:
            return entry
    origin = workspace_index.resolve_symbol_origin(
        doc, template_name, prefer_imported=True
    )
    if origin is None:
        return None
    origin_doc, _ = origin
    if origin_doc.uri == doc.uri:
        return None
    for entry in _consolidate_statements(origin_doc):
        if entry.name == template_name and entry.parameters:
            return entry
    return None


@dataclass
class _SerializeContext:
    workspace_index: WorkspaceIndex
    doc: LarkDocument
    expand_templates: bool
    referenced_symbols: list[str]
    seen_refs: set[str]
    param_bindings: dict[str, dict[str, Any]] = field(default_factory=dict)
    visited_templates: frozenset[str] = field(default_factory=frozenset)
    depth: int = 0

    def record_ref(self, name: str) -> None:
        if name not in self.param_bindings and name not in self.seen_refs:
            self.seen_refs.add(name)
            self.referenced_symbols.append(name)


def _serialize_token(tok: Token, ctx: _SerializeContext) -> dict[str, Any]:
    raw = str(tok)
    if tok.type == "STRING":
        return _parse_string_literal(raw)
    if tok.type == "REGEXP":
        return _parse_regex_literal(raw)
    if raw in ctx.param_bindings:
        return ctx.param_bindings[raw]
    ctx.record_ref(raw)
    is_stdlib, target_uri, target_range = _resolve_symbol_target(
        ctx.workspace_index, ctx.doc, raw
    )
    if tok.type == "TERMINAL":
        return {
            "type": "terminal",
            "name": raw,
            "isStdlib": is_stdlib,
            "targetUri": target_uri,
            "targetRange": target_range,
        }
    return {
        "type": "nonterminal",
        "name": raw,
        "targetUri": target_uri,
        "targetRange": target_range,
    }


def _serialize_template_arg(arg: Any, ctx: _SerializeContext) -> dict[str, Any]:
    if isinstance(arg, Token):
        return _serialize_token(arg, ctx)
    if isinstance(arg, CharRangeNode):
        return {"type": "char_range", "start": arg.start, "end": arg.end}
    if isinstance(arg, TemplateUsage):
        return _serialize_template_usage(arg, ctx)
    return _parse_string_literal(str(arg))


def _serialize_template_usage(
    usage: TemplateUsage, ctx: _SerializeContext
) -> dict[str, Any]:
    tpl_name = str(usage.rule)
    ctx.record_ref(tpl_name)
    args = [_serialize_template_arg(arg, ctx) for arg in usage.arguments]
    expanded: dict[str, Any] | None = None

    if (
        ctx.expand_templates
        and ctx.depth < _MAX_TEMPLATE_DEPTH
        and tpl_name not in ctx.visited_templates
    ):
        tpl_def = _find_template_def(ctx.workspace_index, ctx.doc, tpl_name)
        if tpl_def is not None and len(tpl_def.parameters) == len(args):
            bindings = dict(zip(tpl_def.parameters, args, strict=False))
            sub_ctx = _SerializeContext(
                workspace_index=ctx.workspace_index,
                doc=tpl_def.doc,
                expand_templates=True,
                referenced_symbols=ctx.referenced_symbols,
                seen_refs=ctx.seen_refs,
                param_bindings=bindings,
                visited_templates=ctx.visited_templates | {tpl_name},
                depth=ctx.depth + 1,
            )
            expanded = _serialize_expansions(tpl_def.expansions, sub_ctx)

    return {
        "type": "template_call",
        "template": tpl_name,
        "arguments": args,
        "expanded": expanded,
    }


def _serialize_expr(expr: Expr, ctx: _SerializeContext) -> dict[str, Any]:
    atom = expr.atom
    if isinstance(atom, Token):
        base = _serialize_token(atom, ctx)
    elif isinstance(atom, Maybe):
        base = {"type": "optional", "item": _serialize_expansions(atom.expansions, ctx)}
        base = _promote_optional_separator_loop(base)
    elif isinstance(atom, TemplateUsage):
        base = _serialize_template_usage(atom, ctx)
    elif isinstance(atom, CharRangeNode):
        base = {"type": "char_range", "start": atom.start, "end": atom.end}
    elif isinstance(atom, list):
        base = _serialize_expansions(atom, ctx)
    else:
        base = _parse_string_literal(str(atom))

    ops = [str(op) for op in (expr.operators or [])]
    return _promote_optional_separator_loop(_apply_quantifiers(base, ops))


def _serialize_expansion(exp: Expansion, ctx: _SerializeContext) -> dict[str, Any]:
    if not exp.expressions:
        node: dict[str, Any] = {"type": "empty"}
    else:
        items = [_serialize_expr(expr, ctx) for expr in exp.expressions]
        items = _fold_separator_loop(items)
        node = items[0] if len(items) == 1 else {"type": "sequence", "items": items}
    if exp.alias is not None:
        return {"type": "alias", "name": str(exp.alias), "item": node}
    return node


def _serialize_expansions(
    expansions: list[Expansion], ctx: _SerializeContext
) -> dict[str, Any]:
    if not expansions:
        return {"type": "empty"}
    branches = [_serialize_expansion(exp, ctx) for exp in expansions]
    if len(branches) == 1:
        return branches[0]
    return {"type": "choice", "branches": branches}


def _build_diagram_entry(
    workspace_index: WorkspaceIndex,
    entry: _ConsolidatedDef,
    *,
    expand_templates: bool,
) -> dict[str, Any]:
    refs: list[str] = []
    ctx = _SerializeContext(
        workspace_index=workspace_index,
        doc=entry.doc,
        expand_templates=expand_templates,
        referenced_symbols=refs,
        seen_refs=set(),
    )
    root = _serialize_expansions(entry.expansions, ctx)
    full_range = _serialize_symbol_range(SymbolRange.from_meta(entry.node.meta))
    sel_range = _serialize_symbol_range(SymbolRange.from_token(entry.node.name))
    return {
        "name": entry.name,
        "kind": entry.kind,
        "modifiers": entry.modifiers,
        "parameters": entry.parameters,
        "priority": entry.priority,
        "directive": entry.directive,
        "sourceUri": entry.source_uri,
        "range": full_range,
        "selectionRange": sel_range,
        "referencedSymbols": refs,
        "root": root,
    }


def _collect_imported_diagrams(
    workspace_index: WorkspaceIndex,
    doc: LarkDocument,
    existing_names: set[str],
    *,
    include_terminals: bool,
) -> list[_ConsolidatedDef]:
    sym_table = doc._effective_symbol_table()
    imported: list[_ConsolidatedDef] = []
    seen_origins: set[tuple[str, str]] = set()
    for name, defs in sym_table.definitions.items():
        if name in existing_names or not any(
            d.directives & Directives.IMPORTED for d in defs
        ):
            continue
        origin = workspace_index.resolve_symbol_origin(doc, name, prefer_imported=True)
        if origin is None:
            continue
        origin_doc, origin_def = origin
        key = (origin_doc.uri, origin_def.name)
        if key in seen_origins:
            continue
        seen_origins.add(key)
        for entry in _consolidate_statements(origin_doc):
            if entry.name == origin_def.name:
                if not include_terminals and entry.kind == "terminal":
                    continue
                imported.append(entry)
                break
    return imported


def build_railroad_model(
    workspace_index: WorkspaceIndex,
    doc: LarkDocument,
    *,
    rule_name: str | None = None,
    include_terminals: bool = True,
    expand_templates: bool = True,
    include_imported: bool = False,
) -> dict[str, Any]:
    """Build normalized EBNF railroad diagrams for a document or single symbol."""
    local_defs = _consolidate_statements(doc)
    by_name = {d.name: d for d in local_defs}

    if rule_name is not None:
        selected: list[_ConsolidatedDef] = []
        if rule_name in by_name:
            selected.append(by_name[rule_name])
        else:
            origin = workspace_index.resolve_symbol_origin(
                doc, rule_name, prefer_imported=True
            )
            if origin is not None:
                origin_doc, origin_def = origin
                for entry in _consolidate_statements(origin_doc):
                    if entry.name == origin_def.name:
                        selected.append(entry)
                        break
    else:
        selected = [d for d in local_defs if include_terminals or d.kind != "terminal"]
        if include_imported:
            selected.extend(
                _collect_imported_diagrams(
                    workspace_index,
                    doc,
                    set(by_name.keys()),
                    include_terminals=include_terminals,
                )
            )

    return {
        "uri": doc.uri,
        "diagrams": [
            _build_diagram_entry(
                workspace_index, entry, expand_templates=expand_templates
            )
            for entry in selected
        ],
    }
