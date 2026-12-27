"""Two-phase debounced analysis scheduler with snapshot resilience."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from lark_parser_language_server.workspace import WorkspaceIndex

logger = logging.getLogger(__name__)


class TwoPhaseAnalysisScheduler:
    """Schedule fast (syntax/AST) and deferred (LALR/regex/improvements) analysis."""

    def __init__(
        self,
        workspace_index: WorkspaceIndex,
        publish_diagnostics: Callable[[str], None],
        revalidate_dependents: Callable[[str], None] | None = None,
        refresh_code_lenses: Callable[[], None] | None = None,
    ) -> None:
        self._workspace = workspace_index
        self._publish = publish_diagnostics
        self._revalidate_dependents = revalidate_dependents
        self._refresh_code_lenses = refresh_code_lenses
        self._fast_handles: dict[str, asyncio.TimerHandle] = {}
        self._model_handles: dict[str, asyncio.TimerHandle] = {}
        self._versions: dict[str, int] = {}

    def _bump_version(self, uri: str) -> int:
        version = self._versions.get(uri, 0) + 1
        self._versions[uri] = version
        return version

    def cancel(self, uri: str) -> None:
        """Cancel any pending analysis timers for ``uri``."""
        fast = self._fast_handles.pop(uri, None)
        if fast is not None:
            fast.cancel()
        model = self._model_handles.pop(uri, None)
        if model is not None:
            model.cancel()

    def cancel_all(self) -> None:
        """Cancel all pending analysis timers across all URIs."""
        for uri in list({*self._fast_handles.keys(), *self._model_handles.keys()}):
            self.cancel(uri)

    def on_did_open(self, uri: str, text: str) -> None:
        """Analyze an opened document immediately (both phases) and publish."""
        self.cancel(uri)
        self._bump_version(uri)
        self._workspace.open_document(uri, text)
        self._publish(uri)

    def on_did_change(self, uri: str, text: str) -> None:
        """Schedule two-phase debounced analysis, falling back to sync without a loop."""
        fast_ms = max(0, self._workspace.diagnostics_debounce_ms)
        model_ms = max(0, self._workspace.model_debounce_ms)

        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            loop = None

        if loop is None or (fast_ms == 0 and model_ms == 0):
            self._run_sync(uri, text)
            return

        self.cancel(uri)
        version = self._bump_version(uri)
        previous_doc = self._workspace.open_documents.get(uri)

        if previous_doc is not None:
            previous_doc.source = text
            previous_doc.lines = text.splitlines()

        self._fast_handles[uri] = loop.call_later(
            fast_ms / 1000.0,
            self._run_fast_phase,
            uri,
            text,
            version,
            previous_doc,
        )
        self._model_handles[uri] = loop.call_later(
            model_ms / 1000.0,
            self._run_model_phase,
            uri,
            version,
        )

    def _run_sync(self, uri: str, text: str) -> None:
        self.cancel(uri)
        self._bump_version(uri)
        previous_doc = self._workspace.open_documents.get(uri)
        self._workspace.open_document(uri, text, previous_doc=previous_doc)
        self._publish(uri)
        if (
            self._revalidate_dependents is not None
            and len(self._workspace.open_documents) > 1
        ):
            self._revalidate_dependents(uri)

    def _run_fast_phase(
        self,
        uri: str,
        text: str,
        version: int,
        previous_doc: object,
    ) -> None:
        if self._versions.get(uri) != version:
            return
        self._fast_handles.pop(uri, None)

        from lark_parser_language_server.document import LarkDocument

        prev = previous_doc if isinstance(previous_doc, LarkDocument) else None
        doc = LarkDocument(
            uri,
            text,
            workspace_index=self._workspace,
            validate_runtime=False,
        )
        doc.apply_fallback_snapshot(prev)
        self._workspace.open_documents[uri] = doc
        self._publish(uri)

    def _run_model_phase(self, uri: str, version: int) -> None:
        if self._versions.get(uri) != version:
            return
        self._model_handles.pop(uri, None)

        doc = self._workspace.open_documents.get(uri)
        if doc is None:
            return

        doc.run_full_model_analysis()
        self._publish(uri)
        if (
            self._revalidate_dependents is not None
            and len(self._workspace.open_documents) > 1
        ):
            self._revalidate_dependents(uri)
        if self._refresh_code_lenses is not None:
            self._refresh_code_lenses()

    async def flush(self) -> None:
        """Await until all currently scheduled fast and model timers finish."""
        while self._fast_handles or self._model_handles:
            await asyncio.sleep(0.01)
