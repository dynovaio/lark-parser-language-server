"""Dual Earley / LALR(1) grammar validator with exhaustive conflict reporting."""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from lark import Lark
from lark.common import ParserConf
from lark.exceptions import GrammarError, LarkError, LexError
from lark.parsers.lalr_analysis import LALR_Analyzer
from lsprotocol.types import (
    Diagnostic,
    DiagnosticRelatedInformation,
    DiagnosticSeverity,
    Location,
    Position,
    Range,
)

from lark_parser_language_server.analysis.directives import LintDirectives, ParserMode
from lark_parser_language_server.symbol_table.flags import Directives, Kind

if TYPE_CHECKING:
    from lark_parser_language_server.document import LarkDocument

logger = logging.getLogger(__name__)


@dataclass
class RuntimeValidationResult:
    """Output of compiling a document with Lark and optionally inspecting LALR(1)."""

    diagnostics: list[Diagnostic]
    compiled_lark: Lark | None = None
    effective_mode: ParserMode = "earley"


def _unmangle_rule_name(name: str) -> str:
    """Strip Lark's import mangling prefix (``mod__rule``) for symbol lookup."""
    if "__" in name:
        return name.rsplit("__", 1)[-1]
    return name


def _rule_location(doc: LarkDocument, rule_name: str) -> Location | None:
    """Resolve a compiled Lark rule name to a local or imported ``Location``."""
    lookup = _unmangle_rule_name(rule_name)
    defs = doc._symbol_table.definitions.get(lookup)
    if defs:
        target = defs[0]
        if doc._workspace_index is not None and (
            target.directives & Directives.IMPORTED
        ):
            origin = doc._workspace_index.resolve_symbol_origin(
                doc, lookup, prefer_imported=True
            )
            if origin is not None:
                return origin[1].to_lsp_location(
                    origin[0].uri, use_selection_range=True
                )
        return target.to_lsp_location(doc.uri, use_selection_range=True)
    return None


def _default_range(doc: LarkDocument) -> Range:
    end_ch = len(doc.lines[0]) if doc.lines else 0
    return Range(
        start=Position(line=0, character=0),
        end=Position(line=0, character=max(1, end_ch)),
    )


def _select_start_rules(
    doc: LarkDocument,
    directives: LintDirectives,
    configured_starts: list[str],
) -> tuple[list[str], list[Diagnostic]]:
    """Determine effective start rules and report missing explicit lint starts."""
    declared_only = set(doc._get_unimplemented_declared_rules())
    local_starts = [
        d.name
        for d in doc._symbol_table.get_rule_definitions()
        if not d.children and d.name not in declared_only
    ]
    local_set = set(local_starts)
    extra_diags: list[Diagnostic] = []

    if directives.start_rules:
        chosen = [r for r in directives.start_rules if r in local_set]
        for missing in directives.start_rules:
            if missing not in local_set:
                extra_diags.append(
                    Diagnostic(
                        range=_default_range(doc),
                        message=(
                            f"Rule '{missing}' specified in lark-lint start directive "
                            "was not found in document."
                        ),
                        severity=DiagnosticSeverity.Error,
                        source="lark-parser-language-server",
                        code="missing-start-rule",
                    )
                )
        return (chosen or list(dict.fromkeys(local_starts))), extra_diags

    matching_configured = [r for r in configured_starts if r in local_set]
    if matching_configured:
        return list(dict.fromkeys(matching_configured)), extra_diags

    return list(dict.fromkeys(local_starts)), extra_diags


def _build_related_info(
    doc: LarkDocument,
    rule_names: list[str],
    prefix: str,
) -> list[DiagnosticRelatedInformation]:
    info: list[DiagnosticRelatedInformation] = []
    seen: set[str] = set()
    for name in rule_names:
        if name in seen:
            continue
        seen.add(name)
        loc = _rule_location(doc, name)
        if loc is not None:
            info.append(
                DiagnosticRelatedInformation(
                    location=loc,
                    message=f"{prefix} '{_unmangle_rule_name(name)}'",
                )
            )
    return info


def _collect_reduce_reduce(
    doc: LarkDocument,
    la_name: str,
    rules: list[Any],
    severity: DiagnosticSeverity,
    seen: set[tuple[str, str, tuple[str, ...]]],
) -> Diagnostic | None:
    """Create a diagnostic for a Reduce/Reduce tie between highest-priority rules."""
    sorted_rules = sorted(rules, key=lambda r: r.options.priority or 0, reverse=True)
    if len(sorted_rules) < 2:
        return None
    best_prio = sorted_rules[0].options.priority or 0
    tied = [r for r in sorted_rules if (r.options.priority or 0) == best_prio]
    if len(tied) < 2:
        return None

    rule_names = sorted({_unmangle_rule_name(r.origin.name) for r in tied})
    key = ("RR", la_name, tuple(rule_names))
    if key in seen:
        return None
    seen.add(key)

    primary_loc = _rule_location(doc, tied[0].origin.name)
    target_range = primary_loc.range if primary_loc is not None else _default_range(doc)
    related = _build_related_info(doc, [r.origin.name for r in tied], "Competing rule")
    joined = ", ".join(rule_names)
    return Diagnostic(
        range=target_range,
        message=(
            f"LALR Reduce/Reduce conflict on lookahead '{la_name}' between rules: "
            f"{joined}. Assign distinct rule priorities (.N) or factor common prefixes."
        ),
        severity=severity,
        source="lark-parser-language-server",
        code="lalr-reduce-reduce",
        related_information=related or None,
    )


def _collect_shift_reduce(
    doc: LarkDocument,
    la: Any,
    rule: Any,
    shift_rules: list[str],
    *,
    severity: DiagnosticSeverity,
    seen: set[tuple[str, str, tuple[str, ...]]],
) -> Diagnostic | None:
    """Create a diagnostic for a Shift/Reduce conflict between a rule and lookahead."""
    la_name = str(la.name)
    reduce_name = _unmangle_rule_name(rule.origin.name)
    clean_shifts = sorted({_unmangle_rule_name(s) for s in shift_rules})
    key = ("SR", la_name, (reduce_name, *clean_shifts))
    if key in seen:
        return None
    seen.add(key)

    primary_loc = _rule_location(doc, rule.origin.name)
    target_range = primary_loc.range if primary_loc is not None else _default_range(doc)
    related = _build_related_info(doc, shift_rules, "Shift triggered by rule")
    return Diagnostic(
        range=target_range,
        message=(
            f"LALR Shift/Reduce conflict on terminal '{la_name}' while reducing "
            f"'{reduce_name}' (LALR defaults to shift). Refactor recursion/precedence "
            "or adjust terminal/rule priority."
        ),
        severity=severity,
        source="lark-parser-language-server",
        code="lalr-shift-reduce",
        related_information=related or None,
    )


def _find_shift_rules(itemset: Any, lookahead: Any) -> list[str]:
    names: list[str] = []
    for item in itemset.closure:
        if not item.is_satisfied and item.next == lookahead:
            names.append(item.rule.origin.name)
    return names


def inspect_lalr_conflicts(
    doc: LarkDocument,
    lark_inst: Lark,
    start_rules: list[str],
    severity: DiagnosticSeverity,
) -> list[Diagnostic]:
    """Run ``LALR_Analyzer`` lookahead computation without aborting on first conflict."""
    if not start_rules:
        return []

    parser_conf = ParserConf(lark_inst.rules, {}, start_rules)
    analyzer = LALR_Analyzer(parser_conf, debug=True, strict=False)
    try:
        analyzer.compute_lr0_states()
        analyzer.compute_reads_relations()
        analyzer.compute_includes_lookback()
        analyzer.compute_lookaheads()
    except (LarkError, KeyError, ValueError) as exc:
        return [
            Diagnostic(
                range=_default_range(doc),
                message=f"LALR analysis error: {exc}",
                severity=severity,
                source="lark-parser-language-server",
                code="lalr-analysis-error",
            )
        ]

    diagnostics: list[Diagnostic] = []
    seen: set[tuple[str, str, tuple[str, ...]]] = set()

    for itemset in analyzer.lr0_itemsets:
        for la, raw_rules in itemset.lookaheads.items():
            rules = list(raw_rules)
            la_name = str(la.name)
            rr_diag = _collect_reduce_reduce(doc, la_name, rules, severity, seen)
            if rr_diag is not None:
                diagnostics.append(rr_diag)
                continue

            if la in itemset.transitions:
                winner = max(rules, key=lambda r: r.options.priority or 0)
                shift_rules = _find_shift_rules(itemset, la)
                sr_diag = _collect_shift_reduce(
                    doc, la, winner, shift_rules, severity=severity, seen=seen
                )
                if sr_diag is not None:
                    diagnostics.append(sr_diag)

    return diagnostics


def _build_earley_kwargs(
    doc: LarkDocument,
    workspace: Any,
) -> dict[str, Any]:
    """Assemble ``Lark(...)`` keyword arguments for source resolution and imports."""
    kwargs: dict[str, Any] = {}
    if doc._source_path is not None:
        kwargs["source_path"] = str(doc._source_path)
    else:
        logger.warning(
            "Could not resolve filesystem path for document %s. "
            "Relative grammar imports may not work.",
            doc.uri,
        )
    if workspace is not None:
        kwargs["import_paths"] = [workspace.build_lark_import_loader(doc._source_path)]
    return kwargs


def _normalize_source_for_validation(doc: LarkDocument) -> str:
    """Normalize line endings and stub unimplemented ``%declare`` rules."""
    normalized_source = doc.source.replace("\r\n", "\n")
    for rule_name in doc._get_unimplemented_declared_rules():
        normalized_source += f"\n%override {rule_name}:"
    return normalized_source


def _run_lalr_checks(
    doc: LarkDocument,
    lark_inst: Lark,
    normalized_source: str,
    start_rules: list[str],
    directives: LintDirectives,
    mode: ParserMode,
    kwargs: dict[str, Any],
) -> list[Diagnostic]:
    """Inspect LALR(1) conflicts and optionally run the contextual lexer."""
    conflict_severity = (
        DiagnosticSeverity.Error if mode == "lalr" else DiagnosticSeverity.Warning
    )
    lalr_diags = inspect_lalr_conflicts(doc, lark_inst, start_rules, conflict_severity)
    has_rr = any(d.code == "lalr-reduce-reduce" for d in lalr_diags)
    if has_rr or (directives.lexer != "contextual" and mode != "lalr"):
        return lalr_diags

    try:
        Lark(
            normalized_source,
            parser="lalr",
            lexer=directives.lexer or "contextual",
            start=start_rules,
            strict=False,
            **kwargs,
        )
    except (GrammarError, LexError, LarkError) as err:
        lalr_diags.append(
            Diagnostic(
                range=_default_range(doc),
                message=f"LALR/lexer error: {err}",
                severity=conflict_severity,
                source="lark-parser-language-server",
                code="lalr-lexer-error",
            )
        )
    return lalr_diags


def validate_runtime_grammar(
    doc: LarkDocument,
    directives: LintDirectives,
) -> RuntimeValidationResult:
    """Compile a Lark grammar and perform dual Earley/LALR(1) conflict inspection."""
    workspace = doc._workspace_index
    configured_mode: ParserMode = (
        workspace.analysis_parser if workspace is not None else "earley"
    )
    configured_starts = (
        workspace.analysis_start_rules if workspace is not None else ["start"]
    )
    mode: ParserMode = directives.parser or configured_mode

    start_rules, start_diags = _select_start_rules(doc, directives, configured_starts)
    has_rules = any(
        d.kind == Kind.RULE
        for defs in doc._symbol_table.definitions.values()
        for d in defs
    )
    if not has_rules and not start_rules:
        return RuntimeValidationResult(diagnostics=start_diags, effective_mode=mode)

    kwargs = _build_earley_kwargs(doc, workspace)
    normalized_source = _normalize_source_for_validation(doc)

    try:
        lark_inst = Lark(
            normalized_source,
            parser="earley",
            start=start_rules,
            **kwargs,
        )
    except RecursionError as error:
        doc._add_diagnostic(
            error,
            message="Grammar error: Circular %import detected while loading grammar.",
        )
        return RuntimeValidationResult(
            diagnostics=start_diags,
            compiled_lark=None,
            effective_mode=mode,
        )
    except (LarkError, OSError) as error:
        doc._add_diagnostic(error, message=f"Grammar error: {error}")
        return RuntimeValidationResult(
            diagnostics=start_diags,
            compiled_lark=None,
            effective_mode=mode,
        )

    diagnostics = list(start_diags)
    if mode in {"lalr", "both"}:
        diagnostics.extend(
            _run_lalr_checks(
                doc,
                lark_inst,
                normalized_source,
                start_rules,
                directives,
                mode,
                kwargs,
            )
        )

    return RuntimeValidationResult(
        diagnostics=diagnostics,
        compiled_lark=lark_inst,
        effective_mode=mode,
    )
