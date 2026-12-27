"""§17.3830 — a fail verdict with no reason and no defect has not judged the output: the fallback verifier is asked.

Live (job 62bcf026 T9, 2026-12-27): glm-5.3-flash answered record_verification(pass=false, reason="x", defects=[],
confidence=0) and the step lost one of its attempts to it -- then failed its last attempt on a real defect.
"""
from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from app.modules import execution_verify as ev

MSGS = [{"role": "user", "content": "TASK: fix\n\nOUTPUT:\nx = 1"}]


def _verdict(**args):
    return SimpleNamespace(success=True, text="", error=None, tool_calls=[SimpleNamespace(arguments=args)])


EMPTY = _verdict(**{"pass": False, "reason": "x", "defects": [], "confidence": 0})
PASS = _verdict(**{"pass": True, "reason": "complete", "defects": [], "confidence": 0.8})


class _Cache:
    def __init__(self):
        self.put_calls = []

    async def get(self, *a):
        return None

    async def put(self, *a):
        self.put_calls.append(a)


async def _run(responses, tool=ev.CODEGEN_VERIFY_TOOL, **kw):
    call, cache = AsyncMock(side_effect=responses), _Cache()
    with patch.object(ev.model_router, "tool_call", new=call), \
         patch.object(ev, "get_verifier_cache", return_value=cache):
        out = await ev._run_verification(MSGS, tool=tool, **kw)
    return out, [c.kwargs["role"] for c in call.call_args_list], cache


async def test_the_live_empty_fail_asks_the_fallback_verifier():
    out, roles, cache = await _run([EMPTY, PASS])
    assert out == ("pass", "complete", 0.8) and roles == ["model_verifier", "model_coder"]
    assert len(cache.put_calls) == 1          # only the real verdict is cached


async def test_empty_from_both_fails_and_says_so():
    (status, reason, _), roles, cache = await _run([EMPTY, _verdict(**{"pass": False, "reason": "", "confidence": 0})])
    assert status == "fail" and roles == ["model_verifier", "model_coder"] and not cache.put_calls
    assert reason.startswith(ev._EMPTY_FAIL + " (and from the fallback verifier, ")


async def test_a_terse_real_fail_or_a_named_defect_is_kept():
    for v in (_verdict(**{"pass": False, "reason": "wrong", "confidence": 0.9}),
              _verdict(**{"pass": False, "reason": "x", "confidence": 0.5,
                          "defects": [{"what": "Q5 drops D", "changes_output": True, "belongs_to": "this step"}]})):
        (status, _r, _c), roles, _ = await _run([v])
        assert status == "fail" and roles == ["model_verifier"]


async def test_an_empty_pass_is_still_a_pass():
    (status, _r, _c), roles, _ = await _run([_verdict(**{"pass": True, "reason": "x", "confidence": 0.7})],
                                            tool=ev.VERIFY_TOOL)
    assert status == "pass" and roles == ["model_verifier"]
