import { act, api, check, confirmDelete, dialog, field, fmt, h, select, table, tag, term, toast } from "./lib.js";
import { TERMS } from "./terms.js";

const EXAMPLE = [{ name: "late order", variables: { message: "My order came 2 hours late" }, expected: { json: { reason: "late" } } }];

function datasetForm(done) {
  const name = h("input", { required: true, pattern: "[a-z0-9][a-z0-9._\\-]*", maxLength: 64 });
  const cases = h("textarea", { class: "code", required: true, rows: 14, value: JSON.stringify(EXAMPLE, null, 2) });
  return h("form", { onsubmit: act(async () => {
    let parsed;
    try {
      parsed = JSON.parse(cases.value);
    } catch {
      throw new Error("The cases are not valid JSON.");
    }
    await api("evals/datasets", { method: "POST", body: { name: name.value, cases: parsed } });
    done();
  }) },
  field("Name", name),
  field("Cases (JSON list). expected takes equals, contains, not_contains or json", cases, TERMS.dataset),
  h("div", {}, h("button", { class: "main" }, "Create dataset")));
}

async function runForm(done) {
  const [{ datasets }, { prompts }, { providers }] = await Promise.all(["evals/datasets", "prompts", "providers"].map((p) => api(p)));
  if (!datasets.length || !prompts.length) return h("p", {}, "A run needs a prompt and a dataset. Create those first.");
  const dataset = select(datasets.map((d) => [d.name, `${d.name} (${d.cases} cases)`]));
  const prompt = select(prompts.map((p) => [p.name]));
  const versions = h("fieldset");
  const models = h("fieldset", {}, h("legend", {}, "Models"),
    providers.flatMap((p) => p.models.map((m) => check(m.id, { value: m.id }))));
  const ticked = (set) => [...set.querySelectorAll("input:checked")].map((c) => c.value);
  const size = h("p", { class: "sub" });
  const count = () => {
    const calls = datasets.find((d) => d.name === dataset.value).cases * ticked(versions).length * ticked(models).length;
    size.textContent = `${fmt.n(calls)} model calls`;
  };
  const fill = () => {
    const latest = prompts.find((p) => p.name === prompt.value).latest;
    versions.replaceChildren(h("legend", {}, "Versions"), ...Array.from({ length: latest }, (_, i) =>
      check(`v${i + 1}`, { value: i + 1, checked: i >= latest - 2 })));
    count();
  };
  prompt.onchange = fill;
  fill();
  return h("form", {
    onchange: count,
    onsubmit: act(async () => {
      if (!ticked(versions).length || !ticked(models).length) throw new Error("Tick at least one version and one model.");
      const run = await api("evals/runs", { method: "POST", body: { dataset: dataset.value, prompt: prompt.value, versions: ticked(versions).map(Number), models: ticked(models) } });
      done(run);
    }),
  }, field("Dataset", dataset, TERMS.dataset), field("Prompt", prompt, "The prompt whose versions are compared."), versions, models, size, h("div", {}, h("button", { class: "main" }, "Start run")));
}

const OPEN = new Set(["queued", "running"]);
const progress = (r) => h("span", {}, tag(r.status), OPEN.has(r.status) && ` ${r.completed} of ${r.total}`);

export async function evals(ctx) {
  const [{ runs }, { datasets }] = await Promise.all([api("evals/runs"), api("evals/datasets")]);
  const list = h("div");
  const draw = (rows) => list.replaceChildren(table([
    ["Started", (r) => h("a", { href: `#/evals/${r.id}` }, fmt.day(r.created_at)), "nowrap"],
    ["Prompt", (r) => `${r.prompt} ${r.versions.map((v) => `v${v}`).join(", ")}`, null, "The prompt that was tested, and which of its versions."],
    ["Models", (r) => r.models.join(", "), null, "The models that answered the examples."],
    ["Dataset", (r) => r.dataset, null, TERMS.dataset],
    ["Status", progress, null, "How far the run is. Runs work in the background, one after the other."],
  ], rows, "No runs yet."));
  draw(runs);
  ctx.every(3000, async () => draw((await api("evals/runs")).runs));
  ctx.root.append(
    h("div", { class: "head" }, h("h1", {}, term("Evals", TERMS.evals)), h("button", { class: "main", "data-tip": "Choose a prompt, its versions, the models and a dataset, then compare them.", onclick: act(async () => {
      const box = dialog("New eval run", await runForm((run) => { box.close(); location.hash = `#/evals/${run.id}`; }));
    }) }, "New run")),
    h("section", { class: "panel" }, h("h2", {}, term("Runs", "Each run tries every chosen prompt version on every chosen model, with the same cases. Open one to compare them.")), list),
    h("section", { class: "panel" },
      h("div", { class: "head" }, h("h2", {}, term("Datasets", TERMS.dataset)), h("button", { "data-tip": "Add a list of example questions and the answers they should get.", onclick: () => {
        const box = dialog("New dataset", datasetForm(() => { box.close(); ctx.reload(); }));
      } }, "New dataset")),
      table([
        ["Name", (d) => h("button", { class: "quiet", onclick: act(async () => {
          const { cases } = await api(`evals/datasets/${encodeURIComponent(d.name)}`);
          dialog(d.name, h("pre", {}, JSON.stringify(cases.map(({ name, variables, expected }) => ({ name, variables, expected })), null, 2)),
            h("form", { method: "dialog" }, h("button", {}, "Close")));
        }) }, d.name)],
        ["Description", (d) => d.description],
        ["Cases", (d) => fmt.n(d.cases), "num", "How many example questions it has."],
        ["", (d) => h("button", { class: "quiet danger", onclick: () => confirmDelete(d.name, "Its past runs and their results go too.", async () => {
          await api(`evals/datasets/${encodeURIComponent(d.name)}`, { method: "DELETE" });
          ctx.reload();
        }) }, "Delete")],
      ], datasets, "No datasets yet.")));
}

export async function runDetail(ctx, id) {
  let run = await api(`evals/runs/${id}`);
  const draw = () => ctx.root.replaceChildren(...drawRun(run, ctx));
  draw();
  if (!OPEN.has(run.status)) return;
  ctx.every(2000, async () => {
    if (!OPEN.has(run.status)) return;
    run = await api(`evals/runs/${id}`);
    draw();
  });
}

function drawRun(run, ctx) {
  const least = (key) => Math.min(...run.summary.map((s) => s[key]).filter((v) => v !== null));
  const most = Math.max(...run.summary.map((s) => s.accuracy ?? -1));
  const cell = (value, best, text) => h("td", { class: `num ${run.summary.length > 1 && value !== null && value === best ? "best" : ""}` }, text);
  const combos = run.summary.map((s) => [s.model, s.prompt_version]);
  const cases = new Map();
  for (const r of run.results) {
    if (!cases.has(r.position)) cases.set(r.position, { ...r, got: new Map() });
    cases.get(r.position).got.set(`${r.model} ${r.prompt_version}`, r);
  }
  const inspect = (r) => dialog(`Case ${r.position}${r.name ? `: ${r.name}` : ""}, v${r.prompt_version}, ${r.model}`,
    r.error && h("p", {}, r.error),
    r.checks.length > 0 && table([["Check", (c) => c.check], ["Result", (c) => c.ok ? "pass" : `fail${c.got !== undefined ? `, got ${JSON.stringify(c.got)}` : ""}`]], r.checks),
    h("h2", {}, "Answer"), h("pre", {}, r.output ?? "none"),
    h("h2", {}, "Variables"), h("pre", {}, JSON.stringify(r.variables, null, 2)),
    h("div", { class: "row" }, r.trace_id && h("a", { href: `#/traces/${encodeURIComponent(r.trace_id)}` }, "Open its trace"),
      h("form", { method: "dialog" }, h("button", {}, "Close"))));
  return [
    h("div", { class: "head" },
      h("div", {}, h("h1", {}, `${run.prompt} on ${run.dataset}`), h("p", { class: "sub" }, `Started ${fmt.day(run.created_at)}`)),
      h("div", { class: "row" }, progress(run), OPEN.has(run.status) && h("button", { onclick: act(async () => {
        await api(`evals/runs/${run.id}/cancel`, { method: "POST" });
        ctx.reload();
      }) }, "Cancel run"))),
    run.error && h("p", {}, run.error),
    h("section", { class: "panel" }, h("h2", {}, term("Comparison", "One line for each pair of a model and a prompt version. All of them answered the same cases.")),
      h("p", { class: "sub" }, "The best value in each column is bold. Accuracy is the share of answered cases that passed every check. Calls with no usable answer are under Errors."),
      table([
        ["Model", (s) => s.model, null, TERMS.model],
        ["Version", (s) => `v${s.prompt_version}`, null, "The version of the prompt."],
        ["Accuracy", (s) => cell(s.accuracy, most, s.accuracy === null ? "–" : `${fmt.pct(s.accuracy)} (${s.passed}/${s.answered})`), "num", "Share of answers that passed every check. In brackets: passed / answered."],
        ["Errors", (s) => fmt.n(s.errors), "num", "Calls that gave no answer to score, for example because the provider's free plan ran out."],
        ["Latency p50", (s) => cell(s.p50_ms, least("p50_ms"), fmt.ms(s.p50_ms)), "num", TERMS.p50],
        ["Latency p95", (s) => cell(s.p95_ms, least("p95_ms"), fmt.ms(s.p95_ms)), "num", TERMS.p95],
        ["Cost per call", (s) => cell(s.avg_cost_inr, least("avg_cost_inr"), fmt.inr(s.avg_cost_inr)), "num", "Average price of one answer, from its tokens and the model's list price."],
        ["Total cost", (s) => fmt.inr(s.cost_inr), "num", "What all calls on this line cost."],
      ], run.summary, "Waiting for the first answers."),
      run.status === "done" && h("div", { class: "row" }, run.versions.map((v) => h("button", { onclick: act(async () => {
        await api(`prompts/${encodeURIComponent(run.prompt)}/promote`, { method: "POST", body: { version: v } });
        toast(`${run.prompt} v${v} is live`);
      }), "data-tip": "Make this the version apps get, at once and without a deploy." }, `Promote v${v} to production`)))),
    combos.length > 0 && h("section", { class: "panel" }, h("h2", {}, term("Case by case", "Each row is one example, each column one version and model. Pick a result to read the answer and its checks. In a fail, the percentage is the share of checks that passed.")),
      table([
        ["Case", (c) => `${c.position}${c.name ? `. ${c.name}` : ""}`],
        ...combos.map(([model, version]) => [`v${version}, ${model}`, (c) => {
          const r = c.got.get(`${model} ${version}`);
          return r && h("button", { class: "quiet", onclick: () => inspect(r) },
            h("span", { class: `tag ${r.error ? "warning" : r.passed ? "good" : "critical"}` }, r.error ? "error" : r.passed ? "pass" : `fail (${fmt.pct(r.score)})`));
        }]),
      ], [...cases.values()])),
  ].filter(Boolean);
}
