// A minimal DOM for node --test (no jsdom: the SPA has zero runtime deps).
// Enough of Element for util.el()/mount() and the views' own wiring:
// attributes, children, text, classList, events, isConnected, and a
// tag/class/attribute querySelector. Install with installFakeDom().

class FakeClassList {
  constructor(node) { this.node = node; }
  _get() { return String(this.node.className || "").split(/\s+/).filter(Boolean); }
  _set(a) { this.node.className = a.join(" "); }
  add(...c) { const a = this._get(); for (const x of c) if (!a.includes(x)) a.push(x); this._set(a); }
  remove(...c) { this._set(this._get().filter((x) => !c.includes(x))); }
  contains(c) { return this._get().includes(c); }
  toggle(c, force) {
    const has = this.contains(c);
    const want = force === undefined ? !has : !!force;
    if (want && !has) this.add(c); else if (!want && has) this.remove(c);
    return want;
  }
}

export class FakeNode {
  constructor(tag, doc) {
    this.tagName = String(tag).toUpperCase();
    this.nodeType = tag === "#text" ? 3 : 1;
    this.ownerDocument = doc;
    this.parentNode = null;
    this.childNodes = [];
    this.attributes = new Map();
    this.className = "";
    this.dataset = {};
    this.style = {};
    this.classList = new FakeClassList(this);
    this._listeners = new Map();
    this._text = "";
    this.value = "";
    this.disabled = false;
    this.hidden = false;
    this.checked = false;
  }
  get children() { return this.childNodes.filter((c) => c.nodeType === 1); }
  get id() { return this.attributes.get("id") || ""; }
  set id(v) { this.attributes.set("id", String(v)); }
  get isConnected() {
    let n = this;
    while (n) { if (n === this.ownerDocument.body) return true; n = n.parentNode; }
    return false;
  }
  setAttribute(k, v) { this.attributes.set(k, String(v)); if (k === "class") this.className = String(v); }
  getAttribute(k) { return k === "class" ? this.className : (this.attributes.has(k) ? this.attributes.get(k) : null); }
  hasAttribute(k) { return this.attributes.has(k); }
  removeAttribute(k) { this.attributes.delete(k); }
  _adopt(c) {
    if (c == null) return null;
    if (!(c instanceof FakeNode)) c = this.ownerDocument.createTextNode(String(c));
    if (c.parentNode) c.parentNode.removeChild(c);
    c.parentNode = this;
    return c;
  }
  append(...cs) { for (const c of cs) { const n = this._adopt(c); if (n) this.childNodes.push(n); } }
  appendChild(c) { this.append(c); return c; }
  prepend(...cs) { const ns = cs.map((c) => this._adopt(c)).filter(Boolean); this.childNodes.unshift(...ns); }
  insertBefore(c, ref) {
    const n = this._adopt(c);
    const i = ref ? this.childNodes.indexOf(ref) : -1;
    if (i < 0) this.childNodes.push(n); else this.childNodes.splice(i, 0, n);
    return c;
  }
  removeChild(c) { const i = this.childNodes.indexOf(c); if (i >= 0) this.childNodes.splice(i, 1); c.parentNode = null; return c; }
  remove() { if (this.parentNode) this.parentNode.removeChild(this); }
  replaceChildren(...cs) { for (const c of this.childNodes) c.parentNode = null; this.childNodes = []; this._html = null; this.append(...cs); }
  replaceWith(n) { const p = this.parentNode; if (!p) return; const i = p.childNodes.indexOf(this); p._adopt(n); p.childNodes.splice(i, 1, n); this.parentNode = null; }
  contains(n) { while (n) { if (n === this) return true; n = n.parentNode; } return false; }
  get firstChild() { return this.childNodes[0] || null; }
  get lastChild() { return this.childNodes[this.childNodes.length - 1] || null; }
  get textContent() {
    if (this.nodeType === 3) return this._text;
    const html = this._html ? this._html.replace(/<[^>]*>/g, "").replace(/&lt;/g, "<").replace(/&gt;/g, ">").replace(/&#39;/g, "'").replace(/&quot;/g, "\"").replace(/&amp;/g, "&") : "";
    return html + this.childNodes.map((c) => c.textContent).join("");
  }
  set textContent(v) { if (this.nodeType === 3) this._text = String(v); else this.replaceChildren(this.ownerDocument.createTextNode(String(v ?? ""))); }
  get innerHTML() { return this._html ?? this.textContent; }
  set innerHTML(v) { this.replaceChildren(); this._html = String(v); }
  addEventListener(t, fn) { if (!this._listeners.has(t)) this._listeners.set(t, []); this._listeners.get(t).push(fn); }
  removeEventListener(t, fn) { const a = this._listeners.get(t) || []; const i = a.indexOf(fn); if (i >= 0) a.splice(i, 1); }
  dispatchEvent(ev) { ev.target = ev.target || this; for (const fn of [...(this._listeners.get(ev.type) || [])]) fn(ev); return !ev.defaultPrevented; }
  click() { if (!this.disabled) this.dispatchEvent({ type: "click", preventDefault() {}, stopPropagation() {} }); }
  focus() { this.ownerDocument.activeElement = this; }
  blur() {}
  scrollIntoView() {}
  closest() { return null; }
  showModal() { this.open = true; }
  close() { this.open = false; }
  _all() { const out = []; const walk = (n) => { for (const c of n.children) { out.push(c); walk(c); } }; walk(this); return out; }
  _matches(sel) {
    // tag, .class, [attr], [attr="v"], tag.class — one simple selector
    const m = /^([a-zA-Z0-9]*)((?:\.[\w-]+)*)(?:\[([\w-]+)(?:="([^"]*)")?\])?$/.exec(sel.trim());
    if (!m) return false;
    const [, tag, classes, attr, val] = m;
    if (tag && this.tagName !== tag.toUpperCase()) return false;
    for (const c of classes.split(".").filter(Boolean)) if (!this.classList.contains(c)) return false;
    if (attr) { const v = this.getAttribute(attr); if (v == null) return false; if (val != null && v !== val) return false; }
    return true;
  }
  querySelectorAll(sel) { return this._all().filter((n) => sel.split(",").some((s) => n._matches(s))); }
  querySelector(sel) { return this.querySelectorAll(sel)[0] || null; }
}

export function installFakeDom() {
  const doc = {
    activeElement: null,
    createElement: (t) => new FakeNode(t, doc),
    createTextNode: (s) => { const n = new FakeNode("#text", doc); n._text = String(s); return n; },
    createDocumentFragment: () => new FakeNode("#fragment", doc),
    addEventListener() {}, removeEventListener() {},
    querySelector: (s) => doc.body.querySelector(s),
    querySelectorAll: (s) => doc.body.querySelectorAll(s),
    getElementById: (id) => doc.body._all().find((n) => n.id === id) || null,
    getSelection: () => ({ rangeCount: 0, isCollapsed: true, toString: () => "" }),
    contains: (n) => doc.body.contains(n),
  };
  doc.body = new FakeNode("body", doc);
  doc.documentElement = new FakeNode("html", doc);
  globalThis.document = doc;
  if (!globalThis.localStorage) {
    globalThis.localStorage = { _m: new Map(), getItem(k) { return this._m.get(k) ?? null; }, setItem(k, v) { this._m.set(k, v); }, removeItem(k) { this._m.delete(k); } };
  }
  if (!globalThis.window) {
    globalThis.window = { location: { hash: "" }, addEventListener() {}, removeEventListener() {}, dispatchEvent() {}, matchMedia: () => ({ matches: false, addEventListener() {} }) };
  }
  return doc;
}
