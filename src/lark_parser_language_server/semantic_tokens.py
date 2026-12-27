"""Hybrid lexical + AST semantic token highlighting for Lark grammars."""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

from lark import Token
from lark.exceptions import LarkError
from lsprotocol.types import Range as LspRange
from lsprotocol.types import SemanticTokens, SemanticTokensLegend

from lark_parser_language_server.parser import PARSER
from lark_parser_language_server.symbol_table.flags import Directives, Modifiers
from lark_parser_language_server.symbol_table.symbol import (
    Position as SymbolPosition,
)
from lark_parser_language_server.symbol_table.symbol import (
    Range as SymbolRange,
)
from lark_parser_language_server.syntax_tree.nodes import (
    Ast,
    Declare,
    Expansion,
    Expr,
    Extend,
    Ignore,
    Import,
    Maybe,
    Override,
    Rule,
    Term,
)

if TYPE_CHECKING:
    from lark_parser_language_server.document import LarkDocument

TOKEN_TYPES: list[str] = [
    "function",  # 0: parser rules
    "class",  # 1: lexer terminals
    "parameter",  # 2: template parameters {x, y}
    "namespace",  # 3: %import module paths
    "property",  # 4: tree node aliases (-> alias_name)
    "keyword",  # 5: directives (%import, %ignore, %override, %extend, %declare)
    "operator",  # 6: rule modifiers (?, !, !?, ?!) & operators (->, .., ~, +, *, ?)
    "number",  # 7: explicit priorities (.2, .-1) & repeat bounds (~ 1..3)
]

TOKEN_MODIFIERS: list[str] = [
    "declaration",  # bit 0 (1)
    "definition",  # bit 1 (2)
    "readonly",  # bit 2 (4)
    "abstract",  # bit 3 (8)
    "modification",  # bit 4 (16)
    "defaultLibrary",  # bit 5 (32)
]

_TYPE_INDEX = {name: idx for idx, name in enumerate(TOKEN_TYPES)}
_MOD_BIT = {name: 1 << idx for idx, name in enumerate(TOKEN_MODIFIERS)}

STDLIB_MODULE_ROOTS = frozenset({"common", "unicode", "python", "lark"})

SEMANTIC_TOKENS_LEGEND = SemanticTokensLegend(
    token_types=TOKEN_TYPES,
    token_modifiers=TOKEN_MODIFIERS,
)

_KEYWORD_TOKEN_TYPES = frozenset(
    {"_IMPORT", "_IGNORE", "_OVERRIDE", "_EXTEND", "_DECLARE"}
)
_OPERATOR_TOKEN_TYPES = frozenset({"RULE_MODIFIERS", "_TO", "_DOTDOT", "TILDE", "OP"})


@dataclass(frozen=True)
class _SemanticEntry:
    line: int
    start_char: int
    length: int
    token_type: int
    token_modifiers: int


def _token_pos_0(token: Token) -> tuple[int, int]:
    """Return 0-based (line, column) for a Lark token."""
    return ((token.line or 1) - 1, (token.column or 1) - 1)


def _is_stdlib_import_path(path: str) -> bool:
    stripped = path.lstrip(".")
    if not stripped or path.startswith("."):
        return False
    root = stripped.split(".")[0]
    return root in STDLIB_MODULE_ROOTS


def _symbol_type_idx(token: Token) -> int:
    return _TYPE_INDEX["function"] if token.type == "RULE" else _TYPE_INDEX["class"]


def _collect_expansion_aliases(
    expansions: list[Expansion],
    token_roles: dict[tuple[int, int], tuple[int, int]],
) -> None:
    for expansion in expansions:
        if isinstance(expansion.alias, Token):
            token_roles[_token_pos_0(expansion.alias)] = (
                _TYPE_INDEX["property"],
                _MOD_BIT["declaration"],
            )
        for expr in expansion.expressions:
            _collect_expr_aliases(expr, token_roles)


def _collect_expr_aliases(
    expr: Expr,
    token_roles: dict[tuple[int, int], tuple[int, int]],
) -> None:
    atom = expr.atom
    if isinstance(atom, list):
        _collect_expansion_aliases(atom, token_roles)
    elif isinstance(atom, Maybe):
        _collect_expansion_aliases(atom.expansions, token_roles)


def _build_symbol_modifier_map(doc: LarkDocument) -> dict[str, int]:
    """Aggregate semantic modifier bitmasks across all definitions of each symbol."""
    result: dict[str, int] = {}
    for name, definitions in doc._symbol_table.definitions.items():
        mask = 0
        if name.startswith("_"):
            mask |= _MOD_BIT["readonly"]

        has_declared = False
        has_body = False
        for definition in definitions:
            if definition.directives & Directives.IMPORTED and isinstance(
                definition.ast_node, Import
            ):
                if _is_stdlib_import_path(definition.ast_node.path):
                    mask |= _MOD_BIT["defaultLibrary"]

            if definition.directives & Directives.DECLARED:
                has_declared = True
            else:
                if not (definition.directives & Directives.IMPORTED):
                    has_body = True

            if definition.directives & (Directives.OVERRIDED | Directives.EXTENDED):
                mask |= _MOD_BIT["modification"]

            if definition.modifiers & Modifiers.CONDITIONALLY_INLINED:
                mask |= _MOD_BIT["modification"]

        if has_declared and not has_body:
            mask |= _MOD_BIT["abstract"]

        result[name] = mask
    return result


def _index_declare_roles(
    stmt: Declare,
    token_roles: dict[tuple[int, int], tuple[int, int]],
) -> None:
    for sym in stmt.symbols:
        mods = _MOD_BIT["declaration"] | _MOD_BIT["abstract"]
        if str(sym).startswith("_"):
            mods |= _MOD_BIT["readonly"]
        token_roles[_token_pos_0(sym)] = (_symbol_type_idx(sym), mods)


def _index_import_roles(
    stmt: Import,
    token_roles: dict[tuple[int, int], tuple[int, int]],
) -> None:
    is_stdlib = _is_stdlib_import_path(stmt.path)
    ns_mods = _MOD_BIT["defaultLibrary"] if is_stdlib else 0
    for path_tok in stmt.path_tokens:
        token_roles[_token_pos_0(path_tok)] = (_TYPE_INDEX["namespace"], ns_mods)
    sym_mods = _MOD_BIT["declaration"] | ns_mods
    for sym in stmt.symbols:
        s_mods = sym_mods | (_MOD_BIT["readonly"] if str(sym).startswith("_") else 0)
        token_roles[_token_pos_0(sym)] = (_symbol_type_idx(sym), s_mods)
    if stmt.alias is not None:
        a_mods = sym_mods | (
            _MOD_BIT["readonly"] if str(stmt.alias).startswith("_") else 0
        )
        token_roles[_token_pos_0(stmt.alias)] = (_symbol_type_idx(stmt.alias), a_mods)


def _index_rule_or_term(
    node: Rule | Term,
    *,
    is_modified: bool,
    scope_meta_node: Rule | Term | Override | Extend,
    token_roles: dict[tuple[int, int], tuple[int, int]],
    param_scopes: list[tuple[SymbolRange, frozenset[str]]],
) -> None:
    base_mods = _MOD_BIT["declaration"] | _MOD_BIT["definition"]
    if str(node.name).startswith("_"):
        base_mods |= _MOD_BIT["readonly"]
    if is_modified or "?" in (node.modifiers or []):
        base_mods |= _MOD_BIT["modification"]

    token_roles[_token_pos_0(node.name)] = (_symbol_type_idx(node.name), base_mods)

    params = getattr(node, "parameters", None) or []
    if params:
        param_names = frozenset(str(p) for p in params)
        for param in params:
            p_mods = _MOD_BIT["declaration"]
            if str(param).startswith("_"):
                p_mods |= _MOD_BIT["readonly"]
            token_roles[_token_pos_0(param)] = (_TYPE_INDEX["parameter"], p_mods)
        param_scopes.append((SymbolRange.from_meta(scope_meta_node.meta), param_names))

    _collect_expansion_aliases(node.expansions, token_roles)


def _index_ast_roles(
    ast: Ast,
) -> tuple[
    dict[tuple[int, int], tuple[int, int]],
    list[tuple[SymbolRange, frozenset[str]]],
]:
    """Index exact token positions and local template-parameter scopes from the AST."""
    token_roles: dict[tuple[int, int], tuple[int, int]] = {}
    param_scopes: list[tuple[SymbolRange, frozenset[str]]] = []

    for stmt in ast.statements:
        if isinstance(stmt, (Rule, Term)):
            _index_rule_or_term(
                stmt,
                is_modified=False,
                scope_meta_node=stmt,
                token_roles=token_roles,
                param_scopes=param_scopes,
            )
        elif isinstance(stmt, (Override, Extend)):
            _index_rule_or_term(
                stmt.definition,
                is_modified=True,
                scope_meta_node=stmt,
                token_roles=token_roles,
                param_scopes=param_scopes,
            )
        elif isinstance(stmt, Declare):
            _index_declare_roles(stmt, token_roles)
        elif isinstance(stmt, Import):
            _index_import_roles(stmt, token_roles)
        elif isinstance(stmt, Ignore):
            _collect_expansion_aliases(stmt.expansions, token_roles)

    return token_roles, param_scopes


def _is_in_param_scope(
    name: str,
    line: int,
    col: int,
    param_scopes: list[tuple[SymbolRange, frozenset[str]]],
) -> bool:
    if not param_scopes:
        return False
    pos = SymbolPosition(line=line, column=col)
    for scope_range, param_names in param_scopes:
        if name in param_names and pos in scope_range:
            return True
    return False


def _lex_tokens_resilient(source: str) -> list[Token]:
    """Lex the full source, falling back to per-line lexing if an error occurs."""
    try:
        return list(PARSER.lex(source, dont_ignore=True))
    except LarkError:
        tokens: list[Token] = []
        for line_idx, line_text in enumerate(source.splitlines(), start=1):
            try:
                for tok in PARSER.lex(line_text, dont_ignore=True):
                    tokens.append(
                        Token(
                            tok.type,
                            tok.value,
                            start_pos=tok.start_pos,
                            line=line_idx,
                            column=tok.column,
                            end_line=line_idx,
                            end_column=tok.end_column,
                            end_pos=tok.end_pos,
                        )
                    )
            except LarkError:
                continue
        return tokens


def _in_requested_range(entry: _SemanticEntry, range_: LspRange | None) -> bool:
    if range_ is None:
        return True
    if entry.line < range_.start.line or entry.line > range_.end.line:
        return False
    entry_end = entry.start_char + entry.length
    if entry.line == range_.start.line and entry_end <= range_.start.character:
        return False
    if entry.line == range_.end.line and entry.start_char >= range_.end.character:
        return False
    return True


def _encode_entries(entries: list[_SemanticEntry]) -> list[int]:
    """Sort, deduplicate overlaps, and delta-encode semantic token entries."""
    sorted_entries = sorted(entries, key=lambda e: (e.line, e.start_char, -e.length))
    data: list[int] = []
    prev_line = 0
    prev_char = 0
    last_line = -1
    last_end = -1

    for entry in sorted_entries:
        if entry.length <= 0:
            continue
        if entry.line == last_line and entry.start_char < last_end:
            continue

        delta_line = entry.line - prev_line
        delta_start = (
            entry.start_char - prev_char if delta_line == 0 else entry.start_char
        )
        data.extend(
            [
                delta_line,
                delta_start,
                entry.length,
                entry.token_type,
                entry.token_modifiers,
            ]
        )
        prev_line = entry.line
        prev_char = entry.start_char
        last_line = entry.line
        last_end = entry.start_char + entry.length

    return data


def _entry_for_token(
    tok: Token,
    token_roles: dict[tuple[int, int], tuple[int, int]],
    param_scopes: list[tuple[SymbolRange, frozenset[str]]],
    symbol_modifiers: dict[str, int],
) -> _SemanticEntry | None:
    if "\n" in tok.value or "\r" in tok.value:
        return None
    line, col = _token_pos_0(tok)
    length = len(tok.value)
    if length <= 0:
        return None
    if tok.type in _KEYWORD_TOKEN_TYPES:
        return _SemanticEntry(line, col, length, _TYPE_INDEX["keyword"], 0)
    if tok.type in _OPERATOR_TOKEN_TYPES:
        return _SemanticEntry(line, col, length, _TYPE_INDEX["operator"], 0)
    if tok.type == "NUMBER":
        return _SemanticEntry(line, col, length, _TYPE_INDEX["number"], 0)
    if tok.type not in {"RULE", "TERMINAL"}:
        return None
    role = token_roles.get((line, col))
    if role is not None:
        type_idx, mod_mask = role
    elif _is_in_param_scope(tok.value, line, col, param_scopes):
        type_idx = _TYPE_INDEX["parameter"]
        mod_mask = _MOD_BIT["readonly"] if tok.value.startswith("_") else 0
    else:
        type_idx = _symbol_type_idx(tok)
        mod_mask = symbol_modifiers.get(
            tok.value,
            _MOD_BIT["readonly"] if tok.value.startswith("_") else 0,
        )
    return _SemanticEntry(line, col, length, type_idx, mod_mask)


def compute_semantic_tokens(
    doc: LarkDocument,
    range_: LspRange | None = None,
) -> SemanticTokens:
    """Compute LSP semantic tokens for a document or requested range."""
    if not doc.source:
        return SemanticTokens(data=[])

    token_roles: dict[tuple[int, int], tuple[int, int]] = {}
    param_scopes: list[tuple[SymbolRange, frozenset[str]]] = []
    symbol_modifiers = _build_symbol_modifier_map(doc)

    if doc._ast is not None:
        token_roles, param_scopes = _index_ast_roles(doc._ast)

    entries: list[_SemanticEntry] = []
    for tok in _lex_tokens_resilient(doc.source):
        entry = _entry_for_token(tok, token_roles, param_scopes, symbol_modifiers)
        if entry is not None and _in_requested_range(entry, range_):
            entries.append(entry)

    return SemanticTokens(data=_encode_entries(entries))
