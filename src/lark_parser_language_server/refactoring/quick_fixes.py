"""LSP Quick Fixes and CodeAction provider for Lark grammar documents."""

from __future__ import annotations

import re
from typing import TYPE_CHECKING

from lark_parser_formatter import FormatterConfig, FormatterError, format_fragment
from lsprotocol.types import (
    CodeAction,
    CodeActionContext,
    CodeActionKind,
    Diagnostic,
    Position,
    Range,
    TextEdit,
    WorkspaceEdit,
)
from pygls.exceptions import JsonRpcInvalidParams

from lark_parser_language_server.formatting import (
    infer_document_colon_column,
    resolve_formatter_config,
)
from lark_parser_language_server.refactoring.actions import (
    can_inline_symbol,
    collapse_module_imports,
    convert_to_template,
    extract_selection,
    inline_import_directive,
    inline_symbol,
    left_factor_rule,
)
from lark_parser_language_server.symbol_table.flags import Kind
from lark_parser_language_server.symbol_table.symbol import Range as SymbolRange
from lark_parser_language_server.syntax_tree.nodes import Import, Rule, Term

if TYPE_CHECKING:
    from lark_parser_language_server.document import LarkDocument
    from lark_parser_language_server.workspace import WorkspaceIndex

_UNDEF_RE = re.compile(r"No definition found for (?:rule|terminal) '([^']+)'")


def _ranges_overlap(a: Range, b: Range) -> bool:
    if a.end.line < b.start.line or b.end.line < a.start.line:
        return False
    if a.end.line == b.start.line and a.end.character < b.start.character:
        return False
    if b.end.line == a.start.line and b.end.character < a.start.character:
        return False
    return True


def _format_stub(doc: LarkDocument, snippet: str, cfg: FormatterConfig) -> str:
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


def _find_import_providers(
    workspace_index: WorkspaceIndex,
    doc: LarkDocument,
    symbol_name: str,
) -> list[tuple[str, bool]]:
    providers: list[tuple[str, bool]] = []
    for mod_name, is_stdlib in workspace_index.list_importable_modules(
        doc._source_path, relative_only=False
    ):
        if is_stdlib and mod_name not in {"common", "unicode"}:
            continue
        _, target_doc = workspace_index.resolve_import_module(doc, mod_name)
        if target_doc is None:
            continue
        if symbol_name in target_doc._symbol_table.definitions:
            providers.append((mod_name, is_stdlib))
    return providers


def _build_auto_import_edit(
    doc: LarkDocument,
    module_path: str,
    symbol_name: str,
    cfg: FormatterConfig,
) -> WorkspaceEdit:
    if doc._ast is not None:
        for stmt in doc._ast.statements:
            if (
                isinstance(stmt, Import)
                and stmt.path == module_path
                and stmt.alias is None
            ):
                symbols = sorted({*(str(s) for s in stmt.symbols), symbol_name})
                new_text = f"%import {module_path} ({', '.join(symbols)})"
                rng = SymbolRange.from_meta(stmt.meta).to_lsp_range()
                if len(stmt.symbols) > 1 or cfg.collapse_imports:
                    return WorkspaceEdit(
                        changes={doc.uri: [TextEdit(range=rng, new_text=new_text)]}
                    )

    insert_line = 0
    for idx, line in enumerate(doc.lines):
        stripped = line.strip()
        if (
            stripped.startswith("%import")
            or stripped.startswith("//")
            or stripped.startswith("#")
        ):
            insert_line = idx + 1
        elif not stripped and insert_line > 0:
            break
        elif stripped:
            break

    pos = Position(line=insert_line, character=0)
    return WorkspaceEdit(
        changes={
            doc.uri: [
                TextEdit(
                    range=Range(start=pos, end=pos),
                    new_text=f"%import {module_path}.{symbol_name}\n",
                )
            ]
        }
    )


def _quick_fixes_for_undefined(
    workspace_index: WorkspaceIndex,
    doc: LarkDocument,
    diag: Diagnostic,
    symbol_name: str,
    cfg: FormatterConfig,
) -> list[CodeAction]:
    actions: list[CodeAction] = []
    for mod_name, is_stdlib in _find_import_providers(
        workspace_index, doc, symbol_name
    ):
        edit = _build_auto_import_edit(doc, mod_name, symbol_name, cfg)
        actions.append(
            CodeAction(
                title=f"Import '{symbol_name}' from '{mod_name}'",
                kind=CodeActionKind.QuickFix,
                diagnostics=[diag],
                edit=edit,
                is_preferred=is_stdlib and mod_name == "common",
            )
        )

    is_terminal = symbol_name.lstrip("_")[:1].isupper()
    stub_body = "/TODO/" if is_terminal else '"TODO"'
    stub_label = "terminal" if is_terminal else "rule"
    formatted = _format_stub(doc, f"{symbol_name}: {stub_body}", cfg)
    insert_pos = Position(line=len(doc.lines), character=0)
    prefix = "\n\n" if doc.lines and doc.lines[-1].strip() else "\n"
    actions.append(
        CodeAction(
            title=f"Create {stub_label} '{symbol_name}'",
            kind=CodeActionKind.QuickFix,
            diagnostics=[diag],
            edit=WorkspaceEdit(
                changes={
                    doc.uri: [
                        TextEdit(
                            range=Range(start=insert_pos, end=insert_pos),
                            new_text=f"{prefix}{formatted}\n",
                        )
                    ]
                }
            ),
        )
    )
    return actions


def _remove_unused_import_edit(
    doc: LarkDocument, symbol_name: str
) -> WorkspaceEdit | None:
    if doc._ast is None:
        return None
    for stmt in doc._ast.statements:
        if not isinstance(stmt, Import):
            continue
        alias_match = stmt.alias is not None and str(stmt.alias) == symbol_name
        sym_match = any(str(s) == symbol_name for s in stmt.symbols)
        if not (alias_match or sym_match):
            continue
        imp_rng = SymbolRange.from_meta(stmt.meta).to_lsp_range()
        if len(stmt.symbols) <= 1 or alias_match:
            end_line = imp_rng.end.line
            end_pos = (
                Position(line=end_line + 1, character=0)
                if end_line + 1 < len(doc.lines)
                else Position(
                    line=end_line,
                    character=len(doc.lines[end_line]) if doc.lines else 0,
                )
            )
            return WorkspaceEdit(
                changes={
                    doc.uri: [
                        TextEdit(
                            range=Range(
                                start=Position(line=imp_rng.start.line, character=0),
                                end=end_pos,
                            ),
                            new_text="",
                        )
                    ]
                }
            )
        remaining = [str(s) for s in stmt.symbols if str(s) != symbol_name]
        replacement = (
            f"%import {stmt.path}.{remaining[0]}"
            if len(remaining) == 1
            else f"%import {stmt.path} ({', '.join(remaining)})"
        )
        return WorkspaceEdit(
            changes={doc.uri: [TextEdit(range=imp_rng, new_text=replacement)]}
        )
    return None


def _remove_unused_param_edit(
    doc: LarkDocument, owner_name: str, param_name: str
) -> WorkspaceEdit | None:
    if doc._ast is None:
        return None
    for stmt in doc._ast.statements:
        if not isinstance(stmt, (Rule, Term)) or str(stmt.name) != owner_name:
            continue
        if not stmt.parameters:
            continue
        remaining = [str(p) for p in stmt.parameters if str(p) != param_name]
        start_tok = stmt.parameters[0]
        end_tok = stmt.parameters[-1]
        line_text = doc.lines[(start_tok.line or 1) - 1]
        brace_open = line_text.rfind("{", 0, (start_tok.column or 1) - 1)
        brace_close = line_text.find("}", (end_tok.end_column or 1) - 1)
        if brace_open == -1 or brace_close == -1:
            return None
        rng = Range(
            start=Position(line=(start_tok.line or 1) - 1, character=brace_open),
            end=Position(line=(end_tok.line or 1) - 1, character=brace_close + 1),
        )
        replacement = f"{{{', '.join(remaining)}}}" if remaining else ""
        return WorkspaceEdit(
            changes={doc.uri: [TextEdit(range=rng, new_text=replacement)]}
        )
    return None


def _remove_redundant_inline_edit(
    doc: LarkDocument, rule_name: str
) -> WorkspaceEdit | None:
    defs = doc._symbol_table.definitions.get(rule_name) or []
    if not defs:
        return None
    sel = defs[0].selection_range
    line_text = doc.lines[sel.start.line]
    q_col = line_text.rfind("?", 0, sel.start.column)
    if q_col == -1:
        return None
    return WorkspaceEdit(
        changes={
            doc.uri: [
                TextEdit(
                    range=Range(
                        start=Position(line=sel.start.line, character=q_col),
                        end=Position(line=sel.start.line, character=q_col + 1),
                    ),
                    new_text="",
                )
            ]
        }
    )


def _suppress_diagnostic_action(
    doc: LarkDocument,
    diag: Diagnostic,
    code: str,
    cfg: FormatterConfig,
) -> CodeAction:
    comment = "#" if cfg.comment_style == "#" else "//"
    target_line = diag.range.start.line
    line_text = doc.lines[target_line] if target_line < len(doc.lines) else ""
    indent = line_text[: len(line_text) - len(line_text.lstrip())]
    pos = Position(line=target_line, character=0)
    return CodeAction(
        title=f"Suppress '{code}' for this line",
        kind=CodeActionKind.QuickFix,
        diagnostics=[diag],
        edit=WorkspaceEdit(
            changes={
                doc.uri: [
                    TextEdit(
                        range=Range(start=pos, end=pos),
                        new_text=f"{indent}{comment} lark-lint: disable-next-line {code}\n",
                    )
                ]
            }
        ),
    )


def _quick_fixes_for_diagnostic(
    workspace_index: WorkspaceIndex,
    doc: LarkDocument,
    diag: Diagnostic,
    cfg: FormatterConfig,
) -> list[CodeAction]:
    actions: list[CodeAction] = []
    undef_match = _UNDEF_RE.search(diag.message)
    if undef_match:
        actions.extend(
            _quick_fixes_for_undefined(
                workspace_index, doc, diag, undef_match.group(1), cfg
            )
        )
        return actions

    code = str(diag.code) if diag.code is not None else ""
    data = diag.data if isinstance(diag.data, dict) else {}
    symbol = data.get("symbol")

    if code == "unused-import" and isinstance(symbol, str):
        edit = _remove_unused_import_edit(doc, symbol)
        if edit is not None:
            actions.append(
                CodeAction(
                    title=f"Remove unused import '{symbol}'",
                    kind=CodeActionKind.QuickFix,
                    diagnostics=[diag],
                    edit=edit,
                    is_preferred=True,
                )
            )
    elif code == "unused-template-param" and isinstance(symbol, str):
        owner = data.get("owner")
        if isinstance(owner, str):
            edit = _remove_unused_param_edit(doc, owner, symbol)
            if edit is not None:
                actions.append(
                    CodeAction(
                        title=f"Remove unused parameter '{symbol}'",
                        kind=CodeActionKind.QuickFix,
                        diagnostics=[diag],
                        edit=edit,
                        is_preferred=True,
                    )
                )
    elif code == "unreachable-symbol" and isinstance(symbol, str):
        defs = doc._symbol_table.definitions.get(symbol) or []
        if defs:
            rng = defs[0].range
            end_ln = min(rng.end.line, max(0, len(doc.lines) - 1))
            end_pos = (
                Position(line=end_ln + 1, character=0)
                if end_ln + 1 < len(doc.lines)
                else Position(
                    line=end_ln, character=len(doc.lines[end_ln]) if doc.lines else 0
                )
            )
            actions.append(
                CodeAction(
                    title=f"Remove unreachable symbol '{symbol}'",
                    kind=CodeActionKind.QuickFix,
                    diagnostics=[diag],
                    edit=WorkspaceEdit(
                        changes={
                            doc.uri: [
                                TextEdit(
                                    range=Range(
                                        start=Position(
                                            line=rng.start.line, character=0
                                        ),
                                        end=end_pos,
                                    ),
                                    new_text="",
                                )
                            ]
                        }
                    ),
                )
            )
    elif code == "redundant-inline-modifier" and isinstance(symbol, str):
        edit = _remove_redundant_inline_edit(doc, symbol)
        if edit is not None:
            actions.append(
                CodeAction(
                    title=f"Remove redundant '?' from '{symbol}'",
                    kind=CodeActionKind.QuickFix,
                    diagnostics=[diag],
                    edit=edit,
                    is_preferred=True,
                )
            )

    if code in {
        "unused-import",
        "unused-template-param",
        "unreachable-symbol",
        "unproductive-recursion",
        "regex-shadowing",
        "regex-collision",
        "redundant-inline-modifier",
    }:
        actions.append(_suppress_diagnostic_action(doc, diag, code, cfg))

    return actions


def _kind_allowed(
    action_kind: str | CodeActionKind | None,
    only: list[str | CodeActionKind] | None,
) -> bool:
    if not only or action_kind is None:
        return True
    val = str(action_kind.value if hasattr(action_kind, "value") else action_kind)
    return any(
        val == str(o.value if hasattr(o, "value") else o)
        or val.startswith(str(o.value if hasattr(o, "value") else o) + ".")
        for o in only
    )


def _collect_refactoring_actions(
    workspace_index: WorkspaceIndex,
    doc: LarkDocument,
    lsp_range: Range,
) -> list[CodeAction]:
    actions: list[CodeAction] = []
    has_selection = lsp_range.start != lsp_range.end

    if has_selection:
        try:
            edit_r = extract_selection(workspace_index, doc, lsp_range, kind=Kind.RULE)
            actions.append(
                CodeAction(
                    title="Extract selection to rule",
                    kind=CodeActionKind.RefactorExtract,
                    edit=edit_r,
                    data={"action": "extract_rule"},
                )
            )
        except JsonRpcInvalidParams:
            pass
        try:
            edit_t = extract_selection(
                workspace_index, doc, lsp_range, kind=Kind.TERMINAL
            )
            actions.append(
                CodeAction(
                    title="Extract selection to terminal",
                    kind=CodeActionKind.RefactorExtract,
                    edit=edit_t,
                    data={"action": "extract_terminal"},
                )
            )
        except JsonRpcInvalidParams:
            pass

    sym_info = doc.get_symbol_at_position(
        lsp_range.start.line, lsp_range.start.character
    )
    if sym_info is not None and can_inline_symbol(doc, sym_info[0]):
        sym_name, start_col, end_col = sym_info
        occ_range = Range(
            start=Position(line=lsp_range.start.line, character=start_col),
            end=Position(line=lsp_range.start.line, character=end_col),
        )
        is_reference = any(
            ref.range.start.line == lsp_range.start.line
            and ref.range.start.column == start_col
            for ref in doc._symbol_table.references.get(sym_name, [])
        )
        if is_reference:
            try:
                edit_one = inline_symbol(
                    workspace_index,
                    doc,
                    sym_name,
                    occurrence_range=occ_range,
                    remove_definition=False,
                )
                actions.append(
                    CodeAction(
                        title=f"Inline '{sym_name}' at this occurrence",
                        kind=CodeActionKind.RefactorInline,
                        edit=edit_one,
                        data={
                            "action": "inline_symbol",
                            "symbol": sym_name,
                            "occurrenceRange": {
                                "start": {
                                    "line": occ_range.start.line,
                                    "character": occ_range.start.character,
                                },
                                "end": {
                                    "line": occ_range.end.line,
                                    "character": occ_range.end.character,
                                },
                            },
                            "removeDefinition": False,
                        },
                    )
                )
            except JsonRpcInvalidParams:
                pass
        try:
            edit_in = inline_symbol(
                workspace_index, doc, sym_name, remove_definition=True
            )
            actions.append(
                CodeAction(
                    title=f"Inline all occurrences of '{sym_name}'",
                    kind=CodeActionKind.RefactorInline,
                    edit=edit_in,
                    data={"action": "inline_symbol", "symbol": sym_name},
                )
            )
        except JsonRpcInvalidParams:
            pass

    try:
        lf_edit = left_factor_rule(workspace_index, doc, lsp_range)
        actions.append(
            CodeAction(
                title="Left-factor common prefix",
                kind=CodeActionKind.RefactorRewrite,
                edit=lf_edit,
                data={"action": "left_factor"},
            )
        )
    except JsonRpcInvalidParams:
        pass

    try:
        imp_edit = inline_import_directive(workspace_index, doc, lsp_range)
        actions.append(
            CodeAction(
                title="Inline %import directive",
                kind=CodeActionKind.RefactorInline,
                edit=imp_edit,
                data={"action": "inline_import"},
            )
        )
    except JsonRpcInvalidParams:
        pass

    try:
        tpl_edit = convert_to_template(workspace_index, doc, lsp_range)
        actions.append(
            CodeAction(
                title="Convert repeated pattern to template",
                kind=CodeActionKind.RefactorRewrite,
                edit=tpl_edit,
                data={"action": "convert_to_template"},
            )
        )
    except JsonRpcInvalidParams:
        pass

    for imp in doc.get_document_improvements():
        if imp["kind"] == "collapse-imports":
            mod_path = imp["actionArgs"]["modulePath"]
            try:
                c_edit = collapse_module_imports(workspace_index, doc, mod_path)
                actions.append(
                    CodeAction(
                        title=imp["title"],
                        kind=CodeActionKind.QuickFix,
                        edit=c_edit,
                        data={"action": "collapse_imports", "modulePath": mod_path},
                    )
                )
            except JsonRpcInvalidParams:
                pass

    return actions


def compute_code_actions(
    workspace_index: WorkspaceIndex,
    doc: LarkDocument,
    lsp_range: Range,
    context: CodeActionContext,
) -> list[CodeAction]:
    """Compute all applicable Quick Fixes and Refactoring CodeActions."""
    cfg = resolve_formatter_config(
        doc._source_path,
        fallback_settings=workspace_index.format_settings,
    )
    only = list(context.only) if context.only else None
    actions: list[CodeAction] = []

    active_diags = [
        d for d in doc.get_diagnostics() if _ranges_overlap(d.range, lsp_range)
    ]
    for diag in active_diags:
        actions.extend(_quick_fixes_for_diagnostic(workspace_index, doc, diag, cfg))

    actions.extend(_collect_refactoring_actions(workspace_index, doc, lsp_range))
    return [a for a in actions if _kind_allowed(a.kind, only)]
