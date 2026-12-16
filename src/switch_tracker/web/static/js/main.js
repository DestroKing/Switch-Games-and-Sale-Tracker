import { $, esc, num, skeleton } from "./dom.js";
import { api } from "./api.js";
import { ADMIN, ACTIVE_RUN, state, shared, readUrl } from "./state.js";
import { setCollectorStores, paintCollector, loadSchedule } from "./collector.js";
import { setMoversData, paintMoverStoreFilter, paintMovers, initMovers } from "./movers.js";
import { loadWatch, initWatchlist } from "./watchlist.js";
import { openDrawer, initDrawer } from "./drawer.js";
import { initImportCalculator } from "./calculator.js";
import { loadFacets, search, rerun, showGame, initCatalog } from "./catalog.js";
import { setRunState, follow, isStreaming, initActions } from "./actions.js";

/** One interactive figure in the summary strip.
 *  The qualifier goes inside the LABEL, not the value: the strip renders the
 *  number before the label, so a qualifier attached to the value reads as
 *  "60+ since last run PRICE DROPS". */
function statTile(label, value, targetId, ariaLabel, unit = "") {
  return `<a class="stat" href="#${esc(targetId)}" data-jump="${esc(targetId)}" aria-label="${esc(ariaLabel)}">` +
    `<span class="stat-val">${esc(value)}</span>` +
    `<span class="stat-lbl">${esc(label)}${unit ? ` <span class="unit">${esc(unit)}</span>` : ""}</span></a>`;
}

async function boot() {
  $("stats").innerHTML = skeleton("skel-tile", ADMIN ? 4 : 3);
  if (ADMIN && $("strip")) $("strip").innerHTML = skeleton("skel-tile", 6);

  let sum, hp, mv;
  try {
    [sum, hp, mv] = await Promise.all([api("/api/summary"), api("/api/health"), api("/api/movers")]);
  } catch (err) {
    $("stats").innerHTML = "";
    const errTarget = (ADMIN && $("strip")) || $("list");
    if (errTarget) {
      errTarget.innerHTML =
        `<div class="notice error" role="alert"><div><b>Could not read the database.</b> ` +
        `${esc(err.message)}</div></div>`;
    }
    return;
  }

  shared.movementById = new Map(mv.map((m) => [m.id, m]));

  const drops = mv.filter((m) => m.pct < 0 && !m.fx_suspect).length;
  const dropLabel = num(drops);
  if (ADMIN) {
    $("stats").innerHTML =
      statTile("Listings", num(sum.listings), "listingsHead", `Jump to Games and Listings (${num(sum.listings)} listings)`) +
      statTile("Stores with data", num(sum.stores), "collectorHead", `Jump to Collector (${num(sum.stores)} stores with data)`) +
      statTile("Price points", num(sum.points), "listingsHead", `Jump to Games and Listings (${num(sum.points)} price points)`) +
      statTile("Price drops", dropLabel, "moversHead", `Jump to Moved since last run (${dropLabel} price drops since last run)`, "since last run");
  } else {
    $("stats").innerHTML =
      statTile("Listings", num(sum.listings), "listingsHead", `Jump to Games (${num(sum.listings)} listings)`) +
      statTile("Stores tracked", num(sum.stores), "listingsHead", `Jump to Games (${num(sum.stores)} stores tracked)`) +
      statTile("Price drops", dropLabel, "moversHead", `Jump to Moved since last run (${dropLabel} price drops since last run)`, "since last run");
  }

  if (!hp.run) {
    $("stamp").textContent = "never collected";
    setRunState("idle", "No data yet");
  } else {
    const stampPrefix = ADMIN ? "last run " : "Updated ";
    $("stamp").textContent = stampPrefix +
      new Date(hp.run.started_at).toLocaleString("en-IN", { dateStyle: "medium", timeStyle: "short" });
    if (!isStreaming()) setRunState("idle", "Idle");
  }

  if (ADMIN) {
    setCollectorStores(hp.stores || []);
    paintCollector();
  }

  const fxCount = mv.filter((m) => m.fx_suspect).length;
  $("fxnote").innerHTML = fxCount
    ? `<div class="notice warn"><div><b>${fxCount} of these moved together.</b> Same currency,
       same ratio, same day — that is the rupee moving against the dollar, not the shops changing
       their minds. Flagged rather than counted as price changes.</div></div>`
    : "";

  setMoversData(mv);
  paintMoverStoreFilter();
  paintMovers();

  if (ADMIN) loadSchedule(); // not awaited: an OS query, and nothing below depends on it
  // Watchlist before the table: the table's ☆ buttons are painted from it.
  await Promise.all([loadWatch(), loadFacets()]);
  await search();
}

// Graceful box-art fallback when any lazy-loaded thumbnail fails to load.
// Uses capture phase because `error` events on <img> do not bubble.
document.addEventListener(
  "error",
  (e) => {
    const target = e.target;
    if (target instanceof HTMLImageElement && target.classList.contains("thumb-img")) {
      target.classList.add("is-broken");
      target.closest(".thumb-wrap")?.classList.add("is-fallback");
    }
  },
  true
);

// Quick-jump summary stat cards with focus preservation and reduced-motion support.
$("stats").addEventListener("click", (e) => {
  const link = e.target.closest("a.stat[data-jump]");
  if (!link) return;
  const target = $(link.dataset.jump);
  if (!target) return;
  e.preventDefault();
  const reduced = window.matchMedia("(prefers-reduced-motion: reduce)").matches;
  target.scrollIntoView({ behavior: reduced ? "auto" : "smooth", block: "start" });
  if (!target.hasAttribute("tabindex")) target.setAttribute("tabindex", "-1");
  target.focus({ preventScroll: true });
});

/* A filter popover should close when focus leaves it, the way every other
   menu on the platform does (Jakob's Law). <details> gives us everything
   except this one behaviour. */
document.addEventListener("click", (e) => {
  document.querySelectorAll("details.filter-group[open]").forEach((d) => {
    if (!d.contains(e.target)) d.open = false;
  });
});

/* "/" jumps to search, the convention every search-bearing app on the web
   shares (Jakob's Law). Ignored while typing, or the key could never be typed
   INTO a field. */
document.addEventListener("keydown", (e) => {
  if (e.key !== "/" || e.metaKey || e.ctrlKey || e.altKey) return;
  if ($("gameDrawer")?.open || $("importCalcDialog")?.open) return;
  const el = document.activeElement;
  if (el && (el.tagName === "INPUT" || el.tagName === "SELECT" || el.isContentEditable)) return;
  e.preventDefault();
  $("q").focus();
  $("q").select();
});

document.addEventListener("keydown", (e) => {
  if (e.key !== "Escape") return;
  if ($("gameDrawer")?.open || $("importCalcDialog")?.open) return; // Native <dialog> handles Escape and restores focus
  // Escape in the search box clears it, which is what a search field does
  // everywhere else -- and it is the fastest way out of a filtered view.
  if (document.activeElement === $("q") && $("q").value) {
    $("q").value = "";
    state.q = "";
    rerun();
    return;
  }
  document.querySelectorAll("details.filter-group[open]").forEach((d) => {
    d.open = false;
    d.querySelector("summary").focus();
  });
});

const THEME_STORAGE_KEY = "switch-tracker:theme";

function applyTheme(theme) {
  const mode = theme === "light" ? "light" : "dark";
  document.documentElement.dataset.theme = mode;
  const btn = $("themeToggle");
  if (!btn) return;
  const isLight = mode === "light";
  btn.textContent = isLight ? "☾ Dark" : "☀ Light";
  btn.setAttribute("aria-label", isLight ? "Switch to dark theme" : "Switch to light theme");
  btn.setAttribute("aria-pressed", String(isLight));
}

function initTheme() {
  let saved = "dark";
  try {
    saved = localStorage.getItem(THEME_STORAGE_KEY) || "dark";
  } catch { /* ignore storage errors in restricted contexts */ }
  applyTheme(saved);
  $("themeToggle")?.addEventListener("click", () => {
    const next = document.documentElement.dataset.theme === "light" ? "dark" : "light";
    try {
      localStorage.setItem(THEME_STORAGE_KEY, next);
    } catch { /* ignore storage errors in restricted contexts */ }
    applyTheme(next);
  });
}

function initBackToTop() {
  const btn = $("backToTop");
  if (!btn) return;
  const sync = () => {
    btn.hidden = window.scrollY <= 600;
  };
  window.addEventListener("scroll", sync, { passive: true });
  sync();
  btn.addEventListener("click", () => {
    const reduced = window.matchMedia("(prefers-reduced-motion: reduce)").matches;
    window.scrollTo({ top: 0, behavior: reduced ? "auto" : "smooth" });
    const topTarget = document.querySelector(".skip-link") || $("listingsHead");
    if (topTarget instanceof HTMLElement) topTarget.focus({ preventScroll: true });
  });
}

initTheme();
initBackToTop();
initActions({ onRunComplete: boot });
initMovers();
initWatchlist({ onOpenDrawer: openDrawer });
initDrawer({ onFilterInTable: showGame });
initImportCalculator();
initCatalog();

// A run may already be going -- started on launch, or by a tab that has since
// been closed. Reattach to it rather than pretending nothing is happening.
if (ADMIN && ACTIVE_RUN) follow(ACTIVE_RUN);
readUrl();
boot();
