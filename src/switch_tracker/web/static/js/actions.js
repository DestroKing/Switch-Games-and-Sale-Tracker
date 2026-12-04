import { $, esc, num } from "./dom.js";
import { api } from "./api.js";
import { BASE } from "./state.js";

let streaming = false;
let onRunCompleteCb = null;

/** Live state for one run, reset each time a run starts.
 *  Held here rather than read back out of the DOM: the log is a transcript,
 *  not a data structure, and parsing text you just printed is how a display
 *  drifts out of sync with the thing it displays. */
const run = { total: 0, done: 0, failed: 0, listings: 0, store: "", page: 0 };

const ACTION_LABELS = {
  collect: "Collection",
  probe: "Checking stores",
  fx: "Updating exchange rate",
  covers: "Fetching covers",
  inspect: "Inspecting store",
};

function setProgressTitle(kind, fallback = "Collection") {
  const whatEl = $("progressWhat");
  if (whatEl) whatEl.textContent = ACTION_LABELS[kind] || fallback;
}

export function isStreaming() {
  return streaming;
}

function log(text, cls = "") {
  const consoleBox = $("console");
  const line = document.createElement("div");
  if (cls) line.className = cls;
  line.textContent = text;
  consoleBox.appendChild(line);
  consoleBox.scrollTop = consoleBox.scrollHeight;
}

/** One place decides what "a run is happening" looks like, everywhere.
 *  Previously the only feedback was log text, so the top of the page looked
 *  identical whether the app was idle or eight minutes into a scrape. */
export function setRunState(state, label) {
  const badge = $("runStatus");
  if (!badge) return;
  badge.className = `status ${state}`;
  badge.textContent = label;
  const progressState = $("progressState");
  if (progressState) {
    progressState.className = `status ${state}`;
    progressState.textContent = label;
  }
}

function paintProgress() {
  const bar = $("progressBar");
  // Indeterminate until at least one store finishes. A store's page count is
  // not known in advance, so before the first completion there is no honest
  // percentage to show -- and a fake one is worse than none.
  if (run.total > 0 && run.done > 0) {
    bar.classList.remove("is-indeterminate");
    const pct = Math.round((run.done / run.total) * 100);
    bar.firstElementChild.style.width = `${pct}%`;
    bar.setAttribute("aria-valuenow", String(pct));
    bar.setAttribute("aria-valuemin", "0");
    bar.setAttribute("aria-valuemax", "100");
  } else {
    bar.classList.add("is-indeterminate");
    bar.removeAttribute("aria-valuenow");
  }

  $("progressCounts").innerHTML = run.total
    ? `${run.done}/${run.total} stores · ${num(run.listings)} listings` +
      (run.failed ? ` · <span class="bad">${run.failed} failed</span>` : "")
    : "";

  $("progressNow").innerHTML = run.store
    ? `<span class="store">${esc(run.store)}</span>` +
      (run.page ? `<span>page ${run.page}</span>` : "") +
      `<span class="muted">${num(run.listings)} listings collected</span>`
    : `<span class="muted">Starting workers…</span>`;
}

/** Keep the subset button honest: an empty selection posted to /actions/collect
 *  means "collect everything", which is not what an unticked list looks like. */
function syncCollectSelected() {
  const button = $("collectSelected");
  if (!button) return;
  const chosen = [...document.querySelectorAll(".js-store:checked")];
  button.disabled = chosen.length === 0;
  button.textContent = chosen.length
    ? `Collect selected (${chosen.length})`
    : "Collect selected";
}

function setButtonsDisabled(disabled) {
  document.querySelectorAll("[data-action], .js-run-control").forEach((el) => {
    el.disabled = disabled;
  });
  if (!disabled) {
    syncCollectSelected();
  }
}

/** Subscribe to a run that is already happening in another process.
 *  Closing this tab does not stop it; reopening replays from the cursor. */
export function follow(runId, fromSeq = 0, kind = "") {
  if (streaming) return;
  streaming = true;
  setButtonsDisabled(true);

  const progressPanel = $("progress");
  setProgressTitle(kind);
  Object.assign(run, { total: 0, done: 0, failed: 0, listings: 0, store: "", page: 0 });
  progressPanel.hidden = false;
  setRunState("running", "Running");
  paintProgress();

  const source = new EventSource(`${BASE}/api/runs/${runId}/events?request_from=${fromSeq}`);

  source.onmessage = () => {};
  source.addEventListener("run_started", (e) => {
    run.total = JSON.parse(e.data).count;
    paintProgress();
    log(run.total ? `Run ${runId} started — ${run.total} stores` : `Run ${runId} started`);
  });
  source.addEventListener("store_started", (e) => {
    const d = JSON.parse(e.data);
    run.store = d.store_id;
    run.page = 0;
    paintProgress();
    log(`  ${d.store_id} (${d.detail || ""}) starting…`);
  });
  source.addEventListener("store_progress", (e) => {
    const d = JSON.parse(e.data);
    run.store = d.store_id;
    run.page = d.page;
    paintProgress();
    log(`    ${d.store_id}: page ${d.page} — ${d.count} listings so far`);
  });
  source.addEventListener("store_finished", (e) => {
    const d = JSON.parse(e.data);
    run.done += 1;
    run.listings += d.count || 0;
    if (d.status === "failed" || d.status === "skipped") run.failed += 1;
    paintProgress();
    log(
      `  ${d.store_id}: ${d.status} — ${d.count} listings${d.detail ? " — " + d.detail : ""}`,
      d.status
    );
  });
  source.addEventListener("warning", (e) => log(`  ! ${JSON.parse(e.data).detail}`, "partial"));
  source.addEventListener("run_finished", () => {
    log("Run complete.");
    source.close();
    streaming = false;
    // The panel STAYS on screen showing the outcome. The Peak-End rule cuts
    // both ways: a run that vanishes the moment it ends leaves the user with
    // no answer to "did that work?".
    run.store = "";
    setRunState(
      run.failed ? "partial" : "ok",
      run.failed ? `Finished — ${run.failed} failed` : "Finished"
    );
    $("progressBar").classList.remove("is-indeterminate");
    $("progressBar").firstElementChild.style.width = "100%";
    $("progressNow").innerHTML = run.total
      ? `<span class="store">Complete</span><span class="muted">` +
        `${run.done} stores · ${num(run.listings)} listings</span>`
      : `<span class="store">${esc(ACTION_LABELS[kind] || "Complete")}</span>` +
        `<span class="muted">Finished</span>`;
    setButtonsDisabled(false);
    if (onRunCompleteCb) onRunCompleteCb();
  });
  source.onerror = () => {
    // EventSource reconnects on its own; the server replays from the cursor,
    // so nothing is lost. Only give up if the run already ended.
    if (source.readyState === EventSource.CLOSED) {
      streaming = false;
      setRunState("idle", "Idle");
      setButtonsDisabled(false);
    }
  };
}

export function initActions({ onRunComplete }) {
  onRunCompleteCb = onRunComplete;
  const consoleBox = $("console");
  const progressPanel = $("progress");

  const consoleToggle = $("consoleToggle");
  if (consoleToggle && consoleBox) {
    consoleToggle.addEventListener("click", (e) => {
      const hidden = consoleBox.classList.toggle("is-hidden");
      e.currentTarget.textContent = hidden ? "Show log" : "Hide log";
      e.currentTarget.setAttribute("aria-expanded", String(!hidden));
    });
  }

  document.querySelectorAll("[data-action]").forEach((button) => {
    button.addEventListener("click", async () => {
      const action = button.dataset.action;
      if (button.dataset.confirm && !confirm(button.dataset.confirm)) return;
      // Disable immediately. This is cosmetic only -- the real guard is a
      // unique index in the database, which also catches a refresh or a
      // second tab.
      setButtonsDisabled(true);
      try {
        const result = await api(`/actions/${action}`, { method: "POST" });
        if (result.run_id) {
          consoleBox.innerHTML = "";
          follow(result.run_id, 0, result.kind || action);
        } else {
          progressPanel.hidden = false;
          setProgressTitle(action, "Action");
          setRunState("ok", "Done");
          $("progressNow").innerHTML = `<span class="store">${esc(ACTION_LABELS[action] || action)} finished</span>`;
          log("Done.");
          setButtonsDisabled(false);
          if (onRunCompleteCb) onRunCompleteCb();
        }
      } catch (err) {
        progressPanel.hidden = false;
        setProgressTitle(action, "Action");
        setRunState("failed", "Failed");
        $("progressNow").innerHTML = `<span class="store">${esc(err.message)}</span>`;
        log(String(err.message), "failed");
        setButtonsDisabled(false);
      }
    });
  });

  document.querySelectorAll(".js-store").forEach((box) => {
    box.addEventListener("change", syncCollectSelected);
  });

  const collectSelected = $("collectSelected");
  if (collectSelected) {
    collectSelected.addEventListener("click", async () => {
      const ids = [...document.querySelectorAll(".js-store:checked")].map((b) => b.value);
      if (!ids.length) return;
      setButtonsDisabled(true);
      try {
        const result = await api(
          `/actions/collect?only=${encodeURIComponent(ids.join(","))}`,
          { method: "POST" }
        );
        consoleBox.innerHTML = "";
        log(`Collecting ${ids.length} store(s): ${ids.join(", ")}`);
        if (result && result.run_id) {
          follow(result.run_id, 0, result.kind || "collect");
        } else {
          setButtonsDisabled(false);
        }
      } catch (err) {
        progressPanel.hidden = false;
        setProgressTitle("collect", "Collection");
        setRunState("failed", "Failed");
        $("progressNow").innerHTML = `<span class="store">${esc(err.message)}</span>`;
        log(String(err.message), "failed");
        setButtonsDisabled(false);
      }
    });
  }
}
