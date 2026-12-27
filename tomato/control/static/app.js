import { api, field, guide, h, toast, token, act } from "./lib.js";
import { overview } from "./overview.js";
import { traceDetail, traces } from "./traces.js";
import { teamDetail, teams } from "./teams.js";
import { promptDetail, prompts } from "./prompts.js";
import { evals, runDetail } from "./evals.js";
import { experimentDetail, experiments } from "./experiments.js";

const SECTIONS = {
  overview: { title: "Overview", list: overview, tip: "Spend, speed, errors and provider health at a glance." },
  traces: { title: "Traces", list: traces, detail: traceDetail, tip: "Every request, one by one: who answered, how long it took and what it cost." },
  teams: { title: "Teams", list: teams, detail: teamDetail, tip: "Each product team's API keys, budgets, limits and routing policy." },
  prompts: { title: "Prompts", list: prompts, detail: promptDetail, tip: "The instructions given to models, with versions. Shows which one is live." },
  evals: { title: "Evals", list: evals, detail: runDetail, tip: "Tests that compare prompt versions and models on accuracy, speed and cost." },
  experiments: { title: "Experiments", list: experiments, detail: experimentDetail, tip: "Try another model on real traffic: shadow runs and A/B tests." },
};
// Shown to someone signed in with the read-only reviewer login.
const HINTS = {
  overview: "Latency, errors, cache hits and spend by team. The provider table at the bottom shows each circuit breaker. Teams named eval-… come from the test guide and automated tests.",
  traces: "One row per request. Open one to see every provider attempt, the tokens, the cost in ₹, and the text with personal data already replaced. Run something from the guide, then press Refresh.",
  teams: "Each team has a routing policy, ₹ and token budgets, a rate limit, blocked topics and cache settings. Tick the box to include the test teams.",
  prompts: "Open a prompt to compare versions line by line and see which one is live. Promoting one takes effect without a deploy; the history shows each move.",
  evals: "A run tries prompt versions against models on the same cases. Open one to compare accuracy, latency and cost, then click a case to read the answer.",
  experiments: "A shadow run copies requests to a candidate model without touching users. An A/B test lets it answer a share. Open one for its report.",
};
const bar = document.getElementById("bar");
const nav = document.getElementById("nav");
const main = document.getElementById("main");
let timers = [];

/** Each view fills its own root, so a slow answer for a page already left changes nothing. */
async function show() {
  timers.forEach(clearInterval);
  timers = [];
  document.getElementById("tip").hidden = true;
  document.querySelectorAll("dialog").forEach((d) => d.close());
  if (!token.get()) return signIn();
  const [path, search] = location.hash.replace(/^#\/?/, "").split("?");
  const [name, id] = path.split("/").map(decodeURIComponent);
  const key = SECTIONS[name] ? name : "overview";
  bar.hidden = false;
  document.title = `${SECTIONS[key].title} · Tomato AI Platform`;
  nav.replaceChildren(...Object.entries(SECTIONS).map(([k, v]) =>
    h("a", { href: `#/${k}`, "aria-current": k === key ? "page" : null, "data-tip": v.tip }, v.title)));
  const root = h("div", { class: "view" });
  const facts = await guide();
  const readOnly = token.get() === facts.reviewer_token;
  main.replaceChildren(...(readOnly ? [h("aside", { class: "hint" },
    h("span", {}, h("b", {}, "Read-only login. "), HINTS[key], " Buttons that change things are refused. Hover over, tab to or tap a dotted word to see what it means."),
    h("a", { href: "/guide" }, "Open the guide"))] : []), root);
  const own = timers;
  const ctx = {
    root,
    params: new URLSearchParams(search),
    // Repeats work while this view is open, the tab is visible and no explanation is showing.
    every: (ms, work) => {
      if (own === timers) timers.push(setInterval(() => document.hidden || document.querySelector("[aria-describedby=explain]") || work().catch(() => {}), ms));
    },
    // Changes the filters in the address, so a view can be linked to.
    go: (params) => {
      const kept = Object.entries(params).filter(([, v]) => v);
      location.hash = `#/${path}?${new URLSearchParams(kept)}`;
    },
    reload: show,
  };
  try {
    await (id && SECTIONS[key].detail ? SECTIONS[key].detail(ctx, id) : SECTIONS[key].list(ctx));
  } catch (error) {
    if (error.status !== 401) root.replaceChildren(h("h1", {}, "This page could not load"), h("p", {}, error.message));
  }
}

async function signIn() {
  bar.hidden = true;
  const { reviewer_token: reviewer } = await guide();
  const input = h("input", { type: "password", autocomplete: "current-password", required: true });
  main.replaceChildren(h("form", {
    class: "login panel",
    onsubmit: act(async () => {
      token.set(input.value.trim());
      try {
        await api("teams");
      } catch (error) {
        token.clear();
        throw error.status === 401 ? new Error("That token is not right.") : error;
      }
      document.getElementById("toast").hidden = true;
      show();
    }),
  }, h("div", { class: "head" }, h("h1", {}, "Tomato AI Platform"), h("theme-switch")), field("Admin or reviewer token", input, "The admin token can change everything. The reviewer token can look at everything and change nothing."), h("button", { class: "main" }, "Sign in"),
    reviewer && h("p", { class: "sub" }, "Only looking? No token needed."),
    reviewer && h("button", { type: "button", onclick: () => { token.set(reviewer); show(); } }, "Look around, read only")));
  input.focus();
}

document.getElementById("signout").addEventListener("click", () => { token.clear(); show(); });
addEventListener("signed-out", () => {
  if (!token.get() || bar.hidden) return;
  token.clear();
  toast("The admin token was refused. Sign in again.");
  show();
});
addEventListener("hashchange", show);
show();
