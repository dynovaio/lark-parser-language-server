"""Safe, multi-file LSP Rename (``prepareRename`` and ``rename``) for Lark grammars."""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import TYPE_CHECKING, Literal

from lark import Token
from lsprotocol.types import (
    PrepareRenameResult_Type1,
    TextEdit,
    WorkspaceEdit,
)
from lsprotocol.types import Range as LspRange
from pygls.exceptions import JsonRpcInvalidParams

from lark_parser_language_server.symbol_table.flags import Directives, Kind
from lark_parser_language_server.symbol_table.symbol import Definition
from lark_parser_language_server.symbol_table.symbol import Position as SymbolPosition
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
    Term,
)

if TYPE_CHECKING:
    from lark_parser_language_server.document import LarkDocument
    from lark_parser_language_server.workspace import WorkspaceIndex

_VALID_RULE_RE = re.compile(r"^_?[a-z][_a-z0-9]*$")
_VALID_TERM_RE = re.compile(r"^_?[A-Z][_A-Z0-9]*$")


@dataclass(frozen=True)
class _RenameTarget:
    category: Literal["param", "alias", "stdlib_alias", "symbol"]
    name: str
    kind: Kind
    selection_range: LspRange
    owner_def: Definition | None = None
    origin_doc: LarkDocument | None = None
    origin_def: Definition | None = None
    stdlib_module: str | None = None


def _validate_identifier(name: str, kind: Kind, *, label: str = "") -> None:
    if not name or not name.strip():
        raise JsonRpcInvalidParams(message="New name cannot be empty.")
    if kind == Kind.RULE:
        if not _VALID_RULE_RE.match(name):
            prefix = f"Invalid {label} " if label else "Invalid rule name "
            raise JsonRpcInvalidParams(
                message=(
                    f"{prefix}'{name}': Lark rules must start with a lowercase "
                    "letter (uppercase identifiers are lexer terminals)."
                )
            )
    else:
        if not _VALID_TERM_RE.match(name):
            prefix = f"Invalid {label} " if label else "Invalid terminal name "
            raise JsonRpcInvalidParams(
                message=(
                    f"{prefix}'{name}': Lark terminals must start with an uppercase "
                    "letter (lowercase identifiers are parser rules)."
                )
            )


def _find_alias_in_expansions(
    expansions: list[Expansion],
    cursor: SymbolPosition,
) -> Token | None:
    for expansion in expansions:
        if isinstance(expansion.alias, Token):
            alias_rng = SymbolRange.from_token(expansion.alias)
            if cursor in alias_rng:
                return expansion.alias
        for expr in expansion.expressions:
            found = _find_alias_in_expr(expr, cursor)
            if found is not None:
                return found
    return None


def _find_alias_in_expr(expr: Expr, cursor: SymbolPosition) -> Token | None:
    atom = expr.atom
    if isinstance(atom, list):
        return _find_alias_in_expansions(atom, cursor)
    if isinstance(atom, Maybe):
        return _find_alias_in_expansions(atom.expansions, cursor)
    return None


def _collect_matching_aliases(
    expansions: list[Expansion],
    target_name: str,
    out: list[Token],
) -> None:
    for expansion in expansions:
        if isinstance(expansion.alias, Token) and str(expansion.alias) == target_name:
            out.append(expansion.alias)
        for expr in expansion.expressions:
            atom = expr.atom
            if isinstance(atom, list):
                _collect_matching_aliases(atom, target_name, out)
            elif isinstance(atom, Maybe):
                _collect_matching_aliases(atom.expansions, target_name, out)


def _find_alias_target(
    doc: LarkDocument,
    line: int,
    column: int,
) -> tuple[Token, Rule | Term | Ignore] | None:
    if doc._ast is None:
        return None
    cursor = SymbolPosition(line=line, column=column)
    for stmt in doc._ast.statements:
        if isinstance(stmt, (Rule, Term)):
            tok = _find_alias_in_expansions(stmt.expansions, cursor)
            if tok is not None:
                return (tok, stmt)
        elif isinstance(stmt, (Override, Extend)):
            tok = _find_alias_in_expansions(stmt.definition.expansions, cursor)
            if tok is not None:
                return (tok, stmt.definition)
        elif isinstance(stmt, Ignore):
            tok = _find_alias_in_expansions(stmt.expansions, cursor)
            if tok is not None:
                return (tok, stmt)
    return None


def _is_stdlib_doc(workspace_index: WorkspaceIndex, doc: LarkDocument) -> bool:
    src_path = getattr(doc, "_source_path", None)
    if src_path is None:
        return False
    from lark_parser_language_server.workspace import STDLIB_GRAMMARS_DIR

    try:
        src_path.resolve().relative_to(STDLIB_GRAMMARS_DIR.resolve())
        return True
    except ValueError:
        return False


def _edit_key(edit: TextEdit) -> tuple[int, int, int, int, str]:
    return (
        edit.range.start.line,
        edit.range.start.character,
        edit.range.end.line,
        edit.range.end.character,
        edit.new_text,
    )


def _add_edit(
    changes: dict[str, list[TextEdit]],
    uri: str,
    lsp_range: LspRange,
    new_text: str,
) -> None:
    bucket = changes.setdefault(uri, [])
    edit = TextEdit(range=lsp_range, new_text=new_text)
    if all(_edit_key(existing) != _edit_key(edit) for existing in bucket):
        bucket.append(edit)


def _identify_rename_target(
    workspace_index: WorkspaceIndex,
    doc: LarkDocument,
    line: int,
    column: int,
) -> _RenameTarget | None:
    cursor = SymbolPosition(line=line, column=column)

    # Reject renaming module path segments in `%import`
    if doc.get_import_path_at_position(line, column) is not None:
        raise JsonRpcInvalidParams(
            message="Renaming import module paths is not supported."
        )

    # Case 2: Tree node alias (`-> node_name`)
    alias_hit = _find_alias_target(doc, line, column)
    if alias_hit is not None:
        alias_tok, _ = alias_hit
        return _RenameTarget(
            category="alias",
            name=str(alias_tok),
            kind=Kind.RULE,
            selection_range=SymbolRange.from_token(alias_tok).to_lsp_range(),
        )

    symbol_info = doc.get_symbol_at_position(line, column)
    if symbol_info is None:
        return None
    symbol_name, start_col, end_col = symbol_info
    fallback_range = SymbolRange(
        start=SymbolPosition(line=line, column=start_col),
        end=SymbolPosition(line=line, column=end_col),
    ).to_lsp_range()

    # Case 1: Template parameter `{x}` (local to owning rule/term)
    for definitions in doc._symbol_table.definitions.values():
        for definition in definitions:
            if definition.directives & Directives.IMPORTED:
                continue
            children = definition.children or {}
            if symbol_name in children and cursor in definition.range:
                param_def = children[symbol_name][0]
                return _RenameTarget(
                    category="param",
                    name=symbol_name,
                    kind=param_def.kind,
                    selection_range=fallback_range,
                    owner_def=definition,
                )

    # Case 3 & 4: Global/imported symbol
    local_defs = doc._symbol_table.definitions.get(symbol_name) or []
    is_local_import_alias = any(
        bool(d.directives & Directives.IMPORTED)
        and isinstance(d.ast_node, Import)
        and d.ast_node.alias is not None
        and str(d.ast_node.alias) == symbol_name
        and str(d.ast_node.symbols[0]) != symbol_name
        for d in local_defs
    )

    origin = workspace_index.resolve_symbol_origin(
        doc,
        symbol_name,
        prefer_imported=is_local_import_alias,
    )
    if origin is None:
        return None

    origin_doc, origin_def = origin
    if _is_stdlib_doc(workspace_index, origin_doc):
        if is_local_import_alias:
            return _RenameTarget(
                category="stdlib_alias",
                name=symbol_name,
                kind=origin_def.kind,
                selection_range=fallback_range,
                origin_doc=origin_doc,
                origin_def=origin_def,
            )
        module_name = (
            origin_doc._source_path.name
            if origin_doc._source_path is not None
            else origin_doc.uri
        )
        raise JsonRpcInvalidParams(
            message=(
                f"Cannot rename standard library symbol '{symbol_name}' from "
                f"'{module_name}'. Alias it with '->' first to use a custom local name."
            )
        )

    return _RenameTarget(
        category="symbol",
        name=origin_def.name,
        kind=origin_def.kind,
        selection_range=fallback_range,
        origin_doc=origin_doc,
        origin_def=origin_def,
    )


def prepare_rename(
    workspace_index: WorkspaceIndex,
    doc: LarkDocument,
    line: int,
    column: int,
) -> PrepareRenameResult_Type1 | None:
    """Validate whether the symbol at ``(line, column)`` can be renamed."""
    target = _identify_rename_target(workspace_index, doc, line, column)
    if target is None:
        return None
    return PrepareRenameResult_Type1(
        range=target.selection_range,
        placeholder=target.name,
    )


def _rename_template_param(
    doc: LarkDocument,
    target: _RenameTarget,
    new_name: str,
) -> WorkspaceEdit:
    _validate_identifier(new_name, target.kind, label="template parameter name")
    owner = target.owner_def
    if owner is None:
        return WorkspaceEdit(changes={})

    if new_name != target.name:
        if new_name in (owner.children or {}):
            raise JsonRpcInvalidParams(
                message=f"Template parameter '{new_name}' already exists in '{owner.name}'."
            )
        if new_name in doc._symbol_table.definitions:
            raise JsonRpcInvalidParams(
                message=(
                    f"Template parameter '{new_name}' would shadow existing symbol "
                    f"'{new_name}'."
                )
            )

    changes: dict[str, list[TextEdit]] = {}
    for param_def in (owner.children or {}).get(target.name, []):
        _add_edit(changes, doc.uri, param_def.selection_range.to_lsp_range(), new_name)

    for ref in doc._symbol_table.references.get(target.name, []):
        if ref.range in owner.range:
            _add_edit(changes, doc.uri, ref.range.to_lsp_range(), new_name)

    return WorkspaceEdit(changes=changes)


def _rename_tree_alias(
    doc: LarkDocument,
    line: int,
    column: int,
    target: _RenameTarget,
    new_name: str,
) -> WorkspaceEdit:
    _validate_identifier(new_name, Kind.RULE, label="alias name")
    alias_hit = _find_alias_target(doc, line, column)
    if alias_hit is None:
        return WorkspaceEdit(changes={})

    _, container = alias_hit
    tokens: list[Token] = []
    _collect_matching_aliases(container.expansions, target.name, tokens)

    changes: dict[str, list[TextEdit]] = {}
    for tok in tokens:
        _add_edit(
            changes, doc.uri, SymbolRange.from_token(tok).to_lsp_range(), new_name
        )
    return WorkspaceEdit(changes=changes)


def _rename_local_stdlib_alias(
    doc: LarkDocument,
    target: _RenameTarget,
    new_name: str,
) -> WorkspaceEdit:
    _validate_identifier(new_name, target.kind)
    if new_name != target.name and new_name in doc._symbol_table.definitions:
        raise JsonRpcInvalidParams(
            message=f"Symbol '{new_name}' is already defined in this file."
        )

    changes: dict[str, list[TextEdit]] = {}
    for definition in doc._symbol_table.definitions.get(target.name, []):
        if definition.directives & Directives.IMPORTED and isinstance(
            definition.ast_node, Import
        ):
            if definition.ast_node.alias is not None:
                _add_edit(
                    changes,
                    doc.uri,
                    SymbolRange.from_token(definition.ast_node.alias).to_lsp_range(),
                    new_name,
                )
        elif definition.directives & (Directives.OVERRIDED | Directives.EXTENDED):
            _add_edit(
                changes,
                doc.uri,
                definition.selection_range.to_lsp_range(),
                new_name,
            )

    for ref in doc._symbol_table.references.get(target.name, []):
        _add_edit(changes, doc.uri, ref.range.to_lsp_range(), new_name)

    return WorkspaceEdit(changes=changes)


def _check_rename_collisions(
    workspace_index: WorkspaceIndex,
    known_docs: list[LarkDocument],
    origin_doc: LarkDocument,
    origin_name: str,
    new_name: str,
) -> None:
    """Raise ``JsonRpcInvalidParams`` if ``new_name`` collides in any importer."""
    if new_name == origin_name:
        return
    if new_name in origin_doc._symbol_table.definitions:
        raise JsonRpcInvalidParams(
            message=f"Symbol '{new_name}' is already defined in '{origin_doc.uri}'."
        )
    for candidate_doc in known_docs:
        pairs = workspace_index._local_names_for_origin(
            candidate_doc, origin_doc, origin_name
        )
        for local_name, is_aliased in pairs:
            if (
                not is_aliased
                and local_name == origin_name
                and new_name in candidate_doc._symbol_table.definitions
            ):
                raise JsonRpcInvalidParams(
                    message=(
                        f"Renaming '{origin_name}' to '{new_name}' collides with "
                        f"an existing symbol in '{candidate_doc.uri}'."
                    )
                )


def _collect_doc_rename_edits(
    changes: dict[str, list[TextEdit]],
    candidate_doc: LarkDocument,
    origin_doc: LarkDocument,
    origin_def: Definition,
    origin_name: str,
    local_name: str,
    is_aliased: bool,
    new_name: str,
) -> None:
    """Collect import, definition, and reference edits for one local binding."""
    same_name = not is_aliased and local_name == origin_name
    for definition in candidate_doc._symbol_table.definitions.get(local_name, []):
        if candidate_doc.uri == origin_doc.uri and definition is origin_def:
            continue
        if definition.directives & Directives.IMPORTED:
            imp_node = definition.ast_node
            if isinstance(imp_node, Import):
                for sym_tok in imp_node.symbols:
                    if str(sym_tok) == origin_name:
                        _add_edit(
                            changes,
                            candidate_doc.uri,
                            SymbolRange.from_token(sym_tok).to_lsp_range(),
                            new_name,
                        )
        elif same_name and (
            definition.directives
            & (Directives.OVERRIDED | Directives.EXTENDED | Directives.DECLARED)
        ):
            _add_edit(
                changes,
                candidate_doc.uri,
                definition.selection_range.to_lsp_range(),
                new_name,
            )

    if same_name:
        for ref in candidate_doc._symbol_table.references.get(local_name, []):
            _add_edit(
                changes,
                candidate_doc.uri,
                ref.range.to_lsp_range(),
                new_name,
            )


def rename_symbol(
    workspace_index: WorkspaceIndex,
    doc: LarkDocument,
    line: int,
    column: int,
    new_name: str,
) -> WorkspaceEdit:
    """Compute a validated single- or multi-file ``WorkspaceEdit`` for renaming."""
    target = _identify_rename_target(workspace_index, doc, line, column)
    if target is None:
        return WorkspaceEdit(changes={})

    if target.category == "param":
        return _rename_template_param(doc, target, new_name)
    if target.category == "alias":
        return _rename_tree_alias(doc, line, column, target, new_name)
    if target.category == "stdlib_alias":
        return _rename_local_stdlib_alias(doc, target, new_name)

    # Case 4: Project rule or terminal across workspace import graph
    _validate_identifier(new_name, target.kind)
    origin_doc = target.origin_doc
    origin_def = target.origin_def
    if origin_doc is None or origin_def is None:
        return WorkspaceEdit(changes={})

    origin_name = origin_def.name
    known_docs = workspace_index.get_all_known_documents()
    if all(d.uri != origin_doc.uri for d in known_docs):
        known_docs.append(origin_doc)

    _check_rename_collisions(
        workspace_index, known_docs, origin_doc, origin_name, new_name
    )

    changes: dict[str, list[TextEdit]] = {}
    _add_edit(
        changes,
        origin_doc.uri,
        origin_def.selection_range.to_lsp_range(),
        new_name,
    )

    for candidate_doc in known_docs:
        pairs = workspace_index._local_names_for_origin(
            candidate_doc, origin_doc, origin_name
        )
        for local_name, is_aliased in pairs:
            _collect_doc_rename_edits(
                changes,
                candidate_doc,
                origin_doc,
                origin_def,
                origin_name,
                local_name,
                is_aliased,
                new_name,
            )

    # Sort edits bottom-to-top per file for safe application
    for uri in changes:
        changes[uri].sort(
            key=lambda e: (e.range.start.line, e.range.start.character),
            reverse=True,
        )

    return WorkspaceEdit(changes=changes)
