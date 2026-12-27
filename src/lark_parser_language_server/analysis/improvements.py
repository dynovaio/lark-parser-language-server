"""Non-intrusive structural improvement suggestions for Lark grammars."""

from __future__ import annotations

from collections import Counter
from typing import TYPE_CHECKING, Any

from lark import Token
from lsprotocol.types import Range as LspRange

from lark_parser_language_server.symbol_table.flags import Directives
from lark_parser_language_server.symbol_table.symbol import Range as SymbolRange
from lark_parser_language_server.syntax_tree.nodes import (
    Expansion,
    Expr,
    Import,
    Rule,
    Term,
)

if TYPE_CHECKING:
    from lark_parser_language_server.document import LarkDocument


def _ser_range(lsp_range: LspRange) -> dict[str, dict[str, int]]:
    return {
        "start": {
            "line": lsp_range.start.line,
            "character": lsp_range.start.character,
        },
        "end": {
            "line": lsp_range.end.line,
            "character": lsp_range.end.character,
        },
    }


def _expr_text(expr: Expr, lines: list[str]) -> str:
    return SymbolRange.from_meta(expr.meta).extract_text(lines).strip()


def _detect_left_factor(doc: LarkDocument) -> list[dict[str, Any]]:
    if doc._ast is None:
        return []
    results: list[dict[str, Any]] = []
    for stmt in doc._ast.statements:
        if not isinstance(stmt, (Rule, Term)) or len(stmt.expansions) < 2:
            continue
        first_expr_counts: Counter[tuple[str, str | None]] = Counter()
        for exp in stmt.expansions:
            if not exp.expressions:
                continue
            prefix = _expr_text(exp.expressions[0], doc.lines)
            alias = str(exp.alias) if exp.alias is not None else None
            if prefix:
                first_expr_counts[(prefix, alias)] += 1

        common = [k for k, count in first_expr_counts.items() if count >= 2]
        if not common:
            continue
        prefix_text, _ = common[0]
        count = first_expr_counts[common[0]]
        sel_range = SymbolRange.from_token(stmt.name).to_lsp_range()
        name = str(stmt.name)
        results.append(
            {
                "id": f"left-factor:{name}",
                "kind": "left-factor",
                "title": f"Left-factor common prefix in '{name}'",
                "description": (
                    f"{count} alternatives in '{name}' share leading prefix "
                    f"'{prefix_text}'."
                ),
                "range": _ser_range(sel_range),
                "ruleName": name,
                "action": "left_factor",
                "actionArgs": {"ruleName": name, "range": _ser_range(sel_range)},
            }
        )
    return results


def _detect_repeated_literals(doc: LarkDocument) -> list[dict[str, Any]]:
    if doc._ast is None:
        return []
    occurrences: dict[str, list[Token]] = {}
    for stmt in doc._ast.statements:
        if not isinstance(stmt, Rule):
            continue
        for exp in stmt.expansions:
            for expr in exp.expressions:
                atom = expr.atom
                if isinstance(atom, Token) and atom.type == "STRING":
                    inner = atom.value.strip('"').strip("'")
                    if len(inner) >= 2:
                        occurrences.setdefault(atom.value, []).append(atom)

    results: list[dict[str, Any]] = []
    for literal, tokens in occurrences.items():
        if len(tokens) < 3:
            continue
        first_range = SymbolRange.from_token(
            tokens[0], use_clean_name=False
        ).to_lsp_range()
        results.append(
            {
                "id": f"extract-literal:{literal}",
                "kind": "extract-literal",
                "title": f"Extract repeated literal {literal}",
                "description": (
                    f"Literal {literal} appears {len(tokens)} times across rules."
                ),
                "range": _ser_range(first_range),
                "ruleName": None,
                "action": "extract_terminal",
                "actionArgs": {
                    "literal": literal,
                    "range": _ser_range(first_range),
                    "replaceAll": True,
                },
            }
        )
    return results


def _detect_inline_bridges(doc: LarkDocument) -> list[dict[str, Any]]:
    if doc._ast is None:
        return []
    ws = doc._workspace_index
    start_names = set(ws.analysis_start_rules if ws is not None else ["start"])
    results: list[dict[str, Any]] = []

    for stmt in doc._ast.statements:
        if not isinstance(stmt, Rule):
            continue
        name = str(stmt.name)
        if name in start_names or stmt.modifiers or stmt.parameters:
            continue
        if len(stmt.expansions) != 1:
            continue
        exp = stmt.expansions[0]
        if exp.alias is not None or len(exp.expressions) != 1:
            continue
        expr = exp.expressions[0]
        if expr.operators or not isinstance(expr.atom, Token):
            continue
        if expr.atom.type not in {"RULE", "TERMINAL"}:
            continue
        target = str(expr.atom)
        if target == name:
            continue
        sel_range = SymbolRange.from_token(stmt.name).to_lsp_range()
        results.append(
            {
                "id": f"inline-bridge:{name}",
                "kind": "inline-bridge",
                "title": f"Inline bridge rule '{name}' -> '{target}'",
                "description": (
                    f"Rule '{name}' only delegates to '{target}'; consider inlining "
                    f"or marking it '?{name}'."
                ),
                "range": _ser_range(sel_range),
                "ruleName": name,
                "action": "inline_symbol",
                "actionArgs": {
                    "symbol": name,
                    "range": _ser_range(sel_range),
                    "removeDefinition": True,
                },
            }
        )
    return results


def _detect_collapse_imports(doc: LarkDocument) -> list[dict[str, Any]]:
    if doc._ast is None:
        return []
    groups: dict[str, list[Import]] = {}
    for stmt in doc._ast.statements:
        if isinstance(stmt, Import) and stmt.alias is None:
            groups.setdefault(stmt.path, []).append(stmt)

    results: list[dict[str, Any]] = []
    for mod_path, imports in groups.items():
        if len(imports) < 2:
            continue
        first_range = SymbolRange.from_meta(imports[0].meta).to_lsp_range()
        symbols = sorted({str(s) for imp in imports for s in imp.symbols})
        results.append(
            {
                "id": f"collapse-imports:{mod_path}",
                "kind": "collapse-imports",
                "title": f"Collapse {len(imports)} imports from '{mod_path}'",
                "description": (
                    f"Combine into '%import {mod_path} ({', '.join(symbols)})'."
                ),
                "range": _ser_range(first_range),
                "ruleName": None,
                "action": "collapse_imports",
                "actionArgs": {"modulePath": mod_path, "symbols": symbols},
            }
        )
    return results


def _is_separated_list_expansion(exp: Expansion) -> bool:
    if len(exp.expressions) != 2:
        return False
    first, second = exp.expressions
    is_valid_head = (
        not first.operators
        and isinstance(first.atom, Token)
        and first.atom.type in {"RULE", "TERMINAL"}
    )
    ops = [str(op) for op in (second.operators or [])]
    if (
        not is_valid_head
        or not any(op in {"*", "+"} for op in ops)
        or not isinstance(second.atom, list)
        or len(second.atom) != 1
    ):
        return False
    inner = second.atom[0].expressions
    return (
        len(inner) == 2
        and isinstance(inner[1].atom, Token)
        and str(inner[1].atom) == str(first.atom)
        and not inner[1].operators
    )


def _detect_template_candidates(doc: LarkDocument) -> list[dict[str, Any]]:
    if doc._ast is None:
        return []
    results: list[dict[str, Any]] = []
    for stmt in doc._ast.statements:
        if not isinstance(stmt, Rule) or stmt.parameters or len(stmt.expansions) != 1:
            continue
        if not _is_separated_list_expansion(stmt.expansions[0]):
            continue
        name = str(stmt.name)
        defs = doc._symbol_table.definitions.get(name) or []
        if not defs or (defs[0].directives & Directives.IMPORTED):
            continue
        sel_range = SymbolRange.from_token(stmt.name).to_lsp_range()
        results.append(
            {
                "id": f"template-candidate:{name}",
                "kind": "template-candidate",
                "title": f"Extract separated-list template from '{name}'",
                "description": (
                    f"Rule '{name}' uses a repeated 'item (sep item)*' pattern."
                ),
                "range": _ser_range(sel_range),
                "ruleName": name,
                "action": "convert_to_template",
                "actionArgs": {"ruleName": name, "range": _ser_range(sel_range)},
            }
        )
    return results


def compute_improvements(doc: LarkDocument) -> list[dict[str, Any]]:
    """Compute all non-intrusive structural improvements for ``doc``."""
    if doc._ast is None:
        return []
    improvements: list[dict[str, Any]] = []
    improvements.extend(_detect_left_factor(doc))
    improvements.extend(_detect_repeated_literals(doc))
    improvements.extend(_detect_inline_bridges(doc))
    improvements.extend(_detect_collapse_imports(doc))
    improvements.extend(_detect_template_candidates(doc))
    return improvements
