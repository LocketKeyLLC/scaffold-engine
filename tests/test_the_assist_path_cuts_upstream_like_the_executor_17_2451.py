"""§17.2451 — the assist path cuts upstream outputs the executor's way (max-min fair), within the cap.

Before: `prompt_assembly.truncate_upstream_outputs` (assist guide, job digest) cut every output proportionally to its
length -- the §17.1684b defect the executor had fixed: a 1,000-char decision beside a 40,000-char log came out at ~585
chars there while the executor kept it whole -- and its per-item floor took a 150-step digest ~30k over the cap.
"""
from app.modules import execution_agent as ea
from app.modules import prompt_assembly as pa


def test_a_small_output_is_kept_whole_beside_a_large_one():
    ups = {"T1": "D" * 1000, "T2": "L" * 40000}
    out, cut = pa.truncate_upstream_outputs(ups, max_total_chars=20000, min_chunk=200)
    assert out["T1"] == ups["T1"] and cut == ["T2"]
    assert sum(len(v) for v in out.values()) <= 20000


def test_the_floor_never_takes_the_total_over_the_cap():
    ups = {f"T{i}": "x" * 1000 for i in range(150)}
    out, cut = pa.truncate_upstream_outputs(ups, max_total_chars=20000, min_chunk=200)
    assert len(cut) == 150 and sum(len(v) for v in out.values()) <= 20000


def test_one_implementation_on_both_paths():
    assert ea.fair_shares is pa.fair_shares
    ups = {"T1": "a" * 900, "T2": "b" * 30000, "T3": "c" * 12000}
    shares = pa.fair_shares({k: len(v) for k, v in ups.items()}, 20000)
    floor = pa.share_floor(200, 20000, len(ups))
    executor_cut = {k: pa.truncate_output(v, max(floor, shares[k])) for k, v in ups.items()}
    assert pa.truncate_upstream_outputs(ups, max_total_chars=20000, min_chunk=200)[0] == executor_cut
    import inspect
    assert "share_floor(settings.compile_output_min_chunk, _budget, len(texts))" in inspect.getsource(ea)
