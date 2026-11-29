"""§17.2082 — install the corpus write guard in every interpreter the
integration lane starts.

tests/integration/conftest.py puts this directory first on PYTHONPATH and sets
SCAFFOLD_CORPUS_WRITE_GUARD=1 for the session, so the uvicorn engines and
helpers its live tests spawn (`python -m uvicorn app.main:app`, …) import this
module at interpreter start — before `app` — and get the same read-only
MilvusClient as the test process (tests/_live_write_guard.py). Without it, a
completion, the staleness sweep or the §17.2076 orphan sweep inside one of
those engines writes the live corpus: they inherit the live `milvus_uri`.

Fails CLOSED: if the guard is asked for and cannot be installed, the
interpreter exits rather than run unguarded.
"""
import os
import sys

if os.environ.get("SCAFFOLD_CORPUS_WRITE_GUARD") == "1":
    _root = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    if _root not in sys.path:
        sys.path.append(_root)
    try:
        from tests import _live_write_guard as _guard

        _guard.install_corpus_guard()
    except Exception as _exc:  # noqa: BLE001 — refuse to run unguarded, and say why
        sys.stderr.write(f"§17.2082: the corpus write guard could not be installed ({_exc!r}); refusing to start\n")
        sys.stderr.flush()
        os._exit(97)
