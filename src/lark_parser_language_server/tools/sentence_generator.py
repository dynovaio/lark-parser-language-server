"""Deterministic sample sentence generator for Lark grammars."""

from __future__ import annotations

import math
import random
import re
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

import interegular
from lark import Lark, Token
from lark.exceptions import LarkError

from lark_parser_language_server.analysis.directives import parse_lint_directives
from lark_parser_language_server.analysis.lalr_analyzer import (
    _build_earley_kwargs,
    _normalize_source_for_validation,
    _select_start_rules,
)
from lark_parser_language_server.playground.runner import _compute_closure_docs
from lark_parser_language_server.syntax_tree.nodes import (
    Declare,
    Expansion,
    Expr,
    Extend,
    Ignore,
    Maybe,
    Override,
    Rule,
    TemplateUsage,
    Term,
)
from lark_parser_language_server.syntax_tree.nodes import (
    Range as AstRange,
)

if TYPE_CHECKING:
    from lark_parser_language_server.document import LarkDocument
    from lark_parser_language_server.workspace import WorkspaceIndex

_TILDE_RANGE_RE = re.compile(r"~\s*(\d+)(?:\s*\.\.\s*(\d+))?")
_READABILITY_PATTERNS_ASCII = (
    r"[A-Za-z0-9_]+",
    r"[\x21-\x7e]+",
    r"[\x20-\x7e]+",
    r"[\x09\x0a\x0d\x20-\x7e]+",
)
_READABILITY_PATTERNS_UNICODE = (
    r"[A-Za-z0-9_]+",
    r"[\x21-\x7e]+",
    r"[\x20-\x7e]+",
    "[\x09\x0a\x0d\x20-\uffff]+",
)
_WS_NAMES = {"WS", "WS_INLINE", "WHITESPACE"}
_READABILITY_FSMS_CACHE: dict[bool, list[interegular.FSM]] = {}


def _get_readability_fsms(ascii_only: bool) -> list[interegular.FSM]:
    if ascii_only not in _READABILITY_FSMS_CACHE:
        patterns = (
            _READABILITY_PATTERNS_ASCII if ascii_only else _READABILITY_PATTERNS_UNICODE
        )
        _READABILITY_FSMS_CACHE[ascii_only] = [
            interegular.parse_pattern(p).to_fsm() for p in patterns
        ]
    return _READABILITY_FSMS_CACHE[ascii_only]


_MAX_TEMPLATE_COST_DEPTH = 8
_CostTuple = tuple[float, float]
_INF_COST: _CostTuple = (math.inf, math.inf)
_ZERO_COST: _CostTuple = (0.0, 0.0)
_LEAF_COST: _CostTuple = (0.0, 1.0)


@dataclass
class _GrammarModel:
    rules: dict[str, list[Expansion]] = field(default_factory=dict)
    rule_params: dict[str, list[str]] = field(default_factory=dict)
    terms: dict[str, list[Expansion]] = field(default_factory=dict)
    declared_terms: set[str] = field(default_factory=set)
    ignores_whitespace: bool = False


@dataclass
class _CostContext:
    model: _GrammarModel
    min_cost: dict[str, _CostTuple]
    max_repeat: int


def _template_min_cost(
    usage: TemplateUsage,
    ctx: _CostContext,
    bindings: dict[str, Any] | None,
    tpl_depth: int,
) -> _CostTuple:
    if tpl_depth > _MAX_TEMPLATE_COST_DEPTH:
        return _INF_COST
    tpl_name = str(usage.rule)
    alts = ctx.model.rules.get(tpl_name)
    if not alts:
        return _LEAF_COST
    params = ctx.model.rule_params.get(tpl_name, [])
    new_bindings = dict(bindings or {})
    for param, arg in zip(params, usage.arguments, strict=False):
        new_bindings[param] = arg
    best = min(
        (_exp_min_cost(e, ctx, new_bindings, tpl_depth + 1) for e in alts),
        default=_INF_COST,
    )
    if not math.isfinite(best[0]):
        return _INF_COST
    return (1.0 + best[0], best[1])


def _atom_min_cost(
    atom: Any,
    ctx: _CostContext,
    bindings: dict[str, Any] | None = None,
    tpl_depth: int = 0,
) -> _CostTuple:
    if isinstance(atom, Maybe):
        return _ZERO_COST
    if isinstance(atom, list):
        return min(
            (_exp_min_cost(e, ctx, bindings, tpl_depth) for e in atom),
            default=_ZERO_COST,
        )
    if isinstance(atom, AstRange):
        return _LEAF_COST
    if isinstance(atom, TemplateUsage):
        return _template_min_cost(atom, ctx, bindings, tpl_depth)
    if isinstance(atom, Token):
        val = str(atom)
        if bindings and val in bindings:
            return _atom_min_cost(bindings[val], ctx, bindings, tpl_depth)
        if atom.type == "RULE":
            fallback = _LEAF_COST if val in ctx.model.terms else _INF_COST
            return ctx.min_cost.get(val, fallback)
        return _LEAF_COST
    return _LEAF_COST


def _exp_min_cost(
    exp: Expansion,
    ctx: _CostContext,
    bindings: dict[str, Any] | None = None,
    tpl_depth: int = 0,
) -> _CostTuple:
    d_max = 0.0
    t_sum = 0.0
    for expr in exp.expressions:
        if not isinstance(expr, Expr):
            continue
        lo, _ = _parse_repeat_bounds(expr.operators, ctx.max_repeat)
        if lo == 0:
            continue
        atom_d, atom_t = _atom_min_cost(expr.atom, ctx, bindings, tpl_depth)
        if not math.isfinite(atom_d):
            return _INF_COST
        d_max = max(d_max, atom_d)
        t_sum += lo * atom_t
    return (d_max, t_sum)


def _compute_min_costs(model: _GrammarModel, max_repeat: int) -> dict[str, _CostTuple]:
    min_cost: dict[str, _CostTuple] = dict.fromkeys(model.rules, _INF_COST)
    ctx = _CostContext(model=model, min_cost=min_cost, max_repeat=max_repeat)
    non_template_rules = [r for r in model.rules if not model.rule_params.get(r)]
    max_iters = max(1, len(model.rules) + 2)
    for _ in range(max_iters):
        changed = False
        for r in non_template_rules:
            best = min(
                (_exp_min_cost(e, ctx) for e in model.rules[r]),
                default=_INF_COST,
            )
            if not math.isfinite(best[0]):
                continue
            cand = (1.0 + best[0], best[1])
            if cand < min_cost[r]:
                min_cost[r] = cand
                changed = True
        if not changed:
            break
    return min_cost


def _expansion_ignores_ws(exp: Expansion) -> bool:
    for expr in exp.expressions:
        atom = expr.atom
        if isinstance(atom, Token):
            val = str(atom)
            if atom.type == "TERMINAL" and val in _WS_NAMES:
                return True
            if atom.type == "STRING" and any(
                ch.isspace() for ch in _unescape_literal(val)
            ):
                return True
            if atom.type == "REGEXP" and any(
                tok in val for tok in (r"\s", " ", r"\t", r"\n")
            ):
                return True
    return False


def _collect_grammar_model(closure_docs: list[LarkDocument]) -> _GrammarModel:
    model = _GrammarModel()
    for doc in reversed(closure_docs):
        ast = doc._effective_ast()
        if ast is None:
            continue
        for stmt in ast.statements:
            _ingest_statement(model, stmt)
    return model


def _record_definition(
    store: dict[str, list[Expansion]],
    name: str,
    expansions: list[Expansion],
    *,
    is_override: bool,
    is_extend: bool,
) -> None:
    if is_override or name not in store:
        store[name] = list(expansions)
    elif is_extend:
        store[name].extend(expansions)


def _ingest_statement(model: _GrammarModel, stmt: Any) -> None:
    if isinstance(stmt, Declare):
        model.declared_terms.update(str(sym) for sym in stmt.symbols)
        return
    if isinstance(stmt, Ignore):
        if any(_expansion_ignores_ws(e) for e in stmt.expansions):
            model.ignores_whitespace = True
        return
    is_override = isinstance(stmt, Override)
    is_extend = isinstance(stmt, Extend)
    target = stmt.definition if (is_override or is_extend) else stmt
    if isinstance(target, Rule):
        name = str(target.name)
        model.rule_params[name] = [str(p) for p in target.parameters]
        _record_definition(
            model.rules,
            name,
            target.expansions,
            is_override=is_override,
            is_extend=is_extend,
        )
    elif isinstance(target, Term):
        _record_definition(
            model.terms,
            str(target.name),
            target.expansions,
            is_override=is_override,
            is_extend=is_extend,
        )


def _unescape_literal(raw: str) -> str:
    text = raw
    if text.endswith("i") and len(text) >= 3 and text[0] in {'"', "'"}:
        text = text[:-1]
    if len(text) >= 2 and text[0] == text[-1] and text[0] in {'"', "'"}:
        text = text[1:-1]
    try:
        return bytes(text, "utf-8").decode("unicode_escape")
    except UnicodeDecodeError:
        return text


def _strip_regex_delimiters(raw: str) -> str:
    if not raw.startswith("/"):
        return raw
    end = raw.rfind("/")
    if end <= 0:
        return raw[1:]
    return raw[1:end]


def _pick_fsm_char(symbol_set: frozenset[Any], rng: random.Random) -> str | None:
    chars = [c for c in symbol_set if isinstance(c, str) and len(c) == 1]
    if not chars:
        return None
    preferred = [c for c in chars if c.isalnum() or c == "_"]
    pool = preferred if preferred else chars
    return rng.choice(sorted(pool))


def _fsm_inverse_symbols(fsm: interegular.FSM) -> dict[Any, list[str]]:
    key_to_symbols: dict[Any, list[str]] = {}
    for sym, key in fsm.alphabet._symbol_mapping.items():
        if isinstance(sym, str) and len(sym) == 1:
            key_to_symbols.setdefault(key, []).append(sym)
    return key_to_symbols


def _fsm_candidates(
    fsm: interegular.FSM,
    state: Any,
    key_to_symbols: dict[Any, list[str]],
) -> list[tuple[Any, list[str]]]:
    transitions = fsm.map.get(state, {})
    return [
        (target, key_to_symbols[key])
        for key, target in transitions.items()
        if key in key_to_symbols
    ]


def _choose_fsm_step(
    candidates: list[tuple[Any, list[str]]],
    finals: set[Any] | frozenset[Any],
    has_chars: bool,
    rng: random.Random,
) -> tuple[Any, list[str]]:
    final_cands = [(t, s) for t, s in candidates if t in finals]
    if final_cands and has_chars and rng.random() < 0.7:
        return rng.choice(final_cands)
    return rng.choice(candidates)


def _walk_fsm(
    fsm: interegular.FSM,
    rng: random.Random,
    max_len: int = 8,
) -> str | None:
    """Walk an ``interegular`` FSM toward an accepting state."""
    current = fsm.initial
    if current in fsm.finals and rng.random() < 0.35:
        return ""
    chars: list[str] = []
    key_to_symbols = _fsm_inverse_symbols(fsm)

    for _ in range(max_len):
        candidates = _fsm_candidates(fsm, current, key_to_symbols)
        if not candidates:
            break
        target, syms = _choose_fsm_step(candidates, fsm.finals, bool(chars), rng)
        picked = _pick_fsm_char(frozenset(syms), rng)
        if picked is None:
            break
        chars.append(picked)
        current = target
        if current in fsm.finals and len(chars) >= 3:
            break
    if current in fsm.finals:
        return "".join(chars)
    sample = next(iter(fsm.strings()), None)
    return "".join(sample) if sample is not None else None


def _sample_regex(raw_regex: str, rng: random.Random, ascii_only: bool) -> str:
    body = _strip_regex_delimiters(raw_regex)
    try:
        base_fsm = interegular.parse_pattern(body).to_fsm()
    except (interegular.Unsupported, interegular.InvalidSyntax, ValueError, KeyError):
        return "x"

    for filter_fsm in _get_readability_fsms(ascii_only):
        try:
            candidate = base_fsm & filter_fsm
        except (TypeError, ValueError, KeyError, interegular.Unsupported):
            continue
        if not candidate.empty():
            sampled = _walk_fsm(candidate, rng)
            if sampled is not None:
                return sampled

    sampled = _walk_fsm(base_fsm, rng)
    return sampled if sampled is not None else "x"


def _apply_repeat_operator(
    text: str, lo: int, hi: int, max_repeat: int
) -> tuple[int, int]:
    if text == "?":
        return 0, hi
    if text == "*":
        return 0, max_repeat
    if text == "+":
        return lo, max_repeat
    match = _TILDE_RANGE_RE.fullmatch(text)
    if match:
        new_lo = int(match.group(1))
        new_hi = int(match.group(2)) if match.group(2) is not None else new_lo
        return new_lo, min(new_hi, max(new_lo, max_repeat))
    return lo, hi


def _parse_repeat_bounds(
    operators: list[Token] | None, max_repeat: int
) -> tuple[int, int]:
    if not operators:
        return 1, 1
    if len(operators) >= 2 and str(operators[0]).strip() == "~":
        nums = [int(str(op)) for op in operators[1:] if str(op).isdigit()]
        if len(nums) == 1:
            return nums[0], nums[0]
        if len(nums) >= 2:
            return nums[0], min(nums[1], max(nums[0], max_repeat))
    lo, hi = 1, 1
    for op in operators:
        lo, hi = _apply_repeat_operator(str(op).strip(), lo, hi, max_repeat)
    return lo, max(lo, hi)


def _exp_contains_declared(exp: Expansion, declared: set[str]) -> bool:
    for expr in exp.expressions:
        atom = expr.atom
        if (
            isinstance(atom, Token)
            and atom.type == "TERMINAL"
            and str(atom) in declared
        ):
            return True
    return False


class _SentenceSampler:
    def __init__(
        self,
        model: _GrammarModel,
        min_cost: dict[str, _CostTuple],
        opts: dict[str, Any],
    ) -> None:
        self.model = model
        self.min_cost = min_cost
        self.rng: random.Random = opts["rng"]
        self.max_depth = int(opts["depth"])
        self.max_repeat = int(opts["repeat"])
        self.cost_ctx = _CostContext(model, min_cost, self.max_repeat)
        self.convergence_factor = float(opts["conv"])
        self.ascii_only = bool(opts["ascii_only"])
        self.max_tokens = max(32, self.max_depth * 3)
        self.visits: dict[tuple[str, int], int] = {}
        self.active_counts: dict[str, int] = {}
        self.emitted_tokens = 0
        self.max_reached_depth = 0
        self.hit_unproductive: set[str] = set()

    def _should_terminate(self, depth: int, in_cycle: int) -> bool:
        return (
            depth >= self.max_depth
            or self.emitted_tokens >= self.max_tokens
            or in_cycle >= 2
        )

    def _is_fast_closing(self, depth: int) -> bool:
        return depth >= self.max_depth or self.emitted_tokens >= self.max_tokens

    def sample_rule(
        self,
        rule_name: str,
        depth: int,
        bindings: dict[str, Any] | None = None,
    ) -> list[str]:
        if bindings and rule_name in bindings:
            return self._sample_atom(bindings[rule_name], depth, bindings)
        self.max_reached_depth = max(self.max_reached_depth, depth)
        alts = self.model.rules.get(rule_name)
        if not alts:
            if rule_name in self.model.terms:
                self.emitted_tokens += 1
                return [self._sample_terminal(rule_name)]
            if rule_name in self.model.declared_terms:
                self.emitted_tokens += 1
                return [f"<{rule_name}>"]
            return []

        idx = self._choose_alternative(rule_name, alts, depth, bindings)
        if idx < 0:
            return []
        self.visits[(rule_name, idx)] = self.visits.get((rule_name, idx), 0) + 1
        self.active_counts[rule_name] = self.active_counts.get(rule_name, 0) + 1
        try:
            return self._sample_expansion(alts[idx], depth + 1, bindings)
        finally:
            remaining = self.active_counts.get(rule_name, 1) - 1
            if remaining > 0:
                self.active_counts[rule_name] = remaining
            else:
                self.active_counts.pop(rule_name, None)

    def _alt_weight(
        self,
        rule_name: str,
        idx: int,
        cost_pair: tuple[_CostTuple, _CostTuple],
        state: tuple[int, int],
    ) -> float:
        cost, best_cost = cost_pair
        depth, in_cycle = state
        w = self.convergence_factor ** self.visits.get((rule_name, idx), 0)
        if in_cycle > 0 and cost > best_cost:
            w *= self.convergence_factor ** (in_cycle * 4)
        over = depth + 1 + cost[0] - self.max_depth
        if over > 0:
            w *= 0.12 ** min(over, 12)
        return max(w, 1e-12)

    def _candidate_pool(
        self,
        alts: list[Expansion],
        bindings: dict[str, Any] | None,
    ) -> tuple[list[int], list[_CostTuple]]:
        non_decl = [
            i
            for i, e in enumerate(alts)
            if not _exp_contains_declared(e, self.model.declared_terms)
        ]
        pool = non_decl if non_decl else list(range(len(alts)))
        costs = [_exp_min_cost(alts[i], self.cost_ctx, bindings) for i in pool]
        return pool, costs

    def _choose_alternative(
        self,
        rule_name: str,
        alts: list[Expansion],
        depth: int,
        bindings: dict[str, Any] | None,
    ) -> int:
        pool, costs = self._candidate_pool(alts, bindings)
        best_cost = min(costs, default=_INF_COST)
        if not math.isfinite(best_cost[0]):
            self.hit_unproductive.add(rule_name)
            return -1
        if len(pool) == 1:
            return pool[0]
        in_cycle = self.active_counts.get(rule_name, 0)
        if self._should_terminate(depth, in_cycle):
            return self.rng.choice(
                [pool[k] for k, c in enumerate(costs) if c == best_cost]
            )
        finite = [(pool[k], c) for k, c in enumerate(costs) if math.isfinite(c[0])]
        weights = [
            self._alt_weight(rule_name, idx, (c, best_cost), (depth, in_cycle))
            for idx, c in finite
        ]
        return self.rng.choices([idx for idx, _ in finite], weights=weights, k=1)[0]

    def _sample_expansion(
        self,
        exp: Expansion,
        depth: int,
        bindings: dict[str, Any] | None,
    ) -> list[str]:
        tokens: list[str] = []
        fast = self._is_fast_closing(depth)
        for expr in exp.expressions:
            if not isinstance(expr, Expr):
                continue
            lo, hi = _parse_repeat_bounds(expr.operators, self.max_repeat)
            count = lo if fast else self.rng.randint(lo, hi)
            for _ in range(count):
                tokens.extend(self._sample_atom(expr.atom, depth, bindings))
        return tokens

    def _sample_atom(
        self,
        atom: Any,
        depth: int,
        bindings: dict[str, Any] | None,
    ) -> list[str]:
        fast = self._is_fast_closing(depth)
        if isinstance(atom, Maybe):
            if fast or self.rng.random() < 0.5:
                return []
            return self._sample_expansion(
                self.rng.choice(atom.expansions), depth + 1, bindings
            )
        if isinstance(atom, list):
            chosen = (
                min(
                    atom,
                    key=lambda e: _exp_min_cost(e, self.cost_ctx, bindings),
                )
                if fast
                else self.rng.choice(atom)
            )
            return self._sample_expansion(chosen, depth + 1, bindings)
        if isinstance(atom, TemplateUsage):
            return self._sample_template(atom, depth, bindings)
        if isinstance(atom, AstRange):
            self.emitted_tokens += 1
            return [self._sample_range(atom)]
        if isinstance(atom, Token):
            return self._sample_token(atom, depth, bindings)
        self.emitted_tokens += 1
        return [str(atom)]

    def _sample_template(
        self,
        usage: TemplateUsage,
        depth: int,
        outer_bindings: dict[str, Any] | None,
    ) -> list[str]:
        tpl_name = str(usage.rule)
        params = self.model.rule_params.get(tpl_name, [])
        new_bindings = dict(outer_bindings or {})
        for param, arg in zip(params, usage.arguments, strict=False):
            new_bindings[param] = arg
        return self.sample_rule(tpl_name, depth + 1, new_bindings)

    def _sample_range(self, ast_range: AstRange) -> str:
        s = _unescape_literal(ast_range.start)
        e = _unescape_literal(ast_range.end)
        if s and e and ord(s[0]) <= ord(e[0]):
            return chr(self.rng.randint(ord(s[0]), ord(e[0])))
        return s or "a"

    def _sample_token(
        self,
        tok: Token,
        depth: int,
        bindings: dict[str, Any] | None,
    ) -> list[str]:
        val = str(tok)
        if tok.type == "RULE":
            return self.sample_rule(val, depth, bindings)
        self.emitted_tokens += 1
        if tok.type == "TERMINAL":
            return [self._sample_terminal(val)]
        if tok.type == "STRING":
            return [_unescape_literal(val)]
        if tok.type == "REGEXP":
            return [_sample_regex(val, self.rng, self.ascii_only)]
        return [val]

    def _sample_terminal(self, term_name: str) -> str:
        if term_name in self.model.declared_terms:
            return f"<{term_name}>"
        alts = self.model.terms.get(term_name)
        if not alts:
            return f"<{term_name}>"
        chosen = self.rng.choice(alts)
        parts = self._sample_expansion(chosen, self.max_depth + 1, None)
        return "".join(parts)


def _compile_verifier(
    workspace_index: WorkspaceIndex,
    doc: LarkDocument,
    start_rule: str,
) -> Lark | None:
    normalized_source = _normalize_source_for_validation(doc)
    import_kwargs = _build_earley_kwargs(doc, workspace_index)
    try:
        return Lark(
            normalized_source,
            parser="earley",
            start=start_rule,
            **import_kwargs,
        )
    except (LarkError, ValueError, TypeError):
        return None


def _verify_text(
    verifier: Lark | None,
    text: str,
    start_rule: str,
) -> tuple[bool, str | None]:
    if verifier is None:
        return False, "Parser could not be compiled for verification."
    try:
        verifier.parse(text, start=start_rule)
    except (LarkError, KeyError) as exc:
        return False, str(exc)
    return True, None


def _clamp_params(
    count: int,
    max_depth: int,
    max_repeat: int,
    convergence_factor: float,
) -> tuple[int, int, int, float]:
    return (
        max(1, min(100, int(count))),
        max(1, min(60, int(max_depth))),
        max(1, min(10, int(max_repeat))),
        max(0.05, min(0.95, float(convergence_factor))),
    )


def _collect_sentences(
    model: _GrammarModel,
    min_cost: dict[str, _CostTuple],
    opts: dict[str, Any],
    verifier: Lark | None,
) -> tuple[list[dict[str, Any]], set[str]]:
    eff_count = int(opts["count"])
    eff_start = str(opts["start"])
    separator = str(opts["separator"])
    verify_parse = bool(opts["verify_parse"])
    include_invalid = bool(opts["include_invalid"])
    has_declared = bool(opts["has_declared"])
    seen: set[str] = set()
    sentences: list[dict[str, Any]] = []
    unproductive: set[str] = set()
    max_attempts = eff_count * 2 if has_declared else eff_count * 8
    for _ in range(max_attempts):
        if len(sentences) >= eff_count:
            break
        sampler = _SentenceSampler(model, min_cost, opts)
        tokens = sampler.sample_rule(eff_start, 0)
        unproductive.update(sampler.hit_unproductive)
        text = separator.join(t for t in tokens if t != "")
        if text in seen:
            continue
        seen.add(text)
        valid, err = (
            _verify_text(verifier, text, eff_start) if verify_parse else (True, None)
        )
        if verify_parse and not valid and not include_invalid and not has_declared:
            continue
        sentences.append(
            {
                "text": text,
                "tokenCount": len(tokens),
                "charLength": len(text),
                "depth": sampler.max_reached_depth,
                "valid": valid,
                "error": err,
            }
        )
    return sentences, unproductive


def _resolve_start_rules(
    workspace_index: WorkspaceIndex,
    doc: LarkDocument,
    start_rule: str | None,
) -> tuple[list[str], str | None]:
    declared_only = set(doc._get_unimplemented_declared_rules())
    available_starts = list(
        dict.fromkeys(
            d.name
            for d in doc._symbol_table.get_rule_definitions()
            if not d.children and d.name not in declared_only
        )
    )
    directives = parse_lint_directives(doc.lines)
    preferred_starts, _ = _select_start_rules(
        doc, directives, workspace_index.analysis_start_rules
    )
    eff_start = (
        start_rule
        if (start_rule and isinstance(start_rule, str))
        else (
            preferred_starts[0]
            if preferred_starts
            else (available_starts[0] if available_starts else None)
        )
    )
    return available_starts, eff_start


def _declared_warnings(model: _GrammarModel) -> list[str]:
    if not model.declared_terms:
        return []
    names = ", ".join(sorted(model.declared_terms))
    return [f"Grammar declares external terminal(s) without lexical body: {names}."]


def _build_sentences_response(
    uri: str,
    eff_start: str | None,
    available_starts: list[str],
    meta: dict[str, Any],
    sentences: list[dict[str, Any]],
) -> dict[str, Any]:
    return {
        "uri": uri,
        "ok": meta.get("ok", True),
        "error": meta.get("error"),
        "startRule": eff_start,
        "availableStartRules": available_starts,
        "seed": meta["seed"],
        "separator": meta["separator"],
        "hasDeclaredTerminals": meta["has_declared"],
        "warnings": meta["warnings"],
        "sentences": sentences,
    }


def _append_post_warnings(
    warnings: list[str],
    unproductive: set[str],
    found_count: int,
    requested_count: int,
) -> None:
    if unproductive:
        names = ", ".join(sorted(unproductive))
        warnings.append(
            f"Unproductive recursive rule(s) with no finite derivation: {names}."
        )
    if found_count < requested_count:
        warnings.append(
            f"Generated {found_count} unique sentence(s) out of "
            f"{requested_count} requested."
        )


def _run_sentence_generation(
    workspace_index: WorkspaceIndex,
    doc: LarkDocument,
    eff_start: str,
    available_starts: list[str],
    opts: dict[str, Any],
) -> dict[str, Any]:
    model = _collect_grammar_model(_compute_closure_docs(workspace_index, doc))
    if eff_start not in available_starts and eff_start in model.rules:
        available_starts.append(eff_start)
    sep = (
        opts["join_with"]
        if opts["join_with"] is not None
        else (" " if model.ignores_whitespace else "")
    )
    has_decl = bool(model.declared_terms)
    warnings = _declared_warnings(model)
    meta: dict[str, Any] = {
        "seed": opts["seed"],
        "separator": sep,
        "has_declared": has_decl,
        "warnings": warnings,
    }
    verifier = (
        _compile_verifier(workspace_index, doc, eff_start)
        if opts["verify_parse"]
        else None
    )
    run_opts = {**opts, "start": eff_start, "separator": sep, "has_declared": has_decl}
    min_cost = _compute_min_costs(model, int(opts["repeat"]))
    try:
        sentences, unproductive = _collect_sentences(
            model, min_cost, run_opts, verifier
        )
    except RecursionError:
        meta["ok"] = False
        meta["error"] = "Maximum recursion depth exceeded while sampling grammar."
        return _build_sentences_response(doc.uri, eff_start, available_starts, meta, [])
    _append_post_warnings(warnings, unproductive, len(sentences), int(opts["count"]))
    return _build_sentences_response(
        doc.uri, eff_start, available_starts, meta, sentences
    )


def generate_sample_sentences(
    workspace_index: WorkspaceIndex,
    doc: LarkDocument,
    *,
    start_rule: str | None = None,
    count: int = 10,
    max_depth: int = 15,
    max_repeat: int = 3,
    convergence_factor: float = 0.6,
    seed: int | None = None,
    join_with: str | None = None,
    ascii_only: bool = True,
    verify_parse: bool = True,
    include_invalid: bool = False,
) -> dict[str, Any]:
    """Generate deterministic sample input strings from a grammar rule."""
    eff_count, eff_depth, eff_repeat, eff_conv = _clamp_params(
        count, max_depth, max_repeat, convergence_factor
    )
    available_starts, eff_start = _resolve_start_rules(workspace_index, doc, start_rule)
    if eff_start is None:
        meta = {
            "ok": False,
            "error": "No start rule found in grammar.",
            "seed": seed,
            "separator": join_with or "",
            "has_declared": False,
            "warnings": [],
        }
        return _build_sentences_response(doc.uri, None, available_starts, meta, [])
    opts = {
        "count": eff_count,
        "depth": eff_depth,
        "repeat": eff_repeat,
        "conv": eff_conv,
        "seed": seed,
        "join_with": join_with,
        "rng": random.Random(seed),  # noqa: S311
        "ascii_only": ascii_only,
        "verify_parse": verify_parse,
        "include_invalid": include_invalid,
    }
    return _run_sentence_generation(
        workspace_index, doc, eff_start, available_starts, opts
    )
