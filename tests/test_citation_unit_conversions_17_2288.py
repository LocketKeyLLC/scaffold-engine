"""§17.2288 — a claim made only of unit conversions is ruled on by its arithmetic,
not by the judge (which asks whether a SOURCE states it, and no source states
8 GiB = 8589934592). A claim that says anything else still goes to the judge."""
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from app.modules import citation_faithfulness as C

# The live claim (research c4432f87, 2026-12-08), verbatim.
_TABLE = "Useful byte values: 8 GiB = 8589934592, 16 GiB = 17179869184, 32 GiB = 34359738368, 64 GiB = 68719476736"


@pytest.mark.parametrize("claim, expected", [
    (_TABLE, True),
    ("- 512 MiB = 536870912 bytes", True),
    ("1 TB = 1000000000000 bytes, 1 TB = 1099511627776 bytes", True),   # decimal and binary TB both exact
    ("0.5 GiB = 536,870,912 bytes", True),
    ("8589934592 bytes = 8 GiB", True),
    ("Useful byte values: 8 GiB = 8000000000", False),                    # GiB is binary only
    ("8 GiB = 8589934592, 16 GiB = 17179869185", False),                   # one wrong → the claim is wrong
    # anything besides the conversions goes to the judge
    ("- Persistently: add the line `options zfs zfs_arc_max=8589934592` to /etc/modprobe.d/zfs.conf", None),
    ("Set zfs_arc_max to 8 GiB = 8589934592 on a 64 GiB host", None),
    ("The ARC defaults to 50% of RAM", None),
    ("", None),
])
def test_conversion_verdict(claim, expected):
    assert C.conversion_verdict(claim) is expected


def _resp(results):
    return SimpleNamespace(success=True, tool_calls=[SimpleNamespace(arguments={"results": results})], text="")


@pytest.mark.asyncio
async def test_a_conversion_claim_skips_the_judge_and_the_rest_keep_their_verdicts():
    answer = (f"Alpha holds [1]. {_TABLE} [2]. Beta is wrong [1]. "
              "Byte values: 8 GiB = 8000000000 [2]. Gamma holds [2].")
    # The judge sees ONLY the three prose claims, in order: Alpha, Beta, Gamma.
    judge = AsyncMock(return_value=_resp([{"index": 1, "supported": True},
                                          {"index": 2, "supported": False},
                                          {"index": 3, "supported": True}]))
    with patch.object(C.model_router, "tool_call", new=judge):
        out = await C.score_citation_faithfulness(answer, ["source one", "source two"])
    prompt = judge.await_args.kwargs["messages"][1]["content"]
    assert "8589934592" not in prompt and "8000000000" not in prompt
    assert prompt.count("CITATION ") == 3
    assert out["computed"] == 2
    assert out["total"] == 5 and out["supported"] == 3                    # Alpha, the exact table, Gamma
    assert out["unsupported_citations"] == [
        {"claim": "Beta is wrong", "source_id": 1},
        {"claim": "Byte values: 8 GiB = 8000000000", "source_id": 2, "computed": True},
    ]


@pytest.mark.asyncio
async def test_an_answer_of_only_conversions_needs_no_judge():
    judge = AsyncMock()
    with patch.object(C.model_router, "tool_call", new=judge):
        out = await C.score_citation_faithfulness(f"{_TABLE} [1].", ["source one"])
    judge.assert_not_awaited()
    assert out["score"] == 1.0 and out["computed"] == 1
