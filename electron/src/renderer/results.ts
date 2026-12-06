// Results console: a tabbed dev-tool workspace (Answer / Code & Diff /
// Evidence) built from the backend InvestigationStatus. Incomplete states
// render as honest banners with a skeleton shimmer. Findings split into
// verified locations vs unverified hypotheses. Nothing is ever synthesized:
// missing excerpts/diffs render as missing.
// Import-free on purpose (see results-types.d.ts): RendererFinding /
// RendererStatus are renderer-owned structural copies of the contract.

const root = document.querySelector("#root") as HTMLElement;
let activeInvestigation = "";
let followUpBusy = false;
let mount: HTMLElement = root;
let activeTab = "answer";

function appHeader(status: RendererStatus): HTMLElement {
  const header = el("header", "app-header");
  header.setAttribute("data-section", "header");
  const brand = el("div", "brand");
  // Provenance: WHEN was this verdict issued. The contract stores seconds;
  // a stray ms value is clamped instead of rendering a year-50000 date.
  let stamp = "";
  const tsRaw = status.report?.created_at;
  const ts = typeof tsRaw === "number"
    ? (tsRaw > 1e12 ? tsRaw : tsRaw * 1000) : NaN;
  if (status.status === "done" && Number.isFinite(ts)) {
    const d = new Date(ts);
    stamp = ` · Diagnosed ${d.toLocaleString()}`;
  }
  const sub = el("span", "brand-sub", (status.investigation_id || "") + stamp);
  if (Number.isFinite(ts)) sub.title = `Issued ${new Date(ts).toISOString()} (UTC)`;
  brand.append(el("span", "brand-mark", "✦"), el("span", "brand-name", "Trace"), sub);
  const state = status.status === "done" ? "Ready" : status.status === "running" ? "Working" : "Needs attention";
  const mode = modeTitle(status.investigation_type);
  const side = el("div", "header-side");
  side.append(el("span", `state-pill ${status.status}`, state),
    el("span", `state-pill mode-${String(status.investigation_type || "debug")}`, mode),
    // File-level counterpart of the trust surface's Copy buttons: the export
    // is the same honest mirror (verified/unverified separated, locations
    // kept), and never writes without the OS save dialog.
    saveReportButton(status));
  header.append(brand, side);
  return header;
}

function saveReportButton(status: RendererStatus): HTMLButtonElement {
  const b = el("button", "open-btn save-btn", "Save report") as HTMLButtonElement;
  b.setAttribute("aria-label", "Save the report as a Markdown file");
  b.disabled = status.status === "running";
  b.addEventListener("click", async () => {
    const back = "Save report";
    b.disabled = true;
    try {
      const res = await window.trace.saveReport(status);
      if (res && res.ok) {
        b.textContent = "Saved";
        setTimeout(() => { b.textContent = back; }, 1600);
      } else if (res && res.reason === "canceled") {
        b.textContent = back;
      } else {
        const err = res && res.error;
        b.textContent = "Could not save";
        console.log("save-report failed: " + (err || (res && res.reason) || "unknown"));
        setTimeout(() => { b.textContent = back; }, 2400);
      }
    } catch {
      b.textContent = "Could not save";
      setTimeout(() => { b.textContent = back; }, 2400);
    }
    b.disabled = status.status === "running";
  });
  return b;
}

function historyBar(): HTMLElement {
  const bar = el("section", "history-bar");
  const head = el("div", "history-head");
  head.appendChild(el("span", "history-title", "Past investigations"));
  const search = el("input", "history-search") as HTMLInputElement;
  search.placeholder = "Search…"; search.type = "search";
  search.setAttribute("aria-label", "Search past investigations");
  // Deleting is destructive, so "Clear all" is a two-step control: the first
  // click arms it, the second within a few seconds performs the clear.
  const clear = el("button", "history-clear", "Clear all") as HTMLButtonElement;
  clear.title = "Delete every saved investigation";
  const resetClear = (): void => {
    clearArmed = false;
    clear.disabled = false;
    clear.classList.remove("armed");
    clear.textContent = "Clear all";
  };
  let clearArmed = false;
  let clearTimer: ReturnType<typeof setTimeout> | null = null;
  clear.addEventListener("click", async (ev) => {
    ev.stopPropagation();
    if (!clearArmed) {
      clearArmed = true;
      clear.classList.add("armed");
      clear.textContent = "Confirm clear";
      if (clearTimer !== null) clearTimeout(clearTimer);
      clearTimer = setTimeout(resetClear, 4000);
      return;
    }
    if (clearTimer !== null) clearTimeout(clearTimer);
    clearArmed = false;
    clear.disabled = true;
    clear.textContent = "Clearing…";
    const res = await window.trace.clearHistory().catch(() => null);
    if (!res || res.ok !== true) {
      clear.textContent = "Clear failed";
      setTimeout(resetClear, 2400);
      return;
    }
    clear.textContent = "Cleared";
    setTimeout(resetClear, 1400);
    void refresh();
  });
  const tools = el("div", "history-tools");
  tools.append(search, clear);
  head.appendChild(tools); bar.appendChild(head);
  const list = el("div", "history-list");
  // Out-of-order guard: every refresh gets a token; stale responses are
  // dropped instead of overwriting a newer view.
  let searchToken = 0;
  let searchTimer: ReturnType<typeof setTimeout> | null = null;
  // How many entries the current window shows. The backend journal can hold
  // more than the initial view ("show older" widens the window; the search
  // depth grows with it). A page exactly filling the window keeps the
  // affordance; a short page means everything is visible and it disappears.
  let visible = 50;
  const refresh = async (): Promise<void> => {
    const token = ++searchToken;
    list.replaceChildren(el("span", "muted", "Loading history…"));
    const entries = await window.trace.history(search.value, visible).catch(() => null);
    if (token !== searchToken) return;
    list.replaceChildren();
    // null (backend down) and [] (nothing recorded) are different states —
    // never render an outage as "no past investigations".
    if (!entries) { list.appendChild(el("span", "muted", "History unavailable.")); return; }
    if (!entries.length) { list.appendChild(el("span", "muted", "No past investigations yet.")); return; }
    for (const item of entries) {
      if (!item || typeof item !== "object") continue;
      const o = item as Record<string, unknown>;
      const id = asString(o.investigation_id);
      if (!id) continue;
      const card = el("div", "history-card");
      const button = el("button", "history-item") as HTMLButtonElement;
      const summary = asString(o.summary).trim() ? asString(o.summary) : "Investigation";
      // Contract timestamps are seconds; clamp a stray ms value instead of
      // rendering a year-50000 date. The mode is part of the entry's identity.
      const ts = typeof o.created_at === "number"
        ? (o.created_at > 1e12 ? o.created_at : o.created_at * 1000)
        : NaN;
      const date = Number.isFinite(ts) ? new Date(ts).toLocaleString() : "";
      const meta = [modeTitle(o.investigation_type), date].filter(Boolean).join(" · ");
      button.append(el("span", "history-summary", summary), el("span", "history-date", meta));
      button.addEventListener("click", () => void window.trace.showHistory(id));
      const del = el("button", "history-delete", "×") as HTMLButtonElement;
      del.title = `Delete "${summary}" from history`;
      del.setAttribute("aria-label", `Delete "${summary}" from history`);
      del.addEventListener("click", async (ev) => {
        ev.stopPropagation();
        del.disabled = true;
        del.textContent = "…";
        const res = await window.trace.deleteHistory(id).catch(() => null);
        if (!res || res.ok !== true) {
          del.textContent = "!";
          del.title = (res && (res.error || res.reason)) || "Could not delete";
          setTimeout(() => {
            del.disabled = false;
            del.textContent = "×";
            del.title = `Delete "${summary}" from history`;
          }, 2400);
          return;
        }
        void refresh();
      });
      card.append(button, del);
      list.appendChild(card);
    }
    if (entries.length >= visible) {
      const more = el("button", "history-more", "Show older") as HTMLButtonElement;
      more.setAttribute("aria-label", `Show older investigations (showing the newest ${visible})`);
      more.addEventListener("click", () => { visible += 50; void refresh(); });
      list.appendChild(more);
    }
  };
  // Debounce keystrokes so the journal is not re-read on every character;
  // the token guard above keeps late replies from overwriting the newest.
  search.addEventListener("input", () => {
    if (searchTimer !== null) clearTimeout(searchTimer);
    searchTimer = setTimeout(() => void refresh(), 250);
  });
  bar.appendChild(list); void refresh();
  return bar;
}

function el(tag: string, cls: string, text?: string): HTMLElement {
  const n = document.createElement(tag);
  if (cls) n.className = cls;
  if (text !== undefined) n.textContent = text;
  return n;
}

// --- defensive reads: the backend's status JSON is trusted at the contract
// level but never at the field level (old payloads, restarts, skew). A
// malformed report must degrade to honest text, never a blank window.

function asString(v: unknown): string {
  return typeof v === "string" ? v : "";
}

function modeTitle(value: unknown): string {
  const key = asString(value).trim().toLowerCase() || "debug";
  return key === "explain" ? "Explain" : key === "review" ? "Review" : "Debug";
}

const SEVERITIES = ["critical", "high", "medium", "low", "info"];
function normalizeSeverity(value: unknown): string {
  const key = asString(value).trim().toLowerCase();
  return SEVERITIES.includes(key) ? key : "";
}

function asStringList(v: unknown): string[] {
  return Array.isArray(v) ? v.filter((x): x is string => typeof x === "string") : [];
}

function normalizeFinding(raw: unknown): RendererFinding | null {
  if (!raw || typeof raw !== "object" || Array.isArray(raw)) return null;
  const o = raw as Record<string, unknown>;
  const start = typeof o.start_line === "number" && o.start_line > 0 ? Math.floor(o.start_line) : 0;
  const end = typeof o.end_line === "number" && o.end_line >= start ? Math.floor(o.end_line) : 0;
  const f: RendererFinding = {
    title: asString(o.title),
    file_path: asString(o.file_path),
    start_line: start,
    end_line: end,
    code_excerpt: asString(o.code_excerpt),
    explanation: asString(o.explanation),
    evidence: asString(o.evidence),
    confidence: asString(o.confidence) || "medium",
    verified: o.verified === true,
  };
  const severity = normalizeSeverity(o.severity);
  if (severity) f.severity = severity;
  const git = asString(o.git_context);
  if (git) f.git_context = git;
  return f;
}

function normalizeStatus(raw: unknown): RendererStatus {
  const st = (raw && typeof raw === "object" ? raw : {}) as Record<string, unknown>;
  const status = asString(st.status) as RendererStatus["status"];
  const repRaw = st.report;
  let report: RendererReport | null = null;
  if (repRaw && typeof repRaw === "object" && !Array.isArray(repRaw)) {
    const r = repRaw as Record<string, unknown>;
    const findings = Array.isArray(r.findings)
      ? r.findings.map(normalizeFinding).filter((f): f is RendererFinding => f !== null)
      : [];
    const fixRaw = r.recommended_fix;
    const fix = fixRaw && typeof fixRaw === "object" && !Array.isArray(fixRaw)
      ? fixRaw as RendererFix : null;
    const appliedRaw = r.fix_applied && typeof r.fix_applied === "object" && !Array.isArray(r.fix_applied)
      ? r.fix_applied as RendererFixApplied : null;
    report = {
      summary: asString(r.summary),
      root_cause: asString(r.root_cause),
      confidence: asString(r.confidence) || "low",
      confidence_rationale: asString(r.confidence_rationale),
      findings,
      recommended_fix: fix,
      alternative_hypotheses: asStringList(r.alternative_hypotheses),
      needs_more_info: asStringList(r.needs_more_info),
      evidence_summary: asString(r.evidence_summary),
      warnings: asStringList(r.warnings),
      fix_applied: appliedRaw,
      created_at: typeof r.created_at === "number"
        ? r.created_at
        : asString(r.created_at) || null,
    };
  }
  return {
    investigation_id: asString(st.investigation_id),
    status: status === "running" || status === "done" || status === "error" || status === "cancelled"
      ? status : "error",
    progress: typeof st.progress === "number" ? st.progress : 0,
    stage: asString(st.stage),
    investigation_type: asString(st.investigation_type) || "debug",
    report,
    error: st.error && typeof st.error === "object" && !Array.isArray(st.error)
      ? st.error as RendererStatus["error"] : null,
  };
}

function esc(s: string): string {
  return s.replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;");
}

function highlight(code: string): string {
  let h = esc(code);
  const stash: string[] = [];
  const keep = (m: string) => { stash.push(m); return `\u0000${stash.length - 1}\u0000`; };
  h = h
    .replace(/("[^"\n]*"|'[^'\n]*'|"""[\s\S]*?"""|'''[\s\S]*?''')/g, keep)
    .replace(/(#[^\n]*|\/\/[^\n]*)/g, keep);
  h = h
    .replace(/\b(def|class|return|if|elif|else|for|while|import|from|as|with|try|except|finally|raise|assert|pass|break|continue|lambda|yield|await|async|None|True|False|new|function|const|let|var|interface|type|struct|fn|pub|match|switch|case|null|this|self|static|void|int|string|bool|public|private|using|namespace)\b/g,
      '<span class="tok-kw">$1</span>')
    .replace(/\b(\d+(?:\.\d+)?)\b/g, '<span class="tok-num">$1</span>');
  h = h.replace(/\u0000(\d+)\u0000/g, (_m, i: string) => {
    const orig = stash[Number(i)];
    const cls = /^(#|\/\/)/.test(orig) ? "tok-com" : "tok-str";
    return `<span class="${cls}">${orig}</span>`;
  });
  return h;
}

function locationLabel(f: RendererFinding): string {
  if (!f.file_path) return "(no file reported)";
  if (!f.start_line || f.start_line <= 0) return f.file_path;
  if (!f.end_line || f.end_line <= f.start_line) return `${f.file_path}:${f.start_line}`;
  return `${f.file_path}:${f.start_line}–${f.end_line}`;
}

function codeBlock(code: string): HTMLElement {
  const pre = el("pre", "code");
  pre.innerHTML = highlight(code);
  return pre;
}

function diffBlock(diff: string): HTMLElement {
  // Unified-diff viewer: added/removed/hunk lines get their own wash.
  const pre = document.createElement("pre");
  pre.className = "code";
  for (const raw of diff.split("\n")) {
    const line = document.createElement("span");
    const first = raw.charAt(0);
    if ((first === "+" && raw.slice(0, 3) !== "+++") || (first === "-" && raw.slice(0, 3) !== "---")) {
      line.className = first === "+" ? "dl add" : "dl del";
      line.textContent = raw;
    } else if (raw.slice(0, 2) === "@@") {
      line.className = "dl hunk";
      line.textContent = raw;
    } else {
      line.textContent = raw;
    }
    pre.appendChild(line);
    pre.appendChild(document.createTextNode("\n"));
  }
  return pre;
}

function fixedLines(diff: string): string {
  const added = diff.split("\n")
    .filter((line) => line.startsWith("+") && !line.startsWith("+++"))
    .map((line) => line.slice(1))
    .join("\n")
    .trim();
  return added || diff.trim();
}

// Copy button for the trust surface. Follows the evidence-copy contract:
// copied text PRESERVES its provenance context (where a finding came from),
// and the honest fallback never pretends a copy succeeded.
function copyButton(getText: () => string, small = false): HTMLButtonElement {
  const b = el("button", small ? "copy-btn copy-mini" : "copy-btn", "Copy") as HTMLButtonElement;
  b.addEventListener("click", async () => {
    try {
      await navigator.clipboard.writeText(getText());
      b.textContent = "Copied";
      setTimeout(() => { b.textContent = "Copy"; }, 1400);
    } catch {
      b.textContent = "Select and copy";
    }
  });
  return b;
}

// A labelled block whose Copy button carries context into the clipboard.
function factBox(barLabel: string, node: HTMLElement, getText: () => string): HTMLElement {
  const box = el("div", "copy-box");
  const bar = el("div", "copy-bar");
  bar.appendChild(el("span", "copy-label", barLabel));
  bar.appendChild(copyButton(getText));
  box.append(bar, node);
  return box;
}

function copyBox(code: string): HTMLElement {
  return factBox("Fixed lines", codeBlock(code), () => code);
}

// Finding excerpts copy WITH their location line — a snippet pasted into a
// report or chat proof without "where it came from" is not evidence.
function excerptBox(location: string, code: string): HTMLElement {
  return factBox(`Excerpt — ${location}`, codeBlock(code),
    () => `${location}\n${code}`);
}

function applyBox(invId: string, verified: boolean): HTMLElement {
  const box = el("div", "copy-box");
  const bar = el("div", "copy-bar");
  bar.appendChild(el("span", "copy-label", verified ? "Verified patch" : "Unverified patch"));
  const actions = el("span", "apply-actions");
  const preview = el("button", "copy-btn", "Preview (dry run)") as HTMLButtonElement;
  const button = el("button", "copy-btn", "Apply fix to files") as HTMLButtonElement;
  const note = el("p", "muted", verified ? "backup kept (*.trace-bak)" : "cannot auto-apply: unverified");
  if (!verified || !invId) { button.disabled = true; preview.disabled = true; }
  // Dry run: the backend verifies the diff against the current files and
  // reports what WOULD change — it never writes (contract: dry_run: true).
  // The outcome is stated exactly as strongly as the backend stated it.
  preview.addEventListener("click", async () => {
    preview.disabled = true;
    note.className = "muted";
    note.textContent = "Checking the patch against the current files (no writes)…";
    try {
      const bridge = window.trace as unknown as {
        applyFix?: (id: string, dryRun?: boolean) => Promise<Record<string, unknown>>;
      };
      if (!bridge.applyFix) {
        note.textContent = "Update Trace to preview fixes.";
        return;
      }
      const res = await bridge.applyFix(invId, true) as {
        ok?: boolean; applied_files?: string[]; warnings?: string[];
        reason?: string; error?: string;
      };
      if (res && res.ok) {
        const files = (res.applied_files || []).join(", ");
        const warn = (res.warnings || []).length ? ` Warnings: ${(res.warnings || []).join(" ")}` : "";
        note.textContent = `Preview: applicable${files ? ` to ${files}` : ""}. No files were written.${warn}`;
      } else {
        note.textContent = `Preview: not applicable — ${(res && (res.reason || res.error)) || "see warnings"}`;
      }
    } catch (e) {
      note.textContent = `Preview failed: ${(e as Error).message}`;
    }
    preview.disabled = false;
  });
  button.addEventListener("click", async () => {
    button.disabled = true;
    note.className = "muted";
    note.textContent = "Applying…";
    try {
      const bridge = window.trace as unknown as { applyFix?: (id: string) => Promise<Record<string, unknown>> };
      if (!bridge.applyFix) { note.textContent = "Update Trace to apply fixes."; return; }
      const res = await bridge.applyFix(invId) as { ok?: boolean; applied?: boolean; applied_files?: string[]; reason?: string; error?: string };
      if (res && (res.ok || res.applied)) {
        note.textContent = `Applied to ${(res.applied_files || []).join(", ") || "files"}. Backups kept.`;
      } else {
        note.textContent = `Not applied: ${(res && (res.reason || res.error)) || "see warnings"}`;
        button.disabled = false;
      }
    } catch (e) {
      note.textContent = `Not applied: ${(e as Error).message}`;
      button.disabled = false;
    }
  });
  actions.append(preview, button);
  bar.appendChild(actions);
  box.append(bar, note);
  return box;
}

function findingCard(f: RendererFinding): HTMLElement {
  const card = el("div", "card");
  card.setAttribute("data-finding", f.verified ? "verified" : "hypothesis");
  const top = el("div", "top");
  top.appendChild(el("span", "title", f.title || "Finding"));
  const badges = el("div", "top-badges");
  if (f.severity) badges.appendChild(el("span", `severity sev-${f.severity}`, f.severity));
  badges.appendChild(el("span", f.verified ? "verified" : "unverified",
    f.verified ? "✓ verified" : "unverified — hypothesis"));
  top.appendChild(badges);
  card.appendChild(top);

  const loc = el("div", "loc");
  const link = el("span", "link", locationLabel(f));
  link.addEventListener("click", () => void openAt(f));
  loc.appendChild(link);
  if (f.file_path) {
    const btn = el("button", "open-btn", `Open at line ${f.start_line || "?"}`) as HTMLButtonElement;
    btn.addEventListener("click", () => void openAt(f));
    loc.appendChild(btn);
  }
  card.appendChild(loc);

  const note = el("p", f.verified ? "note ok" : "note warn",
    f.verified ? "Verified against files on disk."
      : `UNVERIFIED — treat as hypothesis, not fact. ${
          f.code_excerpt ? "Location could not be confirmed on disk."
          : "No code excerpt was returned for this location."}`);
  card.appendChild(note);
  if (f.explanation) card.appendChild(el("p", "", f.explanation));
  if (f.code_excerpt) card.appendChild(excerptBox(locationLabel(f), f.code_excerpt));
  else if (f.verified) card.appendChild(el("p", "note warn", "Excerpt unavailable."));
  if (f.evidence) {
    // Evidence copies back to the clipboard with its source location —
    // a pasted traceback is only useful next to where it came from.
    const evrow = el("div", "evlabel-row");
    evrow.appendChild(el("p", "evlabel", "Evidence"));
    evrow.appendChild(copyButton(
      () => `Evidence — ${locationLabel(f)}\n${f.evidence}`, true));
    card.appendChild(evrow);
    card.appendChild(el("pre", "evtext", f.evidence));
  }
  if (f.git_context) card.appendChild(el("p", "gitctx", f.git_context));
  return card;
}

async function openAt(f: RendererFinding): Promise<void> {
  if (!f.file_path) return;
  const res = await window.trace.openFile(
    f.file_path,
    f.start_line && f.start_line > 0 ? f.start_line : undefined,
    activeInvestigation || undefined);
  const r = (res || {}) as { ok?: boolean; note?: string; error?: string };
  // The backend owns the claim: its note states exactly what opened (a real
  // editor at a line, or the OS default handler without one).
  const note = el("p", "open-note",
    r.ok
      ? (r.note || "Opened with the OS default handler. Line navigation depends on editor integration.")
      : `Could not open file: ${r.error ?? "unknown error"}`);
  root.appendChild(note);
  setTimeout(() => note.remove(), 8000);
}

function bulletList(items: string[], cls = ""): HTMLElement {
  const ul = el("ul", "tight");
  if (cls) ul.classList.add(cls);
  for (const t of items) {
    const li = document.createElement("li");
    li.textContent = t;
    ul.appendChild(li);
  }
  return ul;
}

function banner(text: string, kind: "error" | "info"): void {
  const b = el("div", `banner ${kind}`, text);
  b.setAttribute("data-section", "banner");
  mount.appendChild(b);
}

function skeleton(): void {
  const s = el("div", "skeleton");
  s.append(el("div", "sk w80"), el("div", "sk"), el("div", "sk w60"),
    el("div", "sk tall"));
  mount.appendChild(s);
}

// Tab bar per the WAI-ARIA Tabs pattern (minus noise we cannot honestly
// provide): roving tabindex, Left/Right/Home/End cycling, and because every
// panel is already in the DOM (zero-latency document switching), focus
// follows the pattern's "automatic activation" recommendation.
function tabbar(tabs: [string, string][], onPick: (id: string) => void): HTMLElement {
  const bar = el("nav", "tabbar");
  bar.setAttribute("data-section", "tabs");
  bar.setAttribute("role", "tablist");
  bar.setAttribute("aria-label", "Result sections");
  const buttons: Record<string, HTMLButtonElement> = {};
  const order = tabs.map(([id]) => id);
  for (const [id, label] of tabs) {
    const b = el("button", "tab" + (id === activeTab ? " active" : ""), label) as HTMLButtonElement;
    b.setAttribute("role", "tab");
    b.id = `tab-${id}`;
    b.setAttribute("aria-controls", `panel-${id}`);
    b.setAttribute("aria-selected", id === activeTab ? "true" : "false");
    b.tabIndex = id === activeTab ? 0 : -1;
    b.addEventListener("click", () => onPick(id));
    (b as HTMLButtonElement & { dataset: DOMStringMap }).dataset.tab = id;
    buttons[id] = b;
    bar.appendChild(b);
  }
  bar.addEventListener("keydown", (e) => {
    const k = e.key;
    if (!["ArrowLeft", "ArrowRight", "Home", "End"].includes(k)) return;
    const cur = document.activeElement as HTMLElement | null;
    if (!cur || !cur.dataset || cur.dataset.tab === undefined) return;
    e.preventDefault();
    let idx = order.indexOf(cur.dataset.tab);
    if (idx < 0) idx = 0;
    if (k === "ArrowRight") idx = (idx + 1) % order.length;
    else if (k === "ArrowLeft") idx = (idx - 1 + order.length) % order.length;
    else if (k === "Home") idx = 0;
    else idx = order.length - 1;
    buttons[order[idx]].focus();
    onPick(order[idx]);
  });
  return bar;
}

// The panel side of the same pattern: ids + aria-labelledby + a tabindex so
// keyboard users land (and scroll) inside long evidence panels.
function panelSection(active: boolean, id: string): HTMLElement {
  const s = el("section", "tabpanel" + (active ? " active" : ""));
  s.setAttribute("role", "tabpanel");
  s.id = `panel-${id}`;
  s.setAttribute("aria-labelledby", `tab-${id}`);
  s.tabIndex = 0;
  return s;
}

function followUpBox(parentId: string): void {
  const section = el("section", "follow-up");
  section.appendChild(el("h2", "", "Keep exploring"));
  section.appendChild(el("p", "muted", "Ask Trace about this diagnosis or a possible fix."));
  const row = el("div", "follow-row");
  const input = el("textarea", "follow-input") as HTMLTextAreaElement;
  input.rows = 2;
  input.maxLength = 8000;
  input.placeholder = "What should we check next?";
  input.setAttribute("aria-label", "Follow-up question for this diagnosis");
  const send = el("button", "follow-send", "Ask") as HTMLButtonElement;
  const note = el("p", "follow-note", "");
  note.setAttribute("aria-live", "polite");
  const submit = async (): Promise<void> => {
    const text = input.value.trim();
    if (!text || followUpBusy) return;
    followUpBusy = true;
    input.disabled = true; send.disabled = true;
    note.textContent = "Thinking about your question…";
    note.className = "follow-note";
    try {
      const result = await window.trace.followUp(parentId, text);
      if (!result.ok) throw new Error(result.reason === "busy" ? "Trace is already working." : "Could not start the follow-up.");
      input.value = "";
      note.textContent = "Follow-up started. Your answer will appear here when ready.";
    } catch (e) {
      note.textContent = (e as Error).message;
      note.className = "follow-note error";
      input.disabled = false; send.disabled = false; followUpBusy = false;
    }
  };
  send.addEventListener("click", () => void submit());
  input.addEventListener("keydown", (e) => {
    if (e.key === "Enter" && !e.shiftKey) { e.preventDefault(); void submit(); }
  });
  row.append(input, send); section.append(row, note); mount.appendChild(section);
}

function h1(t: string): void {
  const h = el("h1", "", t);
  h.setAttribute("data-section", t);
  mount.appendChild(h);
}

function h2(t: string): void {
  mount.appendChild(el("h2", "", t));
}

function para(t: string, cls = ""): void {
  mount.appendChild(el("p", cls, t || "(none)"));
}

function shortText(text: string, max = 280): string {
  const clean = text.replace(/\s+/g, " ").trim();
  if (clean.length <= max) return clean;
  return `${clean.slice(0, max).replace(/\s+\S*$/, "")}…`;
}

function render(status: RendererStatus): void {
  activeInvestigation = status.investigation_id || activeInvestigation;
  if (status.status !== "running") followUpBusy = false;
  root.innerHTML = "";
  mount = root;
  root.appendChild(appHeader(status));
  root.appendChild(historyBar());
  if (status.status === "cancelled") {
    banner("Investigation cancelled — no results. Submit a new request when ready.", "info");
    return;
  }
  if (status.status === "running") {
    banner(`Investigation still running (stage: ${status.stage || "?"}). Results will appear when it finishes.`, "info");
    skeleton();
    return;
  }
  if (status.status === "error" || !status.report) {
    banner(`Investigation failed: ${status.error?.message ?? "No report available for this investigation."}`, "error");
    return;
  }
  const r = status.report;
  const verified = r.findings.filter((f) => f.verified);
  const hypo = r.findings.filter((f) => !f.verified);
  const fix = r.recommended_fix;
  const tabs: [string, string][] = [["answer", "Answer"], ["code", "Code & Diff"], ["evidence", "Evidence"]];
  if (!tabs.some(([id]) => id === activeTab)) activeTab = "answer";
  const panels: Record<string, HTMLElement> = {};
  const pick = (id: string): void => {
    activeTab = id;
    for (const [tid] of tabs) {
      const on = tid === id;
      panels[tid].classList.toggle("active", on);
      const btn = root.querySelector(`[data-tab="${tid}"]`);
      if (btn) {
        btn.classList.toggle("active", on);
        // APG Tabs: aria-selected is a boolean attribute on every tab —
        // explicit false rather than absent on inactive tabs.
        btn.setAttribute("aria-selected", on ? "true" : "false");
        (btn as HTMLElement).tabIndex = on ? 0 : -1;
      }
    }
  };
  root.appendChild(tabbar(tabs, pick));

  const isExplain = String(status.investigation_type || "debug") === "explain";
  // --- Answer tab: the verdict up front ---
  const answer = panelSection(activeTab === "answer", "answer");
  panels.answer = answer; root.appendChild(answer); mount = answer;
  h1("Quick answer");
  mount.appendChild(el("p", `badge ${r.confidence}`, `confidence: ${r.confidence}`));
  para(shortText(r.root_cause || r.summary || "Trace could not identify the cause."), "answer-lead");
  if (verified.length) para(verified.map((f) => locationLabel(f)).join(" · "), "quick-location");
  if (r.fix_applied && r.fix_applied.applied) {
    para(`Fixed directly in: ${(r.fix_applied.applied_files || []).join(", ") || "the files"}. Backups kept (*.trace-bak).`);
  }
  if (!isExplain || fix?.description || fix?.diff) {
    h1("Fix");
    if (fix?.description) para(shortText(fix.description));
    if (fix?.diff) {
      mount.appendChild(copyBox(fixedLines(fix.diff)));
      if (fix.diff_verified === false) mount.appendChild(el("p", "note warn", "Review these lines against the current file before applying."));
      else mount.appendChild(applyBox(activeInvestigation, fix.diff_verified === true));
    } else if (!isExplain) para("No fixed lines were proposed yet.", "muted");
  }
  if (activeInvestigation) followUpBox(activeInvestigation);

  // --- Code & Diff tab: full investigation depth ---
  const code = panelSection(activeTab === "code", "code");
  panels.code = code; root.appendChild(code); mount = code;
  h1(isExplain ? "Overview" : "Diagnosis");
  para(r.summary || "No summary provided.");
  h2(isExplain ? "What this code does" : "Most likely root cause");
  para(r.root_cause || "Unknown.");
  if (r.confidence_rationale) { h2("Why — evidence"); para(r.confidence_rationale); }
  h1("Exact source locations");
  if (verified.length) verified.forEach((f) => mount.appendChild(findingCard(f)));
  else para("No verified source locations. The evidence was not sufficient to pin the bug to a file and line.", "muted");
  if (hypo.length) { h2("Unverified hypotheses — not confirmed"); hypo.forEach((f) => mount.appendChild(findingCard(f))); }
  if (!isExplain || fix?.description || fix?.diff) {
    h1("Proposed solution");
    if (fix?.description) para(fix.description);
    else if (!isExplain) para("No fix proposed — the evidence does not support one yet.", "muted");
  }
  if (fix?.diff) {
    h2(fix.diff_verified ? "Proposed patch (verified — safe to apply)" : "Proposed patch (unverified — review only)");
    // The unified diff is self-contained provenance (paths + hunks), so its
    // Copy button can hand over the raw text untouched.
    const rawDiff: string = fix.diff;
    mount.appendChild(factBox(
      fix.diff_verified ? "Full diff (verified)" : "Full diff (unverified)",
      diffBlock(rawDiff), () => rawDiff));
    mount.appendChild(applyBox(activeInvestigation, fix.diff_verified === true));
  }
  if (fix?.rationale) para(fix.rationale);
  if (r.alternative_hypotheses?.length) { h2("Alternative hypotheses"); mount.appendChild(bulletList(r.alternative_hypotheses)); }

  // --- Evidence tab: everything behind the verdict ---
  const ev = panelSection(activeTab === "evidence", "evidence");
  panels.evidence = ev; root.appendChild(ev); mount = ev;
  h1("Investigation evidence");
  if (r.evidence_summary) para(r.evidence_summary);
  else para("No evidence summary was recorded.", "muted");
  if (r.needs_more_info?.length) { h2("Missing information"); mount.appendChild(bulletList(r.needs_more_info)); }
  if (r.warnings?.length) { h2("Warnings"); mount.appendChild(bulletList(r.warnings, "warn-item")); }

  mount = root;
}

window.trace.onReport((status) => {
  try {
    render(normalizeStatus(status));
  } catch (e) {
    // A render failure must not blank the workspace: keep the header and
    // history bar, and degrade to an honest banner instead of an empty page.
    root.innerHTML = "";
    mount = root;
    try {
      root.appendChild(appHeader(normalizeStatus(status)));
      root.appendChild(historyBar());
    } catch {
      /* even chrome failed; the banner still shows */
    }
    banner(`Could not display results: ${(e as Error).message}`, "error");
  }
});

(window as unknown as { __resultsBooted: boolean }).__resultsBooted = true;
