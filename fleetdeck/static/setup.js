"use strict";

const $ = (sel, root = document) => root.querySelector(sel);
const HINTS = {
  proxmox: "On Connect the dashboard creates its own API user, role and token on this node and pins its certificate. For a cluster, add one node and run the script on every node; Connect checks the others. Put the VMID of the LXC running this dashboard under protect: in Settings.",
  incus: "On Connect the dashboard turns on the HTTPS API (port 8443, or the next free one; on this address only) if it's off and trusts its own client certificate for the existing projects. Works for LXD too.",
  host: "A Raspberry Pi, a VPS or any other Linux machine. If its firewall only accepts SSH from some addresses, allow the dashboard's (for a VPS: your home's public IP). Run the script before pressing Connect: failed logins can get the dashboard banned by fail2ban or CrowdSec.",
};
const DRAFTS = "homelab-setup-drafts";
const ALLOW = "homelab-setup-allow-from";

// The one-time link from the logs carries the setup token in the URL fragment (never sent to the server).
// Opening the plain address instead asks for it on the page (#unlock).
const hashToken = new URLSearchParams(location.hash.slice(1)).get("token");
if (hashToken) {
  sessionStorage.setItem("setup-token", hashToken);
  history.replaceState(null, "", location.pathname);
}
let token = sessionStorage.getItem("setup-token");
let state = null;
const settingsPage = location.pathname === "/settings";
let configLoaded = false;
let toolsLoaded = false;
window.FleetdeckTools.bindBackup($("#admin-backup"), $("#admin-backup-dialog"), "admin-");
$("#admin-test-notify").onclick = window.FleetdeckTools.testNotification;

async function api(path, opts = {}) {
  const headers = { "Content-Type": "application/json" };
  if (token) headers["X-Setup-Token"] = token;
  const r = await window.FleetdeckUI.check(await fetch(path, { ...opts, headers }));
  const text = await r.text();
  return text ? JSON.parse(text) : null;
}

function notice(msg, kind = "error") {
  $("#notice").innerHTML = "";
  if (!msg) return;
  const div = document.createElement("div");
  div.className = kind === "error" ? "error-banner" : "info-banner";
  div.textContent = msg;
  $("#notice").append(div);
}

function load(key, fallback) {
  try { return JSON.parse(localStorage.getItem(key)) ?? fallback; } catch { return fallback; }
}
function save(key, value) {
  try { localStorage.setItem(key, JSON.stringify(value)); } catch {}
}

const { copy, confirm: uiConfirm } = window.FleetdeckUI;

// Returns an error message for a bad address, or "" when it looks fine (or is still empty).
function addressError(v) {
  if (!v) return "";
  if (/\s/.test(v)) return "An address can't contain spaces.";
  if (/^[\d.]+$/.test(v)) {
    const p = v.split(".");
    return p.length === 4 && p.every((x) => /^\d{1,3}$/.test(x) && Number(x) <= 255) ? "" : "That isn't a valid IPv4 address: it needs four numbers from 0 to 255, like 192.168.1.6.";
  }
  if (v.includes(":")) return /^[0-9a-f:.]+$/i.test(v) && (v.match(/:/g) || []).length >= 2 ? "" : "That isn't a valid IPv6 address.";
  const label = /^[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?$/i;
  return v.length <= 253 && v.split(".").every((l) => label.test(l)) ? "" : "That isn't a valid host name: use letters, digits, dots and dashes.";
}

function checkCard(card) {
  const err = addressError($(".f-address", card).value.trim());
  const el = $(".field-error", card);
  el.textContent = err;
  el.hidden = !err;
  $(".f-address", card).classList.toggle("invalid", !!err);
  return !err;
}

function machineOf(card) {
  return {
    kind: $(".f-kind", card).value,
    name: $(".f-name", card).value.trim(),
    address: $(".f-address", card).value.trim(),
    port: Number($(".f-port", card).value) || 22,
    tunnel: $(".f-kind", card).value === "host" && $(".f-tunnel", card).checked,
    udp_port: Number($(".f-udp", card).value) || 51821,
  };
}

function saveDrafts() {
  const drafts = [...document.querySelectorAll(".card")].filter((c) => !c.dataset.saved && !c.dataset.removed).map(machineOf);
  save(DRAFTS, drafts);
}

function setStatus(card, text, cls = "") {
  const s = $(".status", card);
  s.textContent = text;
  s.className = `status ${cls}`;
}

const TUNNEL_HINT = "";

function addCard(m = { kind: "host", name: "", address: "", port: 22 }, saved = false) {
  const card = $("#card-tpl").content.firstElementChild.cloneNode(true);
  $(".f-kind", card).value = m.kind;
  $(".f-name", card).value = m.name;
  $(".f-address", card).value = m.address;
  $(".f-port", card).value = m.port;
  $(".f-tunnel", card).checked = !!m.tunnel;
  $(".f-udp", card).value = m.udp_port || 51821;
  if (saved) {
    card.dataset.saved = m.name;
    // A saved machine is identified by its name; change anything else by removing and re-adding it.
    for (const f of card.querySelectorAll("select, input")) f.disabled = true;
    $(".b-connect", card).textContent = "Reconnect";
    const running = state.running.includes(m.name);
    setStatus(card, running ? "Connected" : "Connected, not applied yet", running ? "ok" : "warn");
  }
  const hint = () => {
    const host = $(".f-kind", card).value === "host";
    const tunnel = host && $(".f-tunnel", card).checked;
    $(".tun", card).hidden = !host;
    $(".udp-field", card).hidden = !tunnel;
    $(".tunnel-steps", card).hidden = !tunnel;
    $(".udp-num", card).textContent = $(".f-udp", card).value || "51821";
    $(".hint", card).hidden = tunnel;
    $(".f-address", card).placeholder = tunnel ? "its public IP or host name" : "IP address or host name";
    $(".card-title", card).textContent = $(".f-name", card).value.trim() || "New machine";
    $(".hint", card).textContent = HINTS[$(".f-kind", card).value] + (tunnel ? TUNNEL_HINT : "");
  };
  hint();
  checkCard(card);
  let regen;
  card.addEventListener("input", () => {
    hint();
    checkCard(card);
    saveDrafts();
    // Once typing pauses: a tunnel's script carries keys made for that name.
    clearTimeout(regen);
    if (!$(".script", card).hidden) regen = setTimeout(() => showScript(card), 700);
  });
  $(".b-script", card).onclick = () => ($(".script", card).hidden ? showScript(card) : ($(".script", card).hidden = true));
  $(".b-copy", card).onclick = (e) => copy($(".s-code", card).textContent, e.currentTarget);
  $(".b-copy-dl", card).onclick = (e) => copy($(".s-dl", card).textContent, e.currentTarget);
  $(".b-close", card).onclick = () => card.remove();
  $(".b-connect", card).onclick = () => connect(card);
  $(".b-trust", card).onclick = () => connect(card, card.dataset.fingerprint);
  $(".b-remove", card).onclick = () => remove(card);
  $("#cards").append(card);
  return card;
}

// Shows a script: a short download command when there is one, else the whole script in one line.
function setScript(card, label, r) {
  $(".s-label", card).textContent = label;
  $(".s-code", card).textContent = r ? r.script : "";
  $(".s-source", card).textContent = r ? r.source : "";
  // Runs only a download whose sha256 matches, so nobody on the way can swap the script. Inside sh -c
  // with the URL quoted, so it works the same in fish, csh and zsh (an IPv6 [address] isn't a glob).
  const dl = r && r.download
    ? ` sh -c 'curl -fsSLo "$1" "$2" && echo "$3  $1" | sha256sum -c - >/dev/null && sh "$1"' _ ~/homelab-setup.sh '${location.origin}${r.download.path}' ${r.download.sha256}`
    : "";
  const local = /^(localhost|127\.|\[::1\])/.test(location.host);
  $(".s-dl-note", card).textContent = local
    ? `This page is open as ${location.host}, which other machines can't reach: open it by this host's LAN address, or use the whole script below.`
    : location.protocol === "https:" ? "If the dashboard's HTTPS certificate is self-signed, curl refuses it there: use the whole script below." : "";
  $(".s-dl", card).textContent = dl;
  $(".dl", card).hidden = !dl;
  $(".full", card).open = !!r && !dl;
  $(".s-full-label", card).textContent = dl
    ? "The whole script in one line, if the machine can't reach this page"
    : "Paste this into a shell on the machine";
}

let scriptSeq = 0;
async function showScript(card) {
  const m = machineOf(card);
  if (!checkCard(card)) return;
  $(".script", card).hidden = false;
  const label = `On ${m.name || m.address || "the machine"}, in any shell, as root or as a user with sudo, doas or the root password (it asks if needed). It checks first and stops before changing anything if something's in the way.`;
  if (!m.name || !m.address) {
    setScript(card, "Fill in a name and an address first.", null);
    return;
  }
  const seq = ++scriptSeq;
  try {
    const r = await api("/api/setup/script", { method: "POST", body: JSON.stringify({ ...m, allow_from: $("#allow-from").value }) });
    if (seq === scriptSeq) setScript(card, label, r);
  } catch (e) {
    if (seq === scriptSeq) setScript(card, `Can't make the script: ${e.message}`, null);
  }
}

async function connect(card, trustFingerprint = null) {
  const m = machineOf(card);
  if (!m.address || !m.name) return setStatus(card, "Fill in a name and an address", "bad");
  if (!checkCard(card)) return;
  const log = $(".connect-log", card);
  log.hidden = false;
  log.textContent = `Connecting to ${m.address}:${m.port} ...`;
  $(".key-changed", card).hidden = true;
  setStatus(card, "Connecting…", "muted");
  for (const b of card.querySelectorAll("button")) b.disabled = true;
  try {
    const r = await api("/api/setup/connect", { method: "POST", body: JSON.stringify({ ...m, trust_fingerprint: trustFingerprint }) });
    log.textContent = r.log.join("\n");
    if (r.ok) {
      setStatus(card, "Connected, not applied yet", "warn");
      if (!card.dataset.saved) {
        card.dataset.saved = m.name;
        for (const f of card.querySelectorAll("select, input")) f.disabled = true;
        $(".b-connect", card).textContent = "Reconnect";
        $(".script", card).hidden = true;
        saveDrafts();
      }
      showApply(true);
    } else {
      const ask = r.needs_confirm || r.host_key_changed;
      setStatus(card, r.needs_confirm ? "Confirm the host key" : "Not connected", r.needs_confirm ? "warn" : "bad");
      card.dataset.fingerprint = r.fingerprint || "";
      $(".b-trust", card).textContent = r.host_key_changed ? "Trust the new host key" : "It matches, connect";
      $(".key-changed", card).hidden = !ask;
    }
  } catch (e) {
    log.textContent = e.message;
    setStatus(card, "Not connected", "bad");
  } finally {
    for (const b of card.querySelectorAll("button")) b.disabled = false;
  }
}

async function remove(card) {
  const name = card.dataset.saved;
  if (name) {
    const ok = await uiConfirm({
      title: `Remove ${name} from the dashboard?`,
      text: "Nothing is changed on the machine itself; you'll get a script that undoes the setup there.",
      ok: "Remove",
      danger: true,
    });
    if (!ok) return;
    let undo;
    try {
      const path = `/api/setup/machines/${encodeURIComponent(name)}`;
      undo = await api(`${path}/uninstall`);
      await api(path, { method: "DELETE" });
      showApply(true);
    } catch (e) {
      notice(`Can't remove ${name}: ${e.message}`);
      return;
    }
    // Keep the card to show the undo script; it goes on Close.
    for (const b of card.querySelectorAll(".card-actions button, .b-remove")) b.hidden = true;
    $(".tun", card).hidden = true;
    $(".hint", card).hidden = true;
    $(".tunnel-steps", card).hidden = true;
    $(".connect-log", card).hidden = true;
    setStatus(card, "Removed", "muted");
    $(".script", card).hidden = false;
    setScript(card, `Removed from the dashboard. To undo the setup on ${name} (its homelab user, sudo rule, API token or trust, tunnel), run this there:`, undo);
    $(".removed", card).hidden = false;
    delete card.dataset.saved;
    card.dataset.removed = "1";
    return;
  }
  card.remove();
  saveDrafts();
}

function showApply(pending) {
  $("#apply").hidden = !pending;
  if (pending && !state.can_restart) {
    $("#apply-text").textContent = "Changes are saved. Restart the container to start using them.";
    $("#apply-btn").hidden = true;
  }
}

async function waitAndGo(check, url) {
  for (let i = 0; i < 60; i++) {
    await new Promise((r) => setTimeout(r, 1000));
    try {
      if (await check()) break;
    } catch {}
  }
  location.href = url;
}

// A fresh install can start from a backup instead of a new login.
let restoreData = null;
function resetRestore() {
  restoreData = null;
  $("#restore-preview").hidden = true;
  $("#restore-ack").checked = false;
  $("#restore-go").disabled = true;
}
$("#restore-file").onchange = resetRestore;
$("#restore-pass").oninput = resetRestore;
$("#restore-ack").onchange = (e) => { $("#restore-go").disabled = !e.target.checked; };

const readBase64 = (file) => new Promise((resolve, reject) => {
  const fr = new FileReader();
  fr.onload = () => resolve(String(fr.result).split(",", 2)[1] || "");
  fr.onerror = () => reject(fr.error);
  fr.readAsDataURL(file);
});

$("#restore-check").onclick = async () => {
  const file = $("#restore-file").files[0];
  if (!file) return notice("Choose a backup file first.");
  if (!$("#restore-pass").value) return notice("Enter the backup's passphrase.");
  notice("");
  try {
    const data = await readBase64(file);
    const b = (await api("/api/setup/restore", { method: "POST", body: JSON.stringify({ passphrase: $("#restore-pass").value, data }) })).backup;
    restoreData = data;
    const made = b.created_at ? window.FleetdeckDates.dateTime(b.created_at) : "an unknown date";
    $("#restore-summary").textContent = `Made ${made}. Login: ${b.username || "none"}. ${b.machines} machine${b.machines === 1 ? "" : "s"}${b.history ? ", with job history" : ""}.`;
    $("#restore-preview").hidden = false;
  } catch (err) {
    resetRestore();
    notice(err.message);
  }
};

$("#restore-go").onclick = async () => {
  if (!restoreData || !$("#restore-ack").checked) return;
  $("#restore-go").disabled = true;
  try {
    const r = await api("/api/setup/restore", { method: "POST", body: JSON.stringify({ passphrase: $("#restore-pass").value, data: restoreData, confirm: true }) });
    $("#admin").hidden = true;
    if (!r.restarting) return notice("Restored. Restart the container, then open the dashboard and log in with the backup's login.", "info");
    notice("Restored. Restarting; then sign in with the backup's login.", "info");
    // The restarted app asks for the restored login, so the page can only be reloaded, not polled.
    setTimeout(() => (location.href = "/"), 2500);
  } catch (err) {
    $("#restore-go").disabled = false;
    notice(`Could not restore: ${err.message}`);
  }
};

$("#admin-form").onsubmit = async (e) => {
  e.preventDefault();
  const password = $("#admin-pass").value;
  if (password !== $("#admin-pass2").value) return notice("The two passwords differ.");
  try {
    const r = await api("/api/setup/admin", { method: "POST", body: JSON.stringify({ username: $("#admin-user").value, password }) });
    notice(r.restarting ? "Login created. Restarting; then sign in with it." : "Login created. Restart the container, then open /setup again.", "info");
    $("#admin").hidden = true;
    // The restarted app asks for the new login, so the page can only be reloaded, not polled.
    if (r.restarting) setTimeout(() => (location.href = "/setup"), 2500);
  } catch (err) {
    notice(err.message);
  }
};

$("#add-machine").onclick = () => {
  const card = addCard();
  $(".f-name", card).focus();
  saveDrafts();
};

$("#allow-from").addEventListener("input", (e) => {
  save(ALLOW, e.target.value);
  for (const card of document.querySelectorAll(".card")) if (!$(".script", card).hidden) showScript(card);
});

$("#apply-btn").onclick = async (e) => {
  const btn = e.currentTarget; // null once the handler awaits
  if (settingsPage && !(await dropUnsaved("Restarting reloads this page."))) return;
  btn.disabled = true;
  try {
    await api("/api/setup/apply", { method: "POST" });
    leaving = true;
    notice("Restarting with the saved changes…", "info");
    await waitAndGo(async () => !(await api("/api/setup")).restart_pending, "/");
  } catch (err) {
    leaving = false;
    notice(err.message);
    btn.disabled = false;
  }
};

// The whole file, edited next to the forms that each save a part of it. The revision stops either side from
// silently undoing the other.
const configForm = $("#advanced");
let configRevision = "";
let leaving = false;

async function loadConfiguration() {
  try {
    const r = await api("/api/setup/config");
    $("#config-text").value = r.yaml;
    configRevision = r.revision;
    setConfigDirty(false);
    $("#config-text").readOnly = !r.writable;
    $("#config-save").disabled = !r.writable;
    configLoaded = true;
  } catch (err) {
    $("#config-status").textContent = err.message;
  }
}

function setConfigDirty(dirty) {
  configForm.toggleAttribute("data-dirty", dirty);
  $("#config-reset").hidden = !dirty;
  document.dispatchEvent(new Event("fleetdeck:dirty"));
}

function configStatus(text, kind = "muted") {
  $("#config-status").textContent = text;
  $("#config-status").className = `save-status ${kind}`;
}

$("#config-text").oninput = () => { setConfigDirty(true); configStatus("Unsaved changes"); };
$("#config-reset").onclick = async () => {
  await loadConfiguration();
  configStatus("Showing the saved configuration.");
};

// Unsaved edits outside the given form. True when there are none, or the person agrees to lose them.
async function dropUnsaved(why) {
  const forms = window.FleetdeckSettings.dirtyForms();
  if (!forms.length) return true;
  return uiConfirm({
    title: "Discard unsaved changes?",
    text: `${why} These still have changes that are not saved:`,
    items: forms.map((form) => form.querySelector("h2, summary strong")?.textContent),
    ok: "Discard changes",
    cancel: "Keep editing",
    danger: true,
  });
}

window.FleetdeckSettings.onSaved = (r) => {
  if (r.restart_needed?.length) showApply(true);
  // Someone typing in the editor keeps their text; its older revision makes the server refuse to overwrite this save.
  if (configForm.hasAttribute("data-dirty")) configStatus("Another section was saved. Discard these edits to load the newest version.", "warn");
  else loadConfiguration();
};

$("#config-save").onclick = async () => {
  if (!(await dropUnsaved("Saving the whole file reloads the sections above."))) return;
  const button = $("#config-save");
  button.disabled = true;
  configStatus("Saving…");
  try {
    const r = await api("/api/setup/config", { method: "PUT", body: JSON.stringify({ yaml: $("#config-text").value, revision: configRevision }) });
    window.FleetdeckSettings.revision(r.revision);
    await loadConfiguration();
    configStatus("Saved. Restart to use it.", "ok");
    showApply(true);
    mountSettings(true);
  } catch (err) {
    configStatus(err.message, "bad");
  } finally {
    button.disabled = false;
  }
};

window.addEventListener("beforeunload", (e) => {
  if (!leaving && settingsPage && (configForm.hasAttribute("data-dirty") || window.FleetdeckSettings.dirtyForms().length)) e.preventDefault();
});
document.addEventListener("fleetdeck:dirty", () => {
  for (const link of document.querySelectorAll("#settings-nav a")) {
    const section = $(link.hash);
    const dirty = section.matches("[data-dirty]") || !!section.querySelector("[data-dirty]");
    link.classList.toggle("is-dirty", dirty);
    link.title = dirty ? "Has unsaved changes" : "";
  }
});

// Fills the sections of the Settings page; again = after the whole file changed.
async function mountSettings(again = false) {
  const forms = window.FleetdeckSettings;
  const mounts = {
    secrets: (box) => forms.mountSecrets(box, api),
    services: (box) => forms.mountServices(box, api),
    machines: (box) => forms.mountMachines(box, api),
    notify: (box) => forms.mountNotify(box, api),
  };
  for (const name of ["schedule", "security", "updates"]) mounts[name] = (box) => forms.mountSection(box, api, name);
  for (const name of ["console", "network"]) mounts[name] = (box) => forms.mountGuarded(box, api, name);
  $("#settings-nav").hidden = false;
  await Promise.all(Object.entries(mounts).map(async ([name, mount]) => {
    const box = $(`#settings-${name}`);
    if (box.childElementCount && !again) return;
    try {
      if (name !== "secrets") {
        box.hidden = false;
        if (!again) box.textContent = "Loading…";
      }
      await mount(box);
    } catch (e) {
      box.replaceChildren(Object.assign(document.createElement("p"), { className: "bad", textContent: `Could not load this section: ${e.message}` }),
        Object.assign(document.createElement("button"), { type: "button", textContent: "Try again", onclick: () => { box.replaceChildren(); mountSettings(); } }));
    }
  }));
}

async function render() {
  state = await api("/api/setup");
  $("#to-dashboard").hidden = state.first_run;
  $("#setup-navigation").hidden = state.first_run;
  $("#page-heading").hidden = state.first_run;
  document.body.classList.toggle("is-settings", settingsPage && !state.first_run);
  $("#page-title").textContent = settingsPage ? "Settings" : "Machines";
  $("#page-description").textContent = settingsPage ? "Configure checks, notifications and dashboard behavior." : "Add and connect the sources Fleetdeck checks.";
  document.title = state.first_run ? "Fleetdeck setup" : `Fleetdeck ${settingsPage ? "settings" : "machines"}`;
  $("header h1 a").textContent = state.first_run ? "Fleetdeck setup" : "Fleetdeck";
  if (!state.writable) {
    notice(`${state.config_path} is read-only here (an older install's config folder), so machines can't be added from this page. Move to the single data volume (README) to use it.`);
  }
  $("#admin").hidden = !state.first_run || !state.writable;
  const ready = !state.first_run && state.writable;
  $("#machines").hidden = !ready || settingsPage;
  $("#connection-security").hidden = !ready || settingsPage;
  $("#advanced").hidden = state.first_run || !settingsPage;
  showApply(state.restart_pending);
  if (!state.first_run && !toolsLoaded) {
    try {
      const schedule = await api("/api/schedule");
      $("#admin-test-notify").hidden = !schedule.notify_targets;
      toolsLoaded = true;
    } catch {
      // Keep the explicit action available; its handler reports any API error.
      $("#admin-test-notify").hidden = false;
    }
  }
  if (settingsPage) {
    if (!state.first_run && state.writable) {
      const filled = mountSettings();
      // The sections load after the page, so a link such as /settings#services is followed once they are there.
      if (!configLoaded && location.hash.length > 1) filled.then(() => document.getElementById(location.hash.slice(1))?.scrollIntoView());
    }
    if (!state.first_run && !configLoaded) await loadConfiguration();
    return;
  }
  if (!ready) return;
  $("#cards").innerHTML = "";
  for (const m of state.machines) addCard(m, true);
  const saved = new Set(state.machines.map((m) => m.name));
  const drafts = load(DRAFTS, []).filter((d) => !saved.has(d.name));
  for (const d of drafts) addCard(d);
  if (!state.machines.length && !drafts.length) addCard();
}

// Accepts the code alone or the whole link (…/setup#token=CODE) pasted from the logs.
function setupCode(text) {
  text = text.trim();
  const m = text.match(/[#&?]token=([^&\s]+)/);
  return m ? m[1] : text.replace(/^Setup code:\s*/i, "");
}

$("#unlock-form").onsubmit = (e) => {
  e.preventDefault();
  token = setupCode($("#unlock-code").value);
  sessionStorage.setItem("setup-token", token);
  start(true);
};

function start(typed = false) {
  render().then(() => {
    $("#unlock").hidden = true;
    if (typed) notice("");
  }).catch((e) => {
    if (e.message.includes("setup code")) {
      sessionStorage.removeItem("setup-token");
      $("#unlock").hidden = false;
      notice(typed || token ? "That setup code isn't right. It changes every time the container starts, so copy the newest one from the logs." : "");
      $("#unlock-code").focus();
    } else {
      notice(e.message);
    }
  });
}

$("#allow-from").value = load(ALLOW, "");
start();
