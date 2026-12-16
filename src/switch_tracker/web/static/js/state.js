import { $ } from "./dom.js";

export const ADMIN = document.body.dataset.admin === "true";
export const BASE = document.body.dataset.base || "";
export const ACTIVE_RUN = JSON.parse(document.body.dataset.activeRun || "null");

// store and region are SETS. platform and condition stay single-valued -- their
// controls are three-way segments whose first option already means "all".
// `game` is a match key (one game's offers, exactly -- a text search would miss
// a shop that spells it differently); `gameTitle` is only what its chip says.
export const BLANK = {
  q: "",
  platform: "",
  condition: "",
  shops: "",
  region: [],
  store: [],
  inStock: false,
  game: "",
  gameTitle: "",
  sort: "offers",
  dir: "desc",
  offset: 0,
};

export const LAYOUT_STORAGE_KEY = "switch-tracker:layout";

// `view` and `layout` live outside BLANK: "Reset all" clears filters, not view/layout.
export const state = { ...BLANK, region: [], store: [], view: "games", layout: "table" };

/** Cross-module runtime caches shared between boot, movers, and catalog. */
export const shared = {
  /** listing id -> its most recent price movement from /api/movers. */
  movementById: new Map(),
  rows: [],
  facets: { stores: [], regions: [] },
};

/** The expand column. Its header is named for screen readers only: a visible
 *  "Details" label over a column of ▸ glyphs is noise. */
export const EXPAND_COL = { key: null, label: "Details", hideLabel: true };

/** One row per game -- the cheapest copy you can actually buy, and where. */
export const GAME_COLS = [
  EXPAND_COL,
  { key: "title", label: "Game", sortable: true },
  {
    key: "price",
    label: "Best price",
    sortable: true,
    num: true,
    hint: "Cheapest in-stock offer; an out-of-stock price only when nothing is in stock",
  },
  { key: null, label: "Where" },
  { key: "offers", label: "Offers", sortable: true, num: true, hint: "Listings across every store" },
  { key: null, label: "Watch", hideLabel: true },
];

export const COLS = [
  EXPAND_COL,
  { key: "title", label: "Title", sortable: true },
  { key: "store", label: "Store", sortable: true },
  { key: null, label: "Native", num: true },
  { key: "price", label: "INR", sortable: true, num: true },
  {
    key: "change",
    label: "Change",
    sortable: true,
    num: true,
    hint: "Movement since the previous run, where known",
  },
];

export const colsFor = (view) => (view === "games" ? GAME_COLS : COLS);

/** Sorts that exist in the view's sort dropdown even without a dedicated table column. */
const EXTRA_SORTS = { games: new Set(["deal"]), listings: new Set() };

export const isValidSort = (view, sort) =>
  colsFor(view).some((c) => c.sortable && c.key === sort) ||
  Boolean(EXTRA_SORTS[view]?.has(sort));

/** The filters alone, without sort or paging. Shared by the main table and by
 *  a game's expanded offers, so expanding a row lists exactly the offers its
 *  "Offers" count was computed from. */
export function filterParams() {
  const p = new URLSearchParams();
  if (state.q) p.set("q", state.q);
  for (const k of ["platform", "condition", "shops"]) if (state[k]) p.set(k, state[k]);
  // Comma-separated, matching /actions/collect?only=a,b -- one encoding for
  // "a set of ids" across the whole app. A single value produces ?store=x,
  // so old bookmarks keep working.
  for (const k of ["store", "region"]) if (state[k].length) p.set(k, state[k].join(","));
  if (state.inStock) p.set("in_stock", "true");
  if (state.game) p.set("game", state.game);
  return p;
}

/** What the address bar carries: the filters, plus sort and view when they
 *  are not the defaults. Never offset/limit -- a bookmark is a question, not
 *  a scroll position. */
export function pageParams() {
  const p = filterParams();
  if (!ADMIN) {
    if (state.inStock) p.delete("in_stock");
    else p.set("in_stock", "0");
  }
  const defaultSort = state.view === "games" ? BLANK.sort : "price";
  const defaultDir = state.view === "games" ? BLANK.dir : "asc";
  if (state.sort !== defaultSort || state.dir !== defaultDir) {
    p.set("sort", state.sort);
    p.set("dir", state.dir);
  }
  if (state.view !== "games") p.set("view", state.view);
  if (state.view === "games" && state.layout === "grid") p.set("layout", "grid");
  return p;
}

/** The reverse, once at load: location.search into `state` and the controls.
 *  Anything not offered by a control is ignored; unknown stores/regions are
 *  dropped by loadFacets once it knows what exists. */
export function readUrl() {
  const p = new URLSearchParams(location.search);
  const pick = (id, value) =>
    [...$(id).querySelectorAll("button")].find((b) => b.dataset.v === value);
  for (const id of ["view", "platform", "condition", "shops"]) {
    let raw = p.get(id);
    if (id === "shops" && !raw && p.get("india_only") === "true") raw = "INDIA";
    const chosen = pick(id, raw ?? (id === "view" ? state.view : ""));
    if (!chosen) continue;
    state[id] = chosen.dataset.v;
    $(id).querySelectorAll("button").forEach((b) =>
      b.setAttribute("aria-pressed", String(b === chosen))
    );
  }
  state.q = (p.get("q") ?? "").trim();
  $("q").value = state.q;
  const rawInStock = p.get("in_stock");
  if (ADMIN) {
    state.inStock = rawInStock === "true" || rawInStock === "1";
  } else {
    state.inStock = rawInStock === null ? true : rawInStock === "true" || rawInStock === "1";
  }
  $("stock").checked = state.inStock;
  // Sent only as a query value and shown through esc(), like the search text.
  state.game = (p.get("game") ?? "").trim();
  state.gameTitle = state.game;
  for (const key of ["store", "region"]) {
    state[key] = (p.get(key) ?? "").split(",").filter(Boolean);
  }
  if (isValidSort(state.view, p.get("sort"))) {
    state.sort = p.get("sort");
  }
  if (p.get("dir") === "asc" || p.get("dir") === "desc") state.dir = p.get("dir");
  if (!isValidSort(state.view, state.sort)) {
    state.sort = "price";
    state.dir = "asc";
  }
  let savedLayout = "";
  try {
    savedLayout = localStorage.getItem(LAYOUT_STORAGE_KEY) || "";
  } catch { /* ignore storage errors in restricted contexts */ }
  const urlLayout = p.get("layout");
  state.layout = urlLayout === "grid" || urlLayout === "table"
    ? urlLayout
    : (savedLayout === "grid" ? "grid" : "table");
  const layoutEl = $("layout");
  if (layoutEl) {
    layoutEl.hidden = state.view !== "games";
    layoutEl.querySelectorAll("button").forEach((b) =>
      b.setAttribute("aria-pressed", String(b.dataset.v === state.layout))
    );
  }
}

export function queryString() {
  const p = filterParams();
  p.set("sort", state.sort);
  p.set("dir", state.dir);
  p.set("limit", "100");
  p.set("offset", String(state.offset));
  return p.toString();
}
