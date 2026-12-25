// Curation forms. Progressive enhancement only: every page works without this file, by posting its form.
// The server always answers with a whole page; this file puts it in place, so nothing typed is lost on the way.

const el = (tag, cls, text) => { const e = document.createElement(tag); if (cls) e.className = cls; if (text != null) e.textContent = text; return e; };
const ITALIC = ["genus", "species", "strain"];
const body = (form) => new URLSearchParams(new FormData(form));

// --- pick terms as you type ---
// Down and Up move, Enter takes the marked one, Escape closes. Picked ones are ticked boxes above the input. Only a
// label or synonym that is just what was typed is marked from the start: the others are suggestions.
function picker(root) {
  const input = root.querySelector(".combo input");
  const picked = root.querySelector(".picked");
  const kind = root.dataset.kind;
  const known = input.list && [...input.list.options].map((o) => ({ value: o.value, label: o.value, n: Number(o.dataset.n) }));
  input.removeAttribute("list");
  const list = el("ul", "suggest");
  list.id = input.id + "-list";
  list.setAttribute("role", "listbox");
  list.hidden = true;
  const said = el("span", "sr-only");
  said.setAttribute("role", "status");
  const problem = el("p", "help");
  input.after(list, said);
  root.append(problem);
  for (const [k, v] of Object.entries({ role: "combobox", "aria-controls": list.id, "aria-expanded": "false", "aria-autocomplete": "list" })) input.setAttribute(k, v);
  let options = [], active = -1, timer, seq = 0;

  const close = () => { list.hidden = true; active = -1; input.setAttribute("aria-expanded", "false"); input.removeAttribute("aria-activedescendant"); };
  const mark = (i) => {
    active = i;
    [...list.children].forEach((li, j) => li.setAttribute("aria-selected", String(j === i)));
    if (i >= 0) { input.setAttribute("aria-activedescendant", list.children[i].id); list.children[i].scrollIntoView({ block: "nearest" }); }
  };
  const take = (o) => {
    if (input.disabled) return;
    if ("single" in root.dataset) picked.replaceChildren();
    const id = (v) => v.startsWith("keep|") ? v : v.split("|")[0];
    const same = [...picked.querySelectorAll("input")].find((x) => id(x.value) === id(o.value) && !x.value.startsWith("|"));
    if (same) same.checked = true;
    else {
      const box = el("input");
      Object.assign(box, { type: "checkbox", name: root.dataset.picker, value: o.value, checked: true });
      const label = el("label"), li = el("li");
      label.append(box, " ", el("span", ITALIC.includes(o.note) ? "tax it" : "", o.label), " ", el("small", "", [o.note, o.apart].filter(Boolean).join(", ")));
      li.append(label);
      picked.append(li);
    }
    root.querySelector(".ask")?.remove();
    input.value = "";
    input.dispatchEvent(new Event("input", { bubbles: true }));
    close();
    said.textContent = (same ? "Already there: " : "Added: ") + o.label;
  };
  const show = (found, q) => {
    const none = !found.length;
    // what separates taxa can't be in the name of one
    if (kind === "taxon" && q && !/^[0-9]+$|[,;|]/.test(q)) found = [...found, { value: `keep|${q}`, label: q, note: "keep it as written, without an NCBI ID" }];
    options = found;
    list.replaceChildren(...found.map((o, i) => {
      const li = el("li");
      li.id = `${list.id}-${i}`;
      li.setAttribute("role", "option");
      const name = el("span", "lbl");
      name.append(el("span", ITALIC.includes(o.note) ? "it" : "", o.label));
      if (o.matched) name.append(el("small", "", " also called " + o.matched));
      if (o.definition) name.append(el("small", "what", o.definition));
      li.append(name, " ", el("span", "n", [o.note, o.apart, o.n ? `${o.n.toLocaleString()} use${o.n === 1 ? "" : "s"}` : ""].filter(Boolean).join(" · ")));
      li.addEventListener("mousedown", (e) => { e.preventDefault(); take(o); });
      return li;
    }));
    list.hidden = !found.length;
    input.setAttribute("aria-expanded", String(!!found.length));
    problem.textContent = !none || !q ? "" : `Nothing found for “${q}”. Try fewer letters or another name.`;
    said.textContent = found.length ? `${found.length} to choose from` : "";
    list.scrollIntoView({ block: "nearest" });  // above the save bar, see app.css
    mark(q ? found.findIndex((o) => o.exact) : -1);
  };
  const search = async () => {
    clearTimeout(timer);
    const q = input.value.trim(), mine = ++seq;
    if (known) {
      const low = q.toLowerCase(), hits = known.filter((o) => o.label.toLowerCase().includes(low))
        .map((o) => ({ ...o, exact: o.label.toLowerCase() === low }));
      hits.sort((a, b) => b.exact - a.exact || b.label.toLowerCase().startsWith(low) - a.label.toLowerCase().startsWith(low));
      if (q && !known.some((o) => o.label.toLowerCase() === low)) hits.splice(20, Infinity, { value: q, label: q, note: "not in BugSigDB’s list: add it anyway" });
      return show(hits.slice(0, 21), q);
    }
    if (q.length < 2) { problem.textContent = ""; return close(); }
    problem.textContent = "Searching…";
    try {
      const res = await fetch("/curate/find?" + new URLSearchParams({ kind, q }));
      if (!res.ok || res.redirected) throw new Error(res.status);
      const found = await res.json();
      if (mine === seq && document.activeElement === input) show(found, q);
    } catch {
      if (mine === seq) problem.textContent = "The search did not work or took too long. Try again, or keep what you typed: saving looks it up too.";
    }
  };
  input.addEventListener("input", () => {
    clearTimeout(timer);
    seq++;
    close();  // what it offers is for the text before
    if (known) search(); else if (input.value) timer = setTimeout(search, 150); else { problem.textContent = ""; close(); }
  });
  input.addEventListener("focus", () => { if (known && !input.value) search(); });
  input.addEventListener("click", () => { if (known && list.hidden) search(); });
  input.addEventListener("blur", close);
  input.addEventListener("keydown", (e) => {
    if (e.key === "ArrowDown" || e.key === "ArrowUp") {
      e.preventDefault();
      if (list.hidden) search(); else mark(Math.max(0, Math.min(active + (e.key === "ArrowDown" ? 1 : -1), options.length - 1)));
    } else if (e.key === "Enter") {  // never saves from here: half a name is not a choice
      e.preventDefault();
      if (!list.hidden && active >= 0) take(options[active]); else if (input.value) search();
    } else if (e.key === "Escape" && !list.hidden) { e.preventDefault(); close(); }
  });
}

// --- keep what was typed until it is saved ---
let dirty = false;
// whose it is, the page it is for (`next` in the form that offers to go on as someone else), and for a new study which paper
const backupKey = ({ elements: e, attributes: a }) => ["curate", e.person?.value, e.next?.value || a.action.value, e.paper?.value].join(" ");
const content = (form) => { const b = body(form); b.delete("version"); b.delete("last_event"); return b.toString(); };
const store = {
  get(k) { try { return JSON.parse(localStorage.getItem(k)); } catch { return null; } },
  set(k, v) { try { v ? localStorage.setItem(k, JSON.stringify(v)) : localStorage.removeItem(k); } catch { /* full or blocked: the page still warns before leaving */ } },
};

// not while it is locked: its fields have no values then
function backup(form) {
  if (form.isConnected && !form.dataset.sending) store.set(backupKey(form), { at: Date.now(), version: form.elements.version?.value, content: content(form) });
}

function keep(form) {
  const key = backupKey(form), old = store.get(key);
  const save = () => backup(form);
  if (dirty) save();  // the same form again, not saved: the answer to a question, or a refusal
  else if (old && old.content !== content(form)) {
    const bar = el("div", "notice warn"), yes = el("button", "btn", "Bring it back"), no = el("button", "btn", "Throw it away");
    yes.type = no.type = "button";
    bar.setAttribute("role", "status");
    bar.append(el("p", "", `You typed something here on ${new Date(old.at).toLocaleString()} that was not saved.`), yes, " ", no);
    no.addEventListener("click", () => { store.set(key, null); bar.remove(); });
    yes.addEventListener("click", () => {
      if (form.dataset.keep === "text") { form.elements.comment.value = new URLSearchParams(old.content).get("comment"); bar.remove(); dirty = true; return; }
      const b = new URLSearchParams(old.content);
      if (old.version) b.set("version", old.version);
      b.append("do", "restore");
      send(form, b);
    });
    (form.querySelector(".page-title") || form.firstElementChild).after(bar);
  } else store.set(key, null);
  let timer;
  const changed = (e) => {
    if (e.target.type === "hidden") return;
    dirty = true;
    say(form, "Not saved yet");
    outdated(form, e.target.closest(".field"));
    clearTimeout(timer);
    timer = setTimeout(save, 400);
  };
  form.addEventListener("input", changed);
  form.addEventListener("change", changed);
}
// What the checks said about a field is about what it had before; saving checks it again.
function outdated(form, field) {
  if (!field) return;
  for (const c of field.querySelectorAll(".choice")) c.classList.toggle("open", !!c.querySelector('[value^="|"]:checked'));  // "Decide later"
  const open = field.querySelectorAll(".choice.open"), tally = field.querySelector(".tally.open");
  if (tally && open.length) {
    tally.querySelector("b").textContent = `${open.length} still need${open.length === 1 ? "s" : ""} your choice.`;
    tally.querySelector("a").hash = open[0].id;
  } else if (tally) { tally.textContent = "You have chosen for every name."; tally.classList.remove("open"); }
  if (open.length || !field.querySelector(".finding")) return;
  field.querySelectorAll(".finding").forEach((f) => f.remove());
  field.classList.remove("has-error");
  const all = form.querySelector("[data-found]");
  if (all) all.textContent = "What you change is checked again when you save.";
}
addEventListener("beforeunload", (e) => { if (dirty) e.preventDefault(); });

// --- send forms ---
const say = (form, text) => { const s = form.querySelector("[data-status]"); if (s) s.textContent = text; };

// The form is locked meanwhile, since the answer replaces it; without an answer it is as it was.
async function send(form, data, busy = "Working…") {
  if (form.dataset.sending) return;
  const restoring = data.get("do") === "restore";  // what is typed is in the backup, not yet in the form
  if (dirty && !restoring && "keep" in form.dataset) backup(form);
  // a comment is all this form has: while it is on its way there is nothing to stay for, and the copy above has it
  const typed = dirty;
  if (form.dataset.keep === "text") dirty = false;
  const key = backupKey(form), focused = document.activeElement, locked = [...form.elements].filter((x) => !x.disabled);
  form.dataset.sending = "1";
  form.setAttribute("aria-busy", "true");
  for (const x of locked) x.disabled = true;
  say(form, busy);
  const stop = new AbortController(), timer = setTimeout(() => stop.abort(), 60000);
  let res, html;
  try {
    res = await fetch(form.getAttribute("action"), { method: "POST", body: data, signal: stop.signal });
    html = await res.text();
  } catch {
    return say(form, stop.signal.aborted ? "No answer after a minute. What you typed is still here: try again."
      : "No connection. Nothing you typed is lost: try again when you are back online.");
  } finally {
    dirty = typed;
    clearTimeout(timer);
    delete form.dataset.sending;
    form.removeAttribute("aria-busy");
    for (const x of locked) x.disabled = false;
    focused?.focus({ preventScroll: true });
  }
  if (!res.headers.get("content-type")?.startsWith("text/html")) {
    let why = "Something went wrong on the server. What you typed is still here: try again.";
    try { why = JSON.parse(html).detail || why; } catch { /* not for people */ }
    return say(form, why);
  }
  const page = new DOMParser().parseFromString(html, "text/html");
  // done if the answer is another page; going on as someone else is a redirect too, but it can lead to the same form
  const done = res.redirected && ![...page.querySelectorAll("[data-keep]")].some((f) => backupKey(f) === key);
  if (done) store.set(key, null);
  if (done || res.redirected && !form.elements.next) dirty = false;
  if (restoring) dirty = true;
  document.title = page.title;
  document.querySelector("main").replaceWith(page.querySelector("main"));
  if (done) { history.pushState(null, "", res.url); here = address(); }
  start();
  const first = document.querySelector("main [data-focus]");
  if (first) { first.focus({ preventScroll: true }); first.scrollIntoView({ block: "center" }); } else scrollTo(0, 0);
}
// a link to a place on this page (`#...`) comes here too, and must leave the form alone
const address = () => location.pathname + location.search;
let here = address();
addEventListener("popstate", () => { if (address() !== here) location.reload(); });

document.addEventListener("submit", (e) => {
  const form = e.target, button = e.submitter;
  if (!form.closest(".curate") || form.matches(".people")) return;
  const busy = button?.dataset.busy || form.dataset.busy;
  if (form.method !== "post") return say(form, busy);
  e.preventDefault();
  const data = body(form);
  if (button?.name) data.append(button.name, button.value);
  send(form, data, busy || (button?.value === "save" ? "Saving…" : "Working…"));
});

function start() {
  document.querySelectorAll("[data-picker]").forEach(picker);
  document.querySelectorAll("[data-keep]").forEach(keep);
  // directions are always written with the names of the groups, also while those are being typed
  for (const i of [0, 1]) {
    const name = document.getElementById("f-group" + i);
    name?.addEventListener("input", () => document.querySelectorAll(`[data-group="${i}"]`).forEach((s) => { s.textContent = name.value.trim() || "group " + i; }));
  }
}
start();
