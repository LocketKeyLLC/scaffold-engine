"""§17.3450 — a bare ``AsyncMock()`` session is the double that made ~60 tests check the wrong branch (§17.3410):
its ``await db.execute(...)`` hands back an AsyncMock, so the engine's sync ``res.first()`` / ``.mappings()`` get a
coroutine. New tests build sessions with ``tests.conftest.mock_session()`` / ``make_mock_db()``. The files that
still have bare ones are held at their count (tests/bare_asyncmock_sessions_baseline.json); it only goes down."""
import json
import re
from pathlib import Path

_PATTERN = re.compile(r"\b(db|session|mock_db|fake_db)\s*=\s*AsyncMock\(\)")
_BASELINE = Path("tests/bare_asyncmock_sessions_baseline.json")


def _counts() -> dict[str, int]:
    out = {}
    for p in sorted(Path("tests").rglob("*.py")):
        if p.name == Path(__file__).name:      # its own pattern samples
            continue
        n = len(_PATTERN.findall(p.read_text(encoding="utf-8")))
        if n:
            out[str(p)] = n
    return out


def test_no_file_gains_a_bare_asyncmock_session():
    baseline = json.loads(_BASELINE.read_text())
    grew = {f: (n, baseline.get(f, 0)) for f, n in _counts().items() if n > baseline.get(f, 0)}
    assert not grew, ("bare AsyncMock() sessions added — use tests.conftest.mock_session() / make_mock_db(): "
                      + ", ".join(f"{f} {n} (was {b})" for f, (n, b) in sorted(grew.items())))


def test_the_baseline_only_goes_down():
    """A file that dropped below its line has its line lowered, so the drop cannot be spent again."""
    baseline, now = json.loads(_BASELINE.read_text()), _counts()
    stale = {f: (b, now.get(f, 0)) for f, b in baseline.items() if now.get(f, 0) < b}
    assert not stale, ("lower these in tests/bare_asyncmock_sessions_baseline.json: "
                       + ", ".join(f"{f} {b}→{n}" for f, (b, n) in sorted(stale.items())))


def test_the_pattern_sees_the_shapes_it_names():
    for line in ("db = AsyncMock()", "x(db=AsyncMock())", "session = AsyncMock()"):
        assert _PATTERN.search(line), line
    for line in ("db = mock_session()", "db.commit = AsyncMock()", "dbx = AsyncMock()"):
        assert not _PATTERN.search(line), line
