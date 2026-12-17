/** Shared DOM, formatting, and XSS-safe HTML helpers. */

export const $ = (id) => document.getElementById(id);

export const inr = (n) =>
  n === null || n === undefined ? "—" : "₹" + Math.round(n).toLocaleString("en-IN");

export const num = (n) => Number(n ?? 0).toLocaleString("en-IN");

export const esc = (s) =>
  String(s ?? "").replace(/[&<>"']/g, (c) =>
    ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" })[c]
  );

/** An href that can only ever be a web link. esc() makes a value safe INSIDE
 *  an attribute, but not as a URL: "javascript:alert(1)" escapes to itself
 *  and runs when clicked, on this page's origin. Store URLs come from the
 *  stores' own data, and rows saved before collect.py started refusing other
 *  schemes are still in the database, so the check lives here too. */
export const safeHref = (url) => (/^https?:\/\//i.test(String(url ?? "")) ? esc(url) : "#");

/** An image src that only allows http(s) URLs; returns "" for null/invalid. */
export const safeImg = (url) => (/^https?:\/\//i.test(String(url ?? "")) ? esc(url) : "");

export const IMPORT_CUSTOMS_MULTIPLIER = 1.3098;
export const IMPORT_HINT = "Ships from abroad — +30.98% customs duty & shipping extra";

export const importBadge = (abroad) =>
  abroad ? `<span class="tag import" title="${IMPORT_HINT}">Import</span>` : "";

/** Calculated landed INR price for an import offer (+30.98% Indian customs duty). */
export function landedInr(price, abroad, precomputed = null) {
  if (!abroad) return null;
  if (precomputed !== null && precomputed !== undefined && precomputed !== "") {
    const n = Number(precomputed);
    if (Number.isFinite(n) && n > 0) return n;
  }
  if (price === null || price === undefined || price === "") return null;
  const p = Number(price);
  if (!Number.isFinite(p) || !(p > 0)) return null;
  return Math.round(p * IMPORT_CUSTOMS_MULTIPLIER);
}

export function landedNote(price, abroad, precomputed = null) {
  const landed = landedInr(price, abroad, precomputed);
  return landed !== null
    ? `<span class="landed" title="Estimated landed price with 30.98% Indian customs duty (before shipping)">~${inr(landed)} incl. 31% customs</span>`
    : "";
}

/** True when recorded lowest_ever is strictly below the current effective (landed) price. */
export function hasLowerHistory(lowest, best, abroad = false, landedPrice = null) {
  if (lowest === null || lowest === undefined || lowest === "") return false;
  const effectiveBest = landedInr(best, abroad, landedPrice) ?? best;
  if (effectiveBest === null || effectiveBest === undefined || effectiveBest === "") return false;
  const lo = Number(lowest);
  const hi = Number(effectiveBest);
  return Number.isFinite(lo) && Number.isFinite(hi) && Math.round(lo) < Math.round(hi);
}

export function relTime(iso) {
  if (!iso) return "never";
  const ts = Date.parse(iso);
  if (Number.isNaN(ts)) return String(iso);
  const diffSec = Math.max(0, Math.round((Date.now() - ts) / 1000));
  if (diffSec < 60) return "just now";
  const mins = Math.floor(diffSec / 60);
  if (mins < 60) return `${mins}m ago`;
  const hrs = Math.floor(mins / 60);
  if (hrs < 48) return `${hrs}h ago`;
  const days = Math.floor(hrs / 24);
  return `${days}d ago`;
}

export const fmtDate = (iso) =>
  new Date(iso).toLocaleDateString("en-IN", { day: "numeric", month: "short", year: "numeric" });

/** Loading placeholders that match the shape of what replaces them.
 *  A spinner would collapse to nothing and shove the page down when data
 *  lands; a skeleton of the right height keeps layout shift at zero. */
export const skeleton = (className, count) =>
  `<div class="skel ${className}"></div>`.repeat(count);

export const tags = (r) =>
  (r.platform === "SWITCH2" ? '<span class="tag sw2">Switch 2</span>' : "") +
  (r.region && r.region !== "IN" ? `<span class="tag">${esc(r.region)}</span>` : "") +
  (r.condition === "PRE_OWNED" ? '<span class="tag used">pre-owned</span>' : "") +
  (r.in_stock === false || r.in_stock === 0 ? '<span class="tag oos">out of stock</span>' : "");

/** The price cell of a Games or Watchlist row: the best price, then its
 *  history -- "lowest ever" when it IS the all-time low (only with 2+ runs of
 *  history; see queries.games), otherwise the low it has been, if lower. That
 *  answers "is this a good price?" without opening the chart. */
export function priceCell(best, lowest, atLowest, extraClass = "", abroad = false, landedPrice = null) {
  const landed = landedNote(best, abroad, landedPrice);
  const note = atLowest
    ? '<span class="tag low">lowest ever</span>'
    : hasLowerHistory(lowest, best, abroad, landedPrice)
      ? `<span class="lowest">lowest ${inr(lowest)}</span>`
      : "";
  const cls = extraClass ? `num price ${extraClass}` : "num price";
  return (
    `<td class="${cls}">${inr(best)}` +
    `${landed ? `<span class="price-note">${landed}</span>` : ""}` +
    `${note ? `<span class="price-note">${note}</span>` : ""}</td>`
  );
}

/** Short 1-2 character monogram fallback when a game has no box art. */
export function monogram(title) {
  const words = String(title ?? "")
    .replace(/[^a-z0-9\s]/gi, " ")
    .trim()
    .split(/\s+/)
    .filter(Boolean);
  if (!words.length) return "?";
  if (words.length === 1) return words[0].slice(0, 2).toUpperCase();
  return (words[0][0] + words[1][0]).toUpperCase();
}

/** Compact lazy-loaded box art with clean monogram fallback on null or load error. */
export function gameThumb(imageUrl, title, cls = "game-thumb") {
  const src = safeImg(imageUrl);
  const mono = esc(monogram(title));
  if (!src) {
    return `<span class="thumb-wrap is-fallback ${cls}" aria-hidden="true">` +
      `<span class="thumb-mono">${mono}</span></span>`;
  }
  return `<span class="thumb-wrap ${cls}" aria-hidden="true">` +
    `<img class="thumb-img" src="${src}" alt="" loading="lazy" decoding="async" referrerpolicy="no-referrer">` +
    `<span class="thumb-mono">${mono}</span></span>`;
}
