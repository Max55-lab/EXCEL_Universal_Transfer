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

function renderState(r) {
  const c = r.cfg || {};
  const st = r.state || {};
  $('baseUrl').textContent = c.baseUrl || '—';
  $('tokenStatus').textContent = c.token ? 'Aktivan' : 'Nema tokena';
  $('tokenStatus').className = c.token ? 'ok' : 'err';
  $('jobId').textContent = c.jobId || '—';
  $('targetId').textContent = c.targetId || '—';
  $('scanCount').textContent = st.lastScan ? `${st.lastScan.count} polja` : '—';

  const map = st.lastAiMap;
  $('aiNotes').textContent = map
    ? (map.notes?.length ? map.notes.join('\n') : `${map.mapped_fields || 0} polja · ${map.source || ''}`)
    : 'Nema AI mape.';

  const batch = st.lastBatch;
  if (batch?.results?.length) {
    $('batchResults').className = 'box';
    $('batchResults').innerHTML = batch.results.map(x =>
      `<div class="${x.ok ? 'ok' : 'err'}">Red ${esc(x.source_row ?? '—')}: ${x.ok ? '✓' : '✗'} ${esc(x.detail || '')}</div>`
    ).join('');
  } else {
    $('batchResults').className = 'box muted';
    $('batchResults').textContent = 'Nema rezultata.';
  }
  updateProvenance(r.provenance || st.lastProvenance);
}

async function refresh() {
  const r = await send({ type: 'PING' });
  if (!r?.ok) { status('Greška: ' + (r?.error || 'nepoznato'), 'err'); return false; }
  status('Backend OK', 'ok');
  renderState(r);
  return true;
}

$('btnPing').addEventListener('click', async () => {
  if (await refresh()) log('PING OK.', 'ok');
});

$('btnScan').addEventListener('click', async () => {
  const r = await send({ type: 'SCAN_FIELDS' });
  log(r.ok ? `Skenirano ${r.fields.length} polja.` : r.error, r.ok ? 'ok' : 'err');
  await refresh();
});

$('btnMap').addEventListener('click', async () => {
  $('btnMap').disabled = true;
  const r = await send({ type: 'AI_MAP' });
  $('btnMap').disabled = false;
  log(!r.ok ? r.error : `AI mapirao ${r.mapped_fields || 0} polja · ${r.source || 'DocumentAI'}`, r.ok ? 'ok' : 'err');
  await refresh();
});

$('btnRun').addEventListener('click', async () => {
  $('btnRun').disabled = true;
  const r = await send({ type: 'RUN_BATCH', autoSubmit: false, submitSelector: '', delayMs: 120 });
  $('btnRun').disabled = false;
  if (!r.ok) log(r.error, 'err');
  else {
    (r.results || []).forEach(x => log(`Red ${x.source_row}: ${x.ok ? '✓' : '✗'} ${x.detail || ''}`, x.ok ? 'ok' : 'err'));
    log(`Gotovo: ${r.count} redaka.`, 'ok');
  }
  await refresh();
});

$('btnUndo').addEventListener('click', async () => {
  const r = await send({ type: 'UNDO_LAST_BATCH' });
  log(r.ok ? `Poništeno ${r.restored} polja.` : r.error, r.ok ? 'ok' : 'err');
  await refresh();
});

refresh().catch(e => status(e.message, 'err'));
