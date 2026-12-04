// Service interaction panel — discover, invoke, and inspect Cyphal services.
// Implements full empty/loading/error state cascade per state design.

const SVC_SCHEMA_ERROR = Symbol('svc-schema-error');

const svcStateMsg = (icon, message, helper, actionHtml) => `
  <div class="svc-state">
    <span class="svc-state-icon">${icon}</span>
    <p class="svc-state-message">${escapeHtml(message)}</p>
    ${helper ? `<p class="svc-state-helper">${escapeHtml(helper)}</p>` : ''}
    ${actionHtml || ''}
  </div>`;

const svcSkeleton = () => `
  <div class="svc-panel svc-panel-skeleton">
    <div class="svc-skeleton-card"></div>
    <div class="svc-skeleton-card"></div>
    <div class="svc-skeleton-card"></div>
  </div>`;

const fetchServiceSchema = async (nodeId) => {
  try {
    const data = await requestJson(`/api/services/${nodeId}`);
    const services = data.services || [];
    state.serviceSchemas.set(nodeId, services);
    if (services.some((s) => s.callable === false)) {
      setTimeout(() => state.serviceSchemas.delete(nodeId), 3000);
    }
  } catch {
    state.serviceSchemas.set(nodeId, SVC_SCHEMA_ERROR);
    setTimeout(() => state.serviceSchemas.delete(nodeId), 5000);
  }
};

const renderServiceField = (field) => {
  const id = `svc-field-${field.name}`;
  const typeHint = field.type || '';
  if (field.kind === 'composite' && field.fields && field.fields.length) {
    const subInputs = field.fields.map((sub) => `
      <div class="svc-subfield">
        <label class="svc-field-label" for="svc-field-${field.name}.${sub.name}">
          ${escapeHtml(sub.name)} <span class="svc-type-hint">${escapeHtml(sub.type)}</span>
        </label>
        <input class="svc-field-input" id="svc-field-${field.name}.${sub.name}"
               data-field="${escapeHtml(field.name)}" data-subfield="${escapeHtml(sub.name)}"
               data-type="${escapeHtml(field.type)}"
               placeholder="${escapeHtml(sub.type)}" />
      </div>
    `).join('');
    return `<details class="svc-fieldset">
      <summary class="svc-field-label svc-fieldset-toggle">${escapeHtml(field.name)} <span class="svc-type-hint">${escapeHtml(typeHint)}</span></summary>
      <div class="svc-fieldset-body">${subInputs}</div>
    </details>`;
  }
  return `<div class="svc-field">
    <label class="svc-field-label" for="${id}">
      ${escapeHtml(field.name)} <span class="svc-type-hint">${escapeHtml(typeHint)}</span>
    </label>
    <input class="svc-field-input" id="${id}" data-field="${escapeHtml(field.name)}" placeholder="${escapeHtml(typeHint)}" />
  </div>`;
};

const renderServiceHistory = (_nodeId, serviceId) => {
  return `<div class="svc-history-container" data-service-id="${serviceId}"></div>`;
};

const _loadPersistentHistory = async (parentEl, nodeId) => {
  const containers = parentEl.querySelectorAll('.svc-history-container');
  for (const container of containers) {
    const serviceId = Number(container.dataset.serviceId);
    if (!serviceId) continue;
    try {
      const node = getSelectedNode();
      const uidParam = node?.unique_id_hex ? `&unique_id=${node.unique_id_hex}` : (nodeId != null ? `&node_id=${nodeId}` : '');
      const data = await requestJson(`/api/services/${serviceId}/history?range=7d&limit=50${uidParam}`);
      const entries = data.history || [];
      if (!entries.length) {
        container.innerHTML = '';
        continue;
      }
      const isOpen = state._svcHistoryOpen ? ' open' : '';
      let html = `<details class="svc-history"${isOpen}><summary class="svc-history-toggle">History (${entries.length})</summary><div class="svc-history-list">`;
      for (const entry of entries) {
        const time = new Date(entry.timestamp_unix * 1000).toLocaleTimeString([], { hour: '2-digit', minute: '2-digit', hour12: false });
        const date = new Date(entry.timestamp_unix * 1000).toLocaleDateString([], { day: '2-digit', month: '2-digit' });
        const nodeName = entry.node_name || '';
        const nodeLabel = `Node ${entry.node_id}${nodeName ? ' (' + escapeHtml(nodeName) + ')' : ''}`;
        const uid = entry.node_unique_id ? entry.node_unique_id.map((b) => b.toString(16).padStart(2, '0')).join('') : '';
        const uidHtml = uid ? `<span class="svc-history-uid" title="${escapeHtml(uid)}">${escapeHtml(uid.slice(0, 8))}…</span>` : '';

        const responseHtml = entry.response
          ? `<pre class="svc-history-body">${escapeHtml(entry.response)}</pre>`
          : '';

        if (entry.status === 'ok') {
          if (entry.response) {
            html += `<details class="svc-history-entry svc-history-ok">
              <summary class="svc-history-row">
                <span class="svc-history-time">${escapeHtml(date)} ${escapeHtml(time)}</span>
                <span class="svc-history-node">${escapeHtml(nodeLabel)}</span>${uidHtml}
                <span class="svc-status-badge svc-badge-ok">&#10003; ${entry.latency_ms}ms</span>
              </summary>
              ${responseHtml}
            </details>`;
          } else {
            html += `<div class="svc-history-entry svc-history-row svc-history-ok">
              <span class="svc-history-time">${escapeHtml(date)} ${escapeHtml(time)}</span>
              <span class="svc-history-node">${escapeHtml(nodeLabel)}</span>${uidHtml}
              <span class="svc-status-badge svc-badge-ok">&#10003; ${entry.latency_ms}ms</span>
            </div>`;
          }
        } else if (entry.status === 'timeout') {
          html += `<div class="svc-history-entry svc-history-row svc-history-timeout">
            <span class="svc-history-time">${escapeHtml(date)} ${escapeHtml(time)}</span>
            <span class="svc-history-node">${escapeHtml(nodeLabel)}</span>${uidHtml}
            <span class="svc-status-badge svc-badge-timeout">&#10007; timeout ${entry.latency_ms}ms</span>
          </div>`;
        } else {
          html += `<div class="svc-history-entry svc-history-row svc-history-error">
            <span class="svc-history-time">${escapeHtml(date)} ${escapeHtml(time)}</span>
            <span class="svc-history-node">${escapeHtml(nodeLabel)}</span>${uidHtml}
            <span class="svc-status-badge svc-badge-error">&#10007; ${escapeHtml(entry.status || 'error')}</span>
          </div>`;
        }
      }
      html += '</div></details>';
      container.innerHTML = html;
      const detailsEl = container.querySelector('details.svc-history');
      if (detailsEl) {
        detailsEl.addEventListener('toggle', () => { state._svcHistoryOpen = detailsEl.open; });
      }
    } catch {
      container.innerHTML = '';
    }
  }
};

const renderServiceCard = (svc, forSubjects = false) => {
  const isCallable = svc.callable !== false;
  const expandedId = forSubjects ? state._subjectExpandedServiceId : state.expandedServiceId;
  const isExpanded = isCallable && expandedId === svc.service_id;
  const typeName = svc.full_type ? escapeHtml(dsdlTypeName(svc.full_type)) : `Service ${svc.service_id}`;
  const hasFields = svc.request_fields && svc.request_fields.length > 0;
  const schemaIncomplete = isCallable && !svc.request_fields;

  let formHtml = '';
  if (isExpanded) {
    let fieldsHtml;
    if (schemaIncomplete) {
      fieldsHtml = '<p class="svc-no-fields svc-schema-warn">Schema unavailable — you can still send an empty request.</p>';
    } else if (!hasFields) {
      fieldsHtml = '<p class="svc-no-fields">No request fields — sends empty request.</p>';
    } else {
      fieldsHtml = svc.request_fields.map(renderServiceField).join('');
    }

    const callState = forSubjects ? state._subjectServiceCallState : state.serviceCallState;
    const activeNodeId = forSubjects ? state._subjectServiceNodeId : state.selectedNodeId;
    const isThisCall = callState && callState.serviceId === svc.service_id && callState.nodeId === activeNodeId;
    const isSending = isThisCall && callState.status === 'sending';

    let responseHtml = '';
    if (!isThisCall || callState.status === 'idle') {
      responseHtml = `<div class="svc-response svc-response-idle">
        <span class="svc-idle-text">Response will appear here after sending a request.</span>
      </div>`;
    } else if (isSending) {
      responseHtml = `<div class="svc-response svc-response-sending">
        <span class="svc-spinner"></span>
        <span class="svc-sending-text">Waiting for response from node ${activeNodeId}…</span>
      </div>`;
    } else if (callState.status === 'done') {
      responseHtml = `<div class="svc-response svc-response-ok">
        <div class="svc-response-header">
          <span class="svc-status-badge svc-badge-ok">&#10003; ${callState.latencyMs}ms</span>
          <button type="button" class="svc-btn svc-btn-small svc-copy-btn" aria-label="Copy response">Copy</button>
          <button type="button" class="svc-btn svc-btn-small svc-repeat-btn" aria-label="Repeat request">Repeat</button>
        </div>
        <pre class="svc-response-body">${escapeHtml(callState.response)}</pre>
      </div>`;
    } else if (callState.status === 'timeout') {
      responseHtml = `<div class="svc-response svc-response-timeout">
        <div class="svc-response-header">
          <span class="svc-status-badge svc-badge-timeout">&#10007; No response within ${callState.latencyMs}ms</span>
          <button type="button" class="svc-btn svc-btn-small svc-repeat-btn" aria-label="Retry request">Retry</button>
        </div>
        <p class="svc-error-text">The node did not respond in time. It may be busy or the service ID may be incorrect.</p>
      </div>`;
    } else if (callState.status === 'node-lost') {
      responseHtml = `<div class="svc-response svc-response-error">
        <div class="svc-response-header">
          <span class="svc-status-badge svc-badge-error">&#10007; Node offline</span>
        </div>
        <p class="svc-error-text">Node ${callState.nodeId} went offline during the request. The request may or may not have been received.</p>
      </div>`;
    } else if (callState.status === 'error') {
      responseHtml = `<div class="svc-response svc-response-error">
        <div class="svc-response-header">
          <span class="svc-status-badge svc-badge-error">&#10007; Request failed</span>
          <button type="button" class="svc-btn svc-btn-small svc-repeat-btn" aria-label="Retry request">Retry</button>
        </div>
        <p class="svc-error-text">${escapeHtml(callState.error)}</p>
      </div>`;
    }

    const historyHtml = renderServiceHistory(activeNodeId, svc.service_id);
    formHtml = `<div class="svc-form">
      ${fieldsHtml}
      <div class="svc-actions">
        <button type="button" class="svc-btn svc-send-btn" data-service-id="${svc.service_id}" ${isSending ? 'disabled' : ''}>
          ${isSending ? 'Sending…' : 'Send Request'}
        </button>
      </div>
      ${responseHtml}
      ${historyHtml}
    </div>`;
  }

  const badgeHtml = !isCallable
    ? '<span class="svc-incomplete-badge svc-badge-unavailable">DSDL missing</span>'
    : schemaIncomplete ? '<span class="svc-incomplete-badge">no schema</span>' : '';

  const cardCls = [
    'svc-card',
    isExpanded ? 'svc-card-expanded' : '',
    !isCallable ? 'svc-card-unavailable' : '',
  ].filter(Boolean).join(' ');

  return `<div class="${cardCls}" data-service-id="${svc.service_id}">
    <div class="svc-card-header${!isCallable ? ' svc-card-header-static' : ''}" data-service-id="${svc.service_id}">
      ${isCallable ? `<span class="svc-expand-icon">${isExpanded ? '▾' : '▸'}</span>` : ''}
      <span class="svc-service-id">${svc.service_id}</span>
      <span class="svc-service-type" title="${escapeHtml(dsdlTypeName(svc.full_type) || '')}">${typeName}</span>
      ${badgeHtml}
    </div>
    ${formHtml}
  </div>`;
};

const collectFormAttributes = (cardEl, schema) => {
  const attributes = {};
  const fields = schema.request_fields || [];
  for (const field of fields) {
    if (field.kind === 'composite') {
      // Every sub-field given, by name. Values stay strings: the node's
      // types convert them, and a number would not fit a string-like array.
      const value = {};
      for (const input of cardEl.querySelectorAll(`[data-field="${field.name}"][data-subfield]`)) {
        if (input.value.trim()) value[input.dataset.subfield] = input.value.trim();
      }
      // No sub-field schema: one input, set on the composite's first field.
      const single = cardEl.querySelector(`[data-field="${field.name}"]:not([data-subfield])`);
      if (Object.keys(value).length) {
        attributes[field.name] = { value, type: field.type };
      } else if (single && single.value.trim()) {
        attributes[field.name] = { value: single.value.trim(), type: field.type };
      }
    } else {
      const input = cardEl.querySelector(`[data-field="${field.name}"]`);
      if (input && input.value.trim()) {
        let val = input.value.trim();
        const num = Number(val);
        if (!isNaN(num) && val !== '') val = num;
        attributes[field.name] = { value: val };
      }
    }
  }
  return attributes;
};

const _getServiceContainer = () => {
  if (state.activeView === 'subjects') {
    const inline = document.getElementById('subjectInlineDetail');
    return inline?.querySelector('.svc-inline-form') || inline || el('selectedNodeContent');
  }
  return el('selectedNodeContent');
};

const saveFormState = () => {
  const container = _getServiceContainer();
  const values = {};
  container.querySelectorAll('.svc-field-input').forEach((input) => {
    if (input.value) values[input.id] = input.value;
  });
  const openDetails = [];
  container.querySelectorAll('details.svc-fieldset[open]').forEach((d) => {
    const summary = d.querySelector('summary');
    if (summary) openDetails.push(summary.textContent.trim());
  });
  return { values, openDetails };
};

const restoreFormState = (saved) => {
  const container = _getServiceContainer();
  for (const [id, val] of Object.entries(saved.values)) {
    const input = container.querySelector(`#${CSS.escape(id)}`);
    if (input) input.value = val;
  }
  container.querySelectorAll('details.svc-fieldset').forEach((d) => {
    const summary = d.querySelector('summary');
    if (summary && saved.openDetails.includes(summary.textContent.trim())) {
      d.open = true;
    }
  });
};

const _setCallState = (val, forSubjects = false) => {
  if (forSubjects) state._subjectServiceCallState = val;
  else state.serviceCallState = val;
};

const _getCallState = (forSubjects = false) => {
  return forSubjects ? state._subjectServiceCallState : state.serviceCallState;
};

const sendServiceRequest = async (nodeId, serviceId) => {
  const inSubjectsView = state.activeView === 'subjects';
  const container = _getServiceContainer();
  const card = container.querySelector(`.svc-card[data-service-id="${serviceId}"]`);
  if (!card) return;

  const services = state.serviceSchemas.get(nodeId) || [];
  if (services === SVC_SCHEMA_ERROR) return;
  const schema = services.find((s) => s.service_id === serviceId);
  if (!schema) return;

  const attributes = collectFormAttributes(card, schema);
  const saved = saveFormState();

  _setCallState({ nodeId, serviceId, status: 'sending', response: null, error: null, latencyMs: null }, inSubjectsView);
  _rerenderServiceUI(inSubjectsView, schema, nodeId);
  restoreFormState(saved);

  try {
    const data = await requestJson(`/api/services/${nodeId}/${serviceId}/call`, {
      method: 'POST',
      body: JSON.stringify({ attributes }),
    });

    const nodes = state.latestNodesPayload?.nodes;
    const nodeInfo = nodes ? nodes[String(nodeId)] : null;
    if ((!nodeInfo || nodeInfo.has_disappeared) && _getCallState(inSubjectsView)?.status === 'sending') {
      _setCallState({ nodeId, serviceId, status: 'node-lost', response: null, error: 'Node went offline', latencyMs: null }, inSubjectsView);
      _rerenderServiceUI(inSubjectsView, schema, nodeId);
      restoreFormState(saved);
      return;
    }

    if (data.status === 'ok') {
      _setCallState({ nodeId, serviceId, status: 'done', response: data.response, error: null, latencyMs: data.latency_ms }, inSubjectsView);
      noteSequenceCall(nodeId, serviceId, schema.full_type, attributes, data.response);
    } else if (data.status === 'timeout') {
      _setCallState({ nodeId, serviceId, status: 'timeout', response: null, error: data.error, latencyMs: data.latency_ms }, inSubjectsView);
    } else {
      _setCallState({ nodeId, serviceId, status: 'error', response: null, error: data.error || 'Unknown error', latencyMs: data.latency_ms }, inSubjectsView);
    }
    const idx = state.serviceCallHistory.findIndex((h) => h.serviceId === serviceId);
    const entry = { serviceId, nodeId, timestamp: Date.now() };
    if (idx >= 0) state.serviceCallHistory[idx] = entry;
    else state.serviceCallHistory.push(entry);
  } catch (e) {
    // 504 timeout (HTTP) and 500 generic backend exception both carry a
    // structured body — distinguish so the call panel reads "Timed out"
    // with the real latency, not a flat "error".
    const body = e?.data || {};
    if (e?.status === 504 || body.status === 'timeout') {
      _setCallState({
        nodeId, serviceId, status: 'timeout', response: null,
        error: body.error || e.message || 'Service call timed out',
        latencyMs: body.latency_ms ?? null,
      }, inSubjectsView);
    } else {
      _setCallState({
        nodeId, serviceId, status: 'error', response: null,
        error: body.error || e.message || 'Request failed',
        latencyMs: body.latency_ms ?? null,
      }, inSubjectsView);
    }
  }

  _rerenderServiceUI(inSubjectsView, schema, nodeId);
  restoreFormState(saved);
};

const _rerenderServiceUI = (inSubjectsView, schema, nodeId) => {
  if (inSubjectsView && typeof renderSubjectServiceCard === 'function' && schema) {
    renderSubjectServiceCard(schema, nodeId);
  } else if (!inSubjectsView) {
    renderServicesTab();
  }
};

const bindServiceCardEvents = (content, nodeId, forSubjects = false) => {
  content.querySelectorAll('.svc-card-header:not(.svc-card-header-static)').forEach((header) => {
    header.addEventListener('click', () => {
      const sid = Number(header.dataset.serviceId);
      if (forSubjects) {
        state._subjectExpandedServiceId = state._subjectExpandedServiceId === sid ? null : sid;
        state._subjectServiceCallState = null;
        const schemas = state.serviceSchemas.get(nodeId) || [];
        const svc = Array.isArray(schemas) && schemas.find((s) => s.service_id === sid);
        if (svc) renderSubjectServiceCard(svc, nodeId);
      } else {
        state.expandedServiceId = state.expandedServiceId === sid ? null : sid;
        state.serviceCallState = null;
        renderServicesTab();
      }
    });
  });

  content.querySelectorAll('.svc-send-btn').forEach((btn) => {
    btn.addEventListener('click', () => {
      const sid = Number(btn.dataset.serviceId);
      sendServiceRequest(nodeId, sid);
    });
  });

  content.querySelectorAll('.svc-copy-btn').forEach((btn) => {
    btn.addEventListener('click', () => {
      const cs = _getCallState(forSubjects);
      if (cs?.response) {
        navigator.clipboard.writeText(cs.response);
        showToast('Copied to clipboard', 'info', 2000);
      }
    });
  });

  content.querySelectorAll('.svc-repeat-btn').forEach((btn) => {
    btn.addEventListener('click', () => {
      const cs = _getCallState(forSubjects);
      if (cs) {
        sendServiceRequest(cs.nodeId, cs.serviceId);
      }
    });
  });
};

// uavcan.node.ExecuteCommand, on its fixed service-ID, and the commands offered
// as buttons. Status names follow the order of its STATUS_* constants.
const EXECUTE_COMMAND_SERVICE_ID = 435;
const COMMAND_RESTART = 65535;
const NODE_COMMANDS = [
  { command: COMMAND_RESTART, label: 'Restart', question: (id) => `Restart ${describeNode(id)}?` },
  { command: 65532, label: 'Factory reset', danger: true,
    question: (id) => `Factory reset ${describeNode(id)}? Its registers return to their defaults.` },
];
const EXECUTE_COMMAND_STATUS = ['success', 'failure', 'not authorized', 'bad command',
  'bad parameter', 'bad state', 'internal error'];

const renderNodeCommands = (services) => {
  const served = services.some((s) => s.service_id === EXECUTE_COMMAND_SERVICE_ID && s.callable !== false);
  if (!served) return '';
  const buttons = NODE_COMMANDS.map(({ command, label, danger }) => `
    <button type="button" class="svc-btn${danger ? ' svc-btn-danger' : ''}"
            data-node-command="${command}">${label}</button>`).join('');
  return `<div class="svc-node-commands" role="group" aria-label="Node commands">${buttons}
      <button type="button" class="svc-btn" data-firmware-update>Update firmware…</button>
      <input type="file" data-firmware-file aria-label="Firmware file" hidden>
    </div>
    <div class="svc-firmware" data-firmware-status hidden></div>`;
};

const sendNodeCommand = async (nodeId, command) => {
  const { label, question, danger = false } = NODE_COMMANDS.find((c) => c.command === command);
  if (!await askConfirm({ title: label, message: question(nodeId), confirmLabel: label, danger })) return;
  try {
    const data = await requestJson(`/api/services/${nodeId}/${EXECUTE_COMMAND_SERVICE_ID}/call`, {
      method: 'POST',
      body: JSON.stringify({ attributes: { command: { value: command } } }),
    });
    const status = JSON.parse(data.response || '{}').status;
    if (status === 0) {
      showToast(`${label}: node ${nodeId} accepted`, 'info');
      const served = state.serviceSchemas.get(nodeId);
      const type = Array.isArray(served) ? served.find((s) => s.service_id === EXECUTE_COMMAND_SERVICE_ID)?.full_type : null;
      noteSequenceCall(nodeId, EXECUTE_COMMAND_SERVICE_ID, type, { command: { value: command } }, data.response);
    } else {
      showToast(`${label}: node ${nodeId} answered "${EXECUTE_COMMAND_STATUS[status] ?? `status ${status}`}"`, 'error');
    }
  } catch (e) {
    const timedOut = e?.status === 504;
    if (timedOut && command === COMMAND_RESTART) noteSequenceStep(nodeId, { do: 'restart' });  // gone before it answered
    showToast(timedOut
      ? `${label}: no answer from node ${nodeId} (it may already be restarting)`
      : `${label} failed: ${e?.data?.error || e.message}`, timedOut ? 'info' : 'error');
  }
};

// Firmware update: upload a file, tell the node to update from it, and follow
// how far the node has read it (a bootloader reads it with uavcan.file.Read).
const FIRMWARE_POLL_MS = 1000;
const FIRMWARE_STALL_S = 30;  // no reads for this long: the node is not updating
const FIRMWARE_STATE_LABEL = {
  requested: 'command accepted, waiting for the node to read the file',
  reading: 'the node is reading the file',
  transferred: 'file read; the bootloader checks it and starts it',
};
let firmwarePollTimer = null;

// The backend takes plain file names only.
const firmwareFileName = (name) =>
  name.replace(/[^A-Za-z0-9._-]/g, '_').replace(/^[^A-Za-z0-9]+/, '').slice(0, 128) || 'firmware.bin';

// Shows `update` in `box`; true once there is nothing more to follow.
const renderFirmwareStatus = (box, update) => {
  box.hidden = !update;
  if (!update) return true;
  const percent = update.bytes ? Math.min(100, Math.round((update.read / update.bytes) * 100)) : 0;
  const quiet = Date.now() / 1000 - update.updated_unix > FIRMWARE_STALL_S;
  const done = update.state === 'transferred' && update.mode === 'OPERATIONAL';
  const stalled = quiet && update.state !== 'transferred';
  const label = done ? 'done: the node runs again'
    : stalled ? `no reads for ${FIRMWARE_STALL_S} s: does the node have a Cyphal bootloader?`
    : FIRMWARE_STATE_LABEL[update.state] ?? update.state;
  box.innerHTML = `
    <div class="svc-firmware-head">
      <span class="svc-firmware-file">${escapeHtml(update.file)}</span>
      <span class="svc-firmware-meta">${escapeHtml(formatBytes(update.read))} / ${escapeHtml(formatBytes(update.bytes))} · ${percent}%</span>
    </div>
    <progress class="svc-firmware-bar" max="100" value="${percent}" aria-label="Firmware read by the node"></progress>
    <div class="svc-firmware-state${stalled ? ' is-stalled' : ''}">${escapeHtml(label)}${
      update.mode ? ` · node mode ${escapeHtml(update.mode)}` : ''}</div>`;
  return done || quiet;
};

const followFirmwareUpdate = (nodeId, box) => {
  clearTimeout(firmwarePollTimer);
  const poll = async () => {
    if (!box.isConnected || state.selectedNodeId !== nodeId) return;
    let finished = false;
    try {
      const data = await requestJson('/api/firmware');
      finished = renderFirmwareStatus(box, data.updates?.[nodeId]);
    } catch {
      // backend briefly unreachable: try again
    }
    if (!finished) firmwarePollTimer = setTimeout(poll, FIRMWARE_POLL_MS);
  };
  poll();
};

const startFirmwareUpdate = async (nodeId, file, box) => {
  const question = `Update ${describeNode(nodeId)} with ${file.name} (${formatBytes(file.size)})?\n\n`
    + 'It restarts into its bootloader, which must speak Cyphal, and reads the file from Cynitor.';
  if (!await askConfirm({ title: 'Update firmware', message: question, confirmLabel: 'Update' })) return;
  const name = firmwareFileName(file.name);
  try {
    await requestJson(`/api/firmware?name=${encodeURIComponent(name)}`, {
      method: 'POST', body: file, headers: { 'Content-Type': 'application/octet-stream' },
    });
    await requestJson(`/api/nodes/${nodeId}/firmware`, {
      method: 'POST', body: JSON.stringify({ file: name }),
    });
    showToast(`Update firmware: node ${nodeId} accepted`, 'info');
    followFirmwareUpdate(nodeId, box);
  } catch (e) {
    showToast(`Update firmware failed: ${e?.data?.error || e.message}`, 'error');
  }
};

const bindFirmwareUpdate = (content, nodeId) => {
  const box = content.querySelector('[data-firmware-status]');
  const input = content.querySelector('[data-firmware-file]');
  if (!box || !input) return;
  content.querySelector('[data-firmware-update]').addEventListener('click', () => input.click());
  input.addEventListener('change', () => {
    const [file] = input.files;
    input.value = '';  // picking the same file again fires change again
    if (file) startFirmwareUpdate(nodeId, file, box);
  });
  followFirmwareUpdate(nodeId, box);  // an update started earlier
};

const renderServicesTab = async () => {
  const content = el('selectedNodeContent');
  const nodeId = state.selectedNodeId;

  // State 1: backend not connected
  if (!state.dashboardConnected) {
    if (state.pendingReconnect) {
      content.innerHTML = svcStateMsg(
        '<span class="svc-spinner"></span>', 'Reconnecting to backend…',
        'Restoring previous session.'
      );
    } else {
      content.innerHTML = svcStateMsg(
        '⏻', 'Not connected to backend',
        'Connect to the backend server to discover node services.',
        '<button class="svc-btn svc-state-action" data-action="connect-backend">Connect</button>'
      );
      content.querySelector('[data-action="connect-backend"]')?.addEventListener('click', () => {
        el('connectDashboardBtn')?.click();
      });
    }
    return;
  }

  // State 2/3: CAN not connected or connecting
  if (state.canState !== CONN.CONNECTED) {
    if (state.canState === CONN.CONNECTING) {
      content.innerHTML = svcStateMsg(
        '<span class="svc-spinner"></span>', 'Connecting to CAN interface…',
        'Establishing CAN bus connection. This usually takes a few seconds.'
      );
    } else {
      content.innerHTML = svcStateMsg(
        '⛓', 'CAN bus not connected',
        'Connect a CAN interface to discover online nodes and their services.',
        '<button class="svc-btn svc-state-action" data-action="connect-can">Connect CAN</button>'
      );
      content.querySelector('[data-action="connect-can"]')?.addEventListener('click', () => {
        el('connectCanBtn')?.click();
      });
    }
    return;
  }

  // State 4: no node selected
  if (nodeId == null) {
    content.innerHTML = svcStateMsg(
      '◎', 'Select a node to inspect its services',
      'Choose a node from the table above to view and call its advertised services.'
    );
    return;
  }

  // State 5: node disappeared
  const node = getSelectedNode();
  const offlineLabel = getNodeAlias(node?.unique_id) || node?.name || `Node ${nodeId}`;
  const hasStaleSchema = state.serviceSchemas.has(nodeId);
  if (!node || node.has_disappeared) {
    if (hasStaleSchema && state.serviceSchemas.get(nodeId) !== SVC_SCHEMA_ERROR) {
      const services = state.serviceSchemas.get(nodeId) || [];
      if (services.length) {
        state.expandedServiceId = null;
        const cards = services.map(svc => renderServiceCard(svc)).join('');
        content.innerHTML = `
          <div class="svc-stale-banner" role="alert">
            <span class="svc-stale-icon">⚠</span>
            ${escapeHtml(offlineLabel)} is offline — services are unavailable.
          </div>
          <section class="svc-panel svc-panel-stale">${cards}</section>`;
        return;
      }
    }
    const serverIds = node?.servers || [];
    if (serverIds.length) {
      const cards = serverIds.map((sid) => `<div class="svc-card svc-card-unavailable">
        <div class="svc-card-header svc-card-header-static">
          <span class="svc-service-id">${sid}</span>
          <span class="svc-service-type">Service ${sid}</span>
        </div>
      </div>`).join('');
      content.innerHTML = `
        <div class="svc-stale-banner" role="alert">
          <span class="svc-stale-icon">⚠</span>
          ${escapeHtml(offlineLabel)} is offline — services are unavailable.
        </div>
        <section class="svc-panel svc-panel-stale">${cards}</section>`;
      return;
    }
    content.innerHTML = svcStateMsg(
      '⚠', `${escapeHtml(offlineLabel)} is offline`,
      'This node disappeared from the CAN bus. Its services are unavailable until it returns.'
    );
    return;
  }

  // State 6: loading schema
  if (!state.serviceSchemas.has(nodeId)) {
    content.innerHTML = svcStateMsg(
      '<span class="svc-spinner"></span>',
      `Fetching services from node ${nodeId}…`,
      'Requesting service metadata. This may take a moment if the node has many registers.'
    ) + svcSkeleton();
    await fetchServiceSchema(nodeId);
    // Re-check that user hasn't navigated away during fetch
    if (state.selectedNodeId !== nodeId || state.selectedDetailTab !== 'servers') return;
  }

  // State 7: schema fetch failed
  const schema = state.serviceSchemas.get(nodeId);
  if (schema === SVC_SCHEMA_ERROR) {
    content.innerHTML = svcStateMsg(
      '✕', `Failed to load services for node ${nodeId}`,
      'Could not reach the backend. Check your connection and try again.',
      '<button class="svc-btn svc-state-action" data-action="retry-schema">Retry</button>'
    );
    content.querySelector('[data-action="retry-schema"]')?.addEventListener('click', () => {
      state.serviceSchemas.delete(nodeId);
      renderServicesTab();
    });
    return;
  }

  // State 8: no services
  const services = [...(schema || [])].sort((a, b) => a.service_id - b.service_id);
  if (!services.length) {
    content.innerHTML = svcStateMsg(
      '○', `Node ${nodeId} has no services`,
      'This node does not advertise any service registers. It may only support pub/sub.'
    );
    return;
  }

  // State 9+: render service cards
  content.innerHTML = `${renderNodeCommands(services)}
    <section class="svc-panel">${services.map(svc => renderServiceCard(svc)).join('')}</section>`;
  bindServiceCardEvents(content, nodeId);
  content.querySelectorAll('[data-node-command]').forEach((btn) => {
    btn.addEventListener('click', () => sendNodeCommand(nodeId, Number(btn.dataset.nodeCommand)));
  });
  bindFirmwareUpdate(content, nodeId);
  _loadPersistentHistory(content, nodeId);
};
