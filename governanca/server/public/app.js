"use strict";
const $ = id => document.getElementById(id);
const markdown = typeof markdownit === 'function'
  ? markdownit({ html: false, linkify: true, breaks: true }).disable('image') : null;
function contentBlock(label, text) {
  const block = document.createElement('div');
  block.className = 'interaction-message markdown-content';
  block.dataset.label = label;
  block.setAttribute('role', 'group');
  block.setAttribute('aria-label', label);
  const content = String(text || 'Sem texto capturado');
  if (markdown) block.innerHTML = markdown.render(content);
  else block.textContent = content;
  return block;
}
const requestedTv = location.pathname === '/tv';
const show = screen => {
  for (const id of ['login', 'portal', 'tv']) $(`${id}-screen`).hidden = id !== screen;
  document.body.classList.toggle('tv-mode', screen === 'tv');
  const path = screen === 'tv' ? '/tv' : '/';
  if (location.pathname !== path) history.replaceState(null, '', path);
};
async function api(url, options = {}) {
  const response = await fetch(url, {
    credentials: 'same-origin',
    ...options,
    headers: options.body ? { 'Content-Type': 'application/json' } : undefined,
  });
  if (!response.ok) throw Error((await response.json()).detail || 'Falha na solicitação.');
  return response.status === 204 ? null : response.json();
}
function errorMessage(error) { $('message').textContent = error.message; }
let temporaryPassword = '';
let accountOperationVersion = 0;
let detailVersion = 0;
let analyticsVersion = 0;
let activityVersion = 0;
let machineHealthVersion = 0;
let deleteAttemptsVersion = 0;
let heartbeatSettingsVersion = 0;
let backupStatusVersion = 0;
let policyCatalogVersion = 0;
let activePolicyVersion = 0;
let tvRefreshTimer = null;
let tvStatusRefreshTimer = null;
let tvHasData = false;
let tvInteractionVersion = 0;
let collaboratorSearchVersion = 0;
let collaboratorCursor = null;
let collaboratorSearchText = '';
let selectedCollaborator = null;
let interactionSearchVersion = 0;
let interactionCursor = null;
function clearInteractionDetail() { detailVersion++; $('interaction-detail').replaceChildren(); }
for (const [id, page] of [['nav-overview', 'overview'], ['nav-interactions', 'interactions'],
  ['nav-health', 'health'], ['nav-policies', 'policies']]) {
  $(id).addEventListener('click', () => {
    for (const target of ['overview', 'interactions', 'health', 'policies']) {
      $(`page-${target}`).hidden = target !== page;
      const tab = $(`nav-${target}`);
      if (target === page) tab.setAttribute('aria-current', 'page');
      else tab.removeAttribute('aria-current');
    }
    if (page === 'health') { void activityAnalytics(); void machineHealth(); void conversationDeleteAttempts(); void heartbeatSettings(); void backupStatus(); }
    if (page === 'policies') void policyCatalog();
  });
}
function formatDate(value) {
  const date = new Date(value);
  return Number.isNaN(date.getTime()) ? String(value ?? '') : new Intl.DateTimeFormat('pt-BR', {
    timeZone: 'America/Sao_Paulo', dateStyle: 'short', timeStyle: 'short',
  }).format(date);
}
function departmentRows(items) {
  const target = $('departments');
  target.replaceChildren();
  for (const item of items) {
    const row = document.createElement('li');
    const title = document.createElement('strong');
    title.textContent = String(item.department_name ?? item.department_code ?? '');
    const facts = document.createElement('dl');
    for (const [label, value] of [['Plataforma', item.platform], ['Interações', item.interactions],
      ['Respostas', item.responses]]) {
      const group = document.createElement('div');
      const term = document.createElement('dt');
      term.textContent = label;
      const detail = document.createElement('dd');
      detail.textContent = String(value ?? '');
      group.append(term, detail);
      facts.append(group);
    }
    const exportLink = document.createElement('a');
    exportLink.className = 'collaborator-export';
    exportLink.href = `/api/capture/v1/admin/analytics/departments/${encodeURIComponent(item.department_code)}/export`;
    exportLink.textContent = 'Exportar interações';
    exportLink.setAttribute('aria-label', `Exportar interações de ${item.department_name || item.department_code}`);
    row.append(title, facts, exportLink);
    target.append(row);
  }
}
async function accountDepartments() {
  try {
    const result = await api('/api/auth/governance/departments');
    for (const [id, firstLabel] of [['account-department', 'Selecione um departamento']]) {
      const select = $(id);
      select.replaceChildren();
      const first = document.createElement('option');
      first.value = '';
      first.textContent = firstLabel;
      select.append(first);
      for (const department of result.departments) {
        const option = document.createElement('option');
        option.value = department.code;
        option.textContent = department.name;
        select.append(option);
      }
    }
  } catch (error) { errorMessage(error); }
}
function interactionSearchBody(loadMore) {
  const body = {};
  const query = $('interaction-query').value.trim();
  const platform = $('interaction-platform').value;
  const start = $('interaction-from').value;
  const end = $('interaction-to').value;
  if (query.length === 1) throw Error('Digite pelo menos 2 caracteres para pesquisar no conteúdo.');
  if (query) body.query = query;
  if (platform) body.platform = platform;
  if (start) body.start = new Date(`${start}Z`).toISOString();
  if (end) body.end = new Date(`${end}Z`).toISOString();
  if (body.start && body.end && body.start >= body.end) {
    throw Error('O início deve ser anterior ao fim.');
  }
  if (loadMore && interactionCursor) body.cursor = interactionCursor;
  return body;
}
function collaboratorResult(item) {
  const row = document.createElement('li');
  const button = document.createElement('button');
  button.type = 'button';
  button.className = 'collaborator-result';
  button.textContent = `${item.display_name} · ${item.employee_code} · ${item.department_name}`;
  button.addEventListener('click', () => selectCollaborator(item));
  row.append(button);
  return row;
}
async function searchCollaborators(loadMore = false) {
  const query = $('collaborator-query').value.trim();
  if (query.length < 2) return;
  const version = ++collaboratorSearchVersion;
  const append = loadMore && query === collaboratorSearchText && collaboratorCursor;
  try {
    if (!append) {
      collaboratorCursor = null;
      $('collaborators').replaceChildren();
    }
    const params = new URLSearchParams({q: query, limit: '25'});
    if (append) {
      params.set('after_name', collaboratorCursor.display_name);
      params.set('after_code', collaboratorCursor.employee_code);
    }
    const result = await api(`/api/capture/v1/admin/analytics/collaborators?${params}`);
    if (version !== collaboratorSearchVersion || $('portal-screen').hidden) return;
    for (const item of result.items || []) $('collaborators').append(collaboratorResult(item));
    collaboratorSearchText = query;
    collaboratorCursor = result.next_cursor;
    const displayed = $('collaborators').children.length;
    $('collaborator-count').textContent = result.items?.length
      ? `${displayed} colaboradores encontrados${result.next_cursor ? ' até agora.' : '.'}`
      : 'Nenhum colaborador encontrado.';
    $('collaborator-load-more').hidden = !result.next_cursor;
  } catch (error) { errorMessage(error); }
}
async function selectCollaborator(item) {
  selectedCollaborator = item;
  $('selected-collaborator').hidden = false;
  $('selected-collaborator-title').textContent = `${item.display_name} · ${item.employee_code} · ${item.department_name}`;
  $('export-collaborator').href = `/api/capture/v1/admin/analytics/collaborators/${encodeURIComponent(item.employee_code)}/export`;
  $('export-collaborator').hidden = false;
  $('interaction-search-form').reset();
  $('collaborator-interactions').replaceChildren();
  $('interaction-count').textContent = '';
  $('interaction-load-more').hidden = true;
  interactionCursor = null;
  clearInteractionDetail();
  await searchCollaboratorInteractions();
}
function renderCollaboratorInteraction(item) {
  const row = document.createElement('li');
  for (const [value, label] of [[item.platform, 'Plataforma'], [item.status, 'Status'],
    [formatDate(item.received_at), 'Recebido']]) {
    const cell = document.createElement('span');
    cell.textContent = String(value ?? '');
    cell.dataset.label = label;
    row.append(cell);
  }
  const button = document.createElement('button');
  button.type = 'button';
  button.textContent = 'Ver prompt e respostas';
  button.addEventListener('click', () => interactionDetail(item.interaction_id));
  row.append(button);
  return row;
}
async function searchCollaboratorInteractions(loadMore = false) {
  if (!selectedCollaborator || loadMore && !interactionCursor) return;
  const version = ++interactionSearchVersion;
  try {
    if (!loadMore) {
      interactionCursor = null;
      $('collaborator-interactions').replaceChildren();
      $('interaction-count').textContent = '';
      $('interaction-load-more').hidden = true;
      clearInteractionDetail();
    }
    const body = interactionSearchBody(loadMore);
    const result = await api(`/api/capture/v1/admin/analytics/collaborators/${encodeURIComponent(selectedCollaborator.employee_code)}/interactions/search`, {
      method: 'POST', body: JSON.stringify(body),
    });
    if (version !== interactionSearchVersion || $('portal-screen').hidden) return;
    if (!loadMore) {
      $('collaborator-interactions').replaceChildren();
      clearInteractionDetail();
    }
    for (const item of result.items || []) $('collaborator-interactions').append(renderCollaboratorInteraction(item));
    interactionCursor = result.next_cursor;
    $('interaction-count').textContent = $('collaborator-interactions').children.length
      ? `${$('collaborator-interactions').children.length} interações carregadas.`
      : 'Nenhuma interação corresponde aos filtros.';
    $('interaction-load-more').hidden = !interactionCursor;
  } catch (error) { errorMessage(error); }
}
async function interactionDetail(interactionId) {
  clearInteractionDetail();
  const version = detailVersion;
  const employeeCode = selectedCollaborator?.employee_code;
  if (!employeeCode) return;
  try {
    const result = await api(`/api/capture/v1/admin/analytics/collaborators/${encodeURIComponent(employeeCode)}/interactions/${encodeURIComponent(interactionId)}`);
    if (version !== detailVersion || selectedCollaborator?.employee_code !== employeeCode || $('portal-screen').hidden) return;
    $('interaction-detail').append(contentBlock('Prompt', result.prompt?.text),
      ...(result.responses || []).map((answer, index) => contentBlock(`Resposta ${index + 1}`, answer.text)));
  } catch (error) { errorMessage(error); }
}
function resetInteractionPage() {
  collaboratorSearchVersion++;
  interactionSearchVersion++;
  selectedCollaborator = null;
  interactionCursor = null;
  collaboratorCursor = null;
  collaboratorSearchText = '';
  $('collaborator-query').value = '';
  $('collaborator-count').textContent = '';
  $('collaborators').replaceChildren();
  $('collaborator-load-more').hidden = true;
  $('selected-collaborator').hidden = true;
  $('export-collaborator').hidden = true;
  $('export-collaborator').href = '#';
  $('collaborator-interactions').replaceChildren();
  $('interaction-count').textContent = '';
  $('interaction-load-more').hidden = true;
  clearInteractionDetail();
}
async function analytics() {
  const version = ++analyticsVersion;
  try {
    const [summary, departments] = await Promise.all([
      api('/api/capture/v1/admin/analytics/summary'),
      api('/api/capture/v1/admin/analytics/departments'),
    ]);
    if (version !== analyticsVersion || $('portal-screen').hidden) return;
    $('summary-interactions').textContent = new Intl.NumberFormat('pt-BR').format(summary.totals.interactions);
    $('summary-responses').textContent = new Intl.NumberFormat('pt-BR').format(summary.totals.responses);
    departmentRows(departments.departments);
  } catch (error) { errorMessage(error); }
}
async function activityAnalytics() {
  const version = ++activityVersion;
  try {
    const summary = await api(`/api/capture/v1/admin/analytics/summary?${todayParams()}`);
    if (version !== activityVersion || $('portal-screen').hidden) return;
    const totals = summary.totals;
    $('activity-interactions').textContent = new Intl.NumberFormat('pt-BR').format(totals.interactions);
    $('activity-complete').textContent = new Intl.NumberFormat('pt-BR').format(totals.complete_responses);
    $('activity-incomplete').textContent = new Intl.NumberFormat('pt-BR').format(totals.incomplete_responses);
    const lastActivity = (summary.by_department || []).map(item => item.last_activity_at)
      .filter(Boolean).sort().at(-1);
    $('activity-last-event').textContent = lastActivity
      ? `Última atividade registrada hoje: ${formatDate(lastActivity)}.`
      : 'Nenhuma atividade de captura registrada hoje.';
    $('activity-updated').textContent = `Atualizado às ${new Intl.DateTimeFormat('pt-BR', {
      timeZone: 'America/Sao_Paulo', hour: '2-digit', minute: '2-digit',
    }).format(new Date())}`;
  } catch {
    if (version !== activityVersion || $('portal-screen').hidden) return;
    $('activity-updated').textContent = 'Indisponível';
    $('activity-last-event').textContent = 'Não foi possível consultar a atividade de captura.';
  }
}
async function machineHealth() {
  const version = ++machineHealthVersion;
  try {
    const result = await api('/api/capture/v1/admin/machines/health');
    if (version !== machineHealthVersion || $('portal-screen').hidden) return;
    const items = result.items || [];
    const staleHours = Number(result.heartbeat?.heartbeat_stale_hours) || 72;
    const cutoff = Date.now() - staleHours * 60 * 60 * 1000;
    const counts = {healthy: 0, stale: 0, paused: 0, revoked: 0, unknown: 0};
    const rows = $('installation-health-rows');
    rows.replaceChildren();
    let visibleCount = 0;
    for (const item of items) {
      const seenAt = Date.parse(item.last_seen_at || '');
      const recent = Number.isFinite(seenAt) && seenAt <= Date.now() + 5 * 60_000 && seenAt >= cutoff;
      const clockSkew = Number.isFinite(seenAt) && seenAt > Date.now() + 5 * 60_000;
      const invalidSeenAt = Boolean(item.last_seen_at) && !Number.isFinite(seenAt);
      const captureEnabled = item.capture_enabled === null ? null : Number(item.capture_enabled) === 1;
      const state = item.revoked_at ? 'revoked' : clockSkew || invalidSeenAt ? 'unknown' : !recent ? 'stale'
        : captureEnabled === false ? 'paused' : captureEnabled === true ? 'healthy' : 'unknown';
      counts[state]++;
      if (state === 'revoked' && !$('show-archived-installations').checked) continue;
      visibleCount++;
      const label = ({revoked: 'Arquivada', stale: 'Sem sinal recente', paused: 'Captura pausada',
        healthy: 'Saudável', unknown: 'Estado não confirmado'})[state];
      const row = document.createElement('tr');
      for (const value of [item.person_name || 'Não identificado', item.department_name || 'Sem departamento',
        `…${String(item.installation_id || '').slice(-8)}`, item.extension_version || 'Não reportada',
        captureEnabled === null ? 'Não reportado' : captureEnabled ? 'Ativa' : 'Pausada',
        item.last_seen_at ? formatDate(item.last_seen_at) : 'Nunca']) {
        const cell = document.createElement('td');
        cell.textContent = value;
        row.append(cell);
      }
      const statusCell = document.createElement('td');
      const status = document.createElement('span');
      status.className = `status-pill ${state === 'healthy' ? 'status-ok' : 'status-warn'}`;
      status.textContent = label;
      statusCell.append(status);
      row.append(statusCell);
      const actionCell = document.createElement('td');
      if (state === 'stale') {
        const button = document.createElement('button');
        button.type = 'button';
        button.className = 'installation-action';
        button.textContent = 'Arquivar';
        button.addEventListener('click', () => archiveInstallation(item.installation_id, item.person_name));
        actionCell.append(button);
      } else if (state === 'revoked') {
        const button = document.createElement('button');
        button.type = 'button';
        button.className = 'installation-action';
        button.textContent = 'Desarquivar';
        button.addEventListener('click', () => unarchiveInstallation(item.installation_id, item.person_name));
        actionCell.append(button);
      }
      else actionCell.textContent = '—';
      row.append(actionCell);
      rows.append(row);
    }
    $('installation-count').textContent = new Intl.NumberFormat('pt-BR').format(items.length);
    $('installation-healthy').textContent = new Intl.NumberFormat('pt-BR').format(counts.healthy);
    $('installation-stale').textContent = new Intl.NumberFormat('pt-BR').format(counts.stale);
    $('installation-paused').textContent = new Intl.NumberFormat('pt-BR').format(counts.paused);
    $('installation-revoked').textContent = new Intl.NumberFormat('pt-BR').format(counts.revoked);
    $('installation-unknown').textContent = new Intl.NumberFormat('pt-BR').format(counts.unknown);
    $('installation-health-empty').hidden = visibleCount > 0;
    $('installation-health-updated').textContent = `Atualizado às ${new Intl.DateTimeFormat('pt-BR', {
      timeZone: 'America/Sao_Paulo', hour: '2-digit', minute: '2-digit',
    }).format(new Date())}`;
  } catch {
    if (version === machineHealthVersion && !$('portal-screen').hidden)
      $('installation-health-updated').textContent = 'Consulta indisponível';
  }
}
async function conversationDeleteAttempts() {
  const version = ++deleteAttemptsVersion;
  try {
    const result = await api('/api/capture/v1/admin/conversation-delete-attempts');
    if (version !== deleteAttemptsVersion || $('portal-screen').hidden) return;
    const rows = $('delete-attempt-rows');
    rows.replaceChildren();
    for (const item of result.items || []) {
      const row = document.createElement('tr');
      for (const value of [item.person_name || 'Não identificado', item.department_name || 'Sem departamento',
        item.platform === 'claude_web' ? 'Claude' : 'ChatGPT', formatDate(item.occurred_at)]) {
        const cell = document.createElement('td');
        cell.textContent = value;
        row.append(cell);
      }
      const resultCell = document.createElement('td');
      const blocked = document.createElement('span');
      blocked.className = 'status-pill';
      blocked.textContent = 'Bloqueada';
      resultCell.append(blocked);
      row.append(resultCell);
      rows.append(row);
    }
    $('delete-attempts-empty').hidden = (result.items || []).length > 0;
    $('delete-attempts-updated').textContent = `Atualizado às ${new Intl.DateTimeFormat('pt-BR', {
      timeZone: 'America/Sao_Paulo', hour: '2-digit', minute: '2-digit',
    }).format(new Date())}`;
  } catch {
    if (version === deleteAttemptsVersion && !$('portal-screen').hidden)
      $('delete-attempts-updated').textContent = 'Consulta indisponível';
  }
}
async function archiveInstallation(installationId, personName) {
  if (!installationId || !confirm(`Confirme apenas se esta instalação estiver ociosa de propósito. Arquivar a instalação de ${personName || 'colaborador não identificado'} revoga o acesso à captura; os registros históricos serão mantidos.`)) return;
  try {
    await api(`/api/capture/v1/admin/machines/${encodeURIComponent(installationId)}/archive`, {method: 'POST'});
    await machineHealth();
  } catch (error) { errorMessage(error); }
}
async function unarchiveInstallation(installationId, personName) {
  if (!installationId || !confirm(`Desarquivar a instalação de ${personName || 'colaborador não identificado'}? Isso restaura o acesso à captura com a chave original; o histórico será mantido.`)) return;
  try {
    await api(`/api/capture/v1/admin/machines/${encodeURIComponent(installationId)}/unarchive`, {method: 'POST'});
    await machineHealth();
  } catch (error) { errorMessage(error); }
}
async function heartbeatSettings() {
  const version = ++heartbeatSettingsVersion;
  try {
    const result = await api('/api/auth/governance/heartbeat-settings');
    if (version !== heartbeatSettingsVersion || $('portal-screen').hidden) return;
    $('heartbeat-interval-hours').value = result.interval_hours;
    $('heartbeat-stale-hours').value = result.stale_after_hours;
  } catch {
    if (version === heartbeatSettingsVersion && !$('portal-screen').hidden)
      $('heartbeat-settings-status').textContent = 'Não foi possível carregar a configuração.';
  }
}
async function saveHeartbeatSettings(event) {
  event.preventDefault();
  const intervalHours = Number($('heartbeat-interval-hours').value);
  const staleAfterHours = Number($('heartbeat-stale-hours').value);
  if (staleAfterHours < intervalHours * 2) {
    $('heartbeat-settings-status').textContent = 'A tolerância deve ser pelo menos o dobro do intervalo.';
    return;
  }
  try {
    await api('/api/auth/governance/heartbeat-settings', {method: 'PUT', body: JSON.stringify({
      interval_hours: intervalHours, stale_after_hours: staleAfterHours,
    })});
    $('heartbeat-settings-status').textContent = 'Configuração salva. O novo intervalo será aplicado no próximo heartbeat.';
    void machineHealth();
  } catch (error) {
    $('heartbeat-settings-status').textContent = error.message;
  }
}
async function backupStatus(tv = false) {
  const version = ++backupStatusVersion;
  const statusId = tv ? 'tv-backup-status' : 'backup-status';
  try {
    const result = await api('/api/auth/governance/backup-status');
    if (version !== backupStatusVersion || (tv ? $('tv-screen').hidden : $('portal-screen').hidden)) return;
    const label = result.state === 'fresh' ? (tv ? 'Recente' : 'Último sucesso dentro de 97 horas')
      : result.state === 'stale' ? 'Atrasado' : 'Sem dado operacional';
    $(statusId).textContent = label;
    $(statusId).className = `status-pill ${result.state === 'fresh' ? 'status-ok' : 'status-warn'}`;
    const lastSuccess = result.last_success_at ? formatDate(result.last_success_at) : 'Sem registro disponível';
    if (tv) $('tv-backup-status').textContent = `${label} · ${lastSuccess}`;
    else $('backup-last-success').textContent = lastSuccess;
  } catch {
    if (version !== backupStatusVersion) return;
    $(statusId).textContent = 'Consulta indisponível';
    if (!tv) $('backup-last-success').textContent = 'Não foi possível consultar o serviço.';
  }
}
async function policyCatalog(tv = false) {
  const version = ++policyCatalogVersion;
  try {
    const result = await api('/api/auth/governance/policies');
    if (version !== policyCatalogVersion || (tv ? $('tv-screen').hidden : $('portal-screen').hidden)) return;
    if (tv) {
      $('tv-policy-version').textContent = `política v${result.extension.policy_version ?? 0} · servidor ${result.server_inspection.version}`;
      return;
    }
    const extension = result.extension;
    extension.configured_actions ||= {};
    activePolicyVersion = extension.policy_version ?? 0;
    $('extension-policy-version').textContent = `Política v${activePolicyVersion} · motor ${extension.version}`;
    $('policy-scope').textContent = `Regras R01–R09 e limite de análise. O motor registra decisões somente nesta instalação da extensão; o backend não recebe contagens.`;
    const actionDescription = {ALLOW: 'permite o envio', WARN: 'avisa e permite continuar',
      REVIEW: 'interrompe o envio para revisão local', BLOCK: 'impede o envio'};
    $('policy-action-summary').textContent = extension.actions.map(action => actionDescription[action] || action).join(' · ');
    $('policy-warning-scope').textContent = `Destino atual: ${extension.destination}. Os avisos de ${extension.warning_rules.join(' e ')} só se aplicam a destinos aprovados e não estão ativos neste fluxo.`;
    const rules = $('policy-rules');
    rules.replaceChildren();
    for (const item of extension.rules) {
      const row = document.createElement('li');
      const configured = extension.configured_actions[item.id];
      row.textContent = `${item.id} · ${item.label}: ${configured || item.effect}`;
      rules.append(row);
    }
    const controls = $('policy-controls');
    controls.replaceChildren();
    for (const item of extension.rules.filter(rule => rule.id !== 'LIMIT')) {
      const row = document.createElement('li');
      const label = document.createElement('label');
      label.textContent = `${item.id} · ${item.label}`;
      const select = document.createElement('select');
      select.dataset.rule = item.id;
      for (const [value, text] of [['', 'Padrão do motor'], ...extension.actions.map(action => [action, actionDescription[action] || action])]) {
        const option = document.createElement('option');
        option.value = value;
        option.textContent = text;
        option.selected = (extension.configured_actions[item.id] || '') === value;
        select.append(option);
      }
      label.append(select);
      row.append(label);
      controls.append(row);
    }
    const remote = result.server_inspection;
    $('server-policy-version').textContent = `Inspeção DLP · política v${remote.policy_version} · motor ${remote.version}`;
    const categories = $('server-policy-controls');
    categories.replaceChildren();
    for (const item of remote.categories) {
      const row = document.createElement('li');
      const label = document.createElement('label');
      label.textContent = item.name;
      const select = document.createElement('select');
      select.dataset.category = item.name;
      for (const [value, text] of [['allow', 'Permitir sem mascarar'], ['mask', 'Mascarar'], ['block', 'Bloquear']]) {
        const option = document.createElement('option');
        option.value = value;
        option.textContent = text;
        option.selected = item.action === value;
        select.append(option);
      }
      select.value = item.action;
      label.append(select);
      row.append(label);
      categories.append(row);
    }
  } catch {
    if (version !== policyCatalogVersion) return;
    if (tv) $('tv-policy-version').textContent = 'Indisponível';
    else $('extension-policy-version').textContent = 'Consulta indisponível';
  }
}
async function savePolicy(event) {
  event.preventDefault();
  const actions = Object.fromEntries([...$('policy-controls').querySelectorAll('select')]
    .map(select => [select.dataset.rule, select.value || null]));
  const serverActions = Object.fromEntries([...$('server-policy-controls').querySelectorAll('select')]
    .map(select => [select.dataset.category, select.value]));
  try {
    const saved = await api('/api/auth/governance/policies', {method: 'PUT', body: JSON.stringify({
      expected_version: activePolicyVersion, actions, server_actions: serverActions,
    })});
    activePolicyVersion = saved.version;
    $('policy-save-status').textContent = `Política v${saved.version} salva e auditada.`;
    await policyCatalog();
  } catch (error) {
    $('policy-save-status').textContent = error.message;
  }
}
function todayParams() {
  const timeZone = 'America/Sao_Paulo';
  const formatter = new Intl.DateTimeFormat('en-CA', {
    timeZone, year: 'numeric', month: '2-digit', day: '2-digit',
    hour: '2-digit', minute: '2-digit', second: '2-digit', hourCycle: 'h23',
  });
  const parts = date => Object.fromEntries(formatter.formatToParts(date).map(part => [part.type, part.value]));
  const current = parts(new Date());
  const today = Date.UTC(Number(current.year), Number(current.month) - 1, Number(current.day));
  const startOfSaoPauloDay = target => {
    let timestamp = target;
    for (let attempt = 0; attempt < 3; attempt++) {
      const local = parts(new Date(timestamp));
      const representedAsUtc = Date.UTC(Number(local.year), Number(local.month) - 1, Number(local.day),
        Number(local.hour), Number(local.minute), Number(local.second));
      timestamp += target - representedAsUtc;
    }
    return new Date(timestamp).toISOString();
  };
  const tomorrow = new Date(today);
  tomorrow.setUTCDate(tomorrow.getUTCDate() + 1);
  return new URLSearchParams({ from: startOfSaoPauloDay(today), to: startOfSaoPauloDay(tomorrow.getTime()) });
}
function appendTvBars(target, items, labelKey, valueKey) {
  target.replaceChildren();
  const max = Math.max(1, ...items.map(item => Number(item[valueKey]) || 0));
  for (const item of items) {
    const row = document.createElement('div');
    row.className = 'tv-bar-row';
    const label = document.createElement('span');
    label.className = 'tv-bar-label';
    label.textContent = String(item[labelKey] || 'Não identificado');
    const track = document.createElement('div');
    track.className = 'tv-bar-track';
    const fill = document.createElement('div');
    fill.className = 'tv-bar-fill';
    fill.style.width = `${Math.max(0, (Number(item[valueKey]) || 0) / max * 100)}%`;
    track.append(fill);
    const value = document.createElement('strong');
    value.textContent = new Intl.NumberFormat('pt-BR').format(Number(item[valueKey]) || 0);
    row.append(label, track, value);
    target.append(row);
  }
}
async function tvDashboard() {
  const departmentFilter = $('tv-department');
  const params = todayParams();
  const departmentCode = departmentFilter.value;
  if (departmentCode) params.set('department_code', departmentCode);
  const query = `?${params}`;
  try {
    const summary = await api(`/api/capture/v1/admin/analytics/tv${query}`);
    if (!departmentFilter.dataset.loaded) {
      for (const item of summary.by_department || []) {
        const option = document.createElement('option');
        option.value = item.department_code;
        option.textContent = item.department_name;
        departmentFilter.append(option);
      }
      departmentFilter.dataset.loaded = 'true';
    }
    await tvInteractions(departmentCode);
    const totals = summary.totals;
    const departments = (summary.by_department || []).filter(item => item.interactions > 0);
    const platformRows = (summary.by_platform || []).map(item => ({
      label: item.platform === 'chatgpt_web' ? 'ChatGPT Web' : item.platform === 'claude_web' ? 'Claude Web' : 'Outra plataforma',
      interactions: item.interactions,
    }));

    $('tv-interactions').textContent = new Intl.NumberFormat('pt-BR').format(totals.interactions);
    $('tv-complete').textContent = new Intl.NumberFormat('pt-BR').format(totals.complete_responses);
    $('tv-employees').textContent = new Intl.NumberFormat('pt-BR').format(totals.employees);
    $('tv-departments-count').textContent = new Intl.NumberFormat('pt-BR').format(totals.departments);
    $('tv-incomplete').textContent = new Intl.NumberFormat('pt-BR').format(totals.incomplete_responses);
    appendTvBars($('tv-departments'), departments.slice(0, 8), 'department_name', 'interactions');
    appendTvBars($('tv-platforms'), platformRows, 'label', 'interactions');
    $('tv-empty').hidden = totals.interactions > 0;
    $('tv-last-event').textContent = totals.last_activity_at
      ? `Último evento: ${new Intl.DateTimeFormat('pt-BR', {
        timeZone: 'America/Sao_Paulo', hour: '2-digit', minute: '2-digit',
      }).format(new Date(totals.last_activity_at))}`
      : 'Nenhum evento recebido hoje';
    $('tv-last-updated').textContent = `Consulta às ${new Intl.DateTimeFormat('pt-BR', {
      timeZone: 'America/Sao_Paulo', hour: '2-digit', minute: '2-digit', second: '2-digit',
    }).format(new Date())} · horário de Brasília`;
    $('tv-error').textContent = '';
    tvHasData = true;
  } catch (error) {
    $('tv-interactions-list').replaceChildren();
    $('tv-content-status').textContent = 'Não foi possível carregar o conteúdo das interações.';
    $('tv-error').textContent = tvHasData
      ? 'Não foi possível atualizar. Os indicadores exibidos são da última consulta.'
      : 'Não foi possível carregar os dados da extensão. Confira a conexão e tente novamente.';
  }
}
async function tvInteractions(departmentCode = '') {
  const query = departmentCode ? `?department_code=${encodeURIComponent(departmentCode)}` : '';
  const version = ++tvInteractionVersion;
  const result = await api(`/api/capture/v1/admin/analytics/tv-interactions${query}`);
  if (version !== tvInteractionVersion) return;
  const target = $('tv-interactions-list');
  target.replaceChildren();
  for (const item of result.items) {
    const card = document.createElement('article');
    card.className = 'tv-interaction';
    const heading = document.createElement('h4');
    heading.textContent = `${item.person_name} · ${item.department_name} · ${item.platform}`;
    card.append(heading, contentBlock('Prompt', item.prompt?.text));
    for (const [index, answer] of (item.responses || []).entries())
      card.append(contentBlock(`Resposta ${index + 1}`, answer.text));
    target.append(card);
  }
  $('tv-content-status').textContent = `${result.items.length} interações recebidas nos últimos 2 dias.`;
}
async function session() {
  try {
    const me = await api('/api/auth/me');
    if (me.must_change_password) location.replace('https://primeiro-login.castelotecnologia.com.br/');
    else if (me.role === 'governance') {
      if (requestedTv || location.pathname === '/tv') {
        show('tv');
        await Promise.all([tvDashboard(), backupStatus(true), policyCatalog(true)]);
        clearInterval(tvRefreshTimer);
        clearInterval(tvStatusRefreshTimer);
        tvRefreshTimer = setInterval(() => {
          if (!document.hidden && location.pathname === '/tv') {
            void tvDashboard();
          }
        }, 60_000);
        tvStatusRefreshTimer = setInterval(() => {
          if (!document.hidden && location.pathname === '/tv') {
            void backupStatus(true); void policyCatalog(true);
          }
        }, 30 * 60_000);
      } else {
        show('portal');
        await analytics();
        await activityAnalytics();
        await accountDepartments();
      }
    }
    else { show('login'); $('message').textContent = 'Acesso reservado à governança.'; }
  } catch (error) {
    show('login');
  }
}
$('login-form').addEventListener('submit', async event => {
  event.preventDefault();
  try {
    const result = await api('/api/auth/login', { method: 'POST', body: JSON.stringify({
      employee_code: $('employee-code').value.trim(), password: $('password').value,
    }) });
    $('password').value = '';
    if (result.must_change_password) location.replace('https://primeiro-login.castelotecnologia.com.br/');
    else await session();
  } catch (error) { errorMessage(error); }
});
$('policy-form').addEventListener('submit', savePolicy);
$('heartbeat-settings-form').addEventListener('submit', saveHeartbeatSettings);
$('show-archived-installations').addEventListener('change', () => { void machineHealth(); });
$('collaborator-search-form').addEventListener('submit', event => {
  event.preventDefault();
  selectedCollaborator = null;
  $('selected-collaborator').hidden = true;
  $('collaborator-load-more').hidden = true;
  $('collaborator-count').textContent = '';
  $('collaborators').replaceChildren();
  collaboratorCursor = null;
  collaboratorSearchText = '';
  void searchCollaborators();
});
$('collaborator-load-more').addEventListener('click', () => { void searchCollaborators(true); });
$('interaction-search-form').addEventListener('submit', event => {
  event.preventDefault();
  interactionCursor = null;
  void searchCollaboratorInteractions();
});
$('interaction-query').addEventListener('input', () => { $('interaction-load-more').hidden = true; });
$('interaction-platform').addEventListener('change', () => { $('interaction-load-more').hidden = true; });
$('interaction-from').addEventListener('change', () => { $('interaction-load-more').hidden = true; });
$('interaction-to').addEventListener('change', () => { $('interaction-load-more').hidden = true; });
$('interaction-load-more').addEventListener('click', () => { void searchCollaboratorInteractions(true); });
$('account-form').addEventListener('submit', async event => {
  event.preventDefault();
  const version = ++accountOperationVersion;
  temporaryPassword = '';
  $('copy-temporary-password').hidden = true;
  $('account-result').textContent = '';
  try {
    const result = await api('/api/auth/governance/accounts', { method: 'POST', body: JSON.stringify({
      employee_code: $('account-code').value.trim(),
      display_name: $('account-name').value.trim(),
      department_code: $('account-department').value,
    }) });
    if (version !== accountOperationVersion || $('portal-screen').hidden) return;
    temporaryPassword = result.temporary_password;
    $('account-result').textContent = `Conta ${result.employee_code} criada. Senha temporária: ${temporaryPassword}. Ela será exibida apenas nesta sessão e deverá ser trocada no primeiro acesso.`;
    $('copy-temporary-password').hidden = false;
    $('account-form').reset();
  } catch (error) {
    if (version === accountOperationVersion) errorMessage(error);
  }
});
$('reset-account-form').addEventListener('submit', async event => {
  event.preventDefault();
  const version = ++accountOperationVersion;
  temporaryPassword = '';
  $('copy-temporary-password').hidden = true;
  $('account-result').textContent = '';
  const employeeCode = $('reset-account-code').value.trim();
  if (!employeeCode || !confirm(`Redefinir a senha de ${employeeCode}? As sessões existentes serão encerradas.`)) return;
  try {
    const result = await api('/api/auth/governance/accounts/reset-password', {
      method: 'POST', body: JSON.stringify({ employee_code: employeeCode }),
    });
    if (version !== accountOperationVersion || $('portal-screen').hidden) return;
    temporaryPassword = result.temporary_password;
    $('account-result').textContent = `Senha temporária de ${result.employee_code}: ${temporaryPassword}. A colaboradora deverá trocá-la no próximo acesso.`;
    $('copy-temporary-password').hidden = false;
    $('reset-account-form').reset();
  } catch (error) {
    if (version === accountOperationVersion) errorMessage(error);
  }
});
$('copy-temporary-password').addEventListener('click', async () => {
  if (!temporaryPassword) return;
  try {
    await navigator.clipboard.writeText(temporaryPassword);
    $('account-result').textContent = 'Senha temporária copiada. Ela será exigida no primeiro acesso.';
  } catch (error) { errorMessage(error); }
});

$('logout').addEventListener('click', async () => {
  try {
    await api('/api/auth/logout', { method: 'POST' });
    accountOperationVersion++;
    resetInteractionPage();
    analyticsVersion++;
    activityVersion++;
    backupStatusVersion++;
    policyCatalogVersion++;
    for (const id of ['summary', 'summary-interactions', 'summary-responses', 'message', 'activity-interactions',
      'activity-complete', 'activity-incomplete', 'activity-last-event', 'activity-updated']) $(id).textContent = '';
    machineHealthVersion++;
    deleteAttemptsVersion++;
    heartbeatSettingsVersion++;
    $('installation-health-rows').replaceChildren();
    $('delete-attempt-rows').replaceChildren();
    $('delete-attempts-empty').hidden = true;
    $('delete-attempts-updated').textContent = '';
    $('show-archived-installations').checked = false;
    for (const id of ['installation-health-updated', 'installation-count', 'installation-healthy',
      'installation-stale', 'installation-paused', 'installation-revoked', 'installation-unknown']) $(id).textContent = '';
    $('heartbeat-interval-hours').value = '';
    $('heartbeat-stale-hours').value = '';
    $('heartbeat-settings-status').textContent = '';
    for (const id of ['departments']) $(id).replaceChildren();
    temporaryPassword = '';
    $('account-result').textContent = '';
    $('copy-temporary-password').hidden = true;
    for (const id of ['backup-status', 'backup-last-success', 'extension-policy-version', 'policy-scope',
      'policy-warning-scope', 'server-policy-version', 'tv-backup-status', 'tv-policy-version']) $(id).textContent = '';
    $('policy-rules').replaceChildren();
    $('server-policy-controls').replaceChildren();
    show('login');
  } catch (error) { errorMessage(error); }
});
$('tv-department').addEventListener('change', () => { void tvDashboard(); });
$('tv-fullscreen').addEventListener('click', async () => {
  try {
    if (document.fullscreenElement) await document.exitFullscreen();
    else await document.documentElement.requestFullscreen();
  } catch { $('tv-error').textContent = 'O navegador não permitiu ativar a tela cheia.'; }
});
$('tv-logout').addEventListener('click', async () => {
  try {
    await api('/api/auth/logout', {method: 'POST'});
    clearInterval(tvRefreshTimer);
    clearInterval(tvStatusRefreshTimer);
    backupStatusVersion++;
    policyCatalogVersion++;
    $('tv-interactions-list').replaceChildren();
    $('tv-content-status').textContent = '';
    $('tv-backup-status').textContent = '';
    $('tv-policy-version').textContent = '';
    show('login');
  } catch (error) { errorMessage(error); }
});
void session();
