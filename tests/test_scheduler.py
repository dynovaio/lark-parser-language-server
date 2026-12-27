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

    def test_cancel_all_stops_multiple_pending_uris(self):
        async def _run() -> None:
            published: list[str] = []
            idx = WorkspaceIndex()
            idx.diagnostics_debounce_ms = 50
            idx.model_debounce_ms = 100
            sched = TwoPhaseAnalysisScheduler(idx, publish_diagnostics=published.append)

            sched.on_did_open("file:///u1.lark", 'start: "a"\n')
            sched.on_did_open("file:///u2.lark", 'start: "b"\n')
            published.clear()

            sched.on_did_change("file:///u1.lark", 'start: "a2"\n')
            sched.on_did_change("file:///u2.lark", 'start: "b2"\n')
            sched.cancel_all()
            await asyncio.sleep(0.12)

            assert published == []

        asyncio.run(_run())

    def test_race_stale_fast_and_model_callbacks_are_ignored(self):
        async def _run() -> None:
            published: list[str] = []
            revalidated: list[str] = []
            idx = WorkspaceIndex()
            idx.diagnostics_debounce_ms = 10
            idx.model_debounce_ms = 30
            sched = TwoPhaseAnalysisScheduler(
                idx,
                publish_diagnostics=published.append,
                revalidate_dependents=revalidated.append,
            )

            sched.on_did_open("file:///r1.lark", 'start: "a"\n')
            sched.on_did_open("file:///r2.lark", 'start: "b"\n')
            published.clear()

            # Stale version callbacks must not pop real pending handles or publish
            sched.on_did_change("file:///r1.lark", 'start: "v1"\n')
            sched._run_fast_phase("file:///r1.lark", 'start: "stale"\n', 999, None)
            sched._run_model_phase("file:///r1.lark", 999)
            await sched.flush()
            assert "file:///r1.lark" in published
            assert idx.open_documents["file:///r1.lark"].source == 'start: "v1"\n'

            # Closing document before model phase fires skips revalidation cleanly
            revalidated.clear()
            sched.on_did_change("file:///r1.lark", 'start: "v2"\n')
            current_ver = sched._versions["file:///r1.lark"]
            idx.open_documents.pop("file:///r1.lark", None)
            sched._run_model_phase("file:///r1.lark", current_ver)
            sched.cancel("file:///r1.lark")
            assert revalidated == []

        asyncio.run(_run())

    def test_sync_fallback_revalidates_dependents_when_multiple_docs_open(self):
        published: list[str] = []
        revalidated: list[str] = []
        idx = WorkspaceIndex()
        sched = TwoPhaseAnalysisScheduler(
            idx,
            publish_diagnostics=published.append,
            revalidate_dependents=revalidated.append,
        )

        sched.on_did_open("file:///base.lark", 'item: "x"\n')
        sched.on_did_open("file:///main.lark", "%import .base.item\nstart: item\n")
        sched.on_did_change("file:///base.lark", 'item: "y"\n')

        assert revalidated == ["file:///base.lark"]

    def test_async_model_phase_revalidates_dependents_with_multiple_docs(self):
        async def _run() -> None:
            revalidated: list[str] = []
            idx = WorkspaceIndex()
            idx.diagnostics_debounce_ms = 10
            idx.model_debounce_ms = 25
            sched = TwoPhaseAnalysisScheduler(
                idx,
                publish_diagnostics=lambda _uri: None,
                revalidate_dependents=revalidated.append,
            )

            sched.on_did_open("file:///base.lark", 'item: "x"\n')
            sched.on_did_open("file:///main.lark", "%import .base.item\nstart: item\n")
            sched.on_did_change("file:///base.lark", 'item: "z"\n')
            await sched.flush()

            assert revalidated == ["file:///base.lark"]

        asyncio.run(_run())

    def test_on_did_change_for_unopened_document_initializes_it(self):
        async def _run() -> None:
            published: list[str] = []
            idx = WorkspaceIndex()
            idx.diagnostics_debounce_ms = 10
            idx.model_debounce_ms = 20
            sched = TwoPhaseAnalysisScheduler(idx, publish_diagnostics=published.append)

            sched.on_did_change("file:///new.lark", 'start: "created"\n')
            await sched.flush()

            assert "file:///new.lark" in idx.open_documents
            assert len(published) == 2

        asyncio.run(_run())
