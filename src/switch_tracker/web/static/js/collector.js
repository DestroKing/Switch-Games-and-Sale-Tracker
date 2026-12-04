import { $, esc, num, relTime } from "./dom.js";
import { api } from "./api.js";

/** How many store tiles to show before the fold; failing/partial stores always stay visible. */
const COLLECTOR_PREVIEW = 8;
let collectorExpanded = false;
let collectorStores = [];

export function setCollectorStores(stores) {
  collectorStores = stores || [];
}

export function paintCollector() {
  const stores = collectorStores;
  const okCount = stores.filter((s) => s.status === "ok").length;
  const partialCount = stores.filter((s) => s.status === "partial").length;
  const failedCount = stores.filter((s) => s.status === "failed").length;
  const skippedCount = stores.filter((s) => s.status === "skipped").length;
  const unhealthyCount = stores.length - okCount;

  if (!stores.length) {
    $("collectorSub").textContent = "";
  } else if (unhealthyCount === 0) {
    $("collectorSub").textContent = `${stores.length} stores · all healthy`;
  } else {
    const parts = [
      okCount ? `${okCount} healthy` : "",
      partialCount ? `${partialCount} partial` : "",
      failedCount ? `${failedCount} failed` : "",
      skippedCount ? `${skippedCount} skipped` : "",
    ].filter(Boolean);
    $("collectorSub").textContent = parts.join(" · ");
  }

  // Failing stores FIRST. A dashboard sorted by database order buries the one
  // tile the user needs to act on somewhere in the middle of thirty-five.
  const rank = { failed: 0, skipped: 1, partial: 2, ok: 3 };
  const ordered = [...stores].sort(
    (a, b) => (rank[a.status] ?? 9) - (rank[b.status] ?? 9) || b.listings_found - a.listings_found
  );

  const previewCount = Math.max(COLLECTOR_PREVIEW, unhealthyCount);
  const shown = collectorExpanded ? ordered : ordered.slice(0, previewCount);

  // A healthy store is one line: glyph, name, count. Anything else earns a
  // second line carrying the status word, last good run time, and reason.
  $("strip").innerHTML = shown.map((s) => {
    const healthy = s.status === "ok";
    const lastGood = s.last_ok_at ? `last good: ${relTime(s.last_ok_at)}` : "never succeeded";
    const whyText = [s.status, lastGood, s.detail || ""].filter(Boolean).join(" · ");
    const why = healthy ? "" : `<span class="why" title="${esc(whyText)}">${esc(whyText)}</span>`;
    return `<div class="tile ${esc(s.status)}">
      <span class="status ${esc(s.status)}"><span class="visually-hidden">${esc(s.status)}</span></span>
      <span class="who" title="${esc(s.name)}">${esc(s.name)}</span>
      <span class="n">${num(s.listings_found)}</span>
      ${why}
    </div>`;
  }).join("") ||
    '<div class="empty"><b>Nothing collected yet</b>Press “Collect prices” to fill this in.</div>';

  const refocusToggle = document.activeElement?.id === "collectorToggle";
  const existingToggle = $("collectorToggle");
  if (existingToggle) existingToggle.remove();
  if (ordered.length > previewCount) {
    $("collectorBox").insertAdjacentHTML(
      "beforeend",
      `<button class="showall" id="collectorToggle" type="button" aria-expanded="${collectorExpanded}">` +
        (collectorExpanded ? "Show fewer" : `Show all ${ordered.length} stores`) +
        `</button>`
    );
    const toggle = $("collectorToggle");
    toggle.addEventListener("click", () => {
      collectorExpanded = !collectorExpanded;
      paintCollector();
      if (!collectorExpanded) $("collectorHead").scrollIntoView({ block: "nearest" });
    });
    if (refocusToggle) toggle.focus({ preventScroll: true });
  }
}

/** One line under the Collector heading: whether prices are collected daily
 *  without anyone pressing a button, and when next. Read-only on purpose --
 *  setting the schedule up is a command, not something a web page may do. */
export async function loadSchedule() {
  const note = $("scheduleNote");
  let s;
  try {
    s = await api("/api/schedule");
  } catch {
    note.textContent = "";
    return;
  }
  if (!s.supported) {
    note.textContent = "";
  } else if (s.kind === "timer") {
    let html = `<span class="status ok">Collects every ${esc(s.every_hours)} hours</span>` +
      (s.last_success ? `<span class="muted"> · last ${esc(s.last_success)}</span>` : "");
    if (s.overdue) {
      html += `<div class="notice error" role="alert"><div><b>No successful collection for over two schedule periods.</b> Check the server logs.</div></div>`;
    }
    if (s.backup_overdue) {
      html += `<div class="notice error" role="alert"><div><b>Off-server backup has not succeeded in 36 hours</b> — check <code>journalctl -u switch-tracker-backup</code>.</div></div>`;
    }
    note.innerHTML = html;
  } else if (s.registered) {
    note.innerHTML = `<span class="status ok">Collects daily on its own</span>` +
      (s.next_run ? `<span class="muted"> · next ${esc(s.next_run)}</span>` : "") +
      (s.last_run && !/never|N\/A/i.test(s.last_run)
        ? `<span class="muted"> · last ${esc(s.last_run)}</span>`
        : "");
  } else {
    note.innerHTML = `<span class="status idle">Not collecting automatically</span>` +
      `<span class="muted"> · to collect every day, run <code>START.bat schedule --at 07:30</code></span>`;
  }
}
