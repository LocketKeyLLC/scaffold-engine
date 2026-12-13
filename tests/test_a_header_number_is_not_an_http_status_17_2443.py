"""§17.2443 — with `curl -i` only an `HTTP/x NNN` status line is a status; a header's number is not a passing probe.

Before: `_STATUS_LINE_RE` read any whitespace-delimited 3-digit number on every output line once `-i` was in the
command, so `Content-Length: 245` (or `Retry-After: 120`) counted as a pass and a test whose every probe failed was
recorded "done with findings -- the test ran (1 passed)". Addresses are made up.
"""
from app.modules import found_faults as tf

PANEL = "http://10.77.0.5:3001"
T = {"title": "Test the API routes", "description": "curl each route and report what fails."}


def test_headers_are_not_statuses():
    run = {"command": f"curl -si {PANEL}/api/a", "exit": 0, "ok": True,
           "output": "HTTP/1.1 503 Service Unavailable\nContent-Length: 245\nRetry-After: 120\nX-Count: 200\n\n{}"}
    passes, faults = tf._probe(run)
    assert passes == [] and faults == ["HTTP/1.1 503 Service Unavailable"]


def test_a_run_whose_every_probe_failed_is_not_done():
    runs = [{"command": f"curl -si {PANEL}/api/a", "exit": 0, "ok": True,
             "output": "HTTP/1.1 503 Service Unavailable\nContent-Length: 245\n\nupstream down"},
            {"command": f"curl -sf {PANEL}/api/b", "exit": 22, "ok": False,
             "output": "curl: (22) The requested URL returned error: 502"}]
    section, _reason = tf.findings_of_a_run(T, runs)
    assert "1 passed" not in section and "1 passed" not in _reason


def test_write_out_codes_still_read():
    p, f = tf._probe({"command": f"curl -s -o /dev/null -w '%{{http_code}}' {PANEL}/", "exit": 0, "output": "200"})
    assert p == ["200"] and f == []
    p, f = tf._probe({"command": f"curl -s -o /dev/null -w 'health %{{http_code}} %{{time_total}}s\\n' {PANEL}/h",
                      "exit": 0, "output": "health 503 0.004s"})
    assert p == [] and f == ["health 503 0.004s"]
    # -i AND -w: the status line counts, a bare code line counts, a header number does not
    p, f = tf._probe({"command": f"curl -si -w '\\n%{{http_code}}\\n' {PANEL}/x", "exit": 0,
                      "output": "HTTP/2 200\ncontent-length: 512\n\nbody\n200"})
    assert p == ["HTTP/2 200", "200"] and f == []
