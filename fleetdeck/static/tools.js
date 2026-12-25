"use strict";

// Shared by every page: readable errors, in-app dialogs instead of the browser's own, and copying text.
window.FleetdeckUI = (() => {
  // "body.max_parallel" -> "Max parallel": the field names of the API are close to the labels on the page.
  const fieldName = (loc) => {
    const parts = (loc || []).filter((part) => typeof part === "string" && part !== "body");
    const text = (parts.at(-1) || "").replaceAll("_", " ");
    return text ? text[0].toUpperCase() + text.slice(1) : "";
  };

  // What the server said, in words: its errors are {"detail": "..."} or a list of invalid fields.
  function errorText(status, body) {
    let detail = body;
    try { detail = JSON.parse(body).detail ?? body; } catch { /* plain text */ }
    if (Array.isArray(detail)) {
      detail = detail.map((x) => [fieldName(x.loc), String(x.msg || "is not valid").replace(/^Value error, /, "")].filter(Boolean).join(": ")).join(". ");
    } else if (detail && typeof detail === "object") {
      detail = JSON.stringify(detail);
    }
    detail = String(detail || "").trim();
    // An HTML error page comes from a proxy in between, not from the dashboard.
    if (!detail || detail.startsWith("<")) return `The server answered with an error (HTTP ${status}).`;
    return detail;
  }

  // Throws a readable error for a failed response. An expired login goes to the login page, and back here after.
  async function check(response) {
    if (response.ok) return response;
    const body = await response.text();
    if (response.status === 401 && body === "login required") {
      location.assign(`/login?next=${encodeURIComponent(location.pathname + location.hash)}`);
      throw new Error("Your login has expired. Opening the login page.");
    }
    throw Object.assign(new Error(errorText(response.status, body)), { status: response.status });
  }

  const make = (tag, props = {}, ...kids) => {
    const el = Object.assign(document.createElement(tag), props);
    el.append(...kids);
    return el;
  };

  let dialogs = 0;
  function show({ title, text = "", items = [], ok, cancel = null, danger = false }) {
    return new Promise((resolve) => {
      const id = `ui-dialog-${++dialogs}`;
      const opener = document.activeElement;
      const menu = make("menu");
      const form = make("form", { method: "dialog" }, make("h3", { id }, title),
        ...String(text).split("\n\n").filter(Boolean).map((part) => make("p", { className: "muted" }, part)));
      if (items.length) form.append(make("ul", {}, ...items.map((item) => make("li", {}, item))));
      if (cancel) menu.append(make("button", { value: "cancel" }, cancel));
      menu.append(make("button", { value: "ok", className: danger ? "danger" : "primary" }, ok));
      form.append(menu);
      const dialog = make("dialog", { className: "ui-dialog" }, form);
      dialog.setAttribute("aria-labelledby", id);
      document.body.append(dialog);
      dialog.addEventListener("close", () => {
        const accepted = dialog.returnValue === "ok";
        dialog.remove();
        if (opener?.isConnected) opener.focus({ preventScroll: true });
        resolve(accepted);
      }, { once: true });
      dialog.showModal();
      // Nothing that loses data is one stray Enter away.
      menu.querySelector(danger && cancel ? '[value="cancel"]' : '[value="ok"]').focus();
    });
  }
  const confirm = ({ ok = "Continue", cancel = "Cancel", ...rest }) => show({ ...rest, ok, cancel });
  const message = ({ ok = "Close", ...rest }) => show({ ...rest, ok });

  // Copies text and says so on the button. Plain-HTTP pages have no clipboard API: select the text instead.
  const copyTimers = new WeakMap();
  async function copy(text, button) {
    let copied = false;
    try {
      await navigator.clipboard.writeText(text);
      copied = true;
    } catch {
      const area = make("textarea", { value: text, className: "copy-source" });
      // Inside an open dialog, everything outside it is inert and can't be selected.
      (button.closest("dialog") || document.body).append(area);
      area.select();
      copied = document.execCommand("copy");
      area.remove();
      button.focus({ preventScroll: true });
    }
    button.dataset.label ||= button.textContent;
    button.textContent = copied ? "Copied" : "Could not copy";
    clearTimeout(copyTimers.get(button));
    copyTimers.set(button, setTimeout(() => { button.textContent = button.dataset.label; }, 1500));
    return copied;
  }

  return Object.freeze({ errorText, check, confirm, message, copy });
})();

// Shared dashboard tools. Bind only controls; no backup or notification request runs on page load.
(() => {
  const ui = window.FleetdeckUI;
  async function api(path, options = {}) {
    const response = await ui.check(await fetch(path, { headers: { "Content-Type": "application/json" }, ...options }));
    return response.json();
  }

  async function testNotification() {
    try {
      const r = await api("/api/notify/test", { method: "POST" });
      const failed = Object.entries(r.errors);
      const sent = `Sent to ${r.sent} target${r.sent === 1 ? "" : "s"}.`;
      if (failed.length) await ui.message({ title: "Some notifications failed", text: sent, items: failed.map(([n, e]) => `${n}: ${e}`) });
      else await ui.message({ title: "Test notification sent", text: `${sent} Check your device.` });
    } catch (e) {
      await ui.message({ title: "Could not send the test notification", text: e.message });
    }
  }

  function bindBackup(trigger, dialog, prefix = "") {
    const $ = selector => dialog.querySelector(selector.replace(/^#/, `#${prefix}`));
    // Backup: an encrypted file of the config, keys and history; restoring one restarts the app.
    const backup = { data: null };
    trigger.onclick = () => {
      for (const id of ["backup-pass", "backup-pass2", "restore-file", "restore-pass"]) $(`#${id}`).value = "";
      for (const id of ["backup-msg", "restore-msg"]) $(`#${id}`).textContent = "";
      resetRestore();
      dialog.showModal();
    };

    function resetRestore() {
      backup.data = null;
      $("#restore-preview").hidden = true;
      $("#restore-ack").checked = false;
      $("#restore-go").hidden = true;
      $("#restore-go").disabled = true;
      $("#restore-check").hidden = false;
    }

    function say(id, text, bad = false) {
      const el = $(`#${id}`);
      el.textContent = text;
      el.className = bad ? "bad-text" : "muted";
    }

    $("#backup-download").onclick = async () => {
      const pass = $("#backup-pass").value;
      if (pass.length < 12) return say("backup-msg", "Use a passphrase of at least 12 characters.", true);
      if (pass !== $("#backup-pass2").value) return say("backup-msg", "The two passphrases don't match.", true);
      say("backup-msg", "Encrypting…");
      $("#backup-download").disabled = true;
      try {
        const r = await fetch("/api/backup", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ passphrase: pass }) });
        await ui.check(r);
        const name = /filename="([^"]+)"/.exec(r.headers.get("Content-Disposition") || "")?.[1] || "fleetdeck-backup.hlmbackup";
        const url = URL.createObjectURL(await r.blob());
        const a = Object.assign(document.createElement("a"), { href: url, download: name });
        document.body.append(a);
        a.click();
        a.remove();
        setTimeout(() => URL.revokeObjectURL(url), 10000);
        say("backup-msg", `Downloaded ${name}. Keep it somewhere safe, away from this server, and remember the passphrase.`);
      } catch (e) {
        say("backup-msg", `Could not make the backup: ${e.message}`, true);
      } finally {
        $("#backup-download").disabled = false;
      }
    };

    const readBase64 = (file) => new Promise((resolve, reject) => {
      const fr = new FileReader();
      fr.onload = () => resolve(String(fr.result).split(",", 2)[1] || "");
      fr.onerror = () => reject(fr.error);
      fr.readAsDataURL(file);
    });

    $("#restore-file").onchange = resetRestore;
    $("#restore-pass").oninput = resetRestore;
    $("#restore-ack").onchange = (e) => { $("#restore-go").disabled = !e.target.checked; };

    $("#restore-check").onclick = async () => {
      const file = $("#restore-file").files[0];
      if (!file) return say("restore-msg", "Choose a backup file first.", true);
      if (!$("#restore-pass").value) return say("restore-msg", "Enter the backup's passphrase.", true);
      say("restore-msg", "Opening the backup…");
      try {
        backup.data = await readBase64(file);
        const r = await api("/api/backup/restore", { method: "POST", body: JSON.stringify({ passphrase: $("#restore-pass").value, data: backup.data }) });
        const b = r.backup;
        const made = b.created_at ? window.FleetdeckDates.dateTime(b.created_at) : "an unknown date";
        $("#restore-summary").textContent = `Made ${made}. Login: ${b.username || "none"}. ${b.machines} machine${b.machines === 1 ? "" : "s"} in the config` +
          `${b.history ? ", with job history" : ""}. ${b.files.length} file${b.files.length === 1 ? "" : "s"}.`;
        $("#restore-preview").hidden = false;
        $("#restore-check").hidden = true;
        $("#restore-go").hidden = false;
        say("restore-msg", "");
      } catch (e) {
        backup.data = null;
        say("restore-msg", e.message, true);
      }
    };

    $("#restore-go").onclick = async () => {
      if (!backup.data || !$("#restore-ack").checked) return;
      $("#restore-go").disabled = true;
      say("restore-msg", "Restoring…");
      try {
        const r = await api("/api/backup/restore", { method: "POST", body: JSON.stringify({ passphrase: $("#restore-pass").value, data: backup.data, confirm: true }) });
        if (!r.restarting) return say("restore-msg", "Restored. Restart the container to use it.");
        say("restore-msg", "Restored. Restarting with it; this page reloads when it's back (log in with the backup's login).");
        await new Promise((ok) => setTimeout(ok, 1500));
        for (let i = 0; i < 60; i++) {
          // Any answer means it is back; 401 if the restored login differs from the one in this browser.
          try { await fetch("/api/schedule"); break; } catch { await new Promise((ok) => setTimeout(ok, 1000)); }
        }
        location.reload();
      } catch (e) {
        $("#restore-go").disabled = false;
        say("restore-msg", `Could not restore: ${e.message}`, true);
      }
    };

  }
  window.FleetdeckTools = Object.freeze({ bindBackup, testNotification });
})();
