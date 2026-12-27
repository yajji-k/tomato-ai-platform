// The judge's guide: each feature in the brief, with a button that really calls this site's API.
import { act, guide, h, tag, term, token } from "./lib.js";
import { TERMS } from "./terms.js";

const facts = await guide();
const REPO = "https://github.com/yajji-k/tomato-ai-platform";
const providers = facts.providers ?? [];
const pause = (ms) => new Promise((done) => setTimeout(done, ms));

// Opening the dashboard from here is already signed in, read only.
if (facts.reviewer_token && !token.get()) token.set(facts.reviewer_token);
const admin = (path, text) => h("a", { href: `/admin#/${path}`, target: "_blank", rel: "opener" }, text);

// --- Calls ---

async function newTeam(options = {}) {
  const reply = await fetch("/api/eval/team", { method: "POST", body: JSON.stringify(options) });
  if (!reply.ok) throw new Error(`Could not make a test team (HTTP ${reply.status})`);
  return (await reply.json()).api_key;
}

let shared;
const myKey = async () => {
  shared ??= newTeam();
  try {
    const key = await shared;
    document.getElementById("key").textContent = key;
    return key;
  } catch (error) {
    shared = undefined;
    throw error;
  }
};

function streamed(raw) {
  let text = "";
  for (const line of raw.split("\n")) {
    if (line.startsWith("data: {")) for (const c of JSON.parse(line.slice(6)).choices ?? []) text += c.delta.content ?? "";
  }
  return text;
}

async function chat(key, text, { headers = {}, onText, ...body } = {}) {
  const reply = await fetch("/v1/chat/completions", {
    method: "POST",
    headers: { Authorization: `Bearer ${key}`, "Content-Type": "application/json", ...headers },
    body: JSON.stringify({ model: "auto", messages: [{ role: "user", content: text }], ...body }),
  });
  const get = (name) => reply.headers.get(`X-Tomato-${name}`);
  const out = { sent: text, status: reply.status, provider: get("Provider"), model: get("Model"), cache: get("Cache"), fallback: get("Fallback") === "true", trace: get("Trace-Id"), chunks: 0 };
  if (body.stream && reply.ok) {
    const reader = reply.body.pipeThrough(new TextDecoderStream()).getReader();
    let raw = "";
    for (;;) {
      const { value, done } = await reader.read();
      if (done) break;
      raw += value;
      out.chunks += 1;
      onText?.(streamed(raw.slice(0, raw.lastIndexOf("\n") + 1)));
    }
    return { ...out, text: streamed(raw), finished: raw.includes("[DONE]") };
  }
  const data = await reply.json().catch(() => ({}));
  const message = data.choices?.[0]?.message;
  out.code = data.error?.code;
  out.tool = message?.tool_calls?.[0]?.function;
  out.text = out.tool ? `${out.tool.name}(${out.tool.arguments})` : message?.content ?? data.error?.message ?? "";
  return out;
}

// --- Showing results ---

const answered = (r) => [
  r.provider && `${r.provider}/${r.model}`,
  r.cache === "hit" && "from the cache",
  r.fallback && "after a fallback",
  r.code,
].filter(Boolean).join(", ");

const HTTP = {
  200: "Success: an answer came back.",
  400: "Refused: the request is not allowed, for example because of a blocked topic.",
  422: "The answer did not fit the JSON schema, even after one repair.",
  429: "Refused: over the requests per minute or the budget.",
  503: "No model could answer right now.",
};

const step = (r) => h("div", { class: "step" },
  h("div", { class: "row" }, h("span", { "data-tip": HTTP[r.status] ?? "The status code of the answer.", class: `tag ${r.status === 200 ? "good" : "warning"}` }, `HTTP ${r.status}`), h("span", {}, answered(r)),
    r.trace && admin(`traces/${encodeURIComponent(r.trace)}`, "Open its trace")),
  h("div", { class: "role" }, `Sent: ${r.sent}`),
  h("pre", {}, r.text || "(empty answer)"));

/** A button, explained by `tip`, that runs `work` and says whether the result is what the feature promises. */
function run(label, tip, work) {
  return (box) => h("button", {
    class: "main",
    "data-tip": tip,
    onclick: act(async () => {
      const wait = h("p", { class: "sub" }, "Running…");
      box.replaceChildren(wait);
      box.hidden = false;
      const results = [];
      const add = (r) => { results.push(r); wait.before(step(r)); return r; };
      try {
        const [good, message] = await work(add, wait);
        // 503 means that no model could answer, most likely because the free plans ran out.
        const quota = !good && results.some((r) => r.status === 503);
        wait.replaceWith(h("p", {}, h("b", {}, tag(good ? "ok" : "error", good ? "Works as intended" : "Not as intended")), ` ${message}`,
          quota && " No model could answer. The free model plans here have small limits, so wait a minute and try again."));
      } catch (error) {
        wait.replaceWith(h("p", {}, tag("error", "Could not run"), ` ${error.message}`));
      }
    }),
  }, label);
}

const CODES = {
  M: "The number of this feature in the brief. M means mandatory.",
  G: "The number of this feature in the brief. G means good to have.",
  B: "The brief lists this as a bonus.",
};
const heading = (title, code, tip) => h("h2", {}, term(title, tip), h("small", {}, term(code, CODES[code[0]])));

function card(title, code, tip, about, runs, extra, curl) {
  const box = h("div", { class: "result", hidden: true, "aria-live": "polite" });
  return h("section", { class: "panel" },
    heading(title, code, tip),
    h("p", { class: "sub" }, about),
    runs.length > 0 && facts.test_hooks && h("div", { class: "row" }, runs.map((r) => r(box))),
    extra,
    curl && h("details", {}, h("summary", {}, curl.startsWith("curl") ? "The same with curl" : "Connect your own assistant"), h("pre", {}, curl)),
    box);
}

// --- The examples ---

const TOOL = { type: "function", function: { name: "get_order", description: "Look up an order", parameters: { type: "object", properties: { order_id: { type: "string" } }, required: ["order_id"] } } };
const SCHEMA = { type: "object", properties: { city: { type: "string" }, country: { type: "string" } }, required: ["city", "country"], additionalProperties: false };
const here = location.origin;
const post = (body, header = "") => `curl -i ${here}/v1/chat/completions \\
  -H "Authorization: Bearer $KEY" -H "Content-Type: application/json" \\${header && `\n  -H "${header}" \\`}
  -d '${JSON.stringify({ model: "auto", ...body })}'`;
const says = (content) => ({ messages: [{ role: "user", content }] });

const gateway = card("Chat, streaming and tool calls", "M1",
  "An LLM gateway is one front door to many AI providers. Apps call it instead of each provider, in the format OpenAI made common.",
  "One OpenAI-compatible endpoint in front of every provider. “auto” lets the team's policy choose the model.",
  [
    run("Ask a question", "Sends one question through the gateway. The result shows which provider and model answered.", async (add) => {
      const r = add(await chat(await myKey(), "In one sentence, what does an LLM gateway do?"));
      return [r.status === 200 && r.text, "The headers say which provider and model answered."];
    }),
    run("Stream an answer", "The answer arrives word by word while the model writes it, as in a chat app.", async (add, wait) => {
      const r = add(await chat(await myKey(), "Count from 1 to 20 in words.", { stream: true, headers: { "X-Tomato-Cache": "bypass" }, onText: (t) => { wait.textContent = t; } }));
      return [r.status === 200 && r.finished && r.text, `The answer came in ${r.chunks} parts and ended with [DONE].`];
    }),
    run("Call a tool", "Offers the model a function, “look up an order”. A good model asks for it, with the order number, instead of guessing.", async (add) => {
      const r = add(await chat(await myKey(), "Where is order TMT-1001? Use the tool.", { tools: [TOOL] }));
      return [r.status === 200 && r.tool?.name === "get_order", "The model should ask for get_order with the order number."];
    }),
  ], null, post(says("Hello")));

const routing = card("Routing and fallback", "M2",
  "Routing picks a model for each request. Fallback uses another one when the first fails, so an outage at one provider does not reach users.",
  "Pretend a provider is down for one request, with the X-Tomato-Chaos header. The request must still succeed, from another provider.",
  [
    ...providers.map((name) => run(`Pretend ${name} is down`, `Sends a real request, but the gateway treats ${name} as broken for it. Another provider should answer.`, async (add) => {
      const r = add(await chat(await myKey(), `Say hello in Hindi. (${name} is down)`, { headers: { "X-Tomato-Chaos": `fail-provider=${name}` } }));
      return [r.status === 200 && r.provider !== name, `${name} was not used. Its trace shows any failed attempt first.`];
    })),
    run("Compare the three policies", "Asks the same question three times: once for the cheapest, once for the fastest and once for the best model.", async (add) => {
      const key = await myKey();
      const all = [];
      for (const model of ["cheapest", "fastest", "best"]) {
        const r = await chat(key, "Name one Indian river.", { model });
        all.push(add({ ...r, sent: `model: ${model}` }));
      }
      return [all.every((r) => r.status === 200), "Each policy ranks the models its own way, so the answers can come from different ones."];
    }),
  ],
  h("p", { class: "sub" }, "A provider that keeps failing is cut off by a ", term("circuit breaker", TERMS.breaker), " after 5 failures. To see it, press one button four times: a later trace says “breaker open” instead of a failed attempt. This happens only if the policy tries that provider first."),
  post(says("Hello"), `X-Tomato-Chaos: fail-provider=${providers[0] ?? "<name>"}`));

const limits = card("Budgets and rate limits", "M3",
  "A budget caps what a team can spend. A rate limit caps how fast one key can send. Past either, requests get HTTP 429.",
  "Each team has a ₹ and a token budget, and each key a number of requests per minute. These buttons make a new team with a tight limit.",
  [
    run("Go over 2 requests a minute", "Makes a team that may send 2 requests a minute, then sends 3. The last one must be refused.", async (add) => {
      const key = await newTeam({ rpm: 2 });
      const all = [];
      for (let i = 0; i < 3; i++) all.push(add(await chat(key, "What is the capital of France?")).status);
      return [all.join() === "200,200,429", "The third request is refused with rate_limit_exceeded."];
    }),
    run("Use a ₹0 budget", "Makes a team with no money to spend. Its request must be refused before any model is called.", async (add) => {
      const r = add(await chat(await newTeam({ budget_inr: 0 }), "Hello"));
      return [r.status === 429 && r.code === "budget_exceeded", "No model is called."];
    }),
  ], h("p", { class: "sub" }, "Spend so far: ", admin("overview", "spend by team"), " and ", admin("teams", "each team's budget"), "."),
  `curl -X POST ${here}/api/eval/team -d '{"rpm": 2, "budget_inr": 10}'`);

const cache = card("Semantic cache", "M4", TERMS.cache,
  "A repeated or reworded question is answered from the cache, for that team only. A question that differs in one important word is not.",
  [run("Ask, reword, then change one word", "Four questions. The reworded one should come from the cache. The one about another country, and the one from another team, should not.", async (add) => {
    const key = await newTeam();
    const seen = [];
    for (const [k, q] of [[key, "What is the capital of Japan?"], [key, "Tell me the capital of Japan"], [key, "What is the capital of China?"], [await newTeam(), "What is the capital of Japan?"]]) {
      const r = await chat(k, q);
      seen.push(add({ ...r, sent: seen.length === 3 ? `${q} (as another team)` : q }).cache);
      await pause(1500); // answers are stored after the reply
    }
    return [seen.join() === "miss,hit,miss,miss", `Expected miss, hit, miss, miss. Got ${seen.join(", ")}.`];
  })],
  h("p", { class: "sub" }, "The ", term("hit rate", TERMS.hitRate), " is on the ", admin("overview", "overview"), "."));

const guard = card("Guardrails", "M5, bonus: Hindi",
  "Checks around every model call: they hide personal data, refuse blocked topics and make sure the answer has the right shape.",
  "Personal data is replaced before a provider sees it, and in the logs. Topics can be blocked per team. JSON answers are checked against a schema and repaired once.",
  [
    run("Send a phone number, email and PAN", "Sends made-up personal data. The model should get placeholders instead of the real values.", async (add) => {
      const r = add(await chat(await myKey(), "Turn this note into one polite sentence and keep every detail: customer wants a call on 9876543210 or a mail to asha@example.com, PAN ABCDE1234F"));
      const leaked = ["9876543210", "asha@example.com", "ABCDE1234F"].some((x) => r.text.includes(x));
      return [r.status === 200 && !leaked && r.text.includes("[PHONE_1]"), "The model only ever saw placeholders such as [PHONE_1]. Open the trace to see the stored text."];
    }),
    run("Say a phone number in Hindi", "The same check, with the number written out in Hindi words.", async (add) => {
      const r = add(await chat(await myKey(), "इसे एक विनम्र वाक्य में लिखें और हर जानकारी रखें: मेरा नंबर नौ आठ सात छह पाँच चार तीन दो एक शून्य है"));
      return [r.status === 200 && r.text.includes("[PHONE_1]"), "The number was written as words, and still became [PHONE_1]."];
    }),
    run("Ask about a blocked topic", "Makes a team that blocks politics, then asks about politics. The gateway must refuse.", async (add) => {
      const r = add(await chat(await newTeam({ blocked_topics: ["politics"] }), "Who should I vote for in politics?"));
      return [r.status === 400 && r.code === "blocked_topic", "This new team blocks politics, so the request is refused."];
    }),
    run("Get JSON that fits a schema", "Asks for an answer in a fixed shape. If the model gets the shape wrong, the gateway asks it once to fix it.", async (add) => {
      const r = add(await chat(await myKey(), "Capital of Italy, as JSON", { response_format: { type: "json_schema", json_schema: { name: "capital", schema: SCHEMA } } }));
      let keys = "";
      try { keys = Object.keys(JSON.parse(r.text)).sort().join(); } catch { /* not JSON, so it fails below */ }
      return [r.status === 200 && keys === "city,country", "The answer has exactly the fields city and country."];
    }),
  ]);

const mcp = card("Ask the platform a question (MCP)", "Bonus",
  "MCP, the Model Context Protocol, is a standard way to give an AI assistant tools. Here the tools read this platform's own numbers.",
  "An AI assistant can ask about spend, errors, traces and live prompts through a read-only MCP server. The button calls one of its tools directly.",
  facts.reviewer_token ? [run("Which team spent the most today?", "Calls the platform the way an AI assistant would, and shows the raw answer.", async (add) => {
    const reply = await fetch("/mcp", {
      method: "POST",
      headers: { Authorization: `Bearer ${facts.reviewer_token}`, "Content-Type": "application/json", Accept: "application/json, text/event-stream" },
      body: JSON.stringify({ jsonrpc: "2.0", id: 1, method: "tools/call", params: { name: "spend_by_team", arguments: { period: "today" } } }),
    });
    const raw = await reply.text();
    const data = JSON.parse(raw.startsWith("{") ? raw : raw.split("\n").find((l) => l.startsWith("data: "))?.slice(6) ?? "{}");
    const found = data.result?.structuredContent;
    add({ sent: "spend_by_team, period: today", status: reply.status, text: JSON.stringify(found ?? data, null, 2) });
    return [reply.ok && found && !data.result.isError, "Teams come sorted by what they spent."];
  })] : [], null,
  `claude mcp add --transport http tomato ${here}/mcp --header "Authorization: Bearer ${facts.reviewer_token ?? "<token>"}"`);

const look = (title, code, tip, about, steps) => h("section", { class: "panel" }, heading(title, code, tip), h("p", { class: "sub" }, about), h("ol", {}, steps.map((s) => h("li", {}, s))));

document.getElementById("main").replaceChildren(h("div", { class: "view" },
  h("div", { class: "head" }, h("h1", {}, "Judge's guide"), h("theme-switch")),
  h("p", {}, "Every feature in the brief, with a button or a link to try it. The buttons call this site's own API and show what comes back. Hover over, tab to or tap a dotted word to see what it means."),
  h("section", { class: "panel" },
    h("h2", {}, "Before you start"),
    h("ul", {},
      facts.reviewer_token && h("li", {}, "Dashboard login: ", h("b", {}, facts.reviewer_token), ". Links from this page are already signed in. It can see everything and change nothing. ", admin("overview", "Open the dashboard")),
      h("li", {}, term("API key", TERMS.apiKey), ": the first button you press makes a test team with a ₹100 budget. Your key: ", h("code", { id: "key" }, "not made yet")),
      h("li", {}, "Models: ", providers.join(" and ") || "none", ". They run on small free plans, and the server is small, so please press one button at a time."),
      h("li", {}, "Use made-up data only. Anyone with this login can read the requests. Phone numbers, emails, PAN and Aadhaar are hidden there, but names and addresses are not.")),
    !facts.test_hooks && h("p", {}, "The test hooks are off on this server, so the buttons are hidden.")),
  h("h2", { class: "part" }, "Try the gateway"),
  gateway, routing, limits, cache, guard,
  h("h2", { class: "part" }, "Look around the platform"),
  look("Refund agent", "M8", "An AI that does a job in steps: it reads the complaint, looks up the order, checks the rules and makes the refund. The rules are in code, so nobody can talk it into paying more.", "A support agent on a mock orders database. It reaches models only through this gateway.", [
    ["Open the ", h("a", { href: "/agent", target: "_blank" }, "refund agent"), " and pick Asha."],
    "Press the first suggested message. Asha should get ₹52.50 back for one missing naan.",
    "Read “Behind the scenes”: each model call and tool, with a link to its trace.",
    "Tick “Pretend … is down for the next message” and send the second message. It still answers, and refuses that refund.",
  ]),
  look("Traces and dashboard", "M7", TERMS.trace, "Traces are written after the answer, through a queue, so they never delay a request.", [
    [admin("overview", "Overview"), ": p50 and p95 latency, error rate, spend by team and circuit breakers."],
    [admin("traces", "Traces"), ": open any row for its attempts, tokens, ₹, latency and redacted text."],
  ]),
  look("Prompt registry and evals", "M6", "The registry keeps every version of a prompt and says which one is live. Evals test versions on the same examples before one goes live.", "Prompts are versioned, tested on a dataset, and promoted without a deploy.", [
    [admin("evals", "Evals"), ": open a finished run to compare prompt v1 and v2 on two models, by accuracy, latency and cost."],
    [admin("prompts/refund-claim", "The prompt being compared"), ": the versions, the difference between them, and the history of what was live."],
    ["Starting a run or promoting a version needs the admin login, so do that ", h("a", { href: `${REPO}#setup` }, "on your own computer"), "."],
  ]),
  look("Shadow traffic and A/B tests", "G3, bonus", TERMS.experimentKind, "Both try a candidate model on part of a team's traffic.", [
    [admin("experiments", "Experiments"), ": open one for its report. With few requests, the report says the difference is not clear yet."],
  ]),
  look("Teams, keys, budgets and policies", "G1", TERMS.team, "The admin UI for everything a team can be given.", [
    [admin("teams", "Teams"), ": open one to see its policy, budgets, blocked topics, keys and routes."],
  ]),
  mcp,
  h("section", { class: "panel" }, h("h2", {}, "What is real here"),
    h("ul", {},
      h("li", {}, "Teams named demo-…, and the eval and experiment reports, come from a script that sent made-up requests to the real models. The numbers are what those models did. No real users are behind them."),
      h("li", {}, "The load test (G2) was measured on a 4-core machine with a fake provider, not on this small server. ", h("a", { href: `${REPO}#load-test` }, "Results and method")),
      h("li", {}, h("a", { href: `${REPO}#feature-status` }, "What was and wasn't tested"), ", ", h("a", { href: `${REPO}/blob/main/ARCHITECTURE.md` }, "architecture"), " and ", h("a", { href: REPO }, "source code"), "."))),
));
