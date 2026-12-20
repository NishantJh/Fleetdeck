"use strict";

// The Services tab. Read-only catalogue from /api/services; the only write is hide/unhide.
const SERVICE_CATEGORY_ORDER = [
  "Media",
  "Home automation",
  "Network",
  "Storage & backup",
  "Monitoring",
  "Security & identity",
  "Development",
  "Productivity",
  "Tools",
  "Virtualization",
  "Other",
  "Support",
];

function servicesEnabled() {
  return !!(state.services && state.services.enabled);
}

let serviceSearchReady = false;
// Icon slugs whose image already loaded in this page. Re-renders while a check runs replace the card
// markup; keeping the loaded state on the new tile avoids the letter -> icon flicker every poll.
const loadedIcons = new Set();

function serviceMatches(service) {
  if (service.hidden && !state.showHiddenServices) return false;
  if (!service.ui && !service.hidden && !state.showSupportServices) return false;
  const query = (state.serviceQuery || "").trim().toLowerCase();
  if (!query) return true;
  return [service.name, service.machine, service.stack, service.image, service.category]
    .some((value) => (value || "").toLowerCase().includes(query));
}

const CATEGORY_ICONS = {
  "Media": '<path d="M5 4h14v16H5z"/><path d="m10 9 5 3-5 3z"/>',
  "Home automation": '<path d="M3 11 12 3l9 8"/><path d="M5 10v10h14V10"/>',
  "Network": '<circle cx="12" cy="12" r="9"/><path d="M3 12h18M12 3a14 14 0 0 1 0 18M12 3a14 14 0 0 0 0 18"/>',
  "Storage & backup": '<ellipse cx="12" cy="6" rx="8" ry="3"/><path d="M4 6v6c0 1.7 3.6 3 8 3s8-1.3 8-3V6M4 12v6c0 1.7 3.6 3 8 3s8-1.3 8-3v-6"/>',
  "Monitoring": '<path d="M3 12h4l3-8 4 16 3-8h4"/>',
  "Security & identity": '<path d="M12 3 4 6v6c0 5 3.5 8 8 9 4.5-1 8-4 8-9V6z"/>',
  "Development": '<path d="m8 8-5 4 5 4M16 8l5 4-5 4M14 5l-4 14"/>',
  "Productivity": '<rect x="4" y="3" width="16" height="18" rx="2"/><path d="M8 8h8M8 12h8M8 16h5"/>',
  "Tools": '<path d="M14 6a4 4 0 0 0-5 5L3 17l4 4 6-6a4 4 0 0 0 5-5l-3 3-3-1-1-3z"/>',
  "Virtualization": '<rect x="3" y="4" width="18" height="6" rx="1"/><rect x="3" y="14" width="18" height="6" rx="1"/>',
};
const CATEGORY_DEFAULT_ICON = '<rect x="4" y="4" width="16" height="16" rx="3"/>';

function categoryIcon(name) {
  return `<svg class="cat-icon" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">${CATEGORY_ICONS[name] || CATEGORY_DEFAULT_ICON}</svg>`;
}

function tileHue(name) {
  let h = 0;
  for (const ch of name || "?") h = (h * 31 + ch.charCodeAt(0)) % 12;
  return h; // a class, not an inline style: the page's CSP forbids style attributes
}

const CHEVRON = '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="m6 9 6 6 6-6"/></svg>';

function isDown(service) {
  // Services-only machines report a state too, so they get the same LED.
  return !!service.state && !["running", "restarting"].includes(service.state);
}

// Groups the user collapsed, kept across reloads (homepage-style collapsible sections).
const COLLAPSED_GROUPS_KEY = "collapsedServiceGroups";
let collapsedServiceGroups = null;
function collapsedGroups() {
  if (collapsedServiceGroups === null) {
    const saved = remember.get(COLLAPSED_GROUPS_KEY);
    collapsedServiceGroups = new Set(Array.isArray(saved) ? saved.filter((name) => typeof name === "string") : []);
  }
  return collapsedServiceGroups;
}

function serviceState(service, down) {
  // Only states worth showing: a running service is the normal case and the dot already says so.
  if (down) return ["Stopped", "bad"];
  if (service.update) return ["Update", "acc"];
  return null;
}

function formatUptime(value) {
  if (value === null || value === undefined) return null;
  return `${Number(value).toFixed(1).replace(/\.0$/, "")}%`;
}

// Compact uptime chip on a card (only when services.availability is on). A button, not a link: it opens the dialog.
function availabilityChip(service) {
  const info = service.availability;
  if (!info) return "";
  const state = ["up", "down"].includes(info.state) ? info.state : "unknown";
  const pct = formatUptime(info.uptime_24h);
  const text = pct ?? (state === "up" ? "Up" : state === "down" ? "Down" : "No data");
  const day = formatUptime(info.uptime_7d);
  const last = state === "up" ? "last probe up" : state === "down" ? "last probe down" : "not probed yet";
  const range = [pct !== null ? `${pct} over 24 h` : "no probes in 24 h", day !== null ? `${day} over 7 days` : null]
    .filter(Boolean).join(", ");
  const title = `Availability: ${last}${range ? ` · ${range}` : ""}. Open history.`;
  const label = `Availability history for ${service.name}: ${pct !== null ? `${pct} over the last 24 hours` : text}`;
  return `<button type="button" class="svc-avail is-${state}" data-service-availability="${esc(service.id)}" data-service-name="${esc(service.name)}" title="${esc(title)}" aria-label="${esc(label)}"><i aria-hidden="true"></i><span>${esc(text)}</span></button>`;
}

function serviceCard(service) {
  const links = service.links || [];
  const primary = links[0];
  const letter = (service.name || "?").slice(0, 1).toUpperCase();
  const down = isDown(service);
  // The LED carries the state: green when running, red otherwise. Manual/static cards have no state, so no LED.
  const status = service.state
    ? `<span class="svc-status ${down ? "down" : "up"}" title="${esc(service.state)}"></span>`
    : "";
  const stateInfo = serviceState(service, down);
  // Do not name this `state`: it would shadow the page state object used below for edit mode.
  const stateBadge = stateInfo
    ? `<span class="svc-state ${stateInfo[1]}" title="${esc(service.state || "")}">${stateInfo[0]}</span>`
    : "";
  const secondary = links.slice(1);
  // Secondary links (another proxy route, published ports) live behind one icon, so the card has no chip text.
  const extras = secondary.length
    ? `<details class="svc-more" title="${secondary.length} more link${secondary.length === 1 ? "" : "s"}"><summary aria-label="More links for ${esc(service.name)}">⋮</summary><div class="svc-more-list">${secondary
        .map((link) => `<a href="${esc(link.url)}" target="_blank" rel="noopener noreferrer" title="${esc(link.url)}">${esc(link.label || link.kind)}</a>`)
        .join("")}</div></details>`
    : "";
  const iconLoaded = !!service.icon && loadedIcons.has(service.icon);
  const icon = `<span class="svc-icon hue-${tileHue(service.name)}${iconLoaded ? " has-img" : ""}" aria-hidden="true">${service.icon ? `<img src="/api/icons/${encodeURIComponent(service.icon)}" alt="" loading="lazy" data-svc-icon data-icon-slug="${esc(service.icon)}">` : ""}<span class="svc-letter">${esc(letter)}</span>${status}</span>`;
  // A description only when one is configured (fleetdeck.description / services.descriptions); no machine or port.
  const sub = service.description ? `<span class="svc-sub"><span class="svc-where">${esc(service.description)}</span></span>` : "";
  const listed = service.link_only && !service.manual ? " · listed only (never updated, checked or backed up here)" : "";
  const heading = primary ? `${service.name} — ${primary.url}${listed}` : `${service.name}${listed}`;
  const inner = `${icon}<span class="svc-text"><span class="svc-name">${esc(service.name)}</span>${sub}</span>${stateBadge ? `<span class="svc-aside">${stateBadge}</span>` : ""}`;
  const main = primary
    ? `<a class="svc-main" href="${esc(primary.url)}" target="_blank" rel="noopener noreferrer" title="${esc(heading)}">${inner}</a>`
    : `<div class="svc-main no-link" title="Add a fleetdeck.url label or a services.links entry">${inner}</div>`;
  const current = service.category || "Other";
  const categories = SERVICE_CATEGORY_ORDER.includes(current) ? SERVICE_CATEGORY_ORDER : [...SERVICE_CATEGORY_ORDER, current];
  const move = `<select class="svc-move" data-move-service="${esc(service.id)}" aria-label="Group for ${esc(service.name)}" title="Move this service to another group. Support hides it until Show support containers is on.">
    ${["", ...categories].map((name) => `<option value="${esc(name)}"${name === current ? " selected" : ""}>${esc(name || "Automatic (from the app)")}</option>`).join("")}
  </select>`;
  const action = service.manual
    ? `<button class="svc-act" data-remove-link="${esc(service.id.split("|")[1])}">Remove</button>`
    : service.hidden
      ? `<button class="svc-act" data-unhide-service="${esc(service.id)}">Unhide</button>`
      : `<button class="svc-act" data-hide-service="${esc(service.id)}">Hide</button>`;
  // Editing tools only exist in edit mode: a normal card is just the icon, name, description and LED.
  const editing = !!state.serviceEditing;
  const urlOpen = editing && state.serviceUrlFor === service.id;
  const link = editing
    ? `<button class="svc-act" data-set-service-url="${esc(service.id)}" title="Set the URL this card opens (stored in Fleetdeck, not on the machine)">Link</button>`
    : "";
  const foot = editing
    ? `<div class="svc-foot"><span class="svc-actions">${move}${link}${action}</span></div>${urlOpen ? `<form class="svc-url-form" data-service-url-form data-service-id="${esc(service.id)}">
        <input name="url" type="url" maxlength="2048" value="${esc(service.configured_url || "")}" placeholder="${esc(primary?.url || "https://…")}" aria-label="URL for ${esc(service.name)}">
        <button class="small primary" type="submit">Save</button>
        ${service.configured_url ? `<button class="small" type="button" data-clear-service-url="${esc(service.id)}">Clear</button>` : ""}
        <button class="small" type="button" data-cancel-service-url>Cancel</button>
      </form>` : ""}`
    : "";
  const avail = availabilityChip(service);
  return `<article class="svc${service.hidden ? " is-hidden-service" : ""}${down ? " is-stopped" : ""}${editing ? " is-editing" : ""}${secondary.length ? " has-more" : ""}" data-service-id="${esc(service.id)}">
    ${main}${avail}${extras}${foot}
  </article>`;
}

let availabilityRequest = 0;

function availabilityMarkup(data) {
  const state = ["up", "down"].includes(data.state) ? data.state : "unknown";
  const stateLabel = state === "up" ? "Up" : state === "down" ? "Down" : "No probes yet";
  const pct24 = formatUptime(data.uptime_24h);
  const pct7 = formatUptime(data.uptime_7d);
  const probes = (count) => `${count} probe${count === 1 ? "" : "s"}`;
  const lastBits = [];
  if (data.last_checked_at) lastBits.push(`Last probe ${ago(data.last_checked_at)}`);
  if (state === "up" && data.last_latency_ms !== null && data.last_latency_ms !== undefined) lastBits.push(`${data.last_latency_ms} ms`);
  if (state === "down" && data.last_error) lastBits.push(data.last_error);
  const last = data.last_checked_at
    ? `<span class="muted">${esc(lastBits.join(" · "))}</span>`
    : `<span class="muted">Not probed yet</span>`;
  const buckets = (data.buckets || []).slice(-24);
  const bars = buckets.map((bucket) => {
    const bucketState = ["up", "down", "partial"].includes(bucket.state) ? bucket.state : "empty";
    const start = new Date(bucket.start);
    const end = new Date(start.getTime() + 3600000);
    const time = (date) => date.toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" });
    const range = `${time(start)}–${time(end)}`;
    const detail = bucket.total ? `${bucket.up} of ${bucket.total} probe${bucket.total === 1 ? "" : "s"} up` : "no probes";
    return `<span class="avail-bar is-${bucketState}" title="${esc(`${range}: ${detail}`)}"></span>`;
  }).join("");
  const chart = buckets.length
    ? `<div class="avail-chart">
        <div class="avail-bars" role="img" aria-label="Hourly availability for the last 24 hours. Each bar is one hour.">${bars}</div>
        <div class="avail-axis"><span>24 h ago</span><span>Now</span></div>
      </div>
      <div class="avail-legend"><span><i class="is-up"></i>Up</span><span><i class="is-partial"></i>Mixed</span><span><i class="is-down"></i>Down</span><span><i class="is-empty"></i>No data</span></div>`
    : "";
  const url = data.url
    ? `<p class="avail-url"><code>${esc(data.url)}</code></p>`
    : `<p class="muted">This card has no http(s) link to probe yet.</p>`;
  const off = data.enabled
    ? ""
    : `<p class="avail-off">Availability probes are off. Set <code>services.availability.enabled: true</code> in <code>config.yaml</code> and restart Fleetdeck to collect them.</p>`;
  const empty = !data.last_checked_at && !data.samples_7d
    ? `<p class="muted avail-notes">No probes yet. The first probe runs shortly after start-up; the chart fills in as results arrive.</p>`
    : "";
  const since = data.since ? `<p class="muted avail-notes">History since ${esc(new Date(data.since).toLocaleString())}.</p>` : "";
  return `${url}${off}
    <div class="avail-top"><span class="avail-pill is-${state}"><i aria-hidden="true"></i>${stateLabel}</span>${last}</div>
    <div class="avail-stats">
      <div class="avail-stat"><b>${pct24 ?? "—"}</b><span>Last 24 hours</span><small>${probes(data.samples_24h || 0)}</small></div>
      <div class="avail-stat"><b>${pct7 ?? "—"}</b><span>Last 7 days</span><small>${probes(data.samples_7d || 0)}</small></div>
    </div>
    ${chart}${empty}${since}
    <p class="muted avail-notes">Probes run every ${esc(every(data.interval))} with a ${esc(data.timeout)} s timeout and are kept for ${esc(data.keep_days)} days. 2xx, 3xx and login walls (401/403) count as up. Display-only: no alerts, restarts or updates.</p>`;
}

function openAvailabilityDialog(serviceId, serviceName) {
  const dlg = $("#availability-dialog");
  const title = $("#availability-title");
  const body = $("#availability-body");
  if (!dlg || !title || !body) return;
  const request = String(++availabilityRequest);
  dlg.dataset.request = request;
  title.textContent = serviceName ? `Availability · ${serviceName}` : "Availability";
  body.innerHTML = `<p class="muted" role="status">Loading availability…</p>`;
  if (!dlg.open) dlg.showModal();
  api(`/api/services/availability?service_id=${encodeURIComponent(serviceId)}`)
    .then((data) => {
      if (dlg.dataset.request !== request) return;
      body.innerHTML = availabilityMarkup(data);
    })
    .catch((error) => {
      if (dlg.dataset.request !== request) return;
      body.innerHTML = `<p class="bad" role="alert">${esc(error.message)}</p>`;
    });
}

// A missing icon falls back to the letter tile (no inline handlers: CSP).
document.addEventListener("error", (event) => {
  const img = event.target;
  if (!img.matches?.("img[data-svc-icon]")) return;
  if (img.dataset.iconSlug) loadedIcons.delete(img.dataset.iconSlug);
  img.closest(".svc-icon")?.classList.remove("has-img");
  img.remove();
}, true);
document.addEventListener("load", (event) => {
  const img = event.target;
  if (!img.matches?.("img[data-svc-icon]")) return;
  if (img.dataset.iconSlug) loadedIcons.add(img.dataset.iconSlug);
  img.closest(".svc-icon")?.classList.add("has-img");
}, true);

function renderServices() {
  const el = $("#services");
  if (!servicesEnabled()) {
    el.hidden = true;
    return;
  }
  const all = state.services.services || [];
  if (state.view === "services" && !state.sourceScanStarted && (state.services.sources || []).some((x) => !x.scanned)) {
    state.sourceScanStarted = true; // once per page load; the button scans again
    serviceCall("/api/services/scan", { method: "POST" });
  }
  const shown = all.filter(serviceMatches);
  const hidden = all.filter((service) => service.hidden).length;
  const support = all.filter((service) => !service.ui && !service.hidden).length;
  const query = (state.serviceQuery || "").trim();
  const groups = {};
  for (const service of shown) (groups[service.category] ||= []).push(service);
  const order = SERVICE_CATEGORY_ORDER.concat(Object.keys(groups).filter((name) => !SERVICE_CATEGORY_ORDER.includes(name)));
  const present = order.filter((name) => groups[name]?.length);
  const chips = present.length > 1
    ? `<div class="service-chips" role="group" aria-label="Groups"><button class="chip-btn" data-service-cat="" aria-pressed="${!state.serviceCat}">All</button>${present.map((name) => `<button class="chip-btn" data-service-cat="${esc(name)}" aria-pressed="${state.serviceCat === name}">${esc(name)}</button>`).join("")}</div>`
    : "";
  const visible = state.serviceCat ? present.filter((name) => name === state.serviceCat) : present;
  const collapsed = collapsedGroups();
  const sections = visible.map((name) => {
    const items = groups[name];
    const down = items.filter(isDown).length;
    const isCollapsed = collapsed.has(name);
    return `<section class="svc-group${isCollapsed ? " is-collapsed" : ""}">
      <h2><button class="svc-collapse" data-toggle-svc-group="${esc(name)}" aria-expanded="${!isCollapsed}" aria-label="${isCollapsed ? "Expand" : "Collapse"} ${esc(name)}" title="${isCollapsed ? "Expand" : "Collapse"} this group">${CHEVRON}</button>${categoryIcon(name)}<span>${esc(name)}</span><span class="svc-count">${items.length}</span>${down ? `<span class="svc-count down">${down} down</span>` : ""}</h2>
      <div class="svc-grid">${items.map(serviceCard).join("")}</div>
    </section>`;
  }).join("");
  const empty = query
    ? `<div class="empty"><h3>No services match “${esc(query)}”</h3><p class="muted">Clear the search to show all services.</p><button class="small" data-clear-service-search>Clear search</button></div>`
    : support
      ? `<div class="empty"><h3>No services with a UI found</h3><p class="muted">${support} support container${support === 1 ? " is" : "s are"} hidden. Show them if one has a UI, or add a <code>fleetdeck.url</code> label.</p><button class="small" data-toggle-support-services>Show support containers (${support})</button></div>`
      : `<div class="empty"><h3>No services yet</h3><p class="muted">Run a container check to discover services, add a services-only source in the config, or use Add service link or Add machine for services.</p></div>`;
  const checked = state.services.checked_at ? `Last scan ${ago(state.services.checked_at)}` : "No Docker scan yet";
  const sources = state.services.sources || [];
  const failed = sources.filter((source) => source.error);
  const sourceNote = failed.length ? `<p class="muted service-source-error">${failed.map((source) => `${esc(source.name)}: ${esc(source.error)}`).join(" · ")}</p>` : "";
  const keepForm = state.serviceAdding ? el.querySelector("form[data-add-link-form]") : null;
  const form = state.serviceAdding ? `<form class="service-add" data-add-link-form autocomplete="off">
      <input name="name" placeholder="Name" required maxlength="80" aria-label="Name">
      <input name="url" type="url" placeholder="https://router.lan or http://192.168.1.1:8080" required maxlength="2048" aria-label="Address">
      <input name="category" placeholder="Group (e.g. Network)" maxlength="40" list="service-groups" aria-label="Group">
      <input name="machine" placeholder="Machine (optional)" maxlength="80" aria-label="Machine">
      <datalist id="service-groups">${SERVICE_CATEGORY_ORDER.map((name) => `<option value="${esc(name)}">`).join("")}</datalist>
      <button class="small primary" type="submit">Add</button><button class="small" type="button" data-add-link-cancel>Cancel</button>
    </form>` : "";
  const live = all.filter((x) => !x.hidden);
  const running = live.filter((x) => x.state === "running").length;
  const down = live.filter(isDown).length;
  const updates = live.filter((x) => x.update).length;
  const machines = new Set(live.map((x) => x.machine).filter(Boolean)).size;
  const markup = `<div class="svc-hero">
      <label class="svc-search"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" aria-hidden="true"><circle cx="11" cy="11" r="7"/><path d="m20 20-3.5-3.5"/></svg>
      <input id="service-search" name="fleetdeck-service-filter" type="search" placeholder="Search services, machines, images" value="${esc(state.serviceQuery || "")}" autocomplete="off" autocapitalize="off" spellcheck="false"${document.activeElement?.id === "service-search" ? "" : " readonly"} data-1p-ignore="true" data-lpignore="true" data-form-type="other" aria-label="Search services"><kbd>/</kbd></label>
      <div class="svc-summary"><span><i class="ok"></i>${running} running</span>${down ? `<span><i class="bad"></i>${down} stopped</span>` : ""}${updates ? `<span><i class="acc"></i>${updates} updates</span>` : ""}<span>${machines} machine${machines === 1 ? "" : "s"}</span><span class="muted">${esc(checked)}</span></div>
    </div>
    <div class="services-toolbar">${chips}<span class="svc-tools">
      ${query ? `<button class="small" data-clear-service-search>Clear search</button>` : ""}
      <button class="small${state.serviceEditing ? " primary" : ""}" data-toggle-service-edit aria-pressed="${!!state.serviceEditing}" title="Show the group picker and the hide/remove buttons on each card">${state.serviceEditing ? "Done editing" : "Edit"}</button>
      <button class="small" data-add-link title="Add one clickable card for an address, such as a router. Nothing is discovered or monitored.">Add service link</button>
      <a class="button small" href="/settings#services" title="Add another machine, such as a NAS, so its containers are discovered automatically (list only).">Add machine</a>
      ${sources.length ? `<button class="small" data-scan-sources title="Read the container list of ${sources.length} other machine(s). Read-only.">Scan other machines</button>` : ""}
      <button class="small" data-refresh-services title="Read the last Docker scan again; run Check container updates to refresh it">Reload</button>
      ${hidden ? `<button class="small" data-toggle-hidden-services aria-pressed="${state.showHiddenServices}">${state.showHiddenServices ? "Hide hidden" : `Hidden (${hidden})`}</button>` : ""}
      ${support ? `<button class="small" data-toggle-support-services aria-pressed="${state.showSupportServices}">${state.showSupportServices ? "Hide support" : `Support (${support})`}</button>` : ""}
    </span></div>${form}${sourceNote}${sections ? `<div class="svc-board">${sections}</div>` : empty}`;
  if (keepForm) {
    // Polling re-renders must not rebuild the Add link form: keep the node and its focus.
    const active = keepForm.contains(document.activeElement) ? document.activeElement : null;
    const start = active?.selectionStart;
    const end = active?.selectionEnd;
    el.innerHTML = markup.replace(/<form class="service-add"[\s\S]*?<\/form>/, "<div data-form-slot></div>");
    el.querySelector("[data-form-slot]").replaceWith(keepForm);
    if (active) {
      active.focus();
      try { active.setSelectionRange(start, end); } catch { /* input type without a selection */ }
    }
  } else if (el.innerHTML !== markup) {
    el.innerHTML = markup;
  }
  const searchInput = $("#service-search");
  if (searchInput) searchInput.addEventListener("focus", () => searchInput.removeAttribute("readonly"), { once: true });
  if (!serviceSearchReady) {
    serviceSearchReady = true;
    state.serviceQuery = "";
    const input = $("#service-search");
    if (input) input.value = "";
  }
}

async function serviceCall(path, options) {
  try {
    state.services = await api(path, options);
    state.errors = {};
  } catch (error) {
    state.errors = { services: error.message };
  }
  render();
}

async function setServiceHidden(id, hidden) {
  try {
    await api("/api/services/hidden", { method: "POST", body: JSON.stringify({ service_ids: [id], hidden }) });
    await load();
  } catch (error) {
    state.errors = { services: error.message };
    render();
  }
}

// "/" jumps to the search box on the Services tab, unless you are typing somewhere.
document.addEventListener("keydown", (event) => {
  if (event.key !== "/" || state.view !== "services" || event.ctrlKey || event.metaKey || event.altKey) return;
  if (event.target.closest?.("input, textarea, select, [contenteditable]")) return;
  const input = $("#service-search");
  if (!input) return;
  event.preventDefault();
  input.removeAttribute("readonly");
  input.focus();
});

document.addEventListener("input", (event) => {
  if (event.target.id !== "service-search") return;
  state.serviceQuery = event.target.value;
  renderServices();
  const input = $("#service-search");
  if (input) {
    input.focus();
    input.setSelectionRange(input.value.length, input.value.length);
  }
});

document.addEventListener("change", (event) => {
  const select = event.target.closest?.("[data-move-service]");
  if (!select) return;
  serviceCall("/api/services/category", {
    method: "POST",
    body: JSON.stringify({ service_ids: [select.dataset.moveService], category: select.value }),
  });
});

document.addEventListener("submit", (event) => {
  if (event.target.matches("[data-service-url-form]")) {
    event.preventDefault();
    const data = Object.fromEntries(new FormData(event.target));
    const id = event.target.dataset.serviceId;
    state.serviceUrlFor = null;
    return serviceCall("/api/services/url", {
      method: "POST",
      body: JSON.stringify({ service_id: id, url: (data.url || "").trim() }),
    });
  }
  if (!event.target.matches("[data-add-link-form]")) return;
  event.preventDefault();
  const data = Object.fromEntries(new FormData(event.target));
  state.serviceAdding = false;
  serviceCall("/api/services/links", { method: "POST", body: JSON.stringify({ ...data, category: data.category || "Other" }) });
});

document.addEventListener("click", (event) => {
  const act = event.target.closest("[data-add-link],[data-add-link-cancel],[data-remove-link],[data-scan-sources],[data-toggle-dense],[data-service-cat],[data-toggle-svc-group],[data-toggle-service-edit],[data-set-service-url],[data-clear-service-url],[data-cancel-service-url]");
  if (act) {
    const d = act.dataset;
    if (d.addLink !== undefined || d.addLinkCancel !== undefined) {
      state.serviceAdding = d.addLink !== undefined;
      return renderServices();
    }
    if (d.removeLink) {
      if (!confirm("Remove this link card? Nothing on the machine changes.")) return;
      return serviceCall(`/api/services/links/${encodeURIComponent(d.removeLink)}`, { method: "DELETE" });
    }
    if (d.scanSources !== undefined) return serviceCall("/api/services/scan?force=true", { method: "POST" });
    if (d.toggleDense !== undefined) {
      state.serviceDense = !state.serviceDense;
      remember.set("serviceDense", state.serviceDense);
      return renderServices();
    }
    if (d.serviceCat !== undefined) {
      state.serviceCat = d.serviceCat;
      return renderServices();
    }
    if (d.toggleServiceEdit !== undefined) {
      state.serviceEditing = !state.serviceEditing;
      state.serviceUrlFor = null;
      return renderServices();
    }
    if (d.setServiceUrl !== undefined) {
      state.serviceUrlFor = state.serviceUrlFor === d.setServiceUrl ? null : d.setServiceUrl;
      return renderServices();
    }
    if (d.cancelServiceUrl !== undefined) {
      state.serviceUrlFor = null;
      return renderServices();
    }
    if (d.clearServiceUrl !== undefined) {
      state.serviceUrlFor = null;
      return serviceCall("/api/services/url", {
        method: "POST",
        body: JSON.stringify({ service_id: d.clearServiceUrl, url: "" }),
      });
    }
    if (d.toggleSvcGroup !== undefined) {
      const set = collapsedGroups();
      if (set.has(d.toggleSvcGroup)) set.delete(d.toggleSvcGroup);
      else set.add(d.toggleSvcGroup);
      remember.set(COLLAPSED_GROUPS_KEY, [...set]);
      return renderServices();
    }
  }
  const avail = event.target.closest("[data-service-availability]");
  if (avail) return openAvailabilityDialog(avail.dataset.serviceAvailability, avail.dataset.serviceName || "");
  const el = event.target.closest("[data-hide-service],[data-unhide-service],[data-toggle-hidden-services],[data-toggle-support-services],[data-refresh-services],[data-clear-service-search]");
  if (!el) return;
  if (el.dataset.clearServiceSearch !== undefined) {
    state.serviceQuery = "";
    render();
    $("#service-search")?.focus();
    return;
  }
  if (el.dataset.hideService) return setServiceHidden(el.dataset.hideService, true);
  if (el.dataset.unhideService) return setServiceHidden(el.dataset.unhideService, false);
  if (el.dataset.toggleHiddenServices !== undefined) {
    state.showHiddenServices = !state.showHiddenServices;
    remember.set("showHiddenServices", state.showHiddenServices);
    return render();
  }
  if (el.dataset.toggleSupportServices !== undefined) {
    state.showSupportServices = !state.showSupportServices;
    remember.set("showSupportServices", state.showSupportServices);
    return render();
  }
  if (el.dataset.refreshServices !== undefined) load(true);
});
