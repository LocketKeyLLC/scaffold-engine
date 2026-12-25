"""§17.3550 — the engine asks SearXNG only for engines it loads, and both installers seed a settings.yml that loads them.

searxng 2026.12 marks `startpage`, `startpage news` and `mojeek` ``inactive`` (never loaded) and makes wikipedia refuse
to load without ``general.contact_url``. An explicit ``engines=`` list silently drops an engine SearXNG never loaded —
it never reaches ``unresponsive_engines``, so §17.1003's cooldown cannot see it fail. Measured 2026-12-25 on the pinned
image: the seed install.sh and bootstrap.sh wrote before this lost mojeek + wikipedia (17 asked, 2 missing); the seed
below loads all 17. The laptop's hand-written settings.yml had the fix since §17.3480; new hosts did not.
"""
from __future__ import annotations

import os
import pathlib
import re
import subprocess

import pytest
import yaml

from app.modules import research_extractors as rx

ROOT = pathlib.Path(__file__).resolve().parents[1]

#: engines the pinned searxng image (2026.12) marks `inactive` in its default settings.yml — never loaded unless a
#: settings.yml sets `inactive: false`. Read from /usr/local/searxng/searx/settings.yml in the image.
UPSTREAM_INACTIVE = {"startpage", "startpage news", "mojeek"}


def _asked() -> set[str]:
    out: set[str] = set()
    for v in [*rx.CATEGORY_ENGINES.values(), rx.SEARXNG_FALLBACK_ENGINES]:
        out |= {e.strip() for e in v.split(",") if e.strip()}
    return out


def _env() -> dict[str, str]:
    return {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}


def _seed_install(tmp: pathlib.Path) -> str:
    """Run install.sh's real ``seed_searxng`` (and the ``rand_hex`` it calls) against ``tmp``."""
    src = (ROOT / "scripts/install.sh").read_text()
    funcs = "\n".join(re.findall(r"^(?:rand_hex|seed_searxng)\(\) \{.*?^\}", src, re.S | re.M))
    assert "seed_searxng()" in funcs and "rand_hex()" in funcs
    subprocess.run(["bash", "-c", f'set -euo pipefail\n{funcs}\nok() {{ :; }}\nDIR="$1"\nseed_searxng', "_", str(tmp)],
                   check=True, env=_env())
    return (tmp / "searxng/settings.yml").read_text()


def _seed_bootstrap(tmp: pathlib.Path) -> str:
    """Run bootstrap.sh's real settings.yml heredoc against ``tmp``."""
    src = (ROOT / "scripts/bootstrap.sh").read_text()
    m = re.search(r'^    cat > "\$SEARXNG_DIR/settings\.yml" <<SEARXNG\n.*?^SEARXNG$', src, re.S | re.M)
    assert m, "bootstrap.sh no longer writes settings.yml with this heredoc — point the test at the new shape"
    subprocess.run(["bash", "-c", f'set -euo pipefail\nSEARXNG_DIR="$1"\n{m.group(0)}', "_", str(tmp)],
                   check=True, env=_env())
    return (tmp / "settings.yml").read_text()


def _loaded_by(settings: dict) -> set[str]:
    """The asked engines this settings.yml leaves loadable under the pinned image's defaults."""
    reactivated = {e["name"] for e in settings.get("engines") or [] if e.get("inactive") is False}
    return {e for e in _asked() if e not in UPSTREAM_INACTIVE or e in reactivated}


def test_the_engine_never_asks_for_an_engine_searxng_does_not_load():
    """`startpage` is inactive upstream and the seed leaves it so: asking for it only lit /health's warning."""
    assert "startpage" not in _asked() and "startpage news" not in _asked()
    assert {"mojeek", "brave", "bing", "google cse"} <= _asked()


@pytest.mark.parametrize("seed", [_seed_install, _seed_bootstrap], ids=["install.sh", "bootstrap.sh"])
def test_each_installer_seeds_a_settings_yml_that_loads_every_asked_engine(seed, tmp_path):
    text = seed(tmp_path)
    s = yaml.safe_load(text)
    assert s["use_default_settings"] is True
    assert "json" in s["search"]["formats"]
    assert s["general"]["contact_url"].startswith("https://")      # wikipedia/wikidata refuse to load without it
    assert re.fullmatch(r"[0-9a-f]{32}", s["server"]["secret_key"])
    assert _loaded_by(s) == _asked()


def test_both_installers_seed_the_same_settings(tmp_path):
    (tmp_path / "i").mkdir()
    (tmp_path / "b").mkdir()
    a, b = _seed_install(tmp_path / "i"), _seed_bootstrap(tmp_path / "b")
    assert a != b                                                    # each draws its own secret
    strip = re.compile(r'secret_key: "[0-9a-f]+"')
    assert strip.sub("S", a) == strip.sub("S", b)


def test_the_load_check_bites_on_the_old_seed():
    """The pre-§17.3550 seed (no contact_url, no mojeek block) must fail the same check."""
    old = {"use_default_settings": True, "search": {"formats": ["html", "json"]},
           "server": {"secret_key": "0" * 32, "limiter": False, "image_proxy": True}}
    assert _asked() - _loaded_by(old) == {"mojeek"}
    assert "contact_url" not in old.get("general", {})
