const S = {
  file: null, jobId: null, targetId: null, templateId: null,
  job: null, rows: [], filter: 'all', pollTimer: null,
  visibleRows: [], shown: 200, pageSize: 200, selectAllFiltered: false,
  rowSearch: '', mapping: [], sourceColumns: [], targetFields: [], mappingDirty: false,
  serverPaging: false, rowCount: 0, rowCounts: {},
};

const $ = (id) => document.getElementById(id);
const esc = (v) => String(v ?? '').replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));

function toast(msg, ms = 3600) {
  const el = $('toast'); el.textContent = msg; el.hidden = false;
  clearTimeout(toast._t); toast._t = setTimeout(() => { el.hidden = true; }, ms);
}
function cookie(name) {
  const hit = document.cookie.split('; ').find(c => c.startsWith(name + '='));
  return hit ? decodeURIComponent(hit.slice(name.length + 1)) : '';
}
async function api(url, opts = {}) {
  const method = (opts.method || 'GET').toUpperCase();
  if (['POST','PUT','PATCH','DELETE'].includes(method)) {
    const token = cookie('ui_csrf');
    if (token) {
      opts.headers = { ...(opts.headers || {}), 'X-CSRF-Token': token };
    }
  }
  const r = await fetch(url, opts);
  let data; try { data = await r.json(); } catch { data = {}; }
  if (!r.ok) throw new Error(data.error || `Greška ${r.status}`);
  return data;
}

/* Preuzimanje datoteke uz CSRF token i lokalni blob URL (bez vanjskih CDN-ova). */
async function downloadFile(url, opts = {}) {
  const method = (opts.method || 'GET').toUpperCase();
  if (['POST','PUT','PATCH','DELETE'].includes(method)) {
    const token = cookie('ui_csrf');
    if (token) opts.headers = { ...(opts.headers || {}), 'X-CSRF-Token': token };
  }
  const r = await fetch(url, opts);
  if (!r.ok) {
    let data = {}; try { data = await r.json(); } catch (e) {}
    throw new Error(data.error || `Greška ${r.status}`);
  }
  const blob = await r.blob();
  const match = /filename="?([^";]+)"?/i.exec(r.headers.get('content-disposition') || '');
  const objectUrl = URL.createObjectURL(blob);
  const a = document.createElement('a');
  a.href = objectUrl;
  a.download = match ? match[1] : 'download';
  document.body.appendChild(a);
  a.click();
  a.remove();
  setTimeout(() => URL.revokeObjectURL(objectUrl), 1000);
}
function goStep(n) {
  [1,2,3].forEach(i => { $('view' + i).hidden = (i !== n); });
  document.querySelectorAll('.step').forEach(b => b.classList.toggle('active', Number(b.dataset.step) === n));
  window.scrollTo({ top: 0, behavior: 'smooth' });
}

/* Stranični dohvat redaka: veliki uvozi ne prelaze cijelom mrežom. */
async function fetchRowsPage(offset, limit, replace = true) {
  const q = new URLSearchParams({ offset: String(offset), limit: String(limit),
    filter: S.filter || 'all', search: S.rowSearch || '' });
  const r = await api(`/api/jobs/${S.jobId}/rows?${q}`);
  S.rowCount = Number(r.total ?? r.items.length);
  S.rowCounts = r.counts || {};
  S.rows = replace ? (r.items || []) : S.rows.concat(r.items || []);
  return r;
}
async function fetchJobView(jobId) {
  S.jobId = Number(jobId);
  if (S.serverPaging) {
    S.job = await api(`/api/jobs/${S.jobId}?rows=0`);
    await fetchRowsPage(0, S.pageSize);
  } else {
    S.job = await api(`/api/jobs/${S.jobId}`);
    S.rows = S.job.rows || [];
    S.rowCount = S.rows.length;
    S.rowCounts = {};
  }
  return S.job;
}

/* ----------------------------- KORAK 1 ----------------------------- */
async function loadConfig() {
  const cfg = await api('/api/config');
  const ts = $('targetSelect'), tpl = $('templateSelect');
  ts.innerHTML = cfg.targets.map(t => `<option value="${t.id}" data-driver="${esc(t.driver)}" data-url="${esc(t.target_url||'')}" data-config="${esc(JSON.stringify(t.target_config||{}))}">${esc(t.name)}</option>`).join('');
  tpl.innerHTML = cfg.templates.map(t => `<option value="${t.id}" data-rules="${esc(t.rules_text||'')}" data-extra="${esc(t.extra_instructions||'')}" data-schema='${esc(JSON.stringify(t.target_schema||[]))}' data-aliases='${esc(JSON.stringify(t.column_aliases||{}))}'>${esc(t.name)}</option>`).join('');
  if (cfg.targets[0]) { S.targetId = cfg.targets[0].id; syncTarget(); }
  if (cfg.templates[0]) syncTemplate();
  const h = await api('/api/health');
  $('aiMode').textContent = h.checks.find(c => c.name === 'AI model')?.detail?.split(' — ')[0] || 'AI: DocumentAI';
  await loadAiModels();
  await loadAdapters();
  await loadFormats();
}

async function loadFormats() {
  try {
    const r = await api('/api/convert/formats');
    const opts = (r.items || []).map(x => `<option value="${esc(x.key)}">${esc(x.label)}</option>`).join('');
    $('convertFormat').innerHTML = opts;
    $('downloadFormat').innerHTML = opts;
    $('convertFormat').value = 'pdf';
    $('downloadFormat').value = 'pdf';
  } catch (e) { /* formati su opcionalni */ }
}

$('btnConvert').addEventListener('click', async () => {
  if (!S.file) { toast('Prvo odaberi datoteku za pretvorbu.'); return; }
  const fd = new FormData();
  fd.append('file', S.file);
  fd.append('format', $('convertFormat').value);
  try {
    await downloadFile('/api/convert', { method: 'POST', body: fd });
    toast('Datoteka je pretvorena i preuzeta.');
  } catch (e) { toast(e.message); }
});

$('btnDownloadJob').addEventListener('click', async () => {
  if (!S.jobId) { toast('Prvo pokreni uvoz.'); return; }
  try {
    await downloadFile(`/api/jobs/${S.jobId}/download?format=${encodeURIComponent($('downloadFormat').value)}`);
    toast('Izvještaj je preuzet.');
  } catch (e) { toast(e.message); }
});

async function loadAdapters() {
  try {
    const r = await api('/api/adapters');
    $('adapterSelect').innerHTML = '<option value="">— odaberi izvor —</option>' +
      (r.items || []).map(x => `<option value="${esc(x.source)}">${esc(x.source)} — ${esc(x.mode)}</option>`).join('');
  } catch (e) { /* adapteri su opcionalni */ }
}

$('btnImportAdapter').addEventListener('click', async () => {
  const source = $('adapterSelect').value;
  const payload = $('adapterPayload').value.trim();
  if (!source || !payload) { toast('Odaberi izvor i zalijepi sadržaj.'); return; }
  let parsed = payload;
  if (source !== 'tagui' && source !== 'robotframework') {
    try { parsed = JSON.parse(payload); } catch (e) { toast('Neispravan JSON.'); return; }
  }
  try {
    const r = await api('/api/adapters/import', {
      method: 'POST', headers: {'Content-Type':'application/json'},
      body: JSON.stringify({ source, payload: parsed }),
    });
    if (r.rules_text) $('rulesText').value = r.rules_text;
    const url = r.target_config?.imported_target_url;
    if (url) { $('targetUrl').value = url; $('sheetUrlMirror').value = url; }
    if (r.target_config?.headers) {
      $('apiKey').value = '';
      $('dupStrategy').value = 'create';
    }
    toast(`Uvezeno iz ${r.source}; upozorenja: ${(r.warnings || []).length}.`);
  } catch (e) { toast(e.message); }
});

/* ------------------------- Besplatni AI model ------------------------- */
let AI_MODELS = [];

async function loadAiModels() {
  const r = await api('/api/ai/models');
  AI_MODELS = r.models || [];
  $('aiProvider').innerHTML =
    '<option value="">DocumentAI 1.0 — ugrađeni, bez ključa (preporučeno)</option>' +
    AI_MODELS.map(m => `<option value="${m.id}">${esc(m.label)}</option>`).join('');
  const st = r.settings || {};
  $('aiProvider').value = st.provider || '';
  $('aiModelName').value = st.model || '';
  $('aiEndpoint').value = st.endpoint || '';
  $('aiKey').value = '';
  $('aiKey').placeholder = st.has_key
    ? `Spremljen ključ: ${st.key_masked} — ostavi prazno za zadržavanje`
    : 'Ključ se sprema samo na tvom serveru';
  $('aiModalStatus').textContent = r.active?.detail || '';
  syncAiProvider();
}

function syncAiProvider() {
  const selected = AI_MODELS.find(m => m.id === $('aiProvider').value);
  $('aiKeyRow').hidden = !selected;
  if (selected) {
    $('aiModelName').value = selected.model;
    $('aiEndpoint').value = selected.endpoint;
    $('aiKeyHint').textContent = selected.docs
      ? `Besplatni ključ: ${selected.docs}` : 'Unesi endpoint i model svog providera.';
    $('aiInfo').textContent = `${selected.label} — pravi neuralni model. Ako ključ ne radi, DocumentAI automatski preuzima uvoz.`;
  } else {
    $('aiInfo').textContent = 'Ugrađeni DocumentAI radi odmah — bez ključa i bez interneta. Sam prepoznaje dokument, odnose među stupcima i formatira podatke.';
  }
}

function closeAiModal() { $('aiModal').hidden = true; }
$('btnAiSettings').addEventListener('click', () => { $('aiModal').hidden = false; });
$('btnCloseAi').addEventListener('click', closeAiModal);
$('aiModal').querySelector('[data-close]').addEventListener('click', closeAiModal);
$('aiProvider').addEventListener('change', syncAiProvider);
$('btnSaveAi').addEventListener('click', async () => {
  const body = {
    provider: $('aiProvider').value,
    model: $('aiModelName').value.trim(),
    endpoint: $('aiEndpoint').value.trim(),
  };
  if ($('aiKey').value.trim()) body.api_key = $('aiKey').value.trim();
  try {
    const r = await api('/api/ai/settings', { method: 'POST', headers: {'Content-Type':'application/json'},
      body: JSON.stringify(body) });
    $('aiMode').textContent = r.active?.label || 'DocumentAI';
    closeAiModal();
    toast(`AI model spremljen: ${r.active?.label || 'DocumentAI'}`, 5000);
  } catch (e) { toast(e.message); }
});
$('btnClearAiKey').addEventListener('click', async () => {
  try {
    const r = await api('/api/ai/settings', { method: 'POST', headers: {'Content-Type':'application/json'},
      body: JSON.stringify({ provider: '', clear_key: true }) });
    $('aiMode').textContent = r.active?.label || 'DocumentAI 1.0';
    await loadAiModels();
    toast('Korišti se ugrađeni DocumentAI.');
  } catch (e) { toast(e.message); }
});

function syncTarget() {
  const opt = $('targetSelect').selectedOptions[0];
  if (!opt) return;
  S.targetId = Number(opt.value);
  const cfg = JSON.parse(opt.dataset.config || '{}');
  $('sheetsKeyField').value = cfg.key_field || '';
  $('autoApprove').value = cfg.auto_approve_threshold || 'off';
  $('validationText').value = JSON.stringify(cfg.validation || { fields: {}, cross_rules: [] }, null, 2);
  $('driverSelect').value = opt.dataset.driver || 'demo_form';
  $('targetUrl').value = opt.dataset.url || '';
  $('sheetUrlMirror').value = opt.dataset.url || cfg.spreadsheet_id || '';
  $('sheetNameInput').value = cfg.sheet || 'Sheet1';
  $('modeSelect').value = cfg.mode || 'append';
  $('dupStrategy').value = cfg.duplicate_strategy || 'create';
  $('lookupUrl').value = cfg.lookup_url || '';
  $('lookupField').value = cfg.lookup_field || cfg.match_field || '';
  $('lookupSourceField').value = cfg.lookup_source_field || '';
  $('lookupMethod').value = cfg.lookup_method || 'GET';
  $('updateUrlTemplate').value = cfg.update_url_template || '';
  $('updateMethod').value = cfg.update_method || 'PUT';
  $('responseIdPath').value = cfg.response_id_path || 'id';
  $('agentUrl').value = cfg.agent_url || opt.dataset.url || 'http://127.0.0.1:8765';
  $('agentWindow').value = cfg.window_title || cfg.hwnd || '';
  $('agentSubmitLabel').value = cfg.submit_label || '';
  $('agentSubmit').checked = !!cfg.submit_on_finish;
  $('writeMode').value = cfg.write_mode || cfg.mode || 'append';
  $('conflictText').value = JSON.stringify(cfg.conflict_rules || { __default__: 'overwrite' }, null, 2);
  syncDriver($('driverSelect').value);
}

function syncDriver(d) {
  const sheets = d === 'google_sheets';
  const desktop = d === 'desktop_agent';
  $('urlRow').hidden = d !== 'api';
  $('apiDupBox').hidden = d !== 'api';
  $('sheetsRow').hidden = !sheets;
  $('sheetsTabRow').hidden = !sheets;
  $('sheetsModeRow').hidden = !sheets;
  $('sheetsKeyRow').hidden = !(sheets && ['update','upsert'].includes($('modeSelect').value));
  $('btnGoogleHeader').hidden = !sheets;
  $('agentRow').hidden = !desktop;
  $('agentWindowRow').hidden = !desktop;
  $('agentSubmitRow').hidden = !desktop;
  $('btnAgentWindows').hidden = !desktop;
  $('btnAgentScan').hidden = !desktop;
  $('keyRow').hidden = !(d === 'api' || sheets || desktop);
  $('extensionHint').hidden = d !== 'browser_extension';
  $('desktopHint').hidden = !desktop;
  $('keyLabel').innerHTML = sheets
    ? 'Google credentials <span class="muted">(ostaju na serveru)</span>'
    : desktop
      ? 'Token agenta <span class="muted">(opcionalno, ostaje na serveru)</span>'
      : 'API ključ <span class="muted">(ostaje na serveru)</span>';
  $('keyHelp').textContent = sheets
    ? 'Zalijepi OAuth pristupni token (ya29...) ili JSON servisnog računa. Ostavi prazno za spremljeni ključ.'
    : desktop
      ? 'Ako si pokrenuo agent s UI_DESKTOP_AGENT_TOKEN, upiši ga ovdje.'
      : '';
}

function parsedJsonInput(id, fallback) {
  try { const v = JSON.parse($(id).value); return v ?? fallback; } catch { return fallback; }
}

function targetConfigForm() {
  const d = $('driverSelect').value;
  return {
    spreadsheet_id: $('sheetUrlMirror').value.trim(),
    sheet: $('sheetNameInput').value.trim() || 'Sheet1',
    mode: $('modeSelect').value,
    key_field: $('sheetsKeyField').value.trim(),
    auto_approve_threshold: $('autoApprove').value,
    validation: parsedJsonInput('validationText', { fields: {}, cross_rules: [] }),
    agent_url: $('agentUrl').value.trim() || 'http://127.0.0.1:8765',
    window_title: $('agentWindow').value.trim(),
    hwnd: /^\d+$/.test($('agentWindow').value.trim()) ? $('agentWindow').value.trim() : '',
    submit_label: $('agentSubmitLabel').value.trim(),
    submit_on_finish: $('agentSubmit').checked,
    driver: d,
    write_mode: $('writeMode').value,
    conflict_rules: parsedJsonInput('conflictText', { __default__: 'overwrite' }),
    duplicate_strategy: $('dupStrategy').value,
    lookup_url: $('lookupUrl').value.trim(),
    lookup_field: $('lookupField').value.trim(),
    lookup_source_field: $('lookupSourceField').value.trim(),
    lookup_method: $('lookupMethod').value,
    update_url_template: $('updateUrlTemplate').value.trim(),
    update_method: $('updateMethod').value,
    response_id_path: $('responseIdPath').value.trim() || 'id',
  };
}
function syncTemplate() {
  const opt = $('templateSelect').selectedOptions[0];
  if (!opt) return;
  S.templateId = Number(opt.value);
  $('rulesText').value = opt.dataset.rules || '';
  $('extraText').value = opt.dataset.extra || '';
  $('schemaText').value = opt.dataset.schema || '[]';
  $('aliasesText').value = opt.dataset.aliases || '{}';
}

$('dropzone').addEventListener('click', () => $('fileInput').click());
$('dropzone').addEventListener('keydown', e => {
  if (e.key === 'Enter' || e.key === ' ') { e.preventDefault(); $('fileInput').click(); }
});
$('dropzone').addEventListener('dragover', e => { e.preventDefault(); $('dropzone').classList.add('drag'); });
$('dropzone').addEventListener('dragleave', () => $('dropzone').classList.remove('drag'));
$('dropzone').addEventListener('drop', e => {
  e.preventDefault(); $('dropzone').classList.remove('drag');
  if (e.dataTransfer.files[0]) setFile(e.dataTransfer.files[0]);
});
$('fileInput').addEventListener('change', e => { if (e.target.files[0]) setFile(e.target.files[0]); });

function setFile(f) {
  S.file = f;
  $('fileRow').hidden = false;
  $('fileName').textContent = `${f.name} (${(f.size/1024).toFixed(1)} KB)`;
}
$('clearFile').addEventListener('click', () => {
  S.file = null; $('fileRow').hidden = true; $('fileInput').value = ''; $('sheetSelect').innerHTML = '<option value="">Prvi list / auto-detekcija</option>';
});
$('btnSample').addEventListener('click', () => {
  S.file = null; $('fileRow').hidden = false; $('fileName').textContent = 'primjer (ugrađeni demo podaci)';
  toast('Ugrađeni primjer spreman. Pokreni AI mapiranje.');
});
$('targetSelect').addEventListener('change', syncTarget);
$('driverSelect').addEventListener('change', () => syncDriver($('driverSelect').value));
$('sheetUrlMirror').addEventListener('input', () => { $('targetUrl').value = $('sheetUrlMirror').value; });
$('targetUrl').addEventListener('input', () => { $('sheetUrlMirror').value = $('targetUrl').value; });
$('agentUrl').addEventListener('input', () => { $('targetUrl').value = $('agentUrl').value; });
$('btnNewTarget').addEventListener('click', () => {
  $('newTargetRow').hidden = false;
  $('newTargetName').value = $('newTargetName').value || 'Novi cilj';
  $('newTargetName').focus(); $('newTargetName').select();
  toast('Upesi naziv novog cilja — spremit će se pri AI mapiranju.');
});
$('templateSelect').addEventListener('change', syncTemplate);
$('modeSelect').addEventListener('change', () => {
  $('sheetsKeyRow').hidden = !['update','upsert'].includes($('modeSelect').value);
});
$('dupStrategy').addEventListener('change', () => {
  const s = $('dupStrategy').value;
  $('apiLookupRow').hidden = !['update','skip'].includes(s);
  $('apiUpdateRow').hidden = s !== 'update';
});
$('btnToggleAdvanced').addEventListener('click', () => { $('advancedBox').hidden = !$('advancedBox').hidden; });

function targetFormPayload() {
  const d = $('driverSelect').value;
  const sheets = d === 'google_sheets';
  return {
    driver: d,
    target_url: sheets ? $('sheetUrlMirror').value.trim()
      : d === 'desktop_agent' ? $('agentUrl').value.trim()
      : $('targetUrl').value.trim(),
    api_key: $('apiKey').value.trim(),
    target_config: targetConfigForm(),
  };
}

$('btnTestTarget').addEventListener('click', async () => {
  try {
    const r = await api(`/api/targets/${S.targetId}/test`, {
      method: 'POST', headers: {'Content-Type':'application/json'},
      body: JSON.stringify(targetFormPayload()),
    });
    showChecks(r.checks);
  } catch (e) { toast(e.message); }
});

$('btnGoogleHeader').addEventListener('click', async () => {
  try {
    const r = await api(`/api/targets/${S.targetId}/google-header`, {
      method: 'POST', headers: {'Content-Type':'application/json'},
      body: JSON.stringify(targetFormPayload()),
    });
    $('testResult').hidden = false;
    $('testResult').innerHTML = `<div class="test-row"><span>Zaglavlje</span><span class="ok">${esc((r.header||[]).join(' · ') || 'prazno')}</span></div>`;
    if ((r.header || []).length && $('schemaText').value.trim() === '[]') {
      $('schemaText').value = JSON.stringify(r.header.map(name => ({ name, label: name, type: 'text' })), null, 2);
      toast('Zaglavlje učitano u ciljnu shemu.');
    }
  } catch (e) { toast(e.message, 6000); }
});

function showChecks(checks) {
  $('testResult').hidden = false;
  $('testResult').innerHTML = checks.map(c =>
    `<div class="test-row"><span>${esc(c.name)}</span><span class="${c.ok?'ok':'err'}">${c.ok?'✓':'✗'} ${esc(c.detail)}</span></div>`
  ).join('');
}

$('btnAgentWindows').addEventListener('click', async () => {
  await saveTargetDraft();
  try {
    const r = await api(`/api/targets/${S.targetId}/desktop/windows`, {
      method: 'POST', headers: {'Content-Type':'application/json'},
      body: JSON.stringify(targetFormPayload()),
    });
    const wins = r.windows || [];
    showChecks(wins.slice(0, 25).map(w => ({
      name: `${w.process || 'proces'} · ${w.hwnd}`, ok: true, detail: w.title,
    })));
    if (!wins.length) toast('Nema vidljivih prozora.');
  } catch (e) { toast(e.message, 6000); }
});

$('btnAgentScan').addEventListener('click', async () => {
  await saveTargetDraft();
  try {
    const r = await api(`/api/targets/${S.targetId}/desktop/scan`, {
      method: 'POST', headers: {'Content-Type':'application/json'},
      body: JSON.stringify({ ...targetFormPayload(), save_schema: true }),
    });
    showChecks([{ name: 'UI kontrole', ok: true, detail: `${r.count || 0} kontrola skenirano` }]);
    const fields = (r.fields || []).filter(f => f.name || f.automation_id).slice(0, 200);
    if (fields.length) {
      $('schemaText').value = JSON.stringify(fields.map(f => ({
        name: f.name || f.automation_id, label: f.label || f.name || f.automation_id,
        type: ['ComboBox','List','ListBox'].includes(f.type) ? 'select' : 'text',
        options: f.options || [], selector: f.selector, runtime_id: f.runtime_id,
      })), null, 2);
      toast('Shema kontrola učitana. Sad pokreni AI mapiranje.');
    }
  } catch (e) { toast(e.message, 6000); }
});

async function saveTargetDraft() {
  try {
    await api(`/api/targets/${S.targetId}/test`, {
      method: 'POST', headers: {'Content-Type':'application/json'},
      body: JSON.stringify(targetFormPayload()),
    });
  } catch { /* draft se sprema i kad agent nije pokrenut */ }
}

function buildUploadForm() {
  const fd = new FormData();
  if (S.file) fd.append('file', S.file);
  fd.append('target_id', String(S.targetId || ''));
  fd.append('template_id', String(S.templateId || ''));
  fd.append('sheet', $('sheetSelect').value);
  const cfg = targetFormPayload();
  fd.append('target_url', cfg.target_url);
  fd.append('driver', cfg.driver);
  fd.append('api_key', cfg.api_key);
  fd.append('target_config', JSON.stringify(cfg.target_config));
  fd.append('new_target_name', $('newTargetRow').hidden ? '' : $('newTargetName').value);
  fd.append('dedupe_key', JSON.stringify($('dedupeKey').value.split(',').map(s => s.trim()).filter(Boolean)));
  fd.append('dry_run', $('dryRun').checked ? '1' : '0');
  return fd;
}

$('btnAnalyze').addEventListener('click', async () => {
  const btn = $('btnAnalyze'); btn.disabled = true; btn.textContent = 'Mapiram…';
  S.rowSearch = ''; S.filter = 'all'; S.shown = S.pageSize; S.selectAllFiltered = false;
  if ($('rowSearch')) $('rowSearch').value = '';
  document.querySelectorAll('.filter').forEach(b => b.classList.toggle('active', b.dataset.filter === 'all'));
  try {
    const createdTarget = !$('newTargetRow').hidden && $('newTargetName').value.trim();
    const up = await api('/api/upload', { method: 'POST', body: buildUploadForm() });
    S.jobId = up.job_id;
    S.serverPaging = Number(up.rows || 0) > 2000;
    if (createdTarget) {
      await loadConfig();
      if (up.target_id) {
        $('targetSelect').value = String(up.target_id);
        syncTarget();
      }
      $('newTargetRow').hidden = true;
    }
    if (up.sheets?.length) {
      $('sheetSelect').innerHTML = ['<option value="">Prvi list / auto-detekcija</option>',
        ...up.sheets.map(s => `<option value="${esc(s)}">${esc(s)}</option>`)].join('');
    }
    const res = await api(`/api/jobs/${S.jobId}/analyze`, {
      method: 'POST', headers: {'Content-Type':'application/json'}, body: JSON.stringify({}),
    });
    await fetchJobView(S.jobId);
    S.document = res.document || null;
    S.mappingDirty = false; S.mapping = [];
    const label = res.model || res.source || 'DocumentAI';
    $('aiSourceBadge').textContent = label;
    $('aiSourceBadge').className = 'badge ' + (label.includes('DocumentAI') ? 'badge-soft' : 'badge-ok');
    $('footerJob').textContent = `posao #${S.jobId} · ${S.rowCount} redaka`;
    renderRows(); renderMapping(); goStep(2);
    toast(`Mapirano ${S.rowCount} redaka. Pregledaj prije upisa.`);
  } catch (e) { toast(e.message, 6000); }
  finally { btn.disabled = false; btn.textContent = tr('btnAnalyze'); }
});

/* ----------------------------- KORAK 2 ----------------------------- */
function statusBadge(row) {
  const map = { approved:['badge-ok','Odobreno'], needs_review:['badge-warn','Za provjeru'],
                skipped:['badge-skip','Preskočeno'], filled:['badge-ok','Upisano'], failed:['badge-err','Greška'],
                pending:['badge-skip','Pending'] };
  const [cls, label] = map[row.status] || map.pending;
  return `<span class="status-pill ${cls}">${label}</span>`;
}
function confBadge(row) {
  const cls = row.confidence === 'high' ? 'badge-ok' : row.confidence === 'medium' ? 'badge-warn' : 'badge-err';
  return `<span class="status-pill ${cls}">${esc(row.confidence)}</span>`;
}
function renderRows() {
  const body = $('reviewBody');
  // U server-paging načinu filter i pretragu već je primijenio backend.
  const visible = S.serverPaging ? S.rows.slice() : S.rows.filter(r => {
    const matchesFilter = S.filter === 'all' ||
      (S.filter === 'review' && (r.needs_review || r.confidence === 'low')) ||
      (S.filter === 'skipped' && r.skip_row) ||
      (S.filter === 'failed' && r.status === 'failed');
    if (!matchesFilter || !S.rowSearch) return matchesFilter;
    const haystack = [r.source_row_number, JSON.stringify(r.raw_row || {}),
      JSON.stringify(r.mapped_payload || {}), r.reason || ''].join(' ').toLowerCase();
    return haystack.includes(S.rowSearch);
  });
  S.visibleRows = visible;
  S.shown = Math.min(S.shown, visible.length);
  const page = visible.slice(0, S.shown);
  body.innerHTML = page.map(r => {
    const raw = Object.entries(r.raw_row || {}).filter(([k]) => k !== 'source_row')
      .map(([k,v]) => `${esc(k)}: ${esc(v)}`).join('<br>') || '—';
    const values = Object.entries(r.mapped_payload || {}).map(([k,v]) =>
      `<div><span class="muted">${esc(k)}:</span> <input data-row="${r.id}" data-field="${esc(k)}" value="${esc(v)}"></div>`).join('') || '<span class="muted">nema vrijednosti</span>';
    const warn = r.anomaly_warning ? `<span class="warn-text">⚠ ${esc(r.anomaly_warning)}</span>` : '';
    return `<tr>
      <td><input type="checkbox" class="rowcheck" value="${r.id}"></td>
      <td><b>${r.source_row_number}</b></td>
      <td class="muted">${raw}</td>
      <td>${statusBadge(r)}${r.already_exists?'<span class="warn-text">već postoji</span>':''}</td>
      <td>${confBadge(r)}</td>
      <td class="cell-values">${values}</td>
      <td class="reason">${esc(r.reason||'')}${warn}</td>
    </tr>`;
  }).join('') || '<tr><td colspan="7" class="muted">Nema redaka za ovaj filter.</td></tr>';
  const pager = $('rowsPager');
  const total = S.serverPaging ? S.rowCount : visible.length;
  pager.hidden = total <= S.pageSize;
  $('rowsPagerInfo').textContent = `Prikazano ${page.length} od ${total} redaka${S.serverPaging ? ' (server)' : ''}`;
  $('btnMoreRows').hidden = page.length >= total;
  $('btnAllRows').hidden = page.length >= total;
  $('checkAll').checked = S.selectAllFiltered && total > 0;
}
async function moreRows() {
  if (S.serverPaging) {
    await fetchRowsPage(S.rows.length, S.pageSize, false);
  } else {
    S.shown += S.pageSize;
  }
  renderRows();
}
$('btnMoreRows').addEventListener('click', () => moreRows().catch(e => toast(e.message)));
$('btnAllRows').addEventListener('click', () => {
  if (S.serverPaging) {
    fetchRowsPage(0, Math.min(S.rowCount, 20000)).then(renderRows).catch(e => toast(e.message));
  } else {
    S.shown = S.visibleRows.length; renderRows();
  }
});
document.querySelectorAll('.filter').forEach(b => b.addEventListener('click', async () => {
  document.querySelectorAll('.filter').forEach(x => x.classList.remove('active'));
  b.classList.add('active'); S.filter = b.dataset.filter;
  S.shown = S.pageSize; S.selectAllFiltered = false;
  if (S.serverPaging && S.jobId) {
    try { await fetchRowsPage(0, S.pageSize); } catch (e) { toast(e.message); }
  }
  renderRows();
}));
$('checkAll').addEventListener('change', e => {
  S.selectAllFiltered = e.target.checked;
  document.querySelectorAll('.rowcheck').forEach(c => c.checked = e.target.checked);
});
async function bulk(action, extra = {}) {
  let ids = S.selectAllFiltered
    ? S.visibleRows.map(r => r.id)
    : [...document.querySelectorAll('.rowcheck:checked')].map(c => Number(c.value));
  if (S.serverPaging && S.selectAllFiltered && S.jobId) {
    const q = new URLSearchParams({ filter: S.filter || 'all', search: S.rowSearch || '', ids_only: '1' });
    const all = await api(`/api/jobs/${S.jobId}/rows?${q}`);
    ids = all.items || [];
  }
  if (!ids.length && action !== 'approve_all') { toast('Označi barem jedan red.'); return; }
  const body = { action, row_ids: ids, ...extra };
  if (action === 'approve_all') {
    let candidates = S.rows;
    if (S.serverPaging && S.jobId) {
      const q = new URLSearchParams({ limit: '20000', filter: 'all' });
      candidates = (await api(`/api/jobs/${S.jobId}/rows?${q}`)).items || [];
    }
    body.row_ids = candidates.filter(r => !r.skip_row && r.status !== 'filled').map(r => r.id);
    body.action = 'approve';
  }
  try {
    await api(`/api/jobs/${S.jobId}/rows/bulk`, { method:'POST', headers:{'Content-Type':'application/json'}, body: JSON.stringify(body) });
    await fetchJobView(S.jobId);
    S.selectAllFiltered = false; renderRows();
    toast('Izmjene spremljene.');
  } catch (e) { toast(e.message); }
}
$('btnApproveAll').addEventListener('click', () => bulk('approve_all'));
$('btnSkipSelected').addEventListener('click', () => bulk('skip'));
$('btnRevokeSelected').addEventListener('click', () => bulk('revoke'));
$('btnSaveEdits').addEventListener('click', async () => {
  const edits = [...document.querySelectorAll('.cell-values input')].map(i => ({
    id: Number(i.dataset.row), field: i.dataset.field, value: i.value,
  }));
  if (!edits.length) { toast('Nema polja za uređivanje.'); return; }
  try {
    await api(`/api/jobs/${S.jobId}/rows/bulk`, { method:'POST', headers:{'Content-Type':'application/json'},
      body: JSON.stringify({ action:'set_field', row_ids:[edits[0].id], field:edits[0].field, value:edits[0].value,
                             override_note:'Ručna izmjena u pregledu' }) });
    for (const e of edits.slice(1)) {
      await api(`/api/jobs/${S.jobId}/rows/bulk`, { method:'POST', headers:{'Content-Type':'application/json'},
        body: JSON.stringify({ action:'set_field', row_ids:[e.id], field:e.field, value:e.value,
                               override_note:'Ručna izmjena u pregledu' }) });
    }
    await fetchJobView(S.jobId); renderRows(); toast('Vrijednosti spremljene.');
  } catch (e) { toast(e.message); }
});
$('btnBack1').addEventListener('click', () => goStep(1));
$('btnGoExecute').addEventListener('click', async () => {
  await fetchJobView(S.jobId);
  $('btnExport').href = `/api/jobs/${S.jobId}/export`;
  $('driverText').textContent = S.job.target?.driver || '—';
  renderExec(); goStep(3);
});

$('btnAskAi').addEventListener('click', async () => {
  const q = $('aiQuestion').value.trim();
  if (!q || !S.jobId) { toast('Upiši pitanje i prvo pokreni mapiranje.'); return; }
  try {
    const r = await api('/api/ai/ask', { method:'POST', headers:{'Content-Type':'application/json'},
      body: JSON.stringify({ question: q, job_id: S.jobId }) });
    $('aiAnswer').hidden = false;
    $('aiAnswer').innerHTML = `<div class="test-row"><span>Odgovor</span><span class="ok">${esc(r.answer||'—')}</span></div>` +
      (r.actions||[]).map(a => `<div class="test-row"><span>Prijedlog</span><span class="ok">${esc(JSON.stringify(a))}</span></div>`).join('');
  } catch (e) { toast(e.message); }
});
$('btnDiff').addEventListener('click', async () => {
  if (!S.jobId) { toast('Prvo pokreni mapiranje.'); return; }
  try {
    const r = await api(`/api/jobs/${S.jobId}/diff`);
    $('diffBody').innerHTML = (r.items||[]).map(i => `<tr>
      <td>${i.source_row}</td>
      <td class="muted">${esc(Object.entries(i.source||{}).map(([k,v])=>`${k}: ${v}`).join('<br>'))}</td>
      <td>${esc(Object.entries(i.proposed||{}).map(([k,v])=>`${k}: ${v}`).join('<br>'))}</td>
      <td>${esc(Object.entries(i.final||{}).map(([k,v])=>`${k}: ${v}`).join('<br>'))}</td>
      <td>${esc((i.errors||[]).map(e=>e.message).join(' · ') || (i.warnings||[]).map(w=>w.message).join(' · '))}</td>
    </tr>`).join('');
    $('diffWrap').hidden = false;
  } catch (e) { toast(e.message); }
});

/* ----------------------------- KORAK 3 ----------------------------- */
function renderExec() {
  const counts = S.serverPaging ? { ...(S.rowCounts || {}) } : {};
  if (!S.serverPaging) S.rows.forEach(r => counts[r.status] = (counts[r.status]||0)+1);
  const total = S.serverPaging ? S.rowCount : S.rows.length;
  const done = (counts.filled||0) + (counts.failed||0) + (counts.skipped||0);
  $('progressBar').style.width = total ? `${Math.round(done/total*100)}%` : '0%';
  $('progressText').textContent = `${done} / ${total}`;
  $('execStatus').textContent = S.job.job.status;

  const summary = S.job.job?.summary || {};
  const model = summary.model || S.job.job?.ai_source || 'DocumentAI 1.0';
  const doc = summary.document || S.document || {};
  const sourceName = S.job.job?.source_filename || doc.filename || 'nepoznat izvor';
  $('reportModel').textContent = model;
  $('reportMeta').textContent = `${sourceName} · ${doc.kind || 'uvoz'} · ${doc.row_count || total} redaka`;
  $('btnFullReport').href = `/report/${S.jobId}`;

  $('stats').innerHTML = [
    ['Ukupno', total, 'neutral'], ['Odobreno', counts.approved||0, 'good'],
    ['Upisano', counts.filled||0, 'good'], ['Greška', counts.failed||0, 'bad'],
    ['Provjera', counts.needs_review||0, 'warn'], ['Preskočeno', counts.skipped||0, 'neutral'],
  ].map(([label, value, tone]) =>
    `<div class="stat stat-${tone}"><b>${value}</b><span>${label}</span></div>`
  ).join('');

  const rules = summary.inferred_rules;
  const notes = [...(summary.notes || [])];
  if (rules) notes.unshift(`AI pravila: ${rules.replace(/\n/g, ' · ')}`);
  const insight = $('aiInsight');
  insight.hidden = !notes.length;
  insight.innerHTML = notes.length
    ? `<div class="insight-title">🤖 Što je AI odlučio</div><ul>${notes.slice(0,5).map(n => `<li>${esc(n)}</li>`).join('')}</ul>`
    : '';

  const eventNames = {
    uploaded: 'Datoteka učitana', ai_plan_applied: 'AI mapiranje primijenjeno',
    ai_failed: 'AI mapiranje nije uspjelo', plan_applied_manually: 'Pravila ručno primijenjena',
    bulk_row_action: 'Skupna izmjena redaka', execution_started: 'Upis pokrenut',
    row_filled: 'Red upisan', row_failed: 'Red nije upisan',
    execution_finished: 'Upis završen', retry_failed: 'Ponovljeni neuspjeli redovi',
    extension_batch: 'Ekstenzija poslala retke', extension_result: 'Rezultat iz ekstenzije',
    desktop_agent_execution: 'Desktop Agent upisao retke', desktop_schema_synced: 'Shema prozora skenirana',
    row_skipped_duplicate: 'Red preskočen (dupliciran ključ)', undo: 'Upis vraćen na prethodno stanje',
    job_replayed: 'Uvoz ponovljen', dry_run: 'Simulacija upisa', ai_question: 'Pitanje AI-ju',
    mapping_memory_cleared: 'Memorija mapiranja očišćena', schedule_fired: 'Raspored pokrenut',
  };
  $('logList').innerHTML = (S.job.logs||[]).slice(0,40).map(l => {
    let detail = '';
    try { detail = typeof l.detail === 'string' ? JSON.parse(l.detail) : l.detail; } catch { detail = l.detail; }
    const text = detail ? (typeof detail === 'object' ? Object.entries(detail).map(([k,v]) => `${k}: ${v}`).join(' · ') : String(detail)) : '';
    return `<div class="log-item"><span class="log-time">${esc(l.created_at?.slice(11,19)||'')}</span>` +
      `<span><b>${esc(eventNames[l.event] || l.event)}</b>${text ? `<em>${esc(text.slice(0,160))}</em>` : ''}</span></div>`;
  }).join('') || '<div class="muted">Još nema događaja.</div>';

  $('btnRetry').hidden = !(counts.failed > 0);
  const driver = S.job.target?.driver || '';
  $('btnCancelJob').hidden = ['completed', 'failed', 'cancelled'].includes(S.job.job.status);
  loadUndoContract(driver);
  $('extensionHint').hidden = driver !== 'browser_extension';
  $('desktopHint').hidden = driver !== 'desktop_agent';
  ['btnAgentStatus','btnAgentPause','btnAgentResume','btnAgentShot'].forEach(id => {
    $(id).hidden = driver !== 'desktop_agent';
  });
  loadDemoState();
}
async function loadUndoContract(driver) {
  if (!driver) return;
  try {
    // Za konkretan posao ugovor može ovisiti o undo_endpointu i snimki.
    const url = S.jobId ? `/api/jobs/${S.jobId}/undo-plan`
                         : `/api/undo/contracts?driver=${encodeURIComponent(driver)}`;
    const r = await api(url);
    const c = r.contract || r;
    const flag = c.actionable === false ? ' (nedostaje snimka/konfiguracija)' : '';
    $('undoContract').textContent = `Undo: ${c.level || '—'} · ${c.method || '—'}${flag}`;
    $('undoContract').title = [c.guidance || '', ...(c.issues || [])].filter(Boolean).join(' ');
  } catch { $('undoContract').textContent = 'Undo: nepoznato'; }
}
async function loadDemoState() {
  try {
    const r = await api('/api/demo/form-state');
    const values = r.values || [];
    $('demoStateBody').innerHTML = values.length
      ? values.slice(-20).map(v => `<tr><td>${v.id}</td><td>${esc(v.naziv||'')}</td><td>${esc(v.kategorija||'')}</td><td>${esc(v.kolicina??'')}</td><td>${esc(v.cijena??'')}</td><td>${esc(v.status||'')}</td><td>${esc((v.upisano||'').slice(11,19))}</td></tr>`).join('')
      : '<tr><td colspan="7" class="muted">Nema upisa (ili je cilj druga aplikacija).</td></tr>';
  } catch { /* demo state je opcionalan */ }
}
async function refreshJob() {
  if (!S.jobId) return;
  try {
    await fetchJobView(S.jobId);
    renderExec();
    if (['completed', 'failed', 'cancelled'].includes(S.job.job.status)) stopPoll();
  } catch (e) { /* ignore during poll */ }
}
function stopPoll() { if (S.pollTimer) { clearInterval(S.pollTimer); S.pollTimer = null; } }
$('btnExecute').addEventListener('click', async () => {
  try {
    await api(`/api/jobs/${S.jobId}/execute`, { method:'POST', headers:{'Content-Type':'application/json'},
      body: JSON.stringify({ delay_ms: 180, timeout_seconds: Number($('jobTimeout').value || 900) }) });
    toast('Upis pokrenut.');
    stopPoll(); S.pollTimer = setInterval(refreshJob, 700);
  } catch (e) { toast(e.message); }
});
$('btnCancelJob').addEventListener('click', async () => {
  if (!confirm('Prekinuti upis? Već upisani retci ostaju u cilju.')) return;
  try {
    const r = await api(`/api/jobs/${S.jobId}/cancel`, { method:'POST', headers:{'Content-Type':'application/json'},
      body: JSON.stringify({ reason: 'Korisnik je prekinuo upis iz UI-ja.' }) });
    toast(r.queue_cancelled ? 'Posao i redni poslovi prekinuti.' : 'Prekid je zabilježen.');
    S.pollTimer = setInterval(refreshJob, 500);
  } catch (e) { toast(e.message); }
});
$('btnRetry').addEventListener('click', async () => {
  try {
    const r = await api(`/api/jobs/${S.jobId}/retry-failed`, { method:'POST' });
    if (r.requires_reapproval) {
      toast(r.message || `Vraćeno na provjeru: ${r.queued_for_reapproval || 0}. Odobri prije upisa.`);
      await refreshJob();
      return;
    }
    stopPoll(); S.pollTimer = setInterval(refreshJob, 700); toast('Ponavljam neuspjele retke.');
  } catch (e) { toast(e.message); }
});
function showExecExtra(title, data) {
  $('execExtra').hidden = false;
  $('execExtra').innerHTML = `<div class="test-row"><span>${esc(title)}</span><span class="ok">${esc(typeof data === 'string' ? data : JSON.stringify(data))}</span></div>`;
}
$('btnDryRun').addEventListener('click', async () => {
  try {
    const r = await api(`/api/jobs/${S.jobId}/dry-run`);
    showExecExtra('Simulacija', `${JSON.stringify(r.summary)} · cilj: ${r.driver}/${r.mode || '—'}`);
    toast(`Simulacija: ${r.summary.write} upisa, ${r.summary.update} ažuriranja, ${r.summary.duplicate} duplikata.`);
  } catch (e) { toast(e.message); }
});
$('btnUndo').addEventListener('click', async () => {
  if (!confirm('Vratiti cilj i retke na stanje prije upisa?')) return;
  try {
    const r = await api(`/api/jobs/${S.jobId}/undo`, { method:'POST' });
    showExecExtra('Undo', r.note || 'Vraćeno.');
    await refreshJob(); toast(r.note || 'Stanje je vraćeno.');
  } catch (e) { toast(e.message, 6000); }
});
$('btnReplay').addEventListener('click', async () => {
  try {
    const r = await api(`/api/jobs/${S.jobId}/replay`, { method:'POST', headers:{'Content-Type':'application/json'},
      body: JSON.stringify({}) });
    showExecExtra('Novi posao', `#${r.job_id} (${r.rows} redaka)`);
    toast(`Kreiran posao #${r.job_id}. Otvori ga iz izvora pa pokreni upis.`);
  } catch (e) { toast(e.message); }
});
$('btnVerifyAudit').addEventListener('click', async () => {
  try {
    const r = await api(`/api/audit/verify?job_id=${S.jobId}`);
    showExecExtra('Audit lanac', r.ok ? `${r.verified} zapisa potvrđeno ✓` : `Neuskladnost: ${r.detail}`);
    toast(r.ok ? 'Audit lanac je nepromijenjen.' : `Upozorenje: ${r.detail}`, 6000);
  } catch (e) { toast(e.message); }
});
$('btnAgentStatus').addEventListener('click', async () => {
  try { const r = await api(`/api/targets/${S.targetId}/desktop/status`); showExecExtra('Agent', r); }
  catch (e) { toast(e.message); }
});
$('btnAgentPause').addEventListener('click', async () => {
  try { await api(`/api/targets/${S.targetId}/desktop/pause`, { method:'POST' }); toast('Agent pauziran.'); }
  catch (e) { toast(e.message); }
});
$('btnAgentResume').addEventListener('click', async () => {
  try { await api(`/api/targets/${S.targetId}/desktop/resume`, { method:'POST' }); toast('Agent nastavlja.'); }
  catch (e) { toast(e.message); }
});
$('btnAgentShot').addEventListener('click', async () => {
  try {
    const r = await api(`/api/targets/${S.targetId}/desktop/screenshot`);
    if (r.image) window.open(`data:image/png;base64,${r.image}`, '_blank');
    else toast('Agent nije vratio sliku.');
  } catch (e) { toast(e.message); }
});
$('btnBack2').addEventListener('click', () => { stopPoll(); goStep(2); });
$('btnResetDemo').addEventListener('click', async () => {
  await api('/api/demo/reset', { method:'POST' }); toast('Demo ciljna forma očišćena.');
});
$('btnPrintReport').addEventListener('click', () => { window.open(`/report/${S.jobId}?print=1`, '_blank'); });
$('btnHealth').addEventListener('click', async () => {
  const h = await api('/api/health');
  toast(h.checks.map(c => `${c.name}: ${c.ok?'OK':'—'} (${c.detail})`).join(' · '), 6000);
});
document.querySelectorAll('.step').forEach(b => b.addEventListener('click', () => {
  const n = Number(b.dataset.step);
  if (n > 1 && !S.jobId) { toast('Prvo pokreni AI mapiranje.'); return; }
  if (n === 3) { refreshJob(); }
  goStep(n);
}));

/* ------------------------- Ulazni konektori / prijava ------------------------- */
function ingestField(id, label, type = 'text', value = '') {
  return `<div class="form-row"><label for="${id}">${esc(label)}</label>
    <input id="${id}" type="${type}" value="${esc(value)}"></div>`;
}
function renderIngestFields() {
  const mode = $('ingestMode').value;
  const common = `<div class="form-row"><label for="ingTarget">Cilj</label><select id="ingTarget">
    ${[...$('targetSelect').options].map(o => `<option value="${o.value}">${esc(o.textContent)}</option>`).join('')}</select></div>`;
  const map = {
    email: ingestField('ingHost','IMAP host','text','imap.gmail.com') + ingestField('ingPort','Port','number','993') +
      ingestField('ingUser','Korisnik') + ingestField('ingPass','Lozinka / app password','password') +
      ingestField('ingFolder','Folder','text','INBOX') + ingestField('ingLimit','Broj poruka','number','10'),
    url: ingestField('ingUrl','URL datoteke') + ingestField('ingFile','Naziv datoteke','text','import.xlsx'),
    drive: ingestField('ingFileId','Google Drive file ID') + ingestField('ingDriveToken','Access token','password') +
      ingestField('ingFile','Naziv datoteke','text','import.xlsx'),
    dropbox: ingestField('ingDropPath','Putanja u Dropboxu','text','/importi/podaci.xlsx') +
      ingestField('ingDropToken','Access token','password') + ingestField('ingFile','Naziv datoteke','text','podaci.xlsx'),
    s3: ingestField('ingBucket','Bucket') + ingestField('ingKey','Object key') +
      ingestField('ingEndpoint','Endpoint','text','https://s3.amazonaws.com') + ingestField('ingAccess','Access key') +
      ingestField('ingSecret','Secret key','password') + ingestField('ingRegion','Regija','text','us-east-1') +
      ingestField('ingFile','Naziv datoteke','text','import.xlsx'),
    webhook: `<div class="form-row"><label for="ingRows">Redovi (JSON lista)</label>
      <textarea id="ingRows" rows="7">[{"naziv":"Prvi artikl","kolicina":1}]</textarea></div>`,
    watch: ingestField('ingFolderPath','Folder za nadzor','text','C:\\\\Imports') +
      ingestField('ingInterval','Interval (sek, min 5)','number','10') +
      `<label class="check-line"><input type="checkbox" id="ingRecursive"> Uključi podfoldere</label>`,
  };
  $('ingestFields').innerHTML = common + (map[mode] || '');
  $('btnIngestTest').hidden = mode !== 'email';
}
$('btnIngest').addEventListener('click', () => { renderIngestFields(); $('ingestModal').hidden = false; });
$('btnCloseIngest').addEventListener('click', () => { $('ingestModal').hidden = true; });
$('ingestModal').querySelector('[data-close]').addEventListener('click', () => { $('ingestModal').hidden = true; });
$('ingestMode').addEventListener('change', renderIngestFields);
$('btnIngestTest').addEventListener('click', async () => {
  const settings = { host: $('ingHost').value.trim(), port: Number($('ingPort').value || 993),
    user: $('ingUser').value.trim(), password: $('ingPass').value,
    folder: $('ingFolder').value.trim() || 'INBOX' };
  try {
    const r = await api('/api/ingest/test-email', { method:'POST', headers:{'Content-Type':'application/json'},
      body: JSON.stringify({ settings }) });
    toast(r.ok ? `Veza OK: ${r.detail}` : `Greška: ${r.detail}`, 6000);
  } catch (e) { toast(e.message); }
});
$('btnIngestRun').addEventListener('click', async () => {
  const mode = $('ingestMode').value;
  const targetId = Number($('ingTarget').value || 0) || null;
  try {
    let r;
    if (mode === 'email') {
      r = await api('/api/ingest/email', { method:'POST', headers:{'Content-Type':'application/json'},
        body: JSON.stringify({ target_id: targetId, limit: Number($('ingLimit').value || 10),
          settings: { host: $('ingHost').value.trim(), port: Number($('ingPort').value || 993),
            user: $('ingUser').value.trim(), password: $('ingPass').value,
            folder: $('ingFolder').value.trim() || 'INBOX' } }) });
      toast(`Pronađeno ${r.created.length} privitaka.`);
    } else if (mode === 'webhook') {
      const rows = JSON.parse($('ingRows').value);
      r = await api('/api/incoming', { method:'POST', headers:{'Content-Type':'application/json'},
        body: JSON.stringify({ rows, target_id: targetId, filename: 'webhook.json',
          dedupe_key: $('dedupeKey').value.split(',').map(s=>s.trim()).filter(Boolean) }) });
      toast(`Posao #${r.job_id} kreiran (${r.rows} redaka).`);
    } else if (mode === 'watch') {
      r = await api('/api/watch/config', { method:'POST', headers:{'Content-Type':'application/json'},
        body: JSON.stringify({ enabled: true, folder: $('ingFolderPath').value.trim(),
          interval_sec: Number($('ingInterval').value || 10), recursive: $('ingRecursive').checked }) });
      toast(r.detail || 'Watch folder pokrenut.');
    } else {
      const body = { provider: mode, filename: $('ingFile').value.trim(), target_id: targetId };
      if (mode === 'url') body.url = $('ingUrl').value.trim();
      if (mode === 'drive') { body.file_id = $('ingFileId').value.trim(); body.access_token = $('ingDriveToken').value.trim(); }
      if (mode === 'dropbox') { body.path = $('ingDropPath').value.trim(); body.access_token = $('ingDropToken').value.trim(); }
      if (mode === 's3') Object.assign(body, { bucket: $('ingBucket').value.trim(), key: $('ingKey').value.trim(),
        endpoint: $('ingEndpoint').value.trim(), access_key: $('ingAccess').value.trim(),
        secret_key: $('ingSecret').value.trim(), region: $('ingRegion').value.trim() });
      r = await api('/api/ingest/cloud', { method:'POST', headers:{'Content-Type':'application/json'}, body: JSON.stringify(body) });
      toast(`Posao #${r.job_id} kreiran (${r.rows} redaka).`);
    }
    $('ingestModal').hidden = true;
    if (r.job_id) {
      S.jobId = r.job_id;
      await api(`/api/jobs/${S.jobId}/analyze`, { method:'POST', headers:{'Content-Type':'application/json'}, body:'{}' });
      S.job = await api(`/api/jobs/${S.jobId}`); S.rows = S.job.rows; renderRows(); goStep(2);
    }
  } catch (e) { toast(e.message, 6000); }
});

$('btnLogin').addEventListener('click', async () => {
  try {
    const login = await api('/api/login', { method:'POST', headers:{'Content-Type':'application/json'},
      body: JSON.stringify({ username: $('loginUser').value.trim(), password: $('loginPass').value }) });
    if (login.csrf_token) document.cookie = `ui_csrf=${encodeURIComponent(login.csrf_token)}; path=/; SameSite=Lax`;
    $('loginModal').hidden = true;
    await loadConfig(); toast('Prijavljeni ste.');
  } catch (e) { toast(e.message); }
});
async function checkAuth() {
  try {
    const r = await fetch('/api/me');
    const data = await r.json().catch(() => ({}));
    if (r.status === 401) { $('loginModal').hidden = false; return; }
    if (data.auth_enabled && !cookie('ui_csrf')) await api('/api/csrf');
  } catch { /* server nedostupan */ }
}
checkAuth();
loadConfig().catch(e => toast(e.message));

/* ------------------------- Dodatne značajke (ux) ------------------------- */
const tr = (key) => (window.UI_I18N ? UI_I18N.t(key) : key);

function setTheme(theme) {
  document.documentElement.dataset.theme = theme;
  try { localStorage.setItem('ui_theme', theme); } catch { /* private mode */ }
  $('btnTheme').textContent = theme === 'dark' ? '☀' : '◐';
}
try { setTheme(localStorage.getItem('ui_theme') || 'light'); } catch { setTheme('light'); }
$('btnTheme').addEventListener('click', () => {
  setTheme(document.documentElement.dataset.theme === 'dark' ? 'light' : 'dark');
});

function setLang(lang) {
  if (window.UI_I18N) UI_I18N.apply(lang);
  $('langSelect').value = lang;
  if (S.jobId) renderRows();
}
try { setLang(window.UI_I18N ? UI_I18N.current() : 'hr'); } catch { /* i18n.js nije učitan */ }
$('langSelect').addEventListener('change', e => setLang(e.target.value));

function openModal(id) { $(id).hidden = false; }
function closeModal(id) { $(id).hidden = true; }
document.querySelectorAll('.modal [data-close]').forEach(el => {
  el.addEventListener('click', () => closeModal(el.closest('.modal').id));
});

/* --- Globalna pretraga --------------------------------------------------- */
let _searchTimer = null;
$('globalSearch').addEventListener('input', e => {
  const q = e.target.value.trim();
  clearTimeout(_searchTimer);
  if (!q) { $('searchResults').hidden = true; return; }
  _searchTimer = setTimeout(async () => {
    try {
      const r = await api('/api/search?q=' + encodeURIComponent(q));
      const items = r.items || [];
      $('searchResults').innerHTML = items.length
        ? items.map(item => {
            if (item.kind === 'job') {
              return `<button class="search-item" data-search-kind="job" data-job="${item.id}">
                <span class="badge badge-soft">POSAO</span><b>#${item.id}</b> ${esc(item.source_filename || '')}
                <small>${esc(item.status || '')}</small></button>`;
            }
            if (item.kind === 'row') {
              const values = Object.values(item.values || {}).slice(0, 2).join(' · ');
              return `<button class="search-item" data-search-kind="row" data-job="${item.job_id}" data-source="${esc(item.source_row)}">
                <span class="badge badge-soft">REDAK</span><b>#${item.source_row}</b> ${esc(values)}
                <small>${esc(item.filename || '')}</small></button>`;
            }
            return `<button class="search-item" data-search-kind="recipe" data-recipe="${item.id}">
              <span class="badge badge-soft">RECEPT</span><b>${esc(item.name || '')}</b>
              <small>${item.hits || 0}× korišten</small></button>`;
          }).join('')
        : `<div class="search-empty">${tr('noResults')}</div>`;
      $('searchResults').hidden = false;
    } catch (err) { toast(err.message); }
  }, 220);
});
$('searchResults').addEventListener('click', async e => {
  const btn = e.target.closest('[data-search-kind]');
  if (!btn) return;
  try {
    if (btn.dataset.searchKind === 'recipe') {
      $('recipeSelect').value = btn.dataset.recipe;
      await applyRecipe(Number(btn.dataset.recipe));
    } else {
      await openJob(Number(btn.dataset.job));
      if (btn.dataset.searchKind === 'row') {
        S.rowSearch = String(btn.dataset.source || '').toLowerCase();
        $('rowSearch').value = btn.dataset.source || '';
        renderRows();
      }
    }
    $('searchResults').hidden = true;
  } catch (err) { toast(err.message); }
});
document.addEventListener('click', e => {
  if (!e.target.closest('.global-search')) $('searchResults').hidden = true;
});

async function openJob(jobId, filter = 'all') {
  S.filter = filter; S.shown = S.pageSize; S.selectAllFiltered = false;
  S.rowSearch = ''; S.mappingDirty = false;
  if ($('rowSearch')) $('rowSearch').value = '';
  document.querySelectorAll('.filter').forEach(b => b.classList.toggle('active', b.dataset.filter === filter));
  await fetchJobView(jobId);
  $('footerJob').textContent = `posao #${S.jobId} · ${S.rowCount} redaka`;
  $('aiSourceBadge').textContent = S.job.job?.ai_source || '—';
  renderRows(); renderMapping(); goStep(2);
}

/* --- Nadzorna ploča ------------------------------------------------------ */
function dashBars(rows, title) {
  if (!rows || !rows.length) return '';
  const max = Math.max(...rows.map(r => Number(r.c) || 0), 1);
  return `<div class="dash-section"><h3>${esc(title)}</h3>${rows.map(r => `
    <div class="dash-bar"><span>${esc(r.status || r.ai_source || r.day || '—')}</span>
    <div class="bar"><i style="width:${Math.max(3, Math.round(100 * (Number(r.c) || 0) / max))}%"></i></div>
    <b>${r.c}</b></div>`).join('')}</div>`;
}
async function loadDashboard() {
  $('dashboardBody').innerHTML = `<div class="muted">${tr('loading')}</div>`;
  try {
    const d = await api('/api/dashboard');
    const t = d.totals || {};
    $('dashboardBody').innerHTML = `
      <div class="dash-stats">
        <div class="dash-stat"><b>${t.jobs ?? 0}</b><span>Poslovi</span></div>
        <div class="dash-stat"><b>${t.completed ?? 0}</b><span>Završeni</span></div>
        <div class="dash-stat"><b>${t.failed ?? 0}</b><span>Greške</span></div>
      </div>
      ${dashBars(d.by_status, 'Statusi redaka')}
      ${dashBars(d.by_model, 'Modeli')}
      ${dashBars(d.by_day, 'Aktivnost po danu')}
      <div class="dash-section"><h3>Nedavni poslovi</h3>${(d.recent || []).map(j => `
        <button class="search-item" data-dash-job="${j.id}"><b>#${j.id}</b> ${esc(j.source_filename || '')}
        <small>${esc(j.status || '')}</small></button>`).join('') || '<span class="muted">Nema poslova.</span>'}</div>`;
  } catch (e) { $('dashboardBody').innerHTML = `<div class="warn-text">${esc(e.message)}</div>`; }
}
$('btnDashboard').addEventListener('click', () => { openModal('dashboardModal'); loadDashboard(); });
$('btnCloseDashboard').addEventListener('click', () => closeModal('dashboardModal'));
$('dashboardBody').addEventListener('click', async e => {
  const btn = e.target.closest('[data-dash-job]');
  if (!btn) return;
  closeModal('dashboardModal');
  try { await openJob(Number(btn.dataset.dashJob)); } catch (err) { toast(err.message); }
});

/* --- Recepti ------------------------------------------------------------- */
async function loadRecipes() {
  const r = await api('/api/recipes');
  const sel = $('recipeSelect');
  const keep = sel.value;
  sel.innerHTML = '<option value="">— odaberi recept —</option>' + (r.items || []).map(x =>
    `<option value="${x.id}">${esc(x.name)} (${x.hits || 0}×)</option>`).join('');
  sel.value = keep;
}
async function applyRecipe(recipeId) {
  if (!S.jobId) { toast('Prvo pokreni AI mapiranje, pa primijeni recept.'); return; }
  const r = await api(`/api/recipes/${recipeId}/apply`, {
    method: 'POST', headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({ job_id: S.jobId }),
  });
  S.job = await api(`/api/jobs/${S.jobId}`);
  S.rows = S.job.rows || []; S.mappingDirty = false;
  renderRows(); renderMapping();
  toast((r.warnings || []).join(' ') || `Recept "${r.recipe}" primijenjen.`, (r.warnings || []).length ? 8000 : 4000);
}
$('btnApplyRecipe').addEventListener('click', async () => {
  const id = Number($('recipeSelect').value);
  if (!id) { toast('Odaberi recept.'); return; }
  try { await applyRecipe(id); } catch (e) { toast(e.message); }
});
$('btnSaveRecipe').addEventListener('click', async () => {
  if (!S.jobId) { toast('Prvo kreiraj posao s AI mapiranjem.'); return; }
  try {
    await api('/api/recipes', {
      method: 'POST', headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({ job_id: S.jobId, name: `Recept iz posla #${S.jobId}` }),
    });
    await loadRecipes(); toast('Recept spremljen.');
  } catch (e) { toast(e.message); }
});
loadRecipes().catch(() => {});

/* --- Pretraga redaka ----------------------------------------------------- */
let _rowSearchTimer = null;
$('rowSearch').addEventListener('input', e => {
  S.rowSearch = e.target.value.trim().toLowerCase();
  S.shown = S.pageSize; S.selectAllFiltered = false;
  if (!S.serverPaging) { renderRows(); return; }
  clearTimeout(_rowSearchTimer);
  _rowSearchTimer = setTimeout(async () => {
    try { await fetchRowsPage(0, S.pageSize); renderRows(); } catch (err) { toast(err.message); }
  }, 250);
});

/* --- Zalijepi iz Excela -------------------------------------------------- */
function csvCell(value) {
  const s = String(value ?? '');
  return /[",\n]/.test(s) ? '"' + s.replace(/"/g, '""') + '"' : s;
}
$('btnPaste').addEventListener('click', () => { openModal('pasteModal'); $('pasteText').focus(); });
$('btnClosePaste').addEventListener('click', () => closeModal('pasteModal'));
$('btnPasteApply').addEventListener('click', () => {
  const text = $('pasteText').value.replace(/\r\n?/g, '\n').trim();
  if (!text) { toast('Zalijepi tablicu iz Excela.'); return; }
  const lines = text.split('\n').filter(line => line.trim());
  const delim = (lines[0].match(/\t/g) || []).length >= (lines[0].match(/,/g) || []).length ? '\t' : ',';
  const split = (line) => {
    if (delim === '\t') return line.split('\t').map(s => s.trim());
    const out = []; let cur = '', quoted = false;
    for (let i = 0; i < line.length; i++) {
      const ch = line[i];
      if (ch === '"') {
        if (quoted && line[i + 1] === '"') { cur += '"'; i++; } else quoted = !quoted;
      } else if (ch === ',' && !quoted) { out.push(cur.trim()); cur = ''; }
      else cur += ch;
    }
    out.push(cur.trim()); return out;
  };
  const csv = lines.map(line => split(line).map(csvCell).join(',')).join('\n') + '\n';
  S.file = new File(['\ufeff' + csv], 'zalijepeno.csv', { type: 'text/csv;charset=utf-8' });
  $('fileRow').hidden = false;
  $('fileName').textContent = `zalijepeno.csv (${lines.length} redaka)`;
  closeModal('pasteModal');
  toast('Tablica je spremna — pokreni AI mapiranje.');
});

/* --- Uređivač validacijskih pravila -------------------------------------- */
function coerceRuleValue(raw) {
  const s = String(raw ?? '').trim();
  if (s === '') return '';
  if (s === 'true') return true;
  if (s === 'false') return false;
  if (/^-?\d+(\.\d+)?$/.test(s)) return Number(s);
  return s;
}
let _draftValidation = { fields: {}, cross_rules: [] };
function showRulesPreview() {
  $('rulesPreview').hidden = false;
  $('rulesPreview').textContent = JSON.stringify(_draftValidation, null, 2);
}
$('btnRuleBuilder').addEventListener('click', () => {
  _draftValidation = parsedJsonInput('validationText', { fields: {}, cross_rules: [] });
  if (!Array.isArray(_draftValidation.cross_rules)) _draftValidation.cross_rules = [];
  if (!_draftValidation.fields || typeof _draftValidation.fields !== 'object') _draftValidation.fields = {};
  $('rulesPreview').hidden = true;
  openModal('rulesModal');
});
$('btnCloseRules').addEventListener('click', () => closeModal('rulesModal'));
$('btnAddFieldRule').addEventListener('click', () => {
  const field = $('ruleField').value.trim();
  if (!field) { toast('Upiši naziv polja.'); return; }
  const rule = { ...(_draftValidation.fields[field] || {}) };
  if ($('ruleType').value) rule.type = $('ruleType').value;
  if ($('ruleRequired').value === '1') rule.required = true; else delete rule.required;
  if ($('ruleMin').value.trim()) rule.min = Number($('ruleMin').value);
  if ($('ruleMax').value.trim()) rule.max = Number($('ruleMax').value);
  if ($('rulePattern').value.trim()) rule.pattern = $('rulePattern').value.trim();
  if ($('ruleAllowed').value.trim()) rule.allowed = $('ruleAllowed').value.split(',').map(s => s.trim()).filter(Boolean);
  _draftValidation.fields[field] = rule;
  showRulesPreview(); toast(`Pravilo za "${field}" dodano.`);
});
$('btnAddCrossRule').addEventListener('click', () => {
  const ifField = $('crossIfField').value.trim(), thenField = $('crossThenField').value.trim();
  if (!ifField || !thenField) { toast('Upiši oba polja za cross-rule.'); return; }
  _draftValidation.cross_rules.push({
    if: { field: ifField, op: $('crossIfOp').value, value: coerceRuleValue($('crossIfValue').value) },
    then: { field: thenField, op: $('crossThenOp').value, value: coerceRuleValue($('crossThenValue').value) },
    severity: 'error',
    message: $('crossMessage').value.trim() || `${ifField} → ${thenField}`,
  });
  showRulesPreview(); toast('Cross-rule dodano.');
});
$('btnSaveRules').addEventListener('click', () => {
  $('validationText').value = JSON.stringify(_draftValidation, null, 2);
  closeModal('rulesModal'); toast('Pravila spremljena u cilj.');
});

/* --- Mapiranje stupaca povuci-i-ispusti ---------------------------------- */
function renderMapping(keepPending = false) {
  if (!$('mappingSource') || !S.job) return;
  if (!keepPending && !S.mappingDirty) {
    S.mapping = (S.job.job?.column_mapping || [])
      .map(m => ({ source: m.excel_column || m.source, target: m.target_field || m.target }))
      .filter(m => m.source && m.target);
  }
  const source = new Set((S.document?.columns || []));
  for (const row of (S.rows || []).slice(0, 60)) {
    for (const key of Object.keys(row.raw_row || {})) if (key !== 'source_row') source.add(key);
  }
  S.sourceColumns = [...source];
  const schema = S.job.target?.target_schema || parsedJsonInput('schemaText', []);
  S.targetFields = [...new Set(schema.map(x =>
    typeof x === 'string' ? x : (x.name || x.target_field || x.field || '')).filter(Boolean))];
  $('mappingSource').innerHTML = S.sourceColumns.map(c =>
    `<div class="map-chip" draggable="true" data-source="${esc(c)}" title="Povuci na ciljno polje">⇢ ${esc(c)}</div>`
  ).join('') || '<span class="muted">Nema izvornih stupaca.</span>';
  $('mappingTargets').innerHTML = S.targetFields.map(f => {
    const hit = S.mapping.find(m => m.target === f);
    return `<div class="map-target ${hit ? 'matched' : ''}" data-target="${esc(f)}">
      <span>${esc(f)}</span><small>${hit ? '← ' + esc(hit.source) : 'ispusti ovdje'}</small></div>`;
  }).join('') || '<span class="muted">Definiraj ciljnu shemu u koraku 1.</span>';
  wireMappingDnD();
}
function wireMappingDnD() {
  let dragging = null;
  $('mappingSource').querySelectorAll('[data-source]').forEach(chip => {
    chip.addEventListener('dragstart', e => {
      dragging = chip.dataset.source;
      e.dataTransfer.setData('text/plain', dragging);
      e.dataTransfer.effectAllowed = 'move'; chip.classList.add('dragging');
    });
    chip.addEventListener('dragend', () => { chip.classList.remove('dragging'); dragging = null; });
    chip.addEventListener('click', () => {
      S._pickedSource = chip.dataset.source;
      toast(`Odabran stupac "${chip.dataset.source}" — klikni ciljno polje.`);
    });
  });
  $('mappingTargets').querySelectorAll('[data-target]').forEach(target => {
    target.addEventListener('dragover', e => { e.preventDefault(); target.classList.add('over'); });
    target.addEventListener('dragleave', () => target.classList.remove('over'));
    target.addEventListener('drop', e => {
      e.preventDefault(); target.classList.remove('over');
      const source = e.dataTransfer.getData('text/plain') || dragging;
      if (source) assignMapping(source, target.dataset.target);
    });
    target.addEventListener('click', () => {
      if (S._pickedSource) { assignMapping(S._pickedSource, target.dataset.target); S._pickedSource = null; }
    });
  });
}
function assignMapping(source, target) {
  S.mapping = S.mapping.filter(m => m.target !== target && m.source !== source);
  S.mapping.push({ source, target });
  S.mappingDirty = true;
  renderMapping(true);
}
$('btnApplyMapping').addEventListener('click', async () => {
  if (!S.jobId || !S.mapping.length) { toast('Nema definiranog mapiranja.'); return; }
  try {
    const r = await api(`/api/jobs/${S.jobId}/mapping`, {
      method: 'POST', headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({ mapping: S.mapping }),
    });
    S.job = await api(`/api/jobs/${S.jobId}`);
    S.rows = S.job.rows || []; S.mappingDirty = false;
    renderRows(); renderMapping();
    toast(`Primijenjeno ${r.pairs} parova mapiranja.`);
  } catch (e) { toast(e.message); }
});
