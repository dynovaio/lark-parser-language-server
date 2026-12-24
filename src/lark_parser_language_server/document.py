import logging
import re
import traceback
from collections.abc import Callable
from pathlib import Path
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
    Diagnostic,
    DiagnosticSeverity,
    DocumentSymbol,
    FormattingOptions,
    Hover,
    Location,
    Position,
    Range,
    TextEdit,
)
from pygls.uris import to_fs_path

from lark_parser_language_server.parser import PARSER
from lark_parser_language_server.symbol_table import SymbolTable
from lark_parser_language_server.symbol_table.flags import Directives, Kind
from lark_parser_language_server.symbol_table.symbol import (
    KEYWORDS,
    Definition,
)
from lark_parser_language_server.symbol_table.symbol import (
    Position as SymbolPosition,
)
from lark_parser_language_server.syntax_tree import AST_BUILDER, Ast

logger = logging.getLogger(__name__)

_GRAMMAR_ERROR_LOCATION_RE = re.compile(r"\bat line (\d+) column (\d+)\b")
_NON_SYMBOL_TOKEN_TYPES = frozenset({"COMMENT", "STRING", "REGEXP"})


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
    _ast: Ast | None

    def __init__(self, uri: str, source: str) -> None:
        self.uri = uri
        self.source = source
        self.lines = source.splitlines()
        self._source_path = self._resolve_source_path()
        self._symbol_table = SymbolTable()
        self._parsed_tree = None
        self._diagnostics = []
        self._ast = None
        self._analyze()

    def _resolve_source_path(self) -> Path | None:
        if urlparse(self.uri).scheme != "file":
            return None
        fs_path = to_fs_path(self.uri)
        return Path(fs_path) if fs_path is not None else None

    def _analyze(self) -> None:
        try:
            self._parse_grammar()
            self._build_ast()
            self._collect_definitions()
            self._validate_definitions()
            self._collect_references()
            self._validate_references()
            if not self._diagnostics:
                self._load_document_grammar()
        except Exception as error:
            logger.exception("Error analyzing document %s", self.uri)
            logger.debug("Traceback: %s", traceback.format_exc())
            self._add_diagnostic(
                error,
                message=f"Error analyzing document: {str(error)}",
            )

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
        kwargs: dict[str, str] = {}

        if self._source_path is not None:
            kwargs["source_path"] = str(self._source_path)
        else:
            logger.warning(
                "Could not resolve filesystem path for document %s. "
                "Relative grammar imports may not work.",
                self.uri,
            )

        start_rules = self._get_grammar_start_rules()

        # Lark's grammar loader performs additional validation that is not
        # covered by the document parser, including import resolution.
        # Normalize CRLF to LF (matching Python universal-newline file reads)
        # and use Earley + dynamic start rules to avoid false errors on
        # Windows buffers, start-less sub-grammars, and non-LALR grammars.
        normalized_source = self.source.replace("\r\n", "\n")
        for rule_name in self._get_unimplemented_declared_rules():
            normalized_source += f"\n%override {rule_name}:"
        try:
            Lark(
                normalized_source,
                parser="earley",
                start=start_rules,
                **kwargs,
            )
        except (LarkError, OSError) as error:
            logger.debug(
                "Grammar validation failed for document %s: %s",
                self.uri,
                error,
            )
            self._add_diagnostic(
                error,
                message=f"Grammar error: {error}",
            )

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
        """Get all diagnostics for this document."""
        return self._diagnostics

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
        if column < 0 or column >= len(line_text):
            return None

        if self._is_in_non_symbol_token(line, column):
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
        return [
            definition.to_lsp_document_symbol()
            for symbol_definitions in self._symbol_table.definitions.values()
            for definition in symbol_definitions
        ]

    def get_completions(self, line: int, col: int) -> list[CompletionItem]:
        """Get completion suggestions at the given position."""
        completions = [
            definitions[0].to_lsp_completion_item()
            for definitions in self._symbol_table.definitions.values()
            if definitions
        ]

        has_leading_percent = False
        if 0 <= line < len(self.lines):
            line_text = self.lines[line]
            clamped_col = max(0, min(col, len(line_text)))
            word_start = clamped_col
            while word_start > 0 and (
                line_text[word_start - 1].isalnum() or line_text[word_start - 1] == "_"
            ):
                word_start -= 1
            has_leading_percent = word_start > 0 and line_text[word_start - 1] == "%"

        for keyword in KEYWORDS:
            completions.append(
                keyword.to_lsp_completion_item(
                    include_prefix=True,
                    has_leading_percent=has_leading_percent,
                ),
            )

        return completions

    def get_hover_info(self, line: int, column: int) -> Hover | None:
        """Get hover information for the symbol at the given position."""
        symbol_info = self.get_symbol_at_position(line, column)

        if symbol_info is None:
            return None

        symbol_name, start_column, end_column = symbol_info

        symbol = self._resolve_definition_at(symbol_name, line, column)
        if symbol is None:
            return None

        return symbol.to_lsp_hover_info(
            range_=Range(
                start=Position(line=line, character=start_column),
                end=Position(line=line, character=end_column),
            )
        )

    def _get_formatter_config(self, options: FormattingOptions) -> FormatterConfig:
        """Discover project formatter config and apply LSP editor options."""
        return FormatterConfig.discover(self._source_path).with_lsp_options(
            tab_size=options.tab_size,
            insert_spaces=options.insert_spaces,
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
