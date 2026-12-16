import {
  $, esc, safeHref, num, inr, fmtDate, skeleton, importBadge, landedNote, tags, priceCell, gameThumb,
} from "./dom.js";
import { api } from "./api.js";
import {
  state, BLANK, shared, COLS, colsFor, isValidSort, filterParams, pageParams, queryString, LAYOUT_STORAGE_KEY,
} from "./state.js";
import { watchedKeys, watchKey, watchButton, saveWatch, dropWatch, syncWatchButtons } from "./watchlist.js";
import { openDrawer } from "./drawer.js";

/** Build one checkbox per value that actually exists in the data. */
function fillBoxes(containerId, key, items) {
  const box = $(containerId);
  // Counts refresh while the popover is open, right after a tick. Put focus
  // back on that box, or a keyboard user is dropped onto <body> mid-list.
  const focused = box.contains(document.activeElement) ? document.activeElement.value : null;
  box.innerHTML = "";
  for (const item of items) {
    const label = document.createElement("label");
    label.className = "check";
    label.innerHTML =
      `<input type="checkbox" data-filter="${key}" value="${esc(item.value)}">` +
      `<span>${esc(item.label)} <span class="muted">(${item.n})</span></span>`;
    box.appendChild(label);
  }
  if (focused !== null) box.querySelector(`input[value="${CSS.escape(focused)}"]`)?.focus();
}

export function syncChosen(key) {
  const badge = document.querySelector(`.chosen[data-for="${key}"]`);
  if (badge) badge.textContent = state[key].length ? `(${state[key].length})` : "";
}

/** The active-filter chip row. Every chip removes exactly one condition, so
 *  narrowing a search is never a one-way door the user has to hunt to undo. */
export function paintChips() {
  const labelFor = (key, value) => {
    const list = key === "store" ? shared.facets.stores : shared.facets.regions;
    const hit = list.find((x) => (key === "store" ? x.id : x.region) === value);
    return hit ? (key === "store" ? hit.name : hit.region) : value;
  };
  const chips = [];
  const push = (kind, label, value) =>
    chips.push(
      `<span class="chip"><span>${esc(kind)}</span> <b>${esc(label)}</b>` +
        `<button type="button" data-chip="${esc(kind)}" data-value="${esc(value ?? "")}"` +
        ` aria-label="Remove filter ${esc(kind)} ${esc(label)}">×</button></span>`
    );

  if (state.game) push("game", state.gameTitle || state.game);
  if (state.q) push("search", state.q);
  if (state.platform) push("console", state.platform === "SWITCH2" ? "Switch 2" : "Switch");
  if (state.condition) push("condition", state.condition === "NEW" ? "New" : "Pre-owned");
  if (state.shops === "INDIA") push("shops", "India only");
  if (state.inStock) push("stock", "In stock only");
  for (const v of state.store) push("store", labelFor("store", v), v);
  for (const v of state.region) push("region", labelFor("region", v), v);

  $("chips").innerHTML = chips.length
    ? chips.join("") + `<button type="button" class="linkish" id="clearAll">Clear all</button>`
    : "";
  syncMobileFiltersToggle();
  syncQuickPills();
}

export function syncLayoutControls() {
  const layoutEl = $("layout");
  if (!layoutEl) return;
  const isGames = state.view === "games";
  layoutEl.hidden = !isGames;
  layoutEl.querySelectorAll("button").forEach((b) =>
    b.setAttribute("aria-pressed", String(b.dataset.v === state.layout))
  );
  $("listingsSection")?.classList.toggle("is-games", isGames);
  $("listingsSection")?.classList.toggle("is-grid", isGames && state.layout === "grid");
}

export function syncQuickPills() {
  const bar = $("quickPills");
  if (!bar) return;
  bar.hidden = state.view !== "games";
  const active = {
    india: state.shops === "INDIA",
    switch2: state.platform === "SWITCH2",
    new: state.condition === "NEW",
    stock: Boolean(state.inStock),
  };
  bar.querySelectorAll("button[data-pill]").forEach((b) => {
    b.setAttribute("aria-pressed", String(Boolean(active[b.dataset.pill])));
  });
}

export function syncMobileFiltersToggle() {
  const btn = $("mobileFiltersToggle");
  if (!btn) return;
  const count =
    (state.platform ? 1 : 0) +
    (state.condition ? 1 : 0) +
    (state.shops ? 1 : 0) +
    (state.inStock ? 1 : 0) +
    state.store.length +
    state.region.length;
  btn.textContent = count ? `Filters (${count})` : "Filters";
}

/** The filters the facet counts on screen were computed under; search()
 *  refetches when they differ. facetSeq is searchSeq's guard, for facets. */
let facetsKey = null;
let facetSeq = 0;

export async function loadFacets() {
  const seq = ++facetSeq;
  facetsKey = filterParams().toString();
  const data = await api("/api/facets?" + facetsKey);
  if (seq !== facetSeq) return;
  shared.facets = data;
  // A value from a hand-edited or stale URL that is not in the data is dropped,
  // not kept as a filter that can only ever match nothing.
  state.store = state.store.filter((v) => shared.facets.stores.some((s) => s.id === v));
  state.region = state.region.filter((v) => shared.facets.regions.some((r) => r.region === v));
  fillBoxes(
    "storeBoxes",
    "store",
    shared.facets.stores.map((s) => ({ value: s.id, label: s.name, n: s.n }))
  );
  fillBoxes(
    "regionBoxes",
    "region",
    shared.facets.regions.map((r) => ({ value: r.region, label: r.region, n: r.n }))
  );
  // Rebuilt boxes start unticked; re-tick the active filters so a reload after
  // a collection does not show "Store (2)" over an empty list of ticks.
  for (const [containerId, key] of [["storeBoxes", "store"], ["regionBoxes", "region"]]) {
    $(containerId).querySelectorAll("input").forEach((b) => {
      b.checked = state[key].includes(b.value);
    });
  }
  syncChosen("store");
  syncChosen("region");
}

function clearFilter(key) {
  const containerId = key === "store" ? "storeBoxes" : "regionBoxes";
  $(containerId).querySelectorAll("input:checked").forEach((b) => {
    b.checked = false;
  });
  state[key] = [];
  syncChosen(key);
}

function headerCell(col) {
  const cls = col.num ? " num" : "";
  if (!col.sortable) {
    const hint = col.hint ? ` title="${esc(col.hint)}"` : "";
    const label = col.hideLabel
      ? `<span class="visually-hidden">${esc(col.label)}</span>`
      : esc(col.label);
    return `<th class="plain${cls}" scope="col"${hint}>${label}</th>`;
  }
  const active = state.sort === col.key;
  const dir = state.dir === "asc" ? "ascending" : "descending";
  // A real <button>, so the control is in the tab order and announced as a
  // control. aria-sort lives on the <th>, which is where assistive technology
  // looks for it.
  return `<th class="${cls.trim()}" scope="col"${active ? ` aria-sort="${dir}"` : ""}>
    <button class="sort" type="button" data-sort="${col.key}"${col.hint ? ` title="${esc(col.hint)}"` : ""}>
      <span>${esc(col.label)}</span>
      <span class="arrow" aria-hidden="true">${active ? (state.dir === "asc" ? "▲" : "▼") : ""}</span>
    </button></th>`;
}

function deltaCell(row) {
  const moved = shared.movementById.get(row.id);

  // queries.py now returns change_pct for every listing that has
  // a previous observation. Fall back to /api/movers for compatibility.
  const pct = row.change_pct ?? moved?.pct;

  if (pct === null || pct === undefined || pct === 0) {
    return `<td class="num dim listing-change">—</td>`;
  }

  const down = pct < 0;
  const title = moved ? ` title="was ${inr(moved.prev_price)}"` : "";

  return `<td class="num listing-change"><span class="delta ${down ? "down" : "up"}"${title}>` +
    `${Math.abs(pct) < 0.05 ? "<0.1" : Math.abs(pct).toFixed(1)}%</span></td>`;
}

/** The ▸ control that opens a detail row under its own row. A real button with
 *  aria-expanded, so the state is announced and Enter/Space work for free. */
const expander = (kind, attrs, label, extraClass = "") =>
  `<td class="expand-cell${extraClass ? " " + extraClass : ""}"><button class="expand" type="button" aria-expanded="false" ` +
  `data-kind="${kind}" ${attrs} aria-label="${esc(label)}"></button></td>`;

function listingRowHtml(r) {
  const moved = shared.movementById.get(r.id);
  const isDeal = moved && moved.pct < 0 && !moved.fx_suspect;
  const landed = landedNote(r.inr_price, r.ships_from_abroad, r.landed_price);
  return `<tr class="${isDeal ? "is-deal" : ""}">
      ${expander("history", `data-id="${r.id}"`, `Price history for ${r.raw_title} at ${r.store}`, "listing-expand")}
      <td class="title-cell listing-title"><div class="clamp">
        <a class="name" href="${safeHref(r.url)}" target="_blank" rel="noopener">${esc(r.raw_title)}</a><span class="meta">${
          tags(r)}</span></div></td>
      <td class="listing-store">${esc(r.store)}${importBadge(r.ships_from_abroad)}</td>
      <td class="num dim listing-native">${r.native_currency !== "INR"
        ? esc(r.native_currency) + " " + num(r.native_price) : ""}</td>
      <td class="num price listing-price">${inr(r.inr_price)}${landed ? `<span class="price-note">${landed}</span>` : ""}</td>
      ${deltaCell(r)}
    </tr>`;
}

/** "3 stores" when every offer is a different shop -- the common case -- and
 *  "4 offers · 3 stores" only when one shop lists it twice (new + pre-owned). */
const offersLabel = (g) => {
  const stores = `${num(g.stores)} ${g.stores === 1 ? "store" : "stores"}`;
  return g.offers === g.stores ? stores : `${num(g.offers)} offers<span class="dim"> · ${stores}</span>`;
};

/** Concise deal tag: savings vs other stores first, else historical drop when sorting by Best deals. */
function dealBadge(g) {
  if (g.deal_savings_pct !== null && g.deal_savings_pct !== undefined && g.deal_savings_pct >= 1) {
    const pct = Math.round(g.deal_savings_pct);
    const title = g.deal_peer_price
      ? `Next lowest in-stock store (landed): ${inr(g.deal_peer_price)}`
      : "Cheaper than other in-stock stores (incl. ~31% import customs)";
    return `<span class="tag deal" title="${esc(title)}">−${pct}% vs others</span>`;
  }
  if (
    state.sort === "deal" &&
    !g.at_lowest &&
    g.history_drop_pct !== null &&
    g.history_drop_pct !== undefined &&
    g.history_drop_pct >= 5
  ) {
    const pct = Math.round(g.history_drop_pct);
    return `<span class="tag deal" title="Below its recorded historical high">−${pct}% off high</span>`;
  }
  return "";
}

function gameRowHtml(g) {
  const watching = watchedKeys().has(watchKey(g.game, g.platform));
  const best = {
    platform: g.platform,
    region: g.best_region,
    condition: g.best_condition,
    in_stock: g.best_in_stock,
  };
  return `<tr>
      ${expander("offers", `data-game="${esc(g.game)}" data-platform="${esc(g.platform)}"`,
                 `Every offer for ${g.title}`, "game-expand")}
      <td class="title-cell game-title"><div class="game-title-wrap">
        ${gameThumb(g.image_url, g.title, "game-thumb")}
        <div class="clamp"><button type="button" class="linkish name open-drawer"
          data-game="${esc(g.game)}" data-platform="${esc(g.platform)}"
          data-title="${esc(g.title)}" data-image="${esc(g.image_url || "")}"
          data-best="${esc(g.best_price ?? "")}" data-lowest="${esc(g.lowest_ever ?? "")}"
          data-at-lowest="${g.at_lowest ? "1" : ""}" data-abroad="${g.ships_from_abroad ? "1" : ""}"
          data-landed="${esc(g.landed_price ?? "")}"
          title="View price history and store offers">${esc(g.title)}</button><span class="meta">${
          g.platform === "SWITCH2" ? '<span class="tag sw2">Switch 2</span>' : ""}</span></div>
      </div></td>
      ${priceCell(g.best_price, g.lowest_ever, g.at_lowest, "game-price", g.ships_from_abroad, g.landed_price)}
      <td class="game-where"><a href="${safeHref(g.best_url)}" target="_blank" rel="noopener">${esc(g.best_store)}</a>` +
      `${importBadge(g.ships_from_abroad)}<span class="meta">${tags({ ...best, platform: "" })}${dealBadge(g)}</span></td>
      <td class="num game-offers">${offersLabel(g)}</td>
      <td class="game-watch">${watchButton(g.game, g.platform, watching)}</td>
    </tr>`;
}

function gameCardHtml(g) {
  const watching = watchedKeys().has(watchKey(g.game, g.platform));
  const lowestNote = !g.at_lowest && g.lowest_ever !== null && g.lowest_ever !== undefined &&
    g.best_price !== null && g.lowest_ever < g.best_price
    ? `<span class="game-card-lowest">lowest ${inr(g.lowest_ever)}</span>`
    : "";
  const extraTags =
    (g.best_condition === "PRE_OWNED" ? '<span class="tag used">pre-owned</span>' : "") +
    (g.best_region && g.best_region !== "IN" ? `<span class="tag">${esc(g.best_region)}</span>` : "");
  const badges =
    (g.platform === "SWITCH2" ? '<span class="tag sw2">Switch 2</span>' : "") +
    dealBadge(g) +
    (g.at_lowest ? '<span class="tag low">Lowest ever</span>' : "") +
    (!g.best_in_stock ? '<span class="tag oos">Out of stock</span>' : "");
  const cardLanded = landedNote(g.best_price, g.ships_from_abroad, g.landed_price);
  return `<article class="game-card${g.at_lowest ? " is-lowest" : ""}">
      <button type="button" class="game-card-trigger open-drawer"
        data-game="${esc(g.game)}" data-platform="${esc(g.platform)}"
        data-title="${esc(g.title)}" data-image="${esc(g.image_url || "")}"
        data-best="${esc(g.best_price ?? "")}" data-lowest="${esc(g.lowest_ever ?? "")}"
        data-at-lowest="${g.at_lowest ? "1" : ""}" data-abroad="${g.ships_from_abroad ? "1" : ""}"
        data-landed="${esc(g.landed_price ?? "")}"
        title="View price history and store offers">
        <div class="game-card-media">
          ${gameThumb(g.image_url, g.title, "card-thumb")}
          ${badges ? `<div class="game-card-badges">${badges}</div>` : ""}
        </div>
        <span class="game-card-title">${esc(g.title)}</span>
      </button>
      <div class="game-card-body">
        <div class="game-card-price-row">
          <span class="game-card-price">${inr(g.best_price)}</span>
          ${lowestNote}
        </div>
        ${cardLanded ? `<div class="game-card-landed">${cardLanded}</div>` : ""}
        <div class="game-card-store">
          <a href="${safeHref(g.best_url)}" target="_blank" rel="noopener">${esc(g.best_store)}</a>${
            importBadge(g.ships_from_abroad)}${extraTags ? `<span class="meta">${extraTags}</span>` : ""}
        </div>
        <div class="game-card-meta">${offersLabel(g)}</div>
      </div>
      <div class="game-card-foot">${watchButton(g.game, g.platform, watching)}</div>
    </article>`;
}

/** "312 games", or "Showing 100 of 312 games" only while there is more to load.
 *  Sorting by Change narrows the list to real movers (queries.py), which reads
 *  like rows vanishing unless the line says why the total dropped. */
function countLine(shown, total, games) {
  const noun = games ? (total === 1 ? "game" : "games") : (total === 1 ? "listing" : "listings");
  const base = shown < total
    ? `Showing <b>${num(shown)}</b> of <b>${num(total)}</b> ${noun}`
    : `<b>${num(total)}</b> ${noun}`;
  return !games && state.sort === "change"
    ? `${base} that moved more than 1% since the previous run`
    : base;
}

const MOBILE_SORT_OPTIONS = {
  games: [
    { value: "offers:desc", label: "Sort: Most stores" },
    { value: "deal:desc", label: "Sort: Best deals" },
    { value: "price:asc", label: "Sort: Price low → high" },
    { value: "price:desc", label: "Sort: Price high → low" },
    { value: "title:asc", label: "Sort: Title A–Z" },
  ],
  listings: [
    { value: "price:asc", label: "Sort: Price low → high" },
    { value: "price:desc", label: "Sort: Price high → low" },
    { value: "title:asc", label: "Sort: Title A–Z" },
    { value: "change:asc", label: "Sort: Biggest price drops" },
    { value: "seen:desc", label: "Sort: Recently seen" },
  ],
};

/** Keep the mobile sort <select> aligned with state.view, state.sort, and state.dir. */
export function syncMobileSort() {
  const select = $("mobileSort");
  if (!select) return;
  const options = MOBILE_SORT_OPTIONS[state.view] || MOBILE_SORT_OPTIONS.games;
  const current = `${state.sort}:${state.dir}`;
  const list = options.some((o) => o.value === current)
    ? options
    : [...options, { value: current, label: `Sort: ${state.sort} (${state.dir})` }];
  select.innerHTML = list
    .map((o) => `<option value="${esc(o.value)}">${esc(o.label)}</option>`)
    .join("");
  select.value = current;
}

/** Bumped by every search(). A reply whose number is no longer current is
 *  dropped: without this, a "Load more" for Games that answered AFTER a switch
 *  to Every listing appended game rows into the listings table, and any two
 *  quick filter changes could paint the older answer last. */
let searchSeq = 0;

export async function search(append = false) {
  const seq = ++searchSeq;
  const games = state.view === "games";
  const isGrid = games && state.layout === "grid";
  if (!append) {
    syncMobileSort();
    syncLayoutControls();
    syncQuickPills();
    $("list").innerHTML = isGrid
      ? `<div class="games-grid">${skeleton("skel-card", 12)}</div>`
      : `<div class="tablewrap">${skeleton("skel-row", 12)}</div>`;
    // Every filter, sort and view change ends here, so this one line keeps the
    // address bar bookmarkable. Replace, not push: back leaves the page rather
    // than stepping through every tick.
    const url = pageParams().toString();
    history.replaceState(null, "", location.pathname + (url ? "?" + url : ""));
    if (filterParams().toString() !== facetsKey) loadFacets().catch(() => { facetsKey = null; });
  }

  let data;
  try {
    data = await api(`/api/${games ? "games" : "listings"}?` + queryString());
    if (seq !== searchSeq) return;
  } catch (err) {
    if (seq !== searchSeq) return;
    $("list").innerHTML =
      `<div class="notice error" role="alert"><div><b>Could not load ${games ? "games" : "listings"}.</b> ` +
      `${esc(err.message)}</div></div>`;
    return;
  }
  shared.rows = append ? shared.rows.concat(data.rows) : data.rows;
  const rows = shared.rows;

  // Named exactly as its toggle button, so the heading confirms the choice.
  $("listingsHead").textContent = games ? "Games" : "Every listing";
  $("count").innerHTML = countLine(rows.length, data.total, games);
  paintChips();

  const oosAt = games && (state.sort === "price" || state.sort === "deal")
    ? rows.findIndex((r) => r.best_price !== null && !r.best_in_stock)
    : -1;
  const oosNote = state.sort === "deal" ? "out of stock below" : "sorted by price again below";
  const more = rows.length < data.total
    ? `<button class="more" id="more">Load ${Math.min(100, data.total - rows.length)} more</button>`
    : "";

  if (isGrid) {
    const grid = append ? $("list").querySelector(".games-grid") : null;
    const first = grid ? rows.length - data.rows.length : 0;
    const body = rows.slice(first).map((r, i) =>
      (first + i === oosAt
        ? `<div class="oos-sep-grid muted"><b>Out of stock everywhere</b> — ${oosNote}</div>`
        : "") + gameCardHtml(r)).join("");
    if (grid) {
      const refocus = document.activeElement && document.activeElement.id === "more";
      grid.insertAdjacentHTML("beforeend", body);
      const stale = $("more");
      if (stale) stale.remove();
      if (more) $("list").insertAdjacentHTML("beforeend", more);
      if (refocus && $("more")) $("more").focus({ preventScroll: true });
    } else {
      $("list").innerHTML = rows.length
        ? `<div class="games-grid">${body}</div>${more}`
        : `<div class="empty"><b>Nothing matches those filters</b>
           Try clearing one — the chips above show what is currently narrowing the list.</div>`;
    }
  } else {
    const head = colsFor(state.view).map(headerCell).join("");
    const rowHtml = games ? gameRowHtml : listingRowHtml;
    const tableCls = games ? "table-games" : "table-listings";

    // Appending paints ONLY the new rows, into the <tbody> that is already on
    // screen. Reassigning innerHTML rebuilds every row including the ones you
    // were reading, and the browser has no anchor left to hold, so the viewport
    // snaps to the top -- which made "Load 100 more" cost you the scroll back.
    const tbody = append ? $("list").querySelector("tbody") : null;
    const first = tbody ? rows.length - data.rows.length : 0;
    // Sorted by price, games you can buy come first in both directions, so the
    // out-of-stock tail restarts the price order. Say so with ONE separator,
    // placed by the first such row's index across everything loaded so far --
    // so a "Load more" page can never add a second one.
    // Priced rows only: unpriced games (no exchange rate yet) sort last of all,
    // in stock or not, so they never start the out-of-stock block.
    const body = rows.slice(first).map((r, i) =>
      (first + i === oosAt
        // A td, not a th: every th is position:sticky in app.css. Not
        // tr.detail either: collapsing the row above would delete it.
        ? `<tr class="oos-sep"><td colspan="${colsFor(state.view).length}" class="muted">` +
          `<b>Out of stock everywhere</b> — ${oosNote}</td></tr>`
        : "") + rowHtml(r)).join("");

    if (tbody) {
      // Read focus BEFORE the old button is removed: someone who reached it by
      // keyboard must not be dropped onto <body>. preventScroll, because
      // restoring focus would otherwise scroll past the rows just loaded.
      const refocus = document.activeElement && document.activeElement.id === "more";
      tbody.insertAdjacentHTML("beforeend", body);
      const stale = $("more");
      if (stale) stale.remove();
      if (more) $("list").insertAdjacentHTML("beforeend", more);
      if (refocus && $("more")) $("more").focus({ preventScroll: true });
    } else {
      $("list").innerHTML = rows.length
        ? `<div class="tablewrap"><table class="${tableCls}"><thead><tr>${head}</tr></thead><tbody>${body}</tbody></table></div>${more}`
        : `<div class="empty"><b>Nothing matches those filters</b>
           Try clearing one — the chips above show what is currently narrowing the list.</div>`;

      // Bound on a full paint only. On append these buttons keep the DOM nodes
      // they already have, so binding again would fire one sort click twice.
      $("list").querySelectorAll("button.sort").forEach((button) => {
        button.addEventListener("click", () => {
          const key = button.dataset.sort;
          // Re-query the SERVER. Re-sorting the rows already on screen would sort
          // a subset and present it as the whole answer.
          state.dir = state.sort === key && state.dir === "asc" ? "desc" : "asc";
          state.sort = key;
          state.offset = 0;
          search();
        });
      });
    }
  }

  // Always rebound: this button is recreated on every paint, appended or not.
  const moreButton = $("more");
  if (moreButton) {
    moreButton.addEventListener("click", () => {
      state.offset += 100;
      search(true);
    });
  }
}

/** A price line drawn from the series, no chart library: one <polyline>.
 *  Time-scaled on x, so a three-week gap LOOKS like a gap rather than being
 *  squeezed between two adjacent daily points. */
function sparkline(points) {
  const W = 280, H = 48, P = 4;
  const t = points.map((p) => Date.parse(p.captured_at));
  const v = points.map((p) => p.inr_price);
  const [t0, t1] = [Math.min(...t), Math.max(...t)];
  const [lo, hi] = [Math.min(...v), Math.max(...v)];
  const x = (i) => P + ((t[i] - t0) / (t1 - t0 || 1)) * (W - 2 * P);
  const y = (i) => H - P - ((v[i] - lo) / (hi - lo || 1)) * (H - 2 * P);
  const line = points.map((_, i) => `${x(i).toFixed(1)},${y(i).toFixed(1)}`).join(" ");
  const last = points.length - 1;
  return `<svg class="spark" viewBox="0 0 ${W} ${H}" width="${W}" height="${H}" aria-hidden="true">` +
    `<polyline points="${line}"/><circle cx="${x(last)}" cy="${y(last)}" r="2.5"/></svg>`;
}

/** The chart is decoration; THIS sentence is the content, and it is what a
 *  screen reader gets. Lowest-ever is the number a buyer actually wants. */
function historyHtml(series) {
  const points = series.filter((p) => p.inr_price !== null);
  if (!points.length) return `<p class="muted">No rupee price recorded yet.</p>`;
  const last = points[points.length - 1];
  if (points.length === 1) {
    return `<p class="muted">One price so far: <b>${inr(last.inr_price)}</b> on ${fmtDate(last.captured_at)}.
      A line appears after the next collection.</p>`;
  }
  const low = points.reduce((a, b) => (b.inr_price < a.inr_price ? b : a));
  const high = points.reduce((a, b) => (b.inr_price > a.inr_price ? b : a));
  return `<div class="history">${sparkline(points)}<p>
      Now <b>${inr(last.inr_price)}</b> · lowest <b>${inr(low.inr_price)}</b> (${fmtDate(low.captured_at)})
      · highest ${inr(high.inr_price)} · ${num(points.length)} prices since ${fmtDate(points[0].captured_at)}
    </p></div>`;
}

async function offersHtml(game, platform) {
  const p = filterParams();
  p.set("game", game);
  p.set("platform", platform);
  p.set("sort", "price");
  p.set("dir", "asc");
  p.set("limit", "100");
  const data = await api("/api/listings?" + p.toString());
  if (!data.rows.length) return `<p class="muted">No offers match the current filters.</p>`;
  return `<table class="offers"><caption class="visually-hidden">Every offer for this game</caption>
    <thead><tr>${COLS.map((c) => headerCell({ ...c, sortable: false })).join("")}</tr></thead>
    <tbody>${data.rows.map(listingRowHtml).join("")}</tbody></table>`;
}

export function rerun() {
  state.offset = 0;
  search();
}

export function clearFilters() {
  Object.assign(state, BLANK, { region: [], store: [] });
  if (!isValidSort(state.view, state.sort)) {
    state.sort = "price";
    state.dir = "asc";
  }
  $("q").value = "";
  $("stock").checked = false;
  clearFilter("store");
  clearFilter("region");
  for (const g of ["platform", "condition", "shops"]) {
    $(g).querySelectorAll("button").forEach((b, i) => b.setAttribute("aria-pressed", String(i === 0)));
  }
  syncQuickPills();
}

export function resetAll() {
  clearFilters();
  search();
}

/** A watched game, clicked to filter in table: every offer for exactly that game, at every shop.
 *  Other filters are cleared first, or a leftover store tick would hide offers
 *  and look like the game has fewer than it does. */
export function showGame(game, platform, title) {
  clearFilters();
  state.game = game;
  state.gameTitle = title;
  // Its platform too: a key can name both the Switch and the Switch 2 release.
  state.platform = platform;
  $("platform").querySelectorAll("button").forEach((b) =>
    b.setAttribute("aria-pressed", String(b.dataset.v === platform))
  );
  state.view = "listings";
  $("view").querySelectorAll("button").forEach((b) =>
    b.setAttribute("aria-pressed", String(b.dataset.v === "listings"))
  );
  if (!isValidSort(state.view, state.sort)) {
    state.sort = "price";
    state.dir = "asc";
  }
  search();
  const reduced = window.matchMedia("(prefers-reduced-motion: reduce)").matches;
  const head = $("listingsHead");
  (head || $("list")).scrollIntoView({ block: "start", behavior: reduced ? "auto" : "smooth" });
  if (head) {
    if (!head.hasAttribute("tabindex")) head.setAttribute("tabindex", "-1");
    head.focus({ preventScroll: true });
  }
}

export function initCatalog() {
  syncMobileSort();
  syncMobileFiltersToggle();
  syncLayoutControls();
  syncQuickPills();
  const filtersToggle = $("mobileFiltersToggle");
  const filtersDrawer = $("toolbarFilters");
  if (filtersToggle && filtersDrawer) {
    filtersToggle.addEventListener("click", () => {
      const open = filtersDrawer.classList.toggle("is-open");
      filtersToggle.setAttribute("aria-expanded", String(open));
    });
  }
  // Delegated, and bound ONCE at load.
  for (const [containerId, key] of [["storeBoxes", "store"], ["regionBoxes", "region"]]) {
    $(containerId).addEventListener("change", () => {
      state[key] = [...$(containerId).querySelectorAll("input:checked")].map((b) => b.value);
      // "Most stores" is meaningless once narrowed to specific store(s): auto-switch to Best deals.
      if (key === "store" && state.view === "games" && state.store.length > 0 && state.sort === "offers") {
        state.sort = "deal";
        state.dir = "desc";
      }
      syncChosen(key);
      rerun();
    });
  }

  /* One delegated handler for every ▸, ☆, and drawer trigger in #list. */
  $("list").addEventListener("click", async (e) => {
    const drawerBtn = e.target.closest("button.open-drawer");
    if (drawerBtn) {
      const { game, platform, title, image, best, lowest, atLowest, abroad, landed } = drawerBtn.dataset;
      openDrawer({
        game,
        platform,
        title,
        imageUrl: image || null,
        bestPrice: best !== "" && best !== undefined ? Number(best) : null,
        lowestEver: lowest !== "" && lowest !== undefined ? Number(lowest) : null,
        atLowest: atLowest === "1",
        shipsFromAbroad: abroad === "1",
        landedPrice: landed !== "" && landed !== undefined ? Number(landed) : null,
        triggerEl: drawerBtn,
      });
      return;
    }

    const watchBtn = e.target.closest("button.watch");
    if (watchBtn) {
      const { game, platform } = watchBtn.dataset;
      // Asked here, on a click, because browsers only grant it from a user gesture.
      if ("Notification" in window && Notification.permission === "default") {
        Notification.requestPermission();
      }
      try {
        if (watchBtn.getAttribute("aria-pressed") === "true") await dropWatch(game, platform);
        else await saveWatch(game, platform, null);
      } catch (err) {
        alert(`Could not update the watchlist: ${err.message}`);
      }
      syncWatchButtons();
      return;
    }

    const button = e.target.closest("button.expand");
    if (!button) return;
    const row = button.closest("tr");
    const open = button.getAttribute("aria-expanded") === "true";
    if (open) {
      row.nextElementSibling?.classList.contains("detail") && row.nextElementSibling.remove();
      button.setAttribute("aria-expanded", "false");
      return;
    }
    button.setAttribute("aria-expanded", "true");
    const span = row.children.length;
    row.insertAdjacentHTML(
      "afterend",
      `<tr class="detail"><td colspan="${span}"><p class="muted">Loading…</p></td></tr>`
    );
    const cell = row.nextElementSibling.firstElementChild;
    try {
      cell.innerHTML = button.dataset.kind === "history"
        ? historyHtml(await api(`/api/history?id=${encodeURIComponent(button.dataset.id)}`))
        : await offersHtml(button.dataset.game, button.dataset.platform);
    } catch (err) {
      cell.innerHTML = `<p class="bad">Could not load: ${esc(err.message)}</p>`;
    }
  });

  $("view").addEventListener("click", (e) => {
    const button = e.target.closest("button");
    if (!button || button.dataset.v === state.view) return;
    $("view").querySelectorAll("button").forEach((b) =>
      b.setAttribute("aria-pressed", String(b === button))
    );
    state.view = button.dataset.v;
    // A sort the other view has no support for would silently fall back on the
    // server and leave a stale arrow here; reset it visibly instead.
    if (!isValidSort(state.view, state.sort)) {
      state.sort = "price";
      state.dir = "asc";
    }
    rerun();
  });

  /* Removing one chip un-sets exactly the condition it names. */
  $("chips").addEventListener("click", (e) => {
    const button = e.target.closest("button");
    if (!button) return;
    if (button.id === "clearAll") return resetAll();

    const { chip, value } = button.dataset;
    if (chip === "game") { state.game = ""; state.gameTitle = ""; }
    if (chip === "search") { state.q = ""; $("q").value = ""; }
    if (chip === "stock") { state.inStock = false; $("stock").checked = false; }
    for (const [kind, group] of [["console", "platform"], ["condition", "condition"], ["shops", "shops"]]) {
      if (chip === kind) {
        state[group] = "";
        $(group).querySelectorAll("button").forEach((b, i) =>
          b.setAttribute("aria-pressed", String(i === 0))
        );
      }
    }
    for (const key of ["store", "region"]) {
      if (chip !== key) continue;
      state[key] = state[key].filter((v) => v !== value);
      const containerId = key === "store" ? "storeBoxes" : "regionBoxes";
      $(containerId).querySelectorAll("input").forEach((b) => {
        if (b.value === value) b.checked = false;
      });
      syncChosen(key);
    }
    rerun();
  });

  let debounce;
  $("q").addEventListener("input", (e) => {
    clearTimeout(debounce);
    debounce = setTimeout(() => { state.q = e.target.value.trim(); rerun(); }, 250);
  });

  for (const group of ["platform", "condition", "shops"]) {
    $(group).addEventListener("click", (e) => {
      const button = e.target.closest("button");
      if (!button) return;
      $(group).querySelectorAll("button").forEach((b) =>
        b.setAttribute("aria-pressed", String(b === button))
      );
      state[group] = button.dataset.v;
      rerun();
    });
  }

  document.querySelectorAll("[data-clear]").forEach((button) => {
    button.addEventListener("click", () => { clearFilter(button.dataset.clear); rerun(); });
  });

  $("layout")?.addEventListener("click", (e) => {
    const button = e.target.closest("button[data-v]");
    if (!button || button.dataset.v === state.layout) return;
    state.layout = button.dataset.v === "grid" ? "grid" : "table";
    try {
      localStorage.setItem(LAYOUT_STORAGE_KEY, state.layout);
    } catch { /* ignore storage errors in restricted contexts */ }
    syncLayoutControls();
    rerun();
  });

  $("quickPills")?.addEventListener("click", (e) => {
    const button = e.target.closest("button[data-pill]");
    if (!button) return;
    const pill = button.dataset.pill;
    const syncSeg = (id, val) => {
      $(id)?.querySelectorAll("button").forEach((b) =>
        b.setAttribute("aria-pressed", String(b.dataset.v === val))
      );
    };
    if (pill === "india") {
      state.shops = state.shops === "INDIA" ? "" : "INDIA";
      syncSeg("shops", state.shops);
    } else if (pill === "switch2") {
      state.platform = state.platform === "SWITCH2" ? "" : "SWITCH2";
      syncSeg("platform", state.platform);
    } else if (pill === "new") {
      state.condition = state.condition === "NEW" ? "" : "NEW";
      syncSeg("condition", state.condition);
    } else if (pill === "stock") {
      state.inStock = !state.inStock;
      $("stock").checked = state.inStock;
    }
    rerun();
  });

  $("stock").addEventListener("change", (e) => { state.inStock = e.target.checked; rerun(); });
  $("mobileSort")?.addEventListener("change", (e) => {
    const [sort, dir] = e.target.value.split(":");
    if (!sort || (dir !== "asc" && dir !== "desc")) return;
    state.sort = sort;
    state.dir = dir;
    rerun();
  });
  $("reset").addEventListener("click", resetAll);
}
