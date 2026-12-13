# §17.2354 — known hits (4) and known misses for rules/ast-grep/no-splice-into-sh-c.yml. Not imported by anything.
gid, x, p, cand, g, u = "101", "/opt/x", "pct exec 101 --", "radarr", "101", "radarr"

hit_fstring = f"pct exec {gid} -- sh -c 'ls {x}'"
hit_concatenated = (f"{p} sh -c 'systemctl show "
                    f"-p Id {cand}'")
hit_format = "pct exec {} -- sh -c 'id {}'".format(g, u)
hit_bash_double = f"pct exec {gid} -- bash -c \"systemctl stop {u}\""

miss_quoted_word = f"pct exec {gid} -- sh -c {x!r}"
miss_constant_payload = f"{p} sh -c 'ss -tlnp'"
miss_plain = "pct exec 1 -- sh -c 'ls'"
