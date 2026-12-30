"""Deterministic sample sentence generator for Lark grammars."""

from __future__ import annotations

import math
import random
import re
from collections import deque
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
_LEAF_COST: _CostTuple = (1.0, 0.0)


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
    return (best[0], 1.0 + best[1])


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
        atom_t, atom_d = _atom_min_cost(expr.atom, ctx, bindings, tpl_depth)
        if not math.isfinite(atom_t):
            return _INF_COST
        t_sum += lo * atom_t
        d_max = max(d_max, atom_d)
    return (t_sum, d_max)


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
            cand = (best[0], 1.0 + best[1])
            if cand < min_cost[r]:
                min_cost[r] = cand
                changed = True
        if not changed:
            break
    return min_cost


def _atom_touches_active(
    atom: Any,
    active_counts: dict[str, int],
    bindings: dict[str, Any] | None,
) -> bool:
    if isinstance(atom, Maybe):
        return any(
            _exp_touches_active(e, active_counts, bindings) for e in atom.expansions
        )
    if isinstance(atom, list):
        return any(_exp_touches_active(e, active_counts, bindings) for e in atom)
    if isinstance(atom, TemplateUsage):
        return active_counts.get(str(atom.rule), 0) > 0 or any(
            _atom_touches_active(arg, active_counts, bindings) for arg in atom.arguments
        )
    if isinstance(atom, Token):
        val = str(atom)
        if bindings and val in bindings:
            return _atom_touches_active(bindings[val], active_counts, bindings)
        if atom.type == "RULE":
            return active_counts.get(val, 0) > 0
    return False


def _exp_touches_active(
    exp: Expansion,
    active_counts: dict[str, int],
    bindings: dict[str, Any] | None = None,
) -> bool:
    return any(
        isinstance(expr, Expr)
        and _atom_touches_active(expr.atom, active_counts, bindings)
        for expr in exp.expressions
    )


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


def _term_has_regex(alts: list[Expansion]) -> bool:
    for exp in alts:
        for expr in exp.expressions:
            if not isinstance(expr, Expr):
                continue
            atom = expr.atom
            if isinstance(atom, AstRange):
                return True
            if isinstance(atom, Token) and atom.type == "REGEXP":
                return True
    return False


def _visit_increment(model: _GrammarModel, exp: Expansion) -> float:
    exprs = [e for e in exp.expressions if isinstance(e, Expr)]
    if len(exprs) != 1:
        return 1.0
    atom = exprs[0].atom
    if isinstance(atom, AstRange):
        return 0.2
    if isinstance(atom, Token):
        if atom.type == "REGEXP":
            return 0.2
        if atom.type == "TERMINAL":
            alts = model.terms.get(str(atom))
            if alts and _term_has_regex(alts):
                return 0.2
    return 1.0


def _filter_chars(chars: list[str], pred: Any) -> list[str]:
    return [c for c in chars if pred(c)]


def _is_ascii_lower(ch: str) -> bool:
    return "a" <= ch <= "z"


def _is_ascii_lower_or_digit_underscore(ch: str) -> bool:
    return "a" <= ch <= "z" or "0" <= ch <= "9" or ch == "_"


def _is_lower_or_digit_underscore(ch: str) -> bool:
    return ch.islower() or ch.isdigit() or ch == "_"


def _is_nonzero_digit(ch: str) -> bool:
    return "1" <= ch <= "9"


def _is_ascii_printable(ch: str) -> bool:
    return ch != "\\" and 0x20 <= ord(ch) <= 0x7E


def _readable_char_pool(syms: list[str], first_alnum: bool) -> list[str]:
    chars = [c for c in syms if isinstance(c, str) and len(c) == 1]
    if not chars:
        return []
    predicates = (
        (
            _is_ascii_lower_or_digit_underscore,
            _is_lower_or_digit_underscore,
            str.isalnum,
            _is_ascii_printable,
        )
        if first_alnum
        else (
            _is_ascii_lower,
            str.islower,
            _is_nonzero_digit,
            str.isalnum,
            _is_ascii_printable,
        )
    )
    for pred in predicates:
        matched = _filter_chars(chars, pred)
        if matched:
            return matched
    return chars


def _pick_fsm_char(
    symbol_set: frozenset[Any],
    rng: random.Random,
    *,
    first_alnum: bool = False,
) -> str | None:
    pool = _readable_char_pool(list(symbol_set), first_alnum)
    if not pool:
        return None
    return rng.choice(sorted(pool))


def _fsm_dist_to_final(fsm: interegular.FSM) -> dict[Any, int]:
    reverse: dict[Any, list[Any]] = {}
    for src, transitions in fsm.map.items():
        for dst in transitions.values():
            reverse.setdefault(dst, []).append(src)
    dist: dict[Any, int] = dict.fromkeys(fsm.finals, 0)
    queue: deque[Any] = deque(fsm.finals)
    while queue:
        node = queue.popleft()
        next_d = dist[node] + 1
        for prev in reverse.get(node, ()):
            if prev not in dist:
                dist[prev] = next_d
                queue.append(prev)
    return dist


def _fsm_inverse_symbols(fsm: interegular.FSM) -> dict[Any, list[str]]:
    key_to_symbols: dict[Any, list[str]] = {}
    for sym, key in fsm.alphabet._symbol_mapping.items():
        if isinstance(sym, str) and len(sym) == 1:
            key_to_symbols.setdefault(key, []).append(sym)
    return key_to_symbols


@dataclass
class _FsmWalkCtx:
    fsm: interegular.FSM
    key_to_symbols: dict[Any, list[str]]
    dist: dict[Any, int]
    rng: random.Random


def _fsm_viable_steps(
    ctx: _FsmWalkCtx,
    state: Any,
    rem: int,
) -> list[tuple[Any, list[str], int]]:
    out: list[tuple[Any, list[str], int]] = []
    for key, target in ctx.fsm.map.get(state, {}).items():
        if key not in ctx.key_to_symbols or target not in ctx.dist:
            continue
        if ctx.dist[target] <= rem:
            syms = ctx.key_to_symbols[key]
            out.append((target, syms, max(1, len(syms))))
    return out


def _choose_fsm_step(
    candidates: list[tuple[Any, list[str], int]],
    finals: set[Any] | frozenset[Any],
    alnum_count: int,
    rng: random.Random,
) -> tuple[Any, list[str]]:
    first_alnum = alnum_count > 0
    if alnum_count < 2:
        interior = [
            c
            for c in candidates
            if c[0] not in finals and any(ch.isalnum() for ch in c[1])
        ]
        if interior:
            candidates = interior
    weights = [
        max(1, len(_readable_char_pool(syms, first_alnum))) for _, syms, _ in candidates
    ]
    picked = rng.choices(candidates, weights=weights, k=1)[0]
    return picked[0], picked[1]


def _finish_fsm_path(
    ctx: _FsmWalkCtx,
    state: Any,
    chars: list[str],
) -> str | None:
    current = state
    while current not in ctx.fsm.finals:
        cur_d = ctx.dist.get(current)
        if cur_d is None:
            return None
        next_step = None
        for key, target in ctx.fsm.map.get(current, {}).items():
            if key in ctx.key_to_symbols and ctx.dist.get(target, cur_d + 1) < cur_d:
                next_step = (target, ctx.key_to_symbols[key])
                break
        if next_step is None:
            return None
        picked = _pick_fsm_char(
            frozenset(next_step[1]),
            ctx.rng,
            first_alnum=any(c.isalnum() for c in chars),
        )
        if picked is None:
            return None
        chars.append(picked)
        current = next_step[0]
    return "".join(chars)


def _walk_fsm_loop(
    ctx: _FsmWalkCtx,
    budget: int,
    target_len: int,
) -> tuple[Any, list[str]]:
    current = ctx.fsm.initial
    chars: list[str] = []
    alnum_count = 0
    for step in range(budget):
        cands = _fsm_viable_steps(ctx, current, budget - step - 1)
        if not cands:
            break
        target, syms = _choose_fsm_step(cands, ctx.fsm.finals, alnum_count, ctx.rng)
        picked = _pick_fsm_char(frozenset(syms), ctx.rng, first_alnum=alnum_count > 0)
        if picked is None:
            break
        chars.append(picked)
        alnum_count += int(picked.isalnum())
        current = target
        if current in ctx.fsm.finals and step + 1 >= target_len and alnum_count >= 2:
            break
    return current, chars


def _walk_fsm(
    fsm: interegular.FSM,
    rng: random.Random,
    max_len: int = 8,
) -> str | None:
    """Walk an ``interegular`` FSM toward an accepting state via reverse BFS."""
    dist = _fsm_dist_to_final(fsm)
    if fsm.initial not in dist:
        return None
    ctx = _FsmWalkCtx(fsm, _fsm_inverse_symbols(fsm), dist, rng)
    initial_cands = _fsm_viable_steps(ctx, fsm.initial, max_len)
    if dist[fsm.initial] == 0 and (not initial_cands or rng.random() < 0.15):
        return ""
    target_len = max(dist[fsm.initial], rng.randint(3, min(6, max_len)))
    budget = max(target_len, min(max_len, dist[fsm.initial] + 3))
    current, chars = _walk_fsm_loop(ctx, budget, target_len)
    if current in fsm.finals:
        return "".join(chars)
    return _finish_fsm_path(ctx, current, chars)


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
        self.visits: dict[tuple[str, int], float] = {}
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
        inc = _visit_increment(self.model, alts[idx])
        self.visits[(rule_name, idx)] = self.visits.get((rule_name, idx), 0.0) + inc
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
        state: tuple[int, float],
    ) -> float:
        cost, best_cost = cost_pair
        depth, tier_min_depth = state
        visits = min(self.visits.get((rule_name, idx), 0.0), 6.0)
        denom = (
            1.0
            + 0.25 * max(0.0, cost[0] - best_cost[0])
            + 0.85 * max(0.0, cost[1] - tier_min_depth)
        )
        w = (self.convergence_factor**visits) / denom
        over = depth + 1 + cost[1] - self.max_depth
        if over > 0:
            w *= 0.12 ** min(over, 12)
        return max(w, 1e-12)

    def _split_tiers(
        self,
        alts: list[Expansion],
        finite: list[tuple[int, _CostTuple]],
        best_cost: _CostTuple,
        bindings: dict[str, Any] | None,
    ) -> tuple[list[tuple[int, _CostTuple]], list[tuple[int, _CostTuple]]]:
        base_tier: list[tuple[int, _CostTuple]] = []
        expand_tier: list[tuple[int, _CostTuple]] = []
        for idx, cost in finite:
            is_min = cost == best_cost
            is_leaf_wrap = (
                cost[0] == best_cost[0]
                and cost[1] <= best_cost[1] + 1.0
                and not _exp_touches_active(alts[idx], self.active_counts, bindings)
            )
            if is_min or is_leaf_wrap:
                base_tier.append((idx, cost))
            else:
                expand_tier.append((idx, cost))
        return base_tier, expand_tier

    def _pick_from_tier(
        self,
        rule_name: str,
        tier: list[tuple[int, _CostTuple]],
        best_cost: _CostTuple,
        depth: int,
    ) -> int:
        tier_min_depth = min(c[1] for _, c in tier)
        weights = [
            self._alt_weight(rule_name, idx, (c, best_cost), (depth, tier_min_depth))
            for idx, c in tier
        ]
        return self.rng.choices([idx for idx, _ in tier], weights=weights, k=1)[0]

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
        finite = [(pool[k], c) for k, c in enumerate(costs) if math.isfinite(c[0])]
        base_tier, expand_tier = self._split_tiers(alts, finite, best_cost, bindings)
        in_cycle = self.active_counts.get(rule_name, 0)
        if self._should_terminate(depth, in_cycle):
            return self._pick_from_tier(rule_name, base_tier, best_cost, depth)
        chosen_tier = base_tier
        if base_tier and expand_tier:
            budget_ratio = min(1.0, self.emitted_tokens / max(1, self.max_tokens))
            base_prob = 0.55 if depth <= 2 else 0.18
            p_expand = base_prob * (1.0 - 0.65 * budget_ratio)
            if in_cycle > 0:
                p_expand *= self.convergence_factor ** (in_cycle * 3)
            if self.rng.random() < p_expand:
                chosen_tier = expand_tier
        elif not base_tier:
            chosen_tier = expand_tier
        return self._pick_from_tier(rule_name, chosen_tier, best_cost, depth)

    def _sample_repeat_count(self, lo: int, hi: int, depth: int) -> int:
        if lo >= hi or self._is_fast_closing(depth):
            return lo
        count = lo
        if count == 0:
            p_active = 0.40 if depth <= 2 else 0.22
            if self.rng.random() >= p_active:
                return 0
            count = 1
        while count < hi and self.rng.random() < 0.25:
            count += 1
        return count

    def _sample_expansion(
        self,
        exp: Expansion,
        depth: int,
        bindings: dict[str, Any] | None,
    ) -> list[str]:
        tokens: list[str] = []
        for expr in exp.expressions:
            if not isinstance(expr, Expr):
                continue
            lo, hi = _parse_repeat_bounds(expr.operators, self.max_repeat)
            count = self._sample_repeat_count(lo, hi, depth)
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
            p_active = 0.40 if depth <= 2 else 0.22
            if fast or self.rng.random() >= p_active:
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


_NO_SPACE_BEFORE = {",", ";", ")", "]", "}", "."}
_NO_SPACE_AFTER = {"(", "[", "{", ".", "$"}


def _is_lower_ident_token(tok: str) -> bool:
    return not tok.isupper() and (tok[-1:].isalnum() or tok.endswith("`"))


def _needs_space_between(prev: str, curr: str) -> bool:
    if curr in _NO_SPACE_BEFORE or prev in _NO_SPACE_AFTER:
        return False
    if curr == ":" and prev[:1] in {'"', "'"}:
        return False
    if not _is_lower_ident_token(prev):
        return True
    if curr in {"(", "["}:
        return False
    is_dot_index = curr.startswith(".") and curr[1:].isdigit()
    return not (is_dot_index and not prev.isdigit())


def _smart_join_tokens(tokens: list[str]) -> str:
    if not tokens:
        return ""
    parts = [tokens[0]]
    for tok in tokens[1:]:
        if _needs_space_between(parts[-1], tok):
            parts.append(" ")
        parts.append(tok)
    return "".join(parts)


def _join_and_verify(
    non_empty: list[str],
    opts: dict[str, Any],
    verifier: Lark | None,
) -> tuple[str, bool, str | None]:
    separator = str(opts["separator"])
    eff_start = str(opts["start"])
    verify_parse = bool(opts["verify_parse"])
    raw_text = separator.join(non_empty)
    use_smart = bool(opts.get("use_smart_join", False))
    text = _smart_join_tokens(non_empty) if use_smart else raw_text
    if not verify_parse:
        return text, True, None
    valid, err = _verify_text(verifier, text, eff_start)
    if not valid and use_smart and text != raw_text:
        raw_valid, raw_err = _verify_text(verifier, raw_text, eff_start)
        if raw_valid:
            return raw_text, raw_valid, raw_err
    return text, valid, err


def _collect_sentences(
    model: _GrammarModel,
    min_cost: dict[str, _CostTuple],
    opts: dict[str, Any],
    verifier: Lark | None,
) -> tuple[list[dict[str, Any]], set[str]]:
    eff_count = int(opts["count"])
    eff_start = str(opts["start"])
    verify_parse = bool(opts["verify_parse"])
    include_invalid = bool(opts["include_invalid"])
    has_declared = bool(opts["has_declared"])
    seen: set[str] = set()
    shared_visits: dict[tuple[str, int], float] = {}
    sentences: list[dict[str, Any]] = []
    unproductive: set[str] = set()
    max_attempts = eff_count * 2 if has_declared else eff_count * 8
    for _ in range(max_attempts):
        if len(sentences) >= eff_count:
            break
        sampler = _SentenceSampler(model, min_cost, opts)
        sampler.visits = dict(shared_visits)
        tokens = sampler.sample_rule(eff_start, 0)
        unproductive.update(sampler.hit_unproductive)
        non_empty = [t for t in tokens if t != ""]
        text, valid, err = _join_and_verify(non_empty, opts, verifier)
        if text in seen:
            continue
        if verify_parse and not valid and not include_invalid and not has_declared:
            continue
        seen.add(text)
        shared_visits = sampler.visits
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
    run_opts = {
        **opts,
        "start": eff_start,
        "separator": sep,
        "has_declared": has_decl,
        "use_smart_join": opts["join_with"] is None and model.ignores_whitespace,
    }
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
