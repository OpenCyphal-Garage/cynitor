// Sequences view: steps saved to run on a node in a row, so that setting a node up goes the same way each
// time (server: sequences.py and sequence_runner.py, /api/sequences*).
//
// The node to run on is picked in the header, so any saved sequence runs on any node; a step that names a
// register, service or port the node does not have is skipped, unless it is marked as required. A step
// writes or checks a register, calls a service, restarts the node, waits, or checks what the node publishes
// or subscribes to. Steps are added and changed in a form under their list, or added by doing them: while a
// sequence takes steps (state.sequenceAdding), each register write, service call and restart that succeeds
// on its node in the Nodes view is added to it (registers-panel.js and services-panel.js call
// noteSequenceStep and noteSequenceCall).
//
// Run looks the steps up on the node first (POST /api/sequences/check); the dialog that confirms the run
// lists them, those to be skipped marked. The run carries the steps: what was shown is what runs. The latest
// one, read from the server, shows above the list, followed each second while the view is open, so a run
// started by another dashboard or a script shows too.

const SEQUENCE_POLL_MS = 1000;
const SEQUENCE_NAME_CHARS = 64;  // sequences.py MAX_NAME_CHARS
const SEQUENCE_MARKS = { pending: '○', ok: '✓', failed: '✕', skipped: '–', stopped: '■', not_run: '' };
const SEQUENCE_RUN_STATUS = { not_run: 'not run: the run ended before it' };
const STEP_KINDS = {
  write: 'Write a register', read: 'Check a register', publishes: 'Check what is published',
  subscribes: 'Check a subscription', call: 'Call a service', restart: 'Restart the node', wait: 'Wait',
};
const READ_ONLY_STEP_KINDS = ['read', 'wait', 'publishes', 'subscribes'];  // sequences.py READ_ONLY_STEPS
const REGISTER_TYPES = ['string', 'bit', 'natural8', 'natural16', 'natural32', 'natural64', 'integer8', 'integer16',
  'integer32', 'integer64', 'real16', 'real32', 'real64', 'unstructured'];
let sequencePollTimer = null;
let sequenceDrawnFor = '';   // what the drawing depends on besides the sequences (sequencePicture)
let sequenceForm = null;     // the open step form: {seqId, index (null: a new step), step, element}
let sequenceDefaults = {};   // how long a step has unless it says so, by its kind (limits.default_timeouts_s)

const sequenceRunActive = () => ['checking', 'running'].includes(state.sequenceRun?.state);

// ── Steps as text ──

const stepKind = (step) => (step.do === 'read' ? 'check' : step.do);
const shownValue = (value) => (value === '' ? '""' : typeof value === 'object' ? JSON.stringify(value) : String(value));

// The range a value must be in: "9 to 11", "9 or more"; '' where there is none.
const shownRange = (min, max) => {
  if (min == null && max == null) return '';
  if (min == null) return `${max} or less`;
  return max == null ? `${min} or more` : `${min} to ${max}`;
};

// The subject a step is about: the port's name, or the number.
const stepSubject = (step) => (step.port ? `port ${step.port}` : `subject ${step.subject_id}`);


// A call's request, its fields and values: "command=65535".
const stepArguments = (attributes = {}) => Object.entries(attributes)
  .map(([name, field]) => `${name}=${typeof field.value === 'object' ? JSON.stringify(field.value) : field.value}`)
  .join(' ');

// What a call's answer must hold: "status 0".
const stepExpectation = (expect = {}) => Object.entries(expect)
  .map(([name, value]) => `${name} ${JSON.stringify(value)}`).join(', ');

// The service a call step calls, "435 uavcan.node.ExecuteCommand.1.3", and what it sends and expects back.
const callTarget = (step) => `${step.service_id} ${dsdlTypeName(step.type)}`;
const callDetail = (step) => {
  const expect = stepExpectation(step.expect);
  return [stepArguments(step.attributes), expect && `→ ${expect}`].filter(Boolean).join(' ');
};

// What a step does, in a line: in its sequence, in a run's list and in the dialog that confirms one.
const describeStep = (step) => {
  const range = shownRange(step.min, step.max);
  const wanted = step.expect != null ? `= ${shownValue(step.expect)}` : range;
  const within = step.timeout_s ? `within ${step.timeout_s} s` : '';
  const say = (...parts) => parts.filter(Boolean).join(' ');
  if (step.do === 'write') return `${step.register} = ${shownValue(step.value)}`;
  if (step.do === 'read') return say(range ? `${step.register}: ${range}` : `${step.register} ${wanted}`.trim(), within);
  if (step.do === 'call') return say(callTarget(step), callDetail(step), within);
  if (step.do === 'wait') return `${step.seconds} s`;
  if (step.do === 'subscribes') return say(stepSubject(step), within);
  if (step.do === 'publishes') {
    const rate = shownRange(step.min_hz, step.max_hz);
    const checks = [step.field && `${step.field} ${wanted}`, rate && `${rate} Hz`].filter(Boolean).join(', ');
    return say(checks ? `${stepSubject(step)}: ${checks}` : stepSubject(step), rate && within ? `over ${step.timeout_s} s` : within);
  }
  return say('then wait until the node is back', within);
};

// ── Drawing ──

// The nodes a sequence can be run on, as [node-ID, node], and the one picked: the node picked last, else
// the one selected in the Nodes view, else the first online.
const sequenceNodes = () => Object.entries(state.latestNodesPayload?.nodes || {})
  .filter(([id]) => /^\d+$/.test(id)).map(([id, node]) => [Number(id), node]).sort((a, b) => a[0] - b[0]);

const sequenceNode = () => {
  const nodes = new Map(sequenceNodes());
  return nodes.get(state.sequenceNodeId) ?? nodes.get(state.selectedNodeId)
    ?? [...nodes.values()].find((node) => !node.has_disappeared) ?? null;
};

// Why no sequence can run on `node` now; null when one can.
const sequenceRunBlocked = (node) => {
  if (state.canState !== CONN.CONNECTED) return 'Connect CAN to run a sequence.';
  if (state.listenOnly) return 'The session listens only: no sequence runs.';
  if (!node) return 'No node has been seen on the bus yet.';
  if (node.has_disappeared) return `Node ${node.node_id} is offline.`;
  if (sequenceRunActive()) return 'A sequence runs: stop it, or wait until it ends.';
  return null;
};

// A sequence that would change the node, in a session that takes no commands: only checks run there.
const sequenceCommandsRefused = (seq) => state.noCommands
  && seq.steps.some((step) => !READ_ONLY_STEP_KINDS.includes(step.do));

const renderSequenceStep = (step, index, count) => `<li class="seq-step" data-index="${index}">
    <span class="seq-step-index">${index + 1}</span>
    <span class="seq-step-kind">${escapeHtml(stepKind(step))}</span>
    <span class="seq-step-what" title="${escapeHtml(describeStep(step))}">${escapeHtml(describeStep(step))}</span>
    <span class="seq-step-tags">${step.required ? '<span class="seq-required" title="The run is refused on a node that does not have it, instead of the step being skipped">required</span>' : ''}${step.register && step.type ? regTypeBadge(step.type) : ''}</span>
    <span class="seq-step-tools">
      <button type="button" class="seq-icon-btn" data-action="edit" aria-label="Edit step ${index + 1}">Edit</button>
      <button type="button" class="seq-icon-btn" data-action="up" aria-label="Move step ${index + 1} up"${index === 0 ? ' disabled' : ''}>↑</button>
      <button type="button" class="seq-icon-btn" data-action="down" aria-label="Move step ${index + 1} down"${index === count - 1 ? ' disabled' : ''}>↓</button>
      <button type="button" class="seq-icon-btn" data-action="remove" aria-label="Remove step ${index + 1}">✕</button>
    </span>
  </li>`;

const renderSequenceSteps = (seq, node) => {
  const count = seq.steps.length;
  const adding = state.sequenceAdding?.id === seq.id;
  const doing = adding ? 'Adding by doing…' : 'Add by doing';
  const steps = count
    ? `<ol class="seq-steps">${seq.steps.map((step, i) => renderSequenceStep(step, i, count)).join('')}</ol>`
    : '<p class="seq-no-steps">No steps yet. Add them here, or by doing them on a node.</p>';
  return `${steps}
    <div class="seq-form-slot"></div>
    <div class="seq-card-foot">
      <button type="button" class="svc-btn svc-btn-small" data-action="add">Add step</button>
      <button type="button" class="svc-btn svc-btn-small" data-action="record"${adding || !node ? ' disabled' : ''}
        title="Each register write, service call and restart that succeeds on the node becomes a step">${doing}</button>
      ${seq.steps.some((step) => step.do === 'write')
        ? '<button type="button" class="svc-btn svc-btn-small" data-action="checks">Add a check for each register written</button>' : ''}
    </div>`;
};

const renderSequenceCard = (seq, node, blocked) => {
  const open = state.sequenceOpen === seq.id;
  const count = seq.steps.length;
  const checking = state.sequenceChecking === seq.id;
  const runOff = !!blocked || !!state.sequenceChecking || !count || sequenceCommandsRefused(seq);
  return `<div class="svc-card seq-card${open ? ' seq-card-open' : ''}" data-seq-id="${escapeHtml(seq.id)}">
    <div class="seq-card-header">
      <button type="button" class="seq-card-toggle" data-action="toggle" aria-expanded="${open}">
        <span class="svc-expand-icon" aria-hidden="true">${open ? '▾' : '▸'}</span>
        <span class="seq-name">${escapeHtml(seq.name)}</span>
        <span class="seq-count">${count} step${count === 1 ? '' : 's'}</span>
      </button>
      <span class="seq-actions">
        <button type="button" class="svc-btn svc-btn-small svc-send-btn" data-action="run"${runOff ? ' disabled' : ''}>${
          checking ? 'Checking…' : node ? `Run on node ${node.node_id}` : 'Run'}</button>
        <button type="button" class="svc-btn svc-btn-small svc-btn-danger" data-action="delete">Delete</button>
      </span>
    </div>
    ${open ? renderSequenceSteps(seq, node) : ''}
  </div>`;
};

const renderSequenceRun = () => {
  const run = state.sequenceRun;
  if (!run) return '';
  const active = sequenceRunActive();
  const skipped = run.steps.filter((step) => step.status === 'skipped').length;
  const took = run.ended_unix ? ` in ${(run.ended_unix - run.started_unix).toFixed(1)} s` : '';
  const at = run.steps.findIndex((step) => step.status === 'running') + 1;
  const said = {
    checking: 'checking every step on the node…',
    running: `step ${at} of ${run.steps.length}`,
    done: `done${skipped ? `, ${skipped} skipped,` : ''}${took}`, failed: `failed${took}`, stopped: `stopped${took}`,
  }[run.state] ?? run.state;
  const steps = run.steps.map((step, i) => `<li class="seq-run-step is-${escapeHtml(step.status)}">
      <span class="seq-mark" title="${escapeHtml(SEQUENCE_RUN_STATUS[step.status] ?? step.status)}">${step.status === 'running'
        ? '<span class="svc-spinner"></span>' : SEQUENCE_MARKS[step.status] ?? ''}</span>
      <span class="seq-step-index">${i + 1}</span>
      <span class="seq-step-kind">${escapeHtml(stepKind(step))}</span>
      <span class="seq-step-what" title="${escapeHtml(describeStep(step))}">${escapeHtml(describeStep(step))}</span>
      <span class="seq-run-detail" title="${escapeHtml(step.detail || '')}">${escapeHtml(step.detail || '')}</span>
    </li>`).join('');
  return `<section class="seq-run seq-run-${escapeHtml(run.state)}" aria-label="Latest run">
    <div class="seq-run-head">
      <span class="seq-run-title">${escapeHtml(run.name)}</span>
      <span class="seq-run-node">on node ${Number(run.node_id)}</span>
      <span class="seq-run-state" role="status">${escapeHtml(said)}</span>
      ${active ? '<button type="button" class="svc-btn svc-btn-small svc-btn-danger" data-action="stop">Stop</button>' : ''}
    </div>
    ${run.error ? `<p class="seq-run-error">${escapeHtml(run.error)}</p>` : ''}
    <ol class="seq-run-steps">${steps}</ol>
  </section>`;
};

const sequenceNodeOptions = (picked) => sequenceNodes().map(([id, node]) => {
  const name = getNodeAlias(node.unique_id) || node.name;
  return `<option value="${id}"${id === picked?.node_id ? ' selected' : ''}>${escapeHtml(
    `${id}${name ? ` · ${name}` : ''}${node.has_disappeared ? ' (offline)' : ''}`)}</option>`;
}).join('');

// What the drawing depends on that changes on its own: the nodes, the session, and whether one runs.
const sequencePicture = () => {
  const node = sequenceNode();
  return JSON.stringify([sequenceNodeOptions(node), sequenceRunBlocked(node), state.noCommands, state.dashboardConnected]);
};

// The view from what state holds; initSequencesView reads the server first. An open step form stays as it is.
const drawSequences = () => {
  if (state.activeView !== 'sequences') return;
  const container = el('sequencesContainer');
  const focused = document.activeElement;
  const node = sequenceNode();
  const blocked = sequenceRunBlocked(node);
  const hint = blocked || (state.noCommands ? 'The session takes no commands: only sequences of checks run.' : '');
  const options = sequenceNodeOptions(node);
  sequenceDrawnFor = sequencePicture();
  const list = state.sequences.length
    ? `<div class="svc-panel seq-list">${state.sequences.map((seq) => renderSequenceCard(seq, node, blocked)).join('')}</div>`
    : svcStateMsg('○', 'No sequences yet', 'New sequence names one. Then add its steps here, or by doing them on a node.');
  container.innerHTML = `<div class="tn-view seq-view">
    <div class="tn-header">
      <div class="tn-header-text">
        <h2 class="tn-title">Sequences</h2>
        <span class="tn-sub">Steps saved to run on a node in a row, so that each node is set up and checked the same
          way. A step whose register, service or port the node does not have is skipped, unless it is required.</span>
      </div>
      <button type="button" class="svc-btn svc-send-btn" data-action="new">New sequence</button>
    </div>
    <div class="seq-panel">
      <div class="seq-toolbar">
        <label class="seq-node">Node
          <select class="reg-value-input" id="sequenceNode"${options ? '' : ' disabled'}>${options || '<option>none seen</option>'}</select>
        </label>
        <span class="seq-hint" role="status">${escapeHtml(hint)}</span>
      </div>
      <div class="seq-run-slot">${renderSequenceRun()}</div>
      ${list}
    </div>
  </div>`;
  const slot = container.querySelector('.seq-form-slot');
  if (sequenceForm && slot && state.sequenceOpen === sequenceForm.seqId) {
    slot.append(sequenceForm.element);
    if (sequenceForm.element.contains(focused)) focused.focus();
  } else {
    sequenceForm = null;
  }
};

const loadSequences = async () => {
  const data = await requestJson('/api/sequences');
  state.sequences = data.sequences || [];
  state.sequenceRun = data.run || null;
  sequenceDefaults = data.limits?.default_timeouts_s || {};
};

const initSequencesView = async () => {
  const container = el('sequencesContainer');
  container.onclick = onSequenceClick;
  container.onchange = (e) => {
    if (e.target.id !== 'sequenceNode') return;
    state.sequenceNodeId = Number(e.target.value);
    drawSequences();
    if (sequenceForm) fillStepSuggestions();
  };
  if (!state.dashboardConnected) {
    container.innerHTML = connectionPlaceholder('use sequences');
    return;
  }
  if (!container.querySelector('.seq-view')) {
    container.innerHTML = svcStateMsg('<span class="svc-spinner"></span>', 'Loading sequences…', '');
  }
  try {
    await loadSequences();
  } catch (e) {
    if (state.activeView !== 'sequences') return;
    container.innerHTML = svcStateMsg('✕', 'Could not load the sequences', e.data?.error || e.message,
      '<button type="button" class="svc-btn svc-state-action" data-action="retry">Retry</button>');
    return;
  }
  if (state.activeView !== 'sequences') return;
  drawSequences();
  followSequenceRun();
};

const hideSequencesView = () => {
  clearTimeout(sequencePollTimer);
  sequencePollTimer = null;
};

// The latest run, each second while the view shows: patched in place, so that Stop takes every click; the
// whole view is drawn again only when a run starts or ends, or the nodes or the session change.
const followSequenceRun = () => {
  hideSequencesView();
  sequencePollTimer = setTimeout(async () => {
    try {
      state.sequenceRun = (await requestJson('/api/sequences')).run || null;
    } catch {
      // the backend briefly unreachable: try again
    }
    const slot = el('sequencesContainer').querySelector('.seq-run-slot');
    if (state.activeView !== 'sequences' || !slot) return;
    if (sequencePicture() !== sequenceDrawnFor) {
      drawSequences();
    } else {
      const fresh = document.createElement('div');
      fresh.innerHTML = renderSequenceRun();
      patchChildren(slot, fresh);
    }
    followSequenceRun();
  }, SEQUENCE_POLL_MS);
};

// ── Changing them ──

const upsertSequence = (saved) => {
  const at = state.sequences.findIndex((seq) => seq.id === saved.id);
  if (at >= 0) state.sequences[at] = saved;
  else state.sequences.push(saved);
  if (state.sequenceAdding?.id === saved.id) state.sequenceAdding.steps = [...saved.steps];
};

// Saves `seq` with `steps`: null, or why it was not saved.
const putSequenceSteps = async (seq, steps) => {
  try {
    upsertSequence(await requestJson(`/api/sequences/${encodeURIComponent(seq.id)}`, {
      method: 'PUT', body: JSON.stringify({ name: seq.name, steps }),
    }));
    return null;
  } catch (e) {
    return e.data?.error || e.message;
  }
};

const saveSequenceSteps = async (seq, steps) => {
  sequenceForm = null;  // the step it changes may be another now
  const problem = await putSequenceSteps(seq, steps);
  if (problem) showToast(`"${seq.name}" was not saved: ${problem}`, 'error');
  drawSequences();
};

// The steps with the one at `index` moved up or down, or removed.
const editedSteps = (steps, index, action) => {
  const edited = [...steps];
  if (action === 'remove') {
    edited.splice(index, 1);
  } else {
    const other = index + (action === 'up' ? -1 : 1);
    [edited[index], edited[other]] = [edited[other], edited[index]];
  }
  return edited;
};

// A check for each register the steps write, of the value written last, unless a check after it has it.
const checksForWrites = (steps) => {
  const lastWrite = new Map();
  steps.forEach((step, i) => { if (step.do === 'write') lastWrite.set(step.register, i); });
  return [...lastWrite.entries()]
    .filter(([register, at]) => !steps.some((step, i) => i > at && step.do === 'read'
      && step.register === register && step.expect === steps[at].value))
    .map(([register, at]) => ({ do: 'read', register, type: steps[at].type, expect: steps[at].value }));
};

const newSequence = async () => {
  const name = (await askText({
    title: 'New sequence', message: 'Name it, such as after what it sets up.', confirmLabel: 'Create',
  }))?.trim();
  if (!name) return;
  if (name.length > SEQUENCE_NAME_CHARS) {
    showToast(`A sequence's name has ${SEQUENCE_NAME_CHARS} characters at most`, 'error');
    return;
  }
  try {
    const saved = await requestJson('/api/sequences', { method: 'POST', body: JSON.stringify({ name, steps: [] }) });
    upsertSequence(saved);
    state.sequenceOpen = saved.id;
  } catch (e) {
    showToast(`"${name}" was not saved: ${e.data?.error || e.message}`, 'error');
  }
  drawSequences();
};

const deleteSequence = async (seq) => {
  if (!await askConfirm({ title: 'Delete sequence', subject: seq.name,
    message: `Its ${seq.steps.length} step${seq.steps.length === 1 ? ' goes' : 's go'} with it.`,
    confirmLabel: 'Delete', danger: true })) return;
  try {
    await requestJson(`/api/sequences/${encodeURIComponent(seq.id)}`, { method: 'DELETE' });
    state.sequences = state.sequences.filter((s) => s.id !== seq.id);
    if (state.sequenceAdding?.id === seq.id) stopAddingSteps();
  } catch (e) {
    showToast(`"${seq.name}" was not deleted: ${e.data?.error || e.message}`, 'error');
  }
  drawSequences();
};

const runSequence = async (seq) => {
  const node = sequenceNode();
  if (!node) return;
  const request = { method: 'POST', body: JSON.stringify({ node_id: node.node_id,
    unique_id: node.unique_id_hex || undefined, name: seq.name, steps: seq.steps }) };
  const notRun = (why) => showToast(`"${seq.name}" did not run: ${why}`, 'error');
  let found;
  state.sequenceChecking = seq.id;
  drawSequences();
  try {
    found = await requestJson('/api/sequences/check', request);
  } catch (e) {
    notRun(e.data?.error || e.message);
    return;
  } finally {
    state.sequenceChecking = null;
    drawSequences();
  }
  if (found.error) {
    notRun(found.error);
    return;
  }
  const skipped = found.steps.filter((step) => step.status === 'skipped').length;
  const confirmed = await askConfirm({
    title: 'Run sequence',
    subject: seq.name,
    meta: describeNode(node.node_id),
    message: `${skipped ? `${skipped} of its ${found.steps.length} steps will be skipped. ` : ''}The steps go one at `
      + 'a time; the first that fails stops the run, and nothing is undone.',
    rows: found.steps.map((step, i) => [`${i + 1} ${stepKind(step)}`,
      step.status === 'skipped' ? `skipped: ${step.detail}` : describeStep(step), step.status !== 'skipped']),
    confirmLabel: 'Run',
  });
  if (!confirmed) return;
  try {
    state.sequenceRun = await requestJson('/api/sequences/run', request);
  } catch (e) {
    notRun(e.data?.error || e.message);
    return;
  }
  drawSequences();
  if (state.activeView === 'sequences') followSequenceRun();
};

const stopSequenceRun = async () => {
  try {
    state.sequenceRun = await requestJson('/api/sequences/stop', { method: 'POST' });
  } catch (e) {
    showToast(`The run was not stopped: ${e.data?.error || e.message}`, 'error');
  }
  drawSequences();
};

const onSequenceClick = (e) => {
  const button = e.target.closest('button[data-action]');
  if (!button) return;
  const { action } = button.dataset;
  if (action === 'new') { newSequence(); return; }
  if (action === 'stop') { stopSequenceRun(); return; }
  if (action === 'retry') { initSequencesView(); return; }
  if (action === 'form-close') { closeStepForm(); return; }
  const seq = state.sequences.find((s) => s.id === button.closest('.seq-card')?.dataset.seqId);
  if (!seq) return;
  const index = Number(button.closest('.seq-step')?.dataset.index);
  if (action === 'toggle') {
    state.sequenceOpen = state.sequenceOpen === seq.id ? null : seq.id;
    drawSequences();
  } else if (action === 'run') {
    runSequence(seq);
  } else if (action === 'add') {
    openStepForm(seq);
  } else if (action === 'edit') {
    openStepForm(seq, index);
  } else if (action === 'record') {
    startAddingSteps(seq, sequenceNode()?.node_id);
  } else if (action === 'delete') {
    deleteSequence(seq);
  } else if (action === 'checks') {
    const checks = checksForWrites(seq.steps);
    if (checks.length) saveSequenceSteps(seq, [...seq.steps, ...checks]);
    else showToast('Each register written is checked already', 'info', 2500);
  } else {
    saveSequenceSteps(seq, editedSteps(seq.steps, index, action));
  }
};

// ── The step form ──

// A labelled input. `options`: list, the id of the datalist that suggests; hint, its placeholder.
const stepInput = (label, name, value = '', { list = '', hint = '', wide = false } = {}) => `
  <label class="tn-label${wide ? ' seq-field-wide' : ''}">${label}
    <input class="reg-value-input" name="${name}" value="${escapeHtml(value)}" autocomplete="off" spellcheck="false"
      ${list ? `list="${list}"` : ''} placeholder="${escapeHtml(hint)}" /></label>`;

const stepSelect = (label, name, options, chosen, wide = false) => `
  <label class="tn-label${wide ? ' seq-field-wide' : ''}">${label}
    <select class="reg-value-input" name="${name}">${options.map(([value, text]) =>
      `<option value="${escapeHtml(value)}"${value === chosen ? ' selected' : ''}>${escapeHtml(text)}</option>`).join('')}</select></label>`;

// What a value must be: anything, a value, or in a range; `any` is what the first is called.
const stepCondition = (step, any) => {
  const kind = step.expect != null ? 'equals' : step.min != null || step.max != null ? 'range' : 'any';
  return `${stepSelect('Condition', 'condition', [['any', any], ['equals', 'equals'], ['range', 'is in a range']], kind)}
    <span class="seq-condition" data-condition="equals">${stepInput('Value', 'expect', step.expect == null ? ''
      : typeof step.expect === 'string' ? step.expect : JSON.stringify(step.expect))}</span>
    <span class="seq-condition" data-condition="range">${stepInput('Minimum', 'min', step.min, { hint: 'none' })}</span>
    <span class="seq-condition" data-condition="range">${stepInput('Maximum', 'max', step.max, { hint: 'none' })}</span>`;
};

const stepTimeout = (kind, step) => stepInput('Time limit, s', 'timeout_s', step.timeout_s,
  { hint: kind === 'read' ? 'one try' : String(sequenceDefaults[kind] ?? '') });

const stepSubjectInput = (step) => stepInput('Port name or subject-ID', 'subject', step.port ?? step.subject_id,
  { list: 'seqSubjects', hint: 'temperature or 1620', wide: true });

const serviceOption = (type, id) => [`${id} ${type}`, `${id} ${dsdlTypeName(type)}`];

const STEP_FIELDS_HTML = {
  write: (step) => stepInput('Register', 'register', step.register, { list: 'seqRegisters', wide: true })
    + stepSelect('Type', 'type', REGISTER_TYPES.map((t) => [t, t]), step.type ?? 'string')
    + stepInput('Value', 'value', step.value),
  read: (step) => stepInput('Register', 'register', step.register, { list: 'seqRegisters', wide: true })
    + stepCondition(step, 'any value') + stepTimeout('read', step),
  publishes: (step) => stepSubjectInput(step)
    + stepInput('Message field', 'field', step.field, { list: 'seqFields', hint: 'any message counts' })
    + stepCondition(step, 'any value')
    + stepInput('Rate from, Hz', 'min_hz', step.min_hz, { hint: 'not checked' })
    + stepInput('Rate to, Hz', 'max_hz', step.max_hz, { hint: 'not checked' }) + stepTimeout('publishes', step),
  subscribes: (step) => stepSubjectInput(step) + stepTimeout('subscribes', step),
  call: (step) => stepSelect('Service', 'service', step.type ? [serviceOption(step.type, step.service_id)] : [], '', true)
    + stepInput('Request, as JSON', 'request', step.attributes ? JSON.stringify(plainRequest(step)) : '',
      { hint: '{"command": 65530}', wide: true })
    + stepInput('Answer must have, as JSON', 'answer', step.expect ? JSON.stringify(step.expect) : '',
      { hint: '{"status": 0}', wide: true }) + stepTimeout('call', step),
  restart: (step) => stepTimeout('restart', step),
  wait: (step) => stepInput('Seconds', 'seconds', step.seconds),
};

const STEP_NOTES = {
  read: 'With a time limit, the register is read again until it fits or the time is up.',
  publishes: 'A port name is looked up in the registers of the node the sequence runs on (uavcan.pub.<name>.id), so it '
    + 'fits nodes that use different subject-IDs. A rate is measured over the whole time limit.',
  subscribes: 'This is what the node says of itself in its port list, sent every 10 s at least; it does not prove '
    + 'that the node uses the messages.',
  restart: 'The run goes on once the node is back and its registers are read again.',
};

const plainRequest = (step) => Object.fromEntries(
  Object.entries(step.attributes || {}).map(([name, field]) => [name, field.value]));

const openStepForm = (seq, index = null) => {
  const step = index == null ? { do: 'write' } : seq.steps[index];
  const element = document.createElement('form');
  element.className = 'seq-form';
  element.setAttribute('aria-label', index == null ? 'New step' : `Step ${index + 1}`);
  sequenceForm = { seqId: seq.id, index, step, element };
  element.innerHTML = `
    <div class="tn-form-grid">
      ${stepSelect(index == null ? 'New step' : `Step ${index + 1}`, 'do', Object.entries(STEP_KINDS), step.do)}
      <span class="seq-form-fields"></span>
    </div>
    <p class="seq-form-note"></p>
    <label class="tn-check-label seq-form-required"><input type="checkbox" name="required"${step.required ? ' checked' : ''} />
      Required: the run is refused on a node that does not have it, instead of the step being skipped</label>
    <p class="tn-form-error" role="alert"></p>
    <div class="tn-form-actions">
      <button type="submit" class="svc-btn svc-btn-small svc-send-btn">${index == null ? 'Add' : 'Save'}</button>
      <button type="button" class="svc-btn svc-btn-small" data-action="form-close">Close</button>
    </div>
    <datalist id="seqRegisters"></datalist><datalist id="seqSubjects"></datalist><datalist id="seqFields"></datalist>`;
  element.addEventListener('submit', submitStepForm);
  element.addEventListener('change', onStepFormChange);
  drawStepFields(step);
  drawSequences();
  element.querySelector(index == null ? 'select' : 'input').focus();
  fillStepSuggestions();
};

const closeStepForm = () => {
  sequenceForm = null;
  drawSequences();
};

// The fields of the kind chosen, filled from `step`.
const drawStepFields = (step) => {
  const { element } = sequenceForm;
  const kind = element.elements.do.value;
  element.querySelector('.seq-form-fields').innerHTML = STEP_FIELDS_HTML[kind](step);
  element.querySelector('.seq-form-note').textContent = STEP_NOTES[kind] ?? '';
  element.querySelector('.seq-form-required').classList.toggle('hidden', kind === 'wait');
  showStepCondition();
};

const showStepCondition = () => {
  const chosen = sequenceForm.element.elements.condition?.value;
  sequenceForm.element.querySelectorAll('.seq-condition').forEach((field) => {
    field.classList.toggle('hidden', field.dataset.condition !== chosen);
  });
};

const onStepFormChange = (e) => {
  e.stopPropagation();  // not the node picker
  const { elements } = sequenceForm.element;
  if (e.target.name === 'do') {
    drawStepFields({});
    fillStepSuggestions();
  } else if (e.target.name === 'condition') {
    showStepCondition();
  } else if (e.target.name === 'register' && elements.type) {
    const held = nodeRegisters().find((reg) => reg.register_name === e.target.value);
    if (held) elements.type.value = held.type;
  } else if (e.target.name === 'subject') {
    fillFieldSuggestions();
  }
};

// The registers of the node picked, as far as they were read.
const nodeRegisters = () => {
  const cached = REG_CACHE.get(sequenceNode()?.node_id);
  return Array.isArray(cached) ? cached : [];
};

const suggest = (id, values) => {
  sequenceForm?.element.querySelector(`#${id}`)?.replaceChildren(...values.map((value) => new Option(value, value)));
};

// What the node picked has, suggested in the form: its registers, ports and services. A node that cannot be
// asked leaves it to typing.
const fillStepSuggestions = async () => {
  const form = sequenceForm;
  const node = sequenceNode();
  if (!node || node.has_disappeared || state.canState !== CONN.CONNECTED) return;
  const kind = form.element.elements.do.value;
  try {
    if (kind === 'call') {
      const { services } = await requestJson(`/api/services/${node.node_id}`);
      if (sequenceForm !== form || form.element.elements.do.value !== 'call') return;
      const select = form.element.elements.service;
      const known = new Set([...select.options].map((option) => option.value));
      services.filter((s) => s.callable !== false).map((s) => serviceOption(s.full_type, s.service_id))
        .filter(([value]) => !known.has(value)).forEach(([value, text]) => select.add(new Option(text, value)));
      const command = [...select.options].find((option) => option.value.startsWith(`${EXECUTE_COMMAND_SERVICE_ID} `));
      if (!known.size && command) select.value = command.value;  // the one called most
      return;
    }
    if (!state.listenOnly && !Array.isArray(REG_CACHE.get(node.node_id))) {
      const { registers } = await requestJson(`/api/registers/${node.node_id}`);
      REG_CACHE.set(node.node_id, registers || []);
    }
  } catch {
    // nothing to suggest
  }
  if (sequenceForm !== form) return;
  const registers = nodeRegisters().map((reg) => reg.register_name);
  suggest('seqRegisters', registers);
  const direction = kind === 'subscribes' ? 'sub' : 'pub';
  const port = new RegExp(`^uavcan\\.${direction}\\.(.+)\\.id$`);
  suggest('seqSubjects', [...registers.map((name) => name.match(port)?.[1]).filter(Boolean),
    ...(kind === 'subscribes' ? node.subscribers : node.publishers) || []]);
  fillFieldSuggestions();
};

// The fields of the latest message on the subject typed.
const fillFieldSuggestions = () => {
  const subject = sequenceForm?.element.elements.subject?.value.trim();
  if (!subject) return;
  const nodeId = sequenceNode()?.node_id;
  const subjectId = /^\d+$/.test(subject) ? subject
    : nodeRegisters().find((reg) => reg.register_name === `uavcan.pub.${subject}.id`)?.value;
  const attributes = state.latestByNode.get(nodeId)?.get(Number(subjectId))?.attributes || [];
  suggest('seqFields', attributes.map((a) => a.attribute));
};

// The step the form says; throws an Error that says what is wrong. The rest the server checks.
const readStepForm = () => {
  const { element, step: before } = sequenceForm;
  const { elements } = element;
  const text = (name) => elements[name]?.value.trim() ?? '';
  const label = (name) => elements[name].closest('label').firstChild.textContent.trim();
  const number = (name) => {
    if (text(name) === '' || Number.isNaN(Number(text(name)))) throw new Error(`${label(name)}: a number`);
    return Number(text(name));
  };
  const json = (name) => {
    try {
      const value = JSON.parse(text(name));
      if (value && typeof value === 'object' && !Array.isArray(value)) return value;
    } catch { /* said below */ }
    throw new Error(`${label(name)}: an object, such as ${elements[name].placeholder}`);
  };
  const step = { do: elements.do.value };
  if (elements.register) step.register = text('register');
  if (elements.type) {
    step.type = elements.type.value;
    step.value = elements.value.value;
    const problem = validateRegValue(step.value, step.type);
    if (problem) throw new Error(problem);
  }
  if (elements.seconds) step.seconds = number('seconds');
  if (elements.subject) {
    if (!text('subject')) throw new Error('Port name or subject-ID: which one?');
    if (/^\d+$/.test(text('subject'))) step.subject_id = number('subject');
    else step.port = text('subject');
  }
  if (elements.service) {
    if (!elements.service.value) throw new Error('Service: pick an online node to list its services');
    const [id, type] = elements.service.value.split(' ');
    const request = text('request') ? json('request') : {};
    const unchanged = before.attributes && JSON.stringify(plainRequest(before)) === text('request');
    Object.assign(step, { service_id: Number(id), type, attributes: unchanged ? before.attributes
      : Object.fromEntries(Object.entries(request).map(([name, value]) => [name, { value }])) });
    if (text('answer')) step.expect = json('answer');
  }
  const condition = elements.condition?.value;
  if (text('field')) step.field = text('field');
  if (condition === 'range') {
    if (!text('min') && !text('max')) throw new Error('A range needs a minimum or a maximum');
    if (text('min')) step.min = number('min');
    if (text('max')) step.max = number('max');
  } else if (condition === 'equals') {
    step.expect = elements.expect.value;
    if (step.do === 'publishes') {
      try { step.expect = JSON.parse(step.expect); } catch { /* text, as it is */ }
    }
  } else if (step.field) {
    throw new Error('Condition: say what the field must be');
  }
  // The type a check was made with stays while its register does.
  if (step.do === 'read' && before.type && before.register === step.register) step.type = before.type;
  for (const name of ['min_hz', 'max_hz', 'timeout_s']) if (text(name)) step[name] = number(name);
  if (elements.required.checked && step.do !== 'wait') step.required = true;
  return step;
};

const submitStepForm = async (e) => {
  e.preventDefault();
  const form = sequenceForm;
  const seq = state.sequences.find((s) => s.id === form.seqId);
  const error = form.element.querySelector('.tn-form-error');
  error.textContent = '';
  let step;
  try {
    step = readStepForm();
  } catch (problem) {
    error.textContent = problem.message;
    return;
  }
  const at = form.index ?? seq.steps.length;
  const problem = await putSequenceSteps(seq, [...seq.steps.slice(0, at), step, ...seq.steps.slice(at + 1)]);
  if (problem) {
    error.textContent = problem.replace(/^steps\[\d+\][.:]\s*/, '');
    return;
  }
  if (sequenceForm === form) sequenceForm = null;
  drawSequences();
  // Ready for the next one.
  if (form.index == null) openStepForm(state.sequences.find((s) => s.id === form.seqId));
};

// ── Adding steps by doing them ──

const startAddingSteps = (seq, nodeId) => {
  if (nodeId == null) return;
  state.sequenceAdding = { id: seq.id, name: seq.name, steps: [...seq.steps], nodeId, saving: Promise.resolve() };
  state.sequenceNodeId = nodeId;
  renderSequenceAdding();
  switchView('nodes');
  setSelectedNode(nodeId);
};

const stopAddingSteps = () => {
  state.sequenceAdding = null;
  renderSequenceAdding();
  drawSequences();
};

// The strip above the node panel's tabs while steps are added, whichever tab shows.
const renderSequenceAdding = () => {
  const strip = el('sequenceAdding');
  const adding = state.sequenceAdding;
  strip.classList.toggle('hidden', !adding);
  if (!adding) return;
  const count = adding.steps.length;
  el('sequenceAddingText').textContent = `Adding steps to "${adding.name}" (${count} so far): each register `
    + `write, service call and restart that succeeds on node ${adding.nodeId} is added.`;
  el('sequenceAddingDone').onclick = () => {
    state.sequenceOpen = adding.id;
    stopAddingSteps();
    switchView('sequences');
  };
};

// `step`, done on `nodeId`, added to the sequence that takes steps, if that is its node. Saves go one
// after another, each the steps saved so far and this one.
const noteSequenceStep = (nodeId, step) => {
  const adding = state.sequenceAdding;
  if (!adding || adding.nodeId !== nodeId) return;
  adding.saving = adding.saving.then(async () => {
    const steps = [...adding.steps, step];
    try {
      const saved = await requestJson(`/api/sequences/${encodeURIComponent(adding.id)}`, {
        method: 'PUT', body: JSON.stringify({ name: adding.name, steps }),
      });
      adding.steps = saved.steps;
      upsertSequence(saved);
      showToast(`Step ${steps.length} added to "${adding.name}": ${stepKind(step)} `
        + `${describeStep(step)}`, 'info', 2500);
    } catch (e) {
      showToast(`Not added to "${adding.name}": ${e.data?.error || e.message}`, 'error');
    }
    if (state.sequenceAdding === adding) renderSequenceAdding();
    drawSequences();
  });
};

// A service call that was answered, as a step: an ExecuteCommand only when the node took the command,
// and its restart as a restart, which waits until the node is back.
const noteSequenceCall = (nodeId, serviceId, type, attributes, response) => {
  if (!state.sequenceAdding || !type) return;
  if (type.startsWith('uavcan.node.ExecuteCommand')) {
    let status = null;
    try { status = JSON.parse(response || '{}').status; } catch { /* not an answer to read */ }
    if (status !== 0) return;
    if (Number(attributes.command?.value) === COMMAND_RESTART) {
      noteSequenceStep(nodeId, { do: 'restart' });
      return;
    }
  }
  noteSequenceStep(nodeId, { do: 'call', service_id: serviceId, type, attributes });
};
