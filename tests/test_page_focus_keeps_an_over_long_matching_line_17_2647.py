"""§17.2647 — `focus` keeps a slice of a matching line longer than the budget instead of returning "" (rag-16).

A matching line over the budget was never kept; when every matching line was over-long, `keep` stayed empty and
`focus` returned "" where `text[:budget]` would have kept content (a 3.9k-char trafilatura paragraph → "")."""
from __future__ import annotations

from app.utils.page_focus import focus


def test_one_long_matching_line_is_kept_around_its_hit():
    filler = "The widget project ships several daemons and a command line. " * 30
    long_line = filler + "To reserve an address open Settings > Network and choose the reservation tab. " + filler
    text = "Widget handbook\n\nIntro line about nothing.\n" + long_line + "\nFooter text."
    assert len(long_line) > 3000
    out = focus(text, "reserve address reservation", budget=2000)
    assert out and len(out) <= 2000
    assert "reserve an address" in out


def test_a_short_anchor_and_a_long_one_both_survive():
    short = "Reservation: the router keeps one address per device."
    long_line = ("x " * 1500) + "reservation table holds the entries" + (" y" * 1500)
    text = "\n".join(["head", short, "middle line", long_line, "tail"])
    out = focus(text, "reservation", budget=1500)
    assert short in out and "reservation table" in out and len(out) <= 1500


def test_nothing_matching_still_falls_back_to_the_head():
    text = "\n".join(["alpha " * 200, "beta " * 200, "gamma " * 200])
    assert focus(text, "zebra", budget=500) == text[:500]
