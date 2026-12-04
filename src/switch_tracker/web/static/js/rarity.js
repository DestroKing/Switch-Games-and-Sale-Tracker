import { $, esc, safeHref, num, inr, skeleton, gameThumb } from "./dom.js";
import { api } from "./api.js";
import { ADMIN, BASE } from "./state.js";
import { openDrawer, initDrawer } from "./drawer.js";
import {
  loadWatch, watchedKeys, watchKey, watchButton, saveWatch, dropWatch, syncWatchButtons,
} from "./watchlist.js";

const THEME_STORAGE_KEY = "switch-tracker:theme";
const PAGE_LIMIT = 60;

const VALID_TABS = new Set(["buy_soon", "pre_owned", "oop", "restocked", "gone", "low_supply", "niche"]);
const VALID_PLATFORMS = new Set(["", "SWITCH", "SWITCH2"]);
const VALID_SORTS = new Set(["scarce:desc", "price:asc", "price:desc", "age:desc", "title:asc"]);

const TAB_EMPTY_COPY = {
  buy_soon: "No games currently match the Buy Soon scarcity criteria.",
  pre_owned: "No Switch games are currently pre-owned only in India.",
  oop: "No older out-of-print classics match your current filters.",
  restocked: "No recently restocked titles detected yet across tracked runs.",
  gone: "No historically stocked games are currently sold out in India.",
  low_supply: "No Switch 2 titles currently match the low-supply criteria.",
  niche: "No niche or budget scarce titles match your current filters.",
};

const TIER_META = {
  pre_owned_only: { label: "Pre-Owned Only", cls: "pre-owned" },
  vanishing: { label: "Vanishing", cls: "vanishing" },
  low_supply: { label: "Low Supply", cls: "low-supply" },
  restocked: { label: "Restocked", cls: "restocked" },
  gone: { label: "Sold Out", cls: "gone" },
};

const state = {
  tab: "buy_soon",
  q: "",
  platform: "",
  sort: "scarce",
  dir: "desc",
  offset: 0,
  total: 0,
  rows: [],
};

let fetchSeq = 0;
let searchTimer = null;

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
    const topTarget = document.querySelector(".skip-link") || $("rarityMain");
    if (topTarget instanceof HTMLElement) topTarget.focus({ preventScroll: true });
  });
}

function readUrl() {
  const p = new URLSearchParams(location.search);
  const rawTab = (p.get("tab") || "").trim().toLowerCase();
  state.tab = VALID_TABS.has(rawTab) ? rawTab : "buy_soon";

  state.q = (p.get("q") || "").trim();

  const rawPlat = (p.get("platform") || "").trim().toUpperCase();
  state.platform = VALID_PLATFORMS.has(rawPlat) ? rawPlat : "";

  const rawSort = (p.get("sort") || "scarce").trim().toLowerCase();
  const rawDir = (p.get("dir") || (rawSort === "title" || rawSort === "price" ? "asc" : "desc")).trim().toLowerCase();
  const combined = `${rawSort}:${rawDir}`;
  if (VALID_SORTS.has(combined)) {
    state.sort = rawSort;
    state.dir = rawDir;
  } else {
    state.sort = "scarce";
    state.dir = "desc";
  }

  syncControls();
}

function syncControls() {
  const qEl = $("rarityQ");
  if (qEl && qEl.value !== state.q) qEl.value = state.q;

  const tabsEl = $("rarityTabs");
  if (tabsEl) {
    tabsEl.querySelectorAll("button.rarity-tab").forEach((b) => {
      const active = b.dataset.tab === state.tab;
      b.setAttribute("aria-selected", String(active));
      b.tabIndex = active ? 0 : -1;
    });
  }
  const gridEl = $("rarityGrid");
  if (gridEl) gridEl.setAttribute("aria-labelledby", `tab-${state.tab}`);

  const platEl = $("rarityPlatform");
  if (platEl) {
    platEl.querySelectorAll("button").forEach((b) => {
      b.setAttribute("aria-pressed", String(b.dataset.v === state.platform));
    });
  }

  const sortEl = $("raritySort");
  if (sortEl) {
    const val = `${state.sort}:${state.dir}`;
    if (VALID_SORTS.has(val)) sortEl.value = val;
  }
}

function syncUrl() {
  const p = new URLSearchParams();
  if (state.tab !== "buy_soon") p.set("tab", state.tab);
  if (state.q) p.set("q", state.q);
  if (state.platform) p.set("platform", state.platform);
  if (state.sort !== "scarce" || state.dir !== "desc") {
    p.set("sort", state.sort);
    p.set("dir", state.dir);
  }
  const qs = p.toString();
  const next = qs ? `${location.pathname}?${qs}` : location.pathname;
  history.replaceState(null, "", next);
}

function buildApiQuery(offset) {
  const p = new URLSearchParams();
  p.set("tab", state.tab);
  if (state.q) p.set("q", state.q);
  if (state.platform) p.set("platform", state.platform);
  p.set("sort", state.sort);
  p.set("dir", state.dir);
  p.set("limit", String(PAGE_LIMIT));
  p.set("offset", String(offset));
  return p.toString();
}

function reasonClass(text) {
  if (/^(1 India store left|Pre-owned only|Sold out in India)/i.test(text)) return "is-alert";
  if (/^Back in stock/i.test(text)) return "is-ok";
  if (/^Limited print/i.test(text)) return "is-accent";
  return "";
}

function rarityCardHtml(r) {
  const watching = watchedKeys().has(watchKey(r.game, r.platform));
  const effectiveTier = state.tab === "restocked" ? "restocked" : r.tier;
  const tierMeta = TIER_META[effectiveTier] || null;

  const badges =
    (r.platform === "SWITCH2" ? '<span class="tag sw2">Switch 2</span>' : "") +
    (tierMeta ? `<span class="tag tier-badge tier-${tierMeta.cls}">${esc(tierMeta.label)}</span>` : "");

  const hasIndiaPrice = r.best_india_price !== null && r.best_india_price !== undefined;
  const priceBlock = hasIndiaPrice
    ? `<div class="game-card-price-row">
         <span class="game-card-price">${inr(r.best_india_price)}</span>
         ${r.best_india_condition === "PRE_OWNED" ? '<span class="tag used">pre-owned</span>' : ""}
       </div>
       ${r.best_india_store
         ? `<div class="game-card-store">
              <a class="rarity-store-link" href="${safeHref(r.best_india_url)}" target="_blank" rel="noopener">${esc(r.best_india_store)}<span class="ext-arrow" aria-hidden="true">↗</span></a>
            </div>`
         : ""}`
    : `<div class="game-card-price-row">
         <span class="game-card-price is-gone">Sold out in India</span>
       </div>`;

  const hasWarn = r.price_premium_pct !== null && r.price_premium_pct !== undefined;
  const warnHtml = hasWarn
    ? `<div class="price-warn">⚠ +${Math.round(r.price_premium_pct)}% above tracked low${
        r.tracked_low_india != null ? ` (${inr(r.tracked_low_india)})` : ""
      }</div>`
    : "";

  const hasImportTip =
    Boolean(r.cheaper_to_import) &&
    r.import_landed_price !== null &&
    r.import_landed_price !== undefined &&
    Boolean(r.import_best_store);
  const importLabel = hasIndiaPrice ? "Cheaper to import" : "Import fallback";
  const importHtml = hasImportTip
    ? `<a class="import-tip" href="${safeHref(r.import_best_url)}" target="_blank" rel="noopener">${importLabel}: ~${inr(r.import_landed_price)} incl. 31% customs (${esc(r.import_best_store)}) <span aria-hidden="true">↗</span></a>`
    : "";

  // Reasons chips: omit strings already rendered as dedicated callouts above.
  const rawReasons = Array.isArray(r.reasons) ? r.reasons : [];
  const chipReasons = rawReasons.filter((text) => {
    if (hasWarn && text.startsWith("⚠")) return false;
    if (hasImportTip && (text.startsWith("Cheaper to import:") || text.startsWith("Import fallback:"))) {
      return false;
    }
    return true;
  });
  const reasonsHtml = chipReasons.length
    ? `<ul class="rarity-reasons" aria-label="Why it is rare">${chipReasons
        .map((reason) => {
          const cls = reasonClass(reason);
          return `<li class="rarity-chip${cls ? " " + cls : ""}">${esc(reason)}</li>`;
        })
        .join("")}</ul>`
    : "";

  const drawerBest = hasIndiaPrice ? r.best_india_price : (r.import_best_price ?? "");
  const cardCls = tierMeta ? `game-card rarity-card is-${tierMeta.cls}` : "game-card rarity-card";

  return `<article class="${cardCls}">
    <button type="button" class="game-card-trigger open-drawer"
      data-game="${esc(r.game)}" data-platform="${esc(r.platform)}"
      data-title="${esc(r.title)}" data-image="${esc(r.image_url || "")}"
      data-best="${esc(drawerBest)}" data-lowest="${esc(r.tracked_low_india ?? "")}"
      title="View price history and store offers">
      <div class="game-card-media">
        ${gameThumb(r.image_url, r.title, "card-thumb")}
        ${badges ? `<div class="game-card-badges">${badges}</div>` : ""}
      </div>
      <span class="game-card-title">${esc(r.title)}</span>
    </button>
    <div class="game-card-body">
      ${priceBlock}
      ${warnHtml}
      ${importHtml}
      ${reasonsHtml}
    </div>
    <div class="game-card-foot">${watchButton(r.game, r.platform, watching)}</div>
  </article>`;
}

function paintCounts(counts, historyDays) {
  if (counts && typeof counts === "object") {
    document.querySelectorAll("#rarityTabs .tab-count[data-count]").forEach((el) => {
      const key = el.dataset.count;
      el.textContent = key in counts ? num(counts[key]) : "0";
    });
  }
  const metaEl = $("rarityMeta");
  if (metaEl) {
    metaEl.textContent = historyDays > 0
      ? `Based on ${num(historyDays)} ${historyDays === 1 ? "day" : "days"} of tracked history`
      : "";
  }
}

function paintCountLine() {
  const el = $("rarityCount");
  if (!el) return;
  const shown = state.rows.length;
  const total = state.total;
  const noun = total === 1 ? "game" : "games";
  el.innerHTML = shown < total
    ? `Showing <b>${num(shown)}</b> of <b>${num(total)}</b> ${noun}`
    : `<b>${num(total)}</b> ${noun}`;
}

function paintMore() {
  const moreEl = $("rarityMore");
  if (!moreEl) return;
  const remaining = state.total - state.rows.length;
  if (remaining > 0) {
    moreEl.innerHTML = `<button type="button" class="more" id="loadMoreRarity">Load more (${num(remaining)} remaining)</button>`;
  } else {
    moreEl.innerHTML = "";
  }
}

function paintGrid() {
  const gridEl = $("rarityGrid");
  if (!gridEl) return;
  if (!state.rows.length) {
    const fallback = TAB_EMPTY_COPY[state.tab] || "No matching games found.";
    const note = state.q
      ? `No games match "${esc(state.q)}" in this view.`
      : fallback;
    gridEl.innerHTML = `<div class="empty"><b>Nothing here right now</b>${note}</div>`;
  } else {
    gridEl.innerHTML = `<div class="games-grid rarity-grid">${state.rows.map(rarityCardHtml).join("")}</div>`;
  }
  paintCountLine();
  paintMore();
}

async function loadRarity({ append = false } = {}) {
  const seq = ++fetchSeq;
  const errEl = $("rarityError");
  if (errEl) errEl.innerHTML = "";

  if (!append) {
    state.offset = 0;
    state.rows = [];
    $("rarityGrid").innerHTML = `<div class="games-grid rarity-grid">${skeleton("skel-card", 8)}</div>`;
    $("rarityMore").innerHTML = "";
    syncUrl();
  } else {
    const moreBtn = $("loadMoreRarity");
    if (moreBtn) {
      moreBtn.disabled = true;
      moreBtn.textContent = "Loading…";
    }
  }

  let data;
  try {
    data = await api(`/api/rarity?${buildApiQuery(state.offset)}`);
  } catch (err) {
    if (seq !== fetchSeq) return;
    if (errEl) {
      errEl.innerHTML =
        `<div class="notice error" role="alert"><div><b>Could not load Rarity Radar.</b> ` +
        `${esc(err.message)}</div></div>`;
    }
    if (!append) $("rarityGrid").innerHTML = "";
    paintMore();
    return;
  }

  if (seq !== fetchSeq) return;

  const incoming = Array.isArray(data?.rows) ? data.rows : [];
  state.total = Number(data?.total ?? incoming.length);
  state.rows = append ? state.rows.concat(incoming) : incoming;
  paintCounts(data?.counts, Number(data?.history_days ?? 0));
  paintGrid();
}

async function loadStamp() {
  try {
    const hp = await api("/api/health");
    const stampEl = $("stamp");
    if (!stampEl) return;
    if (!hp?.run) {
      stampEl.textContent = "never collected";
    } else {
      const prefix = ADMIN ? "last run " : "Updated ";
      stampEl.textContent = prefix +
        new Date(hp.run.started_at).toLocaleString("en-IN", { dateStyle: "medium", timeStyle: "short" });
    }
  } catch { /* stamp is informational; error banner handles main failure */ }
}

function initEvents() {
  // Broken thumbnail fallback (capture phase because img error does not bubble).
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

  // Tab clicks + keyboard arrow navigation.
  const tabsEl = $("rarityTabs");
  if (tabsEl) {
    tabsEl.addEventListener("click", (e) => {
      const btn = e.target.closest("button.rarity-tab");
      if (!btn) return;
      const next = btn.dataset.tab;
      if (!VALID_TABS.has(next) || next === state.tab) return;
      state.tab = next;
      syncControls();
      loadRarity();
    });

    tabsEl.addEventListener("keydown", (e) => {
      if (e.key !== "ArrowRight" && e.key !== "ArrowLeft") return;
      const buttons = [...tabsEl.querySelectorAll("button.rarity-tab")];
      const idx = buttons.indexOf(document.activeElement);
      if (idx < 0) return;
      e.preventDefault();
      const delta = e.key === "ArrowRight" ? 1 : -1;
      const target = buttons[(idx + delta + buttons.length) % buttons.length];
      target.focus();
      target.click();
    });
  }

  // Search box (debounced).
  const qEl = $("rarityQ");
  if (qEl) {
    qEl.addEventListener("input", () => {
      clearTimeout(searchTimer);
      searchTimer = setTimeout(() => {
        const next = qEl.value.trim();
        if (next === state.q) return;
        state.q = next;
        loadRarity();
      }, 200);
    });
  }

  // Platform segmented toggle.
  const platEl = $("rarityPlatform");
  if (platEl) {
    platEl.addEventListener("click", (e) => {
      const btn = e.target.closest("button[data-v]");
      if (!btn) return;
      const next = btn.dataset.v;
      if (!VALID_PLATFORMS.has(next) || next === state.platform) return;
      state.platform = next;
      syncControls();
      loadRarity();
    });
  }

  // Sort dropdown.
  const sortEl = $("raritySort");
  if (sortEl) {
    sortEl.addEventListener("change", () => {
      if (!VALID_SORTS.has(sortEl.value)) return;
      const [s, d] = sortEl.value.split(":");
      state.sort = s;
      state.dir = d;
      loadRarity();
    });
  }

  // Card interactions: open drawer or toggle watchlist.
  const gridEl = $("rarityGrid");
  if (gridEl) {
    gridEl.addEventListener("click", async (e) => {
      const watchBtn = e.target.closest("button.watch");
      if (watchBtn) {
        const { game, platform } = watchBtn.dataset;
        if ("Notification" in window && Notification.permission === "default") {
          Notification.requestPermission();
        }
        try {
          if (watchBtn.getAttribute("aria-pressed") === "true") {
            await dropWatch(game, platform);
          } else {
            await saveWatch(game, platform, null);
          }
        } catch (err) {
          alert(`Could not update the watchlist: ${err.message}`);
        }
        syncWatchButtons();
        return;
      }

      const drawerBtn = e.target.closest("button.open-drawer");
      if (drawerBtn) {
        const bestRaw = drawerBtn.dataset.best;
        const lowRaw = drawerBtn.dataset.lowest;
        openDrawer({
          game: drawerBtn.dataset.game,
          platform: drawerBtn.dataset.platform,
          title: drawerBtn.dataset.title,
          imageUrl: drawerBtn.dataset.image || null,
          bestPrice: bestRaw !== "" ? Number(bestRaw) : null,
          lowestEver: lowRaw !== "" ? Number(lowRaw) : null,
          atLowest: false,
          triggerEl: drawerBtn,
        });
      }
    });
  }

  // Load more pagination.
  const moreEl = $("rarityMore");
  if (moreEl) {
    moreEl.addEventListener("click", (e) => {
      if (!e.target.closest("#loadMoreRarity")) return;
      state.offset = state.rows.length;
      loadRarity({ append: true });
    });
  }

  // Keyboard shortcuts: "/" focuses search, Escape clears search.
  document.addEventListener("keydown", (e) => {
    if (e.key === "/" && !e.metaKey && !e.ctrlKey && !e.altKey) {
      if ($("gameDrawer")?.open) return;
      const el = document.activeElement;
      if (el && (el.tagName === "INPUT" || el.tagName === "SELECT" || el.isContentEditable)) return;
      e.preventDefault();
      $("rarityQ")?.focus();
      $("rarityQ")?.select();
      return;
    }
    if (e.key === "Escape" && !$("gameDrawer")?.open) {
      if (document.activeElement === $("rarityQ") && $("rarityQ").value) {
        $("rarityQ").value = "";
        state.q = "";
        loadRarity();
      }
    }
  });
}

async function boot() {
  initTheme();
  initBackToTop();
  initDrawer({
    onFilterInTable: (game, platform) => {
      const p = new URLSearchParams({ game, platform });
      location.href = `${BASE}/?${p.toString()}`;
    },
  });
  initEvents();
  readUrl();

  // Load watchlist before painting cards so ☆/★ buttons reflect saved state immediately.
  loadStamp();
  await loadWatch();
  await loadRarity();
}

boot();
