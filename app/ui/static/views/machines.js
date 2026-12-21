// §17.1193 — connecting a machine is a SETTING, not a planning job.
//
// Until now the only door was "Walk me through it" on a capability card, which
// opened a research + plan + walkthrough job — nine open questions, a
// feasibility score and a DAG — to record a host, a port and a token. The
// operator said it plainly: "why am I making a whole 'nother plan just to
// connect it??? shouldn't the option already be programmed in?" Every
// comparable tool agrees: Ansible has an inventory, AWX and Jenkins have a
// Credentials form, Portainer has "Add environment", Proxmox has "Add node".
// None of them plan first. The walkthrough stays for anyone who wants it; it
// is no longer the only way in.
import * as api from "../api.js";
import { el, mount } from "../util.js";
import { errorPanel, loading, toast, askConfirm } from "../components.js";
import { reachInfo } from "../vocab.js";

const CLASS_TEXT = {
  ok: "answering",
  host_down: "nothing answered",
  stale_helper: "an older helper is running there",
  not_runner: "something else is on that port",
  unregistered: "no machine connected yet",
};

// §17.2313 — when the engine last asked, in words.
export function ago(iso, now = Date.now()) {
  const t = Date.parse(iso || "");
  if (!Number.isFinite(t)) return "";
  const s = Math.max(0, Math.round((now - t) / 1000));
  return s < 60 ? "just now" : s < 3600 ? `${Math.round(s / 60)} min ago` : `${Math.round(s / 3600)} h ago`;
}

// §17.2313 — the machine's status line, from what it ANSWERED (d.reach). It used to read "connected as …"
// whenever a row was saved — for a week while the runner refused every request with a 401.
export function reachLine(d, now = Date.now()) {
  const r = (d && d.runner) || {};
  const reach = (d && d.reach) || {};
  const at = `${r.name} at ${r.endpoint}`;
  // §17.1205 — a paused machine is still there; "no machine connected yet" would send the operator to re-connect it.
  if (d && d.paused) return { text: `paused — ${at} is still there, the engine is not using it`, warn: false };
  if (!d || !d.runner) return { text: "no machine connected yet", warn: false };
  const when = ago(reach.checked_at, now);
  const asked = when ? ` (asked ${when})` : "";
  switch (reach.state) {
    case "ok": return { text: `connected — ${at} answered${asked}`, warn: false };
    case "token_rejected":
      return { text: `${at} refused the engine's token${asked}: nothing can run there until the token matches. Paste the runner's token below.`, warn: true };
    case "unreachable": return { text: `${at} is not answering${asked}: ${reach.detail || ""}`.replace(/: $/, ""), warn: true };
    case "error": return { text: `${at} did not answer properly${asked}: ${reach.detail || ""}`.replace(/: $/, ""), warn: true };
    default: {
      // §17.2767 (review-1212 clients3-25) — any other state the server names (stale_helper, not_runner, …)
      // keeps its diagnosis after a reload: the probe's words from the shared map, then its own detail.
      const info = reachInfo(reach);
      if (info) {
        const lead = info.answered ? `${at} answered${asked}, but ${CLASS_TEXT[reach.state] || info.problem}` : `${at}${asked}: ${CLASS_TEXT[reach.state] || info.problem}`;
        return { text: `${lead}${reach.detail ? ` — ${reach.detail}` : ""}`, warn: true };
      }
      return { text: `${at} — checking whether it answers…`, warn: false };
    }
  }
}

export default function machines(container, params, opts = {}) {
  let disposed = false;
  const body = el("div", {});
  mount(container,
    (opts && opts.embedded)
      ? el("p", { class: "dim hub-lede", text: "The machine the engine may reach, what it is allowed to run there, and the values it holds for it." })
      : el("div", { class: "view-header" },
          el("h1", { text: "Machines" }),
          el("div", { class: "sub", text: "The machine the engine may reach, what it is allowed to run there, and the values it holds for it." })),
    body);

  let probed = false;            // §17.1272 — once per mount, never a loop
  let probeError = "";           // …and if it could not be read, say so
  async function load() {
    mount(body, loading("Reading what is connected…"));
    let d;
    try {
      d = await api.get("/setup/machines");
    } catch (e) {
      if (!disposed) mount(body, errorPanel(e, load));
      return;
    }
    if (disposed) return;
    // §17.1272 — the engine only reads this machine's permissions from a cache,
    // and that cache is empty after every restart. Rather than render a page
    // that does not know what it is looking at — and offer an install line
    // built from that ignorance — find out once, then render. The probe is the
    // same one the Test button runs, and it fills the cache for everyone.
    if (!probed && d.runner && d.write_channel && d.write_channel.checked === false) {
      probed = true;
      try {
        await api.post("/setup/machines/probe", {});
        d = await api.get("/setup/machines");
      } catch (e) {
        // The page is still worth showing — it will say it does not know, and
        // withhold the install lines rather than build them from ignorance.
        // Saying WHY beats a silent catch: the operator is on this page because
        // something is already wrong with the machine.
        probeError = (e && (e.detail || e.message)) || "the machine did not answer";
      }
      if (disposed) return;
    }
    mount(body, connectCard(d), controlCard(d), activityCard(d), channelCard(d), secretsCard(d));
  }

  // ── 1. the machine ─────────────────────────────────────────────────
  function connectCard(d) {
    const r = d.runner || {};
    const host = el("input", { class: "input", type: "text", placeholder: "192.168.50.156 or a hostname", "aria-label": "Address", value: r.host || "" });
    const port = el("input", { class: "input input-sm", type: "number", "aria-label": "Port", value: String(r.port || 8790) });
    // §17.2900 — the certificate pin. The helper prints it at `--install --tls`; set, the engine talks https and only
    // to that certificate; empty, plain http (the token travels unencrypted, and the line below says so).
    const fingerprint = el("input", { class: "input", type: "text", autocomplete: "off", "aria-label": "TLS fingerprint",
      placeholder: "optional: the SHA-256 the --tls install printed (AB:CD:…)", maxlength: "200", value: r.tls_fingerprint || "" });
    const tlsNote = el("p", { class: `sub cap-line${d.runner && r.unencrypted ? "" : " hidden"}`,
      text: "Unencrypted: the engine reaches this machine over plain http, so its token crosses the network in the clear. "
        + "Re-install the helper with --tls and paste the fingerprint it prints to switch to pinned https." });
    // §17.2313 — the line says what the machine ANSWERED (d.reach), not that a row is saved.
    const rs = reachLine(d);
    const status = el("p", { class: `sub cap-line${rs.warn ? " reach-warn" : ""}`, text: rs.text });
    const result = el("p", { class: "sub cap-line", text: "" });
    // §17.2313 — the token box. The API always took a token; the form never sent one, so an engine holding
    // the wrong token could only be repaired by re-installing the helper with the engine's copy.
    const rejected = d.reach && d.reach.state === "token_rejected";
    const token = el("input", { class: "input", type: "password", autocomplete: "off", "aria-label": "Runner token",
      placeholder: "the runner's token", maxlength: "256" });
    const tokenRow = el("div", { class: `row row-wrap cap-actions${rejected ? "" : " hidden"}` },
      el("label", { class: "sub", text: "Token" }), token);
    const tokenHelp = el("p", { class: `sub cap-line${rejected ? "" : " hidden"}`,
      text: "On that machine, sudo grep SCAFFOLD_RUNNER_TOKEN /etc/scaffold-runner.env prints it — paste the part after the =." });

    // §17.1205 — a PAUSED machine is connected, so the button must not offer to
    // "Connect" it: this is the re-point action either way, and inviting a
    // connect implies the address was never saved.
    const known = d.connected || d.paused;
    const save = el("button", { class: "btn btn-primary",
      text: rejected ? "Save token and test" : known ? "Re-point and test" : "Connect and test" });
    save.addEventListener("click", async () => {
      const h = host.value.trim();
      if (!h) { toast("Enter the machine's address first.", "err"); return; }
      save.disabled = true; const was = save.textContent; save.textContent = "Testing…";
      try {
        const body = { host: h, port: Number(port.value) || 8790, tls_fingerprint: fingerprint.value.trim() };
        const t = token.value.trim().replace(/^SCAFFOLD_RUNNER_TOKEN=/, "");
        if (t) body.token = t;
        const res = await api.post("/setup/machines/connect", body);
        say(result, res.probe);
        toast(res.probe && res.probe.ok ? "Connected." : "Saved — but it did not answer yet.", res.probe && res.probe.ok ? "ok" : "err");
        await load();
      } catch (e) {
        toast((e && e.message) || "Could not connect", "err");
        save.disabled = false; save.textContent = was;
      }
    });

    const test = el("button", { class: "btn btn-ghost", text: "Test again" });
    test.addEventListener("click", async () => {
      test.disabled = true; const was = test.textContent; test.textContent = "Asking…";
      try { say(result, await api.post("/setup/machines/probe", {})); } catch (e) { say(result, { detail: (e && e.message) || "probe failed" }); }
      test.disabled = false; test.textContent = was;
      await load();                        // §17.2313 — the status line reads the answer the probe just stored
    });
    const changeToken = el("button", { class: `btn btn-ghost${rejected || !known ? " hidden" : ""}`, text: "Change token" });
    changeToken.addEventListener("click", () => {
      tokenRow.classList.remove("hidden"); tokenHelp.classList.remove("hidden"); changeToken.classList.add("hidden");
      save.textContent = "Save token and test"; token.focus();
    });

    return el("div", { class: "card card-pad" },
      el("h3", { class: "cap-title", text: "The machine the engine can reach" }),
      el("p", { class: "cap-summary", text: "A small helper runs there and does what you approve. The engine never reaches anything you have not connected here." }),
      el("div", { class: "row row-wrap cap-actions" },
        el("label", { class: "sub", text: "Address" }), host,
        el("label", { class: "sub", text: "Port" }), port),
      el("div", { class: "row row-wrap cap-actions" },
        el("label", { class: "sub", text: "TLS fingerprint" }), fingerprint),
      tlsNote,
      tokenRow, tokenHelp,
      status, result,
      el("div", { class: "row row-wrap cap-actions" }, save, known ? test : null, changeToken));
  }

  // ── 1b. §17.1205 — stop, start, and ask it something ───────────────
  //
  // The page could connect a machine and test it, and nothing else: no way to
  // stop it, no way to ask it anything, no way to see what it had been doing.
  //
  // "Stop" is deliberately the ENGINE's use of it, not the service. The runner
  // refuses commands touching its own service by design (its denylist names
  // `local-runner-mcp`), and the engine has no other channel to the machine —
  // so the honest control here is the registry flag, and the real systemctl
  // lines are given to run where they can actually run.
  function controlCard(d) {
    if (!d.runner) return null;
    const r = d.runner;
    const out = el("pre", { class: "md-pre machines-out", text: "" });

    const pause = el("button", { class: d.paused ? "btn btn-primary" : "btn btn-ghost",
                                 text: d.paused ? "▶ Resume" : "⏸ Pause" });
    pause.addEventListener("click", async () => {
      if (!d.paused && !(await askConfirm(
        "The engine will stop sending it anything — state checks and approved blocks included. "
        + "The helper keeps running there and nothing is forgotten. You can resume from here.",
        { title: "Pause this machine?", confirmText: "Pause" }))) return;
      pause.disabled = true;
      try {
        await api.post(`/setup/machines/pause?paused=${d.paused ? "false" : "true"}`, {});
        toast(d.paused ? "Resumed." : "Paused — the engine will not use it.", "ok");
        await load();
      } catch (e) { toast((e && e.message) || "Could not change it", "err"); pause.disabled = false; }
    });

    const svc = `systemctl status local-runner-mcp\nsystemctl restart local-runner-mcp\nsystemctl stop local-runner-mcp`;
    const svcPre = el("pre", { class: "md-pre machines-install", text: svc });
    const copySvc = el("button", { class: "btn btn-sm btn-ghost", text: "⧉ copy" });
    copySvc.addEventListener("click", async () => {
      try { await navigator.clipboard.writeText(svc); toast("Copied — run it on the machine.", "ok"); }
      catch { toast("Select the lines and copy them.", "err"); }
    });

    const cmd = el("input", { class: "input", type: "text", "aria-label": "Read-only command to ask the machine",
                              placeholder: "pvesm status", value: "" });
    const run = el("button", { class: "btn", text: "Ask it" });
    async function ask() {
      const c = cmd.value.trim();
      if (!c) { toast("Type a command that only reads.", "err"); return; }
      run.disabled = true; const was = run.textContent; run.textContent = "Asking…";
      out.textContent = "";
      try {
        const res = await api.post("/setup/machines/run", { command: c });
        out.textContent = res.ran ? (res.output || "(it printed nothing)")
          : `did not run — ${res.why}\n\n${res.output || ""}`.trim();
        if (!res.ran) toast(res.why, "err");
      } catch (e) {
        // a 422 from the read-only gate is the useful case: say what it said
        const m = (e && e.message) || "it did not run";
        out.textContent = m;
        toast(m, "err");
      }
      run.disabled = false; run.textContent = was;
      await refreshActivity();
    }
    run.addEventListener("click", ask);
    cmd.addEventListener("keydown", (ev) => { if (ev.key === "Enter") ask(); });

    return el("div", { class: "card card-pad" },
      el("h3", { class: "cap-title", text: "Start, stop, and ask it something" }),
      el("p", { class: "cap-summary", text: d.paused
        ? "Paused: the engine sends this machine nothing. The helper is still running there — resume and it picks straight back up."
        : "Pausing stops the engine using this machine, without forgetting it or touching the helper running there." }),
      el("div", { class: "row row-wrap cap-actions" }, pause),
      el("p", { class: "sub cap-line", text: "To control the service itself, run these on the machine — the engine will not stop its own runner:" }),
      svcPre,
      el("div", { class: "row row-wrap cap-actions" }, copySvc),
      el("p", { class: "sub cap-line", text: "Ask it something now. Read-only only: anything that could change the machine is refused here before it is sent." }),
      el("div", { class: "row row-wrap cap-actions" }, cmd, run),
      out);
  }

  // ── 1c. §17.1205 — what it has been doing ──────────────────────────
  const actBody = el("div", {});

  async function refreshActivity() {
    let a;
    try { a = await api.get("/setup/machines/activity"); }
    catch { mount(actBody, el("p", { class: "sub cap-line", text: "could not read the activity" })); return; }
    if (disposed) return;
    const rows = a.entries || [];
    if (!rows.length) {
      mount(actBody, el("p", { class: "sub cap-line",
        text: "Nothing yet. Commands appear here as the engine runs them — state checks, look-ups, and blocks you approve." }));
      return;
    }
    mount(actBody,
      el("p", { class: "sub cap-line", text: `${a.count} since the engine started`
        + (a.refused ? `, ${a.refused} refused` : "") + (a.running ? ` · ${a.running} running now` : "") }),
      el("ul", { class: "machines-activity" }, ...rows.map((e) => el("li", { class: "sub" },
        el("span", { class: "dim", text: (e.at || "").slice(11, 19) + " " }),
        el("span", { text: (e.ran ? "✓ " : "⨯ ") + e.command }),
        el("span", { class: "dim", text: e.ran
          ? ` — ${e.kind === "write" ? "approved block" : "read"}${e.lines ? `, ${e.lines} line${e.lines === 1 ? "" : "s"}` : ""}`
          : ` — ${e.why}` })))));
  }

  function activityCard(d) {
    if (!d.runner) return null;
    refreshActivity();
    const again = el("button", { class: "btn btn-sm btn-ghost", text: "Refresh" });
    again.addEventListener("click", refreshActivity);
    return el("div", { class: "card card-pad" },
      el("h3", { class: "cap-title", text: "What it has been doing" }),
      el("p", { class: "cap-summary", text: "Every command the engine has sent this machine, newest first. Kept in memory, so it starts over when the engine restarts." }),
      actBody,
      el("div", { class: "row row-wrap cap-actions" }, again));
  }

  function say(node, probe) {
    if (!probe) { node.textContent = ""; return; }
    const cls = CLASS_TEXT[probe.class] || probe.class || "";
    node.textContent = (cls ? cls + " — " : "") + (probe.detail || "");
  }

  // ── 2. what it may run ─────────────────────────────────────────────
  function channelCard(d) {
    const w = d.write_channel || {};
    const needed = (d.needed_prefixes || []).filter((p) => p.prefix);
    const reads = (d.needed_read_prefixes || []).filter((p) => p.prefix);   // §17.1198
    const rows = needed.map((p) =>
      el("li", { class: "sub", text: `${p.prefix} — ${p.why}${p.steps && p.steps.length ? " (" + p.steps.slice(0, 6).join(", ") + ")" : ""}` }));
    const install = el("pre", { class: "md-pre machines-install", text: d.install || "" });
    const copy = el("button", { class: "btn btn-sm btn-ghost", text: "⧉ copy" });
    copy.addEventListener("click", async () => {
      try { await navigator.clipboard.writeText(d.install || ""); toast("Copied — paste it on the machine.", "ok"); }
      catch { toast("Select the line and copy it.", "err"); }
    });
    // §17.1199 — the trust-level alternative to enumerating commands
    w.trusted = d.trust_mode === "approve";
    // §17.1272 — the install lines are built from what the machine currently
    // allows, so they are only offered once that is known. See `install_ready`.
    const ready = d.install_ready !== false;
    const trustedInstall = el("pre", { class: "md-pre machines-install", text: d.install_trusted || "" });
    const copyTrusted = el("button", { class: "btn btn-sm", text: "⧉ copy the trusted line" });
    copyTrusted.addEventListener("click", async () => {
      try { await navigator.clipboard.writeText(d.install_trusted || ""); toast("Copied — paste it on the machine.", "ok"); }
      catch { toast("Select the line and copy it.", "err"); }
    });
    return el("div", { class: "card card-pad" },
      el("h3", { class: "cap-title", text: "What the engine may run there" }),
      w.open
        ? el("p", { class: "cap-summary", text: `Open. It may run ${(w.allow || []).length} command prefix(es)${w.sudo ? " as root" : ""}, each block only after you approve it: ${(w.allow || []).join(", ")}` })
        : el("p", { class: "cap-summary", text: w.checked
            ? "Closed — the helper there was installed without a write list, so the engine can only read."
            : "Not checked yet. Press Test again above, or run the line below." }),
      w.privilege_note ? el("p", { class: "sub cap-line warn-line", text: w.privilege_note }) : null,
      needed.length
        ? el("div", {},
            el("p", { class: "sub cap-line", text: "Your open plan's remaining steps need these, read off the plan itself:" }),
            el("ul", {}, ...rows))
        : el("p", { class: "sub cap-line", text: "No step still to do needs a command run for you." }),
      reads.length
        ? el("div", {},
            el("p", { class: "sub cap-line", text: "And these it must be allowed to READ as root — on a Proxmox host even a check goes through /etc/pve, so an unprivileged runner cannot look at all:" }),
            el("ul", {}, ...reads.map((p) => el("li", { class: "sub", text: `${p.prefix} — ${p.why}` }))))
        : null,
      ready
        ? el("p", { class: "sub cap-line", text: "Run this once on the machine — it installs or replaces the helper with exactly these allowed:" })
        : el("p", { class: "sub cap-line warn-line", text:
            "The engine has not read this machine's current permissions yet"
            + (probeError ? ` (${probeError})` : "")
            + ", and the install line is built by ADDING to them — offering it now could take away something "
            + "that is already allowed there. Press Test above, then reload." }),
      ready ? install : null,
      ready ? el("div", { class: "row row-wrap cap-actions" }, copy) : null,
      // §17.1199 — the list above can only be completed by FAILING: each step
      // turns up a command nobody predicted, and each one costs a console
      // round-trip. The operator already approves every block; this offers the
      // trust level that matches the decision they are actually making.
      el("hr", { class: "cap-rule" }),
      !ready ? null : el("p", { class: "cap-summary", text: w.trusted
        ? "This machine is set to run anything you approve. Each block still stops for your approval, each command is still signed, and the never-allowed list (host power, disk destroyers) still refuses."
        : "Or: stop listing commands. The list above grows every time a step needs something nobody predicted, and each addition costs you a paste on the machine. You already read and approve every block — this makes that the whole decision." }),
      w.trusted ? null : el("p", { class: "sub cap-line warn-line", text:
        "What changes: the runner may run any command the engine puts in front of you, as root, once you press the approve button for that block. What does not: nothing runs unapproved, every command is signed and single-use, and the never-allowed list still refuses host power and disk destroyers." }),
      (w.trusted || !ready) ? null : trustedInstall,
      (w.trusted || !ready) ? null : el("div", { class: "row row-wrap cap-actions" }, copyTrusted));
  }

  // ── 3. the values it holds ─────────────────────────────────────────
  function secretsCard(d) {
    const list = el("div", {});
    const held = d.secrets || [];
    if (d.secrets_error) {
      list.append(el("p", { class: "sub cap-line", text: d.secrets_error }));
    } else if (!held.length) {
      list.append(el("p", { class: "sub cap-line", text: "Nothing stored. A step that needs a password will ask you for it once, here or at the run." }));
    } else {
      for (const s of held) {
        const del = el("button", { class: "btn btn-sm btn-ghost", text: "Forget" });
        del.addEventListener("click", async () => {
          if (!(await askConfirm(`Forget ${s.name}? A step that needs it will ask again.`, { title: "Forget this value", danger: true }))) return;
          try { await api.del(`/setup/secrets/${encodeURIComponent(s.name)}`); toast(`${s.name} forgotten.`, "ok"); await load(); }
          catch (e) { toast((e && e.message) || "Could not forget it", "err"); }
        });
        // §17.1463 — the operator's own login can be shown to them; a service's key never comes back out
        const shown = el("code", { class: "secret-shown hidden" });
        const reveal = s.for_operator ? el("button", { class: "btn btn-sm", text: "Reveal" }) : null;
        if (reveal) reveal.addEventListener("click", async () => {
          if (!shown.classList.contains("hidden")) { shown.textContent = ""; shown.classList.add("hidden"); reveal.textContent = "Reveal"; return; }
          try {
            const r = await api.post(`/setup/secrets/${encodeURIComponent(s.name)}/reveal`, {});
            shown.textContent = r.value || ""; shown.classList.remove("hidden"); reveal.textContent = "Hide";
          } catch (e) { toast((e && (e.detail || e.message)) || "Could not reveal it", "err"); }
        });
        list.append(el("div", { class: "row row-wrap cap-actions" },
          el("code", { text: s.name }),
          s.for_operator ? el("span", { class: "chip", text: "your login" }) : null,
          el("span", { class: "sub", text: s.hint || "" }),
          shown,
          el("span", { class: "spacer" }), reveal, del));
      }
    }
    const name = el("input", { class: "input input-sm", type: "text", placeholder: "DB_PASSWORD", "aria-label": "Secret name" });
    const value = el("input", { class: "input", type: "password", placeholder: "the value — stored encrypted, never shown again", "aria-label": "Secret value" });
    const mine = el("input", { type: "checkbox", "aria-label": "This is a login I use" });
    const mineLabel = el("label", { class: "sub", title: "A login YOU type somewhere (a panel, a web UI). You can reveal it here later; anything else is never shown again." },
      mine, el("span", { text: " this is a login I use" }));
    const add = el("button", { class: "btn btn-primary", text: "Store it" });
    add.addEventListener("click", async () => {
      const n = name.value.trim().toUpperCase();
      if (!n || !value.value) { toast("A name and a value.", "err"); return; }
      add.disabled = true;
      try {
        await api.put(`/setup/secrets/${encodeURIComponent(n)}`, { value: value.value, runner: (d.runner || {}).name || null,
          for_operator: mine.checked });
        value.value = ""; name.value = ""; mine.checked = false;
        toast(`${n} stored.`, "ok");
        await load();
      } catch (e) {
        toast((e && e.message) || "Could not store it", "err");
        add.disabled = false;
      }
    });
    return el("div", { class: "card card-pad" },
      el("h3", { class: "cap-title", text: "Values the engine holds for it" }),
      el("p", { class: "cap-summary", text: "A password or token a step needs. Typed once and kept encrypted; the engine writes only its NAME into a command and hands the value to the machine out of band, so it never appears in the command, the transcript, the helper's log or that machine's process list." }),
      list,
      el("div", { class: "row row-wrap cap-actions" }, name, value, mineLabel, add));
  }

  load();
  return () => { disposed = true; };
}
