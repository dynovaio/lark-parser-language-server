"""Tests for TwoPhaseAnalysisScheduler debouncing and snapshot resilience."""

import asyncio

from lark_parser_language_server.scheduler import TwoPhaseAnalysisScheduler
from lark_parser_language_server.workspace import WorkspaceIndex


class TestTwoPhaseAnalysisScheduler:
    def test_sync_fallback_without_running_event_loop(self):
        published: list[str] = []
        idx = WorkspaceIndex()
        sched = TwoPhaseAnalysisScheduler(idx, publish_diagnostics=published.append)

        sched.on_did_open("file:///a.lark", 'start: "ok"\n')
        assert published == ["file:///a.lark"]
        assert idx.open_documents["file:///a.lark"].get_diagnostics() == []

        # Partial edit fails to parse but keeps previous valid symbols in snapshot
        sched.on_did_change("file:///a.lark", "start: @@@\n")
        doc = idx.open_documents["file:///a.lark"]
        assert len(doc.get_diagnostics()) > 0
        sym_names = [s.name for s in doc.get_document_symbols()]
        assert "start" in sym_names

    def test_async_coalescence_and_two_phase_publish(self):
        async def _run() -> None:
            published: list[tuple[str, int]] = []
            refreshes = 0
            idx = WorkspaceIndex()
            idx.diagnostics_debounce_ms = 20
            idx.model_debounce_ms = 60

            def _pub(uri: str) -> None:
                doc = idx.open_documents[uri]
                published.append((uri, len(doc.get_diagnostics())))

            def _refresh() -> None:
                nonlocal refreshes
                refreshes += 1

            sched = TwoPhaseAnalysisScheduler(
                idx,
                publish_diagnostics=_pub,
                refresh_code_lenses=_refresh,
            )

            sched.on_did_open("file:///b.lark", 'start: "init"\n')
            assert len(published) == 1

            # Rapid changes should coalesce to a single fast + single model run
            sched.on_did_change("file:///b.lark", 'start: "v1"\n')
            sched.on_did_change("file:///b.lark", 'start: "v2"\n')
            sched.on_did_change("file:///b.lark", 'start: "v3"\n')
            await sched.flush()

            assert len(published) == 3  # open + 1 fast + 1 model
            assert refreshes == 1
            assert idx.open_documents["file:///b.lark"].source == 'start: "v3"\n'

        asyncio.run(_run())

    def test_cancel_prevents_pending_publish(self):
        async def _run() -> None:
            published: list[str] = []
            idx = WorkspaceIndex()
            idx.diagnostics_debounce_ms = 40
            idx.model_debounce_ms = 80
            sched = TwoPhaseAnalysisScheduler(idx, publish_diagnostics=published.append)

            sched.on_did_open("file:///c.lark", 'start: "a"\n')
            sched.on_did_change("file:///c.lark", 'start: "b"\n')
            sched.cancel("file:///c.lark")
            await asyncio.sleep(0.1)

            assert published == ["file:///c.lark"]

        asyncio.run(_run())
