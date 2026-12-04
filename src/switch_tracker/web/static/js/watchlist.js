import { $, esc, safeHref, inr, importBadge, tags, priceCell } from "./dom.js";
import { api } from "./api.js";

let watched = [];
const WATCH_PREVIEW = 8;
let watchExpanded = false;
let watchDealsOnly = false;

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

export async function loadWatch() {
  try {
    watched = await api("/api/watchlist");
  } catch (err) {
    $("watch").innerHTML =
      `<div class="notice error" role="alert"><div><b>Could not read the watchlist.</b> ` +
      `${esc(err.message)}</div></div>`;
    return;
  }
  paintWatch();
}

export function paintWatch() {
  const hits = watched.filter((w) => w.hit);
  // The tab title carries the count, so a hit is visible from another tab.
  document.title = (hits.length ? `(${hits.length}) ` : "") + "Switch cartridge prices";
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
    } else if (active.id === "watchToggle") {
      refocus = "#watchToggle";
    } else if (active.id === "watchClearFilter") {
      refocus = '#watchFilter button[data-wfilter="all"]';
    }
  }

  if (!watched.length) {
    $("watch").innerHTML = `<div class="empty compact"><b>Nothing watched yet</b>
      Press ☆ Watch on a game below, then set the price you would pay.</div>`;
    return;
  }

  const deals = watched.filter((w) => w.hit || w.best?.at_lowest);
  const visible = watchDealsOnly ? deals : watched;
  const previewCount = Math.max(WATCH_PREVIEW, visible.filter((w) => w.hit).length);
  const shown = watchExpanded ? visible : visible.slice(0, previewCount);

  const filterBar = `<div class="watch-toolbar">
    <div class="seg mini" id="watchFilter" role="group" aria-label="Filter watchlist">
      <button type="button" data-wfilter="all" aria-pressed="${!watchDealsOnly}">All (${watched.length})</button>
      <button type="button" data-wfilter="deals" aria-pressed="${watchDealsOnly}">Deals / At target (${deals.length})</button>
    </div>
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
        ? priceCell(b.best_price, b.lowest_ever, b.at_lowest, "watch-price")
        : '<td class="num price watch-price">—</td>';
      return `<tr class="${w.hit ? "is-deal" : ""}">
        <td class="title-cell watch-title"><div class="clamp"><button type="button" class="linkish name show-game"
             data-game="${esc(key)}" data-platform="${esc(w.platform)}" data-title="${esc(title)}"
             title="View price history and every offer for this game">${esc(title)}</button><span class="meta">${
          w.platform === "SWITCH2" ? '<span class="tag sw2">Switch 2</span>' : ""}${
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
  watched = await api(`/api/watchlist?${new URLSearchParams({ game, platform })}`, { method: "DELETE" });
  paintWatch();
  if (!previous) return;
  const name = previous.best?.title || game;
  watchNote(`Stopped watching ${esc(name)}. <button type="button" class="linkish" id="undoWatch">Undo</button>`,
            12000);
  // "Remove" deletes the very button that had focus, which drops a keyboard
  // user onto <body>. Undo is the natural next stop, so land there instead.
  // (Unwatching via ☆ in the table keeps its button, so focus is left alone.)
  if (!document.activeElement || document.activeElement === document.body) $("undoWatch").focus();
  $("undoWatch").addEventListener("click", async () => {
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
  clearTimeout(watchNoteTimer);
  $("watchNote").innerHTML = html;
  if (html) watchNoteTimer = setTimeout(() => { $("watchNote").innerHTML = ""; }, ms);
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
        triggerEl: showBtn,
      });
    }
  });
}
