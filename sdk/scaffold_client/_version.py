"""Single source of truth for the SDK version.

§17.2794 — sdk/pyproject.toml reads this attribute (``dynamic = ["version"]``),
so there is ONE place to bump. ``make check-version`` compares it with the
root pyproject.toml and the FastAPI app version (``app/main.py``): v1.x.y of
the SDK pins to v1.x.y of the orchestrator API contract. (It sat at 1.4.0
through the 1.7.0 release because the gate read sdk/pyproject.toml instead.)
"""
__version__ = "1.7.0"
