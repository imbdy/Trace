// The application frame, search and history survive new reports. Immutable
// input from the bridge is normalised before it can reach any DOM control.
const byId = (id: string) => document.getElementById(id)!;
const reportHost = byId("report");
const tabStrip = document.querySelector(".tabbar") as HTMLElement;
const saveButton = byId("save") as HTMLButtonElement;
const follow = byId("follow");
const trail = byId("trail");
let active: RendererStatus | null = null;
let activeTab = "answer";
let noticeTimer = 0;
const drafts = new Map<string, string>();
const applied = new Map<string, RendererFixApplied>();
const archive = createArchive((id) => {
  if (id) { drafts.delete(id); applied.delete(id); }
  else { drafts.clear(); applied.clear(); }
  if (active && active.status !== "running" && (!id || id === active.investigation_id)) empty();
});

function button(cls: string, label?: string): HTMLButtonElement {
  const b = el("button", cls, label) as HTMLButtonElement;
  b.type = "button";
  return b;
}
function reportDate(raw: unknown): Date | null {
  if (typeof raw !== "number" || raw <= 0) return null;
  const date = new Date(raw > 1e12 ? raw : raw * 1000);
  return Number.isFinite(date.getTime()) ? date : null;
}
function toast(text: string): void {
  const message = byId("message");
  message.hidden = false;
  message.textContent = text;
  clearTimeout(noticeTimer);
  noticeTimer = window.setTimeout(() => { message.hidden = true; }, 4600);
}
function shortText(text: string, max: number): string {
  const value = text.replace(/\s+/g, " ").trim();
  return value.length > max ? value.slice(0, max - 1).trimEnd() + "…" : value;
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
    const patch = fixRaw && typeof fixRaw === "object" && !Array.isArray(fixRaw)
      ? fixRaw as Record<string, unknown> : null;
    const fix = patch ? {
      description: asString(patch.description),
      diff: asString(patch.diff),
      diff_verified: patch.diff_verified === true,
      rationale: asString(patch.rationale),
    } : null;
    const appliedRaw = r.fix_applied && typeof r.fix_applied === "object" && !Array.isArray(r.fix_applied)
      ? r.fix_applied as Record<string, unknown> : null;
    report = {
      summary: asString(r.summary),
      root_cause: asString(r.root_cause),
      confidence: ["low", "medium", "high"].includes(asString(r.confidence)) ? asString(r.confidence) : "unknown",
      confidence_rationale: asString(r.confidence_rationale),
      findings,
      recommended_fix: fix,
      alternative_hypotheses: asStringList(r.alternative_hypotheses),
      needs_more_info: asStringList(r.needs_more_info),
      evidence_summary: asString(r.evidence_summary),
      warnings: asStringList(r.warnings),
      project_root: asString(r.project_root),
      follow_up_of: asString(r.follow_up_of),
      fix_applied: appliedRaw ? {
        applied: appliedRaw.applied === true && appliedRaw.dry_run !== true,
        applied_files: asStringList(appliedRaw.applied_files),
        backup_paths: asStringList(appliedRaw.backup_paths),
        warnings: asStringList(appliedRaw.warnings),
        dry_run: appliedRaw.dry_run === true,
      } : null,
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
    investigation_type: modeTitle(st.investigation_type).toLowerCase(),
    report,
    error: st.error && typeof st.error === "object" && !Array.isArray(st.error)
      ? { code: asString((st.error as Record<string, unknown>).code),
          message: asString((st.error as Record<string, unknown>).message),
          hint: asString((st.error as Record<string, unknown>).hint) } : null,
  };
}

function locationLabel(f: RendererFinding): string {
  if (!f.file_path) return "(no file reported)";
  if (!f.start_line || f.start_line <= 0) return f.file_path;
  if (!f.end_line || f.end_line <= f.start_line) return `${f.file_path}:${f.start_line}`;
  return `${f.file_path}:${f.start_line}–${f.end_line}`;
}


// Tokenise into text nodes. Source, annotations and paths are never HTML,
// and the exact original text (including indentation) is used for copying.
function highlight(pre: HTMLElement, code: string): void {
  if (code.length > 60000) { pre.textContent = code; return; }
  const tokens = /("(?:\\.|[^"\\\n])*"|'(?:\\.|[^'\\\n])*')|(#.*|\/\/.*)|\b(\d+(?:\.\d+)?)\b|\b(def|class|return|if|elif|else|for|while|import|from|as|with|try|except|finally|raise|assert|pass|break|continue|lambda|yield|await|async|None|True|False|new|function|const|let|var|interface|type|struct|fn|pub|match|switch|case|null|true|false|this|self|static|void|int|string|bool|public|private|using|namespace)\b/g;
  let last = 0, match: RegExpExecArray | null;
  while ((match = tokens.exec(code))) {
    const cls = match[1] ? "tok-str" : match[2] ? "tok-com" : match[3] ? "tok-num" : "tok-kw";
    pre.append(code.slice(last, match.index), el("span", cls, match[0]));
    last = tokens.lastIndex;
  }
  pre.append(code.slice(last));
}

function copyButton(text: string): HTMLButtonElement {
  const b = button("copy-btn", "Copy");
  b.prepend(Studio.icon("copy"));
  let timer = 0;
  b.onclick = async () => {
    try {
      await navigator.clipboard.writeText(text);
      b.replaceChildren(Studio.icon("check"), "Copied");
      clearTimeout(timer);
      timer = window.setTimeout(() => b.replaceChildren(Studio.icon("copy"), "Copy"), 1500);
    } catch { toast("Clipboard unavailable. Select the text and copy it manually."); }
  };
  return b;
}

function codeBox(label: string, text: string, kind: "source" | "diff" | "raw" = "source", copy = text): HTMLElement {
  const box = el("div", "code-box");
  const bar = el("div", "code-bar");
  bar.append(Studio.icon(kind === "diff" ? "diff" : "code"), el("span", "code-label", label), copyButton(copy));
  const pre = el("pre", "code");
  pre.tabIndex = 0;
  pre.setAttribute("aria-label", label);
  if (kind === "diff") {
    const lines = text.split("\n");
    if (!lines[lines.length - 1]) lines.pop();
    for (const line of lines) {
      const cls = /^(--- |\+\+\+ )/.test(line) ? "file" : line.startsWith("@@") ? "hunk"
        : line.startsWith("+") ? "add" : line.startsWith("-") ? "del" : "context";
      pre.append(el("span", "dl " + cls, line), "\n");
    }
  } else if (kind === "source") highlight(pre, text);
  else pre.textContent = text;
  box.append(bar, pre);
  return box;
}

function info(text: string, tone = "muted"): HTMLElement {
  const item = el("p", "info " + tone);
  item.append(Studio.icon(tone === "ok" ? "verified" : tone === "warn" ? "warn" : "info"), el("span", "", text));
  return item;
}
function bulletList(items: string[]): HTMLElement {
  const ul = el("ul", "notes");
  for (const text of items) ul.append(el("li", "", text));
  return ul;
}

function patchControls(status: RendererStatus): HTMLElement {
  const report = status.report!;
  const id = status.investigation_id;
  const holder = el("div", "patch-actions");
  const outcome = el("p", "outcome");
  outcome.setAttribute("role", "status");
  const preview = button("secondary preview", "Preview");
  preview.title = "Check against current files without writing any changes";
  const apply = button("primary apply", "Apply fix");
  apply.append(Studio.icon("arrow"));
  const actions = el("div", "patch-buttons");
  actions.append(preview, apply);
  holder.append(outcome, actions);

  function showApplied(result: RendererFixApplied): void {
    actions.hidden = true;
    if (active === status) {
      const heading = byId("panel-answer")?.querySelector(".solution-title h2");
      const codeTitle = byId("panel-code")?.querySelector("h1");
      if (heading) heading.textContent = "Applied fix";
      if (codeTitle) codeTitle.textContent = "Applied patch";
    }
    outcome.className = "outcome ok";
    outcome.textContent = "Applied" + (result.applied_files.length ? " to " + result.applied_files.join(", ") : "") +
      ". Backups kept." + (result.warnings.length ? " " + result.warnings.join(" ") : "");
    outcome.title = result.backup_paths.join("\n");
  }
  const previous = applied.get(id) || report.fix_applied;
  if (previous?.applied) { showApplied(previous); return holder; }
  if (!id || report.recommended_fix?.diff_verified !== true || status.investigation_type !== "debug") {
    return info(status.investigation_type !== "debug" ? "Read-only investigation." :
      "Unverified patch. Review the diff against your files before making changes.", "warn");
  }
  outcome.textContent = "Verified patch · A backup will be kept.";
  async function run(dry: boolean): Promise<void> {
    if (apply.disabled || preview.disabled || applied.has(id)) return;
    apply.disabled = preview.disabled = true;
    outcome.className = "outcome";
    outcome.textContent = dry ? "Checking current files…" : "Applying patch…";
    try {
      const result = await window.trace.applyFix(id, dry);
      if (!result?.ok && result?.applied !== true) {
        throw new Error(asString(result?.reason) || asString(result?.error) || "No result from the backend.");
      }
      const files = asStringList(result.applied_files);
      const warnings = asStringList(result.warnings);
      if (dry && (!files.length || asStringList(result.skipped).length)) {
        throw new Error(warnings.join(" ") || "The complete patch could not be verified against current files.");
      }
      if (dry) {
        outcome.className = "outcome ok";
        outcome.textContent = "Preview passed" + (files.length ? " for " + files.join(", ") : "") +
          ". No files written. " + warnings.join(" ");
      } else if (result.applied === true && !result.dry_run) {
        const state = { applied: true, applied_files: files, backup_paths: asStringList(result.backup_paths),
          dry_run: false, warnings };
        applied.set(id, state);
        report.fix_applied = state;
        showApplied(state);
        if (active !== status) toast("Patch applied. Backups kept.");
      } else throw new Error("The backend did not confirm any edits.");
    } catch (error) {
      outcome.className = "outcome warn";
      outcome.textContent = (dry ? "Preview failed. " : "Patch not applied. ") + (error as Error).message;
    } finally {
      apply.disabled = preview.disabled = false;
    }
  }
  preview.onclick = () => void run(true);
  apply.onclick = () => void run(false);
  return holder;
}

async function openAt(f: RendererFinding, id: string): Promise<void> {
  try {
    const result = await window.trace.openFile(f.file_path, f.start_line || undefined, id || undefined);
    toast(result?.ok ? asString(result.note) || "Opened with the system handler. Line navigation depends on the editor."
      : asString(result?.error) || "Could not open this file.");
  } catch { toast("Could not open this file."); }
}

function findingCard(f: RendererFinding, id: string): HTMLElement {
  const card = el("article", "finding");
  card.dataset.finding = f.verified ? "verified" : "hypothesis";
  const title = el("div", "finding-title");
  title.append(el("h3", "", f.title || "Finding"));
  if (f.severity) title.append(el("span", "severity sev-" + f.severity, f.severity));
  card.append(title);
  const location = locationLabel(f);
  if (f.file_path) {
    const link = button("source-link", location);
    link.prepend(Studio.icon("file"));
    link.append(Studio.icon("out"));
    link.title = f.start_line ? "Open at line " + f.start_line : "Open file";
    link.onclick = () => void openAt(f, id);
    card.append(link);
  }
  card.append(info(f.verified ? "Verified against source files." : "Unverified hypothesis. The location could not be confirmed.",
    f.verified ? "ok" : "warn"));
  if (f.explanation) card.append(el("p", "copy", f.explanation));
  if (f.code_excerpt) card.append(codeBox(location, f.code_excerpt, "source", location + "\n" + f.code_excerpt));
  else if (f.verified) card.append(info("Excerpt unavailable."));
  if (f.evidence) card.append(codeBox("Evidence", f.evidence, "raw", "Evidence — " + location + "\n" + f.evidence));
  if (f.git_context) card.append(el("p", "git-context", f.git_context));
  return card;
}

function updateTrail(status?: RendererStatus): void {
  const project = status?.report?.project_root;
  trail.replaceChildren();
  if (project) {
    const name = el("span", "project", project.split(/[\\/]/).filter(Boolean).pop() || project);
    name.title = project;
    trail.append(Studio.icon("folder"), name, el("span", "divider", "/"));
  }
  trail.append(el("span", "", status ? modeTitle(status.investigation_type) : "Investigations"));
  if (status?.investigation_id) {
    const id = el("span", "report-id", status.investigation_id);
    id.title = status.investigation_id;
    trail.append(id);
  }
}
function resetDocument(status?: RendererStatus): void {
  byId("message").hidden = true;
  const previous = active;
  if (previous?.investigation_id) {
    const draft = follow.querySelector("textarea")?.value;
    if (draft) drafts.set(previous.investigation_id, draft);
    else drafts.delete(previous.investigation_id);
  }
  active = status || null;
  activeTab = "answer";
  archive.select(status?.investigation_id || "");
  updateTrail(status);
  saveButton.disabled = !status || status.status === "running";
  saveButton.querySelector("span")!.textContent = "Save report";
  tabStrip.replaceChildren();
  reportHost.replaceChildren();
  follow.replaceChildren();
  document.title = "Trace — " + (status?.report?.summary ? shortText(status.report.summary, 100) : "Investigations");
}
function placeholder(heading: string, message: string, kind: "error" | "running" | "empty" | "cancelled"): HTMLElement {
  const state = el("section", "state " + kind);
  state.dataset.section = "banner";
  state.setAttribute("role", kind === "error" ? "alert" : "status");
  state.append(Studio.signal(), el("h1", "", heading), el("p", "copy", message));
  const actions = el("div", "state-actions");
  if (kind !== "running") {
    const start = button("primary", "New investigation");
    start.prepend(Studio.icon("plus"));
    start.onclick = () => window.trace.showComposer();
    const history = button("secondary", "Search history");
    history.prepend(Studio.icon("search"));
    history.onclick = archive.search;
    actions.append(start, history);
  }
  state.append(actions);
  reportHost.append(state);
  return state;
}
function empty(): void {
  resetDocument();
  placeholder("What should we investigate?", "Describe a bug, ask about a piece of code, or review a project.", "empty");
}

const phaseNames: Record<string, string> = {
  receive: "Starting the investigation", screenshot: "Checking screen context", context: "Reading local context",
  project_root: "Finding the project", error_extract: "Reading the error", read_files: "Reading source files",
  diagnostics: "Running diagnostics", model_analysis: "Analyzing the evidence",
  validate: "Checking source references", report: "Writing the report",
};
function running(status: RendererStatus): void {
  if (active?.status !== "running" || status.investigation_id !== active.investigation_id) {
    resetDocument(status);
    const state = placeholder("Investigating…", "", "running");
    const progress = document.createElement("progress");
    progress.max = 1;
    progress.setAttribute("aria-label", "Investigation progress");
    state.querySelector("p")!.after(progress);
    const cancel = button("secondary", "Cancel investigation");
    cancel.onclick = async () => {
      cancel.disabled = true;
      cancel.textContent = "Stopping…";
      const result = await window.trace.cancel().catch(() => null);
      if (!result?.ok) {
        cancel.disabled = false;
        cancel.textContent = "Cancel investigation";
        if (cancel.isConnected) toast("Could not cancel this investigation.");
      }
    };
    state.querySelector(".state-actions")!.append(cancel);
  }
  active = status;
  const message = reportHost.querySelector("p")!;
  const phase = phaseNames[status.stage] || "Waiting for the agent";
  if (message.textContent !== phase) message.textContent = phase;
  reportHost.querySelector("progress")!.value = Math.min(1, Math.max(0, status.progress || 0));
}

function followUp(id: string): void {
  if (!id) return;
  const row = el("div", "follow-row");
  const input = el("textarea", "follow-input") as HTMLTextAreaElement;
  input.rows = 1;
  input.maxLength = 8000;
  input.placeholder = "Ask a follow-up about this report…";
  input.setAttribute("aria-label", "Follow-up question for this investigation");
  input.value = drafts.get(id) || "";
  const send = button("follow-send primary");
  send.append(Studio.icon("up"));
  send.setAttribute("aria-label", "Ask follow-up");
  send.title = "Ask follow-up (Enter)";
  const note = el("p", "follow-note");
  note.setAttribute("role", "status");
  const submit = async () => {
    const text = input.value.trim();
    if (!text || send.disabled) { input.focus(); return; }
    input.disabled = send.disabled = true;
    note.textContent = "Sending…";
    try {
      const result = await window.trace.followUp(id, text);
      if (!result.ok || !result.id) throw new Error(result.reason === "busy" ? "Another request is running." : "Could not start this follow-up.");
      input.value = "";
      drafts.delete(id);
      note.textContent = "Follow-up started.";
    } catch (error) {
      note.textContent = (error as Error).message;
      input.disabled = send.disabled = false;
      input.focus();
    }
  };
  send.onclick = () => void submit();
  input.onkeydown = (event) => {
    if (event.key === "Enter" && !event.shiftKey && !event.isComposing) {
      event.preventDefault();
      void submit();
    }
  };
  row.append(Studio.icon("chat"), input, send);
  follow.append(row, note);
}

function headline(parent: HTMLElement, text: string): void {
  parent.append(el("h1", "", text));
}
function section(parent: HTMLElement, title: string): void {
  parent.append(el("h2", "section-title", title));
}
function meta(parent: HTMLElement, report: RendererReport, count: number): void {
  const top = el("div", "meta");
  const confidence = el("span", "confidence " + report.confidence,
    report.confidence === "unknown" ? "Confidence unavailable" : report.confidence[0].toUpperCase() + report.confidence.slice(1) + " confidence");
  confidence.title = report.confidence_rationale;
  const bars = el("span", "bars");
  bars.setAttribute("aria-hidden", "true");
  bars.append(el("i", ""), el("i", ""), el("i", ""));
  confidence.prepend(bars);
  const n = el("span", "verified-count", count + (count === 1 ? " verified location" : " verified locations"));
  n.prepend(Studio.icon("verified"));
  top.append(confidence, n);
  const when = reportDate(report.created_at);
  if (when) {
    const date = el("time", "", when.toLocaleString(undefined, {
      day: "numeric", month: "short", year: "numeric", hour: "numeric", minute: "2-digit",
    }));
    date.title = when.toISOString();
    top.append(date);
  }
  parent.append(top);
}

function buildReport(status: RendererStatus): void {
  const id = status.investigation_id;
  const report = status.report!;
  const explain = status.investigation_type === "explain";
  const review = status.investigation_type === "review";
  const verified = report.findings.filter((f) => f.verified);
  const hypotheses = report.findings.filter((f) => !f.verified);
  const patch = report.recommended_fix;
  const raw = patch?.diff;
  const controls = raw ? patchControls(status) : null;
  const tabs: [string, string][] = [["answer", "Answer"], ["code", "Code & Diff"], ["evidence", "Evidence"]];
  const panels: Record<string, HTMLElement> = {};
  const buttons: Record<string, HTMLButtonElement> = {};
  const slots: Record<string, HTMLElement> = {};
  const pick = (next: string, focus = false): void => {
    const from = buttons[activeTab];
    const to = buttons[next];
    const previous = from?.getBoundingClientRect();
    activeTab = next;
    for (const [key] of tabs) {
      const on = key === next;
      panels[key].hidden = !on;
      buttons[key].setAttribute("aria-selected", String(on));
      buttons[key].tabIndex = on ? 0 : -1;
    }
    if (controls && slots[next]) slots[next].append(controls);
    if (focus) to.focus();
    if (!Studio.motion.matches && previous && from !== to) {
      const line = to.querySelector(".tab-line")!;
      const rect = to.getBoundingClientRect();
      line.animate([{ transform: `translateX(${previous.left - rect.left}px) scaleX(${previous.width / rect.width})` },
        { transform: "none" }], { duration: 245, easing: "cubic-bezier(.22,1,.36,1)" });
    }
  };
  for (const [key, label] of tabs) {
    const b = button("tab", label);
    b.id = "tab-" + key;
    b.dataset.tab = key;
    b.setAttribute("role", "tab");
    b.setAttribute("aria-controls", "panel-" + key);
    b.onclick = () => pick(key);
    b.append(el("span", "tab-line"));
    buttons[key] = b;
    tabStrip.append(b);
    const panel = el("section", "tabpanel");
    panel.id = "panel-" + key;
    panel.dataset.section = key;
    panel.setAttribute("role", "tabpanel");
    panel.setAttribute("aria-labelledby", b.id);
    panel.tabIndex = 0;
    const page = el("div", "page");
    panel.append(page);
    panels[key] = panel;
    reportHost.append(panel);
  }
  tabStrip.onkeydown = (e) => {
    const i = tabs.findIndex(([key]) => key === activeTab);
    const dest: Record<string, number> = { Home: 0, End: 2, ArrowRight: (i + 1) % 3, ArrowLeft: (i + 2) % 3 };
    if (Object.hasOwnProperty.call(dest, e.key)) {
      e.preventDefault();
      pick(tabs[dest[e.key]][0], true);
    }
  };
  const answer = panels.answer.firstElementChild as HTMLElement;
  const code = panels.code.firstElementChild as HTMLElement;
  const evidence = panels.evidence.firstElementChild as HTMLElement;
  const cards = new Map<RendererFinding, HTMLElement>();
  function jump(key: string, target?: HTMLElement): void {
    pick(key, true);
    if (target) {
      target.tabIndex = -1;
      target.focus({ preventScroll: true });
      target.scrollIntoView({ block: "start" });
    } else panels[key].scrollTop = 0;
  }
  function showPatch(page: HTMLElement, key: string, content: HTMLElement): void {
    const slot = el("div", "patch-slot");
    slots[key] = slot;
    page.append(content, slot);
  }

  meta(answer, report, verified.length);
  if (report.follow_up_of) {
    const parent = button("parent-link", "View original investigation");
    parent.prepend(Studio.icon("back"));
    parent.onclick = () => void archive.open(report.follow_up_of!);
    answer.append(parent);
  }
  const summary = report.summary.trim();
  const title = summary && summary.length <= 128 && !summary.includes("\n")
    ? summary : explain ? "Code overview" : review ? "Review findings" : "Diagnosis";
  headline(answer, title);
  if (summary && title !== summary) answer.append(el("p", "lead", summary));
  if (report.root_cause && report.root_cause.trim() !== summary) answer.append(el("p", "lead", report.root_cause));
  else if (!summary) answer.append(info("No diagnosis was provided."));
  if (verified.length) {
    const links = el("div", "source-links");
    for (const f of verified.slice(0, 3)) {
      const b = button("source-link", locationLabel(f));
      b.prepend(Studio.icon("file"));
      b.append(Studio.icon("arrow"));
      b.title = "Show this location in Code & Diff";
      b.onclick = () => jump("code", cards.get(f));
      links.append(b);
    }
    if (verified.length > 3) {
      const more = button("source-link", "+" + (verified.length - 3) + " more");
      more.onclick = () => jump("code", cards.get(verified[3]));
      links.append(more);
    }
    answer.append(links);
  }
  if (report.warnings.length || report.needs_more_info.length) {
    const warning = button("needs-attention", shortText(report.warnings[0] || report.needs_more_info[0], 145));
    warning.prepend(Studio.icon("warn"));
    warning.append(Studio.icon("arrow"));
    warning.title = "See warnings and missing information";
    warning.onclick = () => jump("evidence");
    answer.append(warning);
  }

  if (patch?.description || raw) {
    const titleRow = el("div", "solution-title");
    titleRow.append(el("h2", "", report.fix_applied?.applied ? "Applied fix" : "Recommended fix"));
    if (raw) {
      const full = button("full-diff", "View full diff");
      full.append(Studio.icon("arrow"));
      full.onclick = () => jump("code");
      titleRow.append(full);
    }
    answer.append(titleRow);
    if (patch?.description) answer.append(el("p", "copy", patch.description));
    if (raw) {
      const additions = raw.split("\n").filter((line) => line.startsWith("+") && !line.startsWith("+++ "))
        .map((line) => line.slice(1)).join("\n");
      showPatch(answer, "answer", additions.trim() ? codeBox("Added lines", additions) : codeBox("Proposed changes", raw, "diff"));
    }
  } else if (!explain && !review) {
    section(answer, "Next step");
    answer.append(info("No patch was proposed. Check the evidence or ask a follow-up."));
  }
  if (review && report.findings.length) {
    section(answer, "Findings");
    for (const finding of report.findings) {
      const link = button("review-link", finding.title || locationLabel(finding));
      if (finding.severity) link.prepend(el("span", "severity sev-" + finding.severity, finding.severity));
      link.append(Studio.icon("arrow"));
      link.onclick = () => jump("code", cards.get(finding));
      answer.append(link);
    }
  }

  if (raw) {
    headline(code, report.fix_applied?.applied ? "Applied patch" : "Proposed patch");
    if (patch?.description) code.append(el("p", "copy", patch.description));
    showPatch(code, "code", codeBox(patch?.diff_verified ? "Verified diff" : "Unverified diff", raw, "diff"));
    if (patch?.rationale) code.append(el("p", "copy", patch.rationale));
  }
  if (raw) section(code, "Source locations");
  else headline(code, "Source locations");
  if (!verified.length) code.append(info("No source location could be verified on disk."));
  for (const finding of [...verified, ...hypotheses]) {
    if (finding === hypotheses[0]) section(code, "Unverified hypotheses");
    const card = findingCard(finding, id);
    cards.set(finding, card);
    code.append(card);
  }

  headline(evidence, "Investigation evidence");
  if (report.evidence_summary) evidence.append(el("p", "lead", report.evidence_summary));
  else evidence.append(info("No evidence summary was recorded."));
  const warnings = Array.from(new Set([...report.warnings, ...(report.fix_applied?.warnings || [])]));
  if (warnings.length) { section(evidence, "Warnings"); for (const text of warnings) evidence.append(info(text, "warn")); }
  if (report.needs_more_info.length) { section(evidence, "Missing information"); evidence.append(bulletList(report.needs_more_info)); }
  if (report.confidence_rationale) { section(evidence, "Confidence"); evidence.append(el("p", "copy", report.confidence_rationale)); }
  if (report.alternative_hypotheses.length) { section(evidence, "Alternative hypotheses"); evidence.append(bulletList(report.alternative_hypotheses)); }
  section(evidence, "Report details");
  const details = el("dl", "details");
  for (const [label, value] of [["ID", id], ["Project", report.project_root],
    ["Created", reportDate(report.created_at)?.toLocaleString()], ["Mode", modeTitle(status.investigation_type)],
    ["Backup files", report.fix_applied?.backup_paths.join("\n")]]) {
    if (value) details.append(el("dt", "", label), el("dd", "mono", value));
  }
  evidence.append(details);

  pick("answer");
  followUp(id);
}


saveButton.onclick = async () => {
  if (!active || saveButton.disabled) return;
  const target = active;
  saveButton.disabled = true;
  try {
    const res = await window.trace.saveReport(target);
    if (res.ok) toast("Markdown report saved.");
    else if (res.reason !== "canceled") toast(res.error || "Could not save the report.");
  } catch { toast("Could not save the report."); }
  finally { if (active === target) saveButton.disabled = false; }
};
byId("theme").onclick = Studio.switchTheme;
document.addEventListener("keydown", (event) => {
  if ((!event.ctrlKey && !event.metaKey) || event.isComposing) return;
  if (event.key.toLowerCase() === "s") { event.preventDefault(); saveButton.click(); }
  if (["1", "2", "3"].includes(event.key)) {
    const b = tabStrip.querySelectorAll<HTMLButtonElement>("button")[Number(event.key) - 1];
    if (b) { event.preventDefault(); b.click(); b.focus(); }
  }
});
let loaded = false;
function refreshArchive(): void {
  if (document.hidden || loaded) return;
  loaded = true;
  void archive.refresh();
}
document.addEventListener("visibilitychange", refreshArchive);
empty();
refreshArchive();
window.trace.onReport((raw) => {
  try {
    const status = normalizeStatus(raw);
    if (status.status === "running") { running(status); return; }
    if (status.investigation_id && active?.investigation_id === status.investigation_id &&
      status.status === active.status && status.report?.created_at === active.report?.created_at) return;
    if (status.report && applied.has(status.investigation_id)) {
      status.report.fix_applied = applied.get(status.investigation_id);
    }
    const fromRun = active?.status === "running";
    const known = Array.from(document.querySelectorAll<HTMLElement>(".history-item"))
      .some((item) => item.dataset.id === status.investigation_id);
    resetDocument(status);
    if (fromRun || !known) {
      loaded = false;
      refreshArchive();
    }
    if (status.status === "cancelled") {
      placeholder("Investigation cancelled", "Trace stopped before a report was ready.", "cancelled");
    } else if (status.status === "error" || !status.report) {
      const message = [status.error?.message, status.error?.hint].filter(Boolean).join(" ");
      placeholder("Investigation failed", message || "No report was returned for this request.", "error");
    } else buildReport(status);
  } catch (error) {
    resetDocument();
    placeholder("Could not display this report", (error as Error).message, "error");
  }
});
(window as unknown as { __resultsBooted: boolean }).__resultsBooted = true;
