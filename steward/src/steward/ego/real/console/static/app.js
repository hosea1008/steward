/** Poll robot state, conversations and fresh frames. Only Agent replies use Markdown. */
import {t} from './i18n.js';
const $ = id => document.getElementById(id);
for (const node of document.querySelectorAll('[data-i18n]')) node.textContent = t(node.dataset.i18n);
for (const node of document.querySelectorAll('[data-placeholder]')) node.placeholder = t(node.dataset.placeholder);
for (const node of document.querySelectorAll('[data-label]')) node.setAttribute('aria-label', t(node.dataset.label));
let profiles = [], state = null, cursor = 0, events = [], cameras = new Map(), generation = -1, busy = false, stopped = false;
let taskOwner = null;
let stopping = false;
const stopReports = new Map();
let posePanel;
function updatePose(s) {
  const card = $('pose-card');
  const active = s.phase === 'connected' && s.config?.arm_pose && s.agent?.motion;
  card.hidden = !active;
  if (active && !posePanel) {
    posePanel = import('./arm-pose.js').then(module => module.mountPose()).catch(e => {
      $('pose-error').textContent = e.message;
      return null;
    });
  }
  posePanel?.then(panel => panel?.connect(active && !stopped ? s.generation : null));
}
let contextBase = null, contextDirty = false, contextSaving = false;
let skillGeneration = -1, enablingArms = false;
const skillEditors = new Map();
const levels = {DEBUG: 0, INFO: 1, WARNING: 2, ERROR: 3};
const time = value => new Date(value * 1000).toLocaleTimeString('zh-CN', {hour12: false});
function el(tag, className, text) { const n = document.createElement(tag); n.className = className; if (text !== undefined) n.textContent = text; return n; }
function error(message) { $('error').textContent = message; $('error').hidden = !message; }
async function api(path, body, timeoutMs = 60000) {
  const response = await fetch(path, {cache: 'no-store', signal: AbortSignal.timeout(timeoutMs), ...(body === undefined ? {} : {method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify(body)})});
  const data = await response.json();
  if (!response.ok) throw new Error(data.error || t('requestFailed'));
  return data;
}
function selected() { return profiles.find(p => p.id === $('robot').value); }
function drawConfiguration(config) {
  if (!config) return;
  $('robot-name').textContent = config.name;
  $('description').textContent = config.description;
  $('config-json').textContent = JSON.stringify(config, null, 2);
  $('camera-rate').textContent = `${t('sample')} ${config.refresh_fps} ${t('hz')}`;
}
function resetCameras(config) {
  for (const camera of cameras.values()) { camera.controller?.abort(); if (camera.url) URL.revokeObjectURL(camera.url); }
  cameras.clear(); $('cameras').replaceChildren();
  for (const spec of config?.cameras || []) {
    const card = el('div', 'camera'), title = el('div', 'camera-title', spec.name), badge = el('span', 'pill', t('waiting'));
    title.append(el('span', 'spacer'), badge);
    const viewport = el('div', 'viewport'), img = el('img', ''); img.alt = spec.name;
    const overlay = el('div', 'camera-overlay'); overlay.append(el('span', 'camera-mark'), el('span', '', t('loadFirst')));
    viewport.append(img, overlay); card.append(title, viewport, el('div', 'camera-meta', spec.topic)); $('cameras').append(card);
    cameras.set(spec.id, {spec, img, overlay, badge, loading: false, live: false, url: null});
  }
}
let wamAction = '', wamError = '', consumedWamNonce = null;
async function controlWam(action, s) {
  if (wamAction || !s.wam_nonce || s.wam_nonce === consumedWamNonce) return;
  wamError = '';
  wamAction = action;
  drawDevices(s);
  try {
    await api('/api/wam/server', {action, generation: s.generation, nonce: s.wam_nonce});
    consumedWamNonce = s.wam_nonce;
  } catch (e) {
    if (generation === s.generation) wamError = e.message;
  } finally {
    wamAction = '';
    if (state) drawDevices(state);
  }
}
let buzzerPending = false, buzzerError = '';
async function toggleBuzzer(s) {
  if (buzzerPending || !s.buzzer_nonce || s.phase !== 'connected') return;
  buzzerPending = true;
  buzzerError = '';
  drawDevices(s);
  try {
    const result = await api('/api/alarm-light/buzzer', {
      generation: s.generation, nonce: s.buzzer_nonce, enabled: !s.buzzer_enabled,
    }, 5000);
    if (state?.generation === s.generation && state.buzzer_nonce === s.buzzer_nonce) {
      state.buzzer_enabled = result.enabled;
      state.buzzer_nonce = null; // The next poll supplies a new one-time value.
    }
  } catch (e) {
    if (generation === s.generation) buzzerError = e.message;
  } finally {
    buzzerPending = false;
    if (state) drawDevices(state);
  }
}
function drawDevices(s) {
  const rows = [...s.devices];
  if (!rows.length && selected()) for (const arm of selected().arms) rows.push({...arm, address: arm.device, status: 'unknown', detail: t('loadFirst')});
  const disabled = Boolean(busy || wamAction || !s.wam_nonce || s.wam_nonce === consumedWamNonce ||
    s.agent?.busy || s.agent?.motion?.active || s.enabling_arms || s.phase !== 'connected');
  const signature = JSON.stringify([rows, s.generation, s.wam_nonce, disabled, wamAction, wamError,
    s.buzzer_enabled, s.buzzer_nonce, buzzerPending, buzzerError]);
  if ($('devices').dataset.signature === signature) return;
  $('devices').dataset.signature = signature;
  $('devices').replaceChildren(...rows.map(row => {
    const n = el('div', 'device'), head = el('div', 'device-head', row.name);
    head.append(el('span', `pill ${['available','reachable','online'].includes(row.status) ? 'good' : row.status === 'unavailable' ? 'bad' : ''}`, t(row.status)));
    const detail = el('div', 'device-detail', row.detail);
    if (row.id === 'third' && s.config?.third_camera) {
      const camera = s.config.third_camera;
      for (const [url, label] of [[camera.preview_url ?? camera.stream_url, 'thirdStream'], [camera.snapshot_url, 'thirdSnapshot']]) {
        const link = el('a', 'camera-link', t(label));
        link.href = url;
        link.target = '_blank';
        link.rel = 'noopener noreferrer';
        detail.append(link);
      }
    }
    n.append(head, el('div', 'device-address', row.address), detail);
    if (row.id === 'alarm_light' && typeof s.buzzer_enabled === 'boolean') {
      const button = el('button', 'buzzer-switch');
      button.type = 'button';
      button.setAttribute('role', 'switch');
      button.setAttribute('aria-label', t('buzzerLabel'));
      button.setAttribute('aria-checked', String(s.buzzer_enabled));
      button.disabled = buzzerPending || !s.buzzer_nonce || s.phase !== 'connected';
      button.title = t('buzzerHint');
      button.append(el('span', 'switch-track'), el('span', '', t('buzzerLabel')),
        el('span', 'switch-status', t(buzzerPending ? 'buzzerSaving' : s.buzzer_enabled ? 'buzzerOn' : 'buzzerOff')));
      button.onclick = () => toggleBuzzer(s);
      n.append(button);
      if (buzzerError) n.append(el('div', 'error device-detail', buzzerError));
    }
    if (row.id === 'wam' && s.config?.wam?.adapter === 'veomni-script' && s.config.wam.server) {
      const controls = el('div', 'wam-controls');
      for (const [action, label, pending] of [['stop', 'wamServerStop', 'wamServerStopping'],
                                             ['restart', 'wamServerRestart', 'wamServerRestarting']]) {
        const button = el('button', '', t(wamAction === action ? pending : label));
        button.type = 'button';
        button.title = t(s.agent?.busy || s.agent?.motion?.active ? 'wamServerBusy' : label + 'Hint');
        button.disabled = disabled || (action === 'stop' && row.status === 'stopped');
        button.onclick = () => controlWam(action, s);
        controls.append(button);
      }
      n.append(controls);
      if (wamError) n.append(el('div', 'error device-detail', wamError));
    }
    return n;
  }));
}
function details(data, label = t('details')) { const d = el('details', ''); d.append(el('summary', '', label), el('pre', '', typeof data === 'string' ? data : JSON.stringify(data, null, 2))); return d; }
function toolResult(entry) {
  if (!entry.text) return null;
  try { return JSON.parse(entry.text); }
  catch (error) { return entry.text; } // Text errors and legacy truncated results are still readable.
}
function resultSummary(result, status) {
  if (status === 'running' || status === 'interrupted') return t(status);
  if (status === 'failed' && typeof result === 'string') return result.split('\n')[0];
  if (result && typeof result === 'object') {
    if (result.error) return String(result.error);
    if (result.state === 'awaiting_review') return [result.name, result.item + '/' + result.total_items,
      result.label, t('compositeReview')].join(' · ');
    if (result.state === 'succeeded' && result.total_items) return result.name + ' · ' +
      result.completed_items + '/' + result.total_items + ' · ' + t('succeeded');
    if (result.state === 'paused') return [t('paused'), t(result.finish_reason)].join(' · ');
    if (result.state === 'succeeded' && Number.isFinite(result.height_mm) && result.fault_bits != null) {
      return [t('liftEncoder') + ' ' + result.height_mm + ' mm', result.speed_rpm + ' RPM',
        result.origin === 'homed_this_boot' && t('liftHomed'),
        result.fault_bits && t('liftFaultBits') + ' ' + result.fault_bits].filter(Boolean).join(' · ');
    }
    if (result.state === 'succeeded' && Number.isInteger(result.location_count)) {
      const parts = [t('locationCount') + ' ' + result.location_count];
      if (result.not_found?.length) parts.push(t('materialMissing') + ' ' + result.not_found.join('、'));
      if (result.ambiguous?.length) parts.push(t('locationAmbiguous') + ' ' + result.ambiguous.join('、'));
      if (result.locations?.length === 1) {
        const p = result.locations[0];
        parts.push(p.location_code, p.map_name, `(${p.x}, ${p.y}) m`, p.heading_deg + '°', p.height_mm + ' mm');
      }
      return parts.join(' · ');
    }
    if (result.state === 'succeeded' && Array.isArray(result.results) && result.results[0]?.matches) {
      return result.results.map(item => {
        const label = item.status === 'ambiguous' ? t('materialCandidates') : t('materialMissing');
        if (item.status !== 'matched') return item.query + ' · ' + label;
        const material = item.matches[0];
        return material.name + ' ' + material.material_code + ' · ' +
          (material.inventory_consistent ? t('materialStock') + ' ' + material.total_quantity : t('materialMismatch'));
      }).join(' / ');
    }
    if (result.operation?.state === 'failed') return result.operation.error || t('failed');
    const observations = [result.arm_pose_error, result.observation_error].filter(Boolean);
    if (result.events?.length) observations.unshift(...result.events.map(eventText));
    if (observations.length) return observations.join(' · ');
    if (result.arm_state?.arms) return ['left','right'].map(side =>
      t(side) + ' · ' + (result.arm_state.arms[side]?.labels?.map(t).join(' / ') || t('poseNoLabel'))).join('    ');
    if (result.reason === 'timeout') return t('monitorTimeout');
    if (result.operation_id && result.state) return 'WAM · ' + t(result.state);
    if (result.evidence?.frames) return result.evidence.frames.map(f => f.camera).join(' · ');
    if (result.state === 'succeeded' && Array.isArray(result.positions)) {
      const names = result.positions.map(p => p.name).join('、');
      return [names || t('noArmPositions'), result.warning].filter(Boolean).join(' · ');
    }
    if (result.state === 'succeeded' && result.release_verified === false) return t('compositeCompleted');
    if (result.state === 'succeeded' && result.commanded_sides && result.arrival_checked === false) return t('gripperCommanded');
    if (result.gripper_arrival_confirmed === false && result.warning) return String(result.warning);
    if (result.state === 'succeeded' && result.command_stream_complete) return t('timedMoveUnverified');
    if (result.state === 'succeeded' && result.task_success === 'unknown') return t('executionUnverified');
    if (result.state === 'succeeded') return t('succeeded');
    if (result.state === 'failed') return t('failed');
    if (result.message) return String(result.message);
  }
  return t(status === 'failed' ? 'failed' : 'toolReturned');
}
function renderChatHint(agent) {
  const node = $('chat-hint');
  const signature = JSON.stringify([agent.reason, agent.thinking_error, agent.motion?.motion_enabled, stopping]);
  if (node.dataset.hint === signature) return;
  node.dataset.hint = signature;
  node.replaceChildren();
  if (stopping) node.append(el('p', '', t('stopPending')));
  if (agent.reason) node.append(el('p', '', agent.reason));
  if (agent.thinking_error) node.append(el('p', '', t('thinkingUnavailable')));
  if (agent.motion?.motion_enabled === false) node.append(el('p', '', t('actuationDisabled')));
  node.hidden = !node.childNodes.length;
}
function unconfirmed(result) {
  return result?.physical_result === 'unknown' || result?.stop?.physical_stop_confirmed === false;
}
const toolLabels = new Map(Object.entries({
  set_alarm_light: 'toolAlarmLight',
  run_composite_skill: 'toolComposite', move_for_duration: 'toolTimedMove', wam_operate: 'toolWam', arms_zero: 'toolArmsZero',
  navigate_to_pose: 'toolNavigate', lift_move: 'toolLift', get_lift_state: 'toolLiftState', control_gripper: 'toolGripper',
  list_arms_positions: 'toolListArms', record_arms_position: 'toolRecordArms', load_arms_position: 'toolLoadArms',
  query_locations: 'toolLocations', query_materials: 'toolMaterials', get_navigation_state: 'toolNavigationState',
}));
function renderTools(agent) {
  const names = agent.motion?.tools || [], container = $('supported-tools'), signature = JSON.stringify(names);
  if (container.dataset.tools === signature) return;
  container.dataset.tools = signature;
  $('tool-count').textContent = names.length;
  container.replaceChildren(...names.map(name => {
    const label = toolLabels.get(name) || name, row = el('article', 'device tool-card'), heading = el('div', 'device-head', t(label));
    heading.append(el('span', 'pill good', t('toolRegistered')));
    row.append(heading, el('div', 'device-address', name));
    if (t(label+'Detail') !== label+'Detail') row.append(el('p', 'device-detail', t(label+'Detail')));
    return row;
  }));
  if (!names.length) container.append(el('p', 'muted', t('toolsEmpty')));
}
function renderAgentContext(agent) {
  for (const [id, value] of [['system-prompt', agent.system_prompt || t('promptUnavailable')],
    ['operator-brief', agent.operator_brief || t('promptUnavailable')], ['task-context', agent.task_context || '']]) {
    if ($(id).textContent !== value) $(id).textContent = value;
  }
  $('context-empty').hidden = Boolean(agent.task_context);
  $('task-context').hidden = !agent.task_context;
  const saved = agent.task_context || '';
  if (contextBase === null || (!contextDirty && saved !== contextBase)) {
    contextBase = saved; $('context-editor').value = saved; contextDirty = false;
  }
  const available = state?.phase === 'connected' && typeof agent.task_context === 'string';
  const conflict = contextDirty && saved !== contextBase;
  $('context-editor').disabled = !available || agent.busy || contextSaving;
  $('context-save').disabled = !available || agent.busy || contextSaving || !contextDirty || conflict;
  $('context-reload').disabled = !available || contextSaving || !contextDirty;
  $('context-status').textContent = t(!available ? 'contextLoadFirst' : agent.busy ? 'contextBusy' : conflict ? 'contextConflict' : contextDirty ? 'contextDirty' : 'contextSaved');
}
function renderSkills(agent) {
  const entries = agent.skills || [], container = $('supported-skills'), current = state.generation;
  if (skillGeneration !== current) {
    skillGeneration = current; skillEditors.clear(); container.replaceChildren();
  }
  $('skill-count').textContent = entries.length;
  for (const [name, view] of skillEditors) if (!entries.some(skill => skill.name === name)) {
    view.row.remove(); skillEditors.delete(name);
  }
  container.querySelector('.skills-empty')?.remove();
  for (const skill of entries) {
    let view = skillEditors.get(skill.name);
    if (!view) {
      const row = el('details', 'device skill-card'), heading = el('summary', '', skill.name);
      const description = el('p', 'device-detail', skill.description);
      const editor = el('textarea', 'skill-editor');
      editor.setAttribute('aria-label', skill.name + ' · ' + t('skillEditor'));
      editor.spellcheck = false; editor.maxLength = 64000;
      const save = el('button', '', t('skillSave')), reload = el('button', '', t('skillReload'));
      save.type = reload.type = 'button';
      const controls = el('div', 'context-actions'); controls.append(save, reload);
      const status = el('p', 'device-detail'), problem = el('p', 'error skill-error');
      problem.hidden = true; status.setAttribute('role', 'status'); problem.setAttribute('role', 'alert');
      row.append(heading, description, editor, controls, status, problem);
      view = {row, description, editor, save, reload, status, problem,
        loaded: false, loading: false, saving: false, base: '', revision: null, currentRevision: skill.revision};
      skillEditors.set(skill.name, view); container.append(row);
      const currentView = view;
      const valid = () => state.generation === current && row.isConnected;
      const accept = detail => {
        editor.value = detail.text; currentView.base = detail.text;
        currentView.revision = detail.revision; currentView.currentRevision = detail.revision;
        currentView.loaded = true; description.textContent = detail.description;
      };
      const load = async () => {
        if (currentView.loading || currentView.saving) return;
        currentView.loading = true; problem.hidden = true; updateSkillEditor(currentView);
        try {
          const detail = await api('/api/skill?' + new URLSearchParams({name: skill.name, generation: current}));
          if (valid()) accept(detail);
        } catch (err) {
          if (valid()) { problem.textContent = err.message; problem.hidden = false; }
        } finally { currentView.loading = false; if (valid()) updateSkillEditor(currentView); }
      };
      row.addEventListener('toggle', () => { if (row.open && !currentView.loaded) load(); });
      editor.oninput = () => { problem.hidden = true; updateSkillEditor(currentView); };
      reload.onclick = load;
      save.onclick = async () => {
        currentView.saving = true; problem.hidden = true; updateSkillEditor(currentView);
        try {
          const detail = await api('/api/skill', {name: skill.name, generation: current,
            text: editor.value, previous: currentView.base});
          if (valid()) {
            accept(detail);
            const metadata = state.agent.skills.find(entry => entry.name === skill.name);
            if (metadata) Object.assign(metadata, {revision: detail.revision, description: detail.description});
          }
        } catch (err) {
          if (valid()) { problem.textContent = err.message; problem.hidden = false; }
        } finally { currentView.saving = false; if (valid()) updateSkillEditor(currentView); }
      };
    }
    view.currentRevision = skill.revision;
    view.description.textContent = skill.description;
    updateSkillEditor(view);
  }
  if (!entries.length) container.append(el('p', 'muted skills-empty', t('skillsEmpty')));
}
function updateSkillEditor(view) {
  const dirty = view.loaded && view.editor.value !== view.base;
  const conflict = view.loaded && view.revision !== view.currentRevision;
  const blocked = busy || state.agent.busy || state.phase !== 'connected';
  view.editor.disabled = blocked || !view.loaded || view.loading || view.saving;
  view.save.disabled = blocked || !dirty || conflict || view.loading || view.saving;
  view.reload.disabled = view.loading || view.saving;
  view.status.textContent = t(view.saving ? 'skillSaving' : view.loading || !view.loaded ? 'skillLoading'
    : state.agent.busy ? 'skillBusy' : conflict ? 'skillConflict' : dirty ? 'skillDirty' : 'skillSaved');
}

const tabs = [...document.querySelectorAll('.agent-tabs [role="tab"]')];
function activateTab(tab) {
  $('new-session').hidden = tab.id !== 'tab-conversation';
  for (const button of tabs) {
    const active = button === tab;
    button.setAttribute('aria-selected', String(active)); button.tabIndex = active ? 0 : -1;
    $(button.getAttribute('aria-controls')).hidden = !active;
  }
}
for (const [index, tab] of tabs.entries()) {
  tab.onclick = () => activateTab(tab);
  tab.onkeydown = event => {
    const next = {ArrowRight: (index+1)%tabs.length, ArrowLeft: (index+tabs.length-1)%tabs.length, Home: 0, End: tabs.length-1}[event.key];
    if (next === undefined) return;
    event.preventDefault(); activateTab(tabs[next]); tabs[next].focus();
  };
}
function renderLogs() {
  const query = $('filter').value.toLowerCase(), minimum = levels[$('level').value];
  const list = events.filter(e => levels[e.level] >= minimum && JSON.stringify(e).toLowerCase().includes(query));
  $('logs').replaceChildren(...list.map(e => {
    const row = el('div', `log-row ${e.level}`); row.append(el('span', 'time', time(e.time)), el('span', 'level', e.level), el('span', 'source', e.source), el('span', 'message', e.message));
    if (e.detail) row.append(details(e.detail)); return row;
  }));
  if (!list.length) $('logs').append(el('div', 'muted', t('emptyLogs')));
  $('log-count').textContent = events.length;
  if ($('follow').getAttribute('aria-pressed') === 'true') $('logs').scrollTop = $('logs').scrollHeight;
}
function appendEvents(entries) {
  if (!entries.length) return;
  events.push(...entries); events = events.slice(-500); renderLogs();
}
function render(s) {
  const config = s.config || selected();
  if (s.generation !== generation) {
    stopReports.clear();
    wamError = buzzerError = '';
    $('record').checked = false;
    generation = s.generation; contextBase = null; contextDirty = false; $('context-error').hidden = true;
    resetCameras(config); messageList.replaceChildren(); followMessages = true;
  }
  updatePose(s);
  drawConfiguration(config); drawDevices(s);
  $('phase').textContent = t(s.phase); $('phase').className = 'pill ' + (s.phase === 'connected' ? 'good' : s.phase === 'error' ? 'bad' : '');
  $('robot').disabled = busy || s.phase !== 'idle'; $('connect').disabled = busy || s.phase !== 'idle'; $('disconnect').disabled = busy || s.phase === 'idle' || s.phase === 'disconnecting';
  const recovering = enablingArms || s.enabling_arms;
  const motion = s.agent.motion;
  $('enable-arms').disabled = busy || recovering || !s.enable_nonce || s.phase !== 'connected'
    || !motion?.motion_enabled || Boolean(motion.active) || s.agent.busy;
  const activate = Boolean(config?.system_activate_url);
  $('enable-warning').textContent = t(activate ? 'activationWarning' : 'enableWarning');
  $('enable-arms').title = t(activate ? 'activationHint' : 'enableWarning');
  $('enable-arms').textContent = t(recovering ? (activate ? 'activatingArms' : 'enablingArms') : 'enableArms');
  if (recovering) $('disconnect').disabled = true;
  if (s.phase !== 'connected' || enablingArms || s.agent.busy) $('enable-result').hidden = true;
  let live = 0;
  for (const [id, c] of cameras) {
    c.live = s.cameras.find(x => x.id === id)?.live ?? false;
    if (c.live) live++;
    c.badge.textContent = t(c.live ? 'live' : s.phase === 'idle' ? 'waiting' : 'offline'); c.badge.className = 'pill ' + (c.live ? 'good' : '');
    if (!c.live) { c.overlay.hidden = false; c.overlay.lastChild.textContent = t(s.phase === 'idle' ? 'loadFirst' : 'stale'); }
  }
  $('camera-count').textContent = `${live} / ${cameras.size} ${t('receiving')}`;
  $('updated').textContent = `${t('updated')} ${time(Date.now()/1000)}`;
  appendEvents(s.events);
  renderChat(s.agent);
  renderTools(s.agent); renderSkills(s.agent); renderAgentContext(s.agent);
}
function eventText(event) {
  return [t(event.kind), event.side && t(event.side), event.source && t(event.source),
    event.to_mm != null && event.to_mm + ' mm', event.evidence || event.error].filter(Boolean).join(' · ');
}
function renderMonitoring(agent) {
  const node = $('monitor'), data = agent.motion?.monitoring;
  const op = data?.operation, policy = data?.monitor;
  const drop = data?.drop_detection;
  node.hidden = !agent.busy || (!policy && !op && !drop?.error && !drop?.review_event_id);
  if (node.hidden) { node.open = false; return; }
  const signature = JSON.stringify(data);
  if (node.dataset.signature === signature) return;
  node.dataset.signature = signature;
  $('monitor-title').textContent = [t('monitorTitle'), op && 'WAM ' + op.completed_chunks + '/' + op.max_chunks,
    op && t(op.state), policy?.provider].filter(Boolean).join(' · ');
  const rows = [];
  if (drop?.error || drop?.review_event_id) rows.push(el('p', 'warning', drop.error || t('dropReview') + ' #' + drop.review_event_id));
  for (const message of Object.values(data.observer_errors || {})) rows.push(el('p', 'warning', message));
  for (const e of (data.recent || []).slice(-3).reverse()) {
    rows.push(el('p', ['CRITICAL','DECISION_REQUIRED'].includes(e.level) ? 'warning' : '',
      time(e.time) + ' · ' + eventText(e)));
  }
  const warning = rows.find(row => row.classList.contains('warning'));
  const preview = $('monitor-preview');
  preview.textContent = (warning || rows[0])?.textContent || policy?.goal || '';
  preview.title = preview.textContent;
  preview.classList.toggle('warning', Boolean(warning));
  if (policy?.goal) rows.unshift(el('p', '', policy.goal));
  $('monitor-body').replaceChildren(...rows);
}
// Describe the requested action from its arguments. Only assistant messages contain Agent replies.
function toolPurpose(entry) {
  const name = entry.tool, args = entry.input || {};
  const label = toolLabels.get(name) || name;
  const parts = [t(label)];
  if (parts[0] === name) return '';
  switch (name) {
    case 'set_alarm_light':
      parts.push(t('alarmMode_' + args.mode));
      break;
    case 'query_locations':
      if (Array.isArray(args.location_codes)) parts.push(args.location_codes.join('、'));
      if (args.count_only) parts.push(t('locationCount'));
      break;
    case 'query_materials':
      if (Array.isArray(args.queries)) parts.push(args.queries.join('、'));
      break;
    case 'run_composite_skill':
      parts.push(args.name, args.choice);
      if ([args.x, args.y, args.heading_deg, args.height_mm].every(Number.isFinite))
        parts.push(`(${args.x}, ${args.y}) m`, `${args.heading_deg}°`, `${args.height_mm} mm`);
      break;
    case 'skill':
    case 'load_arms_position':
    case 'record_arms_position':
      parts.push(args.name);
      break;
    case 'control_gripper':
      parts.push(t(args.side), t(args.action));
      break;
    case 'arms_zero':
      if (Number.isFinite(args.speed_percent)) parts.push(args.speed_percent + '%');
      parts.push(t(args.open_grippers === false ? 'keepGrippers' : 'openGrippers'));
      break;
    case 'navigate_to_pose':
      if ([args.x, args.y, args.heading_deg].every(Number.isFinite))
        parts.push(args.map_name, `(${args.x}, ${args.y}) m`, `${args.heading_deg}°`);
      break;
    case 'move_for_duration':
      parts.push(t(args.direction), Number.isFinite(args.duration_s) && args.duration_s + ' s');
      break;
    case 'lift_move':
      parts.push(args.action === 'home' ? t('liftHome') : Number.isFinite(args.height_mm) && args.height_mm + ' mm');
      if (Number.isFinite(args.speed_rpm)) parts.push(args.speed_rpm + ' RPM');
      break;
    case 'monitor_manage':
      parts.push(t(args.action));
      break;
    case 'detect_drops':
      if (Number.isInteger(args.event_id)) parts.push('#' + args.event_id);
      break;
    case 'monitor_wait':
      if (Number.isFinite(args.timeout_s)) parts.push(t('waitUpTo') + args.timeout_s + ' s');
      break;
    case 'observe_robot':
    case 'analyze_scene':
      if (typeof args.cameras === 'string') {
        parts.push(args.cameras.split(',').map(id => cameras.get(id.trim())?.spec.name || id).join('、'));
      }
      if (args.include_arm_state) parts.push(t('poseTitle'));
      if (args.include_arm_render) parts.push(t('armSkeleton'));
      break;
    case 'wam_start':
    case 'wam_operate':
      if (Number.isFinite(args.max_chunks)) parts.push(t('chunkLimit') + args.max_chunks + ' chunks');
      break;
  }
  return parts.filter(Boolean).join(' · ');
}
const contextFields = new Map([
  ['monitor_manage', ['monitorGoal', 'goal']],
  ['analyze_scene', ['sceneGoal', 'goal']],
  ['wam_start', ['wamInstruction', 'prompt']],
  ['wam_operate', ['wamInstruction', 'prompt']],
]);
function appendToolContext(node, entry) {
  function appendLine(kind, label, value) {
    if (typeof value !== 'string' || !value.trim()) return;
    const line = el('p', kind);
    line.append(el('span', '', t(label)), ' ', value);
    node.append(line);
  }
  appendLine('tool-purpose', 'toolPurpose', toolPurpose(entry));
  const context = contextFields.get(entry.tool);
  if (context) appendLine('tool-context', context[0], entry.input?.[context[1]]);
}
function fitThinking(block) {
  const text = block.querySelector('pre'), toggle = block.querySelector('button');
  const expanded = block.classList.contains('expanded');
  toggle.hidden = !expanded && text.scrollHeight <= text.clientHeight + 1;
  toggle.setAttribute('aria-expanded', String(expanded));
  toggle.textContent = t(expanded ? 'collapseThinking' : 'expandThinking');
}
const chatLog = $('messages'), messageList = $('message-list');
let followMessages = true, chatSession = null, lastChatTop = 0, latestPending = false;
// A queued scroll event can arrive after the WAM panel has resized the viewport.
// Only upward movement away from the latest message pauses following.
chatLog.addEventListener('scroll', () => {
  if (latestPending || !chatLog.clientHeight) return;
  const top = chatLog.scrollTop;
  if (chatLog.scrollHeight - chatLog.clientHeight - top <= 3) followMessages = true;
  else if (top < lastChatTop) followMessages = false;
  lastChatTop = top;
});
function showLatestMessage() {
  if (!followMessages || !chatLog.clientHeight) return;
  chatLog.scrollTo({top: chatLog.scrollHeight, behavior: 'instant'});
  lastChatTop = chatLog.scrollTop;
}
// A new entry takes priority over queued scroll events from the previous layout.
function followNewContent() {
  followMessages = true;
  showLatestMessage();
  if (latestPending) return;
  latestPending = true;
  requestAnimationFrame(() => {
    latestPending = false;
    showLatestMessage();
  });
}
// Text can reflow without changing the viewport. The WAM panel can resize only the viewport.
const chatResize = new ResizeObserver(entries => {
  if (entries.some(entry => entry.target === chatLog) && chatLog.clientHeight) {
    for (const block of messageList.querySelectorAll('.thinking')) fitThinking(block);
  }
  showLatestMessage();
});
chatResize.observe(chatLog);
chatResize.observe(messageList);
function renderThinking(node, entry, keep) {
  const id = 'thinking-' + entry.id;
  keep.add(id);
  let block = $(id);
  if (!block) {
    block = el('div', 'thinking');
    block.id = id;
    const head = el('div', 'thinking-head', t('thinking'));
    const toggle = el('button', ''), text = el('pre', 'chat-text');
    text.id = id + '-text';
    toggle.type = 'button';
    toggle.setAttribute('aria-controls', text.id);
    toggle.onclick = () => { block.classList.toggle('expanded'); fitThinking(block); };
    head.append(toggle);
    block.append(head, text);
    node.before(block);
  }
  const text = block.querySelector('pre');
  if (text.textContent !== entry.thinking) {
    text.textContent = entry.thinking;
    fitThinking(block);
    return true;
  }
  return false;
}
// Build the allowed Markdown elements directly. Raw HTML stays literal and images never load.
function appendMarkdown(parent, tokens) {
  for (const token of tokens) {
    let node;
    switch (token.type) {
      case 'space': case 'def': continue;
      case 'paragraph': node = el('p', ''); break;
      case 'heading': node = el('h' + token.depth, ''); break;
      case 'blockquote': case 'strong': case 'em': case 'del':
        node = el(token.type, ''); break;
      case 'hr': case 'br': parent.append(el(token.type, '')); continue;
      case 'list':
        node = el(token.ordered ? 'ol' : 'ul', '');
        if (token.ordered) node.start = token.start;
        appendMarkdown(node, token.items);
        parent.append(node);
        continue;
      case 'list_item': node = el('li', token.task ? 'task-item' : ''); break;
      case 'checkbox': parent.append(token.checked ? '☑ ' : '☐ '); continue;
      case 'code':
        node = el('pre', '');
        node.append(el('code', '', token.text));
        parent.append(node);
        continue;
      case 'codespan': parent.append(el('code', '', token.text)); continue;
      case 'table': {
        const scroll = el('div', 'markdown-table'), table = el('table', '');
        for (const cells of [token.header, ...token.rows]) {
          const row = table.insertRow();
          for (const cell of cells) {
            const column = el(cell.header ? 'th' : 'td', '');
            column.style.textAlign = cell.align || 'left';
            appendMarkdown(column, cell.tokens);
            row.append(column);
          }
        }
        scroll.append(table);
        parent.append(scroll);
        continue;
      }
      case 'link':
        if (!/^https?:\/\//i.test(token.href)) {
          appendMarkdown(parent, token.tokens);
          continue;
        }
        node = el('a', '');
        node.href = token.href;
        node.target = '_blank';
        node.rel = 'noopener noreferrer';
        break;
      case 'text':
        if (token.tokens) appendMarkdown(parent, token.tokens);
        else parent.append(token.text);
        continue;
      default: parent.append(token.text || token.raw); continue;
    }
    appendMarkdown(node, token.tokens);
    parent.append(node);
  }
}
export function agentReply(text) {
  const body = el('div', 'chat-markdown');
  try {
    appendMarkdown(body, window.marked.lexer(text, {gfm: true, breaks: true}));
    return body;
  } catch (error) {
    // A parser failure must not interrupt state polling or hide the original reply.
    console.warn('Markdown rendering failed', error.name);
    return el('pre', 'chat-text', text);
  }
}
const tokenNumber = new Intl.NumberFormat('zh-CN');
function renderTokenUsage(usage) {
  const panel = $('token-usage');
  panel.hidden = !usage;
  if (!usage) return;
  const signature = JSON.stringify(usage);
  if (panel.dataset.usage === signature) return;
  panel.dataset.usage = signature;
  panel.title = t('tokenHint');
  const {main, monitor} = usage;
  const sum = {
    input: (main?.input ?? 0) + (monitor?.input ?? 0),
    output: (main?.output ?? 0) + (monitor?.output ?? 0),
    missing: !main || !monitor || main.missing || monitor.missing,
  };
  const rows = panel.querySelectorAll('tbody tr, tfoot tr');
  const labels = [t('tokenInput'), t('tokenOutput'), t('tokenTotal')];
  [main, monitor, sum].forEach((counts, index) => {
    const values = counts && [counts.input, counts.output, counts.input + counts.output];
    rows[index].querySelectorAll('td').forEach((cell, col) => {
      const n = values?.[col];
      const value = n == null || (counts.missing && !n) ? '—'
        : (counts.missing ? '≥' : '') + tokenNumber.format(n);
      cell.replaceChildren(el('span', '', labels[col]), ' ', value);
    });
  });
  $('tokens-partial').hidden = !sum.missing;
}
function renderChat(agent) {
  renderMonitoring(agent);
  renderTokenUsage(agent.token_usage);
  $('agent-status').textContent = !agent.connected ? t('agentPending') : agent.busy ? t('agentBusy') : t('agentReady');
  renderChatHint(agent);
  const active = agent.motion?.active?.tool;
  $('send').disabled = busy || stopping || Boolean(taskOwner) || state.enabling_arms || !agent.connected || agent.busy;
  $('record').disabled = $('send').disabled;
  const recording = agent.recording;
  const status = $('record-status');
  status.hidden = !recording?.file && !recording?.error;
  if (!status.hidden) {
    status.dataset.active = String(recording.active);
    status.dataset.error = String(Boolean(recording.error));
    const label = t(recording.error ? 'recordingError' : recording.active ? 'recording' : 'recorded');
    const folder = recording.file?.split('/').slice(-2).join('/');
    status.textContent = label + ' · ' + (recording.error || folder);
    status.title = recording.file || recording.error;
  }
  $('stop-agent').disabled = stopping || state.enabling_arms || (!agent.busy && !active && (!taskOwner || busy));
  $('stop-agent').textContent = t(stopping ? 'stoppingAgent' : 'stopAgent');
  $('new-session').disabled = busy || stopping || state.enabling_arms || !agent.connected || agent.busy;
  $('thinking-level').disabled = $('new-session').disabled || !agent.thinking_level || Boolean(taskOwner);
  $('thinking-level').value = agent.thinking_level || 'low';
  if (chatSession !== agent.sessionId) {
    stopReports.clear();
    chatSession = agent.sessionId;
    followMessages = true;
  }
  const messages = agent.messages || [];
  if (renderMessages(withStopReports(messages))) followNewContent();
}

// The operator stop response can outlive an interrupted tool call that never returned.
function withStopReports(messages) {
  if (!stopReports.size) return messages;
  const entries = [];
  for (const id of stopReports.keys()) {
    if (!messages.some(message => message.id === id)) stopReports.delete(id);
  }
  for (const message of messages) {
    entries.push(message);
    const report = stopReports.get(message.id);
    if (!report) continue;
    // Cancellation can publish a system message before the stop request returns.
    if (report.interruptedTool) {
      for (let i = entries.length - 1; i >= 0 && entries[i].role !== 'user'; i--) {
        if (entries[i].tool !== report.interruptedTool) continue;
        if (entries[i].status === 'running') entries[i] = {...entries[i], status: 'interrupted'};
        break;
      }
    }
    entries.push(report);
  }
  return entries;
}

/** Reconcile one operator transcript without fetching state or issuing commands. */
export function renderMessages(messages) {
  let changed = false;
  const keep = new Set();
  for (const message of messages) {
    const {thinking, ...entry} = message;
    const id = `chat-${entry.id}`; keep.add(id);
    let node = document.getElementById(id);
    if (!node) { node = el('div', ''); node.id = id; messageList.append(node); }
    if (thinking && renderThinking(node, message, keep)) changed = true;
    const signature = JSON.stringify(entry);
    if (node.dataset.entry === signature) continue;
    changed = true;
    const opened = new Map([...node.querySelectorAll('details')].map(d => [d.dataset.kind, d.open]));
    node.className = `chat-entry ${entry.role}`;
    if (entry.warning) node.classList.add('error');
    node.dataset.entry = signature;
    const result = entry.role === 'tool' ? toolResult(entry) : null;
    const failed = ['failed', 'error'].includes(entry.status) || result?.state === 'failed' || result?.operation?.state === 'failed';
    node.classList.toggle('tool-failed', entry.role === 'tool' && failed);
    const label = [time(entry.t), entry.tool || t(entry.role), entry.status && t(failed ? 'failed' : entry.status)];
    node.replaceChildren(el('div', 'chat-label', label.filter(Boolean).join(' · ')));
    if (entry.role === 'tool') {
      appendToolContext(node, entry);
      const summary = resultSummary(result, failed ? 'failed' : entry.status);
      const compact = !failed && !node.querySelector('.tool-context') && !result?.warning
        && (entry.tool === 'monitor_wait' || summary.length <= 30);
      node.classList.toggle('tool-compact', compact);
      if (compact) {
        const head = el('div', 'tool-head');
        head.append(...node.children);
        node.append(head);
      }
      node.append(el('p', 'tool-summary', summary));
      if (failed && unconfirmed(result)) node.append(el('p', 'tool-summary', t('physicalUnconfirmed')));
      if (entry.input !== undefined && entry.input !== null) {
        const empty = typeof entry.input === 'object' && !Object.keys(entry.input).length;
        const detail = details(empty ? t('noArguments') : entry.input, t('toolArguments'));
        detail.dataset.kind = 'input'; detail.open = opened.get('input') ?? false; node.append(detail);
      }
      if (result !== null) {
        const detail = details(result, t('toolResult'));
        detail.dataset.kind = 'result'; detail.open = opened.get('result') ?? false; node.append(detail);
      }
    } else if (entry.text) {
      node.append(entry.role === 'assistant' ? agentReply(entry.text) : el('pre', 'chat-text', entry.text));
      if (entry.stopResult) {
        const detail = details(entry.stopResult, t('stopDetails'));
        detail.dataset.kind = 'stop'; detail.open = opened.get('stop') ?? false; node.append(detail);
      }
    }
  }
  for (const node of [...messageList.children]) if (!keep.has(node.id)) node.remove();
  // New conversation content always wins. Monitor and usage updates alone leave history in place.
  return changed;
}
async function poll() {
  if (stopped) return;
  try {
    const s = await api(`/api/state?since=${cursor}`);
    if (s.cursor < cursor) { cursor = 0; events = []; generation = -1; return; }
    cursor = s.cursor; state = s; render(s); error('');
  } catch (e) {
    $('enable-arms').disabled = true;
    error(`${t('transportLost')}：${e.message}`);
    for (const c of cameras.values()) { c.live = false; c.overlay.hidden = false; c.overlay.lastChild.textContent = t('stale'); }
  } finally { if (!stopped) setTimeout(poll, 700); }
}
async function frameLoop() {
  if (stopped) return;
  for (const [id, c] of cameras) if (c.live && !c.loading) {
    c.loading = true; c.controller = new AbortController(); const epoch = generation;
    fetch(`/api/camera/frame?id=${encodeURIComponent(id)}&generation=${epoch}`, {cache: 'no-store', signal: c.controller.signal})
      .then(async response => {
        if (!response.ok) throw new Error(t('stale'));
        const blob = await response.blob();
        if (epoch !== generation || !c.live || stopped) return;
        const old = c.url; c.url = URL.createObjectURL(blob); c.img.src = c.url; c.overlay.hidden = true;
        if (old) URL.revokeObjectURL(old);
      }).catch(() => { if (epoch === generation) { c.overlay.hidden = false; c.overlay.lastChild.textContent = t('stale'); } })
      .finally(() => { c.loading = false; });
  }
  setTimeout(frameLoop, 1000 / (state?.config?.refresh_fps || 5));
}
async function action(path, body) {
  busy = true; if (state) render({...state, events: []});
  try { await api(path, body); error(''); } catch(e) { error(e.message); }
  finally { busy = false; if (state) render({...state, events: []}); }
}
$('connect').onclick = () => action('/api/connect', {id: $('robot').value});
$('disconnect').onclick = () => action('/api/disconnect', {});
$('enable-arms').onclick = async () => {
  if ($('enable-arms').disabled || busy) return;
  const request = {generation, nonce: state.enable_nonce};
  const notice = $('enable-result');
  busy = enablingArms = true;
  render({...state, events: []});
  try {
    const result = await api('/api/arms/enable', request, 210000);
    if (result.state !== 'succeeded') throw new Error(result.error || t('requestFailed'));
    notice.classList.remove('error');
    notice.textContent = (result.activation?.ok ? t('systemActivated') : '')
      + t('enabledArms');
  } catch (e) {
    notice.classList.add('error');
    notice.textContent = t('enableFailed') + ' ' + e.message;
  } finally {
    busy = enablingArms = false;
    notice.hidden = generation !== request.generation;
    $('enable-arms').textContent = t('enableArms');
    // Only the next state poll can supply a fresh single-use action.
  }
};
$('robot').onchange = () => { drawConfiguration(selected()); resetCameras(selected()); };
$('filter').oninput = renderLogs; $('level').onchange = renderLogs;
$('follow').onclick = () => { $('follow').setAttribute('aria-pressed', $('follow').getAttribute('aria-pressed') !== 'true'); renderLogs(); };
$('record').parentElement.title = t('recordHint');
$('composer').onsubmit = async e => {
  e.preventDefault();
  const text = $('message').value.trim();
  if (!text || busy || stopping || taskOwner || !state?.agent.connected || state.enabling_arms || state.agent.busy) return;
  busy = true; $('send').disabled = $('record').disabled = true;
  const owner = Array.from(crypto.getRandomValues(new Uint8Array(16)), v => v.toString(16).padStart(2, '0')).join('');
  taskOwner = state.agent.motion?.monitoring === undefined ? null : owner;
  try {
    await api('/api/chat', {text, generation, owner, record: $('record').checked});
    if (!stopping) $('stop-agent').disabled = false;
    $('message').value = ''; error('');
  }
  catch (e) { leaveTask(); error(e.message); }
  finally { busy = false; }
};
function stopSummary(response) {
  if (!Object.hasOwn(response, 'interrupted_tool')) return t('stopUnconfirmed');
  const tool = response.interrupted_tool, result = response.last_result, stop = result?.stop;
  if (!tool) return t('turnStopped');
  if (tool === 'run_composite_skill') return t('compositeInterrupted');
  if (stop?.error) return t('stopUnconfirmed');
  if (result?.finish_reason === 'operator_stop' && stop?.command_stream_stopped) {
    if (tool === 'wam_start' || tool === 'wam_operate') return t('wamStopped');
    if (stop.hold_targets_mdeg) return t('armHolding');
    if (tool === 'control_gripper') return t('gripperInterrupted');
    return t('jointNotSent');
  }
  if (tool === 'navigate_to_pose' && stop?.controller_acknowledged) return t('navigationStopped');
  if (tool === 'move_for_duration' && stop?.write_acknowledged) return t('zeroSent');
  if (tool === 'lift_move' && stop?.physical_stop_confirmed) return t('liftStopped');
  return t('stopUnconfirmed');
}
$('stop-agent').onclick = async () => {
  if (stopping || $('stop-agent').disabled) return;
  const epoch = generation, session = chatSession;
  stopping = true;
  const request = api('/api/chat/stop', {});
  renderChat(state.agent);
  function report(text, response) {
    if (epoch !== generation || (session && session !== chatSession)) return;
    const messages = state.agent.messages || [];
    const tool = response?.interrupted_tool;
    const result = tool ? response.last_result : null;
    const anchor = messages.at(-1);
    if (!anchor) { error(text); return; }
    const warning = !response || unconfirmed(result) || result?.state === 'failed';
    stopReports.set(anchor.id, {
      id: 'stop-' + anchor.id, t: Date.now() / 1000, role: 'system', interruptedTool: tool,
      text: [text, result?.error, unconfirmed(result) && t('physicalUnconfirmed')].filter(Boolean).join(' '),
      stopResult: result, warning,
    });
  }
  try {
    const result = await request;
    if (epoch === generation) taskOwner = null;
    report(stopSummary(result), result);
  } catch (e) {
    report(t('stopUnconfirmed') + ' ' + e.message);
  } finally {
    stopping = false;
    renderChat(state.agent);
  }
};
$('thinking-level').title = t('thinkingLevel');
$('thinking-level').onchange = async e => {
  const epoch = generation, level = e.target.value;
  busy = true; renderChat(state.agent);
  try {
    const result = await api('/api/chat/thinking', {generation: epoch, level});
    if (epoch !== generation) return;
    state.agent.thinking_level = result.thinking_level;
    error('');
  } catch (e) { error(e.message); }
  finally { busy = false; if (state) renderChat(state.agent); }
};
$('new-session').onclick = async () => {
  if ($('new-session').disabled) return;
  const epoch = generation;
  busy = true; renderChat(state.agent);
  try {
    const agent = await api('/api/chat/new', {generation: epoch});
    if (epoch !== generation) return;
    state.agent = agent; $('message').value = ''; error('');
  } catch (e) { error(e.message); }
  finally { busy = false; if (state) renderChat(state.agent); }
};
$('context-editor').oninput = () => {
  contextDirty = $('context-editor').value !== contextBase;
  $('context-error').hidden = true;
  if (state) renderAgentContext(state.agent);
};
$('context-reload').onclick = () => {
  contextDirty = false; contextBase = null; $('context-error').hidden = true;
  if (state) renderAgentContext(state.agent);
};
$('context-form').onsubmit = async event => {
  event.preventDefault();
  if ($('context-save').disabled) return;
  const epoch = generation, text = $('context-editor').value, previous = contextBase;
  contextSaving = true; renderAgentContext(state.agent);
  try {
    const result = await api('/api/context', {text, previous, generation: epoch});
    if (epoch !== generation) return;
    contextBase = result.task_context; contextDirty = false;
    state.agent.task_context = result.task_context;
    $('context-error').hidden = true;
  } catch (e) {
    if (epoch === generation) { $('context-error').textContent = e.message; $('context-error').hidden = false; }
  } finally { contextSaving = false; if (state) renderAgentContext(state.agent); }
};
function leaveTask() {
  if (taskOwner) navigator.sendBeacon('/api/chat/leave', JSON.stringify({owner: taskOwner}));
  taskOwner = null;
}
window.addEventListener('offline', leaveTask);
setInterval(async () => {
  const owner = taskOwner;
  if (!owner || stopped) return;
  try {
    const result = await api('/api/chat/heartbeat', {owner});
    if (!result.active && taskOwner === owner && !busy) taskOwner = null;
  } catch (e) { if (taskOwner === owner) error(e.message); }
}, 1000);
window.addEventListener('pagehide', () => { leaveTask(); stopped = true; posePanel?.then(panel => panel?.connect(null)); for (const c of cameras.values()) { c.controller?.abort(); if(c.url) URL.revokeObjectURL(c.url); } });
window.addEventListener('pageshow', e => { if(e.persisted) location.reload(); });
export async function start() {
  try {
    profiles = (await api('/api/configs')).configs;
    $('robot').replaceChildren(...profiles.map(p => { const option = el('option', '', p.name); option.value = p.id; return option; }));
    drawConfiguration(selected()); resetCameras(selected()); poll(); frameLoop();
  } catch(e) { error(e.message); $('connect').disabled = true; }
}
