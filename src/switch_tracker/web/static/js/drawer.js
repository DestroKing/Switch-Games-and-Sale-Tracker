import {
  $, esc, safeHref, safeImg, num, inr, fmtDate, skeleton, importBadge, hasLowerHistory, landedNote, tags, gameThumb,
} from "./dom.js";
import { api } from "./api.js";
import { watchedKeys, watchKey, watchButton, saveWatch, dropWatch, syncWatchButtons } from "./watchlist.js";

const SERIES_COLORS = [
  "#58a6ff",
  "#4cc76a",
  "#e0a72e",
  "#f2555f",
  "#c084fc",
  "#2dd4bf",
  "#fb923c",
  "#f472b6",
];

let drawerSeq = 0;
let currentGame = null;
let currentChartSeries = [];
let selectedChartKeys = null; // null = all stores visible; Set<string> = filtered subset
let returnFocusEl = null;
let onFilterInTableCb = null;

/** Group flat /api/game-history rows into chronological series per listing_id. */
function buildSeries(points) {
  const byListing = new Map();
  for (const p of points) {
    if (p.inr_price === null || p.inr_price === undefined) continue;
    const ts = Date.parse(p.captured_at);
    if (Number.isNaN(ts)) continue;
    const key = p.listing_id ?? `${p.store_id}|${p.condition}|${p.region}`;
    if (!byListing.has(key)) {
      byListing.set(key, {
        key,
        store: p.store || p.store_id || "Store",
        condition: p.condition,
        region: p.region,
        abroad: Boolean(p.ships_from_abroad),
        points: [],
      });
    }
    byListing.get(key).points.push({
      ts,
      captured_at: p.captured_at,
      price: Number(p.inr_price),
      in_stock: p.in_stock !== 0 && p.in_stock !== false,
    });
  }
  const list = [...byListing.values()];
  for (const s of list) s.points.sort((a, b) => a.ts - b.ts);
  // Sort legend & layering: India stores first, then lowest latest price first.
  list.sort((a, b) => {
    if (a.abroad !== b.abroad) return a.abroad ? 1 : -1;
    const pa = a.points[a.points.length - 1].price;
    const pb = b.points[b.points.length - 1].price;
    return pa - pb;
  });
  return list;
}

/** Vanilla SVG multi-store price history chart (zero dependencies). */
function renderHistoryChart(allSeries, title) {
  if (!allSeries.length) {
    return `<div class="drawer-empty">No rupee price history recorded yet for this game.</div>`;
  }

  // Assign stable color index per series so toggling filters never shifts line colors.
  const indexed = allSeries.map((s, idx) => ({ ...s, colorIdx: idx % SERIES_COLORS.length }));
  const isFiltered = selectedChartKeys !== null && selectedChartKeys.size > 0;
  const visible = isFiltered
    ? indexed.filter((s) => selectedChartKeys.has(String(s.key)))
    : indexed;
  const series = visible.length ? visible : indexed;

  const allPts = series.flatMap((s) => s.points);
  const storeCount = new Set(series.map((s) => s.store)).size;
  const lowest = Math.min(...allPts.map((p) => p.price));
  const highest = Math.max(...allPts.map((p) => p.price));
  const latestPrices = series.map((s) => s.points[s.points.length - 1].price);
  const bestCurrent = Math.min(...latestPrices);
  const minTs = Math.min(...allPts.map((p) => p.ts));
  const maxTs = Math.max(...allPts.map((p) => p.ts));

  const summaryText =
    `Lowest ${inr(lowest)}, current best ${inr(bestCurrent)} across ${storeCount} ` +
    `${storeCount === 1 ? "store" : "stores"} (${num(allPts.length)} ` +
    `${allPts.length === 1 ? "point" : "points"}).`;

  const canFilter = indexed.length > 1;
  const filterControls = canFilter
    ? `<div class="chart-filter-bar" role="group" aria-label="Filter chart by store">` +
      `<button type="button" class="chart-filter-all" data-chart-all="1" aria-pressed="${!isFiltered}">All stores (${indexed.length})</button>` +
      `<span class="chart-filter-hint muted">Click a store below to isolate or compare</span>` +
      `</div>`
    : "";

  const legendHtml = indexed.map((s) => {
    const last = s.points[s.points.length - 1];
    const active = !isFiltered || selectedChartKeys.has(String(s.key));
    const swatchCls = `legend-swatch series-${s.colorIdx}${s.abroad ? " is-import" : ""}`;
    const cond = s.condition === "PRE_OWNED" ? ' <span class="muted">(used)</span>' : "";
    if (!canFilter) {
      return `<li class="chart-legend-item">` +
        `<span class="${swatchCls}" aria-hidden="true"></span>` +
        `<span class="legend-name">${esc(s.store)}${cond}${importBadge(s.abroad)}</span>` +
        `<span class="legend-price">${inr(last.price)}</span>` +
        `</li>`;
    }
    return `<li class="chart-legend-item">` +
      `<button type="button" class="chart-legend-btn${active ? " is-active" : " is-dim"}" ` +
      `data-series-key="${esc(String(s.key))}" aria-pressed="${isFiltered ? active : false}">` +
      `<span class="${swatchCls}" aria-hidden="true"></span>` +
      `<span class="legend-name">${esc(s.store)}${cond}${importBadge(s.abroad)}</span>` +
      `<span class="legend-price">${inr(last.price)}</span>` +
      `</button></li>`;
  }).join("");

  if (allPts.length === 1) {
    const only = series[0];
    const pt = only.points[0];
    return `${filterControls}<p class="chart-summary">${esc(summaryText)}</p>` +
      `<div class="drawer-empty">One price recorded so far: <b>${inr(pt.price)}</b> at ` +
      `${esc(only.store)} on ${esc(fmtDate(pt.captured_at))}. A trend line appears after the next collection.</div>` +
      (canFilter ? `<ul class="chart-legend" aria-label="Stores in price chart">${legendHtml}</ul>` : "");
  }

  const W = 580;
  const H = 210;
  const padL = 62;
  const padR = 16;
  const padT = 14;
  const padB = 30;
  const plotW = W - padL - padR;
  const plotH = H - padT - padB;

  const spanT = maxTs - minTs;
  const spanV = highest - lowest;
  const xFor = (ts) => (spanT > 0 ? padL + ((ts - minTs) / spanT) * plotW : padL + plotW / 2);
  const yFor = (val) => (spanV > 0 ? padT + (1 - (val - lowest) / spanV) * plotH : padT + plotH / 2);

  // Horizontal gridlines: max, mid, min
  const yTicks = spanV > 0 ? [highest, (highest + lowest) / 2, lowest] : [lowest];
  const gridSvg = yTicks.map((val) => {
    const y = yFor(val).toFixed(1);
    return `<line class="chart-grid" x1="${padL}" y1="${y}" x2="${W - padR}" y2="${y}"/>` +
      `<text class="chart-axis" x="${padL - 8}" y="${(Number(y) + 3.5).toFixed(1)}" text-anchor="end">${esc(inr(val))}</text>`;
  }).join("");

  // X-axis date range labels
  const startLabel = fmtDate(new Date(minTs).toISOString());
  const endLabel = fmtDate(new Date(maxTs).toISOString());
  const xAxisSvg = spanT > 0
    ? `<text class="chart-axis" x="${padL}" y="${H - 8}" text-anchor="start">${esc(startLabel)}</text>` +
      `<text class="chart-axis" x="${W - padR}" y="${H - 8}" text-anchor="end">${esc(endLabel)}</text>`
    : `<text class="chart-axis" x="${(padL + plotW / 2).toFixed(1)}" y="${H - 8}" text-anchor="middle">${esc(startLabel)}</text>`;

  // Store polylines + points (styled via .series-0..7 CSS vars so light & dark themes match)
  const linesSvg = series.map((s) => {
    const seriesCls = `series-${s.colorIdx}`;
    const dash = s.abroad ? ' stroke-dasharray="5 3"' : "";
    const coords = s.points.map((p) => `${xFor(p.ts).toFixed(1)},${yFor(p.price).toFixed(1)}`).join(" ");
    const poly = s.points.length > 1
      ? `<polyline class="chart-line ${seriesCls}" points="${coords}"${dash}/>`
      : "";
    const dots = s.points.map((p, i) => {
      const isLast = i === s.points.length - 1;
      const r = isLast ? 3.5 : 2.2;
      const dotCls = `chart-dot ${seriesCls}${p.in_stock ? "" : " is-oos"}`;
      const tip = `${s.store}${s.condition === "PRE_OWNED" ? " (Pre-owned)" : ""}` +
        `${s.abroad ? " [Import]" : ""}: ${inr(p.price)} on ${fmtDate(p.captured_at)}` +
        `${p.in_stock ? "" : " (out of stock)"}`;
      return `<circle class="${dotCls}" cx="${xFor(p.ts).toFixed(1)}" cy="${yFor(p.price).toFixed(1)}" r="${r}" ` +
        `stroke-width="1.5"><title>${esc(tip)}</title></circle>`;
    }).join("");
    return `<g class="chart-series">${poly}${dots}</g>`;
  }).join("");

  const hasImport = series.some((s) => s.abroad);
  const styleNote = hasImport
    ? `<span class="chart-style-note">Solid: India · Dashed: Import</span>`
    : "";

  return `${filterControls}<div class="chart-meta">
      <p class="chart-summary">${esc(summaryText)}</p>
      ${styleNote}
    </div>
    <div class="chart-wrap">
      <svg class="history-svg" viewBox="0 0 ${W} ${H}" role="img" aria-labelledby="drawerChartTitle drawerChartDesc">
        <title id="drawerChartTitle">Price history for ${esc(title)}</title>
        <desc id="drawerChartDesc">${esc(summaryText)}</desc>
        ${gridSvg}
        ${xAxisSvg}
        ${linesSvg}
      </svg>
    </div>
    <ul class="chart-legend" aria-label="Stores in price chart">${legendHtml}</ul>`;
}

function renderOffersTable(rows) {
  if (!rows || !rows.length) {
    return `<div class="drawer-empty">No store listings found for this game.</div>`;
  }
  return `<div class="drawer-offers-wrap"><table class="offers drawer-offers">
    <caption class="visually-hidden">Store offers comparison</caption>
    <thead><tr>
      <th class="plain" scope="col">Store</th>
      <th class="plain" scope="col">Details</th>
      <th class="plain num" scope="col">Price</th>
    </tr></thead>
    <tbody>${rows.map((r) => {
      const offerLanded = landedNote(r.inr_price, r.ships_from_abroad, r.landed_price);
      return `<tr>
      <td>
        <a class="name offer-link" href="${safeHref(r.url)}" target="_blank" rel="noopener">${esc(r.store)}<span class="ext-arrow" aria-hidden="true">↗</span></a>${importBadge(r.ships_from_abroad)}
      </td>
      <td><span class="meta">${tags({ ...r, platform: "" }) || '<span class="muted">New · IN</span>'}${
        r.store === "Hobbyall" && r.region === "JP" ? ' <span class="muted">JP cover art</span>' : ""
      }</span></td>
      <td class="num price">${inr(r.inr_price)}${
        offerLanded ? `<span class="price-note">${offerLanded}</span>` : ""
      }${
        r.native_currency && r.native_currency !== "INR"
          ? `<span class="price-note lowest">${esc(r.native_currency)} ${num(r.native_price)}</span>`
          : ""
      }</td>
    </tr>`;
    }).join("")}</tbody></table></div>`;
}

export function closeDrawer() {
  const dialog = $("gameDrawer");
  if (dialog && dialog.open) dialog.close();
}

export async function openDrawer({
  game,
  platform,
  title,
  imageUrl = null,
  bestPrice = null,
  lowestEver = null,
  atLowest = false,
  shipsFromAbroad = false,
  landedPrice = null,
  triggerEl = null,
}) {
  const dialog = $("gameDrawer");
  if (!dialog) return;

  const seq = ++drawerSeq;
  currentGame = { game, platform, title };
  currentChartSeries = [];
  selectedChartKeys = null;
  returnFocusEl = triggerEl || document.activeElement;

  const watching = watchedKeys().has(watchKey(game, platform));
  const platformTag = platform === "SWITCH2"
    ? '<span class="tag sw2">Switch 2</span>'
    : '<span class="tag">Switch</span>';

  const landedHtml = landedNote(bestPrice, shipsFromAbroad, landedPrice);
  const priceSummary = bestPrice !== null && bestPrice !== undefined
    ? `<span class="drawer-best">${inr(bestPrice)}</span>` +
      (landedHtml ? ` <span class="drawer-landed">${landedHtml}</span>` : "") +
      (atLowest
        ? ' <span class="tag low">lowest ever</span>'
        : hasLowerHistory(lowestEver, bestPrice, shipsFromAbroad, landedPrice)
          ? ` <span class="muted">lowest ${inr(lowestEver)}</span>`
          : "")
    : '<span class="muted">Price unavailable</span>';

  $("drawerHeader").innerHTML = `
    <div class="drawer-hero">
      <div id="drawerThumbSlot">${gameThumb(imageUrl, title, "drawer-thumb")}</div>
      <div class="drawer-heading">
        <div class="drawer-title-row">
          <h2 id="drawerTitle">${esc(title)}</h2>
          ${platformTag}
        </div>
        <div class="drawer-price-row">${priceSummary}</div>
        <div class="drawer-actions">
          ${watchButton(game, platform, watching)}
          <button type="button" class="quiet" id="drawerFilterTable">Filter in table</button>
        </div>
      </div>
      <button type="button" class="quiet drawer-close" id="drawerClose" aria-label="Close game details">✕</button>
    </div>`;

  $("drawerChart").innerHTML = skeleton("skel-tile", 2);
  $("drawerOffers").innerHTML = skeleton("skel-row", 4);

  if (!dialog.open) dialog.showModal();
  $("drawerClose")?.focus({ preventScroll: true });

  const qs = new URLSearchParams({ game, platform }).toString();
  const offersQs = new URLSearchParams({
    game,
    platform,
    sort: "price",
    dir: "asc",
    limit: "100",
  }).toString();

  const [historyRes, offersRes] = await Promise.allSettled([
    api(`/api/game-history?${qs}`),
    api(`/api/listings?${offersQs}`),
  ]);
  if (seq !== drawerSeq) return;

  if (historyRes.status === "fulfilled") {
    currentChartSeries = buildSeries(Array.isArray(historyRes.value) ? historyRes.value : []);
    selectedChartKeys = null;
    $("drawerChart").innerHTML = renderHistoryChart(currentChartSeries, title);
  } else {
    $("drawerChart").innerHTML =
      `<div class="notice error" role="alert"><div><b>Could not load price history.</b> ` +
      `${esc(historyRes.reason?.message || "Unknown error")}</div></div>`;
  }

  if (offersRes.status === "fulfilled") {
    const offerRows = offersRes.value?.rows || [];
    $("drawerOffers").innerHTML = renderOffersTable(offerRows);
    // If opened without box art (e.g. from Watchlist), upgrade from listings if available.
    if (!safeImg(imageUrl)) {
      const hit = offerRows.find((r) => safeImg(r.image_url));
      if (hit && $("drawerThumbSlot")) {
        $("drawerThumbSlot").innerHTML = gameThumb(hit.image_url, title, "drawer-thumb");
      }
    }
  } else {
    $("drawerOffers").innerHTML =
      `<div class="notice error" role="alert"><div><b>Could not load store offers.</b> ` +
      `${esc(offersRes.reason?.message || "Unknown error")}</div></div>`;
  }
}

export function initDrawer({ onFilterInTable }) {
  onFilterInTableCb = onFilterInTable;
  const dialog = $("gameDrawer");
  if (!dialog) return;

  // Backdrop click closes the modal dialog.
  dialog.addEventListener("click", (e) => {
    if (e.target === dialog) {
      dialog.close();
      return;
    }
    if (e.target.closest("#drawerClose")) {
      dialog.close();
      return;
    }
    if (e.target.closest("#drawerFilterTable") && currentGame && onFilterInTableCb) {
      const { game, platform, title } = currentGame;
      returnFocusEl = null; // Intentional navigation to table
      dialog.close();
      onFilterInTableCb(game, platform, title);
      return;
    }
    const allChartBtn = e.target.closest("button[data-chart-all]");
    if (allChartBtn && currentGame) {
      selectedChartKeys = null;
      $("drawerChart").innerHTML = renderHistoryChart(currentChartSeries, currentGame.title);
      $("drawerChart").querySelector("button[data-chart-all]")?.focus({ preventScroll: true });
      return;
    }
    const seriesBtn = e.target.closest("button[data-series-key]");
    if (seriesBtn && currentGame) {
      const key = seriesBtn.dataset.seriesKey;
      if (selectedChartKeys === null) {
        selectedChartKeys = new Set([key]);
      } else if (selectedChartKeys.has(key)) {
        selectedChartKeys.delete(key);
        if (selectedChartKeys.size === 0 || selectedChartKeys.size === currentChartSeries.length) {
          selectedChartKeys = null;
        }
      } else {
        selectedChartKeys.add(key);
        if (selectedChartKeys.size === currentChartSeries.length) {
          selectedChartKeys = null;
        }
      }
      $("drawerChart").innerHTML = renderHistoryChart(currentChartSeries, currentGame.title);
      $("drawerChart")
        .querySelector(`button[data-series-key="${CSS.escape(key)}"]`)
        ?.focus({ preventScroll: true });
      return;
    }
  });

  // Watch toggle inside drawer.
  dialog.addEventListener("click", async (e) => {
    const button = e.target.closest("button.watch");
    if (!button) return;
    const { game, platform } = button.dataset;
    if ("Notification" in window && Notification.permission === "default") {
      Notification.requestPermission();
    }
    try {
      if (button.getAttribute("aria-pressed") === "true") await dropWatch(game, platform);
      else await saveWatch(game, platform, null);
    } catch (err) {
      alert(`Could not update the watchlist: ${err.message}`);
    }
    syncWatchButtons();
  });

  // Restore focus to the triggering button when closed (via Escape, button, or backdrop).
  dialog.addEventListener("close", () => {
    const target = returnFocusEl;
    returnFocusEl = null;
    if (target && target.isConnected && typeof target.focus === "function") {
      target.focus({ preventScroll: true });
    }
  });
}
