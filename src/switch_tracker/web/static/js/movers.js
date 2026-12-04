import { $, esc, safeHref, inr, importBadge } from "./dom.js";
import { ADMIN } from "./state.js";

/** How many movers to show before the fold; Show all reveals the full result set. */
const MOVERS_PREVIEW = 6;
let moversExpanded = false;
let moversData = [];
let moversStore = "";

export function setMoversData(mv) {
  moversData = mv || [];
}

export function paintMoverStoreFilter() {
  const select = $("moversStore");
  const previous = moversStore;

  const stores = [...new Set(moversData.map((m) => m.store).filter(Boolean))]
    .sort((a, b) => a.localeCompare(b));

  select.innerHTML =
    '<option value="">All stores</option>' +
    stores.map((store) => `<option value="${esc(store)}">${esc(store)}</option>`).join("");

  // Keep the selection if that store still has movements.
  // Otherwise, return to All stores.
  moversStore = stores.includes(previous) ? previous : "";
  select.value = moversStore;
}

/** The movers table, capped to a preview with an explicit way to see the rest.
 *  Progressive disclosure rather than truncation: the count is always visible,
 *  so nothing is hidden without saying so. */
export function paintMovers() {
  const mv = moversStore
    ? moversData.filter((m) => m.store === moversStore)
    : moversData;

  const shown = moversExpanded ? mv : mv.slice(0, MOVERS_PREVIEW);
  $("moversSub").textContent = mv.length ? `${mv.length} changed` : "";
  $("movers").innerHTML = mv.length
    ? `
    <div class="tablewrap"><table>
      <caption class="visually-hidden">Listings whose price changed since the previous run</caption>
      <thead><tr>
        <th class="plain" scope="col">Title</th><th class="plain" scope="col">Store</th>
        <th class="plain num" scope="col">Was</th><th class="plain num" scope="col">Now</th>
        <th class="plain num" scope="col">Change</th>
      </tr></thead><tbody>
      ${shown.map((m) => `<tr class="${m.pct < 0 && !m.fx_suspect ? "is-deal" : ""}">
        <td class="title-cell mover-title"><div class="clamp">
          <a class="name" href="${safeHref(m.url)}" target="_blank" rel="noopener">${esc(m.raw_title)}</a><span class="meta">${
            m.region !== "IN" ? `<span class="tag">${esc(m.region)}</span>` : ""}${
            m.fx_suspect ? `<span class="tag fx">FX suspect</span>` : ""}${
            m.stale
              ? (ADMIN
                  ? `<span class="tag">${esc(m.store_status || "stale")} run</span>`
                  : `<span class="tag" title="Price from an earlier check">stale</span>`)
              : ""}${
            !m.in_stock ? `<span class="tag oos">out of stock</span>` : ""}</span></div></td>
        <td class="mover-store">${esc(m.store)}${importBadge(m.ships_from_abroad)}</td>
        <td class="num dim mover-was" data-label="Was">${inr(m.prev_price)}</td>
        <td class="num price mover-now">${inr(m.now_price)}</td>
        <td class="num mover-change"><span class="delta ${m.pct < 0 ? "down" : "up"}">${Math.abs(m.pct).toFixed(1)}%</span></td>
      </tr>`).join("")}</tbody></table>
      ${mv.length > MOVERS_PREVIEW
        ? `<button class="showall" id="moversToggle" type="button" aria-expanded="${moversExpanded}">` +
          (moversExpanded ? "Show fewer" : `Show all ${mv.length} changes`) +
          `</button>`
        : ""}</div>`
    : `<div class="empty"><b>Nothing to compare yet</b>Price changes appear after a second run.</div>`;

  const toggle = $("moversToggle");
  if (toggle) {
    toggle.addEventListener("click", () => {
      moversExpanded = !moversExpanded;
      paintMovers();
      // Keep the control under the pointer after a collapse, or the page jumps
      // and the user loses their place.
      if (!moversExpanded) $("moversHead").scrollIntoView({ block: "nearest" });
    });
  }
}

export function initMovers() {
  $("moversStore").addEventListener("change", (event) => {
    moversStore = event.target.value;
    moversExpanded = false;
    paintMovers();
  });
}
