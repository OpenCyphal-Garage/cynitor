// Sequences tab: register writes and checks, service calls and restarts, saved to run on a node in a
// row, so that setting a node up goes the same way each time (server: sequences.py, /api/sequences*).
//
// Steps are added by doing them: while a sequence takes steps (state.sequenceAdding), each register
// write, service call and restart that succeeds on its node is added to it (registers-panel.js and
// services-panel.js call noteSequenceStep and noteSequenceCall). Here a write's value and a check's
// expected value can be changed, steps moved or removed, and a check added for each register written.
// A run is confirmed in a dialog that lists its steps and names the device, and carries them: what was
// shown is what runs. The latest run, read from the server, shows above the list, followed each second
// while the tab is open, so a run started by another dashboard or a script shows too.

const SEQUENCE_POLL_MS = 1000;
const SEQUENCE_NAME_CHARS = 64;  // sequences.py MAX_NAME_CHARS
const SEQUENCE_MARKS = { pending: '○', ok: '✓', failed: '✕', skipped: '–', stopped: '■' };
let sequencePollTimer = null;

const sequenceRunActive = () => ['checking', 'running'].includes(state.sequenceRun?.state);

// ── Steps as text ──

const shownValue = (value) => (value === '' ? '""' : String(value));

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

// What a step does, in a line: in a run's list and in the dialog that confirms one.
const describeStep = (step) => {
  if (step.do === 'write') return `${step.register} = ${shownValue(step.value)}`;
  if (step.do === 'read') return step.expect == null ? step.register : `${step.register} = ${shownValue(step.expect)}`;
  if (step.do === 'call') return [callTarget(step), callDetail(step)].filter(Boolean).join(' ');
  return 'then wait until the node is back';
};

// ── Drawing ──

// Why no sequence can run on `node` now; null when one can.
const sequenceRunBlocked = (node) => {
  if (state.canState !== CONN.CONNECTED) return 'Connect CAN to run a sequence.';
  if (state.listenOnly) return 'The session listens only: no sequence runs.';
  if (node.has_disappeared) return `Node ${node.node_id} is offline.`;
  if (sequenceRunActive()) return 'A sequence runs: stop it, or wait until it ends.';
  return null;
};

// A sequence that would change the node, in a session that takes no commands: only checks run there.
const sequenceCommandsRefused = (seq) => state.noCommands && seq.steps.some((step) => step.do !== 'read');

const renderSequenceStep = (step, index, count) => {
  const field = { write: 'value', read: 'expect' }[step.do];
  const what = field ? step.register : step.do === 'call' ? callTarget(step) : 'wait until the node is back';
  const detail = step.do === 'call' ? callDetail(step) : '';
  const input = field && `<input class="reg-value-input seq-step-input" data-field="${field}"
      value="${escapeHtml(step[field] ?? '')}" ${field === 'expect' ? `placeholder="${step.expect === '' ? 'empty' : 'any value'}"` : ''}
      aria-label="${field === 'value' ? 'Value to write' : 'Value it must hold'}, step ${index + 1}" />`;
  return `<li class="seq-step" data-index="${index}">
    <span class="seq-step-index">${index + 1}</span>
    <span class="seq-step-kind">${step.do === 'read' ? 'check' : escapeHtml(step.do)}</span>
    <span class="seq-step-what" title="${escapeHtml(what)}">${escapeHtml(what)}</span>
    <span class="seq-step-type">${field && step.type ? regTypeBadge(step.type) : ''}</span>
    <span class="seq-step-field">${input || `<span class="seq-step-detail" title="${escapeHtml(detail)}">${escapeHtml(detail)}</span>`}</span>
    <span class="seq-step-tools">
      <button type="button" class="seq-icon-btn" data-action="up" aria-label="Move step ${index + 1} up"${index === 0 ? ' disabled' : ''}>↑</button>
      <button type="button" class="seq-icon-btn" data-action="down" aria-label="Move step ${index + 1} down"${index === count - 1 ? ' disabled' : ''}>↓</button>
      <button type="button" class="seq-icon-btn" data-action="remove" aria-label="Remove step ${index + 1}"${count === 1 ? ' disabled title="A sequence keeps one step at least: delete it instead"' : ''}>✕</button>
    </span>
  </li>`;
};

const renderSequenceCard = (seq, node, blocked) => {
  const open = state.sequenceOpen === seq.id;
  const adding = state.sequenceAdding?.id === seq.id;
  const runOff = !!blocked || sequenceCommandsRefused(seq);
  const count = seq.steps.length;
  const steps = open ? `<ol class="seq-steps">${seq.steps.map((step, i) => renderSequenceStep(step, i, count)).join('')}</ol>
    ${seq.steps.some((step) => step.do === 'write')
      ? '<div class="seq-card-foot"><button type="button" class="svc-btn svc-btn-small" data-action="checks">Add a check for each register written</button></div>'
      : ''}` : '';
  return `<div class="svc-card seq-card${open ? ' seq-card-open' : ''}" data-seq-id="${escapeHtml(seq.id)}">
    <div class="seq-card-header">
      <button type="button" class="seq-card-toggle" data-action="toggle" aria-expanded="${open}">
        <span class="svc-expand-icon" aria-hidden="true">${open ? '▾' : '▸'}</span>
        <span class="seq-name">${escapeHtml(seq.name)}</span>
        <span class="seq-count">${count} step${count === 1 ? '' : 's'}</span>
      </button>
      <span class="seq-actions">
        <button type="button" class="svc-btn svc-btn-small svc-send-btn" data-action="run"${runOff ? ' disabled' : ''}>Run on node ${node.node_id}</button>
        <button type="button" class="svc-btn svc-btn-small" data-action="add"${adding ? ' disabled' : ''}>${adding ? 'Adding steps…' : 'Add steps'}</button>
        <button type="button" class="svc-btn svc-btn-small svc-btn-danger" data-action="delete">Delete</button>
      </span>
    </div>
    ${steps}
  </div>`;
};

const renderSequenceRun = () => {
  const run = state.sequenceRun;
  if (!run) return '';
  const active = sequenceRunActive();
  const took = run.ended_unix ? ` in ${(run.ended_unix - run.started_unix).toFixed(1)} s` : '';
  const at = run.steps.findIndex((step) => step.status === 'running') + 1;
  const said = {
    checking: 'checking every step on the node…',
    running: `step ${at} of ${run.steps.length}`,
    done: `done${took}`, failed: `failed${took}`, stopped: `stopped${took}`,
  }[run.state] ?? run.state;
  const steps = run.steps.map((step, i) => `<li class="seq-run-step is-${escapeHtml(step.status)}">
      <span class="seq-mark" title="${escapeHtml(step.status)}">${step.status === 'running'
        ? '<span class="svc-spinner"></span>' : SEQUENCE_MARKS[step.status] ?? ''}</span>
      <span class="seq-step-index">${i + 1}</span>
      <span class="seq-step-kind">${step.do === 'read' ? 'check' : escapeHtml(step.do)}</span>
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

// The tab from what state holds; renderSequencesTab reads the server first.
const drawSequences = () => {
  const content = el('selectedNodeContent');
  const node = getSelectedNode();
  if (state.selectedDetailTab !== 'sequences' || !node) return;
  const blocked = sequenceRunBlocked(node);
  const hint = blocked || (state.noCommands ? 'The session takes no commands: only sequences of checks run.' : null);
  const total = state.sequences.length;
  const list = total
    ? `<div class="svc-panel seq-list">${state.sequences.map((seq) => renderSequenceCard(seq, node, blocked)).join('')}</div>`
    : svcStateMsg('○', 'No sequences yet', `New sequence names one. Then each register write, service call `
      + `and restart that succeeds on node ${node.node_id} is added to it as a step.`);
  content.innerHTML = `<section class="seq-panel">
    <div class="seq-toolbar">
      <span class="seq-total">${total} sequence${total === 1 ? '' : 's'}</span>
      ${hint ? `<span class="seq-hint">${escapeHtml(hint)}</span>` : ''}
      <button type="button" class="svc-btn svc-btn-small svc-send-btn" data-action="new"${state.sequenceAdding ? ' disabled' : ''}>New sequence</button>
    </div>
    <div class="seq-run-slot">${renderSequenceRun()}</div>
    ${list}
  </section>`;
  const panel = content.querySelector('.seq-panel');
  panel.addEventListener('click', onSequenceClick);
  panel.addEventListener('change', onSequenceChange);
};

const renderSequencesTab = async () => {
  const content = el('selectedNodeContent');
  const nodeId = state.selectedNodeId;
  if (!state.dashboardConnected) {
    content.innerHTML = connectionPlaceholder('use sequences');
    return;
  }
  content.innerHTML = svcStateMsg('<span class="svc-spinner"></span>', 'Loading sequences…', '');
  try {
    const data = await requestJson('/api/sequences');
    state.sequences = data.sequences || [];
    state.sequenceRun = data.run || null;
  } catch (e) {
    if (state.selectedDetailTab !== 'sequences' || state.selectedNodeId !== nodeId) return;
    content.innerHTML = svcStateMsg('✕', 'Could not load the sequences', e.data?.error || e.message,
      '<button type="button" class="svc-btn svc-state-action" data-action="retry">Retry</button>');
    content.querySelector('[data-action="retry"]').addEventListener('click', renderSequencesTab);
    return;
  }
  if (state.selectedDetailTab !== 'sequences' || state.selectedNodeId !== nodeId) return;
  drawSequences();
  followSequenceRun();
};

// The latest run, each second while the tab shows: patched in place while it goes, so that Stop takes
// every click; the whole tab drawn again when one starts or ends, for the Run buttons.
const sequenceRunSlot = () => (state.selectedDetailTab === 'sequences'
  ? el('selectedNodeContent').querySelector('.seq-run-slot') : null);

const followSequenceRun = () => {
  clearTimeout(sequencePollTimer);
  sequencePollTimer = setTimeout(async () => {
    sequencePollTimer = null;
    if (!sequenceRunSlot()) return;
    const wasActive = sequenceRunActive();
    try {
      state.sequenceRun = (await requestJson('/api/sequences')).run || null;
    } catch {
      // the backend briefly unreachable: try again
    }
    const slot = sequenceRunSlot();  // the tab may have been drawn again meanwhile
    if (!slot) return;
    if (wasActive !== sequenceRunActive()) {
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

const saveSequenceSteps = async (seq, steps) => {
  try {
    upsertSequence(await requestJson(`/api/sequences/${encodeURIComponent(seq.id)}`, {
      method: 'PUT', body: JSON.stringify({ name: seq.name, steps }),
    }));
  } catch (e) {
    showToast(`"${seq.name}" was not saved: ${e.data?.error || e.message}`, 'error');
  }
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
  const node = getSelectedNode();
  if (!node) return;
  const name = (await askText({
    title: 'New sequence',
    message: `Name it. Then each register write, service call and restart that succeeds on node ${node.node_id} `
      + 'is added to it as a step, until you click Done.',
    confirmLabel: 'Add steps',
  }))?.trim();
  if (!name) return;
  if (name.length > SEQUENCE_NAME_CHARS) {
    showToast(`A sequence's name has ${SEQUENCE_NAME_CHARS} characters at most`, 'error');
    return;
  }
  startAddingSteps({ id: null, name, steps: [] }, node.node_id);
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
  const node = getSelectedNode();
  if (!node) return;
  const confirmed = await askConfirm({
    title: 'Run sequence',
    subject: seq.name,
    meta: describeNode(node.node_id),
    message: 'Every step is checked on the node first. Then they go one at a time; the first that fails '
      + 'stops the run, and nothing is undone.',
    rows: seq.steps.map((step, i) => [`${i + 1} ${step.do === 'read' ? 'check' : step.do}`, describeStep(step)]),
    confirmLabel: 'Run',
  });
  if (!confirmed) return;
  try {
    state.sequenceRun = await requestJson('/api/sequences/run', {
      method: 'POST',
      body: JSON.stringify({ node_id: node.node_id, unique_id: node.unique_id_hex || undefined,
        name: seq.name, steps: seq.steps }),
    });
  } catch (e) {
    showToast(`"${seq.name}" did not run: ${e.data?.error || e.message}`, 'error');
    return;
  }
  drawSequences();
  followSequenceRun();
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
  const seq = state.sequences.find((s) => s.id === button.closest('.seq-card')?.dataset.seqId);
  if (!seq) return;
  if (action === 'toggle') {
    state.sequenceOpen = state.sequenceOpen === seq.id ? null : seq.id;
    drawSequences();
  } else if (action === 'run') {
    runSequence(seq);
  } else if (action === 'add') {
    startAddingSteps(seq, getSelectedNode()?.node_id);
  } else if (action === 'delete') {
    deleteSequence(seq);
  } else if (action === 'checks') {
    const checks = checksForWrites(seq.steps);
    if (checks.length) saveSequenceSteps(seq, [...seq.steps, ...checks]);
    else showToast('Each register written is checked already', 'info', 2500);
  } else {
    saveSequenceSteps(seq, editedSteps(seq.steps, Number(button.closest('.seq-step').dataset.index), action));
  }
};

// A write's value or a check's expected value, changed in its step; an empty check holds any value.
const onSequenceChange = (e) => {
  const input = e.target.closest('.seq-step-input');
  const seq = input && state.sequences.find((s) => s.id === input.closest('.seq-card')?.dataset.seqId);
  if (!seq) return;
  const index = Number(input.closest('.seq-step').dataset.index);
  const step = { ...seq.steps[index] };
  if (input.dataset.field === 'expect' && input.value === '') {
    delete step.expect;
  } else {
    const problem = step.type ? validateRegValue(input.value, step.type) : null;
    input.classList.toggle('reg-input-invalid', !!problem);
    input.setAttribute('aria-invalid', String(!!problem));
    input.title = problem || '';
    if (problem) {
      showToast(problem, 'error');
      return;
    }
    step[input.dataset.field] = input.value;
  }
  saveSequenceSteps(seq, seq.steps.map((s, i) => (i === index ? step : s)));
};

// ── Adding steps by doing them ──

const startAddingSteps = (seq, nodeId) => {
  if (nodeId == null) return;
  state.sequenceAdding = { id: seq.id, name: seq.name, steps: [...seq.steps], nodeId, saving: Promise.resolve() };
  renderSequenceAdding();
  drawSequences();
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
  el('sequenceAddingDone').onclick = stopAddingSteps;
};

// `step`, done on `nodeId`, added to the sequence that takes steps, if that is its node. Saves go one
// after another, each the steps saved so far and this one: the first creates the sequence.
const noteSequenceStep = (nodeId, step) => {
  const adding = state.sequenceAdding;
  if (!adding || adding.nodeId !== nodeId) return;
  adding.saving = adding.saving.then(async () => {
    const steps = [...adding.steps, step];
    try {
      const saved = await requestJson(adding.id ? `/api/sequences/${encodeURIComponent(adding.id)}` : '/api/sequences', {
        method: adding.id ? 'PUT' : 'POST', body: JSON.stringify({ name: adding.name, steps }),
      });
      adding.id = saved.id;
      adding.steps = saved.steps;
      upsertSequence(saved);
      showToast(`Step ${steps.length} added to "${adding.name}": ${step.do === 'read' ? 'check' : step.do} `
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
