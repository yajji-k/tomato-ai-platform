import { fmt, h, term } from "./lib.js";

const NS = "http://www.w3.org/2000/svg";
const HEIGHT = 190;
const PAD = { top: 10, right: 8, bottom: 24, left: 52 };

function s(tag, attrs, ...children) {
  const node = document.createElementNS(NS, tag);
  for (const [k, v] of Object.entries(attrs)) {
    // Presentation values go through CSSOM: the page's CSP refuses style attributes.
    if (k === "fill" || k === "stroke") node.style[k] = v;
    else node.setAttribute(k, v);
  }
  node.append(...children);
  return node;
}

export function ticks(max) {
  if (!(max > 0)) return [0, 1];
  const rough = max / 4;
  const power = 10 ** Math.floor(Math.log10(rough));
  const step = [1, 2, 2.5, 5, 10].map((m) => m * power).find((v) => v >= rough);
  const out = [];
  for (let i = 0; i === 0 || out[i - 1] < max; i++) out.push(Number((i * step).toPrecision(6)));
  return out;
}

const timeLabel = (t, bucketS) => (bucketS >= 14400 ? fmt.date(t) : fmt.clock(t));

/**
 * One chart over time. `series`: [{name, color, get(point)}]. kind "line" leaves gaps where there
 * is no value; kind "columns" takes one series.
 */
export function timeChart({ title, tip: about, note, points, bucketS, series, format, kind = "line", max }) {
  const holder = h("div", { class: "chart", tabIndex: 0, role: "group", "aria-label": `${title}. Use the arrow keys to read values.` });
  const tip = document.getElementById("tip");
  const values = points.flatMap((p) => series.map((c) => c.get(p))).filter((v) => v !== null);
  let focus = null;

  const draw = () => {
    const width = holder.clientWidth;
    if (!width) return;
    const scale = ticks(Math.max(max ?? 0, ...values));
    const top = scale.at(-1);
    const slot = (width - PAD.left - PAD.right) / points.length;
    const x = (i) => PAD.left + slot * (i + 0.5);
    const y = (v) => PAD.top + (HEIGHT - PAD.top - PAD.bottom) * (1 - v / top);
    const svg = s("svg", { viewBox: `0 0 ${width} ${HEIGHT}`, height: HEIGHT, "aria-hidden": "true" });
    for (const v of scale) {
      svg.append(
        s("line", { x1: PAD.left, x2: width - PAD.right, y1: y(v), y2: y(v), stroke: v ? "var(--grid)" : "var(--axis)" }),
        s("text", { x: PAD.left - 8, y: y(v) + 4, "text-anchor": "end" }, format(v)),
      );
    }
    const every = Math.ceil(points.length / Math.max(2, Math.floor((width - PAD.left) / 90)));
    points.forEach((p, i) => {
      if (i % every === 0 && x(i) < width - 30) svg.append(s("text", { x: x(i), y: HEIGHT - 6, "text-anchor": "middle" }, timeLabel(p.t, bucketS)));
    });
    const cursor = s("line", { y1: PAD.top, y2: HEIGHT - PAD.bottom, stroke: "var(--axis)", visibility: "hidden" });
    svg.append(cursor);
    for (const line of series) {
      if (kind === "columns") {
        const w = Math.max(1, Math.min(24, slot - 2));
        points.forEach((p, i) => {
          const v = line.get(p);
          if (!v) return;
          const [left, up, base] = [x(i) - w / 2, y(v), y(0)];
          const r = Math.min(4, w / 2, base - up);
          svg.append(s("path", { fill: line.color, d: `M${left} ${base}V${up + r}q0 ${-r} ${r} ${-r}h${w - 2 * r}q${r} 0 ${r} ${r}V${base}z` }));
        });
        continue;
      }
      let path = "";
      points.forEach((p, i) => {
        const v = line.get(p);
        if (v === null) return;
        const before = i > 0 && line.get(points[i - 1]) !== null;
        const after = i < points.length - 1 && line.get(points[i + 1]) !== null;
        path += `${before ? "L" : "M"}${x(i)} ${y(v)}`;
        if (!before && !after) svg.append(s("circle", { cx: x(i), cy: y(v), r: 4, fill: line.color, stroke: "var(--surface)", "stroke-width": 2 }));
      });
      svg.append(s("path", { d: path, fill: "none", stroke: line.color, "stroke-width": 2, "stroke-linejoin": "round", "stroke-linecap": "round" }));
    }
    const show = (i) => {
      focus = Math.max(0, Math.min(points.length - 1, i));
      const p = points[focus];
      cursor.setAttribute("x1", x(focus));
      cursor.setAttribute("x2", x(focus));
      cursor.setAttribute("visibility", "visible");
      tip.replaceChildren(
        h("div", {}, fmt.day(p.t)),
        ...series.map((c) => h("div", {}, h("i", { color: c.color }), h("b", {}, c.get(p) === null ? "no data" : format(c.get(p))), ` ${c.name}`)),
      );
      tip.hidden = false;
      const box = svg.getBoundingClientRect();
      const at = box.left + x(focus);
      tip.style.left = `${at + tip.offsetWidth + 16 > innerWidth ? at - tip.offsetWidth - 12 : at + 12}px`;
      tip.style.top = `${box.top + PAD.top}px`;
    };
    const hide = () => {
      tip.hidden = true;
      cursor.setAttribute("visibility", "hidden");
    };
    svg.addEventListener("pointermove", (e) => show(Math.floor((e.clientX - svg.getBoundingClientRect().left - PAD.left) / slot)));
    svg.addEventListener("pointerleave", hide);
    holder.onkeydown = (e) => {
      const move = { ArrowLeft: -1, ArrowRight: 1 }[e.key];
      if (!move) return;
      e.preventDefault();
      show((focus ?? points.length) + move);
    };
    holder.onblur = hide;
    holder.replaceChildren(svg);
  };
  new ResizeObserver(draw).observe(holder);

  const rows = () => points.filter((p) => series.some((c) => c.get(p)));
  const data = h("details", { ontoggle: () => {
    if (!data.open || data.children.length > 1) return;
    data.append(h("div", { class: "scroll" }, h("table", {},
      h("thead", {}, h("tr", {}, h("th", {}, "Time"), series.map((c) => h("th", { class: "num" }, c.name)))),
      h("tbody", {}, rows().map((p) => h("tr", {}, h("td", {}, fmt.day(p.t)), series.map((c) => h("td", { class: "num" }, c.get(p) === null ? "–" : format(c.get(p))))))))));
  } }, h("summary", {}, "Show as table"));

  return h("section", { class: "panel" },
    h("div", { class: "head" },
      h("h2", {}, term(title, about)),
      series.length > 1 && h("div", { class: "keys" }, series.map((c) => h("span", {}, h("i", { color: c.color }), term(c.name, c.tip))))),
    note && h("p", { class: "sub" }, note),
    values.some((v) => v > 0) || (kind === "line" && values.length) ? [holder, data] : h("p", { class: "empty" }, "No data in this period."));
}
