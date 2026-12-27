"""Cached in-memory Lark parser/lexer runner for live playground previews."""

from __future__ import annotations

import hashlib
from collections import OrderedDict, deque
from concurrent.futures import ThreadPoolExecutor
from concurrent.futures import TimeoutError as FuturesTimeoutError
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from lark import Lark, Token, Tree
from lark.exceptions import (
    LarkError,
    UnexpectedCharacters,
    UnexpectedEOF,
    UnexpectedInput,
    UnexpectedToken,
)

from lark_parser_language_server.analysis.directives import parse_lint_directives
from lark_parser_language_server.analysis.lalr_analyzer import (
    _build_earley_kwargs,
    _normalize_source_for_validation,
    _select_start_rules,
    _unmangle_rule_name,
)
from lark_parser_language_server.symbol_table.symbol import Range as SymbolRange
from lark_parser_language_server.syntax_tree.nodes import (
    Expansion,
    Expr,
    Extend,
    Maybe,
    Override,
    Rule,
    Term,
)

if TYPE_CHECKING:
    from lark_parser_language_server.document import LarkDocument
    from lark_parser_language_server.workspace import WorkspaceIndex

_CACHE_MAXSIZE = 16
_MIN_TIMEOUT_MS = 100
_MAX_TIMEOUT_MS = 10000
_DEFAULT_TIMEOUT_MS = 2000
_MAX_TREE_NODES = 5000


@dataclass(frozen=True)
class _CacheKey:
    uri: str
    closure_sha256: str
    start_rule: str
    parser_mode: str
    lexer_mode: str
    ambiguity: str
    keep_all_tokens: bool
    maybe_placeholders: bool


@dataclass(frozen=True)
class _OriginInfo:
    uri: str
    range_dict: dict[str, dict[str, int]]
    origin_rule_name: str
    is_alias: bool


def _serialize_symbol_range(rng: SymbolRange) -> dict[str, dict[str, int]]:
    return {
        "start": {"line": rng.start.line, "character": rng.start.column},
        "end": {"line": rng.end.line, "character": rng.end.column},
    }


def _offset_to_line_col(text: str, offset: int) -> tuple[int, int]:
    clamped = max(0, min(offset, len(text)))
    line = text.count("\n", 0, clamped)
    last_nl = text.rfind("\n", 0, clamped)
    col = clamped if last_nl == -1 else clamped - last_nl - 1
    return line, col


def _line_col_to_offset(text: str, line_0: int, col_0: int) -> int:
    lines = text.splitlines(keepends=True)
    if not lines:
        return 0
    if line_0 >= len(lines):
        return len(text)
    return min(
        len(text), sum(len(ln) for ln in lines[: max(0, line_0)]) + max(0, col_0)
    )


def _compute_closure_docs(
    workspace_index: WorkspaceIndex,
    root_doc: LarkDocument,
) -> list[LarkDocument]:
    visited: dict[str, LarkDocument] = {root_doc.uri: root_doc}
    queue: deque[LarkDocument] = deque([root_doc])
    while queue:
        curr = queue.popleft()
        for imp in curr.get_document_imports():
            resolved_uri = imp.get("resolvedUri")
            if not isinstance(resolved_uri, str) or resolved_uri in visited:
                continue
            _, target_doc = workspace_index.resolve_import_module(curr, imp["path"])
            if target_doc is not None and target_doc.uri not in visited:
                visited[target_doc.uri] = target_doc
                queue.append(target_doc)
    return list(visited.values())


def _compute_closure_hash(
    closure_docs: list[LarkDocument],
    normalized_root_source: str,
) -> str:
    hasher = hashlib.sha256()
    hasher.update(normalized_root_source.encode("utf-8"))
    for doc in sorted(closure_docs[1:], key=lambda d: d.uri):
        hasher.update(b"\x00")
        hasher.update(doc.uri.encode("utf-8"))
        hasher.update(b"\x00")
        hasher.update(doc.source.replace("\r\n", "\n").encode("utf-8"))
    return hasher.hexdigest()


def _index_aliases_in_expansions(
    expansions: list[Expansion],
    doc_uri: str,
    owner_rule: str,
    index: dict[str, _OriginInfo],
) -> None:
    for exp in expansions:
        if exp.alias is not None:
            alias_name = str(exp.alias)
            index.setdefault(
                alias_name,
                _OriginInfo(
                    uri=doc_uri,
                    range_dict=_serialize_symbol_range(
                        SymbolRange.from_token(exp.alias)
                    ),
                    origin_rule_name=owner_rule,
                    is_alias=True,
                ),
            )
        for expr in exp.expressions:
            _index_aliases_in_expr(expr, doc_uri, owner_rule, index)


def _index_aliases_in_expr(
    expr: Expr,
    doc_uri: str,
    owner_rule: str,
    index: dict[str, _OriginInfo],
) -> None:
    atom = expr.atom
    if isinstance(atom, Maybe):
        _index_aliases_in_expansions(atom.expansions, doc_uri, owner_rule, index)
    elif isinstance(atom, list):
        _index_aliases_in_expansions(atom, doc_uri, owner_rule, index)


def _build_origin_index(closure_docs: list[LarkDocument]) -> dict[str, _OriginInfo]:
    index: dict[str, _OriginInfo] = {}
    for doc in closure_docs:
        ast = doc._effective_ast()
        if ast is None:
            continue
        for stmt in ast.statements:
            target: Rule | Term | None = None
            if isinstance(stmt, (Rule, Term)):
                target = stmt
            elif isinstance(stmt, (Override, Extend)):
                target = stmt.definition
            if target is None:
                continue
            name = str(target.name)
            index.setdefault(
                name,
                _OriginInfo(
                    uri=doc.uri,
                    range_dict=_serialize_symbol_range(
                        SymbolRange.from_token(target.name)
                    ),
                    origin_rule_name=name,
                    is_alias=False,
                ),
            )
            if isinstance(target, Rule):
                _index_aliases_in_expansions(target.expansions, doc.uri, name, index)
    return index


def _format_grammar_location(info: _OriginInfo | None) -> dict[str, Any] | None:
    if info is None:
        return None
    return {"uri": info.uri, "range": info.range_dict}


def _collect_tokens(
    lark_inst: Lark,
    input_text: str,
    origin_index: dict[str, _OriginInfo],
) -> list[dict[str, Any]]:
    tokens: list[dict[str, Any]] = []
    try:
        for tok in lark_inst.lex(input_text):
            start_line = (tok.line or 1) - 1
            start_col = (tok.column or 1) - 1
            end_line = (tok.end_line or tok.line or 1) - 1
            end_col = (
                (tok.end_column - 1)
                if tok.end_column is not None
                else start_col + len(tok)
            )
            start_off = tok.start_pos if tok.start_pos is not None else 0
            end_off = tok.end_pos if tok.end_pos is not None else start_off + len(tok)
            lookup = _unmangle_rule_name(tok.type)
            tokens.append(
                {
                    "type": tok.type,
                    "value": str(tok),
                    "range": {
                        "start": {"line": start_line, "character": start_col},
                        "end": {"line": end_line, "character": max(start_col, end_col)},
                    },
                    "startOffset": start_off,
                    "endOffset": end_off,
                    "grammarLocation": _format_grammar_location(
                        origin_index.get(lookup)
                    ),
                }
            )
    except LarkError:
        # Preserve all tokens yielded before the lexer error.
        pass
    return tokens


class _TreeSerializer:
    def __init__(
        self,
        origin_index: dict[str, _OriginInfo],
        max_nodes: int = _MAX_TREE_NODES,
    ) -> None:
        self.origin_index = origin_index
        self.max_nodes = max_nodes
        self.count = 0
        self.truncated = False

    def serialize(self, node: Any) -> dict[str, Any] | None:
        if self.count >= self.max_nodes:
            self.truncated = True
            return None
        node_id = f"n{self.count}"
        self.count += 1

        if node is None:
            return {"id": node_id, "kind": "none", "label": "∅"}
        if isinstance(node, Token):
            return self._serialize_token(node, node_id)
        if isinstance(node, Tree):
            return self._serialize_tree(node, node_id)
        return {"id": node_id, "kind": "token", "label": str(node), "value": str(node)}

    def _serialize_token(self, tok: Token, node_id: str) -> dict[str, Any]:
        start_line = (tok.line or 1) - 1
        start_col = (tok.column or 1) - 1
        end_line = (tok.end_line or tok.line or 1) - 1
        end_col = (
            (tok.end_column - 1) if tok.end_column is not None else start_col + len(tok)
        )
        start_off = tok.start_pos if tok.start_pos is not None else 0
        end_off = tok.end_pos if tok.end_pos is not None else start_off + len(tok)
        lookup = _unmangle_rule_name(tok.type)
        return {
            "id": node_id,
            "kind": "token",
            "label": tok.type,
            "type": tok.type,
            "value": str(tok),
            "range": {
                "start": {"line": start_line, "character": start_col},
                "end": {"line": end_line, "character": max(start_col, end_col)},
            },
            "startOffset": start_off,
            "endOffset": end_off,
            "grammarLocation": _format_grammar_location(self.origin_index.get(lookup)),
        }

    def _envelope_from_children(
        self, children: list[dict[str, Any]]
    ) -> tuple[dict[str, dict[str, int]] | None, int | None, int | None]:
        ranges = [c["range"] for c in children if c.get("range") is not None]
        starts = [
            c["startOffset"] for c in children if c.get("startOffset") is not None
        ]
        ends = [c["endOffset"] for c in children if c.get("endOffset") is not None]
        rng = (
            {"start": ranges[0]["start"], "end": ranges[-1]["end"]} if ranges else None
        )
        return rng, (min(starts) if starts else None), (max(ends) if ends else None)

    def _serialize_tree(self, tree: Tree[Any], node_id: str) -> dict[str, Any]:
        data_name = str(tree.data)
        children: list[dict[str, Any]] = []
        for child in tree.children:
            serialized = self.serialize(child)
            if serialized is not None:
                children.append(serialized)
            if self.truncated:
                break

        meta = getattr(tree, "meta", None)
        if meta is not None and not meta.empty:
            rng: dict[str, dict[str, int]] | None = {
                "start": {"line": meta.line - 1, "character": meta.column - 1},
                "end": {"line": meta.end_line - 1, "character": meta.end_column - 1},
            }
            start_off: int | None = meta.start_pos
            end_off: int | None = meta.end_pos
        else:
            rng, start_off, end_off = self._envelope_from_children(children)

        if data_name == "_ambig":
            return {
                "id": node_id,
                "kind": "ambig",
                "label": "_ambig",
                "ambiguityCount": len(tree.children),
                "range": rng,
                "startOffset": start_off,
                "endOffset": end_off,
                "children": children,
            }

        lookup = _unmangle_rule_name(data_name)
        info = self.origin_index.get(lookup)
        return {
            "id": node_id,
            "kind": "rule",
            "label": data_name,
            "ruleName": info.origin_rule_name if info is not None else lookup,
            "isAlias": info.is_alias if info is not None else False,
            "range": rng,
            "startOffset": start_off,
            "endOffset": end_off,
            "grammarLocation": _format_grammar_location(info),
            "children": children,
        }


def _safe_context(exc: UnexpectedInput, input_text: str) -> str:
    try:
        return exc.get_context(input_text)
    except Exception:
        return ""


def _serialize_parse_error(exc: Exception, input_text: str) -> dict[str, Any]:
    if isinstance(exc, UnexpectedEOF):
        line, col = _offset_to_line_col(input_text, len(input_text))
        return {
            "kind": "unexpected_eof",
            "message": str(exc),
            "line": line,
            "character": col,
            "offset": len(input_text),
            "length": 0,
            "expected": sorted(str(x) for x in (exc.expected or ())),
            "unexpected": "$END",
            "context": _safe_context(exc, input_text),
        }

    if isinstance(exc, UnexpectedToken):
        is_eof = getattr(exc.token, "type", None) == "$END"
        if is_eof:
            line, col = _offset_to_line_col(input_text, len(input_text))
            offset = len(input_text)
            length = 0
            kind = "unexpected_eof"
        else:
            line = max(0, (exc.line or 1) - 1)
            col = max(0, (exc.column or 1) - 1)
            offset = _line_col_to_offset(input_text, line, col)
            length = len(str(exc.token))
            kind = "unexpected_token"
        expected = sorted(str(x) for x in (exc.expected or ()))
        return {
            "kind": kind,
            "message": str(exc),
            "line": line,
            "character": col,
            "offset": offset,
            "length": length,
            "expected": expected,
            "unexpected": str(exc.token),
            "context": _safe_context(exc, input_text),
        }

    if isinstance(exc, UnexpectedCharacters):
        line = max(0, (exc.line or 1) - 1)
        col = max(0, (exc.column or 1) - 1)
        offset = (
            exc.pos_in_stream
            if exc.pos_in_stream is not None
            else _line_col_to_offset(input_text, line, col)
        )
        raw_expected = getattr(exc, "expected", None)
        if raw_expected is None:
            raw_expected = exc.allowed
        return {
            "kind": "unexpected_characters",
            "message": str(exc),
            "line": line,
            "character": col,
            "offset": offset,
            "length": 1,
            "expected": sorted(str(x) for x in (raw_expected or ())),
            "unexpected": exc.char,
            "context": _safe_context(exc, input_text),
        }

    return {
        "kind": "grammar_error",
        "message": str(exc),
        "line": 0,
        "character": 0,
        "offset": 0,
        "length": 0,
        "expected": [],
        "unexpected": None,
        "context": "",
    }


def _resolve_lexer(parser_mode: str, requested_lexer: str) -> str:
    if requested_lexer in {
        "auto",
        "basic",
        "contextual",
        "dynamic",
        "dynamic_complete",
    }:
        return requested_lexer
    return "contextual" if parser_mode == "lalr" else "auto"


class PlaygroundRunner:
    """Thread-isolated, LRU-cached Lark parser runner for in-memory buffers."""

    def __init__(self, max_cache_size: int = _CACHE_MAXSIZE) -> None:
        self._max_cache_size = max_cache_size
        self._cache: OrderedDict[_CacheKey, Lark] = OrderedDict()
        self._executor = ThreadPoolExecutor(max_workers=2)

    def _get_or_compile(
        self,
        key: _CacheKey,
        normalized_source: str,
        kwargs: dict[str, Any],
    ) -> tuple[Lark, bool]:
        cached = self._cache.get(key)
        if cached is not None:
            self._cache.move_to_end(key)
            return cached, True

        compile_kwargs: dict[str, Any] = {
            "parser": key.parser_mode,
            "lexer": key.lexer_mode,
            "start": key.start_rule,
            "keep_all_tokens": key.keep_all_tokens,
            "maybe_placeholders": key.maybe_placeholders,
            "propagate_positions": True,
            **kwargs,
        }
        if key.parser_mode != "lalr":
            compile_kwargs["ambiguity"] = key.ambiguity
        lark_inst = Lark(normalized_source, **compile_kwargs)
        self._cache[key] = lark_inst
        self._cache.move_to_end(key)
        while len(self._cache) > self._max_cache_size:
            self._cache.popitem(last=False)
        return lark_inst, False

    def run(
        self,
        workspace_index: WorkspaceIndex,
        doc: LarkDocument,
        *,
        input_text: str,
        start_rule: str | None = None,
        parser: str = "earley",
        lexer: str = "auto",
        ambiguity: str = "resolve",
        keep_all_tokens: bool = False,
        maybe_placeholders: bool = False,
        timeout_ms: int = _DEFAULT_TIMEOUT_MS,
    ) -> dict[str, Any]:
        """Compile ``doc`` from memory and parse ``input_text`` with timeout isolation."""
        parser_mode = parser if parser in {"earley", "lalr"} else "earley"
        warnings: list[str] = []
        effective_ambiguity = (
            ambiguity if ambiguity in {"resolve", "explicit", "forest"} else "resolve"
        )
        if parser_mode == "lalr" and effective_ambiguity == "explicit":
            effective_ambiguity = "resolve"
            warnings.append(
                "'explicit' ambiguity is only supported by the Earley parser; "
                "resolved automatically under LALR."
            )

        declared_only = set(doc._get_unimplemented_declared_rules())
        available_start_rules = list(
            dict.fromkeys(
                d.name
                for d in doc._symbol_table.get_rule_definitions()
                if not d.children and d.name not in declared_only
            )
        )
        if start_rule:
            effective_start = start_rule
        else:
            directives = parse_lint_directives(doc.lines)
            selected, _ = _select_start_rules(
                doc, directives, workspace_index.analysis_start_rules
            )
            effective_start = (
                selected[0]
                if selected
                else (available_start_rules[0] if available_start_rules else "start")
            )

        effective_lexer = _resolve_lexer(parser_mode, lexer)
        clamped_timeout = max(_MIN_TIMEOUT_MS, min(_MAX_TIMEOUT_MS, int(timeout_ms)))
        closure_docs = _compute_closure_docs(workspace_index, doc)
        normalized_source = _normalize_source_for_validation(doc)
        closure_hash = _compute_closure_hash(closure_docs, normalized_source)
        kwargs = _build_earley_kwargs(doc, workspace_index)
        origin_index = _build_origin_index(closure_docs)

        cache_key = _CacheKey(
            uri=doc.uri,
            closure_sha256=closure_hash,
            start_rule=effective_start,
            parser_mode=parser_mode,
            lexer_mode=effective_lexer,
            ambiguity=effective_ambiguity,
            keep_all_tokens=bool(keep_all_tokens),
            maybe_placeholders=bool(maybe_placeholders),
        )

        def _execute() -> dict[str, Any]:
            lark_inst, cache_hit = self._get_or_compile(
                cache_key, normalized_source, kwargs
            )
            tokens = _collect_tokens(lark_inst, input_text, origin_index)
            tree = lark_inst.parse(input_text, start=effective_start)
            serializer = _TreeSerializer(origin_index)
            serialized_tree = serializer.serialize(tree)
            return {
                "ok": True,
                "uri": doc.uri,
                "startRule": effective_start,
                "availableStartRules": available_start_rules,
                "parser": parser_mode,
                "lexer": effective_lexer,
                "ambiguity": effective_ambiguity,
                "cacheHit": cache_hit,
                "warnings": warnings,
                "tokens": tokens,
                "parseTree": serialized_tree,
                "prettyText": tree.pretty(),
                "treeTruncated": serializer.truncated,
                "error": None,
            }

        future = self._executor.submit(_execute)
        try:
            return future.result(timeout=clamped_timeout / 1000.0)
        except FuturesTimeoutError:
            future.cancel()
            return {
                "ok": False,
                "uri": doc.uri,
                "startRule": effective_start,
                "availableStartRules": available_start_rules,
                "parser": parser_mode,
                "lexer": effective_lexer,
                "ambiguity": effective_ambiguity,
                "cacheHit": False,
                "warnings": warnings,
                "tokens": [],
                "parseTree": None,
                "prettyText": None,
                "treeTruncated": False,
                "error": {
                    "kind": "timeout",
                    "message": f"Parsing timed out after {clamped_timeout} ms.",
                    "line": 0,
                    "character": 0,
                    "offset": 0,
                    "length": 0,
                    "expected": [],
                    "unexpected": None,
                    "context": "",
                },
            }
        except (LarkError, RecursionError, OSError, ValueError, KeyError) as exc:
            tokens_on_err: list[dict[str, Any]] = []
            cached = self._cache.get(cache_key)
            if cached is not None:
                tokens_on_err = _collect_tokens(cached, input_text, origin_index)
            return {
                "ok": False,
                "uri": doc.uri,
                "startRule": effective_start,
                "availableStartRules": available_start_rules,
                "parser": parser_mode,
                "lexer": effective_lexer,
                "ambiguity": effective_ambiguity,
                "cacheHit": cached is not None,
                "warnings": warnings,
                "tokens": tokens_on_err,
                "parseTree": None,
                "prettyText": None,
                "treeTruncated": False,
                "error": _serialize_parse_error(exc, input_text),
            }
