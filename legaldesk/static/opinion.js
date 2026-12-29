const editor = document.getElementById("editor");
const $ = (id) => document.getElementById(id);
const csrf = document.querySelector('meta[name="csrf"]').content;
let version = Number(editor.dataset.version);
let dirty = false, saving = false, edits = 0, saved = null;

const countWords = () => { $("words").textContent = `${(editor.innerText.match(/\S+/g) || []).length} words`; };
const changed = () => { dirty = true; edits++; $("status").textContent = "Unsaved changes"; countWords(); };
editor.addEventListener("input", changed);
countWords();
document.execCommand("defaultParagraphSeparator", false, "p");
document.execCommand("styleWithCSS", false, false);

document.addEventListener("selectionchange", () => {
  const s = getSelection();
  if (s.rangeCount && editor.contains(s.anchorNode)) saved = s.getRangeAt(0).cloneRange();
});
const restore = () => {
  editor.focus();
  if (saved) { getSelection().removeAllRanges(); getSelection().addRange(saved); }
};
const exec = (cmd, value) => { restore(); document.execCommand(cmd, false, value); changed(); };

document.querySelectorAll("[data-cmd]").forEach((b) => {
  b.addEventListener("mousedown", (e) => e.preventDefault());
  b.addEventListener("click", () => exec(b.dataset.cmd));
});
$("block").addEventListener("change", (e) => exec("formatBlock", `<${e.target.value}>`));
$("table").addEventListener("click", () => {
  const row = "<tr><td><br></td><td><br></td><td><br></td></tr>";
  exec("insertHTML", `<table><tbody>${row.repeat(3)}</tbody></table><p><br></p>`);
});

// Paste as plain text so foreign formatting and markup never enter the draft.
editor.addEventListener("paste", (e) => {
  e.preventDefault();
  document.execCommand("insertText", false, e.clipboardData.getData("text/plain"));
});
editor.addEventListener("drop", (e) => e.preventDefault());

async function post(url, body) {
  const r = await fetch(url, { method: "POST", headers: { "Content-Type": "application/json", "X-CSRF": csrf }, body: JSON.stringify(body) });
  const data = await r.json().catch(() => ({}));
  if (!r.ok) throw new Error(data.error || "Request failed. Check that you are still signed in.");
  return data;
}

async function save() {
  if (saving) return;
  saving = true;
  const at = edits;
  $("status").textContent = "Saving…";
  try {
    const d = await post(`/opinion/${editor.dataset.doc}/save`, { html: editor.innerHTML, base: version });
    version = d.version;
    dirty = edits !== at;
    $("status").textContent = dirty ? "Unsaved changes" : `Saved (v${version})`;
  } catch (err) { $("status").textContent = err.message; }
  saving = false;
}
$("save").addEventListener("click", save);
document.addEventListener("keydown", (e) => {
  if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === "s") { e.preventDefault(); save(); }
});
setInterval(() => { if (dirty) save(); }, 60000);
addEventListener("beforeunload", (e) => { if (dirty) e.preventDefault(); });

if ($("ask")) {
  let range = null, result = "";
  const hide = () => { $("result").hidden = $("decide").hidden = true; };
  $("ask").addEventListener("click", async () => {
    if (!saved || saved.collapsed) { $("status").textContent = "Select some text first"; return; }
    range = saved.cloneRange();
    const text = range.toString();
    $("ask").disabled = true; hide(); $("status").textContent = "Asking the assistant…";
    try {
      result = (await post(`/opinion/${editor.dataset.doc}/ai`, { task: $("task").value, instruction: $("instruction").value, text })).result;
      $("result").textContent = result;
      $("result").hidden = $("decide").hidden = false;
      $("status").textContent = "Review the suggestion";
    } catch (err) { $("status").textContent = err.message; }
    $("ask").disabled = false;
  });
  $("apply").addEventListener("click", () => {
    saved = range;
    const escape = (s) => s.replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;");
    exec("insertHTML", result.split(/\n+/).map(escape).join("<br>"));
    hide();
  });
  $("reject").addEventListener("click", hide);
}
