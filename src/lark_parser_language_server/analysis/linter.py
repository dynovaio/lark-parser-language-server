"""Static semantic linter and regex shadowing/collision checker for Lark grammars."""

from __future__ import annotations

import time
from collections import deque
from typing import TYPE_CHECKING, Any

import interegular
from lark import Lark, Token
from lsprotocol.types import Diagnostic, DiagnosticSeverity, DiagnosticTag

from lark_parser_language_server.analysis.directives import LintDirectives
from lark_parser_language_server.symbol_table.flags import Directives, Kind, Modifiers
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
from lark_parser_language_server.syntax_tree.nodes import Range as RangeNode

if TYPE_CHECKING:
    from lark_parser_language_server.document import LarkDocument

_SOURCE = "lark-parser-language-server"
_MAX_REGEX_PAIRS = 8
_MAX_REGEX_SECONDS = 0.2


def _make_diag(
    lsp_range: Any,
    message: str,
    code: str,
    severity: DiagnosticSeverity,
    *,
    tags: list[DiagnosticTag] | None = None,
    data: dict[str, Any] | None = None,
) -> Diagnostic:
    return Diagnostic(
        range=lsp_range,
        message=message,
        severity=severity,
        source=_SOURCE,
        code=code,
        tags=tags,
        data=data or {"code": code},
    )


def _is_reexported(doc: LarkDocument, local_name: str) -> bool:
    """Return True if another known workspace grammar imports ``local_name`` from ``doc``."""
    ws = doc._workspace_index
    if ws is None or not doc._validate_runtime:
        return False
    for other in ws.get_all_known_documents():
        if other.uri == doc.uri:
            continue
        for defs in other._symbol_table.definitions.values():
            for d in defs:
                if not (d.directives & Directives.IMPORTED) or not isinstance(
                    d.ast_node, Import
                ):
                    continue
                _, target = ws.resolve_import_module(other, d.ast_node.path)
                if target is not None and target.uri == doc.uri:
                    if any(str(s) == local_name for s in d.ast_node.symbols):
                        return True
                    if (
                        d.ast_node.alias is not None
                        and str(d.ast_node.alias) == local_name
                    ):
                        return True
    return False


def _lint_unused_imports(doc: LarkDocument) -> list[Diagnostic]:
    diagnostics: list[Diagnostic] = []
    for name, defs in doc._symbol_table.definitions.items():
        imp_defs = [d for d in defs if d.directives & Directives.IMPORTED]
        if not imp_defs:
            continue
        has_local_mod = any(
            d.directives & (Directives.OVERRIDED | Directives.EXTENDED) for d in defs
        )
        if has_local_mod or doc._symbol_table.references.get(name):
            continue
        if _is_reexported(doc, name):
            continue

        imp_def = imp_defs[0]
        diagnostics.append(
            _make_diag(
                imp_def.selection_range.to_lsp_range(),
                f"Unused import '{name}'.",
                "unused-import",
                DiagnosticSeverity.Warning,
                tags=[DiagnosticTag.Unnecessary],
                data={"code": "unused-import", "symbol": name},
            )
        )
    return diagnostics


def _collect_refs_in_expansions(expansions: list[Expansion], out: set[str]) -> None:
    for expansion in expansions:
        for expr in expansion.expressions:
            _collect_refs_in_expr(expr, out)


def _collect_refs_in_expr(expr: Expr, out: set[str]) -> None:
    atom = expr.atom
    if isinstance(atom, Token) and atom.type in {"RULE", "TERMINAL"}:
        out.add(str(atom))
    elif isinstance(atom, list):
        _collect_refs_in_expansions(atom, out)
    elif isinstance(atom, Maybe):
        _collect_refs_in_expansions(atom.expansions, out)
    elif isinstance(atom, TemplateUsage):
        out.add(str(atom.rule))
        for arg in atom.arguments:
            if isinstance(arg, Token) and arg.type in {"RULE", "TERMINAL"}:
                out.add(str(arg))


def _lint_unused_template_params(doc: LarkDocument) -> list[Diagnostic]:
    if doc._ast is None:
        return []
    diagnostics: list[Diagnostic] = []
    for stmt in doc._ast.statements:
        target = stmt.definition if isinstance(stmt, (Override, Extend)) else stmt
        if not isinstance(target, (Rule, Term)) or not target.parameters:
            continue
        used: set[str] = set()
        _collect_refs_in_expansions(target.expansions, used)
        for param in target.parameters:
            p_name = str(param)
            if p_name not in used:
                diagnostics.append(
                    _make_diag(
                        SymbolRange.from_token(param).to_lsp_range(),
                        f"Unused template parameter '{p_name}' in '{target.name}'.",
                        "unused-template-param",
                        DiagnosticSeverity.Warning,
                        tags=[DiagnosticTag.Unnecessary],
                        data={
                            "code": "unused-template-param",
                            "symbol": p_name,
                            "owner": str(target.name),
                        },
                    )
                )
    return diagnostics


def _get_entry_roots(doc: LarkDocument, directives: LintDirectives) -> list[str]:
    ws = doc._workspace_index
    configured = ws.analysis_start_rules if ws is not None else ["start"]
    candidates = directives.start_rules if directives.start_rules else configured
    local_rules = {
        d.name
        for d in doc._symbol_table.get_rule_definitions()
        if not (d.directives & (Directives.IMPORTED | Directives.DECLARED))
    }
    return [r for r in candidates if r in local_rules]


def _lint_unreachable_symbols(
    doc: LarkDocument,
    directives: LintDirectives,
) -> list[Diagnostic]:
    if doc._ast is None:
        return []
    entry_roots = _get_entry_roots(doc, directives)
    if not entry_roots:
        # Sub-grammar library without start rule: all top-level symbols are public exports.
        return []

    roots: set[str] = set(entry_roots)
    deps: dict[str, set[str]] = {}
    for stmt in doc._ast.statements:
        if isinstance(stmt, Ignore):
            _collect_refs_in_expansions(stmt.expansions, roots)
        elif isinstance(stmt, (Rule, Term)):
            bucket = deps.setdefault(str(stmt.name), set())
            _collect_refs_in_expansions(stmt.expansions, bucket)
        elif isinstance(stmt, (Override, Extend)):
            bucket = deps.setdefault(str(stmt.definition.name), set())
            _collect_refs_in_expansions(stmt.definition.expansions, bucket)

    for name in doc._symbol_table.definitions:
        if _is_reexported(doc, name):
            roots.add(name)

    reachable: set[str] = set(roots)
    queue: deque[str] = deque(roots)
    while queue:
        current = queue.popleft()
        for target in deps.get(current, ()):
            if target not in reachable:
                reachable.add(target)
                queue.append(target)

    diagnostics: list[Diagnostic] = []
    for name, defs in doc._symbol_table.definitions.items():
        if name in reachable:
            continue
        local_defs = [d for d in defs if not (d.directives & Directives.IMPORTED)]
        if not local_defs:
            continue
        primary = local_defs[0]
        kind_label = "rule" if primary.kind == Kind.RULE else "terminal"
        diagnostics.append(
            _make_diag(
                primary.selection_range.to_lsp_range(),
                f"Unreachable {kind_label} '{name}'.",
                "unreachable-symbol",
                DiagnosticSeverity.Hint,
                tags=[DiagnosticTag.Unnecessary],
                data={"code": "unreachable-symbol", "symbol": name},
            )
        )
    return diagnostics


def _is_optional_expr(expr: Expr) -> bool:
    if isinstance(expr.atom, Maybe):
        return True
    ops = [str(op) for op in (expr.operators or [])]
    if any(op in {"*", "?"} for op in ops):
        return True
    if "~" in ops:
        idx = ops.index("~")
        if idx + 1 < len(ops) and ops[idx + 1] == "0":
            return True
    return False


def _expr_is_productive(
    expr: Expr,
    productive_rules: set[str],
    local_params: set[str],
    local_rule_names: set[str],
) -> bool:
    if _is_optional_expr(expr):
        return True
    atom = expr.atom
    if isinstance(atom, Token):
        if atom.type in {"STRING", "REGEXP", "TERMINAL"}:
            return True
        name = str(atom)
        if name in local_params or name not in local_rule_names:
            return True
        return name in productive_rules
    if isinstance(atom, (str, RangeNode)):
        return True
    if isinstance(atom, list):
        return any(
            _expansion_is_productive(
                e, productive_rules, local_params, local_rule_names
            )
            for e in atom
        )
    if isinstance(atom, TemplateUsage):
        return True
    return True


def _expansion_is_productive(
    expansion: Expansion,
    productive_rules: set[str],
    local_params: set[str],
    local_rule_names: set[str],
) -> bool:
    return all(
        _expr_is_productive(expr, productive_rules, local_params, local_rule_names)
        for expr in expansion.expressions
    )


def _lint_unproductive_recursion(doc: LarkDocument) -> list[Diagnostic]:
    if doc._ast is None:
        return []

    rule_bodies: dict[str, list[tuple[list[Expansion], set[str]]]] = {}
    declared_or_imported: set[str] = set()
    for name, defs in doc._symbol_table.definitions.items():
        if any(
            d.directives & (Directives.DECLARED | Directives.IMPORTED) for d in defs
        ):
            declared_or_imported.add(name)

    for stmt in doc._ast.statements:
        if isinstance(stmt, Rule):
            params = {str(p) for p in stmt.parameters}
            rule_bodies.setdefault(str(stmt.name), []).append((stmt.expansions, params))
        elif isinstance(stmt, Override) and isinstance(stmt.definition, Rule):
            params = {str(p) for p in stmt.definition.parameters}
            rule_bodies[str(stmt.definition.name)] = [
                (stmt.definition.expansions, params)
            ]
        elif isinstance(stmt, Extend) and isinstance(stmt.definition, Rule):
            params = {str(p) for p in stmt.definition.parameters}
            rule_bodies.setdefault(str(stmt.definition.name), []).append(
                (stmt.definition.expansions, params)
            )

    local_rule_names = set(rule_bodies.keys())
    productive: set[str] = set(declared_or_imported)
    changed = True
    while changed:
        changed = False
        for r_name, bodies in rule_bodies.items():
            if r_name in productive:
                continue
            if any(
                _expansion_is_productive(exp, productive, params, local_rule_names)
                for exps, params in bodies
                for exp in exps
            ):
                productive.add(r_name)
                changed = True

    diagnostics: list[Diagnostic] = []
    for r_name in rule_bodies:
        if r_name in productive:
            continue
        defs = doc._symbol_table.definitions.get(r_name) or []
        local_defs = [d for d in defs if not (d.directives & Directives.IMPORTED)]
        if not local_defs:
            continue
        diagnostics.append(
            _make_diag(
                local_defs[0].selection_range.to_lsp_range(),
                f"Rule '{r_name}' has unproductive recursion (no finite derivation).",
                "unproductive-recursion",
                DiagnosticSeverity.Warning,
                data={"code": "unproductive-recursion", "symbol": r_name},
            )
        )
    return diagnostics


def _min_kept_children(expr: Expr) -> int:
    if _is_optional_expr(expr):
        return 0
    atom = expr.atom
    if isinstance(atom, Token):
        if atom.type in {"STRING", "REGEXP"}:
            return 0
        if str(atom).startswith("_"):
            return 0
        return 1
    if isinstance(atom, RangeNode):
        return 0
    if isinstance(atom, list):
        counts = [sum(_min_kept_children(e) for e in exp.expressions) for exp in atom]
        return min(counts) if counts else 0
    if isinstance(atom, TemplateUsage):
        return 0 if str(atom.rule).startswith("_") else 1
    return 0


def _lint_redundant_inline_modifier(doc: LarkDocument) -> list[Diagnostic]:
    if doc._ast is None:
        return []
    diagnostics: list[Diagnostic] = []
    for stmt in doc._ast.statements:
        if not isinstance(stmt, Rule):
            continue
        if "?" not in stmt.modifiers or "!" in stmt.modifiers:
            continue
        if not stmt.expansions:
            continue
        always_multi_or_aliased = True
        for exp in stmt.expansions:
            if exp.alias is not None:
                continue
            if sum(_min_kept_children(e) for e in exp.expressions) >= 2:
                continue
            always_multi_or_aliased = False
            break
        if always_multi_or_aliased:
            defs = doc._symbol_table.definitions.get(str(stmt.name)) or []
            if defs and (defs[0].modifiers & Modifiers.CONDITIONALLY_INLINED):
                diagnostics.append(
                    _make_diag(
                        defs[0].selection_range.to_lsp_range(),
                        (
                            f"Inline modifier '?' on rule '{stmt.name}' is redundant "
                            "(every alternative is aliased or keeps 2+ children)."
                        ),
                        "redundant-inline-modifier",
                        DiagnosticSeverity.Hint,
                        data={
                            "code": "redundant-inline-modifier",
                            "symbol": str(stmt.name),
                        },
                    )
                )
    return diagnostics


def _compile_terminal_fsm(pattern: Any) -> Any | None:
    try:
        regex_text = pattern.to_regexp()
        return interegular.parse_pattern(regex_text).to_fsm()
    except Exception:
        return None


def _is_local_terminal(doc: LarkDocument, term_name: str) -> bool:
    defs = doc._symbol_table.definitions.get(term_name) or []
    return any(not (d.directives & Directives.IMPORTED) for d in defs)


def _pair_regex_diagnostic(
    doc: LarkDocument,
    t_a: Any,
    t_b: Any,
    fsm_a: Any,
    fsm_b: Any,
) -> Diagnostic | None:
    prio_a = t_a.priority
    prio_b = t_b.priority
    type_a = t_a.pattern.type
    type_b = t_b.pattern.type

    # Ignore idiomatic Lark `str` vs `re` at equal priority.
    if prio_a == prio_b and type_a != type_b:
        return None

    if prio_a != prio_b:
        high, low = (t_a, t_b) if prio_a > prio_b else (t_b, t_a)
        high_fsm, low_fsm = (fsm_a, fsm_b) if prio_a > prio_b else (fsm_b, fsm_a)
        if high.pattern.type != "re":
            return None
        if low_fsm.difference(high_fsm).empty():
            defs = doc._symbol_table.definitions.get(low.name) or []
            if not defs:
                return None
            return _make_diag(
                defs[0].selection_range.to_lsp_range(),
                (
                    f"Terminal '{low.name}' (priority {low.priority}) is completely "
                    f"shadowed by '{high.name}' (priority {high.priority})."
                ),
                "regex-shadowing",
                DiagnosticSeverity.Warning,
                data={"code": "regex-shadowing", "symbol": low.name},
            )
        return None

    # Equal priority and both are regexes.
    a_in_b = fsm_a.difference(fsm_b).empty()
    b_in_a = fsm_b.difference(fsm_a).empty()
    if a_in_b and not b_in_a:
        defs = doc._symbol_table.definitions.get(t_a.name) or []
        if defs:
            return _make_diag(
                defs[0].selection_range.to_lsp_range(),
                (
                    f"Terminal '{t_a.name}' is a subset of '{t_b.name}' at equal "
                    f"priority ({prio_a}); consider a string literal or higher priority."
                ),
                "regex-shadowing",
                DiagnosticSeverity.Warning,
                data={"code": "regex-shadowing", "symbol": t_a.name},
            )
        return None
    if b_in_a and not a_in_b:
        defs = doc._symbol_table.definitions.get(t_b.name) or []
        if defs:
            return _make_diag(
                defs[0].selection_range.to_lsp_range(),
                (
                    f"Terminal '{t_b.name}' is a subset of '{t_a.name}' at equal "
                    f"priority ({prio_b}); consider a string literal or higher priority."
                ),
                "regex-shadowing",
                DiagnosticSeverity.Warning,
                data={"code": "regex-shadowing", "symbol": t_b.name},
            )
        return None

    overlap = fsm_a & fsm_b
    if not overlap.empty():
        sample = ""
        try:
            gen = overlap.strings()
            sample = "".join(next(gen))
        except Exception:
            sample = ""
        target = t_a if _is_local_terminal(doc, t_a.name) else t_b
        other = t_b if target is t_a else t_a
        defs = doc._symbol_table.definitions.get(target.name) or []
        if not defs:
            return None
        sample_note = f" (e.g. {sample!r})" if sample else ""
        return _make_diag(
            defs[0].selection_range.to_lsp_range(),
            (
                f"Regex terminal '{target.name}' overlaps with '{other.name}' "
                f"at priority {prio_a}{sample_note}."
            ),
            "regex-collision",
            DiagnosticSeverity.Warning,
            data={"code": "regex-collision", "symbol": target.name},
        )
    return None


def run_regex_linter(doc: LarkDocument, lark_inst: Lark | None) -> list[Diagnostic]:
    """Check local regex terminals for priority shadowing and overlaps via ``interegular``."""
    if lark_inst is None:
        return []

    ignored_names = {str(tok) for tok in (lark_inst.lexer_conf.ignore or ())}
    terms = [
        t
        for t in lark_inst.terminals
        if not t.name.startswith("__ANON_")
        and t.pattern is not None
        and t.pattern.type in {"re", "str"}
    ]
    fsms: dict[str, Any] = {}
    for term in terms:
        if _is_local_terminal(doc, term.name) or term.pattern.type == "re":
            compiled = _compile_terminal_fsm(term.pattern)
            if compiled is not None:
                fsms[term.name] = compiled

    diagnostics: list[Diagnostic] = []
    start_time = time.monotonic()
    for i, t_a in enumerate(terms):
        if len(diagnostics) >= _MAX_REGEX_PAIRS:
            break
        if time.monotonic() - start_time > _MAX_REGEX_SECONDS:
            break
        fsm_a = fsms.get(t_a.name)
        if fsm_a is None:
            continue
        for t_b in terms[i + 1 :]:
            if len(diagnostics) >= _MAX_REGEX_PAIRS:
                break
            if time.monotonic() - start_time > _MAX_REGEX_SECONDS:
                break
            if not (
                _is_local_terminal(doc, t_a.name) or _is_local_terminal(doc, t_b.name)
            ):
                continue
            if (t_a.name in ignored_names) != (t_b.name in ignored_names):
                continue
            fsm_b = fsms.get(t_b.name)
            if fsm_b is None:
                continue
            diag = _pair_regex_diagnostic(doc, t_a, t_b, fsm_a, fsm_b)
            if diag is not None:
                diagnostics.append(diag)

    return diagnostics


def run_fast_linter(
    doc: LarkDocument,
    directives: LintDirectives,
) -> list[Diagnostic]:
    """Run fast AST-level lint checks (Phase 1)."""
    if doc._ast is None:
        return []
    diagnostics: list[Diagnostic] = []
    diagnostics.extend(_lint_unused_imports(doc))
    diagnostics.extend(_lint_unused_template_params(doc))
    diagnostics.extend(_lint_unreachable_symbols(doc, directives))
    diagnostics.extend(_lint_unproductive_recursion(doc))
    diagnostics.extend(_lint_redundant_inline_modifier(doc))
    return diagnostics
