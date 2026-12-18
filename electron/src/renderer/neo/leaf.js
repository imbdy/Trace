// Only stages seen on the bridge are marked. Parallel branches may arrive
// out of order or be skipped, so a numbered high-water mark is inaccurate.
'use strict';
(function () {
  const $ = (id) => document.getElementById(id);
  const live = $('live'), log = $('live-log'), verdict = $('verdict');
  const stageNodes = Array.from($('stitch').querySelectorAll('.st'));
  const stepOf = {
    screenshot: 'capture', context: 'capture',
    project_root: 'inspect', read_files: 'inspect', diagnostics: 'inspect',
    error_extract: 'analyze', model_analysis: 'analyze',
    validate: 'verify', report: 'report',
  };
  let current = null, active = '', lastLine = '';
  const seen = new Set();

  function paint(state) {
    for (const node of stageNodes) {
      const step = node.dataset.s;
      const here = step === active;
      const reached = seen.has(step);
      const tick = reached && (step === 'report' ? state === 'done' : (!here || state === 'done'));
      const now = here && state === 'running';
      node.classList.toggle('tick', tick);
      node.classList.toggle('now', now);
      node.classList.toggle('interrupted', here && !tick && !now);
      if (now) node.setAttribute('aria-current', 'step');
      else node.removeAttribute('aria-current');
      node.setAttribute('aria-label', node.textContent + (now ? ', in progress' : tick ? ', completed'
        : reached ? ', interrupted' : ', not observed'));
    }
  }
  function reset() {
    current = null;
    active = lastLine = '';
    seen.clear();
    live.hidden = true;
    live.dataset.state = '';
    verdict.hidden = true;
    log.replaceChildren();
    $('compose').hidden = false;
  }
  function begin(id, title) {
    if (current === id && !live.hidden) return;
    reset();
    current = id;
    $('compose').hidden = true;
    live.hidden = false;
    log.hidden = false;
    $('live-title').textContent = title || 'Investigation';
    $('live-phase').textContent = 'Starting…';
    paint('running');
  }
  function activity(info) {
    if (!current || !info) return;
    const step = stepOf[info.stage];
    if (step && step !== active) {
      active = step;
      seen.add(step);
      paint('running');
    }
    if (info.phase && $('live-phase').textContent !== info.phase) $('live-phase').textContent = info.phase;
    if (info.label && info.label !== lastLine) {
      const row = document.createElement('div');
      row.className = 'll';
      row.textContent = row.title = lastLine = String(info.label).slice(0, 500);
      log.append(row);
      if (log.childElementCount > 3) log.firstElementChild.remove();
    }
  }
  function finish(state, id, message) {
    if (live.hidden || id !== current) begin(id, 'Investigation');
    live.dataset.state = state;
    if (state === 'done') seen.add('report');
    paint(state);
    $('live-phase').textContent = state === 'done' ? 'Complete' : state === 'cancelled' ? 'Cancelled' : 'Failed';
    log.hidden = true;
    verdict.hidden = false;
    $('verdict-line').textContent = message;
    $('verdict-open').hidden = state === 'cancelled' || !id;
    $('new-run').lastChild.textContent = state === 'done' ? 'New investigation' : 'Try again';
    if (live.getClientRects().length && (document.activeElement === document.body || live.contains(document.activeElement))) {
      ($('verdict-open').hidden ? $('new-run') : $('verdict-open')).focus({ preventScroll: true });
    }
  }
  $('verdict-open').addEventListener('click', async () => {
    try {
      if ((await window.trace.showResults()).ok) window.TraceShell.collapse();
      else $('live-phase').textContent = 'Report unavailable';
    } catch { $('live-phase').textContent = 'Could not open results'; }
  });
  window.TracePanel = { reset, begin, activity, finish, invId: () => current };
})();
