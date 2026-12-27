// Small DOM and formatting helpers. Text always goes in as text nodes, never as HTML.
import { STATES } from "./terms.js";

export function h(tag, props = {}, ...children) {
  const node = document.createElement(tag);
  for (const [key, value] of Object.entries(props)) {
    if (value === undefined || value === null || value === false) continue;
    if (key.startsWith("on")) node.addEventListener(key.slice(2), value);
    else if (key === "width%") node.style.width = `${value}%`;
    else if (key === "color") node.style.background = value;
    else if (key in node) node[key] = value;
    else node.setAttribute(key, value === true ? "" : value);
  }
  node.append(...children.flat(Infinity).filter((c) => c !== null && c !== undefined && c !== false));
  return node;
}

/** A word with an explanation, which tips.js shows on hover, focus or tap. */
export const term = (text, tip) => (tip ? h("span", { class: "term", tabIndex: 0, "data-tip": tip }, text) : text);
// In a label there is no stop of its own for Tab: the explanation shows when its field gets the focus.
const labelText = (text, tip) => (tip ? h("span", { class: "term", "data-tip": tip }, text) : text);

const TOKEN = "tomato-admin-token";
export const token = {
  get: () => sessionStorage.getItem(TOKEN),
  set: (value) => sessionStorage.setItem(TOKEN, value),
  clear: () => sessionStorage.removeItem(TOKEN),
};

let facts;
/** What the server tells every visitor: the read-only login, if it is public, and the providers. */
export const guide = () => (facts ??= fetch("/api/guide").then((r) => r.json()).catch(() => ({})));

export class ApiError extends Error {
  constructor(status, message) {
    super(message);
    this.status = status;
  }
}

export async function api(path, { method = "GET", body } = {}) {
  const reply = await fetch(`/api/admin/${path}`, {
    method,
    headers: { Authorization: `Bearer ${token.get()}`, ...(body && { "Content-Type": "application/json" }) },
    body: body && JSON.stringify(body),
  });
  if (reply.status === 401) window.dispatchEvent(new Event("signed-out"));
  if (reply.status === 204) return null;
  const data = await reply.json().catch(() => ({}));
  if (!reply.ok) {
    const detail = Array.isArray(data.detail)
      ? data.detail.map((d) => `${d.loc.slice(1).join(".")}: ${d.msg}`).join("; ")
      : data.detail;
    throw new ApiError(reply.status, detail || `The server answered ${reply.status}`);
  }
  return data;
}

let toastTimer;
export function toast(message) {
  const box = document.getElementById("toast");
  box.textContent = message;
  box.hidden = false;
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => (box.hidden = true), 5000);
}

// Runs a button's work once at a time and shows a failure instead of losing it.
export const act = (work) => async (event) => {
  event.preventDefault();
  const button = event.submitter ?? (event.currentTarget instanceof HTMLButtonElement ? event.currentTarget : null);
  if (button) button.disabled = true;
  try {
    await work(event);
  } catch (error) {
    toast(error.message);
  } finally {
    if (button) button.disabled = false;
  }
};

export function dialog(title, ...content) {
  const box = h("dialog", { "aria-label": title }, h("div", { class: "view" }, h("h2", {}, title), ...content));
  box.addEventListener("close", () => box.remove());
  document.body.append(box);
  box.showModal();
  // Not an explained word, which would otherwise come first.
  box.querySelector("input, select, textarea, button")?.focus();
  return box;
}

export function confirmDelete(what, consequence, work) {
  const box = dialog(
    `Delete ${what}?`,
    h("p", {}, consequence),
    h("div", { class: "row" },
      h("button", { class: "danger", onclick: act(async () => { await work(); box.close(); }) }, "Delete"),
      h("button", { onclick: () => box.close() }, "Keep it")),
  );
}

export const field = (label, input, tip) => h("label", {}, labelText(label, tip), input);
export const check = (label, props, tip) => h("label", { class: "check" }, h("input", { type: "checkbox", ...props }), labelText(label, tip));
export function select(options, value, props = {}) {
  const node = h("select", props, options.map(([v, text]) => h("option", { value: v }, text ?? v)));
  node.value = value ?? options[0]?.[0] ?? "";
  return node;
}

// columns: [heading, cell(row), class, explanation]
export function table(columns, rows, empty = "Nothing here yet.") {
  if (!rows.length) return h("p", { class: "empty" }, empty);
  return h("div", { class: "scroll" }, h("table", {},
    h("thead", {}, h("tr", {}, columns.map(([name, , cls, tip]) => h("th", { class: cls, scope: "col" }, term(name, tip))))),
    h("tbody", {}, rows.map((row) => h("tr", {}, columns.map(([, cell, cls]) => {
      const content = cell(row);
      return content instanceof HTMLTableCellElement ? content : h("td", { class: cls }, content ?? "–");
    }))))));
}

const number = new Intl.NumberFormat("en-IN");
const compact = new Intl.NumberFormat("en", { notation: "compact", maximumFractionDigits: 1 });
// Budgets reset and charts split days at midnight in India, so every time is shown in that zone.
const DATE = { day: "numeric", month: "short" };
const CLOCK = { hour: "numeric", minute: "2-digit" };
const when = (v, parts) => new Date(v).toLocaleString("en-IN", { timeZone: "Asia/Kolkata", ...parts });
export const fmt = {
  n: (v) => (v === null || v === undefined ? "–" : v < 100000 ? number.format(v) : compact.format(v)),
  ms: (v) => (v === null || v === undefined ? "–" : v >= 10000 ? `${(v / 1000).toFixed(1)} s` : v >= 100 ? `${number.format(Math.round(v))} ms` : `${Number(v.toPrecision(2))} ms`),
  pct: (v) => (v === null || v === undefined ? "–" : `${Number((v * 100).toFixed(1))}%`),
  inr: (v) => {
    if (v === null || v === undefined) return "–";
    if (v === 0) return "₹0";
    if (v >= 1000) return `₹${number.format(Math.round(v))}`;
    if (v >= 1) return `₹${v.toFixed(Number.isInteger(v) ? 0 : 2)}`;
    return `₹${Number(v.toPrecision(2)).toFixed(6).replace(/0+$/, "")}`;
  },
  time: (v) => when(v, { ...DATE, ...CLOCK, second: "2-digit" }),
  day: (v) => when(v, { ...DATE, ...CLOCK }),
  date: (v) => when(v, DATE),
  clock: (v) => when(v, CLOCK),
};

const LEVEL = { ok: "good", done: "good", closed: "good", running: "good", error: "critical", failed: "critical", open: "critical", blocked: "warning", rate_limited: "warning", budget_exceeded: "warning", half_open: "warning", cancelled: "" };
const plain = (state) => state.replaceAll("_", " ");
export const tag = (state, text = plain(state)) => h("span", { class: `tag ${LEVEL[state] ?? ""}`, "data-tip": text === plain(state) ? STATES[state] : null }, text);
