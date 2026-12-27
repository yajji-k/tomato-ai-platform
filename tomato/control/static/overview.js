import { api, fmt, h, select, table, tag, term } from "./lib.js";
import { TERMS } from "./terms.js";
import { timeChart } from "./charts.js";

const RANGES = [["1h", "1 hour"], ["24h", "24 hours"], ["7d", "7 days"], ["30d", "30 days"]];

export async function overview(ctx) {
  const range = ctx.params.get("range") || "24h";
  const team = ctx.params.get("team") || "";
  const teams = (await api("teams?include_eval=true")).teams;
  const body = h("div", { class: "view" });
  ctx.root.append(
    h("div", { class: "head" }, h("h1", {}, "Overview"), h("p", { class: "sub" }, term("Times are in IST", "India Standard Time. Days in the charts, and budgets, start at midnight in India."))),
    h("div", { class: "row" },
      h("div", { class: "seg", role: "group", "aria-label": "Period" }, RANGES.map(([value, text]) =>
        h("button", { "aria-pressed": String(value === range), "data-tip": `Show only the last ${text.replace(/^1 /, "")}.`, onclick: () => ctx.go({ range: value, team }) }, text))),
      select([["", "All teams"], ...teams.map((t) => [t.id, t.name])], team, {
        "aria-label": "Team", "data-tip": "Show the numbers of one team only.", onchange: (e) => ctx.go({ range, team: e.target.value }),
      })),
    body);
  const load = async () => {
    // Leave the charts alone while someone reads a value or a table.
    if (body.matches(":focus-within") || body.querySelector("details[open]")) return;
    const [data, health] = await Promise.all([
      api(`metrics?range=${range}${team ? `&team_id=${team}` : ""}`),
      api("providers"),
    ]);
    body.replaceChildren(...draw(data, health.providers));
  };
  await load();
  ctx.every(10000, load);
}

const tile = (label, value, tip) => h("div", { class: "tile" }, h("span", {}, term(label, tip)), h("b", {}, value));

function draw(data, health) {
  const t = data.totals;
  const chart = (options) => timeChart({ points: data.series, bucketS: data.bucket_s, ...options });
  const blue = "var(--series-1)";
  const topSpend = Math.max(...data.teams.map((x) => x.spend_inr), 0);
  const attempts = new Map(data.providers.map((p) => [p.provider, p]));
  return [
    h("div", { class: "tiles" },
      tile("Spend", fmt.inr(t.spend_inr), TERMS.spend),
      tile("Requests", fmt.n(t.requests), TERMS.requests),
      tile("Error rate", fmt.pct(t.error_rate), TERMS.errorRate),
      tile("Latency p50", fmt.ms(t.p50_ms), TERMS.p50),
      tile("Latency p95", fmt.ms(t.p95_ms), TERMS.p95),
      tile("Gateway overhead p95", fmt.ms(t.overhead_p95_ms), TERMS.overhead),
      tile("Cache hit rate", fmt.pct(t.cache_hit_rate), TERMS.hitRate),
      tile("Saved by cache", fmt.inr(t.saved_inr), TERMS.saved),
      tile("Answered by fallback", fmt.n(t.fallbacks), TERMS.fallback)),
    h("div", { class: "two" },
      chart({ title: "Latency of successful requests", tip: TERMS.latency, format: fmt.ms, series: [
        { name: "p50", tip: TERMS.p50, color: blue, get: (p) => p.p50_ms },
        { name: "p95", tip: TERMS.p95, color: "var(--series-2)", get: (p) => p.p95_ms }] }),
      chart({ title: "Spend", tip: TERMS.spend, kind: "columns", format: fmt.inr, series: [{ name: "spent", color: blue, get: (p) => p.spend_inr }] }),
      chart({ title: "Requests", tip: TERMS.requests, kind: "columns", format: fmt.n, series: [{ name: "requests", color: blue, get: (p) => p.requests }] }),
      chart({ title: "Error rate", tip: TERMS.errorRate, format: fmt.pct, max: 0.04, series: [{ name: "of requests failed", color: blue, get: (p) => p.error_rate }] })),
    h("section", { class: "panel" },
      h("h2", {}, term("Spend by team", "Which team the money went to, highest first. Pick a team to see its requests.")),
      table([
        ["Team", (r) => h("a", { href: `#/traces?team=${r.team_id}` }, r.team), null, TERMS.team],
        ["Spend", (r) => h("div", { class: "bar" },
          h("i", { "width%": topSpend ? (100 * r.spend_inr) / topSpend : 0, class: r.spend_inr ? "" : "none" }),
          h("span", { class: "num" }, fmt.inr(r.spend_inr))), null, TERMS.spend],
        ["Requests", (r) => fmt.n(r.requests), "num", TERMS.requests],
        ["Tokens", (r) => fmt.n(r.tokens), "num", TERMS.tokens],
        ["Error rate", (r) => fmt.pct(r.error_rate), "num", TERMS.errorRate],
        ["p50", (r) => fmt.ms(r.p50_ms), "num", TERMS.p50],
        ["p95", (r) => fmt.ms(r.p95_ms), "num", TERMS.p95],
        ["Cache hits", (r) => fmt.pct(r.cache_hit_rate), "num", TERMS.hitRate],
        ["Blocked", (r) => fmt.n(r.blocked), "num", "Requests refused because they were about a topic the team has blocked."],
        ["Over limit", (r) => fmt.n(r.rate_limited + r.budget_exceeded), "num", "Requests refused with HTTP 429, because the key sent too many in a minute or the team used up its budget."],
      ], data.teams, "No traffic in this period.")),
    h("section", { class: "panel" },
      h("h2", {}, term("Providers", TERMS.provider)),
      h("p", { class: "sub" }, "Failed attempts count every try, including those a fallback then rescued."),
      table([
        ["Provider", (p) => p.name, null, TERMS.provider],
        ["Circuit breaker", (p) => h("span", {}, tag(p.breaker.state), p.breaker.state === "open" && ` retry in ${p.breaker.retry_in_s} s`), null, TERMS.breaker],
        ["Attempts", (p) => fmt.n(attempts.get(p.name)?.attempts ?? 0), "num", TERMS.attempts],
        ["Failed attempts", (p) => fmt.n(attempts.get(p.name)?.failed ?? 0), "num", "Tries that got no answer, or were skipped because the circuit breaker was open. The request itself often still succeeded, from another provider."],
        ["Models", (p) => p.models.length ? p.models.map((m) => m.id.slice(p.name.length + 1)).join(", ") : "none found", null, "The models the gateway can use from this provider."],
      ], health, "No provider is configured. Set one in the server's environment.")),
    h("section", { class: "panel" },
      h("h2", {}, term("Models", "How each model did in this period. The gateway picks among them by the team's policy.")),
      table([
        ["Model", (m) => `${m.provider}/${m.model}`, null, TERMS.model],
        ["Requests", (m) => fmt.n(m.requests), "num", "Calls this model answered. Eval runs, shadow copies and topic checks have a cost too, but are not counted here."],
        ["Tokens", (m) => fmt.n(m.tokens), "num", TERMS.tokens],
        ["Spend", (m) => fmt.inr(m.spend_inr), "num", TERMS.spend],
        ["p50", (m) => fmt.ms(m.p50_ms), "num", TERMS.p50],
        ["p95", (m) => fmt.ms(m.p95_ms), "num", TERMS.p95],
      ], data.models, "No model has answered in this period.")),
  ];
}
