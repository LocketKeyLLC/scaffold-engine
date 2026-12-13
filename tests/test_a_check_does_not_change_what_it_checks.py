"""§17.1659 — a check step does not change what it checks (job 5db1b088 T18 POSTed setPreferences)."""
from __future__ import annotations

from app.modules.check_writes import a_check_that_writes

T18 = {"title": "Verify qBittorrent's network interface is wg0"}
LIVE = ["pct exec 105 -- sh -c 'curl -s --fail-with-body -c /tmp/qb -H \"Referer: http://127.0.0.1:8080\" --data "
        "\"username=admin&password='\"$MASS_PASSWORD\"'\" http://127.0.0.1:8080/api/v2/auth/login'",
        "pct exec 105 -- sh -c 'curl -s --fail-with-body -b /tmp/qb -H \"Content-Type: application/json\" --data "
        "\"{\\\"outgoing_interface\\\":\\\"wg0\\\"}\" http://127.0.0.1:8080/api/v2/app/setPreferences'"]


def test_the_live_verify_that_writes_is_refused():
    out = a_check_that_writes(LIVE, T18)
    assert len(out) == 1 and "setPreferences" in out[0]["command"]


def test_tests_logins_reads_and_non_checks_pass():
    test_call = ["pct exec 103 -- sh -c 'curl -s -X POST -d @/tmp/dc.json http://127.0.0.1:7878/api/v3/downloadclient/test'"]
    read = ["pct exec 103 -- curl -s http://127.0.0.1:7878/api/v3/downloadclient"]
    assert a_check_that_writes(LIVE[:1] + test_call + read, T18) == []
    assert a_check_that_writes(LIVE, {"title": "Set qBittorrent's network interface to wg0"}) == []


def test_a_later_login_on_the_same_line_does_not_exempt_an_earlier_write():
    """§17.2334 (review 2026-12-12, runs-11) — the LAST URL of the whole line decided, so a login after the write
    exempted it."""
    one_line = ["curl -s -X POST http://10.9.8.7:8080/api/v2/app/setPreferences -d 'json={}' && "
                "curl -s http://10.9.8.7:8080/api/v2/auth/login"]
    assert len(a_check_that_writes(one_line, T18)) == 1
    # the login alone, and a login then a READ, still pass
    assert a_check_that_writes(["curl -s -d 'u=a' http://10.9.8.7:8080/api/v2/auth/login && "
                                "curl -s http://10.9.8.7:8080/api/v2/app/preferences"], T18) == []


def test_an_arr_command_post_is_a_write_unless_it_only_checks():
    rename = ["curl -s -X POST -H 'Content-Type: application/json' -d '{\"name\":\"RenameSeries\"}' "
              "http://127.0.0.1:8989/api/v3/command"]
    health = ["curl -s -X POST -d '{\"name\":\"CheckHealth\"}' http://127.0.0.1:8989/api/v3/command"]
    assert len(a_check_that_writes(rename, T18)) == 1
    assert a_check_that_writes(health, T18) == []
