// Shared classic script. Both windows run sandboxed from file://, including offline.
const Studio = (() => {
  const paths = {
    arrow: "M4 12h16m-7-7 7 7-7 7",
    up: "M12 20V4m-7 7 7-7 7 7",
    back: "M20 12H4m7 7-7-7 7-7",
    enter: "M20 5v9H4m5-5-5 5 5 5",
    out: "M5 19 19 5M7 5h12v12",
    down: "m6 9 6 6 6-6",
    hide: "M3 18v2h18v-2M12 3v12m-5-5 5 5 5-5",
    x: "m6 6 12 12M6 18 18 6",
    plus: "M12 4v16M4 12h16",
    check: "m4 12 5 5L20 6",
    verified: "m12 2 8 3v6c0 5-4 9-8 11-4-2-8-6-8-11V5zm-4 9 3 3 5-5",
    stop: "M5 5h14v14H5z",
    warn: "M10.5 4a1.7 1.7 0 0 1 3 0l8 14a1.65 1.65 0 0 1-1.5 2.5H4A1.65 1.65 0 0 1 2.5 18zM12 9v4m0 3v.25",
    info: "M12 21a9 9 0 1 0 0-18 9 9 0 0 0 0 18M12 11v5m0-9v.4",
    debug: "M7 12a5 5 0 0 1 10 0v3a5 5 0 0 1-10 0zm5 0v8M8 3l2.5 4M16 3l-2.5 4M7 13H2m15 0h5M7 10 3 7m14 3 4-3M7.5 17 4 20m12.5-3 3.5 3",
    explain: "M12 6C9 4 6 4 2 4v15c4 0 7 0 10 2 3-2 6-2 10-2V4c-4 0-7 0-10 2zm0 0v15",
    review: "M5 4h14a1 1 0 0 1 1 1v14a1 1 0 0 1-1 1H5a1 1 0 0 1-1-1V5a1 1 0 0 1 1-1Zm3 8 3 3 5-6",
    chat: "M21 14a4 4 0 0 1-4 4H9l-6 4V8a4 4 0 0 1 4-4h10a4 4 0 0 1 4 4ZM8 9h8m-8 4h5",
    settings: "M9 4V2h6v2l2.5 1.5 2-.8 2.7 4.7-1.8 1V14l1.8 1-2.7 4.5-2-.9L15 20v2H9v-2l-2.5-1.4-2 .9L1.8 15l1.8-1v-3.6l-1.8-1 2.7-4.7 2 .8ZM12 15.5a3.5 3.5 0 1 0 0-7 3.5 3.5 0 1 0 0 7Z",
    history: "M3 11a9 9 0 1 1 2 7M3 5v6h6m3-4v5l3 2",
    panel: "M4 4h16a1 1 0 0 1 1 1v14a1 1 0 0 1-1 1H4a1 1 0 0 1-1-1V5a1 1 0 0 1 1-1ZM9 4v16",
    search: "M17 10a7 7 0 1 1-14 0 7 7 0 1 1 14 0Zm-2 5 6 6",
    trash: "M3 6h18M9 6V3h6v3m3 0-1 15H7L6 6m4 4v7m4-7v7",
    save: "M12 2v13m-5-5 5 5 5-5M4 15v5h16v-5",
    copy: "M9 9h11v12H9zM15 6V3H4v12h2",
    code: "m7 6-6 6 6 6m10-12 6 6-6 6m-3-15-4 18",
    folder: "M2 5a1 1 0 0 1 1-1h6l2 3h10a1 1 0 0 1 1 1v11H2zm0 5h20",
    camera: "M2 7h5l2-3h6l2 3h5v13H2zM16 13a4 4 0 1 1-8 0 4 4 0 1 1 8 0Z",
    file: "M5 2h9l5 5v15H5zm9 0v5h5M9 12h6m-6 4h4",
    diff: "M3 5h7v14H3zM14 5h7v14h-7z",
    sun: "M17 12a5 5 0 1 1-10 0 5 5 0 0 1 10 0ZM12 1v2m0 18v2M1 12h2m18 0h2M4 4l1.5 1.5m13 13L20 20M4 20l1.5-1.5m13-13L20 4",
    moon: "M20.8 14.4A9 9 0 0 1 9.6 3.2a9 9 0 1 0 11.2 11.2Z",
    refresh: "M20 10a8 8 0 0 0-14-4L3 9m0-6v6h6m-5 5a8 8 0 0 0 14 4l3-3m0 6v-6h-6",
  };
  const ns = "http://www.w3.org/2000/svg";
  function svg(viewBox: string, className: string): SVGSVGElement {
    const node = document.createElementNS(ns, "svg");
    node.setAttribute("viewBox", viewBox);
    node.setAttribute("aria-hidden", "true");
    node.classList.add(className);
    return node;
  }
  function stroke(parent: SVGSVGElement, d: string): void {
    const path = document.createElementNS(ns, "path");
    path.setAttribute("d", d);
    parent.append(path);
  }
  function icon(name: keyof typeof paths): SVGSVGElement {
    const node = svg("0 0 24 24", "icon");
    stroke(node, paths[name]);
    return node;
  }

  // A single line folded through a bank of offset probes. Keep the drawing
  // static so it can never be mistaken for streamed activity or a progress bar.
  function signal(): SVGSVGElement {
    const wave = svg("0 0 256 104", "signal");
    wave.setAttribute("preserveAspectRatio", "none");
    for (let i = 0; i < 21; i++) {
      const x = 88 + i * 3.9;
      const y = 15 + i * 3.7;
      stroke(wave, `M-8 ${42 + i * 2} C${x - 62} ${42 + i * 2},${x - 40} ${y},${x} ${y}
        S${x + 36} ${89 - i * 4},${x + 79} ${89 - i * 4} S256 53,278 52`);
    }
    return wave;
  }

  const motion = matchMedia("(prefers-reduced-motion: reduce)");
  const scheme = matchMedia("(prefers-color-scheme: dark)");
  const doc = document.documentElement;
  const key = "trace.appearance";
  function theme(): void {
    let saved = "";
    try { saved = localStorage.getItem(key) || ""; } catch { /* session only */ }
    doc.dataset.theme = ["dark", "light"].includes(saved) ? saved : (scheme.matches ? "dark" : "light");
  }
  function switchTheme(): void {
    const next = doc.dataset.theme === "dark" ? "light" : "dark";
    doc.dataset.theme = next;
    try { localStorage.setItem(key, next); } catch { /* session only */ }
  }
  theme();
  scheme.addEventListener("change", theme);
  window.addEventListener("storage", (e) => { if (e.key === key) theme(); });
  motion.addEventListener("change", () => {
    if (!motion.matches) return;
    for (const anim of document.getAnimations()) {
      if (anim.effect?.getComputedTiming().endTime === Infinity) anim.cancel();
      else anim.finish();
    }
  });
  function decorate(): void {
    document.querySelectorAll<HTMLElement>("[data-icon]").forEach((node) => {
      node.prepend(icon(node.dataset.icon as keyof typeof paths));
    });
    document.querySelectorAll("[data-signal]").forEach((node) => node.append(signal()));
  }
  document.addEventListener("DOMContentLoaded", decorate, { once: true });
  return { icon, signal, motion, switchTheme };
})();
