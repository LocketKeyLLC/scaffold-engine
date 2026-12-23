"""Tests for research_agent — pure helpers: resolve_confidence, await_with_heartbeat, execute_iteration_loop, check_contradictions.

Split from the original test_research_agent.py (#9.6).
Shared imports + helpers live in _research_agent_shared.
"""
from tests._research_agent_shared import *  # noqa: F401, F403
from tests.conftest import mock_session

class TestResolveConfidence:
    def test_uses_llm_value_when_valid(self):
        from app.modules.research_agent import _resolve_confidence
        assert _resolve_confidence(0.42, "https://reddit.com/x") == 0.42

    def test_uses_llm_boundary_values(self):
        from app.modules.research_agent import _resolve_confidence
        assert _resolve_confidence(0.0, "https://anywhere.com") == 0.0
        assert _resolve_confidence(1.0, "https://anywhere.com") == 1.0

    def test_falls_back_on_out_of_range(self):
        """Out-of-range LLM value → URL heuristic (and logs warning)."""
        from app.modules.research_agent import _resolve_confidence
        # arxiv.org is 0.95 in DOMAIN_SCORES
        assert _resolve_confidence(1.5, "https://arxiv.org/abs/123") == 0.95
        assert _resolve_confidence(-0.2, "https://arxiv.org/abs/123") == 0.95

    def test_falls_back_on_non_numeric(self):
        from app.modules.research_agent import _resolve_confidence
        # default = 0.50 for unknown domains
        assert _resolve_confidence(None, "https://nobody-knows.xyz") == 0.50
        assert _resolve_confidence("high", "https://nobody-knows.xyz") == 0.50


class TestAwaitWithHeartbeat:
    @pytest.mark.asyncio
    async def test_yields_heartbeats_until_task_done(self):
        from unittest.mock import patch
        from app.modules.research_agent import _await_with_heartbeat

        async def _slow():
            await asyncio.sleep(0.05)
            return "done"

        task = asyncio.create_task(_slow())
        yields = []
        # interval 0 so we don't wait; the generator still only yields while task is pending
        async for hb in _await_with_heartbeat(task, {"status": "working"}, interval=0):
            yields.append(hb)
            if len(yields) > 50:
                break  # safety

        result = task.result()
        assert result == "done"
        assert all("event: heartbeat" in y for y in yields)
        assert all('"status": "working"' in y for y in yields)

    @pytest.mark.asyncio
    async def test_yields_nothing_when_task_already_done(self):
        from app.modules.research_agent import _await_with_heartbeat

        async def _fast():
            return "instant"

        task = asyncio.create_task(_fast())
        await task  # let it complete before heartbeat starts

        yields = []
        async for hb in _await_with_heartbeat(task, {"status": "x"}, interval=0):
            yields.append(hb)

        assert yields == []

    # §17.854 (audit D1) — generator close (client disconnect) must cancel the
    # still-running wrapped task, not leak it.
    @pytest.mark.asyncio
    async def test_closing_generator_cancels_wrapped_task(self):
        from app.modules.research_agent import _await_with_heartbeat

        async def _long():
            await asyncio.sleep(3600)   # the detached fetch/parse/LLM pipeline
            return "never"

        task = asyncio.create_task(_long())
        gen = _await_with_heartbeat(task, {"status": "working"}, interval=0)
        await gen.__anext__()          # get one heartbeat → task is mid-flight
        await gen.aclose()             # consumer disconnects

        # The finally cancels+awaits the task, so it's done and cancelled.
        assert task.done()
        assert task.cancelled()

    # §17.167 — last_activity_at touch on task completion
    @pytest.mark.asyncio
    async def test_touches_last_activity_when_session_id_provided(self):
        from unittest.mock import AsyncMock, patch
        from app.modules.research_agent import _await_with_heartbeat

        async def _fast():
            return "ok"

        task = asyncio.create_task(_fast())
        await task

        touched_with = []
        async def _stub_touch(sid):
            touched_with.append(sid)

        with patch("app.modules.research_state._touch_last_activity",
                   new=_stub_touch):
            async for _ in _await_with_heartbeat(
                task, {"status": "x"}, interval=0,
                session_id="abc-123",
            ):
                pass

        assert touched_with == ["abc-123"]

    @pytest.mark.asyncio
    async def test_does_not_touch_when_session_id_omitted(self):
        """Backwards compat — calls without session_id (existing test paths,
        future non-research uses) must not require the DB to be available."""
        from unittest.mock import patch
        from app.modules.research_agent import _await_with_heartbeat

        async def _fast():
            return "ok"

        task = asyncio.create_task(_fast())
        await task

        touched_with = []
        async def _stub_touch(sid):
            touched_with.append(sid)

        with patch("app.modules.research_state._touch_last_activity",
                   new=_stub_touch):
            async for _ in _await_with_heartbeat(
                task, {"status": "x"}, interval=0,
            ):
                pass

        assert touched_with == []


class TestTouchLastActivity:
    """§17.167 — _touch_last_activity helper contract."""

    @pytest.mark.asyncio
    async def test_issues_update_to_research_sessions(self):
        from unittest.mock import AsyncMock, MagicMock, patch
        from app.modules.research_state import _touch_last_activity

        session = mock_session()
        session.commit = AsyncMock()
        cm = MagicMock()
        cm.__aenter__ = AsyncMock(return_value=session)
        cm.__aexit__ = AsyncMock(return_value=None)

        with patch("app.modules.research_state._ra") as mock_ra:
            mock_ra.return_value.async_session.return_value = cm
            await _touch_last_activity("the-session-id")

        session.execute.assert_awaited_once()
        sql, params = session.execute.await_args.args
        assert "last_activity_at = NOW()" in str(sql)
        assert params == {"sid": "the-session-id"}
        session.commit.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_fails_soft_on_db_error(self):
        """A DB hiccup must not break the SSE flow — log + swallow."""
        from unittest.mock import patch
        from app.modules.research_state import _touch_last_activity

        with patch("app.modules.research_state._ra",
                   side_effect=RuntimeError("db gone")):
            # Must NOT raise.
            await _touch_last_activity("any-id")


class TestExecuteIterationLoop:
    @pytest.mark.asyncio
    async def test_mutates_state_and_completes_without_pause(self):
        from unittest.mock import AsyncMock, patch
        from app.modules.research_agent import _execute_iteration_loop, ResearchState

        state = ResearchState(topic="t", depth="shallow")
        state.outline_facets = ["f"]

        # _extract_entries is wrapped in asyncio.create_task() inside the loop.
        # AsyncMock + create_task leaves an inner mock coroutine un-awaited
        # (PytestUnraisableExceptionWarning). Use a plain async fn via side_effect.
        async def _fake_extract(*_a, **_kw):
            return [{"title": "T", "content": "C", "source": "http://a", "facet": "f"}]

        with patch("app.modules.research_agent._search_queries",
                   new_callable=AsyncMock,
                   return_value=[{"url": "http://a", "title": "t", "content": "c", "facet": "f"}]), \
             patch("app.modules.research_agent._extract_entries",
                   side_effect=_fake_extract), \
             patch("app.modules.research_agent._analyze_gaps",
                   new_callable=AsyncMock,
                   return_value={"coverage_pct": 100, "gap_queries": []}), \
             patch("app.modules.research_agent._update_session_iteration", new_callable=AsyncMock), \
             patch("app.modules.research_agent.ingest_entries",
                   new_callable=AsyncMock,
                   return_value={"new": 1, "versioned": 0, "rejected": 0, "skipped_hash": 0}):

            events = []
            async for sse in _execute_iteration_loop(
                state=state, session_id="sess",
                initial_queries=[{"query": "q", "facet": "f"}],
                overrides=None, topic="t", allow_pause=True,
            ):
                events.append(sse)

        assert state.iteration == 1  # shallow depth
        assert state.paused is False
        assert state.total_new == 1
        assert state.total_ingested == 1
        assert len(state.all_entries) == 1

    @pytest.mark.asyncio
    async def test_sets_paused_flag_when_gap_requests_clarification(self):
        from unittest.mock import AsyncMock, patch
        from app.modules.research_agent import _execute_iteration_loop, ResearchState

        state = ResearchState(topic="t", depth="medium")  # 2 iterations max
        state.outline_facets = ["f"]

        # See note in sibling test re: AsyncMock + create_task quirk.
        async def _fake_extract(*_a, **_kw):
            return [{"title": "T", "content": "C", "source": "http://a", "facet": "f"}]

        with patch("app.modules.research_agent._search_queries",
                   new_callable=AsyncMock,
                   return_value=[{"url": "http://a", "title": "t", "content": "c", "facet": "f"}]), \
             patch("app.modules.research_agent._extract_entries",
                   side_effect=_fake_extract), \
             patch("app.modules.research_agent._analyze_gaps",
                   new_callable=AsyncMock,
                   return_value={
                       "coverage_pct": 40,
                       "gap_queries": [{"query": "more", "facet": "f"}],
                       "needs_clarification": True,
                       "clarifying_question": "Which DB engine?",
                   }), \
             patch("app.modules.research_agent._update_session_iteration", new_callable=AsyncMock), \
             patch("app.modules.research_agent._pause_session", new_callable=AsyncMock), \
             patch("app.modules.research_agent.ingest_entries",
                   new_callable=AsyncMock,
                   return_value={"new": 1, "versioned": 0, "rejected": 0, "skipped_hash": 0}):

            events = []
            async for sse in _execute_iteration_loop(
                state=state, session_id="sess",
                initial_queries=[{"query": "q", "facet": "f"}],
                overrides=None, topic="t", allow_pause=True,
            ):
                events.append(sse)

        assert state.paused is True
        assert any("event: awaiting_reply" in e for e in events)
        assert any("Which DB engine?" in e for e in events)


def test_check_contradictions_needs_a_shared_subject_AND_an_actual_disagreement():
    """§17.1175 — the old version flagged any two TITLES sharing ≥2 words, with
    no stopword filter and never looking at the content, so on six realistic
    titles every pair "contradicted" (`['how','on','to']` was enough). With the
    5-pair cap, a real run showed the operator five fabrications and no real one.

    A contradiction now needs both halves: a shared DISTINCTIVE subject and an
    actual disagreement — opposed polarity, or different concrete values.
    """
    result = _check_contradictions([
        {"title": "Python execution model", "content": "CPython compiles to bytecode"},
        {"title": "Python execution model notes", "content": "CPython does not compile to bytecode"},
    ])
    assert len(result) == 1
    assert set(result[0]["shared_concepts"]) >= {"python", "execution", "model"}
    assert "negative" in result[0]["why"]


def test_check_contradictions_sees_disagreeing_values():
    result = _check_contradictions([
        {"title": "Proxmox web UI port", "content": "It listens on port 8006"},
        {"title": "Proxmox web UI access", "content": "It listens on port 8007"},
    ])
    assert len(result) == 1 and "8006" in result[0]["why"]


def test_check_contradictions_ignores_stopword_overlap():
    """The measured false-positive class: three realistic pairs, every one of
    which the old detector flagged."""
    assert _check_contradictions([
        {"title": "How to install Docker on Ubuntu", "content": "Run apt install docker.io"},
        {"title": "How to configure Nginx on Debian", "content": "Edit /etc/nginx/nginx.conf"},
        {"title": "Getting started with the Proxmox web UI", "content": "Browse to port 8006"},
        {"title": "Getting started with Kubernetes", "content": "Install kubectl first"},
        {"title": "A guide to the ZFS file system", "content": "ZFS needs ECC memory"},
        {"title": "A guide to the Btrfs file system", "content": "Btrfs supports subvolumes"},
    ]) == []


def test_check_contradictions_is_precision_first_and_says_so():
    """The KNOWN miss, recorded rather than hidden: a purely semantic opposition
    with no negation and no concrete value ("compiled" vs "interpreted") is not
    caught. A deterministic detector can see polarity and disagreeing values; it
    cannot see antonyms without a vocabulary, and this module deliberately names
    no technology. The previous version "caught" this case only by flagging
    everything — 0 false positives with partial recall is the better trade for a
    signal the operator is shown with a ⚡."""
    assert _check_contradictions([
        {"title": "Python execution model", "content": "Python is a compiled language"},
        {"title": "Python execution model notes", "content": "Python is an interpreted language"},
    ]) == []


def test_check_contradictions_skips_low_overlap():
    entries = [
        {"title": "Python memory management"},
        {"title": "Rust ownership model"},
    ]
    assert _check_contradictions(entries) == []


def test_check_contradictions_caps_at_five():
    # 6 entries on one subject, alternating polarity → many contradicting pairs
    entries = [
        {"title": f"Prowlarr indexer status report {i}",
         "content": ("Prowlarr indexer is reachable" if i % 2 else
                     "Prowlarr indexer is not reachable")}
        for i in range(6)
    ]
    assert len(_check_contradictions(entries)) == 5
