// §17.2199 — actions the OPEN view offers to the Ctrl/Cmd-K palette. The palette is mounted once for the
// whole app and knows only pages and jobs; a view that has actions of its own (the walkthrough's ⋯ More
// menu, which hid park / add a step) registers them while it is mounted and removes them when it unmounts,
// so the palette never offers an action for a view that is not on screen. No DOM here — node-testable.
const registry = new Map();
let seq = 0;

// `actions`: [{ label, hint?, run }]. Returns the unregister function — call it from the view's cleanup.
export function registerPaletteActions(actions) {
  const id = ++seq;
  registry.set(id, (actions || []).filter((a) => a && a.label && typeof a.run === "function"));
  return () => { registry.delete(id); };
}

// Every registered action, newest view last.
export function paletteActions() {
  return [...registry.values()].flat();
}
