const $ = (id) => document.getElementById(id);
const esc = (v) => String(v ?? '').replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
const send = (msg) => new Promise(res => chrome.runtime.sendMessage(msg, res));

function status(text, kind = '') {
  const el = $('status'); el.textContent = text; el.className = 'status ' + kind;
}
function log(text, kind = '') {
  const el = $('log');
  el.insertAdjacentHTML('afterbegin', `<div class="${kind}">${esc(text)}</div>`);
}
function updateProvenance(p) {
  const el = $('provenance');
  if (!p || (!p.field && !p.row_id)) {
    el.textContent = 'Nema zadnjeg upisa.';
    el.className = 'provenance muted';
    return;
  }
  el.textContent = `Zadnji upis: ${p.field || '—'} · red ${p.source_row ?? p.row_id ?? '—'}`;
  el.className = 'provenance';
}

async function saveCfg() {
  await send({ type: 'SAVE_CFG', patch: {
    baseUrl: $('baseUrl').value.trim() || 'http://127.0.0.1:5000',
    token: $('token').value.trim(),
    targetId: $('targetId').value.trim(),
    jobId: $('jobId').value.trim(),
    limit: Number($('limit').value || 10),
  }});
}

async function init() {
  const r = await send({ type: 'PING' });
  if (!r?.ok) return status('Backend nedostupan: ' + (r?.error || 'nepoznato'), 'err');
  const c = r.cfg || {};
  $('baseUrl').value = c.baseUrl || '';
  $('token').value = c.token || '';
  $('targetId').value = c.targetId || '';
  $('jobId').value = c.jobId || '';
  $('limit').value = c.limit || 10;
  const ai = r.health?.checks?.find(x => x.name === 'AI servis');
  status(`Backend OK · ${ai?.detail || 'AI: lokalni'}`, 'ok');
  updateProvenance(r.provenance || r.state?.lastProvenance);
}

$('btnPing').addEventListener('click', async () => {
  await saveCfg();
  const r = await send({ type: 'PING' });
  status(r.ok ? 'Backend OK' : 'Greška: ' + r.error, r.ok ? 'ok' : 'err');
});

$('btnIssue').addEventListener('click', async () => {
  await saveCfg();
  const r = await send({ type: 'ISSUE_TOKEN' });
  if (r.ok) { $('token').value = r.token; status(`Token aktivan do ${r.expires_at?.slice(11,16)}`, 'ok'); log('Token dohvaćen.', 'ok'); }
  else { status(r.error, 'err'); log(r.error, 'err'); }
});

$('btnScan').addEventListener('click', async () => {
  const r = await send({ type: 'SCAN_FIELDS' });
  if (!r.ok) return log(r.error, 'err');
  $('fields').className = 'fields';
  $('fields').innerHTML = r.fields.length
    ? r.fields.map(f => `<div class="field-item">${esc(f.name)} <span class="muted">[${esc(f.type)}] ${esc(f.label).slice(0,40)}</span></div>`).join('')
    : '<div class="muted">Nema polja na ovoj stranici.</div>';
  log(`Skenirano ${r.fields.length} polja.`, 'ok');
});

$('btnSync').addEventListener('click', async () => {
  await saveCfg();
  const r = await send({ type: 'SYNC_SCHEMA' });
  log(r.ok ? `Shema poslana (${r.count} polja).` : r.error, r.ok ? 'ok' : 'err');
});

$('btnMap').addEventListener('click', async () => {
  await saveCfg();
  $('btnMap').disabled = true; $('btnMap').textContent = 'AI mapiram…';
  const r = await send({ type: 'AI_MAP' });
  $('btnMap').disabled = false; $('btnMap').textContent = 'AI mapiraj stranicu';
  if (!r.ok) return log(r.error, 'err');
  log(`AI mapirao ${r.mapped_fields} polja · model: ${r.source || 'DocumentAI'}`, 'ok');
  (r.column_mapping || []).slice(0, 12).forEach(m =>
    log(`${m.excel_column} → ${m.target_field || '—'} (${m.action})`));
});

$('btnRun').addEventListener('click', async () => {
  await saveCfg();
  await send({ type: 'SAVE_CFG', patch: { limit: Number($('limit').value || 10) } });
  $('btnRun').disabled = true; $('btnRun').textContent = 'Upis u tijeku…';
  const r = await send({
    type: 'RUN_BATCH',
    autoSubmit: $('autoSubmit').checked,
    submitSelector: $('submitSelector').value.trim(),
    delayMs: 120,
  });
  $('btnRun').disabled = false; $('btnRun').textContent = 'Pokreni upis redaka';
  if (!r.ok) return log(r.error, 'err');
  (r.results || []).forEach(x => log(`Red ${x.source_row}: ${x.ok ? '✓' : '✗'} ${x.detail || ''}`, x.ok ? 'ok' : 'err'));
  log(`Gotovo: ${r.count} redaka.`, 'ok');
  if (r.provenance) updateProvenance(r.provenance);
});

$('btnUndo').addEventListener('click', async () => {
  const r = await send({ type: 'UNDO_LAST_BATCH' });
  log(r.ok ? `Poništeno ${r.restored} polja.` : r.error, r.ok ? 'ok' : 'err');
});

$('btnSidePanel').addEventListener('click', async () => {
  try {
    if (chrome.sidePanel?.open) {
      const win = await chrome.windows.getCurrent();
      await chrome.sidePanel.open({ windowId: win.id });
      log('Bočni panel otvoren.', 'ok');
      return;
    }
  } catch (e) { log('Izravno otvaranje nije uspjelo: ' + e.message, 'err'); }
  const r = await send({ type: 'OPEN_SIDE_PANEL' });
  log(r.ok ? 'Bočni panel otvoren.' : ('Bočni panel: ' + r.error), r.ok ? 'ok' : 'err');
});

init().catch(e => status(e.message, 'err'));
