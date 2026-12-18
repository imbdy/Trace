// The command bar has one visible surface at a time. Keep the other views
// mounted so an accidental fold or a trip to settings never loses a draft.
'use strict';
(function () {
  const $ = (id) => document.getElementById(id);
  const bridge = window.trace;
  const face = window.TraceFace;
  const leaf = $('leaf'), sill = $('sill'), workspace = $('workspace');
  const wrap = $('hearth-wrap'), ask = $('ask-text'), quick = $('talk-text');
  const chat = $('chat-input'), fix = $('ask-fix'), settings = $('provider-settings');
  const motion = Studio.motion;
  let view = 'compact', busy = false, chatting = false, settle, noteTimer;
  let projectPath = '', capture = false;
  let status = { title: 'Ready', sub: '', tone: '' };
  const modes = {
    debug: ['Investigate', 'Describe a bug or paste a traceback…', 'New investigation'],
    explain: ['Explain', 'What code would you like to understand?', 'Explain how the code works'],
    review: ['Review', 'Which file or behavior should Trace review?', 'Review risks and code quality'],
  };
  const mode = () => document.querySelector('#ask-mode input:checked').value;
  const focus = (el) => el?.focus({ preventScroll: true });
  const wire = (id, fn) => $(id).addEventListener('click', (e) => { e.stopPropagation(); fn(); });

  // Resize the native window once per actual content change. Reveal inside
  // those bounds, then shrink the hit area only after the closing animation.
  let width = 0, height = 0, closing = false;
  function fit() {
    if (closing || !bridge) return;
    const w = sill.offsetWidth, h = sill.offsetHeight;
    if (width === w && height === h) return;
    width = w; height = h;
    bridge.resize(w, h);
  }
  new ResizeObserver(fit).observe(sill);
  const animations = new Set();
  function animate(node, from, to, duration, end) {
    const anim = node.animate([from, to], { duration, easing: 'cubic-bezier(.22,1,.36,1)' });
    animations.add(anim);
    anim.onfinish = () => { animations.delete(anim); end?.(); };
  }
  function stopAnimations() {
    for (const anim of animations) { anim.onfinish = null; anim.cancel(); }
    animations.clear();
    closing = false;
  }
  function unfold(open, done) {
    if (motion.matches || document.hidden) { done?.(); return; }
    const travel = (leaf.offsetWidth - 380) / 2;
    const time = open ? 315 : 195;
    const run = (node, small, large, end) =>
      animate(node, open ? small : large, open ? large : small, time, end);
    for (const node of [wrap, $('face-side'), $('face-btns')]) {
      const x = node === $('face-btns') ? -travel : travel;
      run(node, { transform: 'translateX(' + x + 'px)' }, { transform: 'translateX(0)' });
    }
    run(leaf.querySelector('.wave'), { opacity: 0 }, { opacity: 1 });
    run(workspace, { opacity: 0, transform: 'translateY(-9px)' }, { opacity: 1, transform: 'translateY(0)' });
    run(leaf, { clipPath: 'inset(0 ' + travel + 'px calc(100% - 76px) round 19px)' },
      { clipPath: 'inset(0 0 0 round 21px)' }, done);
  }
  function syncStatus() {
    const compact = view === 'compact';
    const followUp = window.TraceDriver?.state().last;
    quick.placeholder = followUp ? 'Ask a follow-up…' : 'Quick question…';
    quick.title = followUp ? 'Ask about the last investigation' : 'Start a read-only explanation';
    const showQuick = compact && !busy && (!status.tone || document.activeElement === quick);
    $('talk-row').hidden = !showQuick;
    $('leaf-sub').hidden = showQuick;
    $('leaf-status').textContent = status.title;
    $('leaf-glow').className = status.tone;
    const sub = $('leaf-sub');
    sub.textContent = status.sub || (view === 'settings' ? 'Provider settings'
      : view === 'chat' ? 'Conversation' : modes[mode()][2]);
    sub.title = sub.textContent;
  }
  function say(mood, title, sub, tone = '') {
    clearTimeout(settle);
    clearTimeout(noteTimer);
    $('ask-help').textContent = '';
    status = { title, sub, tone };
    face.setState(mood);
    syncStatus();
  }
  function notice(text) {
    clearTimeout(noteTimer);
    $('ask-help').textContent = text;
    $('leaf-sub').hidden = false;
    $('talk-row').hidden = true;
    $('leaf-sub').textContent = text;
    noteTimer = setTimeout(() => { $('ask-help').textContent = ''; syncStatus(); }, 3600);
  }
  function setView(next, keyboard = false) {
    const compact = next === 'compact';
    const wasCompact = view === 'compact';
    if (wasCompact && compact) return;
    const opening = wasCompact && !closing;
    stopAnimations();
    if (view === 'settings' && next !== view) resetSettings();
    view = next;
    const fold = $('leaf-fold');
    for (const btn of [wrap, fold]) {
      btn.title = compact ? 'Open workspace' : 'Fold workspace (Esc)';
      btn.setAttribute('aria-expanded', String(!compact));
      btn.setAttribute('aria-label', btn.title);
      if (btn === wrap) btn.title += ' · Drag to move · Ctrl+0 to reset';
    }
    $('leaf-chat').setAttribute('aria-pressed', String(next === 'chat'));
    $('leaf-settings').setAttribute('aria-pressed', String(next === 'settings'));
    if (compact) {
      if (keyboard || workspace.contains(document.activeElement)) focus(wrap);
      workspace.inert = true;
      closing = true;
      unfold(false, () => {
        closing = false;
        workspace.hidden = true;
        leaf.dataset.view = view;
        leaf.classList.remove('open');
        syncStatus();
        fit();
      });
      return;
    }
    leaf.dataset.view = next;
    leaf.classList.add('open');
    workspace.hidden = false;
    workspace.inert = false;
    $('leaf-body').hidden = next !== 'workspace';
    $('chat').hidden = next !== 'chat';
    settings.hidden = next !== 'settings';
    workspace.scrollTop = 0;
    if (next === 'settings') loadSettings();
    face.wake();
    syncStatus();
    fit();
    if (opening) unfold(true);
    if (next === 'chat') {
      if (!$('chat-log').childElementCount) addMessage('trace', 'What are you working on?');
      scrollChat();
      focus(chat);
    } else if (next === 'settings') focus($('provider-kind'));
    else focus($('live').hidden ? ask : busy ? $('ctl-cancel') : $('verdict-open'));
  }

  function updateMode() {
    const current = mode(), writing = current === 'debug' && fix.checked;
    $('ask-send').querySelector('span').textContent = writing ? 'Investigate & fix' : modes[current][0];
    ask.placeholder = modes[current][1];
    $('ask-fix-row').hidden = current !== 'debug';
    $('mode-hint').textContent = writing ? 'Verified patch only · Backup kept'
      : current === 'debug' ? '' : 'Read-only investigation';
    syncStatus();
  }
  $('ask-mode').addEventListener('change', () => {
    fix.checked = false;
    updateMode();
    face.blink();
  });
  fix.addEventListener('change', updateMode);

  const api = {
    idle(msg) { say('idle', 'Ready', msg || ''); },
    working(title, msg, mood) { say(mood || 'working', 'Working', msg, 'working'); },
    done(title, msg, count, mood) {
      say(mood || 'success', title, msg, 'done');
      settle = setTimeout(() => api.idle(), 6500);
    },
    error(title, msg) {
      say('error', 'Error', msg, 'error');
      settle = setTimeout(() => api.idle(), 8000);
    },
    warning(title, msg) {
      say('warning', 'Review', msg, 'warning');
      settle = setTimeout(() => api.idle(), 8000);
    },
    backendUnavailable(msg) { say('backend_unavailable', 'Offline', msg, 'error'); },
    cancelled(msg) {
      say('cancelled', 'Stopped', msg);
      settle = setTimeout(() => api.idle(), 3000);
    },
    expand() { setView('workspace'); },
    collapse(keyboard) { setView('compact', keyboard); },
    toggle() { view === 'compact' ? api.expand() : api.collapse(true); },
  };
  window.TraceShell = api;

  // A short pointer gesture gets one reaction. Let the face track at most
  // once per paint, even when a high-polling mouse is used.
  face.attach($('hearth'));
  face.armSleep(60000);
  let frame = 0, latest;
  window.addEventListener('pointermove', (e) => {
    if (motion.matches) return;
    latest = e;
    if (!frame) frame = requestAnimationFrame(() => {
      frame = 0;
      const b = wrap.getBoundingClientRect();
      face.setCursor((latest.clientX - b.left - b.width / 2) / 235,
        (latest.clientY - b.top - b.height / 2) / 185);
    });
  }, { passive: true });
  wrap.addEventListener('pointerenter', () => { face.wake(); face.setHover(true); });
  wrap.addEventListener('pointerdown', () => { if (!motion.matches) face.poke(0, .18); });
  const header = $('face-row');
  let drag, moved = false, moveFrame = 0;
  header.addEventListener('pointerdown', (e) => {
    if (e.button !== 0 || !bridge?.move || e.target.closest('input,button:not(#hearth-wrap)')) return;
    moved = false;
    drag = { x: e.screenX, y: e.screenY };
    e.target.setPointerCapture(e.pointerId);
    bridge.move('start');
  });
  header.addEventListener('pointermove', (e) => {
    if (!drag || (!moved && Math.hypot(e.screenX - drag.x, e.screenY - drag.y) < 5)) return;
    moved = true;
    header.classList.add('dragging');
    if (!moveFrame) moveFrame = requestAnimationFrame(() => { moveFrame = 0; bridge.move('move'); });
  });
  header.addEventListener('lostpointercapture', () => {
    if (!drag) return;
    drag = null;
    cancelAnimationFrame(moveFrame);
    moveFrame = 0;
    header.classList.remove('dragging');
    bridge.move(moved ? 'end' : 'cancel');
  });
  header.addEventListener('click', (e) => {
    if (moved && e.detail && !e.target.closest('button:not(#hearth-wrap),input')) e.stopPropagation();
    moved = false;
  }, true);
  wire('hearth-wrap', () => { if (!motion.matches) face.pokeReact(); api.toggle(); });
  leaf.addEventListener('click', (e) => {
    if (view === 'compact' && !e.target.closest('button,textarea,input,select,label,a')) api.expand();
  });
  function showSection(section) { setView(view === section ? 'workspace' : section); }
  wire('leaf-fold', api.toggle);
  wire('leaf-chat', () => showSection('chat'));
  wire('leaf-settings', () => showSection('settings'));
  wire('ctl-hide', () => bridge.hide());
  for (const button of document.querySelectorAll('.back')) button.addEventListener('click', api.expand);
  async function openResults() {
    try {
      if ((await bridge.showResults()).ok) api.collapse();
      else notice('No results available yet.');
    } catch { notice('Could not open results.'); }
  }
  wire('ctl-results', openResults);
  let lastRequest = '';
  function compose() {
    if (!busy) {
      window.TracePanel.reset();
      api.idle();
    }
    api.expand();
  }
  wire('new-run', () => {
    if ($('live').dataset.state !== 'done' && !ask.value) ask.value = lastRequest;
    compose();
  });
  bridge?.onCompose?.(compose);
  bridge?.onReading?.(() => {
    if (view === 'workspace' && !$('live').hidden && !busy) api.collapse();
  });
  bridge?.onForget?.((id) => {
    const driver = window.TraceDriver;
    if (!id || driver.state().last === id) driver.resetContext();
    if (!busy && (!id || window.TracePanel.invId() === id)) {
      window.TracePanel.reset();
      api.idle();
    }
  });
  window.addEventListener('keydown', (e) => {
    if (e.isComposing) return;
    if ((e.ctrlKey || e.metaKey) && e.key === '0') {
      e.preventDefault();
      bridge?.move?.('reset');
    } else if (e.key === 'Escape') {
      if (view === 'chat' || view === 'settings') api.expand();
      else api.collapse(true);
    } else if ((e.ctrlKey || e.metaKey) && ['h', ','].includes(e.key.toLowerCase())) {
      e.preventDefault();
      if (e.key === ',') showSection('settings');
      else openResults();
    }
  });

  function setProject(path) {
    if (projectPath !== path) window.TraceDriver?.resetContext();
    projectPath = path || '';
    const button = $('project');
    button.querySelector('span').textContent = projectPath.split(/[\\/]/).filter(Boolean).pop() || projectPath || 'Choose project';
    button.title = projectPath || 'Use the default working directory or choose a project folder';
    button.classList.toggle('selected', !!projectPath);
    $('clear-project').hidden = !projectPath;
  }
  async function project(action) {
    if (!bridge?.project) return;
    try { setProject(await bridge.project(action)); }
    catch { notice('Could not open the project folder picker.'); }
  }
  function setCapture(on) {
    capture = on;
    $('screenshot').setAttribute('aria-pressed', String(on));
    $('screenshot').lastChild.textContent = on ? 'Screenshot on' : 'Screenshot off';
  }
  wire('project', () => project('pick'));
  wire('clear-project', () => project('clear'));
  wire('screenshot', () => setCapture(!capture));
  project();

  function setAskEnabled(on) {
    busy = !on;
    stopTyping();
    for (const input of [ask, $('ask-send'), quick, $('talk-send'), $('chat-send'), fix]) input.disabled = busy;
    for (const button of document.querySelectorAll('#ask-mode input, .context-row button')) button.disabled = busy;
    $('ctl-cancel').disabled = on || chatting || !window.TraceDriver?.state().id;
    $('ctl-cancel').hidden = on;
    chat.placeholder = busy && !chatting ? 'You can send after the investigation…' : 'Message Trace…';
    syncStatus();
  }
  function starting() {
    $('ctl-cancel').textContent = 'Cancel';
    $('ctl-cancel').prepend(Studio.icon('stop'));
    $('ctl-cancel').disabled = false;
    if (view === 'workspace' && workspace.contains(document.activeElement) === false) focus($('ctl-cancel'));
  }
  function doSubmit(text) {
    return window.TraceDriver.submit(text, {
      autoFix: mode() === 'debug' && fix.checked,
      includeScreenshot: capture,
      investigation_type: mode(),
    });
  }
  function doCancel() { return window.TraceDriver.cancel(); }
  async function submit(input) {
    if (busy) return;
    const text = input.value.trim();
    if (!text) { focus(input); return; }
    lastRequest = text;
    const result = await (input === ask ? doSubmit(text) : window.TraceDriver.talk(text));
    if (result?.ok && result.id) {
      input.value = '';
      setCapture(false);
      if (input === ask) { fix.checked = false; updateMode(); }
      return;
    }
    if (result?.ok && !result.id) return;
    if (result?.reason === 'busy') notice('A request is already running.');
    else if (result?.reason === 'backend_down') notice('Backend offline. Check the connection and try again.');
    else notice('Could not start. Your request is still here.');
    if (view === 'workspace' && !$('compose').hidden) focus(ask);
  }
  wire('ask-send', () => submit(ask));
  wire('talk-send', () => submit(quick));
  wire('ctl-cancel', async () => {
    const pending = doCancel();
    const button = $('ctl-cancel');
    button.disabled = true;
    button.textContent = 'Stopping…';
    if (!(await pending)?.ok && busy) {
      starting();
      notice('Could not stop this request. Try again.');
    }
  });
  wire('chat-send', chatSend);
  let typingTimer, typing = false;
  function stopTyping() {
    clearTimeout(typingTimer);
    if (typing) face.setTyping(false);
    typing = false;
  }
  for (const input of [ask, quick, chat]) {
    input.addEventListener('keydown', (e) => {
      if (e.key === 'Enter' && !e.shiftKey && !e.isComposing) {
        e.preventDefault();
        if (e.repeat) return;
        stopTyping();
        if (input === chat) chatSend();
        else submit(input);
      }
    });
    input.addEventListener('input', () => {
      if (busy || status.tone) return;
      face.wake();
      if (!typing) { typing = true; face.setTyping(true); }
      clearTimeout(typingTimer);
      typingTimer = setTimeout(stopTyping, 750);
    });
    input.addEventListener('blur', stopTyping);
  }

  // The chat API receives previous turns separately. Do not count a
  // greeting, an error, or the current question as previous conversation.
  const turns = [];
  function scrollChat() {
    const box = $('chat-scroll');
    box.scrollTop = box.scrollHeight;
  }
  function addMessage(kind, text) {
    const row = document.createElement('div');
    row.className = 'msg ' + kind;
    const who = document.createElement('span');
    who.className = 'who';
    who.textContent = kind === 'me' ? 'You' : 'Trace';
    const content = document.createElement('div');
    content.className = 'say';
    content.textContent = text;
    row.append(who, content);
    $('chat-log').appendChild(row);
  }
  async function chatSend() {
    const text = chat.value.trim();
    if (!text || busy) return;
    stopTyping();
    chatting = true;
    chat.value = '';
    addMessage('me', text);
    $('chat-pending').hidden = false;
    scrollChat();
    focus(chat);
    const res = await window.TraceDriver.chat(text, turns.slice(-10));
    chatting = false;
    const box = $('chat-scroll');
    const nearEnd = box.scrollHeight - box.scrollTop - box.clientHeight < 32;
    $('chat-pending').hidden = true;
    if (res?.ok && res.reply) {
      turns.push({ role: 'user', content: text }, { role: 'assistant', content: res.reply });
      if (turns.length > 10) turns.splice(0, 2);
      addMessage('trace', res.reply);
    } else {
      addMessage('err', res?.error || 'Could not send. Check the model connection and try again.');
      if (!chat.value) chat.value = text;
    }
    if (nearEnd) scrollChat();
  }

  // A response belongs to the provider and endpoint it was sent to. Never
  // leave credentials or a stale test result in a newly opened settings form.
  const kind = $('provider-kind'), model = $('provider-model'), base = $('provider-base');
  const key = $('provider-key'), list = $('provider-model-options'), badge = $('provider-test-result');
  const providerState = $('provider-status');
  const providerControls = settings.querySelectorAll('input, select, .settings-actions button');
  let revision = 0, operation = 0;
  function providerFields() {
    $('provider-base-row').hidden = kind.value === 'ollama';
    model.placeholder = kind.value === 'ollama' ? 'e.g. qwen2.5-coder:7b' : 'Model name';
    list.replaceChildren();
  }
  function resetSettings() {
    revision++;
    operation++;
    providerControls.forEach((node) => node.disabled = false);
    key.value = base.value = model.value = '';
    key.placeholder = 'Optional';
    badge.hidden = true;
    badge.textContent = '';
    providerState.textContent = '';
    providerFields();
  }
  async function loadSettings() {
    resetSettings();
    providerState.textContent = 'Loading…';
    const rev = revision;
    const config = await bridge.getProviderConfig().catch(() => null);
    if (rev !== revision) return;
    if (!config) { providerState.textContent = 'Connection unavailable'; return; }
    kind.value = config.provider === 'openai-compatible' ? config.provider : 'ollama';
    model.value = config.ollama_model || config.model || '';
    base.value = config.api_base || '';
    if (config.has_api_key) key.placeholder = 'Existing key · Leave blank to keep';
    providerFields();
    providerState.textContent = model.value ? 'Configured' : 'Choose a model';
  }
  for (const input of [kind, model, base, key]) input.addEventListener('input', () => {
    revision++;
    if (input === kind) resetSettings();
    if (input === base) { list.replaceChildren(); key.value = ''; key.placeholder = 'Optional'; }
    badge.hidden = true;
    providerState.textContent = 'Unsaved changes';
  });
  function feedback(style, message) {
    badge.className = style;
    badge.hidden = false;
    badge.textContent = message;
  }
  async function configure(action) {
    const params = { provider: kind.value, model: model.value.trim(), api_base: base.value.trim(), api_key: key.value.trim() };
    if (action !== 'models' && !params.model) {
      feedback('fail', 'Enter a model name or load the available models.');
      focus(model);
      return;
    }
    if (params.provider === 'openai-compatible' && (!params.api_base || !base.validity.valid)) {
      feedback('fail', 'Enter the provider’s API base URL.');
      focus(base);
      return;
    }
    const token = ++operation;
    revision++;
    const actions = {
      models: ['listModels', 'Loading models…'],
      test: ['testProviderConnection', 'Testing connection…'],
      save: ['configureProvider', 'Saving connection…'],
    };
    const [fn, label] = actions[action];
    providerControls.forEach((node) => node.disabled = true);
    feedback('testing', label);
    try {
      const res = await bridge[fn](params);
      if (token !== operation) return;
      if (!res?.ok) { feedback('fail', res?.error || 'Connection failed. Check the provider details.'); return; }
      if (action === 'models') {
        const models = Array.isArray(res.models) ? res.models : [];
        list.replaceChildren(...models.map((name) => new Option(name, name)));
        if (!models.length) { feedback('fail', 'This provider returned no models.'); return; }
        if (!model.value) { model.value = models[0]; providerState.textContent = 'Unsaved changes'; }
        feedback('ok', models.length + (models.length === 1 ? ' model available.' : ' models available. Select one in Model.'));
      } else if (action === 'test') {
        const latency = Number.isFinite(res.latency_ms) ? ' · ' + res.latency_ms + ' ms' : '';
        feedback('ok', 'Connected' + latency);
      } else {
        if (key.value) key.placeholder = 'Existing key · Leave blank to keep';
        key.value = '';
        providerState.textContent = 'Saved';
        feedback('ok', 'Connection saved. Test the connection to check the model.');
      }
    } catch {
      if (token === operation) feedback('fail', 'Could not reach Trace. Check the backend connection.');
    } finally {
      if (token === operation) {
        providerControls.forEach((node) => node.disabled = false);
        focus(action === 'models' ? model : $('provider-' + action));
      }
    }
  }
  for (const action of ['models', 'test', 'save']) wire('provider-' + action, () => configure(action));
  window.TraceShellCtl = { setAskEnabled, starting };
  updateMode();
  api.idle();
  wrap.title = 'Open workspace · Drag to move · Ctrl+0 to reset';
  fit();
  setTimeout(() => { if (!busy && !typing && !document.hidden) face.greet(); }, 450);
})();
