// The main process owns investigations and streams the real agent events.
// Plain chat is a separate request type with no stages or file actions.
'use strict';
(function () {
  const bridge = window.trace, shell = window.TraceShell, panel = window.TracePanel;
  const ctl = window.TraceShellCtl;
  let running = false, currentId = null, lastId = null, pending = '';
  let epoch = 0;
  const stages = {
    receive: 'Starting…', screenshot: 'Capturing context…', context: 'Reading context…',
    project_root: 'Finding project…', error_extract: 'Reading error…', read_files: 'Reading files…',
    diagnostics: 'Running diagnostics…', model_analysis: 'Analyzing…',
    validate: 'Checking references…', report: 'Writing report…',
  };
  function setRunning(on) {
    running = on;
    ctl.setAskEnabled(!on);
  }
  function begin(id) {
    if (!id || currentId === id) return;
    currentId = id;
    panel.begin(id, pending || 'Investigation');
    ctl.starting();
  }
  function onStage(ev) {
    if (!ev?.investigation_id || (currentId && ev.investigation_id !== currentId)) return;
    if (!stages[ev.stage] || (!running && ev.stage !== 'receive')) return;
    // A follow-up can also originate in the results window.
    if (!running) { pending = 'Follow-up'; setRunning(true); }
    begin(ev.investigation_id);
    const phase = stages[ev.stage];
    const label = ev.message || phase;
    panel.activity({ stage: ev.stage, phase, label });
    shell.working('Trace', label);
  }
  function onReport(status) {
    if (!status || status.status === 'running') return;
    const id = status.investigation_id || currentId;
    if (currentId && id !== currentId) return;
    ++epoch;
    currentId = null;
    pending = '';
    setRunning(false);
    if (status.status === 'cancelled') {
      panel.finish('cancelled', id, 'Investigation cancelled.');
      shell.cancelled('Investigation cancelled');
      return;
    }
    const report = status.report;
    if (status.status !== 'done' || !report) {
      const message = status.error?.message || 'No report was returned for this request.';
      panel.finish('error', id, message);
      shell.error('Error', message);
      return;
    }
    lastId = id;
    const verified = Array.isArray(report.findings) ? report.findings.filter((f) => f?.verified === true).length : 0;
    const fixed = report.fix_applied;
    const warning = Array.isArray(report.warnings) && report.warnings[0];
    const summary = report.summary || 'The investigation is complete.';
    let message = summary;
    if (fixed?.applied === true) {
      const n = Array.isArray(fixed.applied_files) ? fixed.applied_files.length : 0;
      message = 'Patch applied. Backups kept. ' + summary;
      shell.done('Fixed', n ? 'Updated ' + n + (n === 1 ? ' file' : ' files') + ' · Backups kept' : 'Patch applied · Backups kept');
    } else if (warning && !verified) shell.warning('Review', warning);
    else shell.done('Done', verified ? verified + ' verified location' + (verified === 1 ? '' : 's') : 'No verified locations');
    panel.finish('done', id, message);
  }
  async function request(text, opts, parentId) {
    if (running) return { ok: false, reason: 'busy' };
    if (!text?.trim()) return { ok: false, reason: 'empty' };
    const ticket = ++epoch;
    pending = parentId ? 'Follow-up' : opts.investigation_type === 'review' ? 'Code review'
      : opts.investigation_type === 'explain' ? 'Explanation' : 'Investigation';
    setRunning(true);
    shell.working('Trace', 'Starting ' + pending.toLowerCase() + '…', 'thinking');
    let res;
    try {
      const payload = text.trim().slice(0, 8000);
      res = await (parentId ? bridge.followUp(parentId, payload) : bridge.submit(payload, opts));
    } catch { res = { ok: false, reason: 'unavailable' }; }
    // The server can finish or start streaming before the IPC reply lands.
    // Never reset a populated rail, or move a completed run back to "busy".
    if (ticket !== epoch) return res;
    if (res?.ok && res.id) { begin(res.id); return res; }
    pending = '';
    setRunning(false);
    shell.error('Error', res?.reason === 'busy' ? 'A request is already running.' : 'Could not start this request.');
    return { ok: false, reason: res?.reason || 'unavailable' };
  }
  function talk(text, opts) {
    return request(text, { ...opts, investigation_type: 'explain', autoFix: false }, lastId);
  }
  async function chat(text, history) {
    if (running) return { ok: false, reason: 'busy' };
    if (!text?.trim()) return { ok: false, reason: 'empty' };
    setRunning(true);
    shell.working('Trace', 'Thinking about your question…', 'thinking');
    let res;
    try { res = await bridge.chat(text.trim().slice(0, 8000), history.slice(-10)); }
    catch { res = { ok: false, reason: 'unavailable' }; }
    if (!currentId) {
      setRunning(false);
      if (res?.ok) shell.idle();
      else shell.error('Error', res?.error || 'Could not send this message.');
    }
    return res;
  }
  async function cancel() {
    if (!currentId) return { ok: false };
    try { return await bridge.cancel(); }
    catch { return { ok: false }; }
  }
  window.TraceDriver = {
    submit: (text, opts) => request(text, opts || {}, null), talk, chat, cancel,
    resetContext() { lastId = null; },
    state: () => ({ running, id: currentId, last: lastId }),
  };
  if (bridge) {
    bridge.onStage(onStage);
    bridge.onReport(onReport);
    bridge.onBackend((info) => {
      if (!info.ok) shell.backendUnavailable(info.message || 'Backend unavailable.');
    });
  } else shell.backendUnavailable('Open the Trace desktop app to connect.');
  setRunning(false);
})();
