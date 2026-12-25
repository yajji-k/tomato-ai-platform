import { act, api, confirmDelete, dialog, field, fmt, h, select, table, tag, toast } from "./lib.js";

const KINDS = { shadow: "Shadow", ab: "A/B" };
const where = (e) => (e.route === null ? "all traffic" : e.route === "default" ? "auto (team policy)" : e.route);

async function newForm(done) {
  const [{ teams }, { providers }] = await Promise.all([api("teams"), api("providers")]);
  const models = providers.flatMap((p) => p.models.map((m) => [m.id]));
  if (!teams.length || !models.length) return h("p", {}, "An experiment needs a team and a model. Set those up first.");
  const f = {
    name: h("input", { required: true, maxLength: 100 }),
    kind: select([["shadow", "Shadow: users keep the usual answer"], ["ab", "A/B: users get the candidate's answer"]], "shadow"),
    team: select(teams.map((t) => [t.id, t.name])),
    route: h("select"),
    candidate: select(models),
    percent: h("input", { type: "number", min: 0.1, max: 100, step: "any", required: true, value: 10 }),
    judge: select([["", "No judge"], ...models]),
    budget: h("input", { type: "number", min: 0, step: "any", required: true, value: 100 }),
  };
  const shadowOnly = h("div", { class: "fields" },
    field("Judge that compares the answers", f.judge), field("Budget (₹), paid by the platform", f.budget));
  const kindChanged = () => { shadowOnly.hidden = f.kind.value !== "shadow"; };
  const teamChanged = async () => {
    const { routes } = await api(`teams/${f.team.value}/routes`);
    f.route.replaceChildren(...[["", "All traffic"], ["default", "auto (team policy)"], ["cheapest"], ["fastest"], ["best"], ...routes.map((r) => [r.name])]
      .map(([v, text]) => h("option", { value: v }, text ?? v)));
  };
  f.kind.onchange = kindChanged;
  f.team.onchange = () => teamChanged().catch((e) => toast(e.message));
  await teamChanged();
  return h("form", { onsubmit: act(async () => {
    const shadow = f.kind.value === "shadow";
    done(await api("experiments", { method: "POST", body: {
      name: f.name.value,
      kind: f.kind.value,
      team_id: f.team.value,
      route: f.route.value || null,
      candidate: f.candidate.value,
      percent: Number(f.percent.value),
      ...(shadow && { judge_model: f.judge.value || null, budget_inr: Number(f.budget.value) }),
    } }));
  }) },
  field("Name", f.name), field("Kind", f.kind),
  h("div", { class: "fields" }, field("Team", f.team), field("Traffic", f.route), field("Candidate model", f.candidate), field("Share of requests (%)", f.percent)),
  shadowOnly,
  h("div", {}, h("button", { class: "main" }, "Start experiment")));
}

export async function experiments(ctx) {
  const list = (await api("experiments")).experiments;
  ctx.root.append(
    h("div", { class: "head" }, h("h1", {}, "Experiments"), h("button", { class: "main", onclick: act(async () => {
      const box = dialog("New experiment", await newForm((made) => { box.close(); location.hash = `#/experiments/${made.id}`; }));
    }) }, "New experiment")),
    h("section", { class: "panel" },
      h("p", { class: "sub" }, "Try a candidate model on part of a team's traffic. A shadow run copies requests to it in the background. An A/B test lets it answer them."),
      table([
        ["Name", (e) => h("a", { href: `#/experiments/${e.id}` }, e.name)],
        ["Kind", (e) => KINDS[e.kind]],
        ["Team", (e) => e.team],
        ["Traffic", (e) => `${fmt.n(e.percent)}% of ${where(e)}`],
        ["Candidate", (e) => e.candidate],
        ["Status", (e) => tag(e.status)],
        ["Started", (e) => fmt.day(e.created_at), "nowrap"],
      ], list, "No experiments yet.")));
}

export async function experimentDetail(ctx, id) {
  let last;
  const load = async () => {
    // Leave the page alone while someone is typing in it or reading a pair.
    if (last && (ctx.root.matches(":focus-within") || document.querySelector("dialog"))) return;
    const e = await api(`experiments/${id}`);
    const shown = JSON.stringify(e);
    if (shown !== last) ctx.root.replaceChildren(...draw(e, ctx));
    last = shown;
  };
  await load();
  ctx.every(5000, load);
}

function draw(e, ctx) {
  const path = `experiments/${e.id}`;
  const percent = h("input", { type: "number", min: 0.1, max: 100, step: "any", required: true, value: e.percent, "aria-label": "Share of requests, percent" });
  const running = e.status === "running";
  const r = e.report;
  return [
    h("div", { class: "head" },
      h("div", {}, h("h1", {}, e.name), h("p", { class: "sub" },
        `${KINDS[e.kind]} on ${fmt.n(e.percent)}% of ${where(e)}, team ${e.team}. Candidate: ${e.candidate}. Started ${fmt.day(e.created_at)}${e.stopped_at ? `, stopped ${fmt.day(e.stopped_at)}` : ""}.`)),
      h("div", { class: "row" }, tag(e.status),
        running && h("form", { class: "row", onsubmit: act(async () => {
          await api(path, { method: "PATCH", body: { percent: Number(percent.value) } });
          toast("Saved. Gateways use it at once.");
          ctx.reload();
        }) }, percent, h("button", {}, "Set %")),
        running && h("button", { onclick: act(async () => { await api(`${path}/stop`, { method: "POST" }); ctx.reload(); }) }, "Stop"),
        h("button", { class: "danger", onclick: () => confirmDelete(e.name, "Its report goes too. The traces stay.", async () => {
          await api(path, { method: "DELETE" });
          location.hash = "#/experiments";
        }) }, "Delete"))),
    ...(e.kind === "shadow" ? drawShadow(e, r) : drawAb(e, r)),
  ];
}

const signed = (format) => (v) => (v === null ? "–" : `${v > 0 ? "+" : v < 0 ? "−" : ""}${format(Math.abs(v))}`);
const points = (v) => `${Number((v * 100).toFixed(1))} pts`;

/** rows: [label, control, candidate, difference, format of the difference, which sign is good] */
function comparison(names, rows, minimum) {
  return table([
    ["", (x) => x[0]],
    [names[0], (x) => x[1], "num"],
    [names[1], (x) => x[2], "num"],
    ["Difference", (x) => x[3] && signed(x[4])(x[3].diff), "num"],
    ["95% interval", (x) => x[3] && x[3].low !== null ? `${signed(x[4])(x[3].low)} to ${signed(x[4])(x[3].high)}` : null, "num"],
    ["Verdict", (x) => {
      if (!x[3]) return null;
      if (x[3].low === null) return h("span", { class: "tag" }, `needs ${minimum} samples`);
      if (!x[3].clear) return h("span", { class: "tag" }, "no clear difference");
      return h("span", { class: `tag ${x[3].diff * x[5] > 0 ? "good" : "critical"}` }, x[3].diff * x[5] > 0 ? "candidate better" : "candidate worse");
    }],
  ], rows);
}

const modelList = (models) => models.map((m) => `${m.model} (${fmt.n(m.requests)})`).join(", ") || "none yet";

function drawAb(e, r) {
  const [a, b] = r.arms;
  const d = r.differences;
  const row = (label, format, key, diff, diffFormat, good) => [label, format(a[key]), format(b[key]), diff, diffFormat ?? format, good];
  return [
    h("section", { class: "panel" }, h("h2", {}, "Online metrics"),
      h("p", { class: "sub" }, "Latency and cost leave out answers from the cache. Feedback is what apps send to /api/feedback, from 0 to 1."),
      comparison(["Control", "Candidate"], [
        row("Requests", fmt.n, "requests"),
        row("Error rate", fmt.pct, "error_rate", d.error_rate, points, -1),
        row("Average latency", fmt.ms, "avg_latency_ms", d.avg_latency_ms, fmt.ms, -1),
        row("Latency p50", fmt.ms, "p50_ms"),
        row("Latency p95", fmt.ms, "p95_ms"),
        row("First token p50 (streams)", fmt.ms, "ttft_p50_ms"),
        row("Cost per answer", fmt.inr, "avg_cost_inr", d.avg_cost_inr, fmt.inr, -1),
        row("Total spend", fmt.inr, "spend_inr"),
        row("Feedback score", (v) => (v === null ? "–" : v.toFixed(2)), "feedback_score", d.feedback_score, (v) => v.toFixed(2), 1),
        row("Feedback received", fmt.n, "feedback_count"),
        row("Fell back to another model", fmt.pct, "fallback_rate"),
        row("Cache hits", fmt.n, "cache_hits"),
        row("Schema repairs", fmt.n, "schema_repairs"),
      ], r.min_samples)),
    h("section", { class: "panel" }, h("h2", {}, "Who answered"),
      h("dl", {}, r.arms.map((x) => [h("dt", {}, x.arm === "control" ? "Control" : "Candidate"), h("dd", {}, modelList(x.models))])),
      h("p", { class: "sub" }, "Control follows the team's usual routing. A session stays in one arm.")),
  ];
}

function drawShadow(e, r) {
  const d = r.differences;
  const { wins, losses, ties } = r.judge;
  const judged = wins + losses + ties;
  const [p, c] = [r.primary, r.candidate];
  const row = (label, format, key, diff, good) => [label, format(p[key]), format(c[key]), diff, format, good];
  const spentUp = r.spend_inr >= e.budget_inr;
  return [
    h("div", { class: "tiles" },
      ...[["Requests copied", fmt.n(r.copies)], ["Candidate errors", fmt.pct(r.error_rate)], ["Same answer", fmt.pct(r.same_answer_rate)],
        ["Valid against schema", fmt.pct(r.schema_ok_rate)], ["Spent", `${fmt.inr(r.spend_inr)} of ${fmt.inr(e.budget_inr)}`], ["Skipped", fmt.n(r.skipped)]]
        .map(([label, value]) => h("div", { class: "tile" }, h("span", {}, label), h("b", {}, value)))),
    spentUp && e.status === "running" && h("p", {}, "The budget is used up, so no more requests are copied. Real traffic is not affected."),
    h("section", { class: "panel" }, h("h2", {}, "Live model against candidate"),
      h("p", { class: "sub" }, "Only pairs where both models answered. Time is at the provider, for the whole answer."),
      comparison(["Live", "Candidate"], [
        row("Average time", fmt.ms, "avg_latency_ms", d.avg_latency_ms, -1),
        row("Time p50", fmt.ms, "p50_ms"),
        row("Time p95", fmt.ms, "p95_ms"),
        row("Cost per answer", fmt.inr, "avg_cost_inr", d.avg_cost_inr, -1),
        row("Output tokens", (v) => (v === null ? "–" : fmt.n(Math.round(v))), "avg_output_tokens"),
        ["Judged better", judged ? `${fmt.n(losses)} of ${fmt.n(judged)}` : "–", judged ? `${fmt.n(wins)} of ${fmt.n(judged)}` : "–", d.judge_lead, points, 1],
      ], r.min_samples),
      h("p", { class: "sub" }, `${e.judge_model ? `Judge: ${e.judge_model}. ${fmt.n(ties)} ties, which include equal answers.` : "No judge was set, so only equal answers are counted, as ties."} Live models: ${modelList(r.primary_models)}.`)),
    h("section", { class: "panel" }, h("h2", {}, "Latest pairs"),
      table([
        ["Time", (x) => h("button", { class: "quiet", onclick: () => pair(x, e) }, fmt.time(x.ts)), "nowrap"],
        ["Request", (x) => (x.request_preview ?? "").split("\n").at(-1).slice(0, 80)],
        ["Result", (x) => x.status !== "ok" ? tag("error") : x.same ? "same answer" : x.same === false ? "different" : "not compared"],
        ["Judged better", (x) => ({ candidate: "candidate", primary: "live model", tie: "tie" })[x.verdict]],
        ["Live", (x) => fmt.ms(x.real_ms), "num"],
        ["Candidate", (x) => fmt.ms(x.ms), "num"],
      ], r.recent, "No copies yet. They appear a moment after real requests.")),
  ].filter(Boolean);
}

function pair(x, e) {
  const trace = (id, text) => h("a", { href: `#/traces/${encodeURIComponent(id)}` }, text);
  dialog("One request, two answers",
    h("h2", {}, "Request"), h("pre", {}, x.request_preview || "not recorded"),
    h("h2", {}, `Live: ${x.real_model}`), h("pre", {}, x.real_answer || "not recorded"),
    h("h2", {}, `Candidate: ${e.candidate}`), h("pre", {}, x.answer || x.error_code || "not recorded"),
    x.reason && h("p", {}, `Judge: ${x.reason}`),
    h("div", { class: "row" }, trace(x.real_trace_id, "Live trace"), trace(x.trace_id, "Candidate trace"),
      h("form", { method: "dialog" }, h("button", {}, "Close"))));
}
