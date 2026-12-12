"""§17.2375 — run_broker mirrors a burst of frames to Redis in publish order (review 2026-12-12, runs-12). One
fire-and-forget task per frame, each awaiting its own pipeline on a pooled client, could complete out of creation
order. One writer per loop, fed by a queue, writes them in order; replay also sorts one run's frames by seq."""
from __future__ import annotations

import asyncio
import random

import pytest

from app.modules import run_broker


@pytest.mark.asyncio
async def test_a_burst_lands_in_publish_order(monkeypatch):
    stored: list[str] = []

    class Pipe:
        def __init__(self): self.ops = []
        def rpush(self, key, frame): self.ops.append(frame)
        def ltrim(self, *a): pass
        def expire(self, *a): pass

        async def execute(self):
            await asyncio.sleep(random.uniform(0, 0.01))     # a pool that sometimes has to connect first
            stored.extend(self.ops)

    class Redis:
        def pipeline(self): return Pipe()

    monkeypatch.setattr(run_broker, "_redis", lambda: Redis())
    sent = [f"id: 7-{i}\ndata: {i}\n\n" for i in range(200)]
    for i, f in enumerate(sent):
        run_broker._persist("job-order", f)
        if i % 37 == 0:
            await asyncio.sleep(0)                            # bursts with gaps
    for _ in range(200):
        if len(stored) == len(sent):
            break
        await asyncio.sleep(0.01)
    assert stored == sent


def test_replay_sorts_one_runs_frames_by_seq_and_leaves_a_mix_alone():
    frames = ["id: 7-2\ndata: b\n\n", "id: 7-1\ndata: a\n\n", "id: 7-10\ndata: c\n\n"]
    assert run_broker._in_sequence(frames) == [frames[1], frames[0], frames[2]]
    mixed = ["id: 7-2\n", "id: 8-1\n"]
    assert run_broker._in_sequence(mixed) == mixed
    assert run_broker._in_sequence(["data: x\n", "id: 7-1\n"]) == ["data: x\n", "id: 7-1\n"]
