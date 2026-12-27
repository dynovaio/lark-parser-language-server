from __future__ import annotations

import logging
import re
import traceback
from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING, Any
from urllib.parse import urlparse

from lark import Lark, Token, Tree
from lark.exceptions import LarkError, UnexpectedInput
from lark_parser_formatter import (
    FormatterConfig,
    FormatterError,
    compute_range_edit,
    format_text,
)
from lsprotocol.types import (
    CompletionItem,
    CompletionItemKind,
    Diagnostic,
    DiagnosticSeverity,
    DocumentSymbol,
    FoldingRange,
    FormattingOptions,
    Hover,
    Location,
    MarkupContent,
    MarkupKind,
    Position,
    Range,
    SemanticTokens,
    TextEdit,
)
from pygls.uris import to_fs_path

from lark_parser_language_server.analysis.directives import (
    LintDirectives,
    parse_lint_directives,
)
from lark_parser_language_server.analysis.improvements import compute_improvements
from lark_parser_language_server.analysis.lalr_analyzer import validate_runtime_grammar
from lark_parser_language_server.analysis.linter import (
    run_fast_linter,
    run_regex_linter,
)
from lark_parser_language_server.folding import compute_folding_ranges
from lark_parser_language_server.formatting import resolve_formatter_config
from lark_parser_language_server.parser import PARSER
from lark_parser_language_server.semantic_tokens import compute_semantic_tokens
from lark_parser_language_server.symbol_table import SymbolTable
from lark_parser_language_server.symbol_table.flags import Directives, Kind
from lark_parser_language_server.symbol_table.symbol import (
    KEYWORDS,
    Definition,
)
from lark_parser_language_server.symbol_table.symbol import (
    Position as SymbolPosition,
)
from lark_parser_language_server.symbol_table.symbol import (
    Range as SymbolRange,
)
from lark_parser_language_server.syntax_tree import AST_BUILDER, Ast
from lark_parser_language_server.syntax_tree.nodes import Import

if TYPE_CHECKING:
    from lark_parser_language_server.workspace import WorkspaceIndex

logger = logging.getLogger(__name__)

_GRAMMAR_ERROR_LOCATION_RE = re.compile(r"\bat line (\d+) column (\d+)\b")
_NON_SYMBOL_TOKEN_TYPES = frozenset({"COMMENT", "STRING", "REGEXP"})
_IMPORT_PATH_CTX_RE = re.compile(r"^\s*%import\s+([.a-zA-Z0-9_]*)$")
_IMPORT_LIST_CTX_RE = re.compile(r"^\s*%import\s+([.a-zA-Z0-9_]+)\s*\(([^)]*)$")
_IMPORT_LIST_ITEM_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")


def _is_in_line_comment_or_string(line_text: str, column: int) -> bool:
    """Fallback single-line check for comments and double-quoted strings."""
    in_string = False
    escaped = False
    for idx, ch in enumerate(line_text):
        if in_string:
            if idx == column:
                return True
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == '"':
                in_string = False
        else:
            if ch == "#" and column >= idx:
                return True
            if (
                ch == "/"
                and idx + 1 < len(line_text)
                and line_text[idx + 1] == "/"
                and column >= idx
            ):
                return True
            if ch == '"':
                if idx == column:
                    return True
                in_string = True
        if idx >= column:
            break
    return False


class LarkDocument:
    uri: str
    source: str
    lines: list[str]
    _source_path: Path | None
    _symbol_table: SymbolTable
    _parsed_tree: Tree | None
    _diagnostics: list[Diagnostic]
    _fast_diagnostics: list[Diagnostic]
    _model_diagnostics: list[Diagnostic]
    _lint_directives: LintDirectives
    _compiled_lark: Lark | None
    _improvements: list[dict[str, Any]]
    _ast: Ast | None
    _fallback_ast: Ast | None
    _fallback_symbol_table: SymbolTable | None
    _workspace_index: WorkspaceIndex | None
    _validate_runtime: bool

    def __init__(
        self,
        uri: str,
        source: str,
        workspace_index: WorkspaceIndex | None = None,
        validate_runtime: bool = True,
    ) -> None:
        self.uri = uri
        self.source = source
        self.lines = source.splitlines()
        self._source_path = self._resolve_source_path()
        self._symbol_table = SymbolTable()
        self._parsed_tree = None
        self._diagnostics = []
        self._fast_diagnostics = []
        self._model_diagnostics = []
        self._lint_directives = parse_lint_directives(self.lines)
        self._compiled_lark = None
        self._improvements = []
        self._ast = None
        self._fallback_ast = None
        self._fallback_symbol_table = None
        self._workspace_index = workspace_index
        self._validate_runtime = validate_runtime
        self._analyze()

    def _resolve_source_path(self) -> Path | None:
        if urlparse(self.uri).scheme != "file":
            return None
        fs_path = to_fs_path(self.uri)
        return Path(fs_path) if fs_path is not None else None

    def _effective_ast(self) -> Ast | None:
        """Return the active AST or the last valid snapshot during transient errors."""
        if self._ast is not None and self._symbol_table.definitions:
            return self._ast
        return self._fallback_ast if self._fallback_ast is not None else self._ast

    def _effective_symbol_table(self) -> SymbolTable:
        """Return the active symbol table or the last valid snapshot on syntax errors."""
        if self._symbol_table.definitions or self._fallback_symbol_table is None:
            return self._symbol_table
        return self._fallback_symbol_table

    def apply_fallback_snapshot(self, previous_doc: LarkDocument | None) -> None:
        """Preserve the last valid AST/symbol snapshot when a partial edit fails to parse."""
        if previous_doc is None:
            return
        if self._ast is not None and self._symbol_table.definitions:
            self._fallback_ast = None
            self._fallback_symbol_table = None
            return
        prev_ast = previous_doc._effective_ast()
        prev_sym = previous_doc._effective_symbol_table()
        if prev_ast is not None and prev_sym.definitions:
            self._fallback_ast = prev_ast
            self._fallback_symbol_table = prev_sym

    def run_fast_analysis(self) -> None:
        """Phase 1: parse CST, build AST and symbol table, and validate references."""
        self._diagnostics = []
        try:
            self._parse_grammar()
            self._build_ast()
            self._collect_definitions()
            self._validate_definitions()
            self._collect_references()
            self._validate_references()
            self._diagnostics.extend(run_fast_linter(self, self._lint_directives))
        except Exception as error:
            logger.exception("Error analyzing document %s", self.uri)
            logger.debug("Traceback: %s", traceback.format_exc())
            self._add_diagnostic(
                error,
                message=f"Error analyzing document: {str(error)}",
            )
        self._fast_diagnostics = list(self._diagnostics)

    def run_full_model_analysis(self) -> None:
        """Phase 2: compile with Lark (Earley/LALR), check regexes, and compute improvements."""
        has_errors = any(
            d.severity == DiagnosticSeverity.Error
            for d in self._lint_directives.filter_diagnostics(self._fast_diagnostics)
        )
        if has_errors:
            return
        self._diagnostics = list(self._fast_diagnostics)
        self._load_document_grammar()
        if self._compiled_lark is not None:
            self._diagnostics.extend(run_regex_linter(self, self._compiled_lark))
        self._improvements = compute_improvements(self)
        self._model_diagnostics = self._diagnostics[len(self._fast_diagnostics) :]

    def _analyze(self) -> None:
        self.run_fast_analysis()
        has_errors = any(
            d.severity == DiagnosticSeverity.Error
            for d in self._lint_directives.filter_diagnostics(self._fast_diagnostics)
        )
        if not has_errors and self._validate_runtime:
            self.run_full_model_analysis()
        elif not self._validate_runtime:
            self._improvements = compute_improvements(self)

    def _on_parse_error_handler(self) -> Callable[[Exception], bool]:
        def _on_parse_error(error: Exception) -> bool:
            self._add_diagnostic(
                error,
                message=f"Parse error: {str(error)}",
            )

            return True

        return _on_parse_error

    def _get_unimplemented_declared_rules(self) -> list[str]:
        declared_only: list[str] = []
        for name, definitions in self._symbol_table.definitions.items():
            rule_defs = [d for d in definitions if d.kind == Kind.RULE]
            if rule_defs and all(
                bool(d.directives & Directives.DECLARED) for d in rule_defs
            ):
                declared_only.append(name)
        return declared_only

    def _get_grammar_start_rules(self) -> str | list[str]:
        declared_only = set(self._get_unimplemented_declared_rules())
        rule_defs = self._symbol_table.get_rule_definitions()
        for definition in rule_defs:
            if (
                definition.name == "start"
                and not definition.children
                and definition.name not in declared_only
            ):
                return "start"

        return list(
            dict.fromkeys(
                definition.name
                for definition in rule_defs
                if not definition.children and definition.name not in declared_only
            )
        )

    def _load_document_grammar(self) -> None:
        result = validate_runtime_grammar(self, self._lint_directives)
        self._compiled_lark = result.compiled_lark
        self._diagnostics.extend(result.diagnostics)

    def _parse_grammar(self) -> None:
        """Parse the Lark grammar and extract basic structure."""
        self._parsed_tree = PARSER.parse(
            self.source,
            on_error=self._on_parse_error_handler(),
        )

    def _build_ast(self) -> None:
        """Transform the parse tree into an AST."""
        if self._parsed_tree:
            self._ast = AST_BUILDER.build(self._parsed_tree)

    def _collect_definitions(self) -> None:
        """Extract rules, terminals, and imports from the source."""
        if self._ast:
            self._symbol_table.collect_definitions(self._ast, lines=self.lines)

    def _validate_definitions(self) -> None:
        self._symbol_table.validate_definitions()

        for error, _ in self._symbol_table.definition_errors:
            self._add_diagnostic(
                error,
                message=str(error),
            )

    def _collect_references(self) -> None:
        if self._ast:
            self._symbol_table.collect_references(self._ast)

    def _validate_references(self) -> None:
        self._symbol_table.validate_references()

        for error, *_ in self._symbol_table.reference_errors:
            self._add_diagnostic(
                error,
                message=str(error),
            )

    def _add_diagnostic(
        self,
        error: Exception,
        severity: DiagnosticSeverity | None = DiagnosticSeverity.Error,
        message: str | None = None,
    ) -> None:
        """Add a diagnostic to the list."""
        raw_line = getattr(error, "line", None)
        raw_col = getattr(error, "column", None)
        default_width = 1

        if isinstance(error, UnexpectedInput):
            line = (raw_line - 1) if isinstance(raw_line, int) else 0
            col = (raw_col - 1) if isinstance(raw_col, int) else 0
            token = getattr(error, "token", None)
            if isinstance(token, Token) and token.type != "$END" and token.value:
                default_width = max(1, len(token.value.splitlines()[0]))
        elif raw_line is None and raw_col is None:
            match = _GRAMMAR_ERROR_LOCATION_RE.search(str(error))
            if match:
                line = int(match.group(1)) - 1
                col = int(match.group(2)) - 1
            else:
                line = 0
                col = 0
        else:
            line = raw_line if isinstance(raw_line, int) else 0
            col = raw_col if isinstance(raw_col, int) else 0

        # Ensure line and column are within bounds
        line = max(0, line)
        if self.lines:
            line = min(line, len(self.lines) - 1)
            line_text = self.lines[line]
        else:
            line = 0
            line_text = ""

        col = max(0, min(col, len(line_text)))
        width = getattr(error, "width", default_width)

        diagnostic = Diagnostic(
            range=Range(
                start=Position(line=line, character=col),
                end=Position(line=line, character=col + width),
            ),
            message=(
                message if message else str(error) + "\n" + str(error.__traceback__)
            ),
            severity=severity,
            source="lark-parser-language-server",
        )
        self._diagnostics.append(diagnostic)

    def get_diagnostics(self) -> list[Diagnostic]:
        """Get all non-suppressed diagnostics for this document."""
        return self._lint_directives.filter_diagnostics(self._diagnostics)

    def _is_in_non_symbol_token(self, line: int, column: int) -> bool:
        """Return True if 0-based (line, column) lies inside a comment or literal."""
        try:
            for token in PARSER.lex(self.source, dont_ignore=True):
                if token.type not in _NON_SYMBOL_TOKEN_TYPES:
                    continue
                start_line = (token.line or 1) - 1
                start_col = (token.column or 1) - 1
                end_line = (token.end_line or token.line or 1) - 1
                end_col = (
                    token.end_column or ((token.column or 1) + len(token.value))
                ) - 1
                if (start_line, start_col) <= (line, column) < (end_line, end_col):
                    return True
            return False
        except LarkError:
            return _is_in_line_comment_or_string(self.lines[line], column)

    def get_symbol_at_position(
        self, line: int, column: int
    ) -> tuple[str, int, int] | None:
        """Get the symbol at the given position."""
        if line < 0 or line >= len(self.lines):
            return None

        line_text = self.lines[line]
        if column < 0 or column > len(line_text):
            return None

        probe_col = column - 1 if column == len(line_text) and column > 0 else column
        if column < len(line_text) and self._is_in_non_symbol_token(line, column):
            return None
        if column == len(line_text) and self._is_in_non_symbol_token(line, probe_col):
            return None

        # Find word boundaries
        start = column
        while start > 0 and (
            line_text[start - 1].isalnum() or line_text[start - 1] == "_"
        ):
            start -= 1

        end = column
        while end < len(line_text) and (
            line_text[end].isalnum() or line_text[end] == "_"
        ):
            end += 1

        if start == end:
            return None

        # Ignore directive keywords such as %import, %ignore, %declare
        if start > 0 and line_text[start - 1] == "%":
            return None

        return (line_text[start:end], start, end)

    def get_import_path_at_position(
        self,
        line: int,
        column: int,
    ) -> tuple[Import, Range] | None:
        """Return ``(Import, Range)`` if cursor sits on a module path segment."""
        if self._ast is None:
            return None
        cursor = SymbolPosition(line=line, column=column)
        for stmt in self._ast.statements:
            if not isinstance(stmt, Import) or not stmt.path_tokens:
                continue
            for path_tok in stmt.path_tokens:
                tok_range = SymbolRange.from_token(path_tok, use_clean_name=False)
                if cursor in tok_range:
                    return (stmt, tok_range.to_lsp_range())
        return None

    def _resolve_import_alias_origin(
        self,
        cursor: SymbolPosition,
    ) -> Location | None:
        if self._workspace_index is None or self._ast is None:
            return None
        for stmt in self._ast.statements:
            if not isinstance(stmt, Import) or stmt.alias is None:
                continue
            sym_tok = stmt.symbols[0]
            if cursor not in SymbolRange.from_token(sym_tok):
                continue
            _, target_doc = self._workspace_index.resolve_import_module(self, stmt.path)
            if target_doc is None:
                continue
            origin = self._workspace_index.resolve_symbol_origin(
                target_doc, str(sym_tok)
            )
            if origin is not None:
                origin_doc, origin_def = origin
                return origin_def.to_lsp_location(
                    origin_doc.uri, use_selection_range=True
                )
        return None

    def _find_local_param_definition(
        self,
        symbol_name: str,
        cursor: SymbolPosition,
    ) -> Location | None:
        for definitions in self._symbol_table.definitions.values():
            for definition in definitions:
                if definition.directives & Directives.IMPORTED:
                    continue
                children = definition.children or {}
                if symbol_name in children and cursor in definition.range:
                    return children[symbol_name][0].to_lsp_location(
                        self.uri, use_selection_range=True
                    )
        return None

    def get_definition_location_at(
        self,
        line: int,
        column: int,
    ) -> Location | None:
        """Resolve Go to Definition at ``(line, column)`` including imports and params."""
        # 1. Module path segment in %import
        import_path_hit = self.get_import_path_at_position(line, column)
        if import_path_hit is not None and self._workspace_index is not None:
            imp_node, _ = import_path_hit
            resolved = self._workspace_index.resolver.resolve(
                imp_node.path, self._source_path
            )
            if resolved.target_uri is not None:
                return Location(
                    uri=resolved.target_uri,
                    range=Range(
                        start=Position(line=0, character=0),
                        end=Position(line=0, character=0),
                    ),
                )
            return None

        symbol_info = self.get_symbol_at_position(line, column)
        if symbol_info is None:
            return None
        symbol_name, *_ = symbol_info

        # 2. Local template parameter {x} (skip Directives.IMPORTED alias children)
        cursor = SymbolPosition(line=line, column=column)
        param_loc = self._find_local_param_definition(symbol_name, cursor)
        if param_loc is not None:
            return param_loc

        # 3. Cross-file imported symbol (from %import line or rule usage)
        if self._workspace_index is not None:
            # Handle cursor on original symbol name in `%import mod.ORIG -> ALIAS`
            alias_loc = self._resolve_import_alias_origin(cursor)
            if alias_loc is not None:
                return alias_loc

            origin = self._workspace_index.resolve_symbol_origin(
                self, symbol_name, prefer_imported=False
            )
            if origin is not None:
                origin_doc, origin_def = origin
                return origin_def.to_lsp_location(
                    origin_doc.uri, use_selection_range=True
                )

        # 4. Local definition fallback
        definition = self._symbol_table.get_definition(symbol_name)
        return (
            definition.to_lsp_location(self.uri, use_selection_range=True)
            if definition
            else None
        )

    def _resolve_definition_at(
        self,
        symbol_name: str,
        line: int,
        column: int,
    ) -> Definition | None:
        """Resolve a local parameter definition at (line, column), or global symbol."""
        cursor = SymbolPosition(line=line, column=column)
        for definitions in self._symbol_table.definitions.values():
            for definition in definitions:
                children = definition.children or {}
                if symbol_name in children and cursor in definition.range:
                    return children[symbol_name][0]

        symbols = self._symbol_table[symbol_name]
        return symbols[0] if symbols else None

    def get_definition_location(self, symbol_name: str) -> Location | None:
        """Get the definition location of a symbol."""
        definition = self._symbol_table.get_definition(symbol_name)

        return definition.to_lsp_location(uri=self.uri) if definition else None

    def get_references(self, symbol_name: str) -> list[Location]:
        """Get all reference locations of a symbol."""
        references = self._symbol_table.references.get(symbol_name, [])
        return [reference.to_lsp_location(uri=self.uri) for reference in references]

    def get_document_symbols(self) -> list[DocumentSymbol]:
        """Get document symbols for outline view."""
        sym_table = self._effective_symbol_table()
        return [
            definition.to_lsp_document_symbol()
            for symbol_definitions in sym_table.definitions.values()
            for definition in symbol_definitions
        ]

    def get_folding_ranges(self) -> list[FoldingRange]:
        """Get syntax-aware folding ranges for this document."""
        return compute_folding_ranges(self._effective_ast(), self.lines)

    def get_semantic_tokens(
        self,
        range_: Range | None = None,
    ) -> SemanticTokens:
        """Get semantic tokens for this document or a requested range."""
        return compute_semantic_tokens(self, range_=range_)

    def get_document_improvements(self) -> list[dict[str, Any]]:
        """Return non-intrusive structural improvements for ``lark/documentImprovements``."""
        return list(self._improvements)

    def get_document_imports(self) -> list[dict[str, Any]]:
        """Return structured JSON-serializable import metadata for ``lark/documentImports``."""
        if self._ast is None:
            return []

        def _ser_range(lsp_range: Range) -> dict[str, dict[str, int]]:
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

        results: list[dict[str, Any]] = []
        for stmt in self._ast.statements:
            if not isinstance(stmt, Import):
                continue

            resolved_uri: str | None = None
            is_stdlib = False
            is_relative = stmt.path.startswith(".")
            target_doc: LarkDocument | None = None
            if self._workspace_index is not None:
                resolved, target_doc = self._workspace_index.resolve_import_module(
                    self, stmt.path
                )
                resolved_uri = resolved.target_uri
                is_stdlib = resolved.is_stdlib
                is_relative = resolved.is_relative

            symbols_payload: list[dict[str, Any]] = []
            for sym_tok in stmt.symbols:
                sym_name = str(sym_tok)
                alias_name = str(stmt.alias) if stmt.alias is not None else None
                sel_tok = stmt.alias if stmt.alias is not None else sym_tok
                target_range: dict[str, dict[str, int]] | None = None
                sym_target_uri: str | None = resolved_uri
                if target_doc is not None and self._workspace_index is not None:
                    origin = self._workspace_index.resolve_symbol_origin(
                        target_doc, sym_name
                    )
                    if origin is not None:
                        sym_target_uri = origin[0].uri
                        target_range = _ser_range(
                            origin[1].selection_range.to_lsp_range()
                        )
                elif target_doc is not None:
                    defs = target_doc._symbol_table.definitions.get(sym_name) or []
                    if defs:
                        target_range = _ser_range(
                            defs[0].selection_range.to_lsp_range()
                        )

                symbols_payload.append(
                    {
                        "name": sym_name,
                        "alias": alias_name,
                        "kind": "rule" if sym_tok.type == "RULE" else "terminal",
                        "selectionRange": _ser_range(
                            SymbolRange.from_token(sel_tok).to_lsp_range()
                        ),
                        "targetUri": sym_target_uri,
                        "targetRange": target_range,
                    }
                )

            results.append(
                {
                    "path": stmt.path,
                    "resolvedUri": resolved_uri,
                    "isStdlib": is_stdlib,
                    "isRelative": is_relative,
                    "range": _ser_range(
                        SymbolRange.from_meta(stmt.meta).to_lsp_range()
                    ),
                    "symbols": symbols_payload,
                }
            )

        return results

    def _logical_prefix_before_cursor(self, line: int, col: int) -> str:
        r"""Reconstruct the logical line prefix before ``(line, col)`` across ``\`` continuations."""
        if line < 0 or line >= len(self.lines):
            return ""
        clamped_col = max(0, min(col, len(self.lines[line])))
        chunks = [self.lines[line][:clamped_col]]
        prev_idx = line - 1
        while prev_idx >= 0:
            prev_text = self.lines[prev_idx].rstrip()
            if prev_text.endswith("\\"):
                chunks.append(prev_text[:-1])
                prev_idx -= 1
            else:
                break
        chunks.reverse()
        return "".join(chunks)

    def _get_module_symbol_completions(
        self,
        module_path: str,
        *,
        exclude: set[str] | None = None,
    ) -> list[CompletionItem]:
        """Return completion items for rules/terminals exported by ``module_path``."""
        if self._workspace_index is None:
            return []
        _, target_doc = self._workspace_index.resolve_import_module(self, module_path)
        if target_doc is None:
            return []

        excluded = exclude or set()
        items: list[CompletionItem] = []
        for name, defs in target_doc._symbol_table.definitions.items():
            if not defs or name in excluded:
                continue
            item = defs[0].to_lsp_completion_item()
            item.documentation = MarkupContent(
                kind=MarkupKind.Markdown,
                value=defs[0].documentation,
            )
            items.append(item)
        return items

    def _get_import_completions(self, prefix: str) -> list[CompletionItem] | None:
        """Return contextual completions when cursor is inside an ``%import`` statement."""
        list_match = _IMPORT_LIST_CTX_RE.match(prefix)
        if list_match:
            mod_path = list_match.group(1)
            already_listed = set(_IMPORT_LIST_ITEM_RE.findall(list_match.group(2)))
            return self._get_module_symbol_completions(mod_path, exclude=already_listed)

        path_match = _IMPORT_PATH_CTX_RE.match(prefix)
        if not path_match or self._workspace_index is None:
            return None

        raw = path_match.group(1)
        if "." in raw and not raw.endswith("."):
            parent_mod = raw.rsplit(".", 1)[0]
            if parent_mod.strip("."):
                _, target_doc = self._workspace_index.resolve_import_module(
                    self, parent_mod
                )
                if target_doc is not None:
                    return self._get_module_symbol_completions(parent_mod)
        elif raw.endswith(".") and raw.strip("."):
            parent_mod = raw[:-1]
            _, target_doc = self._workspace_index.resolve_import_module(
                self, parent_mod
            )
            if target_doc is not None:
                return self._get_module_symbol_completions(parent_mod)

        relative_only = raw.startswith(".")
        modules = self._workspace_index.list_importable_modules(
            self._source_path, relative_only=relative_only
        )
        items: list[CompletionItem] = []
        for mod_name, is_stdlib in modules:
            insert_name = (
                mod_name[1:] if raw == "." and mod_name.startswith(".") else mod_name
            )
            items.append(
                CompletionItem(
                    label=mod_name,
                    insert_text=insert_name,
                    kind=CompletionItemKind.Module,
                    detail=(
                        "Lark standard library grammar"
                        if is_stdlib
                        else "Workspace Lark grammar"
                    ),
                )
            )
        return items

    def _get_param_completions(
        self,
        cursor: SymbolPosition,
    ) -> tuple[list[CompletionItem], set[str]]:
        completions: list[CompletionItem] = []
        param_names: set[str] = set()
        for definitions in self._symbol_table.definitions.values():
            for definition in definitions:
                if definition.directives & Directives.IMPORTED:
                    continue
                children = definition.children or {}
                if not (children and cursor in definition.range):
                    continue
                for p_name in children:
                    if p_name not in param_names:
                        param_names.add(p_name)
                        completions.append(
                            CompletionItem(
                                label=p_name,
                                kind=CompletionItemKind.TypeParameter,
                                detail="Template parameter",
                                sort_text=f"0_{p_name}",
                            )
                        )
        return completions, param_names

    def get_completions(self, line: int, col: int) -> list[CompletionItem]:
        """Get context-aware completion suggestions at the given position."""
        prefix = self._logical_prefix_before_cursor(line, col)
        import_items = self._get_import_completions(prefix)
        if import_items is not None:
            return import_items

        cursor = SymbolPosition(line=line, column=col)
        completions, param_names = self._get_param_completions(cursor)

        for name, definitions in self._effective_symbol_table().definitions.items():
            if not definitions or name in param_names:
                continue
            item = definitions[0].to_lsp_completion_item()
            item.sort_text = f"1_{name}"
            completions.append(item)

        has_leading_percent = False
        if 0 <= line < len(self.lines):
            line_text = self.lines[line]
            word_start = max(0, min(col, len(line_text)))
            while word_start > 0 and (
                line_text[word_start - 1].isalnum() or line_text[word_start - 1] == "_"
            ):
                word_start -= 1
            has_leading_percent = word_start > 0 and line_text[word_start - 1] == "%"

        for keyword in KEYWORDS:
            item = keyword.to_lsp_completion_item(
                include_prefix=True,
                has_leading_percent=has_leading_percent,
            )
            item.sort_text = f"2_{keyword.name}"
            completions.append(item)

        return completions

    def get_hover_info(self, line: int, column: int) -> Hover | None:
        """Get hover information for the symbol or import path at the given position."""
        # 1. Hover over %import module path
        import_path_hit = self.get_import_path_at_position(line, column)
        if import_path_hit is not None and self._workspace_index is not None:
            imp_node, lsp_range = import_path_hit
            resolved, target_doc = self._workspace_index.resolve_import_module(
                self, imp_node.path
            )
            if target_doc is not None:
                n_rules = len(target_doc._symbol_table.get_rule_definitions())
                n_terms = len(target_doc._symbol_table.get_terminal_definitions())
                kind_label = (
                    "Lark standard library grammar"
                    if resolved.is_stdlib
                    else "Workspace grammar"
                )
                filename = (
                    resolved.target_path.name
                    if resolved.target_path is not None
                    else imp_node.path
                )
                md = (
                    f"**Module `{imp_node.path}`** ({kind_label})\n\n"
                    f"* File: `{filename}`\n"
                    f"* Exports: {n_rules} rules, {n_terms} terminals"
                )
                return Hover(
                    contents=MarkupContent(kind=MarkupKind.Markdown, value=md),
                    range=lsp_range,
                )

        symbol_info = self.get_symbol_at_position(line, column)

        if symbol_info is None:
            return None

        symbol_name, start_column, end_column = symbol_info
        hover_range = Range(
            start=Position(line=line, character=start_column),
            end=Position(line=line, character=end_column),
        )

        symbol = self._resolve_definition_at(symbol_name, line, column)
        if symbol is None:
            return None

        # 2. Cross-file imported symbol hover with real CST snippet
        if (
            self._workspace_index is not None
            and bool(symbol.directives & Directives.IMPORTED)
            and isinstance(symbol.ast_node, Import)
        ):
            origin = self._workspace_index.resolve_symbol_origin(
                self, symbol_name, prefer_imported=True
            )
            if origin is not None and origin[0].uri != self.uri:
                origin_doc, origin_def = origin
                module_path = symbol.ast_node.path
                filename = (
                    origin_doc._source_path.name
                    if origin_doc._source_path is not None
                    else origin_doc.uri
                )
                extra_lines = [f"* Imported from `{module_path}` (`{filename}`)"]
                if origin_def.name != symbol_name:
                    extra_lines.append(f"* Aliased locally from `{origin_def.name}`")
                md = f"{origin_def.documentation}\n\n---\n\n" + "\n".join(extra_lines)
                return Hover(
                    contents=MarkupContent(kind=MarkupKind.Markdown, value=md),
                    range=hover_range,
                )

        return symbol.to_lsp_hover_info(range_=hover_range)

    def _get_formatter_config(self, options: FormattingOptions) -> FormatterConfig:
        """Resolve formatter config honoring project files over LSP fallback settings."""
        fallback = (
            self._workspace_index.format_settings
            if self._workspace_index is not None
            else None
        )
        return resolve_formatter_config(
            self._source_path,
            fallback_settings=fallback,
            options=options,
        )

    def format(self, options: FormattingOptions) -> list[TextEdit]:
        """Format the full document using lark-parser-formatter."""
        if not self.source:
            return []

        config = self._get_formatter_config(options)
        try:
            new_text = format_text(self.source, config)
        except FormatterError:
            return []

        if options.insert_final_newline is False:
            new_text = new_text.rstrip("\n")

        if new_text == self.source:
            return []

        source_lines = self.source.split("\n")
        full_range = Range(
            start=Position(line=0, character=0),
            end=Position(
                line=len(source_lines) - 1,
                character=len(source_lines[-1]),
            ),
        )
        return [TextEdit(range=full_range, new_text=new_text)]

    def format_range(
        self,
        range_: Range,
        options: FormattingOptions,
    ) -> list[TextEdit]:
        """Format only the top-level items overlapping ``range_``."""
        if not self.source:
            return []

        start_line = max(1, range_.start.line + 1)
        if range_.end.line > range_.start.line and range_.end.character == 0:
            end_line = range_.end.line
        else:
            end_line = range_.end.line + 1
        end_line = max(start_line, end_line)

        config = self._get_formatter_config(options)
        try:
            edit = compute_range_edit(self.source, start_line, end_line, config)
        except FormatterError:
            return []

        if edit is None:
            return []

        source_lines = self.source.split("\n")
        start_idx = edit.start_line - 1

        if edit.end_line < len(source_lines):
            end_pos = Position(line=edit.end_line, character=0)
            new_text = edit.new_text
            original_slice = "".join(
                f"{line}\n" for line in source_lines[start_idx : edit.end_line]
            )
        else:
            last_idx = len(source_lines) - 1
            end_pos = Position(line=last_idx, character=len(source_lines[last_idx]))
            new_text = (
                edit.new_text.rstrip("\n")
                if options.insert_final_newline is False
                else edit.new_text
            )
            original_slice = "\n".join(source_lines[start_idx:])

        if new_text == original_slice:
            return []

        return [
            TextEdit(
                range=Range(
                    start=Position(line=start_idx, character=0),
                    end=end_pos,
                ),
                new_text=new_text,
            )
        ]
