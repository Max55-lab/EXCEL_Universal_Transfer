/*
 * Universal Importer — content script.
 * Radi isključivo na aktivnoj ciljnoj stranici. Koristi window.UIFiller
 * iz field-filler.js (uključen prije ovog scripta u manifestu).
 */

const wait = (ms) => new Promise(r => setTimeout(r, ms));

async function fillRow({ values = {}, autoSubmit = false, submitSelector = '', delayMs = 120,
  row_id = null, source_row = null } = {}) {
  if (!window.UIFiller) throw new Error('UIFiller nije učitan — osvježi stranicu.');

  const fields = window.UIFiller.scanFields();
  const filled = [];
  const failed = [];
  const previous = [];
  let lastProvenance = null;

  for (const [key, value] of Object.entries(values)) {
    if (value === null || value === undefined || value === '') continue;

    // 0) izravno po adresi ćelije (A2, B3, ...)
    let field = fields.find(f => f.cell_address
      && String(f.cell_address).toUpperCase() === String(key).toUpperCase());

    // 1) točno po imenu
    if (!field) field = fields.find(f => f.name === key || f.label?.toLowerCase().includes(key.toLowerCase()));

    // 2) fuzzy: slug podudarnost (npr. "first_name" <-> "First Name")
    if (!field) {
      const slug = s => String(s || '').toLowerCase().replace(/[^a-z0-9]+/g, '_').replace(/^_|_$/g, '');
      field = fields.find(f => slug(f.name) === slug(key) || slug(f.label) === slug(key));
    }

    if (!field) {
      failed.push({ field: key, error: 'polje nije pronađeno na stranici' });
      continue;
    }

    // Snimi prethodnu vrijednost za UNDO zadnjeg batcha (po selectoru).
    const prev = window.UIFiller.currentValue(field);
    if (prev.ok) previous.push({
      selector: field.selector,
      path: field.selector_path || null,
      value: prev.value,
      kind: field.kind,
      field: field.name,
    });

    const res = window.UIFiller.fill(field, value, { row_id, source_row, field: key });
    if (res.ok) {
      filled.push(res);
      if (res.provenance) lastProvenance = res.provenance;
    } else {
      failed.push({ field: key, error: res.error });
    }

    await wait(Math.max(0, Number(delayMs) || 0));
  }

  let submitted = false;
  if (autoSubmit) {
    const btn = submitSelector
      ? document.querySelector(submitSelector)
      : [...document.querySelectorAll('button, input[type=submit]')]
          .find(b => /pošalji|posalji|submit|save|spremi|snimi|add|dodaj/i.test(b.textContent || b.value || ''));
    if (btn) { btn.click(); submitted = true; }
  }

  return {
    ok: failed.length === 0,
    filled,
    failed,
    previous,
    last_provenance: lastProvenance,
    submitted,
    hint: failed.length ? failed.map(f => `${f.field}: ${f.error}`).join(' | ') : null,
  };
}

chrome.runtime.onMessage.addListener((msg, _sender, sendResponse) => {
  (async () => {
    try {
      if (msg.type === 'SCAN_FIELDS') {
        sendResponse({ ok: true, fields: window.UIFiller?.scanFields() || [] });
      } else if (msg.type === 'FILL_ROW') {
        sendResponse(await fillRow(msg));
      } else if (msg.type === 'RESTORE_VALUES') {
        const restored = (msg.values || []).map(v => window.UIFiller.restore(v));
        sendResponse({
          ok: restored.every(r => r.ok),
          restored: restored.filter(r => r.ok).length,
          failed: restored.filter(r => !r.ok).length,
        });
      } else {
        sendResponse({ ok: false, error: 'Nepoznata poruka content scriptu.' });
      }
    } catch (e) {
      sendResponse({ ok: false, error: e.message || String(e) });
    }
  })();
  return true;
});
