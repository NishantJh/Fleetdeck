"use strict";

// Restore test preview dialog. Read-only: it shows what a test restore would do and has no Run button yet.
window.FleetdeckRestoreTest = (() => {
  const ui = window.FleetdeckUI;
  const make = (tag, props = {}, ...kids) => {
    const el = Object.assign(document.createElement(tag), props);
    el.append(...kids);
    return el;
  };
  const gb = (n) => (n >= 1024 ** 4 ? `${(n / 1024 ** 4).toFixed(1)} TB` : `${(n / 1024 ** 3).toFixed(1)} GB`);
  const list = (items) => make("ul", {}, ...items.map((x) => make("li", {}, ...(Array.isArray(x) ? x : [x]))));
  const section = (title, ...kids) => [make("h4", {}, title), ...kids];

  function render(body, data, id, name, reload) {
    body.replaceChildren();
    const verdict = make("div", { className: `rt-verdict ${data.can_run ? "ok" : "bad"}` },
      data.can_run ? "A test restore could run" : "A test restore can't run yet");
    body.append(verdict);
    if (data.blockers.length) body.append(list(data.blockers));
    if (data.notes.length) body.append(...section("Notes", list(data.notes)));
    if (data.backup) {
      const b = data.backup;
      const bits = [b.storage, b.size_bytes ? gb(b.size_bytes) : null, b.verified === true ? "verified" : b.verified === false ? "failed verification" : null].filter(Boolean);
      body.append(...section("Backup it would use", make("p", {}, `${window.FleetdeckDates.dateTime(b.when)} (${bits.join(", ")})`)));
    }
    if (data.storages.length) {
      const select = make("select", { ariaLabel: "Restore to storage" },
        ...data.storages.map((s) => make("option", { value: s.name, selected: s.name === data.storage },
          `${s.name} · ${gb(s.free_bytes)} free${s.fits ? "" : ` · ${s.reason}`}`)));
      select.onchange = () => reload(select.value);
      body.append(...section("Restore the copy to", select));
    }
    if (data.disks.length) {
      body.append(...section(`The copy would have (${gb(data.disk_total_bytes)} of disk, ${Math.round(data.memory_bytes / 1024 ** 2)} MB RAM)`,
        list(data.disks.map((d) => [make("span", { className: "rt-key" }, d.key), ` ${d.size_bytes ? gb(d.size_bytes) : "unknown size"}`]))));
    }
    if (data.dropped.length) {
      body.append(...section("Left out of the copy",
        list(data.dropped.map((d) => [make("span", { className: "rt-key" }, d.key), `: ${d.reason}`]))));
    }
    if (data.cant_tell.length) {
      body.append(...section("Would show \u201Ccan't tell\u201D, not fail, for", list(data.cant_tell)));
    }
  }

  async function open(id, name) {
    const body = make("div", { className: "rt-body" }, make("p", { className: "muted" }, "Reading the backup\u2026"));
    const close = make("button", { value: "ok", className: "primary" }, "Close");
    const form = make("form", { method: "dialog" },
      make("h3", {}, `Restore test: ${name}`),
      make("p", { className: "muted" }, "Preview only. Nothing is restored, started or changed on Proxmox, and nothing is saved."),
      body, make("menu", {}, close));
    const dialog = make("dialog", { className: "ui-dialog restore-test" }, form);
    const opener = document.activeElement;
    document.body.append(dialog);
    dialog.addEventListener("close", () => { dialog.remove(); if (opener?.isConnected) opener.focus({ preventScroll: true }); }, { once: true });
    dialog.showModal();
    let seq = 0;
    const load = async (storage) => {
      const mine = ++seq;
      try {
        const q = storage ? `?storage=${encodeURIComponent(storage)}` : "";
        const res = await ui.check(await fetch(`/api/targets/${encodeURIComponent(id)}/restore-test${q}`));
        const data = await res.json();
        if (mine === seq) render(body, data, id, name, load);
      } catch (e) {
        if (mine === seq) body.replaceChildren(make("p", {}, e.message));
      }
    };
    load();
  }

  return Object.freeze({ open });
})();
