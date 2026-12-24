from collections.abc import Callable

from lark_parser_language_server.symbol_table.errors import (
    DefinitionNotFoundError,
    DefinitionNotFoundForReferenceError,
    MultipleDefinitionsError,
    ShadowedDefinitionError,
)
from lark_parser_language_server.symbol_table.flags import Directives
from lark_parser_language_server.symbol_table.symbol import Definition, Reference
from lark_parser_language_server.syntax_tree.nodes import Import, Rule, Term


def _is_override_or_extend(definition: Definition) -> bool:
    directives = getattr(definition, "directives", None)
    return isinstance(directives, Directives) and bool(
        directives & (Directives.OVERRIDED | Directives.EXTENDED)
    )


def validate_single_definition(
    name: str,
    definitions: list[Definition],
    error_handler: Callable[[Exception, Definition | None], None] | None = None,
) -> None:
    error: Exception | None = None

    if len(definitions) < 1:
        error = DefinitionNotFoundError(f"No definitions found with name '{name}'.")

        if error_handler:
            error_handler(error, None)
            return

        raise error

    primary_definitions = [
        definition
        for definition in definitions
        if not _is_override_or_extend(definition)
    ]

    if len(primary_definitions) <= 1:
        return

    for definition in primary_definitions[1:]:
        error = MultipleDefinitionsError(
            definition.name, position=definition.selection_range.start
        )

        if error_handler:
            error_handler(error, definition)
        else:
            raise error


def validate_shadowed_definition(
    definition: Definition,
    definitions: dict[str, list[Definition]],
    error_handler: Callable[[Exception, Definition | None], None] | None = None,
) -> None:
    if definition.name in definitions:
        error = ShadowedDefinitionError(
            definition.name, position=definition.selection_range.start
        )

        if error_handler:
            error_handler(error, definition)
        else:
            raise error


def _reference_is_in_local_scope(
    name: str,
    reference: Reference,
    definitions: dict[str, list[Definition]],
) -> bool:
    ast_node = getattr(reference, "ast_node", None)

    if isinstance(ast_node, (Rule, Term)):
        candidates = definitions.get(str(ast_node.name), [])
    elif isinstance(ast_node, Import):
        alias = ast_node.alias
        candidates = definitions.get(str(alias), []) if alias else []
    else:
        return False

    for definition in candidates:
        if definition is None:
            continue
        def_range = getattr(definition, "range", None)
        children = getattr(definition, "children", None) or {}
        is_in_range = def_range is not None and (reference.range in def_range)
        is_in_children = name in children
        if is_in_range and is_in_children:
            return True

    return False


def validate_undefined_reference(
    name: str,
    references: list[Reference],
    definitions: dict[str, list[Definition]],
    error_handler: Callable[[Exception, Reference | None, Definition | None], None]
    | None = None,
) -> None:
    if name in definitions:
        return

    for reference in references:
        if _reference_is_in_local_scope(name, reference, definitions):
            continue

        error = DefinitionNotFoundForReferenceError(name, position=reference.position)

        if error_handler:
            error_handler(error, reference, None)
        else:
            raise error
