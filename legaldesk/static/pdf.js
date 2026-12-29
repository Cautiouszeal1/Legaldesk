import * as pdfjs from "./vendor/pdf.min.mjs";
pdfjs.GlobalWorkerOptions.workerSrc = new URL("./vendor/pdf.worker.min.mjs", import.meta.url).href;

const $ = (id) => document.getElementById(id);
const NS = "http://www.w3.org/2000/svg";
const host = $("pages");
const docId = host.dataset.doc;
const version = Number(host.dataset.version);
const csrf = document.querySelector('meta[name="csrf"]').content;

let pdf, scale = 1.2, tool = "", pending = null;
let pages = [];           // display order: [{src, rotate}]
const annots = {};        // src page index -> marks, coordinates as fractions of the page
const history = [];       // src indexes, for undo
let dirty = false;
const touch = () => { dirty = true; $("status").textContent = "Unsaved changes"; };

const el = (name, attrs = {}) => {
  const n = document.createElementNS(NS, name);
  for (const [k, v] of Object.entries(attrs)) n.setAttribute(k, v);
  return n;
};

function paint(svg, src) {
  const w = svg.clientWidth || Number(svg.dataset.w), h = svg.clientHeight || Number(svg.dataset.h);
  svg.replaceChildren();
  for (const a of annots[src] || []) {
    const box = { x: a.x * w, y: a.y * h, width: (a.w || 0) * w, height: (a.h || 0) * h };
    if (a.type === "highlight") svg.append(el("rect", { ...box, fill: "#ffe34d", "fill-opacity": 0.4 }));
    else if (a.type === "redact") svg.append(el("rect", { ...box, fill: "#000" }));
    else if (a.type === "whiteout") svg.append(el("rect", { ...box, fill: "#fff", stroke: "#999", "stroke-dasharray": "3" }));
    else if (a.type === "image") svg.append(el("image", { ...box, href: a.data, preserveAspectRatio: "xMinYMin meet" }));
    else if (a.type === "draw") svg.append(el("polyline", { points: a.points.map((p) => `${p[0] * w},${p[1] * h}`).join(" "), fill: "none", stroke: a.color, "stroke-width": 1.6 * scale }));
    else if (a.type === "text") {
      a.text.split("\n").forEach((line, i) => {
        const t = el("text", { x: a.x * w, y: a.y * h + a.size * scale * (1 + 1.2 * i), fill: a.color, "font-size": a.size * scale, "font-family": "Helvetica, Arial" });
        t.textContent = line;
        svg.append(t);
      });
    }
  }
}

function addMark(src, mark, svg) {
  (annots[src] ||= []).push(mark);
  history.push(src);
  touch();
  paint(svg, src);
}

function wire(svg, src) {
  let start = null, stroke = null;
  const point = (e) => {
    const r = svg.getBoundingClientRect();
    return [Math.min(1, Math.max(0, (e.clientX - r.left) / r.width)), Math.min(1, Math.max(0, (e.clientY - r.top) / r.height))];
  };
  svg.addEventListener("pointerdown", (e) => {
    if (!tool) return;
    const [x, y] = point(e);
    if (tool === "text") {
      const text = prompt("Text to add:");
      if (text) addMark(src, { type: "text", x, y, text, color: $("color").value, size: Number($("size").value) || 12 }, svg);
      return;
    }
    if (pending && (tool === "signature" || tool === "image")) {
      addMark(src, { type: "image", x, y, w: tool === "signature" ? 0.28 : 0.4, h: tool === "signature" ? 0.09 : 0.25, data: pending }, svg);
      return;
    }
    svg.setPointerCapture(e.pointerId);
    start = [x, y];
    if (tool === "draw") stroke = [[x, y]];
  });
  svg.addEventListener("pointermove", (e) => {
    if (!start) return;
    const [x, y] = point(e);
    paint(svg, src);
    const w = svg.clientWidth, h = svg.clientHeight;
    if (stroke) {
      stroke.push([x, y]);
      svg.append(el("polyline", { points: stroke.map((p) => `${p[0] * w},${p[1] * h}`).join(" "), fill: "none", stroke: $("color").value, "stroke-width": 1.6 * scale }));
    } else {
      svg.append(el("rect", { x: Math.min(x, start[0]) * w, y: Math.min(y, start[1]) * h, width: Math.abs(x - start[0]) * w, height: Math.abs(y - start[1]) * h, fill: "none", stroke: "#b08d45", "stroke-width": 2 }));
    }
  });
  svg.addEventListener("pointerup", (e) => {
    if (!start) return;
    const [x, y] = point(e);
    if (stroke) addMark(src, { type: "draw", points: stroke, color: $("color").value, x: 0, y: 0 }, svg);
    else if (Math.abs(x - start[0]) > 0.005 && Math.abs(y - start[1]) > 0.003)
      addMark(src, { type: tool, x: Math.min(x, start[0]), y: Math.min(y, start[1]), w: Math.abs(x - start[0]), h: Math.abs(y - start[1]) }, svg);
    else paint(svg, src);
    start = stroke = null;
  });
}

let renderRun = 0;
async function render() {
  const mine = ++renderRun;
  host.replaceChildren();
  for (const [i, item] of pages.entries()) {
    const page = await pdf.getPage(item.src + 1);
    if (mine !== renderRun) return;
    const vp = page.getViewport({ scale });
    const wrap = document.createElement("div");
    wrap.className = "pagewrap";
    const bar = document.createElement("div");
    bar.className = "pagebar";
    bar.append(`Page ${i + 1}${item.rotate ? ` (rotates ${item.rotate}° on save)` : ""}`);
    const button = (label, fn) => {
      const b = document.createElement("button");
      b.textContent = label;
      b.addEventListener("click", () => { fn(); touch(); render(); });
      bar.append(b);
    };
    if (i > 0) button("↑", () => pages.splice(i - 1, 2, pages[i], pages[i - 1]));
    if (i < pages.length - 1) button("↓", () => pages.splice(i, 2, pages[i + 1], pages[i]));
    button("Rotate", () => { item.rotate = (item.rotate + 90) % 360; });
    if (pages.length > 1) button("Delete", () => pages.splice(i, 1));
    const sheet = document.createElement("div");
    sheet.className = "sheet";
    const canvas = document.createElement("canvas");
    canvas.width = vp.width; canvas.height = vp.height;
    const svg = el("svg", { "data-w": vp.width, "data-h": vp.height });
    sheet.append(canvas, svg);
    wrap.append(bar, sheet);
    host.append(wrap, document.createElement("br"));
    await page.render({ canvasContext: canvas.getContext("2d"), canvas, viewport: vp }).promise;
    paint(svg, item.src);
    wire(svg, item.src);
  }
}

function choose(name) {
  tool = tool === name ? "" : name;
  document.querySelectorAll("[data-tool]").forEach((b) => b.classList.toggle("on", b.dataset.tool === tool));
}
document.querySelectorAll("[data-tool]").forEach((b) => b.addEventListener("click", () => {
  const name = b.dataset.tool;
  choose(name);
  if (tool === "signature") $("pad").showModal();
  if (tool === "image") $("imagefile").click();
}));

$("imagefile").addEventListener("change", (e) => {
  const file = e.target.files[0];
  if (!file) return;
  if (file.size > 3e6) { $("status").textContent = "Image must be under 3 MB"; return; }
  const reader = new FileReader();
  reader.onload = () => { pending = reader.result; $("status").textContent = "Click a page to place the image"; };
  reader.readAsDataURL(file);
  e.target.value = "";
});

const pad = $("pad").querySelector("canvas"), ink = pad.getContext("2d");
let signing = false;
const at = (e) => { const r = pad.getBoundingClientRect(); return [(e.clientX - r.left) * pad.width / r.width, (e.clientY - r.top) * pad.height / r.height]; };
pad.addEventListener("pointerdown", (e) => { signing = true; ink.lineWidth = 2.2; ink.lineCap = "round"; ink.beginPath(); ink.moveTo(...at(e)); });
pad.addEventListener("pointermove", (e) => { if (signing) { ink.lineTo(...at(e)); ink.stroke(); } });
addEventListener("pointerup", () => { signing = false; });
$("padclear").addEventListener("click", () => ink.clearRect(0, 0, pad.width, pad.height));
$("padcancel").addEventListener("click", () => { $("pad").close(); choose("signature"); });
$("padok").addEventListener("click", () => { pending = pad.toDataURL("image/png"); $("pad").close(); $("status").textContent = "Click a page to place the signature"; });

$("undo").addEventListener("click", () => {
  if (!history.length) return;
  annots[history.pop()].pop();
  touch();
  render();
});
$("zoomin").addEventListener("click", () => { scale = Math.min(3, scale + 0.2); render(); });
$("zoomout").addEventListener("click", () => { scale = Math.max(0.4, scale - 0.2); render(); });

$("save").addEventListener("click", async () => {
  if (Object.values(annots).flat().some((a) => a.type === "redact") &&
      !confirm("Redacted pages will be permanently flattened in the new version. Continue?")) return;
  $("save").disabled = true;
  $("status").textContent = "Saving…";
  try {
    const r = await fetch(`/pdf/${docId}/save`, {
      method: "POST", headers: { "Content-Type": "application/json", "X-CSRF": csrf },
      body: JSON.stringify({
        base: version, pages, annots,
        watermark: $("watermark").value.trim(),
        bates: $("bates").checked ? { prefix: $("bprefix").value, start: Number($("bstart").value) || 1 } : null,
        merge: [...$("merge").selectedOptions].map((o) => Number(o.value)),
      }),
    });
    const data = await r.json().catch(() => ({}));
    if (!r.ok) throw new Error(data.error || "Save failed");
    dirty = false;
    location.reload();
  } catch (err) {
    $("status").textContent = err.message;
    $("save").disabled = false;
  }
});
addEventListener("beforeunload", (e) => { if (dirty) e.preventDefault(); });

try {
  pdf = await pdfjs.getDocument({ url: `/pdf/${docId}/file`, isEvalSupported: false }).promise;
  pages = Array.from({ length: pdf.numPages }, (_, i) => ({ src: i, rotate: 0 }));
  await render();
} catch (err) {
  host.textContent = `Could not open this PDF: ${err.message}`;
}
