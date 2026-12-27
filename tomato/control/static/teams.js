import { act, api, check, confirmDelete, dialog, field, fmt, h, select, table, term, toast } from "./lib.js";
import { TERMS } from "./terms.js";

const POLICIES = [["cheapest", "Cheapest"], ["fastest", "Fastest"], ["best", "Best quality"]];
const optional = (text) => (text.trim() === "" ? null : Number(text));

function teamForm(team, submit, label) {
  const f = {
    name: h("input", { required: true, maxLength: 100, value: team.name ?? "" }),
    policy: select(POLICIES, team.policy),
    budget_period: select([["month", "Each month"], ["day", "Each day"]], team.budget_period),
    budget_inr: h("input", { type: "number", min: 0, step: "any", placeholder: "No limit", value: team.budget_inr ?? "" }),
    budget_tokens: h("input", { type: "number", min: 0, step: 1, placeholder: "No limit", value: team.budget_tokens ?? "" }),
    default_rpm: h("input", { type: "number", min: 0, step: 1, required: true, value: team.default_rpm ?? 600 }),
    blocked_topics: h("textarea", { placeholder: "One topic per line", value: (team.blocked_topics ?? []).join("\n") }),
    cache_threshold: h("input", { type: "number", min: 0, max: 1, step: 0.01, required: true, value: team.cache_threshold ?? 0.9 }),
    cache_ttl_s: h("input", { type: "number", min: 1, max: 2592000, step: 1, required: true, value: team.cache_ttl_s ?? 3600 }),
  };
  const pii = check("Redact personal data", { checked: team.pii_redaction ?? true }, TERMS.pii);
  const cache = check("Use the semantic cache", { checked: team.cache_enabled ?? true }, TERMS.cache);
  return h("form", {
    onsubmit: act(() => submit({
      name: f.name.value,
      policy: f.policy.value,
      budget_period: f.budget_period.value,
      budget_inr: optional(f.budget_inr.value),
      budget_tokens: optional(f.budget_tokens.value),
      default_rpm: Number(f.default_rpm.value),
      blocked_topics: f.blocked_topics.value.split("\n").map((x) => x.trim()).filter(Boolean),
      pii_redaction: pii.firstChild.checked,
      cache_enabled: cache.firstChild.checked,
      cache_threshold: Number(f.cache_threshold.value),
      cache_ttl_s: Number(f.cache_ttl_s.value),
    })),
  },
  h("div", { class: "fields" },
    field("Name", f.name), field("Routing policy", f.policy, TERMS.policy),
    field("Budget (₹)", f.budget_inr, TERMS.budget), field("Budget (tokens)", f.budget_tokens, "The most tokens the team can use before requests are refused. It works beside the ₹ budget."), field("Budget resets", f.budget_period, "When the count goes back to zero, at midnight in India."),
    field("Requests per minute, per key", f.default_rpm, TERMS.rpm),
    field("Cache similarity threshold", f.cache_threshold, TERMS.threshold), field("Cache lifetime (seconds)", f.cache_ttl_s, "How long a stored answer may be reused. 3600 is one hour.")),
  field("Blocked topics", f.blocked_topics, TERMS.blockedTopics),
  h("div", { class: "row" }, pii, cache),
  h("div", {}, h("button", { class: "main" }, label)));
}

export async function teams(ctx) {
  const all = ctx.params.get("test") === "1";
  const list = (await api(`teams?include_eval=${all}`)).teams;
  ctx.root.append(
    h("div", { class: "head" }, h("h1", {}, term("Teams", TERMS.team)), h("button", {
      class: "main",
      "data-tip": "Add a product team, with its own budget, limits and rules.",
      onclick: () => {
        const box = dialog("New team", teamForm({}, async (values) => {
          const made = await api("teams", { method: "POST", body: values });
          box.close();
          location.hash = `#/teams/${made.id}`;
        }, "Create team"));
      },
    }, "New team")),
    h("section", { class: "panel" },
      table([
        ["Team", (t) => h("a", { href: `#/teams/${t.id}` }, t.name), null, "Pick a team to see its budget, keys, cache and routes."],
        ["Policy", (t) => t.policy, null, TERMS.policy],
        ["Budget", (t) => t.budget_inr === null ? "no limit" : `${fmt.inr(t.budget_inr)} a ${t.budget_period}`, "num", TERMS.budget],
        ["Requests per minute", (t) => fmt.n(t.default_rpm), "num", TERMS.rpm],
        ["Blocked topics", (t) => t.blocked_topics.join(", ") || "none", null, TERMS.blockedTopics],
        ["Cache", (t) => t.cache_enabled ? "on" : "off", null, TERMS.cache],
      ], list, "No teams yet. Create one to get an API key."),
      check("Show teams made by the automated test hook", { checked: all, onchange: (e) => ctx.go({ test: e.target.checked ? "1" : "" }) }, "The guide and the automated tests make a new team, named eval-…, each time. They are hidden to keep this list short.")));
}

const meter = (used, limit) => h("div", { class: "meter" }, h("i", { "width%": limit ? Math.min(100, (100 * used) / limit) : 100 }));

export async function teamDetail(ctx, id) {
  const base = `teams/${id}`;
  const [team, usage, cache, { keys }, { routes }, { providers }] = await Promise.all(
    [base, `${base}/usage`, `${base}/cache`, `${base}/keys`, `${base}/routes`, "providers"].map((p) => api(p)));
  const models = providers.flatMap((p) => p.models.map((m) => m.id));
  const save = (path, options, message) => async () => {
    await api(path, options);
    if (message) toast(message);
    ctx.reload();
  };

  const keyName = h("input", { required: true, maxLength: 100, placeholder: "Key name", "aria-label": "Key name" });
  const keyRpm = h("input", { type: "number", min: 0, step: 1, placeholder: `Requests per minute (${team.default_rpm})`, "aria-label": "Requests per minute" });
  const newKey = h("form", { class: "row", onsubmit: act(async () => {
    const made = await api(`${base}/keys`, { method: "POST", body: { name: keyName.value, rpm: optional(keyRpm.value) } });
    const box = dialog("Copy this key now",
      h("p", {}, "It is shown once. Only a hash of it is stored."),
      h("pre", {}, made.api_key),
      h("div", { class: "row" },
        h("button", { class: "main", onclick: act(async () => { await navigator.clipboard.writeText(made.api_key); toast("Copied"); }) }, "Copy"),
        h("button", { onclick: () => box.close() }, "Done")));
    box.addEventListener("close", ctx.reload);
  }) }, keyName, keyRpm, h("button", { "data-tip": "Make another key for this team. It is shown once." }, "Create key"));

  const routeName = h("input", { required: true, maxLength: 100, pattern: "[^\\/?#]+", placeholder: "Route name", "aria-label": "Route name" });
  const routePolicy = select(POLICIES, "cheapest", { "aria-label": "Policy" });
  const routeModels = models.map((m) => check(m, { value: m }));
  const newRoute = h("form", { onsubmit: act(async () => {
    const chosen = routeModels.map((c) => c.firstChild).filter((c) => c.checked).map((c) => c.value);
    await save(`${base}/routes/${encodeURIComponent(routeName.value.trim())}`, { method: "PUT", body: { policy: routePolicy.value, models: chosen } })();
  }) },
    h("div", { class: "row" }, routeName, routePolicy, h("button", { "data-tip": "Add this route, or change the one with the same name." }, "Save route")),
    h("fieldset", {}, h("legend", {}, "Models it may use. None ticked means all."), routeModels));

  ctx.root.append(
    h("div", { class: "head" }, h("h1", {}, team.name), h("div", { class: "row" },
      h("a", { href: `#/traces?team=${id}` }, "See its traces"),
      h("button", { class: "danger", onclick: () => confirmDelete(team.name, "Its keys stop working at once. Its traces stay.", async () => {
        await api(base, { method: "DELETE" });
        location.hash = "#/teams";
      }) }, "Delete team"))),
    h("div", { class: "two" },
      h("section", { class: "panel" },
        h("h2", {}, term(`Used this ${usage.period}`, "What the team has spent of its budget. At the limit, its requests are refused until the budget resets.")),
        h("p", {}, `${fmt.inr(usage.spend_inr)} ${usage.budget_inr === null ? "with no limit" : `of ${fmt.inr(usage.budget_inr)}`}`), usage.budget_inr !== null && meter(usage.spend_inr, usage.budget_inr),
        h("p", {}, `${fmt.n(usage.tokens)} tokens ${usage.budget_tokens === null ? "with no limit" : `of ${fmt.n(usage.budget_tokens)}`}`), usage.budget_tokens !== null && meter(usage.tokens, usage.budget_tokens),
        h("p", { class: "sub" }, `${fmt.n(usage.requests)} requests since ${fmt.day(usage.period_start)}`)),
      h("section", { class: "panel" },
        h("h2", {}, term("Semantic cache", TERMS.cache)),
        h("dl", {},
          h("dt", {}, term("Hit rate", TERMS.hitRate)), h("dd", {}, `${fmt.pct(cache.hit_rate)} (${fmt.n(cache.hits)} hits, ${fmt.n(cache.misses)} misses)`),
          h("dt", {}, term("Stored answers", "Answers that can be reused now. Only this team can get them.")), h("dd", {}, fmt.n(cache.entries))),
        h("div", {}, h("button", { onclick: act(save(`${base}/cache/flush`, { method: "POST" }, "Cache emptied")), "data-tip": "Throw away this team's stored answers, so every question goes to a model again." }, "Empty the cache")))),
    h("section", { class: "panel" }, h("h2", {}, term("Settings", "The team's rules. A change works at once, without a restart.")),
      teamForm(team, (values) => save(base, { method: "PATCH", body: values }, "Saved. Gateways use it at once.")(), "Save settings")),
    h("section", { class: "panel" }, h("h2", {}, term("API keys", TERMS.apiKey)),
      table([
        ["Name", (k) => k.name],
        ["Key", (k) => `${k.prefix}…`, null, "Only the start is shown. The full key was shown once, and only a hash of it is stored."],
        ["Requests per minute", (k) => k.rpm === null ? `${team.default_rpm} (team)` : fmt.n(k.rpm), "num", TERMS.rpm],
        ["Created", (k) => fmt.day(k.created_at), "nowrap"],
        ["", (k) => k.revoked_at ? `revoked ${fmt.day(k.revoked_at)}` : h("button", { class: "quiet danger", "data-tip": "Turn this key off for good. Apps that use it are refused at once.", onclick: () =>
          confirmDelete(`key ${k.name}`, "Apps that use it get 401 at once. This cannot be undone.", save(`keys/${k.id}`, { method: "DELETE" })) }, "Revoke")],
      ], keys, "No keys yet."), newKey),
    h("section", { class: "panel" }, h("h2", {}, term("Routes", TERMS.route)),
      h("p", { class: "sub" }, "A route is a model name this team can send, with its own policy and models."),
      table([
        ["Name", (r) => r.name],
        ["Policy", (r) => r.policy, null, TERMS.policy],
        ["Models", (r) => r.models.join(", ") || "all", null, "The only models this route may use."],
        ["", (r) => h("button", { class: "quiet danger", onclick: () =>
          confirmDelete(`route ${r.name}`, "Requests that name it then follow the team's policy.", save(`${base}/routes/${encodeURIComponent(r.name)}`, { method: "DELETE" })) }, "Delete")],
      ], routes, "No routes. Every request follows the team's policy."), newRoute));
}
