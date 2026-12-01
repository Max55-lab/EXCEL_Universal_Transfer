/*
 * Universal Importer — Firefox MV3 pozadinska skripta (event page).
 * Firefox koristi background.scripts i browser.* Promise API,
 * za razliku od Chrome service workera koji koristi chrome.* + sendResponse.
 * Backend je jedini izvor istine. Ekstenzija nikad ne drži API ključ,
 * samo kratkotrajni token i URL lokalnog/Laravel backenda.
 */

const DEFAULTS = { baseUrl: 'http://127.0.0.1:5000', token: '', jobId: '', targetId: '', limit: 10 };
const STATE_KEY = 'uiState';
const EMPTY_STATE = { undoStack: [], lastProvenance: null, lastScan: null, lastAiMap: null, lastBatch: null };
let memoryState = { ...EMPTY_STATE };

const getCfg = () => browser.storage.local.get(DEFAULTS);
const setCfg = (patch) => browser.storage.local.set(patch);

/* storage.session gdje je dostupno, inače lokalna pohrana */
async function sessionGet(key, fallback) {
  try {
    if (browser.storage.session) {
      const r = await browser.storage.session.get({ [key]: fallback });
      return r[key];
    }
  } catch { /* fallback */ }
  const r = await browser.storage.local.get({ [key]: fallback });
  return r[key];
}
async function sessionSet(patch) {
  try {
    if (browser.storage.session) { await browser.storage.session.set(patch); return; }
  } catch { /* fallback */ }
  await browser.storage.local.set(patch);
}
async function readState() {
  const stored = await sessionGet(STATE_KEY, null);
  if (stored && typeof stored === 'object') memoryState = { ...memoryState, ...stored };
  return memoryState;
}
async function writeState(patch) {
  memoryState = { ...memoryState, ...patch };
  await sessionSet({ [STATE_KEY]: memoryState });
}

async function api(path, { method = 'GET', body, auth = true } = {}) {
  const cfg = await getCfg();
  const headers = { 'Content-Type': 'application/json' };
  if (auth && cfg.token) headers['Authorization'] = `Bearer ${cfg.token}`;
  const res = await fetch(cfg.baseUrl.replace(/\/$/, '') + path, {
    method, headers, body: body === undefined ? undefined : JSON.stringify(body),
  });
  const data = await res.json().catch(() => ({}));
  if (!res.ok) throw new Error(data.error || `HTTP ${res.status}`);
  return data;
}

async function activeTab() {
  const [tab] = await browser.tabs.query({ active: true, currentWindow: true });
  if (!tab?.id) throw new Error('Nema aktivne kartice.');
  return tab;
}

async function sendToTab(tabId, message) {
  try {
    return await browser.tabs.sendMessage(tabId, message);
  } catch (e) {
    throw new Error('Content script nije dostupan — osvježi ciljnu stranicu. ' + (e.message || ''));
  }
}

/* ---------------------------- Poruke iz popupa / panela ---------------------------- */

async function handleMessage(msg) {
  switch (msg.type) {
    case 'PING': {
      const cfg = await getCfg();
      let health = null;
      try { health = await api('/api/health', { auth: false }); } catch { /* offline */ }
      const state = await readState();
      return { ok: true, cfg, health, state, provenance: state.lastProvenance };
    }
    case 'SAVE_CFG': {
      await setCfg(msg.patch || {});
      return { ok: true };
    }
    case 'ISSUE_TOKEN': {
      const data = await api('/api/extension/token', { method: 'POST', auth: false });
      await setCfg({ token: data.token, baseUrl: data.api_base || (await getCfg()).baseUrl });
      return { ok: true, token: data.token, expires_at: data.expires_at };
    }
    case 'SCAN_FIELDS': {
      const tab = await activeTab();
      const resp = await sendToTab(tab.id, { type: 'SCAN_FIELDS' });
      const fields = resp?.fields || [];
      await writeState({ lastScan: { count: fields.length, url: tab.url, at: Date.now() } });
      return { ok: true, fields, url: tab.url };
    }
    case 'SYNC_SCHEMA': {
      const cfg = await getCfg();
      const tab = await activeTab();
      const scanned = await sendToTab(tab.id, { type: 'SCAN_FIELDS' });
      if (!cfg.targetId) throw new Error('Unesi Target ID.');
      const data = await api(`/api/v1/extension/targets/${cfg.targetId}/schema`, {
        method: 'POST',
        body: { target_url: tab.url, fields: scanned?.fields || [] },
      });
      return { ok: true, synced: data.synced, count: scanned?.fields?.length || 0 };
    }
    case 'AI_MAP': {
      const cfg = await getCfg();
      if (!cfg.jobId) throw new Error('Unesi Job ID iz aplikacije.');
      const tab = await activeTab();
      const scanned = await sendToTab(tab.id, { type: 'SCAN_FIELDS' });
      const mapped = await api(`/api/v1/extension/jobs/${cfg.jobId}/map`, {
        method: 'POST',
        body: { fields: scanned?.fields || [], url: tab.url || '' },
      });
      const notes = (mapped.column_mapping || [])
        .map(m => `${m.excel_column} → ${m.target_field || '—'} (${m.action || ''})`)
        .slice(0, 12);
      await writeState({
        lastAiMap: {
          mapped_fields: mapped.mapped_fields || 0,
          source: mapped.source || 'DocumentAI',
          notes,
          at: Date.now(),
        },
      });
      return { ok: true, ...mapped, notes };
    }
    case 'RUN_BATCH': {
      const cfg = await getCfg();
      if (!cfg.jobId) throw new Error('Unesi Job ID iz aplikacije.');
      const tab = await activeTab();
      const batch = await api(`/api/v1/extension/jobs/${cfg.jobId}/next-batch?limit=${cfg.limit}`);
      const results = [];
      const undoMap = new Map();
      let lastProvenance = null;

      for (const row of batch.rows || []) {
        let result;
        try {
          result = await sendToTab(tab.id, {
            type: 'FILL_ROW',
            values: row.values || {},
            autoSubmit: !!msg.autoSubmit,
            submitSelector: msg.submitSelector || '',
            delayMs: Number(msg.delayMs || 120),
            row_id: row.row_id ?? null,
            source_row: row.source_row ?? null,
          });
        } catch (e) {
          result = { ok: false, error: e.message };
        }

        // Prva vrijednost po selectoru je ono što je vrijedilo prije batcha.
        for (const entry of result?.previous || []) {
          if (entry?.selector && !undoMap.has(entry.selector)) undoMap.set(entry.selector, entry);
        }
        if (result?.last_provenance) lastProvenance = result.last_provenance;

        await api(`/api/v1/extension/jobs/${cfg.jobId}/rows/${row.row_id}/result`, {
          method: 'POST',
          body: { success: !!result?.ok, error_message: result?.error || null },
        }).catch(() => {}); // javljanje rezultata ne smije zaustaviti ostatak batcha

        results.push({
          row_id: row.row_id,
          source_row: row.source_row,
          ok: !!result?.ok,
          detail: result?.error || (result?.filled || []).map(f => f.name).join(', '),
        });
      }

      const undoStack = [...undoMap.values()];
      const patch = { lastBatch: { results, count: results.length, at: Date.now() }, undoStack };
      if (lastProvenance) patch.lastProvenance = lastProvenance;
      await writeState(patch);
      return { ok: true, results, count: results.length,
        provenance: lastProvenance, undoCount: undoStack.length };
    }
    case 'UNDO_LAST_BATCH': {
      const state = await readState();
      const values = state.undoStack || [];
      if (!values.length) throw new Error('Nema zadnjeg batcha za poništiti.');
      const tab = await activeTab();
      const resp = await sendToTab(tab.id, { type: 'RESTORE_VALUES', values });
      await writeState({ undoStack: [] });
      return { ok: true, restored: resp?.restored ?? values.length, cleared: true };
    }
    case 'OPEN_SIDE_PANEL': {
      if (!browser.sidebarAction?.open) throw new Error('Bočna traka nije podržana u ovom pregledniku.');
      await browser.sidebarAction.open();
      return { ok: true };
    }
    default:
      return { ok: false, error: `Nepoznata poruka: ${msg.type}` };
  }
}

browser.runtime.onMessage.addListener((msg) =>
  handleMessage(msg).catch(e => ({ ok: false, error: e.message || String(e) }))
);
