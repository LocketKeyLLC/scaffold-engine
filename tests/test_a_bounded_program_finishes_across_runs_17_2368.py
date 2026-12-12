"""§17.2368 / §17.2369 — two of the engine's own in-guest programs, run for real against a fake service
(review 2026-12-12, runs2-8 / runs2-11).

§17.2368: the Sonarr rename took `series[:10]` unfiltered every run and exited 0 while telling the operator to "run
again for the rest" -- a library of more than 10 series never progressed. It now takes only series that still need
work and exits 3 (not finished) while any are unchecked: 25 series converge.
§17.2369: the Jellyfin organize program DELETEd a library before checking DRY, and on the real path deleted before
the POST that could fail.
"""
from __future__ import annotations

import json
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from urllib.parse import parse_qs, urlparse

import pytest

from app.modules import supervised_runs as sr


def _serve(port: int, handler):
    try:
        srv = HTTPServer(("127.0.0.1", port), handler)
    except OSError:
        pytest.skip(f"port {port} is taken in this lane")
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv


def _run(prog: str, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run([sys.executable, "-c", prog, "k", *args], capture_output=True, text=True, timeout=120)


class _Sonarr(BaseHTTPRequestHandler):
    series = {i: {"id": i, "title": f"Show {i}", "seasonFolder": i % 3 == 0} for i in range(1, 26)}
    renamed: set = set()

    def log_message(self, *a):
        pass

    def _send(self, obj):
        b = json.dumps(obj).encode()
        self.send_response(200); self.send_header("Content-Length", str(len(b))); self.end_headers(); self.wfile.write(b)

    def _body(self):
        n = int(self.headers.get("Content-Length") or 0)
        return json.loads(self.rfile.read(n) or b"null")

    def do_GET(self):
        u = urlparse(self.path)
        if u.path == "/api/v3/config/naming":
            return self._send({"id": 1, "renameEpisodes": True, "standardEpisodeFormat": "x"})
        if u.path == "/api/v3/series":
            return self._send(list(self.series.values()))
        if u.path == "/api/v3/rename":
            sid = int(parse_qs(u.query)["seriesId"][0])
            return self._send([] if sid in self.renamed else [{"episodeFileId": sid}])
        if u.path.startswith("/api/v3/command/"):
            return self._send({"id": 7, "status": "completed"})
        self._send({})

    def do_PUT(self):
        s = self._body(); self.series[s["id"]] = s; self._send(s)

    def do_POST(self):
        body = self._body()
        if body and body.get("name") == "RenameSeries":
            self.renamed.update(body["seriesIds"])
        self._send({"id": 7, "status": "completed"})


def test_a_library_of_25_series_converges():
    srv = _serve(8989, _Sonarr)
    try:
        codes = []
        for _ in range(4):
            r = _run(sr._SONARR_RENAME_PY)
            codes.append(r.returncode)
            if r.returncode == 0:
                break
            assert "REMAINING:" in r.stdout, r.stdout + r.stderr
        assert codes == [3, 0], codes                    # 17 without season folders: 10, then 7
        assert _Sonarr.renamed == set(range(1, 26))
        assert all(s["seasonFolder"] for s in _Sonarr.series.values())
    finally:
        srv.shutdown()


class _Jellyfin(BaseHTTPRequestHandler):
    calls: list = []
    fail_create = False

    def log_message(self, *a):
        pass

    def _send(self, obj, code=200):
        b = json.dumps(obj).encode()
        self.send_response(code); self.send_header("Content-Length", str(len(b))); self.end_headers(); self.wfile.write(b)

    def do_GET(self):
        self._send([{"Name": "Movies", "CollectionType": "mixed", "Locations": ["/media/movies"]},
                    {"Name": "Shows", "CollectionType": "tvshows", "Locations": ["/media/old"]}])

    def do_DELETE(self):
        self.calls.append(("DELETE", self.path)); self._send({})

    def do_POST(self):
        self.calls.append(("POST", self.path))
        if self.fail_create and self.path.startswith("/Library/VirtualFolders?"):
            return self._send({"error": "no"}, 500)
        self._send({})


def test_a_dry_run_deletes_nothing_and_a_failed_create_deletes_nothing():
    srv = _serve(8096, _Jellyfin)
    try:
        r = _run(sr._ORGANIZE_JELLYFIN_PY, "dry")
        assert r.returncode == 0 and "WOULD SET: Movies" in r.stdout
        assert [c for c in _Jellyfin.calls if c[0] == "DELETE"] == []
        _Jellyfin.calls.clear(); _Jellyfin.fail_create = True
        r = _run(sr._ORGANIZE_JELLYFIN_PY)
        assert r.returncode != 0 and "FAILED Movies" in r.stdout
        assert not any(m == "DELETE" and "name=Movies&" in p for m, p in _Jellyfin.calls), _Jellyfin.calls
        # the library of the right type got its path in place, nothing deleted
        assert ("POST", "/Library/VirtualFolders/Paths?refreshLibrary=false") in _Jellyfin.calls
        _Jellyfin.calls.clear(); _Jellyfin.fail_create = False
        r = _run(sr._ORGANIZE_JELLYFIN_PY)
        order = [(m, p.split("&")[0]) for m, p in _Jellyfin.calls]
        new = order.index(("POST", "/Library/VirtualFolders?name=Movies%20%28new%29"))
        gone = order.index(("DELETE", "/Library/VirtualFolders?name=Movies"))
        assert new < gone, order                      # created first, deleted after
        assert r.returncode == 0, r.stdout + r.stderr
    finally:
        srv.shutdown()
