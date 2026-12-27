import { api, fmt, h, select, table, tag, term } from "./lib.js";
import { TERMS } from "./terms.js";

const STATUSES = ["ok", "error", "blocked", "rate_limited", "budget_exceeded", "cancelled"];
const PAGE = 50;

const columns = [
  ["Time", (t) => h("a", { href: `#/traces/${encodeURIComponent(t.trace_id)}` }, fmt.time(t.ts)), "nowrap", "When the request arrived, in IST. Pick one to see everything about that request."],
  ["Team", (t) => t.team_name ?? "deleted team", null, TERMS.team],
  ["Status", (t) => tag(t.status), null, TERMS.status],
  ["Kind", (t) => t.kind, null, TERMS.kind],
  ["Asked for", (t) => t.requested_model, null, TERMS.askedFor],
  ["Answered by", (t) => t.cache === "hit" ? "cache" : t.provider && h("span", {}, `${t.provider}/${t.model}`, t.fallback && h("div", { class: "role" }, "fallback")), null, TERMS.answeredBy],
  ["Tokens", (t) => fmt.n(t.total_tokens), "num", TERMS.tokens],
  ["Cost", (t) => fmt.inr(t.cost_inr), "num", TERMS.cost],
  ["Latency", (t) => fmt.ms(t.latency_ms), "num", TERMS.latency],
];

export async function traces(ctx) {
  const [team, status, session] = ["team", "status", "session"].map((k) => ctx.params.get(k) || "");
  const { teams } = await api("teams?include_eval=true");
  const go = (change) => ctx.go({ team, status, session, ...change });
  const list = h("section", { class: "panel" });
  const query = new URLSearchParams({ limit: PAGE });
  if (team) query.set("team_id", team);
  if (status) query.set("status", status);
  if (session) query.set("session_id", session);
  const rows = [];
  const more = async () => {
    if (rows.length) query.set("before", rows.at(-1).ts);
    const page = (await api(`traces?${query}`)).traces;
    rows.push(...page);
    list.replaceChildren(table(columns, rows, "No trace matches these filters."));
    if (page.length === PAGE) list.append(h("div", {}, h("button", { onclick: more }, "Show older traces")));
  };
  ctx.root.append(
    h("div", { class: "head" }, h("h1", {}, term("Traces", TERMS.trace)), h("button", { onclick: ctx.reload, "data-tip": "Load the newest requests. A new one shows up a moment after its answer." }, "Refresh")),
    h("div", { class: "row" },
      select([["", "All teams"], ...teams.map((t) => [t.id, t.name])], team, { "aria-label": "Team", "data-tip": "Show the requests of one team only.", onchange: (e) => go({ team: e.target.value }) }),
      select([["", "Any status"], ...STATUSES.map((v) => [v, v.replaceAll("_", " ")])], status, { "aria-label": "Status", "data-tip": "Show only requests that ended this way.", onchange: (e) => go({ status: e.target.value }) }),
      h("input", { placeholder: "Session id", "aria-label": "Session id", "data-tip": TERMS.session, value: session, onchange: (e) => go({ session: e.target.value.trim() }) })),
    list);
  await more();
}

// What each line of a trace means.
const FACTS = {
  Status: TERMS.status,
  Team: TERMS.team,
  Route: TERMS.route,
  "Answered by": TERMS.answeredBy,
  Tokens: TERMS.tokens,
  Cost: TERMS.cost,
  Latency: "How long the caller waited, split into waiting for the model and the gateway's own work.",
  "First token": TERMS.ttft,
  Cache: "hit: answered from the cache. miss: looked up, not found. bypass: this request must not be cached, or asked not to be. off: the team has no cache.",
  Redacted: TERMS.pii,
  "Blocked topic": TERMS.blockedTopics,
  Output: "The answer did not fit the JSON schema that was asked for, so the gateway asked the model once to fix it.",
  Prompt: "The version from the prompt registry that made this request.",
  Session: TERMS.session,
  Experiment: "The shadow run or A/B test this request was part of.",
  Kind: TERMS.kind,
  "Trace id": "This request's own number. The caller gets it in the X-Tomato-Trace-Id header.",
};

export async function traceDetail(ctx, id) {
  // A trace is stored a moment after its answer, so a link opened at once may be early.
  const read = (tries) => api(`traces/${encodeURIComponent(id)}`).catch(async (error) => {
    if (error.status !== 404 || !tries) throw error;
    await new Promise((done) => setTimeout(done, 1000));
    return read(tries - 1);
  });
  const t = await read(3);
  const facts = [
    ["Status", h("span", {}, tag(t.status), ` HTTP ${t.http_status}${t.error_code ? `, ${t.error_code}` : ""}`)],
    ["Team", t.team_name ?? "deleted team"],
    ["Route", `${t.route}${t.policy ? ` (${t.policy})` : ""}, asked for ${t.requested_model}`],
    ["Answered by", t.provider ? `${t.provider}/${t.model}${t.fallback ? ", after a fallback" : ""}` : "no provider"],
    ["Tokens", `${fmt.n(t.prompt_tokens)} in, ${fmt.n(t.completion_tokens)} out${t.usage_estimated ? " (estimated)" : ""}`],
    ["Cost", `${fmt.inr(t.cost_inr)}${t.saved_inr ? `, ${fmt.inr(t.saved_inr)} saved` : ""}`],
    ["Latency", `${fmt.ms(t.latency_ms)}: ${fmt.ms(t.provider_ms)} at the provider, ${fmt.ms(t.overhead_ms)} in the gateway`],
    t.ttft_ms !== null && ["First token", fmt.ms(t.ttft_ms)],
    ["Cache", `${t.cache}${t.cache_similarity ? `, similarity ${t.cache_similarity.toFixed(3)}` : ""}`],
    Object.keys(t.pii).length > 0 && ["Redacted", Object.entries(t.pii).map(([k, v]) => `${v} × ${k}`).join(", ")],
    t.blocked_topic && ["Blocked topic", t.blocked_topic],
    t.schema_repaired && ["Output", "repaired once to match the JSON schema"],
    t.prompt_name && ["Prompt", h("a", { href: `#/prompts/${encodeURIComponent(t.prompt_name)}` }, `${t.prompt_name} v${t.prompt_version}`)],
    t.session_id && ["Session", h("a", { href: `#/traces?session=${encodeURIComponent(t.session_id)}` }, t.session_id)],
    t.tags.experiment && ["Experiment", h("a", { href: `#/experiments/${t.tags.experiment}` }, t.tags.arm ? `${t.tags.arm} arm` : "shadow copy")],
    ["Kind", `${t.kind}${t.stream ? ", streamed" : ""}`],
    ["Trace id", t.trace_id],
  ].filter(Boolean);
  ctx.root.append(
    h("h1", {}, `Trace, ${fmt.time(t.ts)}`),
    h("section", { class: "panel" }, h("dl", {}, facts.map(([k, v]) => [h("dt", {}, term(k, FACTS[k])), h("dd", {}, v)]))),
    h("section", { class: "panel" }, h("h2", {}, term("Provider attempts", TERMS.attempts)), table([
      ["Provider", (a) => a.provider, null, TERMS.provider],
      ["Model", (a) => a.model, null, TERMS.model],
      ["Outcome", (a) => tag(a.outcome), null, "ok: it answered. error or timeout: it failed. rate limited: it asked us to slow down. chaos: failed on purpose by a test. breaker open: skipped."],
      ["HTTP", (a) => a.status, "num", "The status code the provider sent. 200 is success, 429 is too many requests, 5xx is a fault on its side."],
      ["Time", (a) => fmt.ms(a.ms), "num", "How long this try took."],
      ["Error", (a) => a.error, null, "Why this try gave no answer."],
    ], t.attempts, "No provider was called.")),
    h("div", { class: "two" },
      h("section", { class: "panel" }, h("h2", {}, term("Request", "What was asked, with personal data replaced. Only the first 2,000 characters are kept.")), h("pre", {}, t.request_preview || "not recorded")),
      h("section", { class: "panel" }, h("h2", {}, term("Response", "What came back, with personal data replaced. Only the first 2,000 characters are kept.")), h("pre", {}, t.response_preview || "not recorded"))));
}
