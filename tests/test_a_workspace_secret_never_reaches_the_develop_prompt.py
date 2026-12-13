r"""§17.2437 — a secret a service's files carry never reaches the develop model, held by the engine or not.

Before, only a file NAMED as a secret and a value the engine already HOLDS were masked; `/opt/panel/.env`'s
JELLYFIN_TOKEN (no runner secret of that name) or `Environment=PIHOLE_PASSWORD=…` in the unit file went into
`build_prompt` verbatim, to a cloud-routable role, every round, and llm_traces kept it. Values here are made up.
"""
from __future__ import annotations

from app.modules import develop as dv

TOKEN = "q7Lk2Vb9Xw3Nz8Rt5Yp1Hd6Fj4Gm0Sc"
PW = "Tr0ub4dor-and-3"
WS = {
    "/opt/panel/.env": f"JELLYFIN_TOKEN={TOKEN}\nSONARR_API_KEY=@@SCAFFOLD:SONARR_API_KEY@@\nPORT=3001\n",
    "/etc/systemd/system/panel.service": f"[Service]\nEnvironment=PIHOLE_PASSWORD={PW}\nEnvironment=PORT=3001\n"
                                         "ExecStart=/usr/bin/node /opt/panel/server.js\n",
    "/opt/panel/config/settings.json": f'{{"adminPassword": "{PW}", "host": "10.9.8.7"}}\n',
    "/opt/panel/server.js": "const password = req.body.password;\nconst token = getToken();\n"
                            "const apiKey = process.env.SONARR_API_KEY;\nsecret = cfg['secret'];\n",
}
HOST = dv.Host(guest="111", workdir="/opt/panel", unit="panel.service", vm=False)
NODE = {"node_key": "T1", "title": "Fix the panel login", "description": "edit /opt/panel/server.js"}


def test_no_secret_value_reaches_the_prompt_and_code_and_marks_survive():
    prompt = dv.build_prompt(NODE, HOST, "facts", WS, {"/opt/panel/.env": f"JELLYFIN_TOKEN={TOKEN}\n"}, "", 2)
    assert TOKEN not in prompt and PW not in prompt
    assert "JELLYFIN_TOKEN=" + dv.SECRET_MASK in prompt
    assert "Environment=PIHOLE_PASSWORD=" + dv.SECRET_MASK in prompt
    assert "SONARR_API_KEY=@@SCAFFOLD:SONARR_API_KEY@@" in prompt          # the mark the delivery fills
    assert "PORT=3001" in prompt and '"host": "10.9.8.7"' in prompt         # what is not a secret stays
    for line in WS["/opt/panel/server.js"].splitlines():                    # code stays code
        assert line in prompt, line


def test_a_version_that_writes_a_mask_back_is_refused():
    shown = dv.prompt_view(WS["/etc/systemd/system/panel.service"], "/etc/systemd/system/panel.service")
    files = {"/etc/systemd/system/panel.service": shown.replace("PORT=3001", "PORT=3002"),
             "/opt/panel/config/settings.json": dv.prompt_view(WS["/opt/panel/config/settings.json"], "x.json"),
             "/opt/panel/server.js": WS["/opt/panel/server.js"]}
    refused = dv.writes_a_secret_file(files)
    assert sorted(r["command"] for r in refused) == ["/etc/systemd/system/panel.service: (masked value)",
                                                      "/opt/panel/config/settings.json: (masked value)"]


def test_a_secret_kind_file_is_shown_as_its_keys():
    assert dv.SECRET_FILE_RE.search(".pgpass") and dv.SECRET_FILE_RE.search(".npmrc")
    assert not dv.SECRET_FILE_RE.search(".env")                             # it carries marks; masked by key instead
    shown = dv.mask_secret_file("/opt/panel/api-token.env", f"TOKEN={TOKEN}\n# note\nUSER=panel\n")
    assert shown == f"TOKEN={dv.SECRET_MASK}\n# note\nUSER={dv.SECRET_MASK}\n"
