import logging
from collections.abc import Callable
from typing import Any

from lsprotocol.types import (
    INITIALIZE,
    TEXT_DOCUMENT_CODE_LENS,
    TEXT_DOCUMENT_COMPLETION,
    TEXT_DOCUMENT_DEFINITION,
    TEXT_DOCUMENT_DID_CHANGE,
    TEXT_DOCUMENT_DID_CLOSE,
    TEXT_DOCUMENT_DID_OPEN,
    TEXT_DOCUMENT_DOCUMENT_SYMBOL,
    TEXT_DOCUMENT_FOLDING_RANGE,
    TEXT_DOCUMENT_FORMATTING,
    TEXT_DOCUMENT_HOVER,
    TEXT_DOCUMENT_PREPARE_RENAME,
    TEXT_DOCUMENT_RANGE_FORMATTING,
    TEXT_DOCUMENT_REFERENCES,
    TEXT_DOCUMENT_RENAME,
    TEXT_DOCUMENT_SEMANTIC_TOKENS_FULL,
    TEXT_DOCUMENT_SEMANTIC_TOKENS_RANGE,
    WORKSPACE_DID_CHANGE_CONFIGURATION,
    WORKSPACE_DID_CHANGE_WATCHED_FILES,
    WORKSPACE_DID_CHANGE_WORKSPACE_FOLDERS,
    CodeLens,
    CodeLensOptions,
    CodeLensParams,
    CompletionList,
    CompletionOptions,
    CompletionParams,
    DidChangeConfigurationParams,
    DidChangeTextDocumentParams,
    DidChangeWatchedFilesParams,
    DidChangeWorkspaceFoldersParams,
    DidCloseTextDocumentParams,
    DidOpenTextDocumentParams,
    DocumentFormattingParams,
    DocumentRangeFormattingParams,
    DocumentSymbol,
    DocumentSymbolParams,
    FoldingRange,
    FoldingRangeParams,
    Hover,
    HoverParams,
    InitializeParams,
    Location,
    PrepareRenameParams,
    PrepareRenameResult_Type1,
    ReferenceParams,
    RenameOptions,
    RenameParams,
    SemanticTokens,
    SemanticTokensParams,
    SemanticTokensRangeParams,
    TextDocumentPositionParams,
    TextDocumentSyncKind,
    TextEdit,
    WorkspaceEdit,
)
from pygls.server import LanguageServer

from lark_parser_language_server import __version__
from lark_parser_language_server.code_lens import compute_code_lenses
from lark_parser_language_server.document import LarkDocument
from lark_parser_language_server.rename import prepare_rename, rename_symbol
from lark_parser_language_server.semantic_tokens import SEMANTIC_TOKENS_LEGEND
from lark_parser_language_server.workspace import WorkspaceIndex, uri_to_path

DOCUMENT_IMPORTS_METHOD = "lark/documentImports"

logger = logging.getLogger(__name__)


def _extract_lark_setting(settings: Any, dotted_key: str, default: Any = None) -> Any:
    """Read a setting from either nested dicts or flat dotted keys."""
    if settings is None:
        return default
    if isinstance(settings, dict):
        if dotted_key in settings:
            return settings[dotted_key]
        current: Any = settings
        for part in dotted_key.split("."):
            if isinstance(current, dict) and part in current:
                current = current[part]
            else:
                return default
        return current
    return default


class LarkLanguageServer(LanguageServer):
    """Language Server for Lark grammar files.

    This server is configured to use TextDocumentSyncKind.Full, which means:
    - When a file is edited, the server receives the ENTIRE file content
    - Not just the incremental changes/diffs
    - This simplifies document handling but uses more bandwidth
    - Perfect for grammar files which are typically not huge
    """

    def __init__(self) -> None:
        super().__init__(
            "lark-parser-language-server",
            __version__,
            text_document_sync_kind=TextDocumentSyncKind.Full,
        )
        self.workspace_index = WorkspaceIndex()
        self.documents: dict[str, LarkDocument] = self.workspace_index.open_documents
        self._setup_features()

    @property
    def _feature_options_map(self) -> dict[str, Any]:
        """Return optional registration options per LSP feature."""
        return {
            TEXT_DOCUMENT_COMPLETION: CompletionOptions(
                trigger_characters=[".", "%", "("]
            ),
            TEXT_DOCUMENT_SEMANTIC_TOKENS_FULL: SEMANTIC_TOKENS_LEGEND,
            TEXT_DOCUMENT_SEMANTIC_TOKENS_RANGE: SEMANTIC_TOKENS_LEGEND,
            TEXT_DOCUMENT_RENAME: RenameOptions(prepare_provider=True),
            TEXT_DOCUMENT_CODE_LENS: CodeLensOptions(resolve_provider=False),
        }

    @property
    def _features_map(self) -> dict[str, Callable]:
        """Return a mapping of LSP features to their handlers."""
        return {
            INITIALIZE: self.initialize_handler(),
            WORKSPACE_DID_CHANGE_WORKSPACE_FOLDERS: (
                self.did_change_workspace_folders_handler()
            ),
            WORKSPACE_DID_CHANGE_CONFIGURATION: self.did_change_configuration_handler(),
            WORKSPACE_DID_CHANGE_WATCHED_FILES: self.did_change_watched_files_handler(),
            TEXT_DOCUMENT_DID_OPEN: self.did_open_handler(),
            TEXT_DOCUMENT_DID_CHANGE: self.did_change_handler(),
            TEXT_DOCUMENT_DID_CLOSE: self.did_close_handler(),
            TEXT_DOCUMENT_COMPLETION: self.completion_handler(),
            TEXT_DOCUMENT_HOVER: self.hover_handler(),
            TEXT_DOCUMENT_DEFINITION: self.definition_handler(),
            TEXT_DOCUMENT_REFERENCES: self.references_handler(),
            TEXT_DOCUMENT_DOCUMENT_SYMBOL: self.document_symbol_handler(),
            TEXT_DOCUMENT_FOLDING_RANGE: self.folding_range_handler(),
            TEXT_DOCUMENT_SEMANTIC_TOKENS_FULL: self.semantic_tokens_full_handler(),
            TEXT_DOCUMENT_SEMANTIC_TOKENS_RANGE: self.semantic_tokens_range_handler(),
            TEXT_DOCUMENT_PREPARE_RENAME: self.prepare_rename_handler(),
            TEXT_DOCUMENT_RENAME: self.rename_handler(),
            TEXT_DOCUMENT_CODE_LENS: self.code_lens_handler(),
            TEXT_DOCUMENT_FORMATTING: self.document_formatting_handler(),
            TEXT_DOCUMENT_RANGE_FORMATTING: self.document_range_formatting_handler(),
            DOCUMENT_IMPORTS_METHOD: self.document_imports_handler(),
        }

    def _setup_features(self) -> None:
        """Set up LSP features by registering their handlers."""
        options_map = self._feature_options_map
        for feature, handler in self._features_map.items():
            options = options_map.get(feature)
            if options is not None:
                self.feature(feature, options)(handler)
            else:
                self.feature(feature)(handler)

    def _publish_diagnostics(self, uri: str) -> None:
        """Publish diagnostics for a document."""
        if uri in self.documents:
            diagnostics = self.documents[uri].get_diagnostics()
            self.publish_diagnostics(uri, diagnostics)

    def _apply_settings(self, settings: Any) -> bool:
        """Apply Lark workspace settings and return True if ``import_paths`` changed."""
        changed_imports = False
        import_paths = _extract_lark_setting(settings, "lark.grammar.importPaths", None)
        if isinstance(import_paths, list):
            normalized = [str(p) for p in import_paths if isinstance(p, str)]
            if normalized != self.workspace_index.import_paths:
                self.workspace_index.import_paths = normalized
                changed_imports = True

        codelens_enabled = _extract_lark_setting(
            settings, "lark.codeLens.references.enabled", None
        )
        if isinstance(codelens_enabled, bool):
            self.workspace_index.code_lens_references_enabled = codelens_enabled

        return changed_imports

    def _revalidate_all_open_documents(self, *, exclude_uri: str | None = None) -> None:
        for uri in list(self.documents.keys()):
            if uri == exclude_uri:
                continue
            doc = self.documents.get(uri)
            if doc is not None:
                self.workspace_index.open_document(uri, doc.source)
                self._publish_diagnostics(uri)

    def initialize_handler(self) -> Callable[[InitializeParams], None]:
        def _initialize(params: InitializeParams) -> None:
            """Initialize workspace roots and initial settings."""
            roots = []
            if params.workspace_folders:
                for folder in params.workspace_folders:
                    path = uri_to_path(folder.uri)
                    if path is not None:
                        roots.append(path)
            elif params.root_uri:
                path = uri_to_path(params.root_uri)
                if path is not None:
                    roots.append(path)
            self.workspace_index.workspace_roots = roots
            if params.initialization_options:
                self._apply_settings(params.initialization_options)

        return _initialize

    def did_change_workspace_folders_handler(
        self,
    ) -> Callable[[DidChangeWorkspaceFoldersParams], None]:
        def _did_change_folders(params: DidChangeWorkspaceFoldersParams) -> None:
            """Update workspace roots when folders are added or removed."""
            current = set(self.workspace_index.workspace_roots)
            for folder in params.event.removed:
                path = uri_to_path(folder.uri)
                if path is not None:
                    current.discard(path)
            for folder in params.event.added:
                path = uri_to_path(folder.uri)
                if path is not None:
                    current.add(path)
            self.workspace_index.workspace_roots = sorted(current)

        return _did_change_folders

    def did_change_configuration_handler(
        self,
    ) -> Callable[[DidChangeConfigurationParams], None]:
        def _did_change_config(params: DidChangeConfigurationParams) -> None:
            """Apply updated configuration and re-validate documents if needed."""
            if self._apply_settings(params.settings):
                self._revalidate_all_open_documents()

        return _did_change_config

    def did_change_watched_files_handler(
        self,
    ) -> Callable[[DidChangeWatchedFilesParams], None]:
        def _did_change_watched(params: DidChangeWatchedFilesParams) -> None:
            """Invalidate cached disk files and re-validate open documents."""
            for change in params.changes:
                self.workspace_index.invalidate_path(change.uri)
            self._revalidate_all_open_documents()

        return _did_change_watched

    def did_open_handler(self) -> Callable[[DidOpenTextDocumentParams], None]:
        def _did_open(params: DidOpenTextDocumentParams) -> None:
            """Handle document open."""
            document = params.text_document
            self.workspace_index.open_document(document.uri, document.text)
            self._publish_diagnostics(document.uri)

        return _did_open

    def did_change_handler(self) -> Callable[[DidChangeTextDocumentParams], None]:
        def _did_change(params: DidChangeTextDocumentParams) -> None:
            """Handle document changes.

            With TextDocumentSyncKind.Full configured, we receive the entire
            document content on every change, not just the incremental changes.
            """
            uri = params.text_document.uri
            if uri in self.documents:
                updated = False
                for change in params.content_changes:
                    if hasattr(change, "text"):
                        self.workspace_index.update_document(uri, change.text)
                        self._publish_diagnostics(uri)
                        updated = True
                if updated and len(self.documents) > 1:
                    self._revalidate_all_open_documents(exclude_uri=uri)

        return _did_change

    def did_close_handler(self) -> Callable[[DidCloseTextDocumentParams], None]:
        def _did_close(params: DidCloseTextDocumentParams) -> None:
            """Handle document close."""
            uri = params.text_document.uri
            self.workspace_index.close_document(uri)

        return _did_close

    def completion_handler(
        self,
    ) -> Callable[[CompletionParams], CompletionList]:
        def _completion(params: CompletionParams) -> CompletionList:
            """Provide completion suggestions."""
            uri = params.text_document.uri
            if uri not in self.documents:
                return CompletionList(is_incomplete=False, items=[])

            document = self.documents[uri]
            position = params.position
            items = document.get_completions(position.line, position.character)

            return CompletionList(is_incomplete=False, items=items)

        return _completion

    def hover_handler(self) -> Callable[[HoverParams], Hover | None]:
        def _hover(params: HoverParams) -> Hover | None:
            """Provide hover information."""
            uri = params.text_document.uri
            if uri not in self.documents:
                return None

            document = self.documents[uri]
            position = params.position
            return document.get_hover_info(position.line, position.character)

        return _hover

    def definition_handler(
        self,
    ) -> Callable[[TextDocumentPositionParams], Location | None]:
        def _definition(
            params: TextDocumentPositionParams,
        ) -> Location | None:
            """Go to definition across local and imported grammars."""
            uri = params.text_document.uri
            if uri not in self.documents:
                return None

            document = self.documents[uri]
            position = params.position
            return document.get_definition_location_at(
                position.line, position.character
            )

        return _definition

    def references_handler(self) -> Callable[[ReferenceParams], list[Location]]:
        def _references(params: ReferenceParams) -> list[Location]:
            """Find references across the workspace import graph."""
            uri = params.text_document.uri
            if uri not in self.documents:
                return []

            document = self.documents[uri]
            position = params.position
            symbol_info = document.get_symbol_at_position(
                position.line, position.character
            )

            if not symbol_info:
                return []

            symbol_name, *_ = symbol_info
            if not symbol_name:
                return []

            return self.workspace_index.find_all_references(
                document,
                symbol_name,
                include_declaration=params.context.include_declaration,
            )

        return _references

    def document_symbol_handler(
        self,
    ) -> Callable[[DocumentSymbolParams], list[DocumentSymbol]]:
        def _document_symbol(
            params: DocumentSymbolParams,
        ) -> list[DocumentSymbol]:
            """Provide document symbols for outline view."""
            uri = params.text_document.uri
            if uri not in self.documents:
                return []

            document = self.documents[uri]
            return document.get_document_symbols()

        return _document_symbol

    def folding_range_handler(
        self,
    ) -> Callable[[FoldingRangeParams], list[FoldingRange]]:
        def _folding_range(params: FoldingRangeParams) -> list[FoldingRange]:
            """Provide folding ranges for a document."""
            uri = params.text_document.uri
            if uri not in self.documents:
                return []

            return self.documents[uri].get_folding_ranges()

        return _folding_range

    def semantic_tokens_full_handler(
        self,
    ) -> Callable[[SemanticTokensParams], SemanticTokens]:
        def _semantic_tokens_full(params: SemanticTokensParams) -> SemanticTokens:
            """Provide semantic tokens for the full document."""
            uri = params.text_document.uri
            if uri not in self.documents:
                return SemanticTokens(data=[])

            return self.documents[uri].get_semantic_tokens()

        return _semantic_tokens_full

    def semantic_tokens_range_handler(
        self,
    ) -> Callable[[SemanticTokensRangeParams], SemanticTokens]:
        def _semantic_tokens_range(
            params: SemanticTokensRangeParams,
        ) -> SemanticTokens:
            """Provide semantic tokens for a range of the document."""
            uri = params.text_document.uri
            if uri not in self.documents:
                return SemanticTokens(data=[])

            return self.documents[uri].get_semantic_tokens(range_=params.range)

        return _semantic_tokens_range

    def prepare_rename_handler(
        self,
    ) -> Callable[[PrepareRenameParams], PrepareRenameResult_Type1 | None]:
        def _prepare_rename(
            params: PrepareRenameParams,
        ) -> PrepareRenameResult_Type1 | None:
            """Validate whether a symbol at cursor can be renamed."""
            uri = params.text_document.uri
            if uri not in self.documents:
                return None
            return prepare_rename(
                self.workspace_index,
                self.documents[uri],
                params.position.line,
                params.position.character,
            )

        return _prepare_rename

    def rename_handler(self) -> Callable[[RenameParams], WorkspaceEdit]:
        def _rename(params: RenameParams) -> WorkspaceEdit:
            """Rename a symbol safely across the workspace import graph."""
            uri = params.text_document.uri
            if uri not in self.documents:
                return WorkspaceEdit(changes={})
            return rename_symbol(
                self.workspace_index,
                self.documents[uri],
                params.position.line,
                params.position.character,
                params.new_name,
            )

        return _rename

    def code_lens_handler(self) -> Callable[[CodeLensParams], list[CodeLens]]:
        def _code_lens(params: CodeLensParams) -> list[CodeLens]:
            """Provide reference-count and override/extend CodeLenses."""
            uri = params.text_document.uri
            if uri not in self.documents:
                return []
            return compute_code_lenses(self.workspace_index, self.documents[uri])

        return _code_lens

    def document_imports_handler(self) -> Callable[[Any], list[dict[str, Any]]]:
        def _document_imports(params: Any) -> list[dict[str, Any]]:
            """Return structured import metadata for ``lark/documentImports``."""
            uri: str | None = None
            if isinstance(params, dict):
                td = params.get("textDocument") or params.get("text_document")
                if isinstance(td, dict):
                    raw_uri = td.get("uri")
                    uri = raw_uri if isinstance(raw_uri, str) else None
            else:
                td = getattr(params, "textDocument", None) or getattr(
                    params, "text_document", None
                )
                if td is not None:
                    raw_uri = getattr(td, "uri", None)
                    uri = raw_uri if isinstance(raw_uri, str) else None

            if uri is None or uri not in self.documents:
                return []

            return self.documents[uri].get_document_imports()

        return _document_imports

    def document_formatting_handler(
        self,
    ) -> Callable[[DocumentFormattingParams], list[TextEdit]]:
        def _document_formatting(
            params: DocumentFormattingParams,
        ) -> list[TextEdit]:
            """Format the document."""
            uri = params.text_document.uri
            if uri not in self.documents:
                return []

            return self.documents[uri].format(options=params.options)

        return _document_formatting

    def document_range_formatting_handler(
        self,
    ) -> Callable[[DocumentRangeFormattingParams], list[TextEdit]]:
        def _document_range_formatting(
            params: DocumentRangeFormattingParams,
        ) -> list[TextEdit]:
            """Format a selected range of the document."""
            uri = params.text_document.uri
            if uri not in self.documents:
                return []

            return self.documents[uri].format_range(
                range_=params.range,
                options=params.options,
            )

        return _document_range_formatting
