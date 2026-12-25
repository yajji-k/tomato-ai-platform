import { act, api, confirmDelete, dialog, field, fmt, h, select, table, toast } from "./lib.js";

const VERSION_HELP = "Write {{name}} where a value goes. A saved version never changes; edits make a new one.";

function versionForm(from, submit, label, extra = []) {
  const list = h("div", { class: "view" });
  const add = (message = { role: "user", content: "" }) => {
    const role = select([["system"], ["user"], ["assistant"]], message.role, { "aria-label": "Role" });
    const content = h("textarea", { required: true, value: message.content, "aria-label": "Message" });
    const row = h("div", { class: "view" }, h("div", { class: "row" }, role, h("button", { type: "button", class: "quiet", onclick: () => list.children.length > 1 && row.remove() }, "Remove")), content);
    row.read = () => ({ role: role.value, content: content.value });
    list.append(row);
  };
  (from?.messages ?? [{ role: "system", content: "" }]).forEach(add);
  const model = h("input", { required: true, value: from?.model ?? "auto" });
  const params = h("textarea", { class: "code", value: JSON.stringify(from?.params ?? {}, null, 2) });
  const note = h("input", { placeholder: "What changed and why" });
  return h("form", { onsubmit: act(() => {
    let parsed;
    try {
      parsed = JSON.parse(params.value || "{}");
    } catch {
      throw new Error("The parameters are not valid JSON.");
    }
    return submit({ messages: [...list.children].map((r) => r.read()), model: model.value, params: parsed, note: note.value });
  }) },
  h("p", { class: "sub" }, VERSION_HELP), extra, list,
  h("div", {}, h("button", { type: "button", onclick: () => add() }, "Add message")),
  field("Model or route", model), field("Parameters (JSON), such as temperature", params), field("Note", note),
  h("div", {}, h("button", { class: "main" }, label)));
}

export async function prompts(ctx) {
  const list = (await api("prompts")).prompts;
  const create = () => {
    const name = h("input", { required: true, pattern: "[a-z0-9][a-z0-9._\\-]*", maxLength: 64, placeholder: "refund-reply" });
    const description = h("input");
    const box = dialog("New prompt", versionForm(null, async (version) => {
      await api("prompts", { method: "POST", body: { name: name.value, description: description.value, ...version } });
      box.close();
      location.hash = `#/prompts/${name.value}`;
    }, "Create prompt", [field("Name", name), field("Description", description)]));
  };
  ctx.root.append(
    h("div", { class: "head" }, h("h1", {}, "Prompts"), h("button", { class: "main", onclick: create }, "New prompt")),
    h("section", { class: "panel" }, table([
      ["Prompt", (p) => h("a", { href: `#/prompts/${encodeURIComponent(p.name)}` }, p.name)],
      ["Description", (p) => p.description],
      ["In production", (p) => p.labels.production ? `v${p.labels.production}` : "none"],
      ["Latest", (p) => `v${p.latest}`],
    ], list, "No prompts yet.")));
}

const text = (v) => [...v.messages.map((m) => `[${m.role}]\n${m.content}`), `[model]\n${v.model}`, `[params]\n${JSON.stringify(v.params, null, 2)}`].join("\n\n");

// Longest common subsequence over lines. Prompts are short, so the quadratic table is fine.
function diff(before, after) {
  const [a, b] = [before.split("\n"), after.split("\n")];
  const best = Array.from({ length: a.length + 1 }, () => new Uint16Array(b.length + 1));
  for (let i = a.length - 1; i >= 0; i--)
    for (let j = b.length - 1; j >= 0; j--)
      best[i][j] = a[i] === b[j] ? best[i + 1][j + 1] + 1 : Math.max(best[i + 1][j], best[i][j + 1]);
  const out = [];
  let [i, j] = [0, 0];
  while (i < a.length || j < b.length) {
    if (i < a.length && j < b.length && a[i] === b[j]) { out.push(["", "  ", a[i]]); i++; j++; }
    else if (j >= b.length || (i < a.length && best[i + 1][j] >= best[i][j + 1])) out.push(["del", "- ", a[i++]]);
    else out.push(["add", "+ ", b[j++]]);
  }
  return h("pre", { class: "diff" }, out.map(([cls, mark, line]) => h("span", { class: cls }, mark + line)));
}

export async function promptDetail(ctx, name) {
  const path = `prompts/${encodeURIComponent(name)}`;
  const p = await api(path);
  const live = p.labels.find((l) => l.label === "production")?.version;
  const promote = (version) => act(async () => {
    await api(`${path}/promote`, { method: "POST", body: { version } });
    toast(`v${version} is live`);
    ctx.reload();
  });
  const byNumber = new Map(p.versions.map((v) => [String(v.version), v]));
  const shown = h("div", { class: "view" });
  const numbers = p.versions.map((v) => [String(v.version), `v${v.version}${v.version === live ? " (production)" : ""}`]);
  const left = select([["", "Nothing"], ...numbers], "", { "aria-label": "Compare with" });
  const right = select(numbers, ctx.params.get("v") ?? numbers[0][0], { "aria-label": "Version" });
  const draw = () => {
    const v = byNumber.get(right.value);
    shown.replaceChildren(...(left.value
      ? [diff(text(byNumber.get(left.value)), text(v))]
      : [...v.messages.map((m) => h("div", {}, h("div", { class: "role" }, m.role), h("pre", {}, m.content))),
        h("dl", {},
          h("dt", {}, "Model"), h("dd", {}, v.model),
          h("dt", {}, "Variables"), h("dd", {}, v.variables.join(", ") || "none"),
          h("dt", {}, "Parameters"), h("dd", {}, Object.keys(v.params).length ? h("pre", {}, JSON.stringify(v.params, null, 2)) : "none"))]));
  };
  left.onchange = right.onchange = draw;
  draw();

  ctx.root.append(
    h("div", { class: "head" }, h("div", {}, h("h1", {}, p.name), h("p", { class: "sub" }, p.description)), h("div", { class: "row" },
      h("button", { class: "main", onclick: () => {
        const box = dialog("New version", versionForm(byNumber.get(right.value), async (version) => {
          const made = await api(`${path}/versions`, { method: "POST", body: version });
          box.close();
          toast(`Saved as v${made.version}. It is not live until you promote it.`);
          ctx.reload();
        }, "Save version"));
      } }, "New version"),
      h("button", { class: "danger", onclick: () => confirmDelete(p.name, "Every version and its eval runs go too. Apps that read it get 404.", async () => {
        await api(path, { method: "DELETE" });
        location.hash = "#/prompts";
      }) }, "Delete"))),
    h("section", { class: "panel" }, h("h2", {}, "Versions"), table([
      ["Version", (v) => h("span", {}, `v${v.version} `, v.version === live && h("span", { class: "live" }, "production")), "nowrap"],
      ["Note", (v) => v.note || "–"],
      ["Model", (v) => v.model],
      ["Created", (v) => fmt.day(v.created_at), "nowrap"],
      ["", (v) => v.version === live ? "" : h("button", { onclick: promote(v.version) }, v.version < live ? "Roll back to this" : "Promote")],
    ], p.versions)),
    h("section", { class: "panel" }, h("div", { class: "row" }, h("h2", {}, "Content of"), right, "compared with", left), shown),
    h("section", { class: "panel" }, h("h2", {}, "What was live when"), table([
      ["Time", (x) => fmt.time(x.at), "nowrap"],
      ["Label", (x) => x.label],
      ["Change", (x) => x.from_version ? `v${x.from_version} to v${x.to_version}` : `v${x.to_version} set`],
    ], p.history)));
}
