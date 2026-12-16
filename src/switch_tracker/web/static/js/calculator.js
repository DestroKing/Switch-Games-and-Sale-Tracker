/** Interactive Import Price Calculator dialog (+30.98% Indian customs duty + shipping). */

import { $, esc, inr } from "./dom.js";
import { api } from "./api.js";

const DEFAULT_CUSTOMS_PCT = 30.98;
const FALLBACK_RATES = {
  INR: 1,
  USD: 85,
  CAD: 60,
  JPY: 0.56,
  HKD: 11,
  EUR: 92,
  GBP: 108,
};

let fxRates = {};
let fxLoaded = false;
let rateDirty = false;
let customsDirty = false;
let returnFocusEl = null;

function rateFor(currency) {
  if (currency === "INR") return { rate: 1, date: null, live: true };
  const live = fxRates[currency];
  if (live && live.rate > 0) return { rate: live.rate, date: live.date, live: true };
  return { rate: FALLBACK_RATES[currency] ?? 1, date: null, live: false };
}

function syncRateField(force = false) {
  const currency = $("calcCurrency")?.value || "USD";
  const rateInput = $("calcRate");
  const hint = $("calcRateHint");
  if (!rateInput) return;

  const info = rateFor(currency);
  rateInput.disabled = currency === "INR";
  if (force || !rateDirty || currency === "INR") {
    rateInput.value = currency === "INR" ? "1" : String(Number(info.rate.toFixed(4)));
  }
  if (hint) {
    if (currency === "INR") {
      hint.textContent = "Already in INR";
    } else if (rateDirty && !force) {
      hint.textContent = "Custom exchange rate";
    } else if (info.live && info.date) {
      hint.textContent = `Live tracker rate (${info.date}) — editable`;
    } else {
      hint.textContent = "Approximate rate — edit to match your card rate";
    }
  }
}

function recalculate() {
  const out = $("calcResult");
  if (!out) return;

  const price = Math.max(0, Number($("calcPrice")?.value) || 0);
  const shipping = Math.max(0, Number($("calcShipping")?.value) || 0);
  const rate = Math.max(0, Number($("calcRate")?.value) || 0);
  const customsPct = Math.max(0, Number($("calcCustoms")?.value) || 0);

  if (!(price > 0) || !(rate > 0)) {
    out.innerHTML = `<p class="muted">Enter a game price to estimate landed cost in India.</p>`;
    return;
  }

  const baseInr = (price + shipping) * rate;
  const dutyInr = baseInr * (customsPct / 100);
  const totalInr = baseInr + dutyInr;

  out.innerHTML = `
    <div class="calc-row">
      <span>Item + shipping (INR)</span>
      <strong>${esc(inr(baseInr))}</strong>
    </div>
    <div class="calc-row">
      <span>Estimated customs (${esc(customsPct.toFixed(2).replace(/\.00$/, ""))}%)</span>
      <strong>+ ${esc(inr(dutyInr))}</strong>
    </div>
    <div class="calc-row calc-total">
      <span>Estimated landed total</span>
      <strong>${esc(inr(totalInr))}</strong>
    </div>
  `;
}

async function ensureFxLoaded() {
  if (fxLoaded) return;
  fxLoaded = true;
  try {
    const data = await api("/api/fx");
    if (data && typeof data.rates === "object" && data.rates) {
      fxRates = data.rates;
    }
    if (data && typeof data.customs_pct === "number" && $("calcCustoms") && !customsDirty) {
      $("calcCustoms").value = String(data.customs_pct);
    }
  } catch {
    fxLoaded = false;
  }
  syncRateField();
  recalculate();
}

export function openImportCalculator(triggerEl = null) {
  const dialog = $("importCalcDialog");
  if (!dialog) return;
  returnFocusEl = triggerEl || document.activeElement;
  if ($("calcCustoms") && !$("calcCustoms").value) {
    $("calcCustoms").value = String(DEFAULT_CUSTOMS_PCT);
  }
  syncRateField();
  recalculate();
  if (!dialog.open) dialog.showModal();
  $("calcPrice")?.focus({ preventScroll: true });
  ensureFxLoaded();
}

export function initImportCalculator() {
  const trigger = $("openImportCalc");
  const dialog = $("importCalcDialog");
  if (!trigger || !dialog) return;

  trigger.addEventListener("click", () => openImportCalculator(trigger));

  dialog.addEventListener("click", (e) => {
    if (e.target === dialog || e.target.closest("#calcClose")) {
      dialog.close();
    }
  });

  $("calcCurrency")?.addEventListener("change", () => {
    rateDirty = false;
    syncRateField(true);
    recalculate();
  });

  $("calcRate")?.addEventListener("input", () => {
    rateDirty = true;
    recalculate();
  });
  $("calcCustoms")?.addEventListener("input", () => {
    customsDirty = true;
    recalculate();
  });
  for (const id of ["calcPrice", "calcShipping"]) {
    $(id)?.addEventListener("input", recalculate);
  }

  dialog.addEventListener("close", () => {
    const target = returnFocusEl;
    returnFocusEl = null;
    if (target && target.isConnected && typeof target.focus === "function") {
      target.focus({ preventScroll: true });
    }
  });
}
