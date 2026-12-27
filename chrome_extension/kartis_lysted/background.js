// Click the toolbar button → open Lysted in a tab, read the same three things
// the server's scraper reads (inventory grid, purchases, sales API) with your
// own signed-in session, then move that tab to kartis.homes/lysted-pull and
// post them from there. Posting from a Kartis page means Chrome's own Kartis
// login is used, so no password or token is stored in this extension.
//
// Only raw cell text / raw API rows are sent. All parsing is in scraper.py, so
// a row read here gets the same id as one read by the server.

const LYSTED = "https://app.lysted.com";
const KARTIS_PAGE = "https://kartis.homes/lysted-pull";
const SALES_DAYS = 90;            // the server only looks back 7
const SALES_PER_PAGE = 500;
const WAIT_FOR_PERSON_MS = 4 * 60 * 1000;   // sign-in or a Cloudflare check
const MAX_PAGES = 60;

let running = false;
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

async function inTab(tabId, func, ...args) {
  const [res] = await chrome.scripting.executeScript({ target: { tabId }, func, args });
  return res && res.result;
}

// --- functions that run inside the page (each must be self-contained) --------

function pageNote(msg, bad) {
  let box = document.getElementById("kartis-pull-note");
  if (!box) {
    box = document.createElement("div");
    box.id = "kartis-pull-note";
    box.style.cssText = "position:fixed;z-index:2147483647;right:16px;bottom:16px;background:#161b22;"
      + "font:13px/1.5 system-ui,sans-serif;padding:12px 16px;border-radius:8px;max-width:340px;"
      + "box-shadow:0 6px 24px rgba(0,0,0,.35);white-space:pre-wrap";
    document.documentElement.appendChild(box);
  }
  box.style.color = bad ? "#ff7b72" : "#e6edf3";
  box.textContent = msg;
}

function pageState(path) {
  let signedIn = false;
  try {
    const a = JSON.parse(localStorage.getItem("ninja-auth") || "{}");
    signedIn = !!a.token && (!a.expiresAt || a.expiresAt * 1000 > Date.now());
  } catch (e) { /* not signed in */ }
  const rows = [...document.querySelectorAll("table.b-table tbody tr")];
  return {
    app: location.hostname === "app.lysted.com",
    onPath: location.pathname.replace(/\/+$/, "") === path,
    signedIn,
    rows: rows.filter((r) => path === "/tickets"
      ? r.querySelector("span.smart-title") : r.querySelectorAll("td").length >= 5).length,
    empty: !!document.querySelector("table.b-table tr.b-table-empty-row"),
    // Last cell left out: it holds the ⋮ menu, whose text comes and goes.
    sig: rows.map((r) => [...r.querySelectorAll("td")].slice(0, -1).map((td) => td.innerText).join("|")).join("\n"),
  };
}

async function pageReadInventory() {
  const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
  const text = (el) => (el ? (el.innerText || "").trim() : null);
  const SH = 'a[href*="stubhub.com"]';
  const out = [];
  for (const tr of document.querySelectorAll("table.b-table tbody tr")) {
    const name = text(tr.querySelector("span.smart-title"));
    if (!name) continue;
    const secondary = tr.querySelector("td[aria-colindex='1'] div.secondary");
    // The StubHub link sits in the row's ⋮ menu, which is only built once open.
    let link = tr.querySelector(SH);
    if (!link) {
      const toggle = tr.querySelector("td:last-child button.dropdown-toggle")
        || tr.querySelector("button.dropdown-toggle") || tr.querySelector('button[aria-haspopup="menu"]');
      if (toggle) {
        toggle.click();
        for (let i = 0; i < 6 && !link; i++) {
          await sleep(50);
          link = tr.querySelector(SH) || document.querySelector(".dropdown-menu.show " + SH);
        }
        if (toggle.getAttribute("aria-expanded") === "true") toggle.click();
      }
    }
    out.push({
      event_name: name,
      event_date: secondary ? text(secondary.querySelector("b")) : null,
      secondary: text(secondary),
      counts: text(tr.querySelector("td[aria-colindex='2'] div.primary")),
      prices: text(tr.querySelector("td[aria-colindex='2'] div.secondary")),
      stubhub_url: link ? link.href : null,
    });
  }
  return out;
}

function pageReadPurchases() {
  return [...document.querySelectorAll("table.b-table tbody tr[role='row']")]
    .map((tr) => [...tr.querySelectorAll("td")].map((td) => (td.innerText || "").trim()))
    .filter((cells) => cells.length >= 5);
}

function pageNext() {
  for (const sel of [
    'ul.pagination li:not(.disabled) button[aria-label*="next" i]',
    'ul.pagination li:not(.disabled) a[aria-label*="next" i]',
    'button[aria-label="Go to next page"]:not([disabled])',
    'a[aria-label="Go to next page"]:not([aria-disabled="true"])',
  ]) {
    const b = document.querySelector(sel);
    if (b && !b.disabled && !b.closest(".disabled, [aria-disabled='true']")) { b.click(); return true; }
  }
  return false;
}

// The app's own sales call, with the token it keeps in this page.
async function pageReadSales(since, perPage) {
  let auth = {};
  try { auth = JSON.parse(localStorage.getItem("ninja-auth") || "{}"); } catch (e) { /* below */ }
  if (!auth.token) return { error: "no Lysted session on the page" };
  let base = "https://api.lysted.com";
  try {
    const u = new URL(auth.api);
    if (u.protocol === "https:" && u.hostname.endsWith(".lysted.com")) base = auth.api.replace(/\/+$/, "");
  } catch (e) { /* keep the default */ }
  const url = `${base}/api/sales?search=saledate.min:${since}&dateOffset=240&perPage=${perPage}&force=true`;
  let error = "no answer";
  for (const credentials of ["same-origin", "include"]) {
    try {
      const r = await fetch(url, { credentials, headers: {
        Authorization: "Bearer " + auth.token, accept: "application/json, text/plain, */*" } });
      if (!r.ok) { error = "HTTP " + r.status; continue; }
      const d = await r.json();
      const rows = d.rows || d.data;
      if (Array.isArray(rows)) return { rows };
      error = "unexpected answer";
    } catch (e) { error = String((e && e.message) || e); }
  }
  return { error };
}

async function pagePost(payload) {
  try {
    const r = await fetch("/api/lysted/import", {
      method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(payload) });
    const d = await r.json().catch(() => null);
    return r.ok && d ? { ok: true } : { error: (d && d.error) || "Kartis answered HTTP " + r.status };
  } catch (e) { return { error: String((e && e.message) || e) }; }
}

// --- the run -----------------------------------------------------------------

// Tab gone = the person closed it: stop instead of waiting out the clock.
async function getTab(tabId) {
  try { return await chrome.tabs.get(tabId); }
  catch (e) { throw new Error("The Lysted tab was closed."); }
}

async function note(tabId, msg, bad) {
  try { await inTab(tabId, pageNote, msg, !!bad); } catch (e) { /* page mid-load */ }
}

// Go to a Lysted page and wait for its table. A Cloudflare check or a sign-in
// page is left for the person; the read carries on once the table is there.
async function openLysted(tabId, path, label) {
  await chrome.tabs.update(tabId, { url: LYSTED + path });
  const start = Date.now();
  let last = null, movedAt = start, readySince = 0;
  while (Date.now() - start < WAIT_FOR_PERSON_MS) {
    await sleep(700);
    const tab = await getTab(tabId);
    let s = null;
    try { s = await inTab(tabId, pageState, path); } catch (e) { /* mid-load, or on the login site */ }
    if (s && s.app && s.onPath && (s.rows || s.empty)) {
      if (s.sig === last) {
        // An "empty" table can be the moment before the rows load.
        if (s.rows || Date.now() - readySince > 5000) return s;
      } else { last = s.sig; readySince = Date.now(); }
      await note(tabId, `Kartis: reading ${label}…`);
      continue;
    }
    last = null;
    const waited = Date.now() - start;
    // Signed in again but dropped on another page: go back to ours.
    if (s && s.app && s.signedIn && !s.onPath && tab.status === "complete" && Date.now() - movedAt > 8000) {
      movedAt = Date.now();
      await chrome.tabs.update(tabId, { url: LYSTED + path });
      continue;
    }
    if (waited > 12000) {
      chrome.action.setBadgeText({ text: "!" });
      await note(tabId, `Kartis: waiting for Lysted ${label}.\nIf Lysted wants a sign-in or a "verify you are human" `
        + "check, do it here and the pull carries on by itself.");
    } else await note(tabId, `Kartis: opening Lysted ${label}…`);
  }
  throw new Error(`Lysted ${label} never loaded (signed out, or a check is waiting?)`);
}

// Every page of a table. Returns {rows, error}; a paging problem keeps the
// rows read so far and says the read was cut short.
async function readTable(tabId, path, label, reader) {
  let state = await openLysted(tabId, path, label);
  chrome.action.setBadgeText({ text: "…" });
  const rows = [];
  for (let n = 1; ; n++) {
    rows.push(...((await inTab(tabId, reader)) || []));
    await note(tabId, `Kartis: ${label}, ${rows.length} rows read…`);
    if (n >= MAX_PAGES) return { rows, error: `stopped after ${MAX_PAGES} pages` };
    const before = (await inTab(tabId, pageState, path)).sig;
    if (!(await inTab(tabId, pageNext))) return { rows, error: null };
    let last = before, turned = false;
    for (let i = 0; i < 40 && !turned; i++) {
      await sleep(400);
      state = await inTab(tabId, pageState, path);
      turned = state.rows > 0 && state.sig !== before && state.sig === last;
      last = state.sig;
    }
    if (!turned) return { rows, error: `page ${n + 1} never loaded` };
  }
}

function daysAgo(n) {
  const d = new Date(Date.now() - n * 86400000);
  return `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, "0")}-${String(d.getDate()).padStart(2, "0")}`;
}

async function readSales(tabId) {
  await note(tabId, "Kartis: reading Lysted sales…");
  const all = await inTab(tabId, pageReadSales, daysAgo(SALES_DAYS), SALES_PER_PAGE);
  if (!all || all.error) return { rows: null, error: (all && all.error) || "no answer" };
  if (all.rows.length < SALES_PER_PAGE) return { rows: all.rows, error: null };
  // Full page: the list may be cut, so make sure the newest sales are in it.
  const recent = await inTab(tabId, pageReadSales, daysAgo(14), SALES_PER_PAGE);
  return { rows: all.rows.concat((recent && recent.rows) || []),
           error: `more than ${SALES_PER_PAGE} sales in ${SALES_DAYS} days, so some older ones may be missing` };
}

async function openKartis(tabId) {
  await chrome.tabs.update(tabId, { url: KARTIS_PAGE });
  const start = Date.now();
  while (Date.now() - start < WAIT_FOR_PERSON_MS) {   // Chrome may ask for the Kartis login
    await sleep(500);
    const tab = await getTab(tabId);
    if (tab.status !== "complete" || !(tab.url || "").startsWith(KARTIS_PAGE)) continue;
    try { if (await inTab(tabId, () => !!document.getElementById("lysted-pull-page"))) return; } catch (e) { /* loading */ }
  }
  throw new Error("Kartis did not open. Sign in at kartis.homes, then click again.");
}

async function run(from) {
  const tab = await chrome.tabs.create({ url: "about:blank", index: from.index + 1, active: true });
  const payload = { inventory: null, purchases: null, sales: null, errors: {} };
  const step = async (key, fn) => {
    try {
      const r = await fn();
      payload[key] = r.rows;
      if (r.error) payload.errors[key] = r.error;
    } catch (e) {
      await getTab(tab.id);
      payload.errors[key] = String((e && e.message) || e);
    }
  };
  try {
    await step("inventory", () => readTable(tab.id, "/tickets", "inventory", pageReadInventory));
    // Inventory never loading means Lysted is not reachable at all; don't make
    // the person sit through the same wait again for purchases.
    if (payload.inventory === null) throw new Error(payload.errors.inventory);
    await step("purchases", () => readTable(tab.id, "/purchases", "purchases", pageReadPurchases));
    await step("sales", () => readSales(tab.id));
    await openKartis(tab.id);
    const sent = await inTab(tab.id, pagePost, payload);
    if (!sent || sent.error) throw new Error("Kartis did not take it: " + ((sent && sent.error) || "no answer"));
    await chrome.tabs.reload(tab.id);              // the page shows what landed
    const partial = Object.keys(payload.errors).length > 0;
    chrome.action.setBadgeBackgroundColor({ color: partial ? "#b45309" : "#059669" });
    chrome.action.setBadgeText({ text: partial ? "!" : "✓" });
    chrome.action.setTitle({ title: "Pull Lysted into Kartis\nLast pull " + new Date().toLocaleString() });
  } catch (e) {
    const msg = String((e && e.message) || e);
    chrome.action.setBadgeBackgroundColor({ color: "#dc2626" });
    chrome.action.setBadgeText({ text: "✕" });
    chrome.action.setTitle({ title: "Pull Lysted into Kartis\nFailed: " + msg });
    await note(tab.id, "Kartis pull failed: " + msg, true);
  }
}

chrome.action.onClicked.addListener(async (from) => {
  if (running) return;
  running = true;
  chrome.action.setBadgeBackgroundColor({ color: "#2563eb" });
  chrome.action.setBadgeText({ text: "…" });
  // Chrome stops an idle worker after 30s, which a long page read can exceed.
  const alive = setInterval(() => chrome.runtime.getPlatformInfo(() => {}), 20000);
  try { await run(from); } finally { clearInterval(alive); running = false; }
});
