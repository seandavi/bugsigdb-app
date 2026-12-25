// Runs app.js on a stand-in for the page and types into the search box.
// stdin: what /api/search answered. stdout: the text of each line of suggestions, as JSON. See test_readers.py.
const fs = require("node:fs");

class Element {
  constructor() { this.parts = []; this.on = {}; }
  append(...parts) { this.parts.push(...parts); }
  replaceChildren(...parts) { this.parts = parts; }
  after(list) { this.list = list; }
  addEventListener(name, f) { this.on[name] = f; }
  setAttribute() {}
  set textContent(text) { this.parts = [text]; }
  get textContent() { return this.parts.map((p) => p.textContent ?? p).join(" ").replace(/\s+/g, " "); }
}
const input = Object.assign(new Element(), { id: "q", value: "typed" });
globalThis.document = {
  createElement: () => new Element(),
  querySelectorAll: (selector) => (selector === "[data-suggest]" ? [input] : []),
};
const answer = JSON.parse(fs.readFileSync(0, "utf8"));
globalThis.fetch = async () => ({ ok: true, json: async () => answer });
new Function(fs.readFileSync(process.argv[2], "utf8"))();
input.on.input();
setTimeout(() => console.log(JSON.stringify(input.list.parts.map((li) => li.textContent))), 300);
