"use strict";

const byId = id => document.getElementById(id);
const filters = byId("filters");
const pageSize = 30;
const names = new Map(Object.entries({
  owned: "Owned", subscription: "Subscription", wishlisted: "Wishlisted", unconfirmed: "Unconfirmed",
  no_longer_have: "No longer held", none: "No copy recorded", ok: "Ready", ready: "Ready",
  "xbox-microsoft": "Microsoft Store", "xbox-ta": "TrueAchievements seed", manual: "Manual entries",
  steam: "Steam", "steam-wishlist": "Steam wishlist", "xbox-wishlist": "Xbox wishlist",
  xbox: "Xbox", "xbox-series": "Xbox Series X|S", "xbox-one": "Xbox One", "xbox-360": "Xbox 360", windows: "Windows",
  ps5: "PlayStation 5", ps4: "PlayStation 4", ps3: "PlayStation 3", switch: "Nintendo Switch",
  "switch-2": "Nintendo Switch 2", "microsoft-store": "Microsoft Store", "playstation-store": "PlayStation Store",
  "nintendo-eshop": "Nintendo eShop", disc: "Disc", digital: "Digital", cartridge: "Cartridge",
  "disc-to-digital": "Disc to digital", main_game: "Game", unknown: "Unknown"
}));
const number = new Intl.NumberFormat();
const dates = new Intl.DateTimeFormat(undefined, {year: "numeric", month: "short", day: "numeric", timeZone: "UTC"});
let sources = null;
let activeRequest;
let pendingSearch;
const collectionTabs = Array.from(filters.querySelectorAll("[data-list]"));
const pendingCounts = new Set();
const filterToggle = byId("filter-toggle");
const filterSelects = byId("catalog-filters").querySelectorAll("select");

function label(value) {
  if (!value) return "";
  return names.get(value) || value.replace(/[-_]/g, " ").replace(/^./, ch => ch.toUpperCase());
}

function date(value) {
  if (!value) return "";
  const parsed = new Date(value);
  return Number.isNaN(parsed.valueOf()) ? "" : dates.format(parsed);
}

function el(tag, className = "", text = "") {
  const node = document.createElement(tag);
  if (className) node.className = className;
  if (text) node.textContent = text;
  return node;
}

function link(text, params, className = "") {
  const node = el("a", className, text);
  node.href = "?" + params;
  return node;
}

function change(params, changes) {
  const result = new URLSearchParams(params);
  for (const [key, value] of Object.entries(changes)) {
    if (value) result.set(key, value);
    else result.delete(key);
  }
  return result;
}

function badge(value) {
  const known = ["owned", "subscription", "wishlisted", "ready"].includes(value);
  return el("span", "tag" + (known ? " " + value : ""), label(value));
}

const platformBrands = new Map(Object.entries({
  xbox: "xbox", "xbox-series": "xbox", "xbox-one": "xbox", "xbox-360": "xbox",
  windows: "windows", ps5: "playstation", ps4: "playstation", ps3: "playstation",
  switch: "nintendo", "switch-2": "nintendo", "xbox-wishlist": "xbox", "steam-wishlist": "steam"
}));

function platformBadge(value) {
  const brand = platformBrands.get(value);
  const chip = el("span", "platform-badge", label(value.replace(/-wishlist$/, "")));
  if (brand) chip.classList.add("brand-" + brand);
  return chip;
}

function platformGroup(values, prefix = "") {
  const group = el("span", "platform-group");
  if (prefix) group.append(el("span", "platform-caption", prefix));
  for (const value of values) group.append(platformBadge(value));
  return group;
}

const unconfirmedStates = new Set(["local", "needs_review", "pending"]);

// A provisional game nobody has settled: its title may belong to a different game.
function matchUnconfirmed(state) {
  return unconfirmedStates.has(state);
}

// Answers resting only on a one-time import describe that import's date, not today.
function snapshotCaption(answer) {
  if (answer?.snapshot_only !== true) return "";
  const when = date(answer.snapshot_as_of);
  return when ? "as of " + when : "dated record";
}

function evidenceNotes(answer, state) {
  const notes = [];
  const caption = snapshotCaption(answer);
  if (caption) {
    const node = el("span", "as-of", caption);
    node.title = "Recorded by a one-time import on that date; not refreshed since.";
    notes.push(node);
  }
  if (matchUnconfirmed(state)) {
    const node = el("span", "tag unconfirmed-match", "Match unconfirmed");
    node.title = "Not matched to a known game yet. This title may be a different game.";
    notes.push(node);
  }
  return notes;
}

function tags(row, state) {
  const group = el("div", "tags");
  group.append(badge(row.verdict));
  if (row.in_wishlist && row.verdict !== "wishlisted") group.append(badge("wishlisted"));
  group.append(...evidenceNotes(row, state));
  return group;
}

const sessionExpired = "Session expired — reload to sign in";

// fetch() rejects with a bare "Failed to fetch" when the sign-in proxy redirects (redirect: "error").
// A second request that does not follow redirects tells an expired session from a lost connection.
async function redirected(url, options) {
  try {
    return (await fetch(url, {...options, redirect: "manual"})).type === "opaqueredirect";
  } catch {
    return false;
  }
}

async function fetchData(endpoint, signal) {
  const url = "./data/" + endpoint;
  const options = {signal, credentials: "same-origin", headers: {Accept: "application/json"}};
  let response;
  try {
    response = await fetch(url, {...options, redirect: "error"});
  } catch (error) {
    if (signal?.aborted || error?.name === "AbortError") throw error;
    throw new Error(await redirected(url, options) ? sessionExpired :
      "Couldn’t reach Game Library. Check the connection and try again.");
  }
  if (!response.ok) {
    if (response.status === 404) throw new Error("This game record is no longer available.");
    if ([401, 403].includes(response.status)) throw new Error(sessionExpired);
    throw new Error("Game Library returned HTTP " + response.status + ".");
  }
  return response.json();
}

function message(title, text, action) {
  const box = el("div", "panel state");
  box.append(el("h3", "", title), el("p", "", text));
  if (action) box.append(action);
  return box;
}

function retry() {
  const node = el("button", "action", "Try again");
  node.type = "button";
  node.addEventListener("click", () => render());
  return node;
}

function notice(text) {
  const warning = byId("coverage-warning");
  warning.hidden = !text;
  warning.className = "notice";
  warning.replaceChildren();
  if (text) warning.append(document.createTextNode(text + " "), link("View sources", "view=sources"));
}

function coverageNote() {
  return "PlayStation and Nintendo ownership currently covers manually recorded copies. The TrueAchievements seed reflects its export date.";
}

async function getSources(signal, refresh) {
  if (refresh || !sources) {
    const response = await fetchData("sources", signal);
    if (!Array.isArray(response.sources)) throw new Error("Source coverage is unavailable.");
    sources = response.sources;
  }
  return sources;
}

function sourceDate(sourceId) {
  return date(sources?.find(s => s.id === sourceId)?.data_at);
}

function setCollectionCount(tab, total) {
  tab.querySelector(".collection-count").replaceChildren(
    document.createTextNode(number.format(total)), el("span", "sr", total === 1 ? " title" : " titles"));
}

// [visually hidden separator, visible text]: screen readers hear "…titles, 2,667 owned".
function ownedCountParts(total) {
  return [", ", number.format(total) + " owned"];
}

async function loadOwnedCount(tab) {
  const owned = tab.querySelector(".owned-count");
  if (!owned || owned.textContent || pendingCounts.has(owned)) return;
  pendingCounts.add(owned);
  try {
    const result = await fetchData("games?" + new URLSearchParams({list: "library", owned: "true", limit: "1"}));
    if (Number.isInteger(result.total)) {
      const [separator, text] = ownedCountParts(result.total);
      owned.replaceChildren(el("span", "sr", separator), document.createTextNode(text));
    }
  } catch {
    // The total alone still shows; the owned share is filled in on a later visit.
  } finally {
    pendingCounts.delete(owned);
  }
}

async function loadCollectionCount(tab) {
  if (tab.querySelector(".collection-count").textContent || pendingCounts.has(tab)) return;
  pendingCounts.add(tab);
  try {
    const query = new URLSearchParams({limit: "1"});
    if (tab.dataset.list) query.set("list", tab.dataset.list);
    const result = await fetchData("games?" + query);
    if (Number.isInteger(result.total)) setCollectionCount(tab, result.total);
  } catch {
    // Keep the collection navigable if its count is temporarily unavailable.
  } finally {
    pendingCounts.delete(tab);
  }
}

function showCoverage() {
  const unavailable = sources?.filter(s => s.state !== "ok") || [];
  if (!sources) notice("Source readiness could not be checked. Coverage is uncertain.");
  else if (unavailable.length) notice("Coverage is incomplete for " + unavailable.map(s => label(s.id)).join(", ") + ".");
  else notice("");
}

function prepareFilters(params) {
  const list = params.get("list") || "";
  for (const tab of collectionTabs) {
    if (tab.dataset.list === list) tab.setAttribute("aria-current", "page");
    else tab.removeAttribute("aria-current");
  }
  const search = filters.elements.q;
  if (search.value !== (params.get("q") || "")) search.value = params.get("q") || "";
  let activeFilters = 0;
  for (const field of filterSelects) {
    const applicable = field.hasAttribute("data-wishlist") === (list === "wishlist");
    field.disabled = !applicable;
    field.closest("label").hidden = !applicable;
    field.value = applicable ? params.get(field.name) || "" : "";
    if (field.value) activeFilters++;
  }
  byId("filter-toggle-label").textContent = activeFilters ? "Filters (" + activeFilters + ")" : "Filters";
}

function queryFor(params) {
  const query = new URLSearchParams({limit: String(pageSize)});
  const list = params.get("list");
  if (["library", "wishlist"].includes(list)) query.set("list", list);
  if (params.get("q")?.trim()) query.set("q", params.get("q").trim());
  for (const field of filterSelects) {
    if (!field.disabled && field.value) query.set(field.name, field.value);
  }
  const offset = Number(params.get("offset"));
  if (Number.isSafeInteger(offset) && offset > 0) query.set("offset", String(offset));
  return query;
}

function pageNav(result, params) {
  const nav = el("div", "pagination");
  if (!result.total) return nav;
  const count = el("span", "mono", number.format(result.offset + 1) + "–" +
    number.format(result.offset + result.games.length) + " of " + number.format(result.total));
  const buttons = el("div", "page-buttons");
  if (result.offset > 0) buttons.append(link("Previous", change(params, {offset: Math.max(0, result.offset-pageSize)}), "action"));
  if (result.offset + result.games.length < result.total) buttons.append(link("Next", change(params, {offset: result.offset+pageSize}), "action"));
  nav.append(count, buttons);
  return nav;
}

async function showCatalog(params, signal) {
  prepareFilters(params);
  const query = queryFor(params);
  const list = query.get("list") || "";
  const unfiltered = [...query.keys()].every(key => ["list", "limit", "offset"].includes(key));
  for (const tab of collectionTabs) {
    if (!unfiltered || tab.dataset.list !== list) loadCollectionCount(tab);
    loadOwnedCount(tab);
  }
  const results = byId("results");
  const count = byId("result-count");
  document.title = "Browse · Game Library";
  byId("results-title").textContent = params.get("list") === "wishlist" ? "Wishlist" :
    params.get("list") === "library" ? "Library (owned, subscription and other access)" : "All games";
  count.textContent = "Loading…";
  results.setAttribute("aria-busy", "true");
  results.replaceChildren();
  byId("pagination").replaceChildren();
  try {
    const result = await fetchData("games?" + query, signal);
    if (signal.aborted) return;
    if (!Array.isArray(result.games) || !Number.isInteger(result.total)) throw new Error("The game list is unavailable.");
    if (result.offset >= result.total && result.offset > 0) {
      go(change(params, {offset: 0}), true);
      return;
    }
    if (unfiltered) setCollectionCount(collectionTabs.find(tab => tab.dataset.list === list), result.total);
    count.textContent = number.format(result.total) + (result.total === 1 ? " title" : " titles");
    if (!result.games.length) {
      results.append(message("No games found", "Try another search or clear the filters. " + coverageNote(),
        link("Clear filters", query.has("list") ? new URLSearchParams({list: query.get("list")}) : "", "action")));
      return;
    }
    const grid = el("div", "grid");
    const header = el("div", "table-head");
    const wishlistView = list === "wishlist";
    header.append(el("span", "", "Title"), el("span", "", wishlistView ? "Store" : "Access"));
    grid.append(header);
    for (const game of result.games) {
      const row = link("", change(params, {game: game.id}), "game-row");
      const arrow = el("span", "chevron");
      arrow.setAttribute("aria-hidden", "true");
      const title = el("span", "game-title");
      title.append(el("span", "game-name", game.name));
      if (wishlistView) title.append(...evidenceNotes(game, game.match_state));
      const platforms = el("span", "game-platforms");
      if (game.platforms?.length) platforms.append(platformGroup(game.platforms));
      if (game.observed_platforms?.length) platforms.append(platformGroup(game.observed_platforms, "Observed on"));
      if (wishlistView && game.verdict !== "wishlisted") platforms.prepend(badge(game.verdict));
      if (!wishlistView && game.wishlist_sources?.length) {
        platforms.append(platformGroup(game.wishlist_sources, "Wishlisted on"));
      }
      if (platforms.childElementCount) title.append(platforms);
      let summary;
      if (wishlistView) {
        summary = game.wishlist_sources?.length ? platformGroup(game.wishlist_sources) : el("span", "meta", "Store unknown");
      } else {
        summary = tags(game, game.match_state);
      }
      row.append(title, summary, arrow);
      grid.append(row);
    }
    results.append(grid);
    byId("pagination").append(pageNav(result, params));
  } catch (error) {
    if (signal.aborted) return;
    count.textContent = "";
    results.replaceChildren(message("Couldn’t load the catalog", error.message, retry()));
  } finally {
    if (!signal.aborted) results.removeAttribute("aria-busy");
  }
}

function detailSection(title, items) {
  const section = el("section", "detail-block");
  const box = el("div", "panel");
  box.append(...items);
  section.append(el("h2", "", title), box);
  return section;
}

// A copy whose status rests on a one-time import. A status the owner corrected is not (snapshot: false).
function copyDating(copy) {
  const dated = "snapshot" in copy ? copy.snapshot === true : copy.source === "xbox-ta";
  if (!dated) return "";
  const recorded = date(copy.as_of) || sourceDate(copy.source);
  return recorded ? "Recorded " + recorded + " by a one-time import" : "Dated import record";
}

function copyRecord(copy, params) {
  const record = el("div", "record");
  const head = el("div", "record-head");
  head.append(el("h3", "", copy.source_title || "Copy title unavailable"), badge(copy.status));
  record.append(head);
  if (copy.platforms.length) {
    const basis = copy.platform_basis === "observed" ? "Observed on" : "";
    record.append(platformGroup(copy.platforms, basis));
  } else {
    record.append(el("p", "meta", "Platform unspecified"));
  }
  const meta = [label(copy.format)];
  if (copy.storefront && copy.storefront !== "unknown" && label(copy.storefront) !== label(copy.source)) {
    meta.push(label(copy.storefront));
  }
  meta.push("Source: " + label(copy.source));
  record.append(el("p", "meta", meta.join(" · ")));
  const context = [];
  if (copy.status_detail && copy.status_detail.toLowerCase() !== label(copy.status).toLowerCase()) context.push(copy.status_detail);
  if (copy.acquired_at) context.push("Acquired " + date(copy.acquired_at));
  const dating = copyDating(copy);
  if (dating) context.push(dating);
  if (context.length) record.append(el("p", "meta", context.join(" · ")));
  if (copy.via_bundle) {
    const via = el("p", "meta");
    via.append(link("Included with a bundle", change(params, {game: copy.via_bundle})));
    record.append(via);
  }
  return record;
}

async function showDetail(params, signal) {
  const panel = byId("game-detail");
  const back = link("← Back to catalog", change(params, {game: null}), "back");
  panel.replaceChildren(back, el("p", "state", "Loading game…"));
  try {
    const id = params.get("game");
    if (!/^\d+$/.test(id)) throw new Error("This game ID is invalid.");
    const detail = await fetchData("games/" + id, signal);
    if (signal.aborted) return;
    document.title = detail.game.name + " · Game Library";
    const title = el("div", "page-title");
    const typeYear = [label(detail.game.game_type), detail.game.release_year].filter(Boolean).join(" · ");
    title.append(el("h1", "", detail.game.name));
    if (typeYear) title.append(el("p", "", typeYear));
    title.append(tags(detail, detail.game.match_state));
    panel.replaceChildren(back, title);
    if (detail.owned.length) panel.append(detailSection("Copies and access", detail.owned.map(copy => copyRecord(copy, params))));
    if (detail.wishlisted.length) {
      const wishes = detail.wishlisted.map(wish => {
        const item = el("div", "record");
        item.append(el("h3", "", wish.title), platformGroup([wish.source]));
        if (wish.via_bundle) item.append(link("Wishlisted through a bundle", change(params, {game: wish.via_bundle}), "meta"));
        return item;
      });
      panel.append(detailSection("Wishlist entries", wishes));
    }
    if (!detail.owned.length) panel.append(el("p", "coverage", "No copy is recorded for this title. " + coverageNote()));
    if (detail.relations.length) {
      const relations = detail.relations.map(relation => {
        const item = el("div", "record");
        const text = relation.kind === "edition_of" ? (relation.direction === "in" ? "Edition of this game" : "Base game") :
          relation.kind === "bundle_contains" ? (relation.direction === "in" ? "Included in bundle" : "Included title") :
          relation.direction === "in" ? label(relation.kind) + " this game" : label(relation.kind);
        item.append(link(relation.game.name, change(params, {game: relation.game.id})), el("p", "meta", text));
        return item;
      });
      panel.append(detailSection("Related titles", relations));
    }
  } catch (error) {
    if (!signal.aborted) panel.replaceChildren(back, message("Couldn’t open this game", error.message, retry()));
  }
}

function showSources() {
  const panel = byId("sources");
  document.title = "Sources · Game Library";
  const title = el("div", "page-title");
  title.append(el("h1", "", "Sources"), el("p", "", "Coverage and snapshot dates for the library and wishlists."));
  panel.replaceChildren(title);
  if (!sources) {
    panel.append(message("Couldn’t load sources", "Reload the source status to check coverage.", retry()));
    return;
  }
  const records = sources.map(source => {
    const row = el("div", "source");
    const head = el("div", "source-head");
    head.append(el("h3", "", label(source.id)), badge(source.state === "ok" ? "ready" : source.state));
    row.append(head);
    const asOf = date(source.data_at);
    const count = number.format(source.entries) + (source.entries === 1 ? " entry" : " entries");
    const snapshot = source.id === "manual" ? "Recorded on demand" : asOf ?
      (source.id === "xbox-ta" ? "One-time seed from " : "Snapshot from ") + asOf : "Snapshot date unavailable";
    row.append(el("p", "meta", count + " · " + snapshot));
    if (source.reason) row.append(el("p", "meta", source.reason));
    return row;
  });
  const list = el("div", "panel");
  list.append(...records);
  const note = el("aside", "coverage");
  note.append(el("h3", "", "Coverage"), el("p", "", coverageNote()));
  panel.append(list, note);
}

async function render() {
  clearTimeout(pendingSearch);
  activeRequest?.abort();
  activeRequest = new AbortController();
  const signal = activeRequest.signal;
  const params = new URLSearchParams(location.search);
  const sourceView = params.get("view") === "sources";
  const detail = !sourceView && params.has("game");
  byId("catalog").hidden = sourceView || detail;
  byId("game-detail").hidden = !detail;
  byId("sources").hidden = !sourceView;
  for (const [nav, current] of [["browse-nav", !sourceView], ["sources-nav", sourceView]]) {
    if (current) byId(nav).setAttribute("aria-current", "page");
    else byId(nav).removeAttribute("aria-current");
  }
  if (sourceView) byId("sources").replaceChildren(el("p", "state", "Loading sources…"));
  const coverage = getSources(signal, sourceView).catch(() => { if (!signal.aborted) sources = null; });
  if (!sourceView && !detail) showCatalog(params, signal);
  await coverage;
  if (signal.aborted) return;
  if (sourceView) { notice(""); showSources(); }
  else { showCoverage(); if (detail) showDetail(params, signal); }
}

function go(params, replace = false, focus = false) {
  const query = String(params);
  const path = location.pathname + (query ? "?" + query : "");
  if (replace) history.replaceState(null, "", path);
  else history.pushState(null, "", path);
  render();
  if (focus) { byId("main").focus({preventScroll: true}); window.scrollTo(0, 0); }
}

document.addEventListener("click", event => {
  if (event.defaultPrevented || event.button !== 0 || event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return;
  const anchor = event.target.closest("a");
  if (!anchor || anchor.hash || anchor.origin !== location.origin || anchor.pathname !== location.pathname) return;
  event.preventDefault();
  go(new URLSearchParams(anchor.search), false, true);
});

filterToggle.addEventListener("click", () => {
  filterToggle.setAttribute("aria-expanded", String(filterToggle.getAttribute("aria-expanded") !== "true"));
});

filters.addEventListener("submit", event => {
  event.preventDefault();
  go(change(new URLSearchParams(location.search), {q: filters.elements.q.value, offset: 0}), true);
});
filters.elements.q.addEventListener("input", () => {
  clearTimeout(pendingSearch);
  activeRequest?.abort();
  const params = change(new URLSearchParams(location.search), {q: filters.elements.q.value, offset: 0});
  history.replaceState(null, "", "?" + params);
  byId("results").replaceChildren();
  byId("results").setAttribute("aria-busy", "true");
  byId("pagination").replaceChildren();
  byId("result-count").textContent = "Searching…";
  pendingSearch = setTimeout(render, 300);
});
filters.addEventListener("change", event => {
  if (event.target.tagName !== "SELECT") return;
  go(change(new URLSearchParams(location.search), {[event.target.name]: event.target.value, q: filters.elements.q.value, offset: 0}));
});
window.addEventListener("popstate", render);
render();
