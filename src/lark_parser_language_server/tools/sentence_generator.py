"""Deterministic sample sentence generator for Lark grammars."""

from __future__ import annotations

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


@dataclass
class _GrammarModel:
    rules: dict[str, list[Expansion]] = field(default_factory=dict)
    rule_params: dict[str, list[str]] = field(default_factory=dict)
    terms: dict[str, list[Expansion]] = field(default_factory=dict)
    declared_terms: set[str] = field(default_factory=set)
    ignores_whitespace: bool = False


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


def _ingest_statement(model: _GrammarModel, stmt: Any) -> None:
    if isinstance(stmt, Declare):
        for sym in stmt.symbols:
            model.declared_terms.add(str(sym))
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
        if is_override or name not in model.rules:
            model.rules[name] = list(target.expansions)
        elif is_extend:
            model.rules[name].extend(target.expansions)
    elif isinstance(target, Term):
        name = str(target.name)
        if is_override or name not in model.terms:
            model.terms[name] = list(target.expansions)
        elif is_extend:
            model.terms[name].extend(target.expansions)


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
        transitions = fsm.map.get(current, {})
        candidates = [
            (target, key_to_symbols[key])
            for key, target in transitions.items()
            if key in key_to_symbols
        ]
        if not candidates:
            break
        final_cands = [(t, s) for t, s in candidates if t in fsm.finals]
        target, syms = (
            rng.choice(final_cands)
            if (final_cands and chars and rng.random() < 0.7)
            else rng.choice(candidates)
        )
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
        text = str(op).strip()
        if text == "?":
            lo = 0
        elif text == "*":
            lo, hi = 0, max_repeat
        elif text == "+":
            hi = max_repeat
        else:
            match = _TILDE_RANGE_RE.fullmatch(text)
            if match:
                lo = int(match.group(1))
                hi = int(match.group(2)) if match.group(2) is not None else lo
                hi = min(hi, max(lo, max_repeat))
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
        *,
        rng: random.Random,
        max_depth: int,
        max_repeat: int,
        convergence_factor: float,
        ascii_only: bool,
    ) -> None:
        self.model = model
        self.rng = rng
        self.max_depth = max_depth
        self.max_repeat = max_repeat
        self.convergence_factor = convergence_factor
        self.ascii_only = ascii_only
        self.visits: dict[tuple[str, int], int] = {}
        self.max_reached_depth = 0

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
                return [self._sample_terminal(rule_name)]
            if rule_name in self.model.declared_terms:
                return [f"<{rule_name}>"]
            return []

        idx = self._choose_alternative(rule_name, alts, depth)
        self.visits[(rule_name, idx)] = self.visits.get((rule_name, idx), 0) + 1
        return self._sample_expansion(alts[idx], depth + 1, bindings)

    def _choose_alternative(
        self,
        rule_name: str,
        alts: list[Expansion],
        depth: int,
    ) -> int:
        if len(alts) == 1:
            return 0
        non_decl = [
            i
            for i, e in enumerate(alts)
            if not _exp_contains_declared(e, self.model.declared_terms)
        ]
        pool = non_decl if non_decl else list(range(len(alts)))
        weights: list[float] = []
        for idx in pool:
            v = self.visits.get((rule_name, idx), 0)
            w = self.convergence_factor**v
            if depth >= self.max_depth and self._is_recursive(alts[idx]):
                w *= 1e-6
            weights.append(max(w, 1e-12))
        return self.rng.choices(pool, weights=weights, k=1)[0]

    def _is_recursive(self, exp: Expansion) -> bool:
        return any(
            isinstance(expr.atom, (Token, TemplateUsage))
            and (
                (isinstance(expr.atom, Token) and expr.atom.type == "RULE")
                or isinstance(expr.atom, TemplateUsage)
            )
            for expr in exp.expressions
        )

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
            count = lo if depth >= self.max_depth else self.rng.randint(lo, hi)
            for _ in range(count):
                tokens.extend(self._sample_atom(expr.atom, depth, bindings))
        return tokens

    def _sample_atom(
        self,
        atom: Any,
        depth: int,
        bindings: dict[str, Any] | None,
    ) -> list[str]:
        if isinstance(atom, Maybe):
            if depth >= self.max_depth or self.rng.random() < 0.5:
                return []
            return self._sample_expansion(
                self.rng.choice(atom.expansions), depth + 1, bindings
            )
        if isinstance(atom, list):
            return self._sample_expansion(self.rng.choice(atom), depth + 1, bindings)
        if isinstance(atom, TemplateUsage):
            return self._sample_template(atom, depth, bindings)
        if isinstance(atom, AstRange):
            return [self._sample_range(atom)]
        if isinstance(atom, Token):
            return self._sample_token(atom, depth, bindings)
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
    opts: dict[str, Any],
    verifier: Lark | None,
) -> list[dict[str, Any]]:
    eff_count = int(opts["count"])
    eff_start = str(opts["start"])
    separator = str(opts["separator"])
    verify_parse = bool(opts["verify_parse"])
    include_invalid = bool(opts["include_invalid"])
    has_declared = bool(opts["has_declared"])
    rng: random.Random = opts["rng"]
    seen: set[str] = set()
    sentences: list[dict[str, Any]] = []
    max_attempts = eff_count * 2 if has_declared else eff_count * 8
    for _ in range(max_attempts):
        if len(sentences) >= eff_count:
            break
        sampler = _SentenceSampler(
            model,
            rng=rng,
            max_depth=int(opts["depth"]),
            max_repeat=int(opts["repeat"]),
            convergence_factor=float(opts["conv"]),
            ascii_only=bool(opts["ascii_only"]),
        )
        tokens = sampler.sample_rule(eff_start, 0)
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
    return sentences


def _empty_sentences_response(
    uri: str, available_starts: list[str], seed: int | None, join_with: str | None
) -> dict[str, Any]:
    return {
        "uri": uri,
        "ok": False,
        "error": "No start rule found in grammar.",
        "startRule": None,
        "availableStartRules": available_starts,
        "seed": seed,
        "separator": join_with or "",
        "hasDeclaredTerminals": False,
        "warnings": [],
        "sentences": [],
    }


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
    directives = parse_lint_directives(doc.source.splitlines())
    starts, _ = _select_start_rules(
        doc, directives, workspace_index.analysis_start_rules
    )
    eff_start = (
        start_rule
        if (start_rule and isinstance(start_rule, str))
        else (starts[0] if starts else None)
    )
    if eff_start is None:
        return _empty_sentences_response(doc.uri, starts, seed, join_with)
    model = _collect_grammar_model(_compute_closure_docs(workspace_index, doc))
    sep = (
        join_with
        if join_with is not None
        else (" " if model.ignores_whitespace else "")
    )
    has_decl = bool(model.declared_terms)
    warnings = (
        [
            "Grammar declares external terminal(s) without lexical body: "
            f"{', '.join(sorted(model.declared_terms))}."
        ]
        if has_decl
        else []
    )
    verifier = (
        _compile_verifier(workspace_index, doc, eff_start) if verify_parse else None
    )
    opts = {
        "count": eff_count,
        "start": eff_start,
        "depth": eff_depth,
        "repeat": eff_repeat,
        "conv": eff_conv,
        "separator": sep,
        "rng": random.Random(seed),  # noqa: S311
        "ascii_only": ascii_only,
        "verify_parse": verify_parse,
        "include_invalid": include_invalid,
        "has_declared": has_decl,
    }
    sentences = _collect_sentences(model, opts, verifier)
    if len(sentences) < eff_count:
        warnings.append(
            f"Generated {len(sentences)} unique sentence(s) out of {eff_count} requested."
        )
    return {
        "uri": doc.uri,
        "ok": True,
        "error": None,
        "startRule": eff_start,
        "availableStartRules": starts,
        "seed": seed,
        "separator": sep,
        "hasDeclaredTerminals": has_decl,
        "warnings": warnings,
        "sentences": sentences,
    }
