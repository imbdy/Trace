// This sidebar survives report switches. Only a changed query or a changed
// journal needs a list refresh. Keep the previous page visible during I/O.
function createArchive(onRemoved: (id: string) => void) {
  const bar = byId("archive");
  const list = bar.querySelector(".history-list") as HTMLElement;
  const search = byId("search") as HTMLInputElement;
  const toggle = byId("archive-toggle");
  const counter = byId("history-count");
  const clear = bar.querySelector(".history-clear") as HTMLButtonElement;
  const confirm = byId("confirm");
  const remove = byId("remove") as HTMLButtonElement;
  const narrow = matchMedia("(max-width: 875px)");
  let visible = !narrow.matches;
  let current = "", pending = "", removing = false;
  let timer = 0, token = 0, limit = 50;

  function show(open: boolean): void {
    visible = open;
    document.body.classList.toggle("with-archive", open);
    toggle.setAttribute("aria-expanded", String(open));
    bar.inert = !open;
    byId("document").inert = open && narrow.matches;
    if (!open) {
      if (bar.contains(document.activeElement)) toggle.focus();
      dismiss();
    }
  }
  show(visible);
  narrow.addEventListener("change", () => show(!narrow.matches));
  toggle.onclick = () => show(!visible);
  byId("scrim").onclick = () => show(false);
  byId("new").onclick = () => {
    if (narrow.matches) show(false);
    window.trace.showComposer();
  };

  function dismiss(): void {
    if (removing) return;
    pending = "";
    confirm.hidden = true;
    byId("archive-footer").hidden = false;
  }
  function ask(id: string, summary: string): void {
    if (removing) return;
    pending = id;
    byId("confirm-label").textContent = id
      ? `Delete “${shortText(summary, 60)}” from history?`
      : "Delete all saved investigations? This cannot be undone.";
    remove.textContent = id ? "Delete" : "Delete all";
    confirm.hidden = false;
    byId("archive-footer").hidden = true;
    byId("keep").focus();
  }
  byId("keep").onclick = () => { dismiss(); search.focus(); };
  clear.onclick = () => ask("", "");
  remove.onclick = async () => {
    const id = pending;
    removing = remove.disabled = true;
    const result = await (id ? window.trace.deleteHistory(id) : window.trace.clearHistory()).catch(() => null);
    removing = remove.disabled = false;
    dismiss();
    if (result?.ok) {
      onRemoved(id);
      await refresh();
    } else toast(result?.error || "Could not remove history.");
    if (visible) search.focus();
  };

  function select(id: string): void {
    current = id;
    for (const item of list.querySelectorAll<HTMLButtonElement>(".history-item")) {
      if (item.dataset.id === current) item.setAttribute("aria-current", "true");
      else item.removeAttribute("aria-current");
    }
  }
  async function open(id: string): Promise<void> {
    if (removing || !id) return;
    dismiss();
    const response = await window.trace.showHistory(id).catch(() => null);
    if (response?.ok) {
      if (narrow.matches) show(false);
    } else if (response?.reason !== "superseded") {
      toast("Could not open this investigation.");
      void refresh();
    }
  }

  function entry(item: Record<string, unknown>): HTMLElement {
    const id = asString(item.investigation_id);
    const summary = asString(item.summary).trim() || asString(item.request_text_preview).trim() ||
      (item.status === "cancelled" ? "Cancelled investigation" : item.status === "error" ? "Failed investigation" : "Investigation");
    const mode = modeTitle(item.investigation_type);
    const row = el("div", "history-card");
    const selectItem = button("history-item");
    selectItem.dataset.id = id;
    const date = reportDate(item.created_at);
    const label = date?.toLocaleDateString(undefined, { month: "short", day: "numeric",
      year: date.getFullYear() === new Date().getFullYear() ? undefined : "numeric" }) || "";
    const meta = el("span", "history-date");
    const kind = item.status === "cancelled" ? "Cancelled" : item.status === "error" ? "Failed"
      : item.follow_up_of ? "Follow-up" : mode;
    meta.append(Studio.icon(mode === "Debug" ? "debug" : mode === "Explain" ? "explain" : "review"),
      kind, el("span", "", label));
    selectItem.append(el("span", "history-summary", summary), meta);
    selectItem.title = [summary, asString(item.project_dir), date?.toLocaleString()].filter(Boolean).join("\n");
    selectItem.onclick = () => void open(id);
    const del = button("history-delete icon-btn");
    del.title = "Delete from history";
    del.setAttribute("aria-label", `Delete “${shortText(summary, 60)}” from history`);
    del.append(Studio.icon("trash"));
    del.onclick = () => ask(id, summary);
    row.append(selectItem, del);
    return row;
  }

  async function refresh(resetScroll = false): Promise<void> {
    clearTimeout(timer);
    const ticket = ++token;
    const query = search.value.trim();
    list.setAttribute("aria-busy", "true");
    const entries = await window.trace.history(query, query ? 5000 : limit).catch(() => null);
    if (ticket !== token) return;
    list.removeAttribute("aria-busy");
    const scroll = list.scrollTop;
    const fragment = document.createDocumentFragment();
    clear.disabled = !entries?.length || !!query;
    if (!entries?.length) {
      const state = el("div", "history-state");
      state.append(el("p", "", !entries ? "History unavailable" : query ? "No matches" : "No saved investigations"));
      if (!entries || query) {
        const retry = button("plain", !entries ? "Retry" : "Clear search");
        retry.onclick = () => { if (entries) search.value = ""; void refresh(true); };
        state.append(retry);
      }
      fragment.append(state);
      counter.textContent = "";
    } else {
      const shown = entries.slice(0, limit);
      for (const item of shown) {
        if (item && asString(item.investigation_id)) fragment.append(entry(item));
      }
      const moreAvailable = limit < 5000 && (query ? entries.length > limit : entries.length >= limit);
      counter.textContent = `${shown.length}${moreAvailable ? "+" : ""} ${query ? (shown.length === 1 ? "result" : "results") : "saved"}`;
      if (moreAvailable) {
        const more = button("history-more plain", "Show older");
        more.onclick = () => {
          const start = limit;
          limit += 50;
          void refresh().then(() => list.querySelectorAll<HTMLButtonElement>(".history-item")[start]?.focus());
        };
        fragment.append(more);
      }
    }
    const prior = document.activeElement as HTMLElement;
    const previousId = prior?.dataset.id;
    list.replaceChildren(fragment);
    select(current);
    list.scrollTop = resetScroll ? 0 : scroll;
    if (previousId) Array.from(list.querySelectorAll<HTMLButtonElement>(".history-item"))
      .find((item) => item.dataset.id === previousId)?.focus({ preventScroll: true });
  }

  search.oninput = () => {
    token++;
    dismiss();
    clearTimeout(timer);
    limit = 50;
    timer = window.setTimeout(() => void refresh(true), 210);
  };
  search.onkeydown = (e) => {
    if (e.key === "ArrowDown" || e.key === "Enter") {
      e.preventDefault();
      list.querySelector<HTMLButtonElement>(".history-item")?.focus();
    }
  };
  list.onkeydown = (e) => {
    if (e.key !== "ArrowDown" && e.key !== "ArrowUp") return;
    const items = Array.from(list.querySelectorAll<HTMLElement>(".history-item"));
    const index = items.indexOf(document.activeElement as HTMLElement);
    if (index < 0) return;
    e.preventDefault();
    (items[index + (e.key === "ArrowDown" ? 1 : -1)] || (e.key === "ArrowUp" ? search : items[index])).focus();
  };
  document.addEventListener("keydown", (e) => {
    if (e.isComposing) return;
    if (e.key === "Escape") {
      if (!confirm.hidden) { e.preventDefault(); dismiss(); search.focus(); }
      else if (document.activeElement === search && search.value) return;
      else if (visible && narrow.matches) show(false);
    }
    if (!(e.ctrlKey || e.metaKey) || e.altKey) return;
    switch (e.key.toLowerCase()) {
      case "k": show(true); search.focus(); search.select(); break;
      case "b": show(!visible); break;
      case "n": byId("new").click(); break;
      default: return;
    }
    e.preventDefault();
  });
  return { refresh, select, open, search: () => { show(true); search.focus(); } };
}
