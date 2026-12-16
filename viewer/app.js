"use strict";
// Memoria memory viewer: browse what one API key may read. Read-only.
//
// Safety rules:
// - Memory text is always inserted as plain text (never as HTML), so nothing an agent
//   writes in a memory can run in this page.
// - The key is kept in this page's memory, and in sessionStorage only if the person asks
//   (never localStorage, a cookie or the address). It's sent only in the Authorization
//   header, and never logged.

const $ = (selector) => document.querySelector(selector);
const STORE_NAME = "memoria-viewer-key";
const PAGE = 20;
const state = { key: null, offset: 0, total: 0, loading: 0 };

// Build an element: h("div", {class: "x", onclick: fn}, "text", childElement, ...)
function h(tag, attrs = {}, ...children) {
  const el = document.createElement(tag);
  for (const [key, value] of Object.entries(attrs)) {
    if (value === false || value == null) continue;
    if (key.startsWith("on")) el.addEventListener(key.slice(2), value);
    else if (key === "class") el.className = value;
    else el.setAttribute(key, value === true ? "" : value);
  }
  for (const child of children.flat()) {
    if (child == null || child === false) continue;
    el.append(child instanceof Node ? child : document.createTextNode(String(child)));
  }
  return el;
}

// ---------- the key ----------

function storedKey() {
  try { return sessionStorage.getItem(STORE_NAME); } catch { return null; }
}
function storeKey(key) {
  try { sessionStorage.setItem(STORE_NAME, key); } catch { /* private window: memory only */ }
}
function forgetKey() {
  state.key = null;
  try { sessionStorage.removeItem(STORE_NAME); } catch { /* nothing stored */ }
}

class KeyRefused extends Error {}

async function api(path, params = {}) {
  const query = new URLSearchParams();
  for (const [name, value] of Object.entries(params)) {
    if (value !== "" && value != null) query.set(name, String(value));
  }
  const response = await fetch(path + (query.toString() ? "?" + query : ""), {
    headers: { Authorization: "Bearer " + state.key },  // (the key never goes in the address)
    credentials: "omit",
    cache: "no-store",
  });
  let data = {};
  try { data = await response.json(); } catch { /* empty reply */ }
  if (response.status === 401) throw new KeyRefused(data.message || "That key isn't valid.");
  if (!response.ok) throw new Error(data.message || "Something went wrong. Please try again.");
  return data;
}

function showKeyView(message) {
  $("#browse-view").hidden = true;
  $("#who").hidden = true;
  $("#key-view").hidden = false;
  $("#list").replaceChildren();
  $("#key-error").hidden = !message;
  $("#key-error").textContent = message || "";
  $("#key").focus();
}

async function openWithKey(key, remember) {
  state.key = key;
  $("#key").value = "";  // (don't leave it in the field)
  try {
    const meta = await api("/api/viewer/meta");
    if (remember) storeKey(key);
    fillFilters(meta);
    $("#who-text").textContent = "Agent " + meta.agent + " · account " + meta.account;
    $("#key-view").hidden = true;
    $("#browse-view").hidden = false;
    $("#who").hidden = false;
    state.offset = 0;
    await load();
  } catch (error) {
    forgetKey();
    showKeyView(error.message);
  }
}

$("#open").addEventListener("click", () => {
  const key = $("#key").value.trim();
  if (!key) { showKeyView("Paste an API key first (it starts with mem_)."); return; }
  openWithKey(key, $("#remember").checked);
});
$("#key").addEventListener("keydown", (e) => { if (e.key === "Enter") $("#open").click(); });
$("#logout").addEventListener("click", () => { forgetKey(); showKeyView(""); });

// ---------- filters ----------

function fillSelect(select, allLabel, values) {
  select.replaceChildren(h("option", { value: "" }, allLabel),
    ...values.map((v) => h("option", { value: v }, v)));
}

function fillFilters(meta) {
  fillSelect($("#project"), "All projects", meta.projects || []);
  fillSelect($("#topic"), "All topics", meta.topics || []);
}

let searchTimer;
$("#q").addEventListener("input", () => {
  clearTimeout(searchTimer);
  searchTimer = setTimeout(() => { state.offset = 0; load(); }, 300);
});
for (const id of ["#project", "#topic", "#outcome"]) {
  $(id).addEventListener("change", () => { state.offset = 0; load(); });
}
$("#prev").addEventListener("click", () => { state.offset = Math.max(0, state.offset - PAGE); load(); });
$("#next").addEventListener("click", () => { state.offset += PAGE; load(); });

// ---------- the list ----------

const when = (iso) => (iso ? new Date(iso).toLocaleString() : "");

function sourceNode(source) {
  if (!source || source === "no source") return h("span", { class: "muted" }, "no source");
  try {
    const url = new URL(source);
    if (url.protocol === "https:" || url.protocol === "http:") {
      return h("a", { href: url.href, target: "_blank", rel: "noopener noreferrer" }, source);
    }
  } catch { /* not a web address: shown as text */ }
  return h("span", {}, source);
}

function outcomesText(o) {
  if (!o || !o.total) return null;
  const parts = [];
  if (o.success) parts.push(o.success + " success");
  if (o.failure) parts.push(o.failure + " failure");
  if (o.mixed) parts.push(o.mixed + " mixed");
  return parts.join(", ") + (o.latest ? " (latest: " + o.latest.result + ")" : "");
}

function card(m) {
  const verified = m.verification === "verified";
  const facts = [
    ["Project", m.project || "default"],
    ["Confidence", m.confidence],
    ["Source", sourceNode(m.source)],
    m.proof && /^https:\/\//.test(m.proof.url) ? ["Proof", h("a", { href: m.proof.url, target: "_blank",
      rel: "noopener noreferrer", class: "proof" }, m.proof.label)] : null,
    ["Saved", m.saved_by + " · " + when(m.saved_at)],
    m.updated_at && m.updated_at > m.saved_at ? ["Updated", (m.updated_by || "") + " · " + when(m.updated_at)] : null,
    m.valid_until ? ["Valid until", when(m.valid_until) + (m.stale ? " (stale)" : "")] : null,
    ["Visibility", m.visibility === "shared" ? "Shared with " + (m.shared_with || []).join(", ") +
      (m.share_expires_at ? " until " + when(m.share_expires_at) : "") : "Private"],
    outcomesText(m.outcomes) ? ["Outcomes", outcomesText(m.outcomes)] : null,
    ["ID", m.memory_id],
  ].filter(Boolean);
  return h("li", { class: "item" },
    h("div", { class: "item-top" },
      h("span", { class: "badge topic" }, m.topic),
      h("span", { class: "badge " + (verified ? "ok" : "bad"), title: m.verification_detail || "" },
        verified ? "✓ Verified" : "✗ NOT verified"),
      m.stale ? h("span", { class: "badge warn", title: "Past its end date" }, "Stale") : null,
      m.word_search_only ? h("span", { class: "badge", title: "Never sent to Gemini; found by word search only" },
        "🔒 Private topic") : null),
    h("p", { class: "note" }, m.note),
    h("p", { class: "reason" }, "Why: " + m.reason),
    h("dl", { class: "facts" }, ...facts.flatMap(([label, value]) => [h("dt", {}, label), h("dd", {}, value)])));
}

async function load() {
  const ticket = ++state.loading;  // (only the latest request is shown)
  $("#list-error").hidden = true;
  try {
    const data = await api("/api/viewer/memories", {
      q: $("#q").value.trim(), project: $("#project").value, topic: $("#topic").value,
      outcome: $("#outcome").value, limit: PAGE, offset: state.offset,
    });
    if (ticket !== state.loading) return;
    const { memories, paging } = data;
    state.total = paging.total;
    $("#list").replaceChildren(...memories.map(card));
    $("#empty").hidden = memories.length > 0;
    $("#count").textContent = memories.length
      ? "Showing " + (paging.offset + 1) + "–" + (paging.offset + memories.length) + " of " + paging.total
      : "";
    $("#prev").disabled = paging.offset === 0;
    $("#next").disabled = !paging.has_more;
  } catch (error) {
    if (error instanceof KeyRefused) { forgetKey(); showKeyView(error.message); return; }
    $("#list-error").textContent = error.message;
    $("#list-error").hidden = false;
  }
}

// ---------- the site's header and footer (as on the website's other pages) ----------

const menuButton = $(".menu-btn");
const menu = $("#site-nav");
function setMenu(open) {
  menuButton.setAttribute("aria-expanded", String(open));
  menu.classList.toggle("open", open);
  menuButton.querySelector(".mlabel").textContent = open ? "Close" : "Menu";
}
const menuIsOpen = () => menuButton.getAttribute("aria-expanded") === "true";
menuButton.addEventListener("click", () => setMenu(!menuIsOpen()));
document.addEventListener("keydown", (e) => {
  if (e.key === "Escape" && menuIsOpen()) { setMenu(false); menuButton.focus(); }
});
document.addEventListener("click", (e) => {
  if (menuIsOpen() && !menuButton.contains(e.target) && (!menu.contains(e.target) || e.target.closest("a"))) setMenu(false);
});
window.addEventListener("resize", () => { if (window.innerWidth > 1230) setMenu(false); });

$("[data-copy]").addEventListener("click", async (e) => {
  const button = e.currentTarget, label = button.querySelector(".ca-copy-label");
  try {
    await navigator.clipboard.writeText(button.dataset.copy);
    label.textContent = "Copied";
    button.classList.add("done");
  } catch { label.textContent = "Press Ctrl+C"; getSelection().selectAllChildren(button.previousElementSibling); }
  setTimeout(() => { label.textContent = "Copy"; button.classList.remove("done"); }, 2000);
});
const year = new Date().getFullYear();
if (year >= 2026) $("[data-year]").textContent = year;

// ---------- start ----------

const remembered = storedKey();
if (remembered) openWithKey(remembered, true);
else showKeyView("");
