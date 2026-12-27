"""AST-based refactorings for Lark grammar documents."""

from __future__ import annotations

import re
from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING, Any

from lark import Token
from lark_parser_formatter import FormatterConfig, FormatterError, format_fragment
from lsprotocol.types import (
    AnnotatedTextEdit,
    CreateFile,
    CreateFileOptions,
    OptionalVersionedTextDocumentIdentifier,
    Position,
    Range,
    TextDocumentEdit,
    TextEdit,
    WorkspaceEdit,
)
from pygls.exceptions import JsonRpcInvalidParams

from lark_parser_language_server.formatting import (
    infer_document_colon_column,
    resolve_formatter_config,
)
from lark_parser_language_server.parser import PARSER
from lark_parser_language_server.symbol_table.flags import Directives, Kind
from lark_parser_language_server.symbol_table.symbol import (
    Position as SymbolPosition,
)
from lark_parser_language_server.symbol_table.symbol import (
    Range as SymbolRange,
)
from lark_parser_language_server.syntax_tree.nodes import (
    Expansion,
    Expr,
    Extend,
    Import,
    Maybe,
    Override,
    Rule,
    TemplateUsage,
    Term,
)
from lark_parser_language_server.workspace import uri_to_path

if TYPE_CHECKING:
    from lark_parser_language_server.document import LarkDocument
    from lark_parser_language_server.workspace import WorkspaceIndex

_VALID_RULE_RE = re.compile(r"^_?[a-z][_a-z0-9]*$")
_VALID_TERM_RE = re.compile(r"^_?[A-Z][_A-Z0-9]*$")
_LOWERCASE_IDENT_RE = re.compile(r"\b_?[a-z][_a-z0-9]*\b")
_RULE_IDENT_RE = re.compile(r"\b[A-Za-z_][A-Za-z0-9_]*\b")


def _format_snippet(doc: LarkDocument, snippet: str, cfg: FormatterConfig) -> str:
    col = infer_document_colon_column(doc, cfg)
    try:
        return format_fragment(
            snippet,
            cfg,
            colon_column=col,
            preserve_directive_order=True,
            trailing_newline=False,
        )
    except FormatterError:
        return snippet.strip()


def _doc_format_config(
    workspace_index: WorkspaceIndex,
    doc: LarkDocument,
) -> FormatterConfig:
    return resolve_formatter_config(
        doc._source_path,
        fallback_settings=workspace_index.format_settings,
    )


def _validate_name(name: str, kind: Kind) -> None:
    if kind == Kind.RULE:
        if not _VALID_RULE_RE.match(name):
            raise JsonRpcInvalidParams(
                message=f"Invalid rule name '{name}': must start with a lowercase letter."
            )
    elif not _VALID_TERM_RE.match(name):
        raise JsonRpcInvalidParams(
            message=f"Invalid terminal name '{name}': must start with an uppercase letter."
        )


def _unique_name(doc: LarkDocument, base: str) -> str:
    if base not in doc._symbol_table.definitions:
        return base
    idx = 1
    while f"{base}_{idx}" in doc._symbol_table.definitions:
        idx += 1
    return f"{base}_{idx}"


def _range_to_sym(lsp_range: Range) -> SymbolRange:
    return SymbolRange(
        start=SymbolPosition(lsp_range.start.line, lsp_range.start.character),
        end=SymbolPosition(lsp_range.end.line, lsp_range.end.character),
    )


def _full_statement_range(doc: LarkDocument, sym_range: SymbolRange) -> Range:
    start_ln = sym_range.start.line
    end_ln = min(sym_range.end.line, max(0, len(doc.lines) - 1))
    while end_ln > start_ln and not doc.lines[end_ln].strip():
        end_ln -= 1
    return Range(
        start=Position(line=start_ln, character=0),
        end=Position(line=end_ln, character=len(doc.lines[end_ln]) if doc.lines else 0),
    )


def _find_containing_stmt(doc: LarkDocument, lsp_range: Range) -> Any | None:
    if doc._ast is None:
        return None
    target = _range_to_sym(lsp_range)
    for stmt in doc._ast.statements:
        stmt_rng = SymbolRange.from_meta(stmt.meta)
        if target.start in stmt_rng:
            return stmt
    return None


def _strip_strings_and_regexes(text: str) -> str:
    cleaned = re.sub(r'"(?:[^"\\]|\\.)*"i?', " ", text)
    return re.sub(r"/(?!\/)(?:\\/|\\\\|[^/])*/[imslux]*", " ", cleaned)


def _consume_delimited_char(
    ch: str,
    delimiter: str,
    escaped: bool,
) -> tuple[bool, bool]:
    """Advance escape/delimiter state inside a string or regex literal."""
    if escaped:
        return True, False
    if ch == "\\":
        return True, True
    if ch == delimiter:
        return False, False
    return True, False


def _strip_comments_from_text(text: str) -> str:
    """Strip ``//`` and ``#`` comments outside strings and regex literals."""
    out: list[str] = []
    i = 0
    n = len(text)
    delimiter = ""
    escaped = False
    while i < n:
        ch = text[i]
        if delimiter:
            out.append(ch)
            in_lit, escaped = _consume_delimited_char(ch, delimiter, escaped)
            if not in_lit:
                delimiter = ""
            i += 1
            continue
        if ch == "#" or (ch == "/" and i + 1 < n and text[i + 1] == "/"):
            while i < n and text[i] != "\n":
                i += 1
            continue
        if ch in {'"', "/"}:
            delimiter = ch
        out.append(ch)
        i += 1
    return "".join(out)


def _find_literal_occurrences(doc: LarkDocument, text: str) -> list[Range]:
    """Find occurrences of a literal ``STRING``/``REGEXP`` token using ``PARSER.lex``."""
    ranges: list[Range] = []
    try:
        for tok in PARSER.lex(doc.source):
            if tok.type in {"STRING", "REGEXP"} and tok.value == text:
                ranges.append(
                    SymbolRange.from_token(tok, use_clean_name=False).to_lsp_range()
                )
    except Exception:
        return []
    return ranges


def extract_selection(
    workspace_index: WorkspaceIndex,
    doc: LarkDocument,
    lsp_range: Range,
    *,
    kind: Kind,
    new_name: str | None = None,
    replace_all: bool = False,
) -> WorkspaceEdit:
    """Extract selected grammar text into a new rule or terminal definition."""
    selected = _range_to_sym(lsp_range).extract_text(doc.lines).strip()
    if not selected:
        raise JsonRpcInvalidParams(message="Selection is empty; nothing to extract.")

    if kind == Kind.TERMINAL:
        stripped = _strip_strings_and_regexes(selected)
        if _LOWERCASE_IDENT_RE.search(stripped):
            raise JsonRpcInvalidParams(
                message="Cannot extract terminal: selection references lowercase rules."
            )

    default_base = "extracted_rule" if kind == Kind.RULE else "EXTRACTED_TERM"
    chosen = new_name if new_name is not None else _unique_name(doc, default_base)
    _validate_name(chosen, kind)
    if chosen in doc._symbol_table.definitions:
        raise JsonRpcInvalidParams(
            message=f"Symbol '{chosen}' is already defined in this file."
        )

    stmt = _find_containing_stmt(doc, lsp_range)
    insert_line = len(doc.lines)
    if stmt is not None:
        stmt_rng = _full_statement_range(doc, SymbolRange.from_meta(stmt.meta))
        insert_line = stmt_rng.end.line + 1

    cfg = _doc_format_config(workspace_index, doc)
    formatted_def = _format_snippet(doc, f"{chosen}: {selected}", cfg)

    edits: list[TextEdit] = []
    if replace_all and (selected.startswith('"') or selected.startswith("/")):
        for occ in _find_literal_occurrences(doc, selected):
            edits.append(TextEdit(range=occ, new_text=chosen))
    else:
        edits.append(TextEdit(range=lsp_range, new_text=chosen))

    insert_pos = Position(line=insert_line, character=0)
    prefix = "\n" if insert_line == len(doc.lines) else ""
    edits.append(
        TextEdit(
            range=Range(start=insert_pos, end=insert_pos),
            new_text=f"{prefix}{formatted_def}\n\n",
        )
    )
    edits.sort(
        key=lambda e: (e.range.start.line, e.range.start.character), reverse=True
    )
    return WorkspaceEdit(changes={doc.uri: edits})


def _extract_definition_body(doc: LarkDocument, stmt: Rule | Term) -> str | None:
    if stmt.parameters:
        return None
    full_text = SymbolRange.from_meta(stmt.meta).extract_text(doc.lines)
    if ":" not in full_text:
        return None
    raw_body = full_text.split(":", 1)[1]
    body = _strip_comments_from_text(raw_body).strip()
    return body or None


def _has_alias_in_expansions(expansions: list[Expansion]) -> bool:
    for exp in expansions:
        if exp.alias is not None:
            return True
        for expr in exp.expressions:
            if isinstance(expr.atom, list) and _has_alias_in_expansions(expr.atom):
                return True
            if isinstance(expr.atom, Maybe) and _has_alias_in_expansions(
                expr.atom.expansions
            ):
                return True
    return False


def _is_directly_recursive(name: str, expansions: list[Expansion]) -> bool:
    for exp in expansions:
        for expr in exp.expressions:
            atom = expr.atom
            if isinstance(atom, Token) and str(atom) == name:
                return True
            if isinstance(atom, list) and _is_directly_recursive(name, atom):
                return True
            if isinstance(atom, Maybe) and _is_directly_recursive(
                name, atom.expansions
            ):
                return True
            if isinstance(atom, TemplateUsage) and str(atom.rule) == name:
                return True
    return False


def _needs_parens_for_inline(
    body: str, stmt: Rule | Term, doc: LarkDocument, ref_range: Range
) -> bool:
    if len(stmt.expansions) > 1 or "|" in _strip_strings_and_regexes(body):
        return True
    line = (
        doc.lines[ref_range.start.line] if ref_range.start.line < len(doc.lines) else ""
    )
    after = line[ref_range.end.character :].lstrip()
    has_postfix = bool(after and after[0] in {"*", "+", "?", "~"})
    if (
        has_postfix
        and len(stmt.expansions) == 1
        and len(stmt.expansions[0].expressions) > 1
    ):
        return True
    return False


def can_inline_symbol(doc: LarkDocument, name: str) -> bool:
    """Return True if local symbol ``name`` can be safely inlined."""
    defs = doc._symbol_table.definitions.get(name) or []
    local_defs = [
        d
        for d in defs
        if not (
            d.directives
            & (
                Directives.IMPORTED
                | Directives.DECLARED
                | Directives.OVERRIDED
                | Directives.EXTENDED
            )
        )
    ]
    if len(local_defs) != 1 or len(defs) != 1:
        return False
    ast_node = local_defs[0].ast_node
    if not isinstance(ast_node, (Rule, Term)):
        return False
    if ast_node.parameters:
        return False
    if _has_alias_in_expansions(ast_node.expansions):
        return False
    if _is_directly_recursive(name, ast_node.expansions):
        return False
    return _extract_definition_body(doc, ast_node) is not None


def inline_symbol(
    workspace_index: WorkspaceIndex,
    doc: LarkDocument,
    name: str,
    *,
    occurrence_range: Range | None = None,
    remove_definition: bool = False,
) -> WorkspaceEdit:
    """Inline one or all occurrences of a safe local rule or terminal."""
    if not can_inline_symbol(doc, name):
        raise JsonRpcInvalidParams(
            message=f"Cannot safely inline '{name}' (recursive, aliased, parameterized, or external)."
        )

    definition = doc._symbol_table.definitions[name][0]
    stmt = definition.ast_node
    assert isinstance(stmt, (Rule, Term))
    body = _extract_definition_body(doc, stmt)
    assert body is not None

    edits: list[TextEdit] = []
    if occurrence_range is not None:
        replacement = (
            f"({body})"
            if _needs_parens_for_inline(body, stmt, doc, occurrence_range)
            else body
        )
        edits.append(TextEdit(range=occurrence_range, new_text=replacement))
    else:
        refs = doc._symbol_table.references.get(name, [])
        if not refs:
            raise JsonRpcInvalidParams(
                message=f"Symbol '{name}' has no local references to inline."
            )
        for ref in refs:
            lsp_rng = ref.range.to_lsp_range()
            replacement = (
                f"({body})"
                if _needs_parens_for_inline(body, stmt, doc, lsp_rng)
                else body
            )
            edits.append(TextEdit(range=lsp_rng, new_text=replacement))

    if remove_definition:
        all_refs = workspace_index.find_all_references(
            doc, name, include_declaration=False
        )
        external = [loc for loc in all_refs if loc.uri != doc.uri]
        if external:
            raise JsonRpcInvalidParams(
                message=f"Cannot remove '{name}': referenced by other workspace files."
            )
        def_rng = _full_statement_range(doc, definition.range)
        end_line = def_rng.end.line
        if end_line + 1 < len(doc.lines):
            del_range = Range(
                start=Position(line=def_rng.start.line, character=0),
                end=Position(line=end_line + 1, character=0),
            )
        else:
            del_range = def_rng
        edits.append(TextEdit(range=del_range, new_text=""))

    edits.sort(
        key=lambda e: (e.range.start.line, e.range.start.character), reverse=True
    )
    return WorkspaceEdit(changes={doc.uri: edits})


def _expr_slice_text(expr: Expr, lines: list[str]) -> str:
    return SymbolRange.from_meta(expr.meta).extract_text(lines).strip()


def _expansion_expr_texts(exp: Expansion, lines: list[str]) -> list[str]:
    return [_expr_slice_text(expr, lines) for expr in exp.expressions]


def _build_left_factored_rhs(
    prefix: list[str],
    suffixes: list[list[str]],
    shared_alias: str | None,
) -> str:
    prefix_str = " ".join(prefix)
    non_empty = [" ".join(s) for s in suffixes if s]
    has_empty = any(not s for s in suffixes)

    if has_empty:
        tail = f"[{' | '.join(non_empty)}]" if non_empty else ""
    elif len(non_empty) == 1:
        tail = non_empty[0]
    else:
        tail = f"({' | '.join(non_empty)})"

    rhs = f"{prefix_str} {tail}".strip()
    if shared_alias:
        return f"{rhs} -> {shared_alias}"
    return rhs


def _find_factorable_stmt(
    doc: LarkDocument,
    lsp_range: Range,
    rule_name: str | None,
) -> Rule | Term | None:
    if rule_name is not None and doc._ast is not None:
        return next(
            (
                s
                for s in doc._ast.statements
                if isinstance(s, (Rule, Term)) and str(s.name) == rule_name
            ),
            None,
        )
    found = _find_containing_stmt(doc, lsp_range)
    if isinstance(found, (Rule, Term)):
        return found
    if isinstance(found, (Override, Extend)):
        return found.definition
    return None


def _compute_lcp(sequences: list[list[str]]) -> list[str]:
    lcp = list(sequences[0])
    for seq in sequences[1:]:
        new_len = 0
        for a, b in zip(lcp, seq, strict=False):
            if a == b:
                new_len += 1
            else:
                break
        lcp = lcp[:new_len]
    return lcp


def left_factor_rule(
    workspace_index: WorkspaceIndex,
    doc: LarkDocument,
    lsp_range: Range,
    *,
    rule_name: str | None = None,
) -> WorkspaceEdit:
    """Left-factor alternatives sharing a common leading prefix in a rule or terminal."""
    stmt = _find_factorable_stmt(doc, lsp_range, rule_name)
    if stmt is None or len(stmt.expansions) < 2:
        raise JsonRpcInvalidParams(
            message="No rule/terminal with factorable alternatives at cursor."
        )

    groups: dict[tuple[str, str | None], list[tuple[int, list[str]]]] = {}
    all_parts: list[tuple[list[str], str | None]] = []
    for idx, exp in enumerate(stmt.expansions):
        texts = _expansion_expr_texts(exp, doc.lines)
        alias = str(exp.alias) if exp.alias is not None else None
        all_parts.append((texts, alias))
        if texts:
            groups.setdefault((texts[0], alias), []).append((idx, texts))

    chosen_key = next((k for k, items in groups.items() if len(items) >= 2), None)
    if chosen_key is None:
        raise JsonRpcInvalidParams(
            message=f"Rule '{stmt.name}' has no alternatives sharing a common prefix."
        )

    members = groups[chosen_key]
    member_indices = {idx for idx, _ in members}
    lcp = _compute_lcp([seq for _, seq in members])
    suffixes = [seq[len(lcp) :] for _, seq in members]
    factored_alt = _build_left_factored_rhs(lcp, suffixes, chosen_key[1])

    final_alts: list[str] = []
    inserted = False
    for idx, (texts, alias) in enumerate(all_parts):
        if idx in member_indices:
            if not inserted:
                final_alts.append(factored_alt)
                inserted = True
            continue
        raw = " ".join(texts)
        final_alts.append(f"{raw} -> {alias}" if alias else raw)

    header_rng = SymbolRange.from_meta(stmt.meta)
    stmt_full_rng = _full_statement_range(doc, header_rng)
    raw_header = SymbolRange(
        start=header_rng.start,
        end=SymbolPosition(
            header_rng.start.line, len(doc.lines[header_rng.start.line])
        ),
    ).extract_text(doc.lines)
    header = raw_header.split(":", 1)[0].strip()

    rebuilt = f"{header}: " + " | ".join(final_alts)
    cfg = _doc_format_config(workspace_index, doc)
    formatted = _format_snippet(doc, rebuilt, cfg)

    return WorkspaceEdit(
        changes={doc.uri: [TextEdit(range=stmt_full_rng, new_text=formatted)]}
    )


def collapse_module_imports(
    workspace_index: WorkspaceIndex,
    doc: LarkDocument,
    module_path: str,
) -> WorkspaceEdit:
    """Collapse multiple unaliased ``%import module_path.*`` directives into one."""
    if doc._ast is None:
        return WorkspaceEdit(changes={})
    matching = [
        stmt
        for stmt in doc._ast.statements
        if isinstance(stmt, Import) and stmt.path == module_path and stmt.alias is None
    ]
    if len(matching) < 2:
        raise JsonRpcInvalidParams(
            message=f"Less than 2 collapsible imports found for '{module_path}'."
        )

    symbols = sorted({str(s) for imp in matching for s in imp.symbols})
    collapsed = f"%import {module_path} ({', '.join(symbols)})"

    edits: list[TextEdit] = []
    for idx, imp in enumerate(matching):
        imp_rng = _full_statement_range(doc, SymbolRange.from_meta(imp.meta))
        if idx == 0:
            edits.append(TextEdit(range=imp_rng, new_text=collapsed))
        else:
            del_end = (
                Position(line=imp_rng.end.line + 1, character=0)
                if imp_rng.end.line + 1 < len(doc.lines)
                else imp_rng.end
            )
            edits.append(
                TextEdit(
                    range=Range(
                        start=Position(line=imp_rng.start.line, character=0),
                        end=del_end,
                    ),
                    new_text="",
                )
            )
    edits.sort(
        key=lambda e: (e.range.start.line, e.range.start.character), reverse=True
    )
    return WorkspaceEdit(changes={doc.uri: edits})


def inline_import_directive(
    workspace_index: WorkspaceIndex,
    doc: LarkDocument,
    lsp_range: Range,
) -> WorkspaceEdit:
    """Replace an ``%import`` directive with the target definitions from its module."""
    stmt = _find_containing_stmt(doc, lsp_range)
    if not isinstance(stmt, Import):
        raise JsonRpcInvalidParams(message="Cursor is not on an %import directive.")

    _, target_doc = workspace_index.resolve_import_module(doc, stmt.path)
    if target_doc is None:
        raise JsonRpcInvalidParams(
            message=f"Could not resolve imported module '{stmt.path}'."
        )

    cfg = _doc_format_config(workspace_index, doc)
    snippets: list[str] = []
    seen: set[str] = set()
    to_visit: list[str] = [str(s) for s in stmt.symbols]

    while to_visit:
        sym = to_visit.pop(0)
        if sym in seen:
            continue
        seen.add(sym)
        defs = target_doc._symbol_table.definitions.get(sym) or []
        if not defs:
            continue
        src_text = defs[0].source_text or ""
        if stmt.alias is not None and sym == str(stmt.symbols[0]):
            src_text = re.sub(
                rf"\b{re.escape(sym)}\b", str(stmt.alias), src_text, count=1
            )
        if src_text:
            snippets.append(_format_snippet(doc, src_text, cfg))
        # Pull in private local dependencies from target_doc if missing in doc
        for dep_name in _RULE_IDENT_RE.findall(_strip_strings_and_regexes(src_text)):
            if (
                dep_name != sym
                and dep_name not in seen
                and dep_name not in doc._symbol_table.definitions
                and dep_name in target_doc._symbol_table.definitions
            ):
                to_visit.append(dep_name)

    if not snippets:
        raise JsonRpcInvalidParams(
            message=f"No definitions found to inline from '{stmt.path}'."
        )

    imp_rng = _full_statement_range(doc, SymbolRange.from_meta(stmt.meta))
    return WorkspaceEdit(
        changes={doc.uri: [TextEdit(range=imp_rng, new_text="\n\n".join(snippets))]}
    )


def extract_to_imported_file(
    workspace_index: WorkspaceIndex,
    doc: LarkDocument,
    target_uri: str,
    symbol_names: list[str],
) -> WorkspaceEdit:
    """Move selected definitions into a sibling ``.lark`` file and add an ``%import``."""
    if not symbol_names:
        raise JsonRpcInvalidParams(message="No symbols specified for extraction.")

    source_path = doc._source_path
    target_path = uri_to_path(target_uri)
    if source_path is None or target_path is None:
        raise JsonRpcInvalidParams(
            message="Both source and target must be file:// URIs."
        )

    cfg = _doc_format_config(workspace_index, doc)
    extracted_blocks: list[str] = []
    remove_edits: list[TextEdit | AnnotatedTextEdit] = []
    needed_imports: list[str] = []

    for name in symbol_names:
        defs = doc._symbol_table.definitions.get(name) or []
        if not defs or (defs[0].directives & Directives.IMPORTED):
            raise JsonRpcInvalidParams(
                message=f"Local definition '{name}' not found for extraction."
            )
        src_text = defs[0].source_text or ""
        extracted_blocks.append(_format_snippet(doc, src_text, cfg))
        for tok in _RULE_IDENT_RE.findall(_strip_strings_and_regexes(src_text)):
            tok_defs = doc._symbol_table.definitions.get(tok) or []
            if tok_defs and (tok_defs[0].directives & Directives.IMPORTED):
                imp_node = tok_defs[0].ast_node
                if isinstance(imp_node, Import):
                    imp_line = f"%import {imp_node.path}.{tok}"
                    if imp_line not in needed_imports:
                        needed_imports.append(imp_line)

        def_rng = _full_statement_range(doc, defs[0].range)
        del_end = (
            Position(line=def_rng.end.line + 1, character=0)
            if def_rng.end.line + 1 < len(doc.lines)
            else def_rng.end
        )
        remove_edits.append(
            TextEdit(
                range=Range(
                    start=Position(line=def_rng.start.line, character=0), end=del_end
                ),
                new_text="",
            )
        )

    rel = (
        Path(target_path).relative_to(source_path.parent)
        if target_path.parent == source_path.parent
        else Path(target_path.name)
    )
    rel_module = "." + ".".join(rel.with_suffix("").parts)
    import_stmt = (
        f"%import {rel_module}.{symbol_names[0]}"
        if len(symbol_names) == 1
        else f"%import {rel_module} ({', '.join(symbol_names)})"
    )
    remove_edits.append(
        TextEdit(
            range=Range(
                start=Position(line=0, character=0), end=Position(line=0, character=0)
            ),
            new_text=f"{import_stmt}\n",
        )
    )
    remove_edits.sort(
        key=lambda e: (e.range.start.line, e.range.start.character), reverse=True
    )

    target_parts = [*needed_imports, *extracted_blocks]
    target_content = "\n\n".join(target_parts).strip() + "\n"

    return WorkspaceEdit(
        document_changes=[
            CreateFile(
                uri=target_uri, options=CreateFileOptions(ignore_if_exists=True)
            ),
            TextDocumentEdit(
                text_document=OptionalVersionedTextDocumentIdentifier(
                    uri=target_uri, version=None
                ),
                edits=[
                    TextEdit(
                        range=Range(start=Position(0, 0), end=Position(0, 0)),
                        new_text=target_content,
                    )
                ],
            ),
            TextDocumentEdit(
                text_document=OptionalVersionedTextDocumentIdentifier(
                    uri=doc.uri, version=None
                ),
                edits=remove_edits,
            ),
        ]
    )


def convert_to_template(
    workspace_index: WorkspaceIndex,
    doc: LarkDocument,
    lsp_range: Range,
    *,
    template_name: str | None = None,
    rule_name: str | None = None,
) -> WorkspaceEdit:
    """Convert a ``ITEM (SEP ITEM)*`` rule into a reusable parameterized template."""
    stmt: Rule | None = None
    if rule_name is not None and doc._ast is not None:
        for s in doc._ast.statements:
            if isinstance(s, Rule) and str(s.name) == rule_name:
                stmt = s
                break
    else:
        found = _find_containing_stmt(doc, lsp_range)
        if isinstance(found, Rule):
            stmt = found

    if stmt is None or len(stmt.expansions) != 1 or stmt.parameters:
        raise JsonRpcInvalidParams(
            message="Select a non-parameterized rule with pattern 'item (sep item)*'."
        )
    exp = stmt.expansions[0]
    if len(exp.expressions) != 2:
        raise JsonRpcInvalidParams(
            message="Rule does not match separated-list pattern 'item (sep item)*'."
        )
    first, second = exp.expressions
    if not isinstance(first.atom, Token) or not isinstance(second.atom, list):
        raise JsonRpcInvalidParams(
            message="Rule does not match separated-list pattern 'item (sep item)*'."
        )
    inner = second.atom[0].expressions
    if len(inner) != 2 or not isinstance(inner[1].atom, Token):
        raise JsonRpcInvalidParams(
            message="Rule does not match separated-list pattern 'item (sep item)*'."
        )

    item_text = str(first.atom)
    sep_text = _expr_slice_text(inner[0], doc.lines)
    quant = str(second.operators[0]) if second.operators else "*"
    tpl_name = template_name or _unique_name(doc, "sep_list")
    _validate_name(tpl_name, Kind.RULE)

    cfg = _doc_format_config(workspace_index, doc)
    tpl_def = _format_snippet(
        doc, f"{tpl_name}{{item, sep}}: item (sep item){quant}", cfg
    )
    rewritten = _format_snippet(
        doc, f"{stmt.name}: {tpl_name}{{{item_text}, {sep_text}}}", cfg
    )

    stmt_rng = _full_statement_range(doc, SymbolRange.from_meta(stmt.meta))
    return WorkspaceEdit(
        changes={
            doc.uri: [TextEdit(range=stmt_rng, new_text=f"{tpl_def}\n\n{rewritten}")]
        }
    )


def _coerce_lsp_range(raw: Any) -> Range | None:
    if raw is None:
        return None
    if isinstance(raw, Range):
        return raw
    if isinstance(raw, dict):
        s = raw.get("start") or {}
        e = raw.get("end") or s
        return Range(
            start=Position(
                line=int(s.get("line", 0)),
                character=int(s.get("character", 0)),
            ),
            end=Position(
                line=int(e.get("line", 0)),
                character=int(e.get("character", 0)),
            ),
        )
    s = getattr(raw, "start", None)
    e = getattr(raw, "end", s)
    if s is None or e is None:
        return None
    return Range(
        start=Position(
            line=int(getattr(s, "line", 0)),
            character=int(getattr(s, "character", 0)),
        ),
        end=Position(
            line=int(getattr(e, "line", 0)),
            character=int(getattr(e, "character", 0)),
        ),
    )


def _infer_symbols_in_range(doc: LarkDocument, lsp_range: Range) -> list[str]:
    if doc._ast is None:
        return []
    names: list[str] = []
    for stmt in doc._ast.statements:
        if not isinstance(stmt, (Rule, Term)):
            continue
        rng = SymbolRange.from_meta(stmt.meta)
        if rng.end.line < lsp_range.start.line or lsp_range.end.line < rng.start.line:
            continue
        names.append(str(stmt.name))
    return names


def _execute_inline_action(
    workspace_index: WorkspaceIndex,
    doc: LarkDocument,
    lsp_range: Range,
    opts: dict[str, Any],
) -> WorkspaceEdit:
    symbol = opts.get("symbol")
    if not symbol:
        sym_info = doc.get_symbol_at_position(
            lsp_range.start.line, lsp_range.start.character
        )
        symbol = sym_info[0] if sym_info else None
    if not symbol:
        raise JsonRpcInvalidParams(message="No symbol found to inline.")
    return inline_symbol(
        workspace_index,
        doc,
        str(symbol),
        occurrence_range=_coerce_lsp_range(opts.get("occurrenceRange")),
        remove_definition=bool(opts.get("removeDefinition", False)),
    )


def execute_refactoring(
    workspace_index: WorkspaceIndex,
    doc: LarkDocument,
    action: str,
    lsp_range: Range,
    options: dict[str, Any] | None = None,
) -> WorkspaceEdit:
    """Dispatch a ``lark/refactoringEdits`` action request."""
    opts = options or {}
    handlers: dict[str, Callable[[], WorkspaceEdit]] = {
        "extract_rule": lambda: extract_selection(
            workspace_index,
            doc,
            lsp_range,
            kind=Kind.RULE,
            new_name=opts.get("newName"),
            replace_all=bool(opts.get("replaceAll", False)),
        ),
        "extract_terminal": lambda: extract_selection(
            workspace_index,
            doc,
            lsp_range,
            kind=Kind.TERMINAL,
            new_name=opts.get("newName"),
            replace_all=bool(opts.get("replaceAll", True)),
        ),
        "inline_symbol": lambda: _execute_inline_action(
            workspace_index, doc, lsp_range, opts
        ),
        "left_factor": lambda: left_factor_rule(
            workspace_index, doc, lsp_range, rule_name=opts.get("ruleName")
        ),
        "collapse_imports": lambda: _execute_collapse_imports(
            workspace_index, doc, opts
        ),
        "inline_import": lambda: inline_import_directive(
            workspace_index, doc, lsp_range
        ),
        "extract_to_file": lambda: _execute_extract_to_file(
            workspace_index, doc, lsp_range, opts
        ),
        "convert_to_template": lambda: convert_to_template(
            workspace_index,
            doc,
            lsp_range,
            template_name=opts.get("templateName"),
            rule_name=opts.get("ruleName"),
        ),
    }
    handler = handlers.get(action)
    if handler is None:
        raise JsonRpcInvalidParams(message=f"Unknown refactoring action '{action}'.")
    return handler()


def _execute_collapse_imports(
    workspace_index: WorkspaceIndex,
    doc: LarkDocument,
    opts: dict[str, Any],
) -> WorkspaceEdit:
    mod_path = opts.get("modulePath")
    if not mod_path:
        raise JsonRpcInvalidParams(message="Missing 'modulePath' option.")
    return collapse_module_imports(workspace_index, doc, str(mod_path))


def _execute_extract_to_file(
    workspace_index: WorkspaceIndex,
    doc: LarkDocument,
    lsp_range: Range,
    opts: dict[str, Any],
) -> WorkspaceEdit:
    target_uri = opts.get("targetUri")
    symbol_names = opts.get("symbolNames") or _infer_symbols_in_range(doc, lsp_range)
    if not target_uri:
        raise JsonRpcInvalidParams(message="Missing 'targetUri' option.")
    return extract_to_imported_file(
        workspace_index, doc, str(target_uri), list(symbol_names)
    )
