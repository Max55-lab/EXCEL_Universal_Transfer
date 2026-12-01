/*
 * Universal Importer — service worker (MV3).
 * Backend je jedini izvor istine. Ekstenzija nikad ne drži API ključ,
 * samo kratkotrajni token i URL lokalnog/Laravel backenda.
 */

const DEFAULTS = { baseUrl: 'http://127.0.0.1:5000', token: '', jobId: '', targetId: '', limit: 10 };
const STATE_KEY = 'uiState';
const EMPTY_STATE = { undoStack: [], lastProvenance: null, lastScan: null, lastAiMap: null, lastBatch: null };
let memoryState = { ...EMPTY_STATE };

const getCfg = () => new Promise(res => chrome.storage.local.get(DEFAULTS, res));
const setCfg = (patch) => new Promise(res => chrome.storage.local.set(patch, res));

/* storage.session gdje je dostupno, inače lokalna pohrana */
function sessionGet(key, fallback) {
  return new Promise(resolve => {
    try {
      if (chrome.storage.session) {
        chrome.storage.session.get({ [key]: fallback }, (r) => resolve(r[key]));
        return;
      }
    } catch { /* fallback */ }
    chrome.storage.local.get({ [key]: fallback }, (r) => resolve(r[key]));
  });
}
function sessionSet(patch) {
  return new Promise(resolve => {
    try {
      if (chrome.storage.session) { chrome.storage.session.set(patch, () => resolve()); return; }
    } catch { /* fallback */ }
    chrome.storage.local.set(patch, () => resolve());
  });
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
  const [tab] = await chrome.tabs.query({ active: true, currentWindow: true });
  if (!tab?.id) throw new Error('Nema aktivne kartice.');
  return tab;
}

async function sendToTab(tabId, message) {
  return new Promise((resolve, reject) => {
    chrome.tabs.sendMessage(tabId, message, (resp) => {
      if (chrome.runtime.lastError) return reject(new Error(chrome.runtime.lastError.message));
      resolve(resp);
    });
  });
}

/* ---------------------------- Poruke iz popupa / panela ---------------------------- */

chrome.runtime.onMessage.addListener((msg, _sender, sendResponse) => {
  (async () => {
    try {
      switch (msg.type) {
        case 'PING': {
          const cfg = await getCfg();
          let health = null;
          try { health = await api('/api/health', { auth: false }); } catch { /* offline */ }
          const state = await readState();
          sendResponse({ ok: true, cfg, health, state, provenance: state.lastProvenance });
          break;
        }
        case 'SAVE_CFG': {
          await setCfg(msg.patch || {});
          sendResponse({ ok: true });
          break;
        }
        case 'ISSUE_TOKEN': {
          const data = await api('/api/extension/token', { method: 'POST', auth: false });
          await setCfg({ token: data.token, baseUrl: data.api_base || (await getCfg()).baseUrl });
          sendResponse({ ok: true, token: data.token, expires_at: data.expires_at });
          break;
        }
        case 'SCAN_FIELDS': {
          const tab = await activeTab();
          const resp = await sendToTab(tab.id, { type: 'SCAN_FIELDS' });
          const fields = resp?.fields || [];
          await writeState({ lastScan: { count: fields.length, url: tab.url, at: Date.now() } });
          sendResponse({ ok: true, fields, url: tab.url });
          break;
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
          sendResponse({ ok: true, synced: data.synced, count: scanned?.fields?.length || 0 });
          break;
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
          sendResponse({ ok: true, ...mapped, notes });
          break;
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
          sendResponse({ ok: true, results, count: results.length,
            provenance: lastProvenance, undoCount: undoStack.length });
          break;
        }
        case 'UNDO_LAST_BATCH': {
          const state = await readState();
          const values = state.undoStack || [];
          if (!values.length) throw new Error('Nema zadnjeg batcha za poništiti.');
          const tab = await activeTab();
          const resp = await sendToTab(tab.id, { type: 'RESTORE_VALUES', values });
          await writeState({ undoStack: [] });
          sendResponse({ ok: true, restored: resp?.restored ?? values.length, cleared: true });
          break;
        }
        case 'OPEN_SIDE_PANEL': {
          const tab = await activeTab();
          if (chrome.sidePanel?.setOptions) {
            await chrome.sidePanel.setOptions({ tabId: tab.id, enabled: true, path: 'panel/panel.html' });
          }
          if (!chrome.sidePanel?.open) throw new Error('Side panel nije podržan u ovom pregledniku.');
          await chrome.sidePanel.open({ tabId: tab.id });
          sendResponse({ ok: true });
          break;
        }
        default:
          sendResponse({ ok: false, error: `Nepoznata poruka: ${msg.type}` });
      }
    } catch (e) {
      sendResponse({ ok: false, error: e.message || String(e) });
    }
  })();
  return true; // asinkroni sendResponse
});
