import { api, fmt, h, select, table, tag } from "./lib.js";
import { timeChart } from "./charts.js";

const RANGES = [["1h", "1 hour"], ["24h", "24 hours"], ["7d", "7 days"], ["30d", "30 days"]];

export async function overview(ctx) {
  const range = ctx.params.get("range") || "24h";
  const team = ctx.params.get("team") || "";
  const teams = (await api("teams?include_eval=true")).teams;
  const body = h("div", { class: "view" });
  ctx.root.append(
    h("div", { class: "head" }, h("h1", {}, "Overview"), h("p", { class: "sub" }, "Times are in IST")),
    h("div", { class: "row" },
      h("div", { class: "seg", role: "group", "aria-label": "Period" }, RANGES.map(([value, text]) =>
        h("button", { "aria-pressed": String(value === range), onclick: () => ctx.go({ range: value, team }) }, text))),
      select([["", "All teams"], ...teams.map((t) => [t.id, t.name])], team, {
        "aria-label": "Team", onchange: (e) => ctx.go({ range, team: e.target.value }),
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

const tile = (label, value) => h("div", { class: "tile" }, h("span", {}, label), h("b", {}, value));

function draw(data, health) {
  const t = data.totals;
  const chart = (options) => timeChart({ points: data.series, bucketS: data.bucket_s, ...options });
  const blue = "var(--series-1)";
  const topSpend = Math.max(...data.teams.map((x) => x.spend_inr), 0);
  const attempts = new Map(data.providers.map((p) => [p.provider, p]));
  return [
    h("div", { class: "tiles" },
      tile("Spend", fmt.inr(t.spend_inr)),
      tile("Requests", fmt.n(t.requests)),
      tile("Error rate", fmt.pct(t.error_rate)),
      tile("Latency p50", fmt.ms(t.p50_ms)),
      tile("Latency p95", fmt.ms(t.p95_ms)),
      tile("Gateway overhead p95", fmt.ms(t.overhead_p95_ms)),
      tile("Cache hit rate", fmt.pct(t.cache_hit_rate)),
      tile("Saved by cache", fmt.inr(t.saved_inr)),
      tile("Answered by fallback", fmt.n(t.fallbacks))),
    h("div", { class: "two" },
      chart({ title: "Latency of successful requests", format: fmt.ms, series: [
        { name: "p50", color: blue, get: (p) => p.p50_ms },
        { name: "p95", color: "var(--series-2)", get: (p) => p.p95_ms }] }),
      chart({ title: "Spend", kind: "columns", format: fmt.inr, series: [{ name: "spent", color: blue, get: (p) => p.spend_inr }] }),
      chart({ title: "Requests", kind: "columns", format: fmt.n, series: [{ name: "requests", color: blue, get: (p) => p.requests }] }),
      chart({ title: "Error rate", format: fmt.pct, max: 0.04, series: [{ name: "of requests failed", color: blue, get: (p) => p.error_rate }] })),
    h("section", { class: "panel" },
      h("h2", {}, "Spend by team"),
      table([
        ["Team", (r) => h("a", { href: `#/traces?team=${r.team_id}` }, r.team)],
        ["Spend", (r) => h("div", { class: "bar" },
          h("i", { "width%": topSpend ? (100 * r.spend_inr) / topSpend : 0, class: r.spend_inr ? "" : "none" }),
          h("span", { class: "num" }, fmt.inr(r.spend_inr)))],
        ["Requests", (r) => fmt.n(r.requests), "num"],
        ["Tokens", (r) => fmt.n(r.tokens), "num"],
        ["Error rate", (r) => fmt.pct(r.error_rate), "num"],
        ["p50", (r) => fmt.ms(r.p50_ms), "num"],
        ["p95", (r) => fmt.ms(r.p95_ms), "num"],
        ["Cache hits", (r) => fmt.pct(r.cache_hit_rate), "num"],
        ["Blocked", (r) => fmt.n(r.blocked), "num"],
        ["Over limit", (r) => fmt.n(r.rate_limited + r.budget_exceeded), "num"],
      ], data.teams, "No traffic in this period.")),
    h("section", { class: "panel" },
      h("h2", {}, "Providers"),
      h("p", { class: "sub" }, "Failed attempts count every try, including those a fallback then rescued."),
      table([
        ["Provider", (p) => p.name],
        ["Circuit breaker", (p) => h("span", {}, tag(p.breaker.state), p.breaker.state === "open" && ` retry in ${p.breaker.retry_in_s} s`)],
        ["Attempts", (p) => fmt.n(attempts.get(p.name)?.attempts ?? 0), "num"],
        ["Failed attempts", (p) => fmt.n(attempts.get(p.name)?.failed ?? 0), "num"],
        ["Models", (p) => p.models.length ? p.models.map((m) => m.id.slice(p.name.length + 1)).join(", ") : "none found"],
      ], health, "No provider is configured. Set one in the server's environment.")),
    h("section", { class: "panel" },
      h("h2", {}, "Models"),
      table([
        ["Model", (m) => `${m.provider}/${m.model}`],
        ["Requests", (m) => fmt.n(m.requests), "num"],
        ["Tokens", (m) => fmt.n(m.tokens), "num"],
        ["Spend", (m) => fmt.inr(m.spend_inr), "num"],
        ["p50", (m) => fmt.ms(m.p50_ms), "num"],
        ["p95", (m) => fmt.ms(m.p95_ms), "num"],
      ], data.models, "No model has answered in this period.")),
  ];
}
