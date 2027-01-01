import logging
from collections.abc import Callable
from typing import Any

from lsprotocol.types import (
    INITIALIZE,
    TEXT_DOCUMENT_CODE_ACTION,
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
    WORKSPACE_CODE_LENS_REFRESH,
    WORKSPACE_DID_CHANGE_CONFIGURATION,
    WORKSPACE_DID_CHANGE_WATCHED_FILES,
    WORKSPACE_DID_CHANGE_WORKSPACE_FOLDERS,
    CodeAction,
    CodeActionKind,
    CodeActionOptions,
    CodeActionParams,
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
    Position,
    PrepareRenameParams,
    PrepareRenameResult_Type1,
    Range,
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
from pygls.exceptions import JsonRpcInvalidParams
from pygls.server import LanguageServer

from lark_parser_language_server import __version__
from lark_parser_language_server.analysis.aliases import compute_document_aliases
from lark_parser_language_server.code_lens import compute_code_lenses
from lark_parser_language_server.codegen.standalone_gen import (
    generate_standalone_artifact,
)
from lark_parser_language_server.codegen.transformer_gen import generate_python_stubs
from lark_parser_language_server.debugger.interactive_session import (
    InteractiveDebugManager,
)
from lark_parser_language_server.document import LarkDocument
from lark_parser_language_server.playground.runner import PlaygroundRunner
from lark_parser_language_server.refactoring.actions import execute_refactoring
from lark_parser_language_server.refactoring.quick_fixes import compute_code_actions
from lark_parser_language_server.rename import prepare_rename, rename_symbol
from lark_parser_language_server.scheduler import TwoPhaseAnalysisScheduler
from lark_parser_language_server.semantic_tokens import SEMANTIC_TOKENS_LEGEND
from lark_parser_language_server.tools.sentence_generator import (
    generate_sample_sentences,
)
from lark_parser_language_server.visualization.graphs import (
    build_dependency_graph,
    build_lalr_state_graph,
)
from lark_parser_language_server.visualization.railroad import build_railroad_model
from lark_parser_language_server.workspace import WorkspaceIndex, uri_to_path

DOCUMENT_IMPORTS_METHOD = "lark/documentImports"
DOCUMENT_IMPROVEMENTS_METHOD = "lark/documentImprovements"
REFACTORING_EDITS_METHOD = "lark/refactoringEdits"
RAILROAD_MODEL_METHOD = "lark/railroadModel"
DEPENDENCY_GRAPH_METHOD = "lark/dependencyGraph"
LALR_STATE_GRAPH_METHOD = "lark/lalrStateGraph"
PARSE_PREVIEW_METHOD = "lark/parsePreview"
DOCUMENT_ALIASES_METHOD = "lark/documentAliases"
GENERATE_PYTHON_STUBS_METHOD = "lark/generatePythonStubs"
GENERATE_STANDALONE_METHOD = "lark/generateStandalone"
GENERATE_SENTENCES_METHOD = "lark/generateSentences"
DEBUG_START_METHOD = "lark/debug/start"
DEBUG_STEP_METHOD = "lark/debug/step"
DEBUG_STATE_METHOD = "lark/debug/state"
DEBUG_STOP_METHOD = "lark/debug/stop"

logger = logging.getLogger(__name__)


def _to_plain_data(value: Any) -> Any:
    """Recursively convert ``pygls.protocol.Object`` (namedtuple) values to plain dicts/lists."""
    if hasattr(value, "_asdict"):
        return {k: _to_plain_data(v) for k, v in value._asdict().items()}
    if isinstance(value, dict):
        return {k: _to_plain_data(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_to_plain_data(item) for item in value]
    return value


def _extract_int_param(
    plain_params: Any, camel_key: str, snake_key: str, default: int
) -> int:
    raw = _extract_param(plain_params, camel_key, snake_key, default)
    return int(raw) if isinstance(raw, int) and not isinstance(raw, bool) else default


def _extract_opt_int_param(
    plain_params: Any, camel_key: str, snake_key: str
) -> int | None:
    raw = _extract_param(plain_params, camel_key, snake_key, None)
    return int(raw) if isinstance(raw, int) and not isinstance(raw, bool) else None


def _extract_float_param(
    plain_params: Any, camel_key: str, snake_key: str, default: float
) -> float:
    raw = _extract_param(plain_params, camel_key, snake_key, default)
    return (
        float(raw)
        if isinstance(raw, (int, float)) and not isinstance(raw, bool)
        else default
    )


def _extract_param(
    params: Any,
    camel_key: str,
    snake_key: str,
    default: Any = None,
) -> Any:
    """Read a request parameter supporting dict, ``pygls.protocol.Object``, and camel/snake case."""
    plain = _to_plain_data(params)
    if isinstance(plain, dict):
        if camel_key in plain:
            return plain[camel_key]
        if snake_key in plain:
            return plain[snake_key]
        return default
    if hasattr(params, camel_key):
        return _to_plain_data(getattr(params, camel_key))
    if hasattr(params, snake_key):
        return _to_plain_data(getattr(params, snake_key))
    return default


def _parse_lsp_range(raw_range: Any) -> Range:
    """Parse a dict or object LSP Range into ``lsprotocol.types.Range``."""
    if isinstance(raw_range, Range):
        return raw_range
    if isinstance(raw_range, dict):
        s = raw_range.get("start") or {}
        e = raw_range.get("end") or s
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
    if raw_range is not None:
        s = getattr(raw_range, "start", None)
        e = getattr(raw_range, "end", s)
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
    return Range(start=Position(0, 0), end=Position(0, 0))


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
        self.playground_runner = PlaygroundRunner()
        self.debug_manager = InteractiveDebugManager()
        self.documents: dict[str, LarkDocument] = self.workspace_index.open_documents
        self.scheduler = TwoPhaseAnalysisScheduler(
            workspace_index=self.workspace_index,
            publish_diagnostics=lambda uri: self._publish_diagnostics(uri),
            revalidate_dependents=lambda uri: self._revalidate_all_open_documents(
                exclude_uri=uri
            ),
            refresh_code_lenses=lambda: self._maybe_refresh_code_lenses(),
        )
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
            TEXT_DOCUMENT_CODE_ACTION: CodeActionOptions(
                code_action_kinds=[
                    CodeActionKind.QuickFix,
                    CodeActionKind.Refactor,
                    CodeActionKind.RefactorExtract,
                    CodeActionKind.RefactorInline,
                    CodeActionKind.RefactorRewrite,
                ],
                resolve_provider=False,
            ),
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
            TEXT_DOCUMENT_CODE_ACTION: self.code_action_handler(),
            TEXT_DOCUMENT_FORMATTING: self.document_formatting_handler(),
            TEXT_DOCUMENT_RANGE_FORMATTING: self.document_range_formatting_handler(),
            DOCUMENT_IMPORTS_METHOD: self.document_imports_handler(),
            DOCUMENT_IMPROVEMENTS_METHOD: self.document_improvements_handler(),
            REFACTORING_EDITS_METHOD: self.refactoring_edits_handler(),
            RAILROAD_MODEL_METHOD: self.railroad_model_handler(),
            DEPENDENCY_GRAPH_METHOD: self.dependency_graph_handler(),
            LALR_STATE_GRAPH_METHOD: self.lalr_state_graph_handler(),
            PARSE_PREVIEW_METHOD: self.parse_preview_handler(),
            DOCUMENT_ALIASES_METHOD: self.document_aliases_handler(),
            GENERATE_PYTHON_STUBS_METHOD: self.generate_python_stubs_handler(),
            GENERATE_STANDALONE_METHOD: self.generate_standalone_handler(),
            GENERATE_SENTENCES_METHOD: self.generate_sentences_handler(),
            DEBUG_START_METHOD: self.debug_start_handler(),
            DEBUG_STEP_METHOD: self.debug_step_handler(),
            DEBUG_STATE_METHOD: self.debug_state_handler(),
            DEBUG_STOP_METHOD: self.debug_stop_handler(),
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

    def _maybe_refresh_code_lenses(self) -> None:
        """Request a client CodeLens refresh when the client supports it."""
        try:
            caps = self.client_capabilities
            ws_caps = getattr(caps, "workspace", None) if caps else None
            cl_caps = getattr(ws_caps, "code_lens", None) if ws_caps else None
            if cl_caps is not None and getattr(cl_caps, "refresh_support", False):
                self.lsp.send_request(WORKSPACE_CODE_LENS_REFRESH)
        except (OSError, RuntimeError, AttributeError, TypeError, ValueError):
            logger.debug("Skipping workspace/codeLens/refresh", exc_info=True)

    def _apply_codelens_settings(self, settings: Any) -> None:
        codelens_enabled = _extract_lark_setting(
            settings, "lark.codeLens.references.enabled", None
        )
        if isinstance(codelens_enabled, bool):
            self.workspace_index.code_lens_references_enabled = codelens_enabled

        imp_lens = _extract_lark_setting(
            settings, "lark.codeLens.improvements.enabled", None
        )
        if isinstance(imp_lens, bool):
            self.workspace_index.code_lens_improvements_enabled = imp_lens

        playground_lens = _extract_lark_setting(
            settings, "lark.codeLens.playground.enabled", None
        )
        if isinstance(playground_lens, bool):
            self.workspace_index.code_lens_playground_enabled = playground_lens

    def _apply_debounce_settings(self, settings: Any) -> None:
        diag_ms = _extract_lark_setting(
            settings, "lark.analysis.diagnosticsDebounce", None
        )
        if isinstance(diag_ms, int) and not isinstance(diag_ms, bool) and diag_ms >= 0:
            self.workspace_index.diagnostics_debounce_ms = diag_ms

        model_ms = _extract_lark_setting(settings, "lark.analysis.modelDebounce", None)
        if (
            isinstance(model_ms, int)
            and not isinstance(model_ms, bool)
            and model_ms >= 0
        ):
            self.workspace_index.model_debounce_ms = model_ms

    def _apply_settings(self, settings: Any) -> bool:
        """Apply Lark workspace settings and return True if re-analysis is needed."""
        needs_reanalysis = False
        import_paths = _extract_lark_setting(settings, "lark.grammar.importPaths", None)
        if isinstance(import_paths, list):
            normalized = [str(p) for p in import_paths if isinstance(p, str)]
            if normalized != self.workspace_index.import_paths:
                self.workspace_index.import_paths = normalized
                needs_reanalysis = True

        self._apply_codelens_settings(settings)

        parser_mode = _extract_lark_setting(settings, "lark.analysis.parser", None)
        if parser_mode in {"earley", "lalr", "both"}:
            if parser_mode != self.workspace_index.analysis_parser:
                self.workspace_index.analysis_parser = parser_mode
                needs_reanalysis = True

        start_rules = _extract_lark_setting(settings, "lark.analysis.startRules", None)
        if isinstance(start_rules, list):
            norm_starts = [str(r) for r in start_rules if isinstance(r, str) and r]
            if norm_starts and norm_starts != self.workspace_index.analysis_start_rules:
                self.workspace_index.analysis_start_rules = norm_starts
                needs_reanalysis = True

        self._apply_debounce_settings(settings)

        dismissed = _extract_lark_setting(settings, "lark.improvements.dismissed", None)
        if isinstance(dismissed, dict):
            self.workspace_index.dismissed_improvements = {
                str(k): {str(i) for i in v}
                for k, v in dismissed.items()
                if isinstance(v, list)
            }

        fmt_settings = _extract_lark_setting(settings, "lark.format", None)
        if isinstance(fmt_settings, dict):
            self.workspace_index.format_settings = dict(fmt_settings)

        return needs_reanalysis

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
            self.scheduler.on_did_open(document.uri, document.text)

        return _did_open

    def did_change_handler(self) -> Callable[[DidChangeTextDocumentParams], None]:
        def _did_change(params: DidChangeTextDocumentParams) -> None:
            """Handle document changes.

            With TextDocumentSyncKind.Full configured, we receive the entire
            document content on every change, not just the incremental changes.
            """
            uri = params.text_document.uri
            if uri in self.documents:
                for change in params.content_changes:
                    if hasattr(change, "text"):
                        self.scheduler.on_did_change(uri, change.text)

        return _did_change

    def did_close_handler(self) -> Callable[[DidCloseTextDocumentParams], None]:
        def _did_close(params: DidCloseTextDocumentParams) -> None:
            """Handle document close."""
            uri = params.text_document.uri
            self.scheduler.cancel(uri)
            self.debug_manager.close_document(uri)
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

    def _extract_document_uri(self, params: Any) -> str | None:
        if isinstance(params, dict):
            td = params.get("textDocument") or params.get("text_document")
            if isinstance(td, dict):
                raw_uri = td.get("uri")
                return raw_uri if isinstance(raw_uri, str) else None
            return None
        td = getattr(params, "textDocument", None) or getattr(
            params, "text_document", None
        )
        if td is not None:
            raw_uri = getattr(td, "uri", None)
            return raw_uri if isinstance(raw_uri, str) else None
        return None

    def document_imports_handler(self) -> Callable[[Any], list[dict[str, Any]]]:
        def _document_imports(params: Any) -> list[dict[str, Any]]:
            """Return structured import metadata for ``lark/documentImports``."""
            uri = self._extract_document_uri(params)
            if uri is None or uri not in self.documents:
                return []
            return self.documents[uri].get_document_imports()

        return _document_imports

    def code_action_handler(
        self,
    ) -> Callable[[CodeActionParams], list[CodeAction]]:
        def _code_action(params: CodeActionParams) -> list[CodeAction]:
            """Provide Quick Fixes and AST refactoring CodeActions."""
            uri = params.text_document.uri
            if uri not in self.documents:
                return []
            return compute_code_actions(
                self.workspace_index,
                self.documents[uri],
                params.range,
                params.context,
            )

        return _code_action

    def _require_open_document(self, params: Any) -> tuple[Any, LarkDocument]:
        plain_params = _to_plain_data(params)
        uri = self._extract_document_uri(plain_params)
        if uri is None or uri not in self.documents:
            raise JsonRpcInvalidParams(message="Document is not open or missing URI.")
        return plain_params, self.documents[uri]

    def refactoring_edits_handler(self) -> Callable[[Any], WorkspaceEdit]:
        def _refactoring_edits(params: Any) -> WorkspaceEdit:
            """Compute validated WorkspaceEdit for ``lark/refactoringEdits``."""
            plain_params, doc = self._require_open_document(params)

            if isinstance(plain_params, dict):
                action = plain_params.get("action")
                raw_range = plain_params.get("range")
                raw_options = plain_params.get("options")
            else:
                action = getattr(params, "action", None)
                raw_range = getattr(params, "range", None)
                raw_options = getattr(params, "options", None)

            if not isinstance(action, str) or not action:
                raise JsonRpcInvalidParams(message="Missing 'action' parameter.")

            options = _to_plain_data(raw_options)
            lsp_range = _parse_lsp_range(raw_range)
            return execute_refactoring(
                self.workspace_index,
                doc,
                action,
                lsp_range,
                options if isinstance(options, dict) else None,
            )

        return _refactoring_edits

    def document_improvements_handler(self) -> Callable[[Any], list[dict[str, Any]]]:
        def _document_improvements(params: Any) -> list[dict[str, Any]]:
            """Return structural improvements for ``lark/documentImprovements``."""
            uri = self._extract_document_uri(params)
            if uri is None or uri not in self.documents:
                return []
            return self.documents[uri].get_document_improvements()

        return _document_improvements

    def railroad_model_handler(self) -> Callable[[Any], dict[str, Any]]:
        def _railroad_model(params: Any) -> dict[str, Any]:
            """Return normalized EBNF railroad diagrams for ``lark/railroadModel``."""
            plain_params, doc = self._require_open_document(params)
            rule_name = _extract_param(plain_params, "ruleName", "rule_name", None)
            include_terminals = bool(
                _extract_param(
                    plain_params, "includeTerminals", "include_terminals", True
                )
            )
            expand_templates = bool(
                _extract_param(
                    plain_params, "expandTemplates", "expand_templates", True
                )
            )
            include_imported = bool(
                _extract_param(
                    plain_params, "includeImported", "include_imported", False
                )
            )
            return build_railroad_model(
                self.workspace_index,
                doc,
                rule_name=rule_name
                if isinstance(rule_name, str) and rule_name
                else None,
                include_terminals=include_terminals,
                expand_templates=expand_templates,
                include_imported=include_imported,
            )

        return _railroad_model

    def dependency_graph_handler(self) -> Callable[[Any], dict[str, Any]]:
        def _dependency_graph(params: Any) -> dict[str, Any]:
            """Return symbol dependency graph with Tarjan SCCs for ``lark/dependencyGraph``."""
            plain_params, doc = self._require_open_document(params)
            include_terminals = bool(
                _extract_param(
                    plain_params, "includeTerminals", "include_terminals", True
                )
            )
            include_imported = bool(
                _extract_param(
                    plain_params, "includeImported", "include_imported", True
                )
            )
            return build_dependency_graph(
                self.workspace_index,
                doc,
                include_terminals=include_terminals,
                include_imported=include_imported,
            )

        return _dependency_graph

    def lalr_state_graph_handler(self) -> Callable[[Any], dict[str, Any]]:
        def _lalr_state_graph(params: Any) -> dict[str, Any]:
            """Return deterministic LALR(1) state graph for ``lark/lalrStateGraph``."""
            plain_params, doc = self._require_open_document(params)
            rule_filter = _extract_param(
                plain_params, "ruleFilter", "rule_filter", None
            )
            max_states = _extract_param(plain_params, "maxStates", "max_states", 250)
            return build_lalr_state_graph(
                self.workspace_index,
                doc,
                rule_filter=(
                    rule_filter
                    if isinstance(rule_filter, str) and rule_filter
                    else None
                ),
                max_states=(
                    int(max_states)
                    if isinstance(max_states, int) and not isinstance(max_states, bool)
                    else 250
                ),
            )

        return _lalr_state_graph

    def parse_preview_handler(self) -> Callable[[Any], dict[str, Any]]:
        def _parse_preview(params: Any) -> dict[str, Any]:
            """Run cached in-memory parse preview for ``lark/parsePreview``."""
            plain_params, doc = self._require_open_document(params)
            input_text = _extract_param(plain_params, "inputText", "input_text", None)
            if input_text is None:
                input_text = _extract_param(plain_params, "input", "input", "")
            start_rule = _extract_param(plain_params, "startRule", "start_rule", None)
            parser = _extract_param(plain_params, "parser", "parser", "earley")
            lexer = _extract_param(plain_params, "lexer", "lexer", "auto")
            ambiguity = _extract_param(
                plain_params, "ambiguity", "ambiguity", "resolve"
            )
            keep_all_tokens = bool(
                _extract_param(plain_params, "keepAllTokens", "keep_all_tokens", False)
            )
            maybe_placeholders = bool(
                _extract_param(
                    plain_params, "maybePlaceholders", "maybe_placeholders", False
                )
            )
            raw_timeout = _extract_param(plain_params, "timeoutMs", "timeout_ms", 2000)
            timeout_ms = (
                int(raw_timeout)
                if isinstance(raw_timeout, int) and not isinstance(raw_timeout, bool)
                else 2000
            )
            return self.playground_runner.run(
                self.workspace_index,
                doc,
                input_text=str(input_text),
                start_rule=(
                    str(start_rule)
                    if isinstance(start_rule, str) and start_rule
                    else None
                ),
                parser=str(parser) if isinstance(parser, str) else "earley",
                lexer=str(lexer) if isinstance(lexer, str) else "auto",
                ambiguity=str(ambiguity) if isinstance(ambiguity, str) else "resolve",
                keep_all_tokens=keep_all_tokens,
                maybe_placeholders=maybe_placeholders,
                timeout_ms=timeout_ms,
            )

        return _parse_preview

    def document_aliases_handler(self) -> Callable[[Any], dict[str, Any]]:
        def _document_aliases(params: Any) -> dict[str, Any]:
            """Return tree-node and alias API for ``lark/documentAliases``."""
            plain_params, doc = self._require_open_document(params)
            include_imported = bool(
                _extract_param(
                    plain_params, "includeImported", "include_imported", True
                )
            )
            keep_all_tokens = bool(
                _extract_param(plain_params, "keepAllTokens", "keep_all_tokens", False)
            )
            return compute_document_aliases(
                self.workspace_index,
                doc,
                include_imported=include_imported,
                keep_all_tokens=keep_all_tokens,
            )

        return _document_aliases

    def generate_python_stubs_handler(self) -> Callable[[Any], dict[str, Any]]:
        def _generate_python_stubs(params: Any) -> dict[str, Any]:
            """Generate typed Python stubs for ``lark/generatePythonStubs``."""
            plain_params, doc = self._require_open_document(params)
            raw_style = _extract_param(plain_params, "style", "style", None)
            style = "transformer" if raw_style is None else str(raw_style)
            class_name = _extract_param(plain_params, "className", "class_name", None)
            include_imported = bool(
                _extract_param(
                    plain_params, "includeImported", "include_imported", True
                )
            )
            keep_all_tokens = bool(
                _extract_param(plain_params, "keepAllTokens", "keep_all_tokens", False)
            )
            include_docstrings = bool(
                _extract_param(
                    plain_params, "includeDocstrings", "include_docstrings", True
                )
            )
            with_meta = bool(
                _extract_param(plain_params, "withMeta", "with_meta", False)
            )
            return generate_python_stubs(
                self.workspace_index,
                doc,
                style=style,
                class_name=(
                    str(class_name)
                    if isinstance(class_name, str) and class_name
                    else None
                ),
                include_imported=include_imported,
                keep_all_tokens=keep_all_tokens,
                include_docstrings=include_docstrings,
                with_meta=with_meta,
            )

        return _generate_python_stubs

    def generate_standalone_handler(self) -> Callable[[Any], dict[str, Any]]:
        def _generate_standalone(params: Any) -> dict[str, Any]:
            """Generate standalone Python parser or JSON LALR table."""
            plain_params, doc = self._require_open_document(params)
            output_format = _extract_param(plain_params, "format", "format", "python")
            raw_starts = _extract_param(plain_params, "startRules", "start_rules", None)
            start_rules = (
                [str(r) for r in raw_starts if isinstance(r, str) and r]
                if isinstance(raw_starts, list)
                else None
            )
            lexer = _extract_param(plain_params, "lexer", "lexer", "contextual")
            compress = bool(_extract_param(plain_params, "compress", "compress", False))
            keep_all_tokens = bool(
                _extract_param(plain_params, "keepAllTokens", "keep_all_tokens", False)
            )
            maybe_placeholders = bool(
                _extract_param(
                    plain_params, "maybePlaceholders", "maybe_placeholders", False
                )
            )
            return generate_standalone_artifact(
                self.workspace_index,
                doc,
                output_format=(
                    str(output_format) if isinstance(output_format, str) else "python"
                ),
                start_rules=start_rules,
                lexer=str(lexer) if isinstance(lexer, str) else "contextual",
                compress=compress,
                keep_all_tokens=keep_all_tokens,
                maybe_placeholders=maybe_placeholders,
            )

        return _generate_standalone

    def generate_sentences_handler(self) -> Callable[[Any], dict[str, Any]]:
        def _generate_sentences(params: Any) -> dict[str, Any]:
            """Generate sample input sentences for ``lark/generateSentences``."""
            plain_params, doc = self._require_open_document(params)
            start_rule = _extract_param(plain_params, "startRule", "start_rule", None)
            join_with = _extract_param(plain_params, "joinWith", "join_with", None)
            return generate_sample_sentences(
                self.workspace_index,
                doc,
                start_rule=(
                    str(start_rule)
                    if isinstance(start_rule, str) and start_rule
                    else None
                ),
                count=_extract_int_param(plain_params, "count", "count", 10),
                max_depth=_extract_int_param(plain_params, "maxDepth", "max_depth", 15),
                max_repeat=_extract_int_param(
                    plain_params, "maxRepeat", "max_repeat", 3
                ),
                convergence_factor=_extract_float_param(
                    plain_params, "convergenceFactor", "convergence_factor", 0.6
                ),
                seed=_extract_opt_int_param(plain_params, "seed", "seed"),
                join_with=str(join_with) if isinstance(join_with, str) else None,
                ascii_only=bool(
                    _extract_param(plain_params, "asciiOnly", "ascii_only", True)
                ),
                verify_parse=bool(
                    _extract_param(plain_params, "verifyParse", "verify_parse", True)
                ),
                include_invalid=bool(
                    _extract_param(
                        plain_params, "includeInvalid", "include_invalid", False
                    )
                ),
            )

        return _generate_sentences

    def debug_start_handler(self) -> Callable[[Any], dict[str, Any]]:
        def _debug_start(params: Any) -> dict[str, Any]:
            """Start an interactive LALR(1) debug session for ``lark/debug/start``."""
            plain_params, doc = self._require_open_document(params)
            input_text = _extract_param(plain_params, "input", "input", None)
            if input_text is None:
                input_text = _extract_param(plain_params, "inputText", "input_text", "")
            start_rule = _extract_param(plain_params, "startRule", "start_rule", None)
            parser = _extract_param(plain_params, "parser", "parser", "lalr")
            lexer = _extract_param(plain_params, "lexer", "lexer", "contextual")
            keep_all_tokens = bool(
                _extract_param(plain_params, "keepAllTokens", "keep_all_tokens", False)
            )
            breakpoints = _extract_param(
                plain_params, "breakpoints", "breakpoints", None
            )
            return self.debug_manager.start(
                self.workspace_index,
                doc,
                input_text=str(input_text),
                start_rule=(
                    str(start_rule)
                    if isinstance(start_rule, str) and start_rule
                    else None
                ),
                parser=str(parser) if isinstance(parser, str) else "lalr",
                lexer=str(lexer) if isinstance(lexer, str) else "contextual",
                keep_all_tokens=keep_all_tokens,
                breakpoints=breakpoints,
            )

        return _debug_start

    def debug_step_handler(self) -> Callable[[Any], dict[str, Any]]:
        def _debug_step(params: Any) -> dict[str, Any]:
            """Advance an interactive debug session for ``lark/debug/step``."""
            plain_params = _to_plain_data(params)
            session_id = _extract_param(plain_params, "sessionId", "session_id", "")
            granularity = _extract_param(
                plain_params, "granularity", "granularity", "micro"
            )
            breakpoints = _extract_param(
                plain_params, "breakpoints", "breakpoints", None
            )
            return self.debug_manager.step(
                str(session_id),
                granularity=(
                    str(granularity) if isinstance(granularity, str) else "micro"
                ),
                breakpoints=breakpoints,
            )

        return _debug_step

    def debug_state_handler(self) -> Callable[[Any], dict[str, Any]]:
        def _debug_state(params: Any) -> dict[str, Any]:
            """Return current debug snapshot for ``lark/debug/state``."""
            plain_params = _to_plain_data(params)
            session_id = _extract_param(plain_params, "sessionId", "session_id", "")
            breakpoints = _extract_param(
                plain_params, "breakpoints", "breakpoints", None
            )
            return self.debug_manager.state(str(session_id), breakpoints=breakpoints)

        return _debug_state

    def debug_stop_handler(self) -> Callable[[Any], dict[str, Any]]:
        def _debug_stop(params: Any) -> dict[str, Any]:
            """Terminate an interactive debug session for ``lark/debug/stop``."""
            plain_params = _to_plain_data(params)
            session_id = _extract_param(plain_params, "sessionId", "session_id", "")
            return self.debug_manager.stop(str(session_id))

        return _debug_stop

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
