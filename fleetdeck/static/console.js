"use strict";
// Run command dialog (docs/CONSOLE.md). Only active when the server has the console switched on.
// The unlock token lives in this variable only: never in localStorage or a cookie.

let consoleToken = null;
let consoleInfo = null;
let runPoll = null;
let runId = null;
let runTarget = null;

function mk(tag, props = {}, ...kids) {
  const el = Object.assign(document.createElement(tag), props);
  el.append(...kids);
  return el;
}

async function consoleApi(path, opts = {}) {
  const headers = { "Content-Type": "application/json" };
  if (consoleToken) headers["X-Console-Token"] = consoleToken;
  const r = await fetch(path, { ...opts, headers });
  if (r.status === 401) setLocked(true);
  return (await window.FleetdeckUI.check(r)).json();
}

async function initConsole() {
  try {
    const r = await fetch("/api/console");
    if (!r.ok) return;
    consoleInfo = await r.json();
  } catch { return; }
  state.console = consoleInfo;
  render();
}

function setLocked(locked) {
  if (locked) consoleToken = null;
  $("#run-unlock").hidden = !locked;
  $("#run-main").hidden = locked;
  $("#run-lock").hidden = locked;
}

function runWarnings(v) {
  const out = [];
  if (consoleInfo?.warning) out.push(consoleInfo.warning);
  if (consoleInfo && !consoleInfo.allowed) out.push(`The console isn't available from here: ${consoleInfo.reason}`);
  if (v.runs_dashboard) out.push("This is the machine the dashboard runs on: guests and the dashboard depend on it.");
  else if (v.target.platform === "proxmox" && v.target.kind === "host") out.push(`This is ${v.target.name}, a Proxmox node: its guests depend on it.`);
  return out;
}

async function refreshConsoleInfo() {
  try {
    const r = await fetch("/api/console");
    if (r.ok) consoleInfo = await r.json();
  } catch { /* keep the old answer */ }
}

function updateTerminalButton() {
  $("#run-terminal").hidden = !(consoleInfo?.terminal && consoleInfo.terminals?.includes(runTarget.target.id));
}

async function openRun(id) {
  const v = state.targets.find((t) => t.target.id === id);
  if (!v) return;
  runTarget = v;
  await refreshConsoleInfo();
  updateTerminalButton();
  $("#run-title").textContent = `Run command on ${v.target.name}`;
  $("#run-warn").replaceChildren(...runWarnings(v).map((w) => mk("div", { className: "error-banner" }, w)));
  $("#run-out").textContent = "";
  $("#run-status").textContent = "";
  $("#run-command").value = "";
  $("#run-confirm-row").hidden = true;
  $("#run-confirm").value = "";
  $("#run-password").value = "";
  $("#run-unlock-msg").textContent = "";
  $("#run-root").checked = false;
  // Nothing of the previous machine may stay selected.
  $("#run-container").replaceChildren(mk("option", { value: "" }, `${v.target.name} itself`));
  $("#run-history").replaceChildren(mk("option", { value: "" }, "None yet"));
  setRunning(false);
  setLocked(!consoleToken);
  updateRunsAs();
  $("#run-dialog").showModal();
  if (consoleToken) loadRunExtras();
}

function updateRunsAs() {
  const c = $("#run-container");
  const name = c.value ? c.selectedOptions[0].textContent.split(" (")[0] : runTarget.target.name;
  $("#run-as").textContent = c.value ? `Runs in the container ${name} on ${runTarget.target.name}` : `Runs as root on ${name}`;
  $("#run-root-row").hidden = !c.value;
}

// Also runs after each command. It must keep the chosen container: falling back to the machine itself would send
// the next command to the host, as root.
async function loadRunExtras() {
  const sel = $("#run-container");
  const id = runTarget.target.id;
  try {
    const r = await consoleApi(`/api/targets/${encodeURIComponent(id)}/containers`);
    if (runTarget.target.id !== id) return;
    const chosen = sel.value;
    const chosenName = sel.selectedOptions[0]?.textContent.split(" (")[0];
    const options = r.containers.map((c) => mk("option", { value: c.id }, `${c.name} (${c.state})`));
    if (chosen && !r.containers.some((c) => c.id === chosen)) options.push(mk("option", { value: chosen }, `${chosenName} (not found)`));
    sel.replaceChildren(mk("option", { value: "" }, `${runTarget.target.name} itself`), ...options);
    sel.value = chosen;
    updateRunsAs();
  } catch { /* no Docker, or locked: the machine itself still works */ }
  try {
    const r = await consoleApi("/api/console/audit?kind=run&limit=200");
    if (runTarget.target.id !== id) return;
    const mine = r.rows.filter((x) => x.target_id === id).map((x) => x.command);
    const seen = [...new Set(mine)].slice(0, 20);
    $("#run-history").replaceChildren(
      mk("option", { value: "" }, seen.length ? "Pick a command…" : "None yet"),
      ...seen.map((c) => mk("option", { value: c }, c.split("\n")[0].slice(0, 80))),
    );
  } catch { /* history is a convenience */ }
}

function setRunning(running) {
  $("#run-go").disabled = running;
  $("#run-go").textContent = running ? "Running…" : "Run";
  $("#run-stop").hidden = !running;
  $("#run-stop").disabled = false;
}

async function startRun(confirmName = null) {
  const command = $("#run-command").value.trim();
  if (!command) {
    $("#run-status").textContent = "Enter a command first.";
    $("#run-command").focus();
    return;
  }
  if ($("#run-go").disabled) return; // Ctrl+Enter while one is running
  const body = {
    target: runTarget.target.id,
    command,
    timeout: Math.max(1, Math.min(3600, parseInt($("#run-timeout").value, 10) || 60)),
    container: $("#run-container").value || null,
    as_root: $("#run-root").checked,
    confirm: confirmName,
  };
  $("#run-out").textContent = "";
  $("#run-status").textContent = "";
  try {
    const r = await consoleApi("/api/console/run", { method: "POST", body: JSON.stringify(body) });
    runId = r.id;
    $("#run-confirm-row").hidden = true;
    setRunning(true);
    pollRun(0);
  } catch (e) {
    if (e.status === 409) {
      $("#run-confirm-text").textContent = e.message;
      $("#run-confirm-row").hidden = false;
      $("#run-confirm").focus();
    } else {
      $("#run-status").textContent = e.message;
    }
  }
}

async function pollRun(offset) {
  clearTimeout(runPoll);
  const id = runId;
  try {
    const r = await consoleApi(`/api/console/runs/${id}?since=${offset}`);
    if (id !== runId) return;
    const out = $("#run-out");
    if (r.lines.length) {
      const stick = out.scrollTop + out.clientHeight >= out.scrollHeight - 8;
      out.textContent += r.lines.join("\n") + "\n";
      if (stick) out.scrollTop = out.scrollHeight;
    }
    if (r.status === "running") {
      runPoll = setTimeout(() => pollRun(r.next), 700);
      return;
    }
    setRunning(false);
    const word = { done: "Finished", failed: "Failed", stopped: "Stopped", timeout: "Timed out" }[r.status] || r.status;
    const rc = r.rc != null ? `, exit code ${r.rc}` : "";
    const secs = r.duration != null ? `, ${r.duration} s` : "";
    $("#run-status").textContent = `${word}${rc}${secs}${r.error ? `: ${r.error}` : ""}`;
    loadRunExtras();
  } catch (e) {
    setRunning(false);
    $("#run-status").textContent = e.message;
  }
}

$("#run-unlock-go").onclick = async () => {
  $("#run-unlock-msg").textContent = "";
  $("#run-unlock-go").disabled = true;
  try {
    const r = await consoleApi("/api/console/unlock", { method: "POST", body: JSON.stringify({ password: $("#run-password").value }) });
    consoleToken = r.token;
    $("#run-password").value = "";
    setLocked(false);
    $("#run-command").focus();
    loadRunExtras();
  } catch (e) {
    $("#run-unlock-msg").textContent = e.message;
  } finally {
    $("#run-unlock-go").disabled = false;
  }
};
$("#run-password").addEventListener("keydown", (e) => {
  if (e.key === "Enter") { e.preventDefault(); $("#run-unlock-go").click(); }
});
$("#run-go").onclick = () => startRun(null);
$("#run-confirm-go").onclick = () => startRun($("#run-confirm").value);
$("#run-command").addEventListener("keydown", (e) => {
  if (e.key === "Enter" && (e.ctrlKey || e.metaKey)) { e.preventDefault(); startRun(null); }
});
$("#run-stop").onclick = async () => {
  $("#run-stop").disabled = true;
  $("#run-status").textContent = "Stopping…";
  try {
    await consoleApi(`/api/console/runs/${runId}/stop`, { method: "POST" });
  } catch (e) {
    $("#run-stop").disabled = false;
    $("#run-status").textContent = `Could not stop it: ${e.message}`;
  }
};
$("#run-container").onchange = updateRunsAs;
$("#run-history").onchange = (e) => {
  if (e.target.value) $("#run-command").value = e.target.value;
  e.target.value = "";
};
$("#run-copy").onclick = () => window.FleetdeckUI.copy($("#run-out").textContent, $("#run-copy"));
$("#run-lock").onclick = async () => {
  await consoleApi("/api/console/lock", { method: "POST" }).catch(() => {});
  setLocked(true);
};
$("#run-close").onclick = () => $("#run-dialog").close();
$("#run-dialog").addEventListener("close", () => { clearTimeout(runPoll); runId = null; });

// The terminal opens in its own window (its page needs a looser style policy than the dashboard). Once that
// window says it is ready, it is handed the unlock token; the token is never in a URL.
let pendingTerminal = null;
$("#run-terminal").onclick = () => {
  const c = $("#run-container");
  const win = window.open("/terminal", "_blank", "popup,width=960,height=640");
  if (!win) { $("#run-status").textContent = "The browser blocked the terminal window: allow pop-ups for this page."; return; }
  pendingTerminal = {
    type: "fleetdeck-terminal-open",
    token: consoleToken,
    target: runTarget.target.id,
    name: runTarget.target.name,
    container_id: c.value || null,
    container: c.value ? c.selectedOptions[0].textContent.split(" (")[0] : null,
    as_root: $("#run-root").checked,
    win,
  };
};
window.addEventListener("message", (e) => {
  if (e.origin !== location.origin || e.data?.type !== "fleetdeck-terminal-ready") return;
  if (!pendingTerminal || e.source !== pendingTerminal.win) return;
  const { win, ...job } = pendingTerminal;
  pendingTerminal = null;
  win.postMessage(job, location.origin);
});

document.addEventListener("click", (e) => {
  const el = e.target.closest("[data-run]");
  if (el) openRun(el.dataset.run);
});

initConsole();
