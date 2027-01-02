"""§17.2890 — the RUN-PATH gate registry: every gate that judges a block before it runs on a machine, named, with
the run paths it must be applied on, and a stable code on every refusal it makes.

Why this exists (review 2026-12-12, runs-13). The supervised-run gates grew one incident at a time inside
`supervised_runs.frame_run` -- over seventy of them, each `refused = refused + some_gate(…)` -- and the other run
paths re-ran whichever ones someone remembered: `resolve_run` re-ran three on the final text, the assist local
runner's `/assist/{sid}/run` ran only the runner's own allow-list check, so a block approved there could put a
secret on `pct exec`'s command line or into the transcript that the job path would have refused. The same lesson
as the assist loop's §17.1085 registry (`assist_gates.GATES`, whose `Gate` record this reuses): a gate that is not
listed with the surfaces it must cover reaches some and misses others.

Three things are made true here, and `tests/test_run_gates_registry_17_2890.py` holds them:
- REGISTRY: `RUN_GATES` lists every gate on the run paths (``kind="run"``), with the paths it must be applied on.
  The test walks `frame_run`, `resolve_run` and the assist route: every gate a path calls is registered, and every
  gate registered for a path is called there.
- CODES: every refusal a run path returns carries a stable ``code`` (`with_codes`), keyed on the marker text the
  engine already registers for each refusal (`supervised_runs._SHAPE_REFUSALS`, §17.1269) -- so the UI, the logs
  and the tests key on ``refused[i]["code"]`` instead of a phrase that changes when a message is reworded.
- FAIL CLOSED: `judge_each_gate` (§17.2357) runs gates one by one and turns a gate that cannot judge into a refusal.
"""
from __future__ import annotations

import logging
from typing import Optional

from app.modules.assist_gates import Gate

logger = logging.getLogger("scaffold")

# ── the run paths ─────────────────────────────────────────────────────────────────────────────────────────────────
RUN_FRAME = "run_frame"        # supervised_runs.frame_run — the frame the operator approves (job steps, develop, MCP writes)
RUN_RESOLVE = "run_resolve"    # supervised_runs.resolve_run — the final text, after the approval bound its values
RUN_ASSIST = "run_assist"      # routers/assist.assist_run_block — an assist walkthrough block on the local runner
ALL_PATHS: tuple[str, ...] = (RUN_FRAME, RUN_RESOLVE, RUN_ASSIST)
#: path -> (file under the repo root, the function whose body is the path)
RUN_PATH_CODE: dict[str, tuple[str, str]] = {
    RUN_FRAME: ("app/modules/supervised_runs.py", "frame_run"),
    RUN_RESOLVE: ("app/modules/supervised_runs.py", "resolve_run"),
    RUN_ASSIST: ("app/routers/assist.py", "assist_run_block"),
}

# ── stable refusal codes ──────────────────────────────────────────────────────────────────────────────────────────
#: The permission refusal (the operator's to grant, never redrafted around) and the denylist (never runs at all).
NOT_ALLOWED_CODE = "not_on_the_write_allow_list"
DENYLIST_CODE = "denylisted"
#: a refusal whose text carries no registered marker: logged (`run_refusal_uncoded`) so the gap is seen
UNCLASSIFIED_CODE = "unclassified"
#: marker → code, in `supervised_runs._SHAPE_REFUSALS` order (first match wins, exactly as `whose_gap` reads it).
#: A code is written once and never derived again: rewording a marker keeps its code. The test holds the keys to
#: `_SHAPE_REFUSALS`, in order, and the codes unique.

REFUSAL_CODES: dict[str, str] = {
    'substitution/heredoc': 'substitution_heredoc',
    'redirect': 'redirect',
    'empty': 'empty',
    'cannot report an HTTP error': 'cannot_report_http_error',
    'takes loopback down with it': 'takes_loopback_down_with',
    'the engine cannot place its own service container': 'engine_cannot_place_own_service_container',
    "is held in a variable the engine cannot resolve to one of this lab's machines": 'held_variable_engine_cannot_resolve_one_lab',
    'prints a new secret once': 'prints_new_secret_once',
    'a file named as a secret': 'file_named_secret',
    'runs only inside the container': 'runs_only_inside_container',
    'does not parse on its own': 'does_not_parse_own',
    'sed rejects this program': 'sed_rejects_program',
    'ON THE HOST': 'on_the_host',
    'not valid Python': 'not_valid_python',
    'cannot even be split': 'cannot_even_split',
    'the reply is read before it is parsed': 'reply_read_before_parsed',
    'only passes a stored value': 'only_passes_stored_value',
    'waits on something off this machine': 'waits_something_off_machine',
    'dies at the first one that hangs': 'dies_at_first_one_hangs',
    'against a': 'slice_against_a_timeout',
    'whether the KEY `propertyName` appears': 'whether_key_propertyname_appears',
    'by a phrase list': 'phrase_list',
    "without reading the body's `propertyName`": 'without_reading_body_propertyname',
    "has no 'needs_input' verdict": 'has_no_needs_input_verdict',
    'a secret cannot be written into a file': 'secret_cannot_written_into_file',
    'elevates only the first command of a line': 'elevates_only_first_command_line',
    "runs in the runner's own shell on the Proxmox HOST": 'runs_runner_own_shell_proxmox_host',
    'this step says it is READ ONLY': 'step_says_read_only',
    'is the work of a later step': 'later_steps_work',
    'copies a file onto itself': 'copies_onto_itself',
    "calls a held file's function against its signature": 'calls_a_held_function_wrongly',
    'reads what it started in the background before it can have ended': 'reads_before_the_background_work_ends',
    'reads a file before the command that writes it': 'reads_a_file_a_later_command_writes',
    'says was written:': 'a_file_only_a_step_that_ran_nothing_wrote',
    'reads the JSON a held program writes against its shape': 'reads_a_written_json_against_its_shape',
    'waits for a file, and nothing after the waits fails when it is still missing': 'waits_with_nothing_failing_after',
    'writes a file a held program writes': 'writes_a_file_a_held_program_writes',
    'holds a Markdown fence line': 'markdown_fence_line_in_file',
    "a field this endpoint's objects do not have": 'field_endpoint_objects_do_not_have',
    'lines for every item': 'lines_for_every_item',
    'inside single quotes is left alone by the shell': 'inside_single_quotes_left_alone_shell',
    'and nothing sets it': 'nothing_sets',
    'but set in a DIFFERENT command': 'but_set_different_command',
    'is expanded by GUEST': 'expanded_guest',
    'never imports or assigns': 'never_imports_or_assigns',
    'different filesystems': 'different_filesystems',
    "keep a setting in the object's `fields` array": 'keep_setting_object_fields_array',
    'VALIDATES the whole resource': 'validates_whole_resource',
    'does not accept': 'does_not_accept',
    'definition in this program takes fewer': 'definition_program_takes_fewer',
    'cannot witness the work': 'cannot_witness_work',
    'the verify channel will refuse this check': 'verify_channel_will_refuse_check',
    'a credential into the block as a literal value': 'credential_into_block_literal_value',
    'points a PUBLIC DNS name at a private address': 'points_public_dns_name_at_private_address',
    'is the only field this rewrite of net0 may change': 'only_field_rewrite_net0_may_change',
    'lines it holds now would be lost': 'lines_holds_now_would_lost',
    'lives on the Proxmox HOST, not inside a guest': 'lives_proxmox_host_not_inside_guest',
    'not inside a guest, which has none of it': 'not_inside_guest_which_has_none',
    'is read inside the guest, where the runner never sends it': 'read_inside_guest_where_runner_never_sends',
    'a note the drafter left for a person': 'note_drafter_left_for_person',
    "is regenerated by cloud-init from the VM's Proxmox settings on every boot": 'regenerated_cloud_init_from_vm_proxmox',
    'is run as a READ, unprivileged': 'run_read_unprivileged',
    'identifies nothing': 'identifies_nothing',
    'which does not hold one': 'which_does_not_hold_one',
    "is spliced into `pct exec`'s command line": 'spliced_into_pct_exec_command_line',
    "has not been confirmed as one of this lab's machines": 'has_not_been_confirmed_one_lab_machines',
    'could not judge this block': 'could_not_judge_block',
    'OUTSIDE the file it edits': 'outside_file_edits',
    'is a value the engine READS': 'value_engine_reads',
    'nothing can give it the key': 'nothing_can_give_key',
    'type-checked this program before offering it': 'type_checked_program_before_offering',
    'has no check at all': 'has_no_check_at_all',
    'reads every `$UPPER` reference as a secret': 'reads_every_upper_reference_secret',
    "writes the secret's NAME where its VALUE belongs": 'writes_secret_name_where_value_belongs',
    'which sudo LOGS': 'which_sudo_logs',
    'the call can only fail': 'call_can_only_fail',
    'this edit changes NOTHING': 'edit_changes_nothing',
    'no check reads that API back': 'no_check_reads_api_back',
    'pasted inside a quoted shell word': 'pasted_inside_quoted_shell_word',
    'reaches port': 'reaches_port',
    'same API the check reads': 'same_api_check_reads',
    'this file RUNS ITSELF': 'file_runs_itself',
    "reads only the engine's OWN script": 'reads_only_engine_own_script',
    'rewrites the whole file when it stops': 'rewrites_whole_file_when_stops',
    'appears only in the verify': 'appears_only_verify',
    'inside an ssh command line': 'inside_ssh_command_line',
    'reads the neighbour table cold': 'reads_neighbour_table_cold',
    'is an assumption': 'assumption',
    'is stopped (`': 'stopped',
    'fails before it starts': 'fails_before_starts',
    "'s address: the engine measured": 'address_engine_measured',
    'is a placeholder, not a value': 'placeholder_not_value',
    'appears nowhere the engine holds': 'appears_nowhere_engine_holds',
    'appears in nothing the engine holds': 'appears_nothing_engine_holds',
    'is not a unit anything the engine holds names': 'not_unit_anything_engine_holds_names',
    'cannot resolve names': 'cannot_resolve_names',
    'content cut': 'content_cut',
    'ends inside a heredoc': 'ends_inside_heredoc',
    "nothing has put this host's key on guest": 'nothing_has_put_host_key_guest',
    'is a VM on this host, not a container': 'vm_host_not_container',
    'is a container on this host, not a VM': 'container_host_not_vm',
    'is ALREADY': 'already',
    'is already taken on this host': 'already_taken_host',
    'there is no guest': 'there_no_guest',
    'has never been written': 'has_never_been_written',
    'is not an interface on this host': 'not_interface_host',
    'is fed input here without `--pass-stdin 1`': 'fed_input_here_without_pass_stdin_1',
    'forgets a host key and pins nothing': 'forgets_host_key_pins_nothing',
    'answers JSON, and this hands that JSON to a text tool': 'answers_json_hands_json_text_tool',
    "the engine writes a block's files on the Proxmox": 'engine_writes_block_files_proxmox',
    'the rehearsal ran this block against copies of the real files': 'rehearsal_ran_block_against_copies_real',
    'a Proxmox HOST tool': 'proxmox_host_tool',
    'and JSON is not shell quoting': 'json_not_shell_quoting',
    'is done by the calling shell, not by sudo': 'done_calling_shell_not_sudo',
    'and nothing runs it': 'nothing_runs',
    'reads the address itself and asks the operator for it': 'reads_address_itself_asks_operator_for',
    "is this host's own address": 'host_own_address',
    'asks the operator for a password the runner holds': 'asks_operator_for_password_runner_holds',
    'is not waiting for the guest': 'not_waiting_for_guest',
    'changes the machine it reports on': 'changes_machine_reports',
    'PRINTS a whole systemd unit': 'prints_whole_systemd_unit',
    "PRINTS the unit's environment": 'prints_unit_environment',
    'written BEFORE its commands run': 'written_before_commands_run',
    "where this step's own command gives it literally": 'where_step_own_command_gives_literally',
    'is a value this block makes itself': 'value_block_makes_itself',
    'reads this value itself and asks the operator for it': 'reads_value_itself_asks_operator_for',
    'uses bash-only syntax': 'uses_bash_only_syntax',
}


def refusal_code(refusal: Optional[dict]) -> str:
    """§17.2890 — the stable code of one ``{command, why}`` refusal."""
    r = refusal or {}
    why = str(r.get("why") or "")
    if why.startswith("not on the write-allow list"):
        return NOT_ALLOWED_CODE
    from app.modules.assist_supervised import catastrophic
    cmd = str(r.get("command") or "")
    if cmd and why and catastrophic(cmd) == why:
        return DENYLIST_CODE
    for marker, code in REFUSAL_CODES.items():
        if marker in why:
            return code
    return UNCLASSIFIED_CODE


def with_codes(refused: Optional[list]) -> list[dict]:
    """§17.2890 — every refusal with its ``code`` (one it already carries is kept). The one place a run path's
    refusals get their codes: `frame_run`'s frame, `resolve_run`'s ``not_runnable`` and the assist route's answer."""
    out: list[dict] = []
    for r in refused or []:
        if not isinstance(r, dict):
            continue
        if r.get("code"):
            out.append(r)
            continue
        code = refusal_code(r)
        if code == UNCLASSIFIED_CODE:
            logger.warning("run_refusal_uncoded why=%r", str(r.get("why") or "")[:160])
        out.append({**r, "code": code})
    return out


def judge_each_gate(gates, *args) -> list[dict]:
    """§17.2357 — run each refusal gate on its own, and fail CLOSED: a gate that cannot judge the block refuses it.

    The four service gates were one expression in one ``try``: `with_constants` raised `re.error` on a drafted
    constant (`"^\\d+ lines"`), the ``except Exception`` logged it, and all four refusals were dropped for that draft
    -- a block nothing judged, offered to run. Now one gate's error costs only that gate's verdict, and the verdict
    it could not give is a refusal the operator sees (the block parks), never a silent pass. A ``TypeError`` is still
    raised (§17.1359): a signature that no longer matches is a defect in this file, not a condition to park.

    §17.2890 — moved here from `supervised_runs` with the registry (re-exported there under the same name)."""
    out: list[dict] = []
    for name, gate in gates:
        try:
            out += list(gate(*args) or [])
        except TypeError:
            raise
        except Exception as exc:
            logger.warning("gate_could_not_judge gate=%s err=%r", name, exc)
            out.append({"command": "", "why": (
                f"the engine's `{name}` check could not judge this block ({type(exc).__name__}: {str(exc)[:160]}), "
                "so it is not offered to run unjudged — redraft it, or tell the engine what to change (§17.2357).")})
    return out


# ── the registry ──────────────────────────────────────────────────────────────────────────────────────────────────

def _g(symbol: str, module: str, since: str, what: str, *, real: str = "",
       paths: tuple[str, ...] = (RUN_FRAME,)) -> Gate:
    """One run-path gate. ``symbol`` is the name the path's code calls it by (an import alias where `frame_run`
    imports it under one), ``real`` the function's own name in ``module`` when that differs."""
    return Gate(name=symbol.lstrip("_"), kind="run", module=module, symbol=real or symbol, surfaces=paths,
                since=since, what=what, alias=symbol if real else "")


#: Every gate on the run paths. `frame_run` applies all of them (its drafted shape and the measured machine); the
#: final-text gates are applied again by `resolve_run` (after the approval bound its values) and by the assist route
#: (a block approved in a walkthrough), because they judge only the text that will run. A gate whose verdict needs
#: the drafting context (the step's text, the measured services, the ledger) is the frame's.
RUN_GATES: tuple[Gate, ...] = (
    _g('a_redirect_sudo_does_not_cover', 'service_truth', '§17.1405', "`sudo x && printf … > FILE`: the redirect is the calling shell's, not sudo's."),
    _g('edits_a_config_the_service_rewrites', 'service_truth', '§17.1346', 'editing a config the service itself writes, while it runs.'),
    _g('loopback_on_the_host', 'service_truth', '§17.1368', "a block running ON THE HOST reaching a guest's port on loopback."),
    _g('values_from_another_guest', 'service_truth', '§17.1346', "a command running in one guest using another guest's port or path."),
    _g('curl_writes_without_fail', 'supervised_runs', '§17.1234', '``[{command, why}]`` for every write-shaped `curl` whose exit code cannot report an HTTP error.'),
    _g('public_dns_to_private_address', 'supervised_runs', '§17.1453', '``[{command, why}]`` for a dynamic-DNS update that would point a public name at an address only the LAN can reach.'),
    _g('pve_config_written_inside_a_guest', 'supervised_runs', '§17.1459', "`/etc/pve` is the Proxmox host's cluster filesystem; a guest has none. Live (ADD151): every guest's firewall file was written INSIDE that guest …"),
    _g('host_only_inside_a_guest', 'supervised_runs', '§17.1473', "§17.1459 for READS too: /etc/pve and the host's tools exist only on the Proxmox host, so a check of them run inside a guest can only fail, however …"),
    _g('secret_inside_a_guest_script', 'supervised_runs', '§17.1488', "the runner hands a stored secret only to the HOST command whose text names it; a script that runs inside a guest (an in_ct/in_vm helper's REMOTE …"),
    _g('pipe_escapes_the_guest', 'supervised_runs', '§17.1248', 'a pipe after `pct exec` runs the right-hand side on the HOST.'),
    _g('compound_write_on_a_head_only_runner', 'supervised_runs', '§17.1283', 'a runner older than helper 19 prefixes `sudo -n` to the command STRING, so only the first simple command of a line is elevated. Live: `qm status …'),
    _g('locals_the_runner_reads_as_secrets', 'supervised_runs', '§17.1578', 'an UPPERCASE name the block sets and then reads, on a runner that demands a value for EVERY `$UPPER` reference.'),
    _g('secrets_sudo_would_log', 'supervised_runs', '§17.1720', 'a held secret, on a runner that elevates and is older than helper 24: refused, Run off.'),
    _g('single_quoted_names_the_runner_reads_as_secrets', 'supervised_runs', '§17.1638', 'any OTHER `$UPPER` inside single quotes that no store holds: the shell leaves it alone, the runner demands it as a secret and refuses the approved …'),
    _g('a_secret_name_written_as_its_value', 'supervised_runs', '§17.1581', "a held secret's NAME typed where its VALUE belongs."),
    _g('read_head_redirects_into_system', 'supervised_runs', '§17.1462', '`cat > /etc/… <<EOF` on a runner that elevates only WRITES. The runner classifies a line by its head; `cat`/`echo`/`printf` are reads, run …'),
    _g('commands_never_reach_the_guest', 'supervised_runs', '§17.1285', 'a step ABOUT a guest whose commands all run on the host.'),
    _g('writes_in_a_read_only_step', 'supervised_runs', '§17.1637', 'a step that says it changes nothing, drafted with a line that changes something.'),
    _g('a_later_steps_files', 'supervised_runs', '§17.4170', "a block that works on files only LATER steps of the plan name: that step's work, done before the steps (and approvals) between."),
    _g('copies_onto_itself', 'supervised_runs', '§17.4200', 'a `cp`/`mv`/`install` whose source and destination are the same path: it fails the step and does nothing.'),
    _g('calls_a_held_function_wrongly', 'supervised_runs', '§17.4240', "a written script that calls a held module's function against its signature (an argument missing, unknown or extra, or a name it lacks): it stops on the machine."),
    _g('reads_before_the_background_work_ends', 'supervised_runs', '§17.4310', "a block that starts work detached and reads what it writes with no wait between: each command runs once, so the read finds it missing."),
    _g('reads_a_file_a_later_command_writes', 'supervised_runs', '§17.4320', "a command that reads a file only a later line of the same block writes: the lines run in order, so the read finds it missing."),
    _g('a_file_only_a_step_that_ran_nothing_wrote', 'supervised_runs', '§17.4330', "a block that reads a file only an earlier model step's text says was written: that step ran nothing, so the file is not there."),
    _g('reads_a_written_json_against_its_shape', 'supervised_runs', '§17.4340', "Python that reads the JSON a held program writes against the shape it writes it in (a keyed map looped over as records, a key it lacks): it stops after the work."),
    _g('waits_with_nothing_failing_after', 'supervised_runs', '§17.4360', "a block that waits for a file and goes on whether or not it came: a wait that ran out passes silently and the step is recorded done before its work is."),
    _g('writes_a_file_a_held_program_writes', 'supervised_runs', '§17.4380', "Python in the block that writes, itself, a file a held program writes: the file holds what the re-implementation computed, not what the program does."),
    _g('file_writes_will_not_work', 'supervised_runs', '§17.1271', 'refuse a written file the machine would reject or the interpreter could not run, before the operator is asked to approve it.'),
    _g('a_file_in_a_folder_the_step_makes', 'supervised_runs', '§17.1960', "a written file whose folder this very step creates cannot land: the runner writes a step's files BEFORE any of its commands run, and its …"),
    _g('a_literal_the_step_gives_made_a_placeholder', 'supervised_runs', '§17.2055', "a command the step's own text gives LITERALLY, drafted back with one of its values turned into a ``<PLACEHOLDER>``."),
    _g('payload_will_not_compile', 'supervised_runs', '§17.1257', 'compile the code the block hands to another interpreter.'),
    _g('a_heredoc_program_will_not_compile', 'supervised_runs', '§17.1723', "§17.1257's compile, for the shape the engine teaches most: `python3 - <<'PY'`."),
    _g('the_reply_is_read_before_it_is_parsed', 'supervised_runs', '§17.1723', '`r.read(…)` and `json.load(r)` on one response: the read consumes what `json.load` was to parse.'),
    _g('a_cut_read_still_prints_a_block_per_item', 'supervised_runs', '§17.1745', 'a read whose last run was CUT, redrafted to print several lines for every item again.'),
    _g('script_secret_not_passed', 'supervised_runs', '§17.1256', 'a written script reads a secret the command running it never gets.'),
    _g('the_block_runs_its_own_scaffolding', 'supervised_runs', '§17.1355', 'a written file whose content runs the file itself.'),
    _g('_a_check_that_writes', 'check_writes', '§17.1659', 'a check never changes what it checks', real='a_check_that_writes'),
    _g('a_check_that_only_reads_the_scaffolding', 'supervised_runs', '§17.1355', "a check that reads only the engine's own script proves nothing."),
    _g('changes_an_api_without_reading_it', 'supervised_runs', '§17.1362', 'the block changed something through an API no check reads back.'),
    _g('a_machine_value_in_a_shell_word', 'supervised_runs', '§17.1367', 'a value read from a machine, pasted into a shell word.'),
    _g('secret_command_line_refusals', 'supervised_runs', '§17.2361', 'the secret-in-a-command-line gates, as ONE set: frame_run runs it on the drafted shape and resolve_run runs it again on what will actually run.', paths=ALL_PATHS),
    _g('a_command_that_does_not_parse', 'supervised_runs', '§17.1616', 'every command of a block runs as its OWN runner call, so each must parse alone (`bash -n`).'),
    _g('_wrong_fields', 'arr_api_shapes', '§17.1694', '``[{command, why}]`` for a draft that reads a field the shape of the endpoint it calls rules out.', real='wrong_fields'),
    _g('_cannot_work', 'arr_api_shapes', '§17.1717', '``[{command, why}]`` for *arr API calls that fail before they reach anything.', real='calls_that_cannot_work'),
    _g('_prowlarrs', 'arr_api_shapes', '§17.2030', '``[{command, why}]`` for a call to a resource only Prowlarr has, aimed at Radarr, Sonarr or Lidarr.', real='calls_to_prowlarrs_resources'),
    _g('an_engine_service_it_cannot_place', 'supervised_runs', '§17.2892', "a deploy of the engine's own FlareSolverr/Byparr container, or the add-indexers step that points Prowlarr at Byparr, when the engine cannot read …"),
    _g('a_sed_program_that_does_not_compile', 'supervised_runs', '§17.1617', 'a `sed` program that sed itself rejects. Each one is compiled against empty input (`sed -n -e PROG </dev/null`: no file, nothing edited) and …'),
    _g('_toic', 'guest_evidence', '§17.1614', "a block calls `<tool>` bare while the job's own records run it only as `docker exec <ctr> <tool>`.", real='tools_only_in_containers'),
    _g('reads_the_neighbour_table_cold', 'supervised_runs', '§17.1288c', '`ip neigh` lists the machines THIS host has exchanged packets with; a VM that just booted and talked only to the router is not in it, and waiting …'),
    _g('ssh_assumes_the_guests_account', 'supervised_runs', '§17.1288h', "a literal account on an ssh into the step's guest is a GUESS unless something the engine holds names it. Live, ADD82's fourth clean draft wrote …"),
    _g('reads_the_address_and_asks_for_it', 'supervised_runs', '§17.1288l', "a block that READS a guest's address (`ip neigh show | grep <mac>`) and then writes `<PALWORLD_IP>` for the operator to type is asking for a value …"),
    _g('targets_the_host_as_the_guest', 'supervised_runs', '§17.1288l', "on a step about a guest, a ping/ssh/ssh-copy-id aimed at the HOST's own address (the system map's `host` entry) is aimed at the wrong machine. …"),
    _g('placeholder_values_in_files', 'supervised_runs', '§17.1306', "`admin@example.com` in a file the block writes is not a value, it is the model saying it had none. Live, ADD88's Caddyfile came back as `{ email …"),
    _g('invented_email_in_files', 'supervised_runs', '§17.1307', "an e-mail address in written content that appears in no fact, no pin and not in the step's own text was made up. Live, ADD88's Caddyfile opened …"),
    _g('unsourced_addresses_in_files', 'supervised_runs', '§17.1312', "an IPv4 literal written into a file or a command must appear in something the engine holds: a fact, a pin, the system map, the step's own text, or …"),
    _g('unsourced_service_name', 'supervised_runs', '§17.1327', 'a systemd unit a block starts, enables or reads must be one that something the engine holds names AS A UNIT: this block writes its unit file, or a …'),
    _g('asks_for_a_secret_the_store_holds', 'supervised_runs', '§17.1288m', 'on a step about a guest, a NEW password placeholder when the runner already holds the mass password is a question the operator has answered: every …'),
    _g('waits_on_a_fixed_address', 'supervised_runs', '§17.1288m', "on a step about a guest, a wait loop that pings a FIXED address is not waiting for the guest: the host's own address (§17.1288l) or the router …"),
    _g('a_program_that_uses_a_name_it_never_defines', 'supervised_runs', '§17.1377', 'an inline Python program referencing a name it never imports.'),
    _g('a_call_its_own_function_cannot_accept', 'supervised_runs', '§17.1379', "a call the program's OWN function rejects at call time."),
    _g('a_credential_set_where_the_api_does_not_keep_it', 'supervised_runs', '§17.1378', 'a secret assigned to a key the API drops, and a mask written back.'),
    _g('a_validating_endpoint_sent_an_empty_body', 'supervised_runs', '§17.1378b', 'a `/test` endpoint called with `{}` when it validates the object.'),
    _g('a_program_the_type_checker_says_will_raise', 'program_check', '§17.1380', 'refusals for the programs mypy says raise when they run.'),
    _g('a_check_that_proves_nothing', 'supervised_runs', '§17.1382', 'a check whose answer cannot depend on the step.'),
    _g('a_check_the_channel_will_refuse', 'supervised_runs', '§17.1390', 'a check the verify channel will not run is not a check.'),
    _g('a_credential_written_as_a_literal', 'supervised_runs', '§17.1391', 'a credential typed into the block instead of read.'),
    _g('an_id_sent_as_zero', 'supervised_runs', '§17.1382', 'an identifying field sent as 0, which identifies nothing.'),
    _g('a_pipe_the_guest_agent_never_reads', 'supervised_runs', '§17.1397', 'input fed to `qm guest exec` without `--pass-stdin 1` never arrives.'),
    _g('a_host_key_forgotten_not_pinned', 'supervised_runs', '§17.1399', 'a block that removes a known_hosts entry must pin the real key, not trust the next answer.'),
    _g('the_agents_json_read_as_text', 'supervised_runs', '§17.1400', "`qm guest exec`'s answer is JSON; a text tool reading it reads the wrapper."),
    _g('a_host_file_run_inside_a_guest', 'supervised_runs', '§17.1403', "the engine writes a block's files on the HOST; inside a guest they are not there."),
    _g('json_used_as_shell_quoting', 'supervised_runs', '§17.1405', 'JSON.stringify is not shell quoting.'),
    _g('reads_a_key_where_the_service_does_not_keep_it', 'machine_values', '§17.1383', "the block reads a service's API key from a path that has none."),
    _g('authenticates_instead_of_reading_the_key', 'machine_values', '§17.1384', 'the block logs in to a service whose key the engine can read.'),
    _g('a_host_program_needs_a_key_only_the_guest_can_read', 'machine_values', '§17.1385', 'a host-side program calling a service whose key it cannot get.'),
    _g('a_file_read_on_another_machine', 'service_truth', '§17.1377', 'a file written on one machine and read on another.'),
    _g('loops_the_network_without_a_budget', 'supervised_runs', '§17.1268', 'a block that cannot finish in the time it is given.'),
    _g('loop_dies_on_one_dead_party', 'supervised_runs', '§17.1274', 'a loop over third parties that one of them can kill.'),
    _g('disables_loopback_ipv6', 'supervised_runs', '§17.1570d', 'the block switches IPv6 off on ALL interfaces, loopback included.'),
    _g('classifies_by_key_presence', 'supervised_runs', '§17.1278', 'a block that tells a malformed request from a dead third party by whether the KEY `propertyName` appears in the body.'),
    _g('secret_output_refusals', 'supervised_runs', '§17.2056', 'the ONE judgement of whether a block puts a secret into its output (§17.1603, §17.1652, §17.1673, §17.1958), made by `frame_run` on the checks the …', paths=ALL_PATHS),
    _g('gate_block', 'assist_supervised', '§17.1185', "the runner's own denylist and write-allow list, byte-equal with the runner: nothing is sent that it would refuse", paths=ALL_PATHS),
    _g('bash_programs_handed_to_sh', 'supervised_runs', '§17.1982', "a program handed to a POSIX `sh` (`sh -c '…'`, `sh -s <<EOF`, `sh FILE`, on the host, through `pct exec` / `qm guest exec` / `sudo`, or in a …"),
    _g('values_the_block_makes', 'supervised_runs', '§17.1968', "a ``<NAME>`` whose value the block's OWN commands produce is not an input."),
    _g('reads_a_value_and_asks_for_it', 'supervised_runs', '§17.1968b', 'a ``<NAME>`` whose value another command of the SAME block reads off the machine.'),
    _g('still_asked', 'machine_values', '§17.1332', 'an input the frame would still ask the operator for although a machine holds it'),
    _g('engine_still_asked', 'machine_values', '§17.1333', "an input the frame would still ask for although the engine itself holds it (its own address)"),
    _g('model_server_still_asked', 'machine_values', '§17.4280', "an input the frame would still ask for although the engine knows where its own model server answers the runner's machine"),
    _g('secrets_in_files', 'supervised_runs', '§17.1589', 'a secret written into a file the block writes, resolved or not, is still in a file'),
    _g('verify_needs_a_value_the_run_never_used', 'supervised_runs', '§17.1288d', 'a check that needs a value the run never uses (dropped when another check is left; refused when none would be)'),
    _g('variables_nothing_sets', 'supervised_runs', '§17.1348', 'a command that reads a variable nothing provides.'),
    _g('destructive_rewrites', 'rewrite_guard', '§17.1457', "the last look before anything runs: a rewrite that would lose what the machine holds now (a guest's net0, a netplan written over)", paths=(RUN_RESOLVE, RUN_ASSIST)),
)

BY_NAME: dict[str, Gate] = {g.name: g for g in RUN_GATES}


def call_symbol(g: Gate) -> str:
    """The name a path's code calls this gate by."""
    return g.alias or g.symbol


def gates_for(path: str) -> list[Gate]:
    return [g for g in RUN_GATES if path in g.surfaces]
