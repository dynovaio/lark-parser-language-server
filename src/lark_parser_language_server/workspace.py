"""Workspace indexing, multi-file import resolution, and cross-file symbol graph."""

from __future__ import annotations

import logging
import os
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal
from urllib.parse import urlparse

import lark
from lsprotocol.types import Location
from pygls.uris import from_fs_path, to_fs_path

from lark_parser_language_server.symbol_table.flags import Directives
from lark_parser_language_server.symbol_table.symbol import Definition, Range
from lark_parser_language_server.syntax_tree.nodes import Import

if TYPE_CHECKING:
    from lark_parser_language_server.document import LarkDocument

logger = logging.getLogger(__name__)

STDLIB_GRAMMARS_DIR: Path = Path(lark.__file__).resolve().parent / "grammars"
STDLIB_MODULES: frozenset[str] = frozenset(
    p.stem for p in STDLIB_GRAMMARS_DIR.glob("*.lark")
)
_IGNORED_DIRS: frozenset[str] = frozenset(
    {
        ".git",
        ".venv",
        "node_modules",
        "__pycache__",
        "bundled",
        "dist",
        "build",
        ".tox",
    }
)


def uri_to_path(uri: str) -> Path | None:
    """Convert a ``file://`` URI to a resolved filesystem ``Path``."""
    if urlparse(uri).scheme != "file":
        return None
    fs_path = to_fs_path(uri)
    return Path(fs_path).resolve() if fs_path is not None else None


@dataclass(frozen=True)
class ResolvedImport:
    """Result of resolving a Lark ``%import`` module path."""

    module_path: str
    target_path: Path | None
    target_uri: str | None
    is_stdlib: bool
    is_relative: bool


def _path_to_uri(path: Path) -> str:
    return from_fs_path(str(path.resolve()))


class ImportResolver:
    """Resolve Lark ``%import`` paths against workspace roots, ``import_paths``, and stdlib."""

    def __init__(
        self,
        workspace_index: WorkspaceIndex,
    ) -> None:
        self._index = workspace_index

    def get_effective_import_dirs(self, source_path: Path | None = None) -> list[Path]:
        """Return ordered non-stdlib search directories for absolute/library imports."""
        dirs: list[Path] = []
        seen: set[Path] = set()

        def _add(path: Path) -> None:
            resolved = path.resolve()
            if resolved not in seen:
                seen.add(resolved)
                dirs.append(resolved)

        for raw_dir in self._index.import_paths:
            candidate = Path(raw_dir)
            if candidate.is_absolute():
                _add(candidate)
            elif self._index.workspace_roots:
                for root in self._index.workspace_roots:
                    _add(root / candidate)
            elif source_path is not None:
                _add(source_path.parent / candidate)

        for root in self._index.workspace_roots:
            _add(root / "grammars")
            _add(root)

        if source_path is not None:
            _add(source_path.parent)

        return dirs

    def _file_exists(self, path: Path) -> bool:
        resolved = path.resolve()
        return self._index.has_open_path(resolved) or resolved.is_file()

    def resolve(self, module_path: str, source_path: Path | None) -> ResolvedImport:
        """Resolve a module path such as ``common``, ``.base``, or ``..shared.tokens``."""
        is_relative = module_path.startswith(".")
        if not module_path:
            return ResolvedImport(
                module_path=module_path,
                target_path=None,
                target_uri=None,
                is_stdlib=False,
                is_relative=False,
            )

        if is_relative:
            dots = len(module_path) - len(module_path.lstrip("."))
            rest = module_path.lstrip(".")
            parts = [p for p in rest.split(".") if p]
            if source_path is None or not parts:
                return ResolvedImport(
                    module_path=module_path,
                    target_path=None,
                    target_uri=None,
                    is_stdlib=False,
                    is_relative=True,
                )

            base_dir = source_path.resolve().parent
            for _ in range(max(0, dots - 1)):
                base_dir = base_dir.parent
            candidate = (base_dir.joinpath(*parts)).with_suffix(".lark").resolve()
            if self._file_exists(candidate):
                return ResolvedImport(
                    module_path=module_path,
                    target_path=candidate,
                    target_uri=_path_to_uri(candidate),
                    is_stdlib=False,
                    is_relative=True,
                )
            return ResolvedImport(
                module_path=module_path,
                target_path=None,
                target_uri=None,
                is_stdlib=False,
                is_relative=True,
            )

        parts = [p for p in module_path.split(".") if p]
        if not parts:
            return ResolvedImport(
                module_path=module_path,
                target_path=None,
                target_uri=None,
                is_stdlib=False,
                is_relative=False,
            )
        rel_file = Path(*parts).with_suffix(".lark")

        for search_dir in self.get_effective_import_dirs(source_path):
            candidate = (search_dir / rel_file).resolve()
            if self._file_exists(candidate):
                return ResolvedImport(
                    module_path=module_path,
                    target_path=candidate,
                    target_uri=_path_to_uri(candidate),
                    is_stdlib=False,
                    is_relative=False,
                )

        stdlib_candidate = (STDLIB_GRAMMARS_DIR / rel_file).resolve()
        if stdlib_candidate.is_file():
            return ResolvedImport(
                module_path=module_path,
                target_path=stdlib_candidate,
                target_uri=_path_to_uri(stdlib_candidate),
                is_stdlib=True,
                is_relative=False,
            )

        return ResolvedImport(
            module_path=module_path,
            target_path=None,
            target_uri=None,
            is_stdlib=False,
            is_relative=False,
        )


def _range_key(rng: Range) -> tuple[int, int, int, int]:
    return (
        rng.start.line,
        rng.start.column,
        rng.end.line,
        rng.end.column,
    )


def _location_key(loc: Location) -> tuple[str, int, int, int, int]:
    return (
        loc.uri,
        loc.range.start.line,
        loc.range.start.character,
        loc.range.end.line,
        loc.range.end.character,
    )


def _is_primary_definition(definition: Definition) -> bool:
    return not bool(
        definition.directives
        & (Directives.IMPORTED | Directives.OVERRIDED | Directives.EXTENDED)
    )


class WorkspaceIndex:
    """In-memory + disk-backed index of Lark grammar documents in a workspace."""

    workspace_roots: list[Path]
    import_paths: list[str]
    code_lens_references_enabled: bool
    code_lens_improvements_enabled: bool
    code_lens_playground_enabled: bool
    analysis_parser: Literal["earley", "lalr", "both"]
    analysis_start_rules: list[str]
    diagnostics_debounce_ms: int
    model_debounce_ms: int
    dismissed_improvements: dict[str, set[str]]
    format_settings: dict[str, Any]
    open_documents: dict[str, LarkDocument]
    _disk_cache: dict[Path, tuple[int, LarkDocument]]
    _loading_paths: set[Path]
    resolver: ImportResolver

    def __init__(
        self,
        workspace_roots: list[Path] | None = None,
        import_paths: list[str] | None = None,
        code_lens_references_enabled: bool = True,
    ) -> None:
        self.workspace_roots = [p.resolve() for p in (workspace_roots or [])]
        self.import_paths = list(import_paths or [])
        self.code_lens_references_enabled = code_lens_references_enabled
        self.code_lens_improvements_enabled = False
        self.code_lens_playground_enabled = False
        self.analysis_parser = "earley"
        self.analysis_start_rules = ["start"]
        self.diagnostics_debounce_ms = 100
        self.model_debounce_ms = 300
        self.dismissed_improvements = {}
        self.format_settings = {}
        self.open_documents = {}
        self._disk_cache = {}
        self._loading_paths = set()
        self.resolver = ImportResolver(self)

    def _get_open_document_by_path(self, path: Path) -> LarkDocument | None:
        resolved = path.resolve()
        for doc in self.open_documents.values():
            doc_path = getattr(doc, "_source_path", None)
            if doc_path is not None and doc_path.resolve() == resolved:
                return doc
        return None

    def has_open_path(self, path: Path) -> bool:
        """Return True if an open buffer corresponds to ``path``."""
        return self._get_open_document_by_path(path) is not None

    def open_document(
        self,
        uri: str,
        text: str,
        *,
        previous_doc: LarkDocument | None = None,
    ) -> LarkDocument:
        """Create and register an open document."""
        from lark_parser_language_server.document import LarkDocument

        doc = LarkDocument(uri, text, workspace_index=self, validate_runtime=True)
        if previous_doc is not None:
            doc.apply_fallback_snapshot(previous_doc)
        self.open_documents[uri] = doc
        return doc

    def update_document(self, uri: str, text: str) -> LarkDocument:
        """Update an open document in memory."""
        return self.open_document(uri, text)

    def close_document(self, uri: str) -> None:
        """Remove a closed document from the open buffers map."""
        self.open_documents.pop(uri, None)

    def invalidate_path(self, uri_or_path: str | Path) -> None:
        """Drop a cached disk document after a create/change/delete event."""
        if isinstance(uri_or_path, Path):
            target = uri_or_path.resolve()
        else:
            target = uri_to_path(uri_or_path)
        if target is not None:
            self._disk_cache.pop(target, None)

    def revalidate_open_documents(self) -> list[str]:
        """Re-analyze all open documents against current workspace state."""
        uris = list(self.open_documents.keys())
        for uri in uris:
            doc = self.open_documents.get(uri)
            if doc is None:
                continue
            self.open_document(uri, doc.source)
        return uris

    def get_document(self, uri: str) -> LarkDocument | None:
        """Return an open document or load a ``file://`` URI from disk."""
        if uri in self.open_documents:
            return self.open_documents[uri]
        path = uri_to_path(uri)
        if path is None:
            return None
        return self.get_or_load_by_path(path)

    def get_or_load_by_path(self, path: Path) -> LarkDocument | None:
        """Return an open document matching ``path`` or a cached lightweight disk parse."""
        resolved = path.resolve()
        open_doc = self._get_open_document_by_path(resolved)
        if open_doc is not None:
            return open_doc

        try:
            mtime_ns = resolved.stat().st_mtime_ns
        except OSError:
            self._disk_cache.pop(resolved, None)
            return None

        cached = self._disk_cache.get(resolved)
        if cached is not None and cached[0] == mtime_ns:
            return cached[1]

        try:
            source = resolved.read_text(encoding="utf-8")
        except OSError:
            self._disk_cache.pop(resolved, None)
            return None

        if resolved in self._loading_paths:
            return None

        from lark_parser_language_server.document import LarkDocument

        self._loading_paths.add(resolved)
        try:
            doc = LarkDocument(
                _path_to_uri(resolved),
                source,
                workspace_index=self,
                validate_runtime=False,
            )
        finally:
            self._loading_paths.discard(resolved)
        self._disk_cache[resolved] = (mtime_ns, doc)
        return doc

    def read_source_by_path(self, path: Path) -> str | None:
        """Read grammar text preferring open in-memory buffers over disk."""
        resolved = path.resolve()
        open_doc = self._get_open_document_by_path(resolved)
        if open_doc is not None:
            return open_doc.source
        try:
            return resolved.read_text(encoding="utf-8")
        except OSError:
            return None

    def build_lark_import_loader(
        self,
        source_path: Path | None,
    ) -> Callable[[str | None, str], tuple[str, str]]:
        """Build a Lark ``import_paths`` loader backed by open buffers and workspace dirs."""
        search_dirs = self.resolver.get_effective_import_dirs(source_path)

        def _loader(base_path: str | None, grammar_path: str) -> tuple[str, str]:
            if base_path is not None:
                candidate = (Path(base_path) / grammar_path).resolve()
                text = self.read_source_by_path(candidate)
                if text is not None:
                    return str(candidate), text
                raise FileNotFoundError(str(candidate))

            for search_dir in search_dirs:
                candidate = (search_dir / grammar_path).resolve()
                text = self.read_source_by_path(candidate)
                if text is not None:
                    return str(candidate), text
            raise FileNotFoundError(grammar_path)

        return _loader

    def scan_workspace_lark_files(self) -> list[Path]:
        """Discover ``.lark`` files across all workspace roots, ignoring build/cache dirs."""
        files: list[Path] = []
        seen: set[Path] = set()
        for root in self.workspace_roots:
            if not root.is_dir():
                continue
            for dirpath, dirnames, filenames in os.walk(root):
                dirnames[:] = [
                    d
                    for d in dirnames
                    if d not in _IGNORED_DIRS and not d.startswith(".git")
                ]
                for filename in filenames:
                    if not filename.endswith(".lark"):
                        continue
                    candidate = (Path(dirpath) / filename).resolve()
                    if candidate not in seen:
                        seen.add(candidate)
                        files.append(candidate)
        return sorted(files)

    def get_all_known_documents(self) -> list[LarkDocument]:
        """Return all open documents plus all discovered workspace ``.lark`` documents."""
        docs: dict[str, LarkDocument] = dict(self.open_documents)
        seen_paths: set[Path] = set()
        for doc in docs.values():
            src_path = getattr(doc, "_source_path", None)
            if src_path is not None:
                seen_paths.add(src_path.resolve())
        for path in self.scan_workspace_lark_files():
            if path in seen_paths:
                continue
            loaded = self.get_or_load_by_path(path)
            if loaded is not None:
                docs[loaded.uri] = loaded
                seen_paths.add(path)
        return list(docs.values())

    def resolve_import_module(
        self,
        doc: LarkDocument,
        module_path: str,
    ) -> tuple[ResolvedImport, LarkDocument | None]:
        """Resolve a module path from ``doc`` and load its target ``LarkDocument``."""
        resolved = self.resolver.resolve(
            module_path, getattr(doc, "_source_path", None)
        )
        if resolved.target_path is None:
            return resolved, None
        target_doc = self.get_or_load_by_path(resolved.target_path)
        return resolved, target_doc

    def _imported_origin_for_def(
        self,
        doc: LarkDocument,
        local_name: str,
        imp_def: Definition,
        visited: set[tuple[str, str]],
    ) -> tuple[LarkDocument, Definition] | None:
        imp_node = imp_def.ast_node
        if not isinstance(imp_node, Import):
            return None

        source_name = local_name
        if imp_node.alias is not None and str(imp_node.alias) == local_name:
            source_name = str(imp_node.symbols[0])

        _, target_doc = self.resolve_import_module(doc, imp_node.path)
        if target_doc is None:
            return None

        return self.resolve_symbol_origin(
            target_doc,
            source_name,
            prefer_imported=False,
            visited=visited,
        )

    def _resolve_aliased_import_origin(
        self,
        doc: LarkDocument,
        local_name: str,
        seen: set[tuple[str, str]],
    ) -> tuple[LarkDocument, Definition] | None:
        for defs in doc._symbol_table.definitions.values():
            for d in defs:
                if not (
                    (d.directives & Directives.IMPORTED)
                    and isinstance(d.ast_node, Import)
                    and d.ast_node.alias is not None
                    and any(str(s) == local_name for s in d.ast_node.symbols)
                ):
                    continue
                _, target_doc = self.resolve_import_module(doc, d.ast_node.path)
                if target_doc is not None:
                    return self.resolve_symbol_origin(
                        target_doc, local_name, prefer_imported=False, visited=seen
                    )
        return None

    def _first_imported_origin(
        self,
        doc: LarkDocument,
        local_name: str,
        imported_defs: list[Definition],
        seen: set[tuple[str, str]],
    ) -> tuple[LarkDocument, Definition]:
        for imp_def in imported_defs:
            origin = self._imported_origin_for_def(doc, local_name, imp_def, seen)
            if origin is not None:
                return origin
        return (doc, imported_defs[0])

    def resolve_symbol_origin(
        self,
        doc: LarkDocument,
        local_name: str,
        *,
        prefer_imported: bool = False,
        visited: set[tuple[str, str]] | None = None,
    ) -> tuple[LarkDocument, Definition] | None:
        """Follow ``%import`` (including aliases and ``%override``/``%extend``) to canonical origin."""
        seen = visited if visited is not None else set()
        visit_key = (doc.uri, local_name)
        if visit_key in seen:
            return None
        seen.add(visit_key)

        definitions = doc._symbol_table.definitions.get(local_name) or []
        if not definitions:
            return self._resolve_aliased_import_origin(doc, local_name, seen)

        imported_defs = [
            d for d in definitions if bool(d.directives & Directives.IMPORTED)
        ]
        primary_defs = [d for d in definitions if _is_primary_definition(d)]

        if prefer_imported and imported_defs:
            return self._first_imported_origin(doc, local_name, imported_defs, seen)
        if primary_defs:
            return (doc, primary_defs[0])
        if imported_defs:
            return self._first_imported_origin(doc, local_name, imported_defs, seen)
        return (doc, definitions[0])

    def _local_names_for_origin(
        self,
        candidate_doc: LarkDocument,
        origin_doc: LarkDocument,
        origin_name: str,
        visited: set[tuple[str, str]] | None = None,
    ) -> list[tuple[str, bool]]:
        """Return ``(local_name, is_aliased)`` pairs in ``candidate_doc`` referring to origin."""
        if candidate_doc.uri == origin_doc.uri:
            return [(origin_name, False)]

        results: list[tuple[str, bool]] = []
        seen_names: set[str] = set()
        for local_name, definitions in candidate_doc._symbol_table.definitions.items():
            for definition in definitions:
                if not (definition.directives & Directives.IMPORTED):
                    continue
                resolved_origin = self.resolve_symbol_origin(
                    candidate_doc,
                    local_name,
                    prefer_imported=True,
                    visited=set(visited) if visited else None,
                )
                if (
                    resolved_origin is not None
                    and resolved_origin[0].uri == origin_doc.uri
                    and resolved_origin[1].name == origin_name
                    and local_name not in seen_names
                ):
                    is_aliased = isinstance(definition.ast_node, Import) and (
                        definition.ast_node.alias is not None
                        and str(definition.ast_node.alias) == local_name
                        and str(definition.ast_node.symbols[0]) != local_name
                    )
                    seen_names.add(local_name)
                    results.append((local_name, is_aliased))
        return results

    def _collect_definition_references(
        self,
        candidate_doc: LarkDocument,
        definition: Definition,
        origin_name: str,
        local_name: str,
        is_aliased: bool,
        append: Callable[[Location], None],
    ) -> None:
        if definition.directives & Directives.IMPORTED:
            imp_node = definition.ast_node
            if not isinstance(imp_node, Import):
                return
            for sym_tok in imp_node.symbols:
                if str(sym_tok) == origin_name or (
                    not is_aliased and str(sym_tok) == local_name
                ):
                    append(
                        Location(
                            uri=candidate_doc.uri,
                            range=Range.from_token(sym_tok).to_lsp_range(),
                        )
                    )
            if (
                is_aliased
                and imp_node.alias is not None
                and str(imp_node.alias) == local_name
            ):
                append(
                    Location(
                        uri=candidate_doc.uri,
                        range=Range.from_token(imp_node.alias).to_lsp_range(),
                    )
                )
        elif definition.directives & (Directives.OVERRIDED | Directives.EXTENDED):
            append(
                definition.to_lsp_location(candidate_doc.uri, use_selection_range=True)
            )

    def find_all_references(
        self,
        doc: LarkDocument,
        symbol_name: str,
        *,
        include_declaration: bool = False,
    ) -> list[Location]:
        """Collect all references to ``symbol_name`` across the workspace import graph."""
        origin = self.resolve_symbol_origin(doc, symbol_name, prefer_imported=False)
        if origin is None:
            return [
                ref.to_lsp_location(uri=doc.uri)
                for ref in doc._symbol_table.references.get(symbol_name, [])
            ]

        origin_doc, origin_def = origin
        origin_name = origin_def.name
        locations: list[Location] = []
        seen: set[tuple[str, int, int, int, int]] = set()

        def _append(loc: Location) -> None:
            key = _location_key(loc)
            if key not in seen:
                seen.add(key)
                locations.append(loc)

        if include_declaration:
            _append(
                origin_def.to_lsp_location(origin_doc.uri, use_selection_range=True)
            )

        known_docs = self.get_all_known_documents()
        if all(d.uri != origin_doc.uri for d in known_docs):
            known_docs.append(origin_doc)

        for candidate_doc in known_docs:
            for local_name, is_aliased in self._local_names_for_origin(
                candidate_doc, origin_doc, origin_name
            ):
                for definition in candidate_doc._symbol_table.definitions.get(
                    local_name, []
                ):
                    if candidate_doc.uri == origin_doc.uri and definition is origin_def:
                        continue
                    self._collect_definition_references(
                        candidate_doc,
                        definition,
                        origin_name,
                        local_name,
                        is_aliased,
                        _append,
                    )
                for ref in candidate_doc._symbol_table.references.get(local_name, []):
                    _append(ref.to_lsp_location(uri=candidate_doc.uri))

        return locations

    def _scan_dir_modules(
        self,
        base_dir: Path,
        source_path: Path | None,
        *,
        prefix: str = "",
    ) -> list[str]:
        if not base_dir.is_dir():
            return []
        found: list[str] = []
        resolved_source = source_path.resolve() if source_path is not None else None
        for p in sorted(base_dir.rglob("*.lark")):
            if any(part in _IGNORED_DIRS for part in p.parts):
                continue
            if resolved_source is not None and p.resolve() == resolved_source:
                continue
            rel = p.relative_to(base_dir).with_suffix("")
            found.append(prefix + ".".join(rel.parts))
        return found

    def list_importable_modules(
        self,
        source_path: Path | None,
        *,
        relative_only: bool,
    ) -> list[tuple[str, bool]]:
        """Return ``(module_path, is_stdlib)`` candidates for contextual ``%import`` completion."""
        modules: dict[str, bool] = {}

        if relative_only:
            if source_path is not None:
                for mod_name in self._scan_dir_modules(
                    source_path.resolve().parent, source_path, prefix="."
                ):
                    modules[mod_name] = False
            return sorted(modules.items(), key=lambda item: item[0])

        for std_mod in sorted(STDLIB_MODULES):
            modules[std_mod] = True

        for search_dir in self.resolver.get_effective_import_dirs(source_path):
            for mod_name in self._scan_dir_modules(search_dir, source_path):
                modules.setdefault(mod_name, False)

        return sorted(modules.items(), key=lambda item: (not item[1], item[0]))
