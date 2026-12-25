"use strict";
// Settings page forms. Each section reads and saves one part of config.yaml through /api/settings/*.
// Secrets are never sent to the browser: a blank secret field keeps the saved value.
window.FleetdeckSettings = (() => {
  const h = (tag, attrs = {}, ...kids) => {
    const el = document.createElement(tag);
    for (const [k, v] of Object.entries(attrs)) {
      if (k === "class") el.className = v;
      else if (k.startsWith("on")) el[k] = v;
      else if (v !== false && v != null) el.setAttribute(k, v === true ? "" : v);
    }
    el.append(...kids.flat().filter((x) => x != null));
    return el;
  };
  const field = (label, input, help) =>
    h("label", { class: "dlg-field" }, label, input, help ? h("span", { class: "muted small" }, help) : null);
  const check = (label, input, help) => h("label", { class: "check-row" }, input,
    h("span", {}, label, help ? h("span", { class: "muted small check-help" }, help) : null));

  // Each form (a section, or one machine's card) carries data-dirty while it holds edits that are not saved.
  const markDirty = (form, dirty = true) => {
    form.toggleAttribute("data-dirty", dirty);
    const status = form.querySelector(":scope .save-status");
    if (dirty && status && !status.dataset.busy) { status.textContent = "Unsaved changes"; status.className = "save-status muted"; }
    document.dispatchEvent(new Event("fleetdeck:dirty"));
  };
  const formOf = (el) => el.closest("[data-settings-form]");
  for (const type of ["input", "change"]) {
    document.addEventListener(type, (event) => {
      // Typing the password that confirms a save is not an edit by itself.
      const form = event.target.matches?.('[autocomplete="current-password"]') ? null : formOf(event.target);
      if (form) markDirty(form);
    });
  }

  // The page can react to a save: refresh the configuration editor and offer Apply when a restart is needed.
  let onSaved = () => {};
  const saved = (r) => { savedRevision(r.revision); onSaved(r); };
  const savedText = (r, live = "Saved. Applies now.") => r.restart_needed?.length
    ? `Saved. Restart to use the new settings: ${r.restart_needed.join(", ")}.` : live;

  // The Save button of a form with its result next to it. save() returns after the form shows the saved values.
  function saveRow(label, writable, save, note = "") {
    const status = h("span", { class: note ? "save-status ok" : "save-status muted", role: "status" }, note);
    const button = h("button", { class: "primary", type: "button", disabled: !writable, title: writable ? null : "config.yaml is read-only here" }, label);
    const say = (text, kind = "muted") => { status.textContent = text; status.className = `save-status ${kind}`; };
    const run = async (...args) => {
      const form = formOf(button);
      const invalid = [...form.querySelectorAll("input, select, textarea")].find((el) => !el.checkValidity());
      if (invalid) {
        say("Not saved: check the marked field.", "bad");
        invalid.reportValidity();
        return;
      }
      button.disabled = true;
      status.dataset.busy = "1";
      say("Saving…");
      try {
        await save(say, ...args);
      } catch (e) {
        say(e.message, "bad");
      } finally {
        delete status.dataset.busy;
        button.disabled = !writable;
      }
    };
    button.onclick = () => run();
    return { row: h("div", { class: "row save-row" }, button, status), run, say };
  }

  const blank = () => ({
    name: "", previous_name: null, type: "ssh", address: "", ssh_host: "", ssh_port: 22, ssh_user: "root",
    sudo: false, password_set: false, url: "", token_set: false, verify_ssl: true, portainer_endpoint: null,
  });

  // Every form on this page reads the same config.yaml. A save anywhere changes its revision, so the
  // other forms must not keep the revision they loaded with: they would all fail with "configuration
  // changed" until a reload. GETs seed it once; every successful save replaces it with the one returned.
  let settingsRevision = "";
  const useRevision = (fallback) => settingsRevision || fallback || "";
  const seedRevision = (value) => { if (!settingsRevision && value) settingsRevision = value; };
  const savedRevision = (value) => { if (value) settingsRevision = value; };

  function sourceCard(src, api, onRemove) {
    const state = { ...src, previous_name: src.name || null };
    const fields = h("div", { class: "form-grid" });
    const status = h("p", { class: "muted small", role: "status" });
    const trust = h("div", { class: "row", hidden: true });
    const inputs = {};
    const text = (key, label, opts = {}) => {
      const input = h("input", { type: opts.number ? "number" : opts.type || "text", value: opts.secret ? "" : (state[key] ?? ""), autocomplete: "off", spellcheck: "false",
        required: opts.required, min: opts.min, max: opts.max,
        placeholder: opts.secret && state[opts.flag] ? "configured, leave blank to keep" : (opts.placeholder || "") });
      input.oninput = () => { state[key] = opts.number ? (input.value ? Number(input.value) : null) : input.value; };
      if (opts.secret) { state[key] = ""; }
      inputs[key] = input;
      return field(label, input, opts.help);
    };
    const type = h("select", {}, h("option", { value: "ssh" }, "Over SSH (Unraid, TrueNAS, any Docker host)"),
      h("option", { value: "docker-api" }, "Docker API or Portainer (URL and token)"));
    type.value = state.type;
    type.onchange = () => { state.type = type.value; draw(); };
    const draw = () => {
      fields.replaceChildren(
        text("name", "Name", { placeholder: "NAS", required: true }),
        field("Connection", type),
        ...(state.type === "ssh" ? [
          text("ssh_host", "Address", { placeholder: "192.168.1.30", required: true, help: "The dashboard's SSH key must be allowed to log in there (public key on the Machines page), or use a password below." }),
          text("ssh_port", "SSH port", { number: true, required: true, min: 1, max: 65535 }),
          text("ssh_user", "User", { help: "Needs permission to run docker." }),
          check("Use sudo", Object.assign(h("input", { type: "checkbox" }), { checked: state.sudo, onchange: (e) => { state.sudo = e.target.checked; } })),
          text("password", "Password (optional)", { type: "password", secret: true, flag: "password_set" }),
        ] : [
          text("url", "API address", { placeholder: "https://nas.lan:9443", required: true, help: "Portainer, or a Docker socket proxy." }),
          text("token", "API token", { type: "password", secret: true, flag: "token_set", help: "Stored encrypted. Changing the address needs the token again." }),
          text("portainer_endpoint", "Portainer environment ID (Portainer only)", { number: true, min: 1 }),
          check("Verify the TLS certificate", Object.assign(h("input", { type: "checkbox" }), { checked: state.verify_ssl, onchange: (e) => { state.verify_ssl = e.target.checked; } })),
        ]),
        text("address", "Address for links (optional)", { help: "What your browser uses to reach it. Defaults to the address above." }),
      );
    };
    const test = async (fingerprint) => {
      status.textContent = "Testing…";
      trust.hidden = true;
      try {
        const r = await api("/api/settings/services/test", { method: "POST", body: JSON.stringify({ source: state, trust_fingerprint: fingerprint || null }) });
        if (r.needs_confirm) {
          status.textContent = r.error;
          trust.replaceChildren(h("button", { onclick: () => test(r.fingerprint) }, r.host_key_changed ? "The key changed: trust the new key and test" : "Trust this key and test"));
          trust.hidden = false;
        } else {
          status.textContent = r.ok ? `Works: ${r.containers} container${r.containers === 1 ? "" : "s"} found.` : `Failed: ${r.error}`;
        }
      } catch (e) { status.textContent = `Failed: ${e.message}`; }
    };
    draw();
    const card = h("div", { class: "source-card" }, fields, status, trust,
      h("div", { class: "row" }, h("button", { type: "button", onclick: () => test() }, "Test"),
        h("button", { type: "button", class: "ghost danger-text", onclick: () => onRemove(card) }, "Remove")));
    card.value = () => state;
    return card;
  }

  async function mountServices(root, api, note) {
    const data = await api("/api/settings/services");
    seedRevision(data.revision);
    const sourcesBox = h("div", { class: "source-list" });
    const enabled = h("input", { type: "checkbox" });
    const stopped = h("input", { type: "checkbox" });
    enabled.checked = data.enabled;
    stopped.checked = data.show_stopped;
    const icons = h("input", { type: "checkbox" });
    icons.checked = data.icons !== false;
    const avail = data.availability || { enabled: false, interval: 300, timeout: 5, keep_days: 30 };
    const availEnabled = h("input", { type: "checkbox" });
    availEnabled.checked = !!avail.enabled;
    const duration = (seconds) => {
      if (seconds % 86400 === 0) return `${seconds / 86400}d`;
      if (seconds % 3600 === 0) return `${seconds / 3600}h`;
      if (seconds % 60 === 0) return `${seconds / 60}m`;
      return `${seconds}s`;
    };
    const availInterval = h("input", { type: "text", value: duration(avail.interval), placeholder: "5m", required: true, autocomplete: "off", spellcheck: "false" });
    const availTimeout = h("input", { type: "number", value: avail.timeout, min: 1, max: 30, step: "any", required: true });
    const availKeep = h("input", { type: "number", value: avail.keep_days, min: 7, max: 365, step: 1, required: true });
    const addresses = h("textarea", { rows: 3, spellcheck: "false", placeholder: "machine name = address your browser uses" });
    addresses.value = Object.entries(data.addresses).map(([k, v]) => `${k} = ${v}`).join("\n");
    const cards = [];
    const add = (src, focus = true) => {
      const card = sourceCard(src, api, (c) => { cards.splice(cards.indexOf(c), 1); c.remove(); markDirty(root); });
      cards.push(card);
      sourcesBox.append(card);
      if (focus) {
        const first = card.querySelector("input");
        if (first) first.focus();
        card.scrollIntoView({ block: "nearest" });
      }
      return card;
    };
    data.sources.forEach((source) => add(source, false));
    const { row } = saveRow("Save services", data.writable, async () => {
      const map = {};
      for (const line of addresses.value.split("\n")) {
        const i = line.indexOf("=");
        if (i > 0) map[line.slice(0, i).trim()] = line.slice(i + 1).trim();
      }
      const r = await api("/api/settings/services", { method: "PUT", body: JSON.stringify({
          revision: useRevision(data.revision), enabled: enabled.checked, show_stopped: stopped.checked, icons: icons.checked,
          availability: {
            enabled: availEnabled.checked, interval: availInterval.value.trim(),
            timeout: Number(availTimeout.value), keep_days: Number(availKeep.value),
          },
          addresses: map, sources: cards.map((c) => c.value()) }) });
      saved(r);
      await mountServices(root, api, "Saved. Applies now.");
    }, note);
    root.setAttribute("data-settings-form", "");
    markDirty(root, false);
    root.replaceChildren(
      h("h2", { id: "services" }, "Services"),
      h("p", { class: "muted" }, "The Services tab lists containers and links. Add a NAS or other Docker host here to list its containers only. It is never updated, checked or backed up from here."),
      check("Show the Services tab", enabled),
      check("Show stopped containers (dimmed)", stopped),
      check("Download app icons (once, from the dashboard-icons set; off shows letters)", icons),
      h("h3", {}, "Availability history"),
      check("Record service availability history", availEnabled),
      h("p", { class: "muted small" }, "Checks each visible service card's main link with a short HTTP request. 2xx, 3xx and login walls (401/403) count as up. Display-only: no alerts, restarts or updates."),
      h("div", { class: "form-grid" },
        field("Probe every", availInterval, "Duration such as 5m or 1h (60 s to 1 day)."),
        field("Probe timeout (seconds)", availTimeout, "1 to 30."),
        field("Keep history for (days)", availKeep, "7 to 365. The last 7 days are shown.")),
      h("h3", {}, "Other machines (services only)"),
      sourcesBox,
      h("div", { class: "row" }, h("button", { type: "button", onclick: () => { add(blank()); markDirty(root); } }, "Add a machine")),
      field("Link addresses", addresses, "One per line: machine name = the address your browser uses for its port links."),
      row,
    );
  }

  async function mountSecrets(root, api, note) {
    const r = await api("/api/settings/secrets");
    seedRevision(r.revision);
    root.hidden = !r.plaintext.length && !note;
    if (root.hidden) return;
    const status = h("span", { class: "muted", "aria-live": "polite" });
    status.textContent = note || "";
    const button = h("button", { type: "button", class: "primary", disabled: !r.available || !r.writable }, "Move to encrypted store");
    button.onclick = async () => {
      status.textContent = "Moving…";
      button.disabled = true;
      try {
        const m = await api("/api/settings/secrets/migrate", { method: "POST", body: "{}" });
        saved(m);
        await mountSecrets(root, api, `Moved ${m.moved.length} secret${m.moved.length === 1 ? "" : "s"} into the encrypted store in state.db. config.yaml now holds references only.`);
      } catch (e) { status.textContent = e.message; button.disabled = false; }
    };
    root.replaceChildren(
      h("h2", {}, r.plaintext.length ? "Secrets in plain text" : "Encrypted secrets"),
      ...(r.plaintext.length ? [h("p", { class: "muted" }, `${r.plaintext.length} ${r.plaintext.length === 1 ? "secret is" : "secrets are"} stored as plain text in config.yaml: ${r.plaintext.join(", ")}. Moving encrypts what is listed in the state database and leaves references in config.yaml. Checked first: the dashboard must read back exactly the same values, or nothing changes.`)] : []),
      ...(r.available ? [] : [h("p", { class: "muted" }, "Needs FLEETDECK_STATE (the image sets it).")]),
      ...(r.writable ? [] : [h("p", { class: "muted" }, "config.yaml is read-only here, so secrets cannot be moved.")]),
      h("div", { class: "row" }, ...(r.plaintext.length ? [button] : []), status),
    );
  }

  // Plain sections (no secrets): one form per section, saved with its revision.
  const SECTIONS = {
    schedule: {
      title: "Schedule",
      intro: "When the dashboard checks your machines on its own.",
      fields: [
        { key: "check_every", type: "text", label: "Check every", placeholder: "6h", help: "For example 30m, 6h or 1d (at least 5 minutes). Blank: only when you click Check." },
        { key: "check_docker", type: "bool", label: "Include Docker containers in scheduled checks" },
        { key: "auto_security_updates", type: "bool", label: "Install security updates automatically after each check", help: "apt only, hosts first, never reboots." },
        { key: "auto_security_window", type: "text", label: "Only install them between", placeholder: "03:00-05:00", help: "The dashboard's local time, e.g. 03:00-05:00. A window may pass midnight. Blank: as soon as the check finishes." },
      ],
    },
    security: {
      title: "Security",
      intro: "Vulnerability scans of Docker images with Trivy. They run in the dashboard, never on your machines.",
      fields: [
        { key: "scan_images", type: "bool", label: "Scan Docker images" },
        { key: "min_severity", type: "select", label: "Show findings at or above", options: ["UNKNOWN", "LOW", "MEDIUM", "HIGH", "CRITICAL"] },
        { key: "ignore_unfixed", type: "bool", label: "Ignore vulnerabilities that have no fix yet" },
      ],
    },
    updates: {
      title: "Updates",
      intro: "How upgrades run.",
      fields: [
        { key: "max_parallel", type: "number", label: "Machines updated at the same time", min: 1, max: 64 },
        { key: "snapshot_before_upgrade", type: "bool", label: "Snapshot Proxmox and Incus guests before upgrading", help: "The default of the checkbox in the Update dialog." },
        { key: "snapshot_keep", type: "number", label: "Snapshots to keep per guest", min: 1, max: 100 },
        { key: "community_scripts_update", type: "bool", label: "Update community-scripts containers with their own update", help: "Runs the latest upstream script as root." },
      ],
    },
  };

  async function mountSection(root, api, name, note = "") {
    const sec = SECTIONS[name];
    const data = await api(`/api/settings/${name}`);
    seedRevision(data.revision);
    const state = {};
    const rows = sec.fields.map((f) => {
      state[f.key] = data[f.key];
      if (f.type === "bool") {
        const input = h("input", { type: "checkbox" });
        input.checked = !!data[f.key];
        input.onchange = () => { state[f.key] = input.checked; };
        return check(f.label, input, f.help);
      }
      let input;
      if (f.type === "select") {
        input = h("select", {}, f.options.map((o) => h("option", { value: o }, o)));
        input.value = data[f.key];
      } else {
        input = h("input", { type: f.type === "number" ? "number" : "text", value: data[f.key] ?? "", min: f.min, max: f.max, required: f.type === "number", placeholder: f.placeholder || "", autocomplete: "off", spellcheck: "false" });
      }
      input.oninput = input.onchange = () => { state[f.key] = f.type === "number" ? Number(input.value) : input.value; };
      return field(f.label, input, f.help);
    });
    const { row } = saveRow(`Save ${sec.title.toLowerCase()}`, data.writable, async () => {
      const r = await api(`/api/settings/${name}`, { method: "PUT", body: JSON.stringify({ revision: useRevision(data.revision), ...state }) });
      saved(r);
      await mountSection(root, api, name, savedText(r));
    }, note);
    root.setAttribute("data-settings-form", "");
    markDirty(root, false);
    root.replaceChildren(h("h2", {}, sec.title), h("p", { class: "muted" }, sec.intro), ...rows, row);
  }

  const NOTIFY_TYPES = {
    ntfy: "ntfy", gotify: "Gotify", discord: "Discord", telegram: "Telegram", webhook: "Generic JSON webhook",
  };

  function targetCard(t, index, api, onRemove) {
    const state = { ...t, previous_index: index, token: "", url: t.url_set && t.type !== "ntfy" && t.type !== "gotify" ? "" : t.url };
    const fields = h("div", { class: "form-grid" });
    const status = h("p", { class: "muted small", role: "status" });
    const text = (key, label, opts = {}) => {
      const secretUrl = key === "url" && opts.secret;
      const input = h("input", { type: opts.secret ? "password" : "text", value: opts.secret ? "" : (state[key] ?? ""), autocomplete: "off", spellcheck: "false",
        placeholder: opts.secret && state[opts.flag] ? "configured, leave blank to keep" : (opts.placeholder || "") });
      input.oninput = () => { state[key] = input.value; };
      return field(label, input, opts.help || (secretUrl ? "Stored encrypted." : undefined));
    };
    const type = h("select", {}, Object.entries(NOTIFY_TYPES).map(([k, v]) => h("option", { value: k }, v)));
    type.value = state.type;
    type.onchange = () => { state.type = type.value; draw(); };
    const draw = () => {
      const secretUrl = state.type === "discord" || state.type === "webhook";
      fields.replaceChildren(
        field("Service", type),
        text("name", "Name (optional)", { placeholder: "Phone" }),
        ...(state.type === "telegram" ? [
          text("token", "Bot token", { secret: true, flag: "token_set", help: "Stored encrypted." }),
          text("chat_id", "Chat ID"),
        ] : secretUrl ? [
          text("url", state.type === "discord" ? "Webhook address" : "Address that accepts a JSON POST", { secret: true, flag: "url_set" }),
        ] : [
          text("url", state.type === "ntfy" ? "Topic address" : "Server address", { placeholder: state.type === "ntfy" ? "https://ntfy.sh/my-topic" : "https://gotify.lan" }),
          text("token", state.type === "ntfy" ? "Access token (optional)" : "Application token", { secret: true, flag: "token_set", help: "Stored encrypted. Changing the address needs the token again." }),
        ]),
      );
    };
    draw();
    const test = async () => {
      status.textContent = "Sending a test message…";
      try {
        const r = await api("/api/settings/notify/test", { method: "POST", body: JSON.stringify(state) });
        status.textContent = r.ok ? "Sent. Check your device." : `Failed: ${r.error}`;
      } catch (e) { status.textContent = `Failed: ${e.message}`; }
    };
    const card = h("div", { class: "source-card" }, fields, status,
      h("div", { class: "row" }, h("button", { type: "button", onclick: test }, "Send test"),
        h("button", { type: "button", class: "ghost danger-text", onclick: () => onRemove(card) }, "Remove")));
    card.value = () => state;
    return card;
  }

  async function mountNotify(root, api, note) {
    const data = await api("/api/settings/notify");
    seedRevision(data.revision);
    const box = h("div", { class: "source-list" });
    const cards = [];
    const add = (t, i) => {
      const card = targetCard(t, i, api, (c) => { cards.splice(cards.indexOf(c), 1); c.remove(); markDirty(root); });
      cards.push(card);
      box.append(card);
    };
    data.targets.forEach((t, i) => add(t, i));
    const { row } = saveRow("Save notifications", data.writable, async () => {
      const r = await api("/api/settings/notify", { method: "PUT", body: JSON.stringify({ revision: useRevision(data.revision), targets: cards.map((c) => c.value()) }) });
      saved(r);
      await mountNotify(root, api, "Saved. Applies now.");
    }, note);
    root.setAttribute("data-settings-form", "");
    markDirty(root, false);
    root.replaceChildren(
      h("h2", {}, "Notifications"),
      h("p", { class: "muted" }, "Where to send a message when a check finds updates, a critical vulnerability appears, or a guarded command runs. Messages only go out when Schedule has a check interval."),
      box,
      h("div", { class: "row" }, h("button", { type: "button", onclick: () => { add({ type: "ntfy", name: "", url: "", url_set: false, token_set: false, chat_id: "" }, null); markDirty(root); box.lastElementChild.querySelector("select").focus(); } }, "Add a target")),
      row,
    );
  }

  // Console and network: they decide who can reach the dashboard and run commands, so saving asks for the password
  // again, and anything that could lock you out is shown first and saved only after you confirm.
  const GUARDED = {
    console: {
      title: "Run command and terminal",
      intro: "Run commands and open a terminal on a machine from the dashboard (docs/CONSOLE.md). Off by default. Every use is logged and needs the password again.",
      fields: [
        { key: "enabled", type: "bool", label: "Switch the console on", help: "Needs the dashboard login." },
        { key: "terminal", type: "bool", label: "Allow the interactive terminal", help: "Off keeps only Run command." },
        { key: "allow_from", type: "list", label: "Networks allowed to use it", rows: 5, help: "One per line, such as 192.168.0.0/16. Loopback, private networks and Tailscale-style 100.64.0.0/10 by default." },
        { key: "allow_plain_http", type: "bool", label: "Allow over plain http:// from those networks", help: "Passwords and commands travel unencrypted. Prefer https (see the README for Caddy)." },
        { key: "unlock_minutes", type: "number", label: "Stay unlocked for (minutes)", min: 1, max: 60 },
        { key: "keep_days", type: "number", label: "Keep the audit log for (days)", min: 1, max: 3650 },
        { key: "notify", type: "bool", label: "Send a notification when a terminal opens or a guarded command runs" },
        { key: "exclude", type: "list", label: "Machines that never get it", rows: 3, help: "One machine name or id per line." },
      ],
    },
    network: {
      title: "Network",
      intro: "How the dashboard is reached. Mistakes here can lock you out: you are asked to confirm anything risky, and changes apply after a restart.",
      fields: [
        { key: "public_url", type: "text", label: "Dashboard address", placeholder: "http://192.168.1.50:8080", help: "Linked from notifications." },
        { key: "allowed_hosts", type: "list", label: "Allowed host names", rows: 3, help: "One per line, such as 192.168.1.50 or fleetdeck.lan (no port). Any other Host header is refused. Blank allows any." },
        { key: "trusted_proxies", type: "list", label: "Trusted reverse proxies", rows: 3, help: "One address or range per line, such as 172.18.0.0/16. Needed behind Caddy or nginx so each visitor keeps their own address. Blank trusts only 127.0.0.1." },
        { key: "known_hosts", type: "text", label: "SSH known_hosts file", help: "Used by SSH connections that don't name their own. Blank: the dashboard's own file." },
      ],
    },
  };

  async function mountGuarded(root, api, name, note) {
    const spec = GUARDED[name];
    const data = await api(`/api/settings/${name}`);
    seedRevision(data.revision);
    const state = {};
    const rows = spec.fields.map((f) => {
      const val = data[f.key];
      state[f.key] = val;
      if (f.type === "bool") {
        const input = h("input", { type: "checkbox" });
        input.checked = !!val;
        input.onchange = () => { state[f.key] = input.checked; };
        return check(f.label, input, f.help);
      }
      let input;
      if (f.type === "list") {
        input = h("textarea", { rows: f.rows || 3, spellcheck: "false" });
        input.value = (val || []).join("\n");
        input.oninput = () => { state[f.key] = input.value.split("\n"); };
      } else {
        input = h("input", { type: f.type === "number" ? "number" : "text", value: val ?? "", min: f.min, max: f.max, required: f.type === "number", placeholder: f.placeholder || (f.key === "known_hosts" ? data.default_known_hosts : ""), autocomplete: "off", spellcheck: "false" });
        input.oninput = () => { state[f.key] = f.type === "number" ? Number(input.value) : input.value; };
      }
      return field(f.label, input, f.help);
    });
    const password = h("input", { type: "password", autocomplete: "current-password", required: !!data.has_auth });
    const warnBox = h("div", { class: "warn-box", role: "alert", hidden: true });
    const { row, run } = saveRow(`Save ${spec.title.toLowerCase()}`, data.writable, async (say, confirm = false) => {
      warnBox.hidden = true;
      const r = await api(`/api/settings/${name}`, { method: "PUT", body: JSON.stringify({ revision: useRevision(data.revision), password: password.value, confirm, ...state }) });
      if (!r.saved) {
        warnBox.replaceChildren(h("strong", {}, "This could lock you out or weaken security:"), h("ul", {}, r.warnings.map((w) => h("li", {}, w))),
            h("button", { type: "button", class: "danger", onclick: () => run(true) }, "Save anyway"));
        warnBox.hidden = false;
        say("Not saved yet.");
        return;
      }
      saved(r);
      await mountGuarded(root, api, name, savedText(r, "Saved."));
    }, note);
    root.setAttribute("data-settings-form", "");
    markDirty(root, false);
    const banners = [];
    if (data.plain_http) {
      if (data.forwarded_proto === "https") {
        const proxy = data.proxy_address ? ` at ${data.proxy_address}` : "";
        banners.push(h("p", { class: "warn-box" },
          `Your browser is on HTTPS, but the dashboard received this request over plain HTTP from the reverse proxy${proxy}. `,
          "It does not trust that proxy yet, so it cannot tell HTTPS from HTTP and the console treats this as insecure. ",
          "Add the proxy's address or network (for example 172.18.0.0/16) to ", h("a", { href: "#settings-network" }, "Settings → Network"),
          " under Trusted reverse proxies, then restart Fleetdeck."));
      } else {
        banners.push(h("p", { class: "warn-box" }, "This page is on plain http://. Anything typed here, including passwords and commands, can be read on the network. Use https where you can."));
      }
    }
    if (name === "console" && !data.has_auth) banners.push(h("p", { class: "warn-box" }, "There is no dashboard login yet, so the console stays off."));
    if (data.restart_pending && (!Array.isArray(data.restart_pending) || data.restart_pending.length)) {
      banners.push(h("p", { class: "muted" }, `Saved changes wait for a restart${Array.isArray(data.restart_pending) ? `: ${data.restart_pending.join(", ")}` : ""}.`));
    }
    root.replaceChildren(h("h2", {}, spec.title), h("p", { class: "muted" }, spec.intro), ...banners, ...rows,
      field("Your password (asked again for this section)", password), warnBox, row);
  }

  // Per-machine options: one card per configured machine, saved one at a time. Tunnel keys are never shown.
  const lines = (v) => (v || []).join("\n");
  const split = (v) => v.split("\n").map((x) => x.trim()).filter(Boolean);

  function machineCard(m, data, api, note = "") {
    const st = { ...m, tunnel: m.tunnel ? { ...m.tunnel, private_key: "" } : null, backup: m.backup ? { include: [], ...m.backup } : null };
    const body = h("div", { class: "form-grid" });
    const box = (key, label, help, rows = 3, fmt = (v) => v) => {
      const input = h("textarea", { rows, spellcheck: "false" });
      input.value = lines(st[key]);
      input.oninput = () => { st[key] = split(input.value); };
      return field(label, input, help);
    };
    const txt = (obj, key, label, help, type = "text", limits = {}) => {
      const input = h("input", { type, value: obj[key] ?? "", required: type === "number", ...limits, autocomplete: "off", spellcheck: "false" });
      input.oninput = () => { obj[key] = type === "number" ? Number(input.value) : input.value; };
      return field(label, input, help);
    };
    const cmds = h("textarea", { rows: 3, spellcheck: "false", placeholder: "105 = omv-upgrade" });
    cmds.value = Object.entries(st.update_commands || {}).map(([k, v]) => `${k} = ${v}`).join("\n");
    cmds.oninput = () => {
      st.update_commands = {};
      for (const line of cmds.value.split("\n")) {
        const i = line.indexOf("=");
        if (i > 0) st.update_commands[line.slice(0, i).trim()] = line.slice(i + 1).trim();
      }
    };
    const kind = m.kind;
    const guestWord = kind === "proxmox" ? "guest VMIDs" : "instance names";
    if (kind !== "host") {
      body.append(
        box("exclude", `Hide ${guestWord}`, "One per line. Hidden from the dashboard."),
        ...(kind === "proxmox" ? [box("protect", "Protect guests", "One VMID per line. Shown but never updated, e.g. the LXC the dashboard runs in. Reboots and snapshots are blocked too.")] : []),
        box("monitor_only", `Monitor only (${guestWord})`, "Checked and reported, never updated. Reboots and snapshots stay allowed."),
        field("Update commands", cmds, `One per line: ${kind === "proxmox" ? "VMID, guest or node name" : "instance name or this entry's name"} = command run as root instead of the OS upgrade.`),
        txt(st, "backup_max_age_hours", "Flag backups older than (hours)", "0 turns backup tracking off.", "number", { min: 0 }),
      );
    } else {
      const mon = h("input", { type: "checkbox" });
      mon.checked = !!st.monitor_only_host;
      mon.onchange = () => { st.monitor_only_host = mon.checked; };
      body.append(check("Monitor only (never update from the dashboard)", mon),
        txt(st, "update_command", "Update command", "Runs as root instead of the OS upgrade, e.g. omv-upgrade. Blank: the built-in upgrade."));
    }
    // Where this machine's own backups are (Last backup column and the Back up button).
    const backup = h("div", { class: "form-grid" });
    const drawBackup = () => {
      const b = st.backup;
      const on = h("input", { type: "checkbox" });
      on.checked = !!b;
      on.onchange = () => { st.backup = on.checked ? { type: "path", path: "", repository: "", env_file: "", max_age_hours: 48, include: [] } : null; drawBackup(); };
      const kids = [check(st.can_backup ? "Track this machine's backups" : "Track backups (needs an SSH login for this machine first)", on)];
      if (b) {
        const type = h("select", {}, [["path", "A folder or backup file"], ["restic", "restic repository"], ["borg", "borg repository"]].map(([k, v]) => h("option", { value: k }, v)));
        type.value = b.type;
        type.onchange = () => { b.type = type.value; drawBackup(); };
        kids.push(field("Kind", type));
        if (b.type === "path") kids.push(txt(b, "path", "Folder or file (full path on the machine)", "", "text", { required: true }));
        else kids.push(txt(b, "repository", "Repository", "As restic -r or borg take it.", "text", { required: true }), txt(b, "env_file", "Settings file on the machine (optional)", "VAR=value lines such as RESTIC_PASSWORD_FILE, so the password stays on the machine."));
        kids.push(txt(b, "max_age_hours", "Flag once older than (hours)", "", "number", { min: 1 }));
        const inc = h("textarea", { rows: 2, spellcheck: "false" });
        inc.value = lines(b.include);
        inc.oninput = () => { b.include = split(inc.value); };
        kids.push(field("Extra folders for the Back up button", inc, "One full path per line, saved next to /etc."));
      }
      backup.replaceChildren(...kids);
    };
    drawBackup();
    if (!st.can_backup) backup.querySelector("input").disabled = true;
    const parts = [body, h("h3", {}, "Backups"), backup];
    if (st.tunnel) {
      const t = st.tunnel;
      const port = { min: 1, max: 65535 };
      const key = h("input", { type: "password", autocomplete: "off", placeholder: t.private_key_set ? "configured, leave blank to keep" : "" });
      key.oninput = () => { t.private_key = key.value; };
      parts.push(h("h3", {}, "WireGuard tunnel"),
        h("p", { class: "muted small" }, "Changes apply after a restart. To add or remove a tunnel, use the Machines page."),
        h("div", { class: "form-grid" },
          txt(t, "endpoint", "Machine's public address"), txt(t, "port", "WireGuard UDP port", "", "number", port),
          txt(t, "target_port", "Its SSH port", "", "number", port), txt(t, "local_port", "Local port on this dashboard", "", "number", port),
          txt(t, "address", "Dashboard's tunnel address"), txt(t, "peer_address", "Machine's tunnel address"),
          txt(t, "peer_public_key", "Machine's public key"), field("Dashboard's private key", key, "Stored encrypted; never shown.")));
    }
    const { row } = saveRow(`Save ${m.name}`, data.writable, async () => {
      const payload = { ...st, revision: useRevision(data.revision) };
      if (payload.tunnel) {
        payload.tunnel = { ...payload.tunnel };
        delete payload.tunnel.private_key_set;
      }
      const r = await api("/api/settings/machines", { method: "PUT", body: JSON.stringify(payload) });
      saved(r);
      // Only this card is drawn again: the others may hold edits that are not saved yet.
      const now = await api("/api/settings/machines");
      const same = now.machines.find((x) => x.kind === m.kind && x.name === m.name);
      const fresh = machineCard(same || m, now, api, savedText(r, "Saved. Applies on the next check."));
      fresh.open = true;
      card.replaceWith(fresh);
      document.dispatchEvent(new Event("fleetdeck:dirty"));
    }, note);
    const card = h("details", { class: "source-card", "data-settings-form": true }, h("summary", {}, h("strong", {}, m.name), ` (${{ proxmox: "Proxmox", incus: "Incus", host: "Linux host" }[kind]})`),
      ...parts, row);
    return card;
  }

  async function mountMachines(root, api) {
    const data = await api("/api/settings/machines");
    seedRevision(data.revision);
    const d = data.dashboard_set;
    const set = [d.monitor_only && `${d.monitor_only} monitor-only`, d.update_commands && `${d.update_commands} update command${d.update_commands === 1 ? "" : "s"}`, d.backup_places && `${d.backup_places} backup place${d.backup_places === 1 ? "" : "s"}`].filter(Boolean);
    root.replaceChildren(
      h("h2", {}, "Machines"),
      h("p", { class: "muted" }, "Options for each connected machine: what to hide, protect or only monitor, custom update commands, backup tracking and tunnels. Add and connect machines on the Machines page."),
      ...(set.length ? [h("p", { class: "muted small" }, `Also set from the dashboard (kept in its database, still honoured): ${set.join(", ")}.`)] : []),
      ...(data.machines.length ? data.machines.map((m) => machineCard(m, data, api)) : [h("p", { class: "muted" }, "No machines yet. ", h("a", { href: "/machines" }, "Add a machine"), ".")]),
    );
  }

  const dirtyForms = () => [...document.querySelectorAll("[data-settings-form][data-dirty]")];

  return {
    dirtyForms, revision: savedRevision, set onSaved(fn) { onSaved = fn; }, mountServices, mountSecrets, mountSection, mountNotify, mountGuarded, mountMachines,
  };
})();
