import { $, esc, safeHref, inr, importBadge, tags, priceCell } from "./dom.js";
import { api } from "./api.js";
import { ADMIN } from "./state.js";

const LOCAL_STORAGE_KEY = "switch-tracker:watchlist:v1";
const WATCH_SORT_KEY = "switch-tracker:watch-sort:v1";
const SEEN_DEALS_KEY = "switch-tracker:watch-seen-deals:v1";
const MAX_LOCAL_WATCH = 500;
const LOCAL_EVAL_CONCURRENCY = 8;

const WATCH_SORT_OPTIONS = [
  { value: "priority", label: "Sort: Actionable first" },
  { value: "price:asc", label: "Sort: Price low → high" },
  { value: "price:desc", label: "Sort: Price high → low" },
  { value: "target:asc", label: "Sort: Closest to target" },
  { value: "title:asc", label: "Sort: Title A–Z" },
  { value: "store:asc", label: "Sort: Store A–Z" },
];

let watched = [];
const WATCH_PREVIEW = 8;
let watchExpanded = false;
let watchDealsOnly = false;
let watchSort = "priority";
try {
  const savedSort = localStorage.getItem(WATCH_SORT_KEY);
  if (WATCH_SORT_OPTIONS.some((o) => o.value === savedSort)) watchSort = savedSort;
} catch { /* ignore storage errors */ }

/** Keys already known to be in Deals / At target on the previous visit (null = first visit). */
let baselineSeenDeals = null;
let baselineLoaded = false;
let newDealKeys = new Set();

function loadBaselineSeenDeals() {
  if (baselineLoaded) return;
  baselineLoaded = true;
  try {
    const raw = localStorage.getItem(SEEN_DEALS_KEY);
    if (raw === null) {
      baselineSeenDeals = null;
      return;
    }
    const parsed = JSON.parse(raw);
    baselineSeenDeals = Array.isArray(parsed) ? new Set(parsed.filter((x) => typeof x === "string")) : new Set();
  } catch {
    baselineSeenDeals = null;
  }
}

function saveSeenDeals(keys) {
  try {
    localStorage.setItem(SEEN_DEALS_KEY, JSON.stringify([...keys]));
  } catch { /* ignore storage errors */ }
}

function syncNewDeals(deals) {
  loadBaselineSeenDeals();
  const currentKeys = new Set(deals.map((w) => watchKey(w.game, w.platform)));
  if (baselineSeenDeals === null) {
    // First visit on this browser: seed baseline with current deals so existing
    // items aren't all stamped "New", while any game entering deals later is.
    baselineSeenDeals = new Set(currentKeys);
    newDealKeys = new Set();
    saveSeenDeals(currentKeys);
    return;
  }
  newDealKeys = new Set([...currentKeys].filter((k) => !baselineSeenDeals.has(k)));
  // Keep only currently active deals in storage so a game that leaves Deals and
  // later drops back in will be highlighted as New again on the next visit.
  saveSeenDeals(currentKeys);
}

function markDealsSeen() {
  const currentKeys = new Set(
    watched.filter((w) => w.hit || w.best?.at_lowest).map((w) => watchKey(w.game, w.platform))
  );
  baselineSeenDeals = new Set(currentKeys);
  newDealKeys = new Set();
  saveSeenDeals(currentKeys);
}

export const watchKey = (game, platform) => `${platform}|${game}`;

// Also the key the server resolved it to (best.game): a watch saved before an
// alias or a matcher change keeps its old key, and its ☆ must still light up.
export const watchedKeys = () =>
  new Set(watched.flatMap((w) => [watchKey(w.game, w.platform), watchKey(w.best?.game ?? w.game, w.platform)]));

export const watchButton = (game, platform, on) =>
  `<button class="watch quiet" type="button" aria-pressed="${on}" data-game="${esc(game)}" ` +
  `data-platform="${esc(platform)}">${on ? "★ Watching" : "☆ Watch"}</button>`;

export function getWatchedItem(game, platform) {
  return (
    watched.find((w) => w.game === game && w.platform === platform) ??
    watched.find((w) => w.best?.game === game && w.platform === platform) ??
    null
  );
}

function normalizeLocalEntry(raw) {
  if (!raw || typeof raw !== "object" || Array.isArray(raw)) return null;
  const game = typeof raw.game === "string" ? raw.game.trim() : "";
  if (!game || game.length > 300) return null;
  const platform = raw.platform;
  if (platform !== "SWITCH" && platform !== "SWITCH2") return null;

  let target = null;
  if (raw.target !== null && raw.target !== undefined) {
    if (typeof raw.target !== "number" || !Number.isFinite(raw.target) || raw.target <= 0 || raw.target > 100000) {
      return null;
    }
    target = raw.target;
  }

  const condition = raw.condition === undefined ? "ANY" : raw.condition;
  if (condition !== "ANY" && condition !== "NEW") return null;

  const shops = raw.shops === undefined ? "ALL" : raw.shops;
  if (shops !== "ALL" && shops !== "INDIA") return null;

  return { game, platform, target, condition, shops };
}

function rawItemsFromWatched() {
  return watched.map((w) => ({
    game: w.game,
    platform: w.platform,
    target: w.target ?? null,
    condition: w.condition || "ANY",
    shops: w.shops || "ALL",
  }));
}

function readLocalItems() {
  let raw;
  try {
    raw = localStorage.getItem(LOCAL_STORAGE_KEY);
  } catch {
    watchNote(`<span class="status failed">Browser storage is unavailable — watchlist changes will not persist.</span>`, 8000);
    return rawItemsFromWatched();
  }
  if (!raw) return [];
  let parsed;
  try {
    parsed = JSON.parse(raw);
  } catch {
    watchNote(`<span class="status failed">Stored watchlist data could not be read.</span>`, 8000);
    return [];
  }
  if (!Array.isArray(parsed)) return [];
  const byKey = new Map();
  for (const entry of parsed) {
    const clean = normalizeLocalEntry(entry);
    if (!clean) continue;
    const k = watchKey(clean.game, clean.platform);
    if (!byKey.has(k) && byKey.size >= MAX_LOCAL_WATCH) break;
    byKey.set(k, clean);
  }
  return [...byKey.values()];
}

function writeLocalItems(items) {
  try {
    localStorage.setItem(LOCAL_STORAGE_KEY, JSON.stringify(items));
    return true;
  } catch {
    watchNote(`<span class="status failed">Could not save to browser storage — changes may not persist.</span>`, 8000);
    return false;
  }
}

function sortWatched(list, mode = "priority") {
  const titleOf = (w) => (w.best?.title || w.game).toLowerCase();
  const storeOf = (w) => (w.best?.best_store || "").toLowerCase();
  const priceOf = (w) => {
    const b = w.best;
    if (!b) return null;
    if (b.ships_from_abroad && b.landed_price != null) return Number(b.landed_price);
    return b.best_price != null ? Number(b.best_price) : null;
  };
  const inStockOf = (w) => Boolean(w.best?.best_in_stock);

  return [...list].sort((a, b) => {
    if (mode === "price:asc" || mode === "price:desc") {
      const aPrice = priceOf(a);
      const bPrice = priceOf(b);
      if ((aPrice === null) !== (bPrice === null)) return aPrice === null ? 1 : -1;
      if (inStockOf(a) !== inStockOf(b)) return inStockOf(a) ? -1 : 1;
      if (aPrice !== bPrice) return mode === "price:asc" ? aPrice - bPrice : bPrice - aPrice;
      return titleOf(a).localeCompare(titleOf(b));
    }
    if (mode === "title:asc") {
      return titleOf(a).localeCompare(titleOf(b));
    }
    if (mode === "store:asc") {
      const aStore = storeOf(a);
      const bStore = storeOf(b);
      if (!aStore !== !bStore) return aStore ? -1 : 1;
      const cmp = aStore.localeCompare(bStore);
      return cmp !== 0 ? cmp : titleOf(a).localeCompare(titleOf(b));
    }
    if (mode === "target:asc") {
      const aGap = a.target != null && priceOf(a) !== null ? priceOf(a) - a.target : null;
      const bGap = b.target != null && priceOf(b) !== null ? priceOf(b) - b.target : null;
      if ((aGap === null) !== (bGap === null)) return aGap === null ? 1 : -1;
      if (inStockOf(a) !== inStockOf(b)) return inStockOf(a) ? -1 : 1;
      if (aGap !== null && bGap !== null && aGap !== bGap) return aGap - bGap;
      return titleOf(a).localeCompare(titleOf(b));
    }
    // Default ("priority"): newly added deals first, then target hits, lowest ever, in-stock, title.
    const aNew = newDealKeys.has(watchKey(a.game, a.platform));
    const bNew = newDealKeys.has(watchKey(b.game, b.platform));
    if (aNew !== bNew) return aNew ? -1 : 1;
    if (Boolean(a.hit) !== Boolean(b.hit)) return a.hit ? -1 : 1;
    const aLow = Boolean(a.best?.at_lowest);
    const bLow = Boolean(b.best?.at_lowest);
    if (aLow !== bLow) return aLow ? -1 : 1;
    if (inStockOf(a) !== inStockOf(b)) return inStockOf(a) ? -1 : 1;
    return titleOf(a).localeCompare(titleOf(b));
  });
}

const MAX_IMPORT_BYTES = 1024 * 1024;
let watchSeq = 0;
const localItemSeq = new Map();

async function evaluateLocalItem(item) {
  const p = new URLSearchParams({ game: item.game, platform: item.platform, limit: "10" });
  if (item.condition === "NEW") p.set("condition", "NEW");
  if (item.shops === "INDIA") p.set("shops", "INDIA");
  const data = await api(`/api/games?${p.toString()}`);
  const rows = Array.isArray(data?.rows) ? data.rows : [];
  const best = rows.find((r) => r.game === item.game && r.platform === item.platform) ?? null;
  const effectivePrice =
    best?.ships_from_abroad && best?.landed_price != null ? best.landed_price : best?.best_price;
  const hit = Boolean(
    item.target !== null &&
    best &&
    best.best_in_stock &&
    effectivePrice != null &&
    effectivePrice <= item.target
  );
  return { ...item, best, hit };
}

async function evaluateLocalList(items) {
  const out = new Array(items.length);
  let next = 0;
  async function worker() {
    while (next < items.length) {
      const idx = next++;
      out[idx] = await evaluateLocalItem(items[idx]);
    }
  }
  const workers = Array.from({ length: Math.min(LOCAL_EVAL_CONCURRENCY, items.length) }, worker);
  await Promise.all(workers);
  return sortWatched(out);
}

export async function loadWatch() {
  const seq = ++watchSeq;
  let next;
  try {
    next = ADMIN ? await api("/api/watchlist") : await evaluateLocalList(readLocalItems());
  } catch (err) {
    if (seq !== watchSeq) return;
    const watchEl = $("watch");
    if (watchEl) {
      watchEl.innerHTML =
        `<div class="notice error" role="alert"><div><b>Could not read the watchlist.</b> ` +
        `${esc(err.message)}</div></div>`;
    }
    return;
  }
  if (seq !== watchSeq) return;
  watched = next;
  paintWatch();
}

export function paintWatch() {
  if (!$("watch")) return;
  const hits = watched.filter((w) => w.hit);
  // The tab title carries the count, so a hit is visible from another tab.
  document.title = (hits.length ? `(${hits.length}) ` : "") + "SwitchDeals India — Switch & Switch 2 Physical Game Prices";
  $("watchSub").textContent = watched.length
    ? `${watched.length} watched` + (hits.length ? ` · ${hits.length} at or below target` : "")
    : "";
  // Notifying is an extra; painting the panel is the feature. localStorage
  // throws in some privacy modes, and that must never leave the panel blank.
  try { notifyNewHits(hits); } catch { /* the panel below still shows every hit */ }

  // Every save repaints this table, and a save fires on BLUR -- i.e. exactly
  // when Tab has just moved focus to the next control in it. Remember which
  // control that was and put focus back, or a keyboard user lands on <body>.
  const active = document.activeElement;
  // data-cond too: the Any/New pair share classes and game, so without it the
  // refocus would land on "Any" after pressing "New".
  let refocus = null;
  if (active && $("watch").contains(active)) {
    if (active.dataset.game) {
      refocus = `.${[...active.classList].join(".")}[data-game="${CSS.escape(active.dataset.game)}"]` +
        `[data-platform="${CSS.escape(active.dataset.platform)}"]` +
        (active.dataset.cond ? `[data-cond="${CSS.escape(active.dataset.cond)}"]` : "") +
        (active.dataset.shops ? `[data-shops="${CSS.escape(active.dataset.shops)}"]` : "");
    } else if (active.dataset.wfilter) {
      refocus = `#watchFilter button[data-wfilter="${CSS.escape(active.dataset.wfilter)}"]`;
    } else if (active.id === "watchSort") {
      refocus = "#watchSort";
    } else if (active.id === "watchMarkSeen") {
      refocus = '#watchFilter button[data-wfilter="deals"]';
    } else if (active.id === "watchToggle") {
      refocus = "#watchToggle";
    } else if (active.id === "watchClearFilter") {
      refocus = '#watchFilter button[data-wfilter="all"]';
    }
  }

  const watchSection = $("watchSection");
  const exportBtn = $("watchExport");
  const localNotice = $("watchLocalNotice");

  if (!watched.length) {
    syncNewDeals([]);
    if (!ADMIN) {
      if (watchSection) watchSection.classList.add("is-compact-empty");
      if (exportBtn) exportBtn.hidden = true;
      if (localNotice) localNotice.textContent = "Watchlist (0) — Star any game to track prices locally";
      $("watch").innerHTML = "";
    } else {
      $("watch").innerHTML = `<div class="empty compact"><b>Nothing watched yet</b>
        Press ☆ Watch on a game below, then set the price you would pay.</div>`;
    }
    return;
  }

  if (!ADMIN) {
    if (watchSection) watchSection.classList.remove("is-compact-empty");
    if (exportBtn) exportBtn.hidden = false;
    if (localNotice) localNotice.textContent = "Saved in this browser only — export/import JSON to move devices.";
  }

  const deals = watched.filter((w) => w.hit || w.best?.at_lowest);
  syncNewDeals(deals);
  const sortedWatched = sortWatched(watched, watchSort);
  const sortedDeals = sortWatched(deals, watchSort);
  const visible = watchDealsOnly ? sortedDeals : sortedWatched;
  const previewCount = Math.max(WATCH_PREVIEW, visible.filter((w) => w.hit).length);
  const shown = watchExpanded ? visible : visible.slice(0, previewCount);

  const newCount = newDealKeys.size;
  const dealsLabel = newCount
    ? `Deals / At target (${deals.length} · ${newCount} new)`
    : `Deals / At target (${deals.length})`;
  const sortOptionsHtml = WATCH_SORT_OPTIONS.map(
    (o) => `<option value="${esc(o.value)}"${o.value === watchSort ? " selected" : ""}>${esc(o.label)}</option>`
  ).join("");
  const markSeenBtn = newCount
    ? `<button type="button" class="quiet watch-mark-seen" id="watchMarkSeen">Mark seen</button>`
    : "";

  const filterBar = `<div class="watch-toolbar">
    <div class="seg mini" id="watchFilter" role="group" aria-label="Filter watchlist">
      <button type="button" data-wfilter="all" aria-pressed="${!watchDealsOnly}">All (${watched.length})</button>
      <button type="button" data-wfilter="deals" aria-pressed="${watchDealsOnly}">${esc(dealsLabel)}</button>
    </div>
    <select id="watchSort" class="watch-sort" aria-label="Sort watchlist">${sortOptionsHtml}</select>
    ${markSeenBtn}
  </div>`;

  if (!visible.length) {
    $("watch").innerHTML = filterBar +
      `<div class="empty compact"><b>No deals or target hits right now</b>
        None of your ${watched.length} watched games are at target or lowest ever.
        <button type="button" class="linkish" id="watchClearFilter">Show all watched</button></div>`;
    if (refocus) $("watch").querySelector(refocus)?.focus({ preventScroll: true });
    return;
  }

  $("watch").innerHTML = filterBar + `<div class="tablewrap"><table>
    <caption class="visually-hidden">Watched games, best current offer and your target</caption>
    <thead><tr><th class="plain" scope="col">Game</th><th class="plain num" scope="col">Best now</th>
      <th class="plain" scope="col">Where</th>
      <th class="plain" scope="col" title="Which copies count against your target">Copies</th>
      <th class="plain" scope="col" title="India only: leave out imports, priced before customs and shipping">Shops</th>
      <th class="plain num" scope="col">Your target</th>
      <th class="plain" scope="col"><span class="visually-hidden">Remove</span></th></tr></thead>
    <tbody>${shown.map((w) => {
      const b = w.best;
      const title = b ? b.title : w.game;
      // The game the server resolved the watch to: an old key follows its redirect.
      const key = b?.game ?? w.game;
      const priceHtml = b
        ? priceCell(b.best_price, b.lowest_ever, b.at_lowest, "watch-price", b.ships_from_abroad, b.landed_price)
        : '<td class="num price watch-price">—</td>';
      const isNewDeal = newDealKeys.has(watchKey(w.game, w.platform));
      return `<tr class="${w.hit ? "is-deal" : ""}">
        <td class="title-cell watch-title"><div class="clamp"><button type="button" class="linkish name show-game"
             data-game="${esc(key)}" data-platform="${esc(w.platform)}" data-title="${esc(title)}"
             title="View price history and every offer for this game">${esc(title)}</button><span class="meta">${
          w.platform === "SWITCH2" ? '<span class="tag sw2">Switch 2</span>' : ""}${
          isNewDeal ? '<span class="tag new-deal" title="Newly entered Deals / At target since your last visit">New</span>' : ""}${
          w.hit ? '<span class="status ok">at target</span>' : ""}</span></div></td>
        ${priceHtml}
        <td class="watch-where">${b ? `<a href="${safeHref(b.best_url)}" target="_blank" rel="noopener">${esc(b.best_store)}</a>` +
              `${importBadge(b.ships_from_abroad)}<span class="meta">${tags({ region: b.best_region, condition: b.best_condition,
                                           in_stock: b.best_in_stock })}</span>`
            : '<span class="muted">No offers right now</span>'}</td>
        <td class="watch-cond">${conditionToggle(w, title)}</td>
        <td class="watch-shops">${shopsToggle(w, title)}</td>
        <td class="num watch-target"><input class="target" type="number" inputmode="numeric" min="1" step="1"
             value="${w.target ?? ""}" placeholder="₹ any" data-game="${esc(w.game)}"
             data-platform="${esc(w.platform)}" aria-label="Target price for ${esc(title)}"></td>
        <td class="watch-remove"><button class="quiet unwatch" type="button" data-game="${esc(w.game)}"
             data-platform="${esc(w.platform)}" aria-label="Stop watching ${esc(title)}">Remove</button></td>
      </tr>`;
    }).join("")}</tbody></table>
    ${visible.length > previewCount
      ? `<button class="showall" id="watchToggle" type="button" aria-expanded="${watchExpanded}">` +
        (watchExpanded ? "Show fewer" : `Show all ${visible.length} watched`) + `</button>`
      : ""}</div>`;
  if (refocus) $("watch").querySelector(refocus)?.focus({ preventScroll: true });
}

/** Any / New only, per watched game: whether a pre-owned copy can satisfy the
 *  target. The same segmented control as the toolbar's console and condition
 *  filters, so it reads as a choice of two rather than a button. */
function conditionToggle(w, title) {
  const button = (value, label) =>
    `<button type="button" class="cond" data-cond="${value}" data-game="${esc(w.game)}" ` +
    `data-platform="${esc(w.platform)}" aria-pressed="${w.condition === value}">${label}</button>`;
  return `<div class="seg mini" role="group" aria-label="Copies that count for ${esc(title)}">` +
    button("ANY", "Any") + button("NEW", "New only") + `</div>`;
}

/** All shops / India only, per watched game. India only leaves out shops that
 *  ship from abroad (Play-Asia): their price is before customs and shipping,
 *  so it would look cheapest and set off alerts it shouldn't. */
function shopsToggle(w, title) {
  const button = (value, label) =>
    `<button type="button" class="shops" data-shops="${value}" data-game="${esc(w.game)}" ` +
    `data-platform="${esc(w.platform)}" aria-pressed="${w.shops === value}">${label}</button>`;
  return `<div class="seg mini" role="group" aria-label="Shops that count for ${esc(title)}">` +
    button("ALL", "All") + button("INDIA", "India only") + `</div>`;
}

/** A field left ``undefined`` is not sent, and the server then KEEPS it. So
 *  the target box (no condition) and the two toggles (no target) never
 *  overwrite each other -- not even when one's request is still in flight
 *  while the other's is sent. ``null`` target is sent: it means "no target". */
export async function saveWatch(game, platform, target, condition, shops) {
  if (ADMIN) {
    const body = { game, platform };
    if (target !== undefined) body.target = target;
    if (condition) body.condition = condition;
    if (shops) body.shops = shops;
    watched = await api("/api/watchlist", {
      method: "PUT",
      headers: { "content-type": "application/json" },
      body: JSON.stringify(body),
    });
    paintWatch();
    return;
  }

  const items = rawItemsFromWatched();
  const idx = items.findIndex((w) => w.game === game && w.platform === platform);
  let candidate;
  if (idx >= 0) {
    const prev = items[idx];
    candidate = {
      game,
      platform,
      target: target === undefined ? prev.target : target,
      condition: condition || prev.condition || "ANY",
      shops: shops || prev.shops || "ALL",
    };
  } else {
    if (items.length >= MAX_LOCAL_WATCH) {
      throw new Error(`Watchlist is full (max ${MAX_LOCAL_WATCH} games).`);
    }
    candidate = {
      game,
      platform,
      target: target === undefined ? null : target,
      condition: condition || "ANY",
      shops: shops || "ALL",
    };
  }

  const updated = normalizeLocalEntry(candidate);
  if (!updated) {
    throw new Error("Target price must be between ₹1 and ₹1,00,000.");
  }

  // Update in-memory watched synchronously before awaiting network so back-to-back
  // edits (e.g. typing a target then clicking "New only") never clobber each other.
  const k = watchKey(game, platform);
  const mySeq = ++watchSeq;
  localItemSeq.set(k, mySeq);

  const prevWatched = watched.map((w) => ({ ...w }));
  const wIdx = watched.findIndex((w) => w.game === game && w.platform === platform);
  const optimistic = wIdx >= 0
    ? { ...watched[wIdx], ...updated }
    : { ...updated, best: null, hit: false };
  if (wIdx >= 0) watched[wIdx] = optimistic;
  else watched.push(optimistic);

  if (!writeLocalItems(rawItemsFromWatched())) {
    watched = prevWatched;
    throw new Error("Browser storage is unavailable or full.");
  }

  const evaluated = await evaluateLocalItem(updated);
  if (localItemSeq.get(k) !== mySeq) return;
  const curIdx = watched.findIndex((w) => w.game === game && w.platform === platform);
  if (curIdx < 0) return;
  watched[curIdx] = evaluated;
  paintWatch();
}

export async function dropWatch(game, platform) {
  // Remember the entry first: unwatching used to throw a typed-in target away
  // with no way back, one mis-click on ★ from losing it for good.
  // An exact watch first: with both an old-key watch that resolves to this
  // game and a direct one on it, ★ must remove the direct one.
  const previous = watched.find((w) => w.game === game && w.platform === platform)
    ?? watched.find((w) => w.best?.game === game && w.platform === platform);
  // Delete by the STORED key: a ☆ in the table carries the game's current key.
  game = previous?.game ?? game;
  if (ADMIN) {
    watched = await api(`/api/watchlist?${new URLSearchParams({ game, platform })}`, { method: "DELETE" });
  } else {
    const k = watchKey(game, platform);
    localItemSeq.set(k, ++watchSeq);
    watched = watched.filter((w) => !(w.game === game && w.platform === platform));
    if (!writeLocalItems(rawItemsFromWatched())) return;
  }
  paintWatch();
  if (!previous) return;
  const name = previous.best?.title || game;
  watchNote(`Stopped watching ${esc(name)}. <button type="button" class="linkish" id="undoWatch">Undo</button>`,
            12000);
  // "Remove" deletes the very button that had focus, which drops a keyboard
  // user onto <body>. Undo is the natural next stop, so land there instead.
  // (Unwatching via ☆ in the table keeps its button, so focus is left alone.)
  const undoBtn = $("undoWatch");
  if (!undoBtn) return;
  if (!document.activeElement || document.activeElement === document.body) undoBtn.focus();
  undoBtn.addEventListener("click", async () => {
    watchNote("");
    try {
      // The condition explicitly: the entry was deleted, so the server has no
      // setting left to keep, and "New only" would quietly come back as Any.
      await saveWatch(game, platform, previous.target ?? null, previous.condition, previous.shops);
      syncWatchButtons();
      watchNote(`<span class="status ok">Watching ${esc(name)} again</span>`);
    } catch (err) {
      watchNote(`<span class="status failed">Could not undo: ${esc(err.message)}</span>`);
    }
  });
}

let watchNoteTimer;
/** One short-lived message beside the watchlist heading. Replaces any earlier
 *  one, so a quick second action never leaves a stale "Undo" pointing at the
 *  wrong game. ``html`` must already be escaped. */
export function watchNote(html, ms = 4000) {
  const el = $("watchNote");
  if (!el) return;
  clearTimeout(watchNoteTimer);
  el.innerHTML = html;
  if (html) watchNoteTimer = setTimeout(() => { el.innerHTML = ""; }, ms);
}

/** Re-label every ☆ for one game wherever it appears, without repainting the
 *  table -- a repaint would collapse whatever rows the user had opened. */
export function syncWatchButtons() {
  const keys = watchedKeys();
  document.querySelectorAll("button.watch").forEach((b) => {
    const on = keys.has(watchKey(b.dataset.game, b.dataset.platform));
    b.setAttribute("aria-pressed", String(on));
    b.textContent = on ? "★ Watching" : "☆ Watch";
  });
}

/** A desktop notification for each NEWLY hit target, if the user allowed it.
 *  "Newly" is remembered across reloads, or every page load would re-announce
 *  the same hit until it stopped being one. */
function notifyNewHits(hits) {
  const seen = new Set(JSON.parse(localStorage.getItem("notifiedHits") || "[]"));
  const now = hits.map((w) => watchKey(w.game, w.platform));
  if ("Notification" in window && Notification.permission === "granted") {
    for (const w of hits) {
      if (seen.has(watchKey(w.game, w.platform))) continue;
      new Notification(`${w.best.title}: ${inr(w.best.best_price)}`,
        { body: `At or below your ${inr(w.target)} target, at ${w.best.best_store}.` });
    }
  }
  // Only CURRENT hits are kept, so a game that drops back under target later
  // is announced again rather than silenced forever.
  localStorage.setItem("notifiedHits", JSON.stringify(now));
}

export function initWatchlist({ onOpenDrawer }) {
  $("watch").addEventListener("change", async (e) => {
    const sortSelect = e.target.closest("#watchSort");
    if (sortSelect) {
      const next = sortSelect.value;
      if (WATCH_SORT_OPTIONS.some((o) => o.value === next)) {
        watchSort = next;
        try { localStorage.setItem(WATCH_SORT_KEY, watchSort); } catch { /* ignore */ }
        paintWatch();
      }
      return;
    }

    const input = e.target.closest("input.target");
    if (!input) return;
    // A number field reports "" for text it cannot parse ("4,500", "4k"), which
    // would read below as "no target" and silently WIPE the saved one.
    if (input.validity.badInput) {
      input.setCustomValidity("Enter the price as a plain number, e.g. 4500");
      input.reportValidity();
      return;
    }
    const value = input.value.trim() === "" ? null : Number(input.value);
    if (value !== null && !(value > 0)) {
      input.setCustomValidity("Enter a price above zero");
      input.reportValidity();
      return;
    }
    input.setCustomValidity("");
    try {
      await saveWatch(input.dataset.game, input.dataset.platform, value);
      // It saves on blur with no button, so say so -- otherwise nothing on
      // screen tells the user the number they typed was kept.
      watchNote(`<span class="status ok">${value === null ? "Target cleared" : `Target ${inr(value)} saved`}</span>`);
    } catch (err) {
      input.setCustomValidity(err.message);
      input.reportValidity();
    }
  });

  $("watch").addEventListener("click", async (e) => {
    const condBtn = e.target.closest("button.cond");
    if (condBtn) {
      if (condBtn.getAttribute("aria-pressed") === "true") return;
      const { game, platform, cond } = condBtn.dataset;
      try {
        await saveWatch(game, platform, undefined, cond);
        watchNote(`<span class="status ok">${cond === "NEW" ? "Counting new copies only" : "Counting any copy"}</span>`);
      } catch (err) {
        watchNote(`<span class="status failed">Could not change it: ${esc(err.message)}</span>`);
      }
      return;
    }

    const shopsBtn = e.target.closest("button.shops");
    if (shopsBtn) {
      if (shopsBtn.getAttribute("aria-pressed") === "true") return;
      const { game, platform, shops } = shopsBtn.dataset;
      try {
        await saveWatch(game, platform, undefined, undefined, shops);
        watchNote(`<span class="status ok">${shops === "INDIA" ? "Counting Indian shops only" : "Counting every shop"}</span>`);
      } catch (err) {
        watchNote(`<span class="status failed">Could not change it: ${esc(err.message)}</span>`);
      }
      return;
    }

    const filterBtn = e.target.closest("button[data-wfilter]");
    if (filterBtn) {
      const next = filterBtn.dataset.wfilter === "deals";
      if (next !== watchDealsOnly) {
        watchDealsOnly = next;
        watchExpanded = false;
        paintWatch();
      }
      return;
    }

    if (e.target.closest("#watchMarkSeen")) {
      markDealsSeen();
      paintWatch();
      return;
    }

    if (e.target.closest("#watchClearFilter")) {
      watchDealsOnly = false;
      watchExpanded = false;
      paintWatch();
      return;
    }

    if (e.target.closest("#watchToggle")) {
      watchExpanded = !watchExpanded;
      paintWatch();
      if (!watchExpanded) $("watchHead").scrollIntoView({ block: "nearest" });
      return;
    }

    const unwatchBtn = e.target.closest("button.unwatch");
    if (unwatchBtn) {
      try {
        await dropWatch(unwatchBtn.dataset.game, unwatchBtn.dataset.platform);
      } catch (err) {
        alert(`Could not update the watchlist: ${err.message}`);
      }
      syncWatchButtons();
      return;
    }

    const showBtn = e.target.closest("button.show-game");
    if (showBtn && onOpenDrawer) {
      const item = getWatchedItem(showBtn.dataset.game, showBtn.dataset.platform);
      const b = item?.best;
      onOpenDrawer({
        game: showBtn.dataset.game,
        platform: showBtn.dataset.platform,
        title: showBtn.dataset.title,
        imageUrl: b?.image_url ?? null,
        bestPrice: b?.best_price ?? null,
        lowestEver: b?.lowest_ever ?? null,
        atLowest: Boolean(b?.at_lowest),
        shipsFromAbroad: Boolean(b?.ships_from_abroad),
        landedPrice: b?.landed_price ?? null,
        triggerEl: showBtn,
      });
    }
  });

  const exportBtn = $("watchExport");
  if (exportBtn) {
    exportBtn.addEventListener("click", () => {
      const payload = rawItemsFromWatched();
      const blob = new Blob([JSON.stringify(payload, null, 2)], { type: "application/json" });
      const url = URL.createObjectURL(blob);
      const link = document.createElement("a");
      link.href = url;
      link.download = "switch-tracker-watchlist.json";
      document.body.appendChild(link);
      link.click();
      link.remove();
      setTimeout(() => URL.revokeObjectURL(url), 1000);
      watchNote(
        `<span class="status ok">Exported ${payload.length} watched ${payload.length === 1 ? "game" : "games"}</span>`
      );
    });
  }

  const importBtn = $("watchImport");
  const importFile = $("watchImportFile");
  if (importBtn && importFile) {
    importBtn.addEventListener("click", () => importFile.click());
    importFile.addEventListener("change", async () => {
      const file = importFile.files?.[0];
      importFile.value = "";
      if (!file) return;
      if (file.size > MAX_IMPORT_BYTES) {
        watchNote(`<span class="status failed">Import failed: file is too large (max 1 MB).</span>`, 6000);
        return;
      }

      let parsed;
      try {
        parsed = JSON.parse(await file.text());
      } catch {
        watchNote(`<span class="status failed">Import failed: file is not valid JSON.</span>`, 6000);
        return;
      }

      if (!Array.isArray(parsed)) {
        watchNote(`<span class="status failed">Import failed: expected a JSON array of watched games.</span>`, 6000);
        return;
      }

      const incoming = [];
      for (let i = 0; i < parsed.length; i++) {
        const clean = normalizeLocalEntry(parsed[i]);
        if (!clean) {
          watchNote(
            `<span class="status failed">Import failed: entry #${i + 1} has invalid game, platform, target, condition, or shops.</span>`,
            6000
          );
          return;
        }
        incoming.push(clean);
      }

      const merged = new Map();
      for (const item of rawItemsFromWatched()) {
        merged.set(watchKey(item.game, item.platform), item);
      }
      let importedCount = 0;
      let skippedCount = 0;
      for (const item of incoming) {
        const k = watchKey(item.game, item.platform);
        if (!merged.has(k) && merged.size >= MAX_LOCAL_WATCH) {
          skippedCount++;
          continue;
        }
        merged.set(k, item);
        importedCount++;
      }

      const saved = writeLocalItems([...merged.values()]);
      if (!saved) return;
      await loadWatch();
      syncWatchButtons();
      const skipNote = skippedCount ? ` (${skippedCount} skipped: limit ${MAX_LOCAL_WATCH})` : "";
      watchNote(
        `<span class="status ok">Imported ${importedCount} watched ${importedCount === 1 ? "game" : "games"}${skipNote}</span>`
      );
    });
  }
}
