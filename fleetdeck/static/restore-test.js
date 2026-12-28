"use strict";

// Restore test dialog: what a test would do, the Run button, live progress and the result.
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

  const STEPS = [
    ["prepare", "Pick an unused ID"],
    ["restore", "Restore the copy"],
    ["isolate", "Cut it off: no network, no live folders"],
    ["boot", "Start the copy"],
    ["check", "Check that it answers"],
    ["cleanup", "Delete the copy"],
  ];
  const active = (job) => job.status === "queued" || job.status === "running";
  const since = (from, to) => {
    const s = Math.max(0, Math.round(((to ? new Date(to) : new Date()) - new Date(from)) / 1000));
    return s < 60 ? `${s} s` : `${Math.floor(s / 60)} min ${s % 60} s`;
  };

  // The verdict of a finished test, in the same words everywhere.
  function verdict(job) {
    const t = job.test;
    if (t.result === "pass") return { state: "ok", title: "Passed: this backup restores and boots" };
    if (t.result === "partial") return { state: "warn", title: "Restored and started, but not checked inside" };
    return { state: "bad", title: "Failed" };
  }

  function stepState(job, key, i) {
    const t = job.test;
    if (key === "cleanup" && t.cleanup) return t.cleanup === "done" ? "done" : "failed";
    const at = STEPS.findIndex(([k]) => k === (t.failed_step || t.step));
    if (key === "cleanup") return job.status === "running" && t.step === "cleanup" ? "now" : "todo";
    if (t.failed_step) return i < at ? "done" : i === at ? "failed" : "todo";
    if (t.result) return "done";
    return i < at ? "done" : i === at && job.status === "running" ? "now" : "todo";
  }

  function renderJob(body, job) {
    const t = job.test;
    const rows = STEPS.map(([key, label], i) => {
      const mark = stepState(job, key, i);
      const icon = mark === "now" ? make("span", { className: "spin", ariaHidden: "true" })
        : make("span", { className: "rt-mark", ariaHidden: "true" }, { done: "\u2713", failed: "\u2715", todo: "\u25CB" }[mark]);
      return make("li", { className: `rt-step ${mark}` }, icon, make("span", {}, label),
        make("span", { className: "rt-sr" }, ` (${{ done: "done", now: "in progress", failed: "failed", todo: "not done" }[mark]})`));
    });
    const out = make("pre", { className: "rt-log", tabIndex: 0, ariaLabel: "Test output" }, job.log.slice(-200).join("\n"));
    body.replaceChildren(
      make("p", { className: "muted" }, t.copy_id ? `Test copy: ID ${t.copy_id} on ${t.storage}` : `Restoring to ${t.storage}`),
      make("ul", { className: "rt-steps" }, ...rows),
      ...(job.log.length ? [make("h4", {}, "Output"), out] : []));
    out.scrollTop = out.scrollHeight;
  }

  // The one line that says where the check stands: running, finished or failed.
  function setStatus(status, state, title, detail, ...extra) {
    status.className = `rt-verdict ${state}`;
    status.replaceChildren(
      ...(state === "busy" ? [make("span", { className: "spin", ariaHidden: "true" })] : []),
      make("div", {}, make("div", {}, title), make("div", { className: "rt-detail" }, detail)),
      ...extra);
  }

  async function open(id, name) {
    const status = make("div", { role: "status" });
    const body = make("div", { className: "rt-body" });
    const intro = make("p", { className: "muted" });
    const run = make("button", { type: "button", className: "primary", hidden: true }, "Run restore test");
    const back = make("button", { type: "button", hidden: true }, "Check again");
    const close = make("button", { value: "ok" }, "Close");
    const form = make("form", { method: "dialog" },
      make("h3", {}, `Restore test: ${name}`), intro, status, body, make("menu", {}, back, close, run));
    const dialog = make("dialog", { className: "ui-dialog restore-test" }, form);
    const opener = document.activeElement;
    document.body.append(dialog);
    let seq = 0, timer, storage = null;
    dialog.addEventListener("close", () => {
      seq++;
      clearInterval(timer);
      clearTimeout(timer);
      dialog.remove();
      if (opener?.isConnected) opener.focus({ preventScroll: true });
    }, { once: true });
    dialog.showModal();

    const get = async (url, opts) => (await ui.check(await fetch(url, opts))).json();

    // Follows one test job until it ends. Closing the window does not stop the test.
    const watch = async (jobId) => {
      const mine = ++seq;
      clearInterval(timer);
      clearTimeout(timer);
      run.hidden = back.hidden = true;
      body.removeAttribute("aria-busy");
      intro.textContent = "A copy of the backup is restored, started, checked and deleted. The live guest is not touched. You can close this window: the test goes on, and you can reopen it here or from Activity.";
      const lines = [];
      const tick = async () => {
        let job;
        try {
          job = await get(`/api/jobs/${encodeURIComponent(jobId)}?since=${lines.length}`);
        } catch (e) {
          if (mine !== seq) return;
          setStatus(status, "bad", "Can't reach Fleetdeck", `${e.message.replace(/\.$/, "")}. Trying again. The test goes on without this window.`);
          timer = setTimeout(tick, 3000);
          return;
        }
        if (mine !== seq) return;
        lines.push(...job.log);
        job.log = lines;
        const t = job.test;
        const step = STEPS.find(([key]) => key === t.step);
        if (active(job)) {
          setStatus(status, "busy", job.status === "queued" ? "Waiting to start\u2026" : "Restore test running\u2026",
            job.status === "queued" ? "Other jobs are ahead of it." : `${step?.[1] || "Working"} \u00B7 ${since(job.started_at)}`);
        } else {
          const v = verdict(job);
          const detail = [t.result_note || job.error, t.cleanup_note || "Check the node for a leftover test copy."]
            .filter(Boolean).map((x) => x.replace(/\.$/, "")).join(". ");
          setStatus(status, t.cleanup === "done" ? v.state : "bad",
            t.cleanup === "failed" ? `${v.title}. The copy was NOT deleted` : v.title,
            `${detail}. ${window.FleetdeckDates.dateTime(job.finished_at)}, took ${since(job.started_at, job.finished_at)}.`);
          back.hidden = false;
          back.textContent = "Test again";
        }
        renderJob(body, job);
        if (active(job)) timer = setTimeout(tick, 1000);
        else window.dispatchEvent(new Event("fleetdeck:refresh"));
      };
      await tick();
    };

    const lastJob = async () => (await get("/api/jobs?limit=500")).find((j) => j.action === "restore-test" && j.target_id === id);

    const load = async () => {
      const mine = ++seq;
      clearInterval(timer);
      clearTimeout(timer);
      run.hidden = back.hidden = true;
      intro.textContent = "First Fleetdeck reads the newest backup and checks that there is room. Nothing is restored until you press Run restore test.";
      const elapsed = make("span", { ariaHidden: "true" });
      const started = Date.now();
      timer = setInterval(() => { elapsed.textContent = ` ${Math.round((Date.now() - started) / 1000)} s`; }, 1000);
      setStatus(status, "busy", "Checking the backup\u2026", "Reading from Proxmox. No restore is running.", elapsed);
      body.setAttribute("aria-busy", "true");
      let data, last, error;
      try {
        const q = storage ? `?storage=${encodeURIComponent(storage)}` : "";
        [data, last] = await Promise.all([get(`/api/targets/${encodeURIComponent(id)}/restore-test${q}`), lastJob()]);
      } catch (e) {
        error = e;
      }
      if (mine !== seq) return;
      clearInterval(timer);
      body.removeAttribute("aria-busy");
      if (error) {
        body.replaceChildren();
        const retry = make("button", { type: "button", onclick: load }, "Try again");
        setStatus(status, "bad", "Check failed", `${error.message.replace(/\.$/, "")}. No restore was run.`, retry);
        return;
      }
      setStatus(status, data.can_run ? "ok" : "bad",
        data.can_run ? "Ready: a restore test can run" : "A restore test can't run yet",
        "Nothing has been restored.");
      render(body, data, id, name, (next) => { storage = next; load(); });
      if (last) {
        const v = verdict(last);
        const show = make("button", { type: "button", className: "small", onclick: () => watch(last.id) }, "Show");
        body.prepend(make("p", { className: "rt-last" },
          `Last test, ${window.FleetdeckDates.dateTime(last.finished_at || last.created_at)}: ${v.title} `, show));
      }
      run.hidden = !data.can_run;
      storage = data.storage;
    };

    run.onclick = async () => {
      run.disabled = true;
      try {
        const res = await get(`/api/targets/${encodeURIComponent(id)}/restore-test`, {
          method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ storage }),
        });
        window.dispatchEvent(new Event("fleetdeck:refresh"));
        await watch(res.job.id);
      } catch (e) {
        setStatus(status, "bad", "The test did not start", `${e.message.replace(/\.$/, "")}. Nothing was restored.`);
      } finally {
        run.disabled = false;
      }
    };
    back.onclick = load;

    setStatus(status, "busy", "Opening\u2026", "Looking for a test that is already running.");
    let running;
    try {
      running = await lastJob();
    } catch {
      running = null;  // the check below reports what is wrong
    }
    if (!dialog.isConnected) return;
    if (running && active(running)) await watch(running.id);
    else await load();
  }

  return Object.freeze({ open });
})();
