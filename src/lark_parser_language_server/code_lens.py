"""CodeLens provider showing reference counts and override/extend origins."""

from __future__ import annotations

from typing import TYPE_CHECKING

from lsprotocol.types import CodeLens, Command, Location
from lsprotocol.types import Range as LspRange

from lark_parser_language_server.symbol_table.flags import Directives
from lark_parser_language_server.symbol_table.symbol import Definition

if TYPE_CHECKING:
    from lark_parser_language_server.document import LarkDocument
    from lark_parser_language_server.workspace import WorkspaceIndex


def _serialize_range(lsp_range: LspRange) -> dict[str, dict[str, int]]:
    return {
        "start": {
            "line": lsp_range.start.line,
            "character": lsp_range.start.character,
        },
        "end": {
            "line": lsp_range.end.line,
            "character": lsp_range.end.character,
        },
    }


def _serialize_location(loc: Location) -> dict[str, object]:
    return {
        "uri": loc.uri,
        "range": _serialize_range(loc.range),
    }


def _is_local_primary(definition: Definition) -> bool:
    return not bool(
        definition.directives
        & (Directives.IMPORTED | Directives.OVERRIDED | Directives.EXTENDED)
    )


def _build_improvement_lenses(
    workspace_index: WorkspaceIndex,
    doc: LarkDocument,
) -> list[CodeLens]:
    if not workspace_index.code_lens_improvements_enabled:
        return []
    dismissed = workspace_index.dismissed_improvements.get(doc.uri, set())
    lenses: list[CodeLens] = []
    for imp in doc.get_document_improvements():
        if imp["id"] in dismissed:
            continue
        raw_rng = imp["range"]
        from lsprotocol.types import Position as LspPosition

        lens_range = LspRange(
            start=LspPosition(
                line=raw_rng["start"]["line"],
                character=raw_rng["start"]["character"],
            ),
            end=LspPosition(
                line=raw_rng["end"]["line"],
                character=raw_rng["end"]["character"],
            ),
        )
        lenses.append(
            CodeLens(
                range=lens_range,
                command=Command(
                    title=f"💡 {imp['title']}",
                    command="lark-parser.applyImprovement",
                    arguments=[doc.uri, imp],
                ),
            )
        )
    return lenses


def _build_playground_lenses(
    workspace_index: WorkspaceIndex,
    doc: LarkDocument,
) -> list[CodeLens]:
    if not workspace_index.code_lens_playground_enabled:
        return []
    declared_only = set(doc._get_unimplemented_declared_rules())
    lenses: list[CodeLens] = []
    for name, definitions in doc._symbol_table.definitions.items():
        if not definitions or name in declared_only:
            continue
        for definition in definitions:
            if not _is_local_primary(definition):
                continue
            if definition.kind.name != "RULE" or definition.children:
                continue
            lens_range = LspRange(
                start=definition.selection_range.start.to_lsp_position(),
                end=definition.selection_range.end.to_lsp_position(),
            )
            lenses.append(
                CodeLens(
                    range=lens_range,
                    command=Command(
                        title="▶ Test Rule",
                        command="lark-parser.openPlayground",
                        arguments=[doc.uri, definition.name],
                    ),
                )
            )
            break
    return lenses


def compute_code_lenses(
    workspace_index: WorkspaceIndex,
    doc: LarkDocument,
) -> list[CodeLens]:
    """Compute reference-count, override/extend, improvement, and playground CodeLenses."""
    lenses: list[CodeLens] = []
    if workspace_index.code_lens_references_enabled:
        lenses.extend(_build_reference_and_inheritance_lenses(workspace_index, doc))
    lenses.extend(_build_improvement_lenses(workspace_index, doc))
    lenses.extend(_build_playground_lenses(workspace_index, doc))
    return lenses


def _build_reference_lens(
    workspace_index: WorkspaceIndex,
    doc: LarkDocument,
    name: str,
    definition: Definition,
    lens_range: LspRange,
) -> CodeLens:
    ref_locs = workspace_index.find_all_references(doc, name, include_declaration=False)
    count = len(ref_locs)
    title = "1 reference" if count == 1 else f"{count} references"
    return CodeLens(
        range=lens_range,
        command=Command(
            title=title,
            command="lark-parser.showReferences",
            arguments=[
                doc.uri,
                {
                    "line": definition.selection_range.start.line,
                    "character": definition.selection_range.start.column,
                },
                [_serialize_location(loc) for loc in ref_locs],
            ],
        ),
    )


def _build_inheritance_lens(
    workspace_index: WorkspaceIndex,
    doc: LarkDocument,
    name: str,
    definition: Definition,
    lens_range: LspRange,
) -> CodeLens | None:
    base_origin = workspace_index.resolve_symbol_origin(doc, name, prefer_imported=True)
    if base_origin is None or base_origin[0].uri == doc.uri:
        return None
    base_doc, base_def = base_origin
    action = (
        "overrides" if (definition.directives & Directives.OVERRIDED) else "extends"
    )
    module_name = (
        base_doc._source_path.stem
        if base_doc._source_path is not None
        else base_doc.uri
    )
    return CodeLens(
        range=lens_range,
        command=Command(
            title=f"{action} {module_name}.{base_def.name}",
            command="lark-parser.openImportedGrammar",
            arguments=[
                base_doc.uri,
                _serialize_range(base_def.selection_range.to_lsp_range()),
            ],
        ),
    )


def _build_reference_and_inheritance_lenses(
    workspace_index: WorkspaceIndex,
    doc: LarkDocument,
) -> list[CodeLens]:
    lenses: list[CodeLens] = []
    emitted_ref_symbols: set[str] = set()

    for name, definitions in doc._symbol_table.definitions.items():
        if not definitions:
            continue

        has_local_primary = any(_is_local_primary(d) for d in definitions)
        for definition in definitions:
            if definition.directives & Directives.IMPORTED:
                continue

            lens_range = LspRange(
                start=definition.selection_range.start.to_lsp_position(),
                end=definition.selection_range.end.to_lsp_position(),
            )
            should_emit_refs = name not in emitted_ref_symbols and (
                _is_local_primary(definition) if has_local_primary else True
            )
            if should_emit_refs:
                emitted_ref_symbols.add(name)
                lenses.append(
                    _build_reference_lens(
                        workspace_index, doc, name, definition, lens_range
                    )
                )

            if definition.directives & (Directives.OVERRIDED | Directives.EXTENDED):
                inh_lens = _build_inheritance_lens(
                    workspace_index, doc, name, definition, lens_range
                )
                if inh_lens is not None:
                    lenses.append(inh_lens)

    return lenses
