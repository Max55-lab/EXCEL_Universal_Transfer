/* Sigurno skeniranje i popunjavanje polja na bilo kojoj web stranici.
   Podržava input/select/textarea, contenteditable i tablične ćelije
   (role=gridcell / role=cell), uključujući Google Sheets.
   Rekurzivno skenira otvorene shadow rootove i same-origin iframeove. */
(function () {
  let serial = 0;

  const FIELD_SELECTOR = 'input, select, textarea, [contenteditable="true"], [role="textbox"], [role="gridcell"], [role="cell"], table th';
  const PATH_SEP = ' :: ';

  function fire(el, type) {
    el.dispatchEvent(new Event(type, { bubbles: true }));
    el.dispatchEvent(new Event(type, { bubbles: true, composed: true }));
  }

  function custom(el, type, detail) {
    el.dispatchEvent(new CustomEvent(type, { bubbles: true, composed: true, detail }));
  }

  function press(el, key) {
    el.dispatchEvent(new KeyboardEvent('keydown', { key, keyCode: 13, bubbles: true, composed: true }));
    el.dispatchEvent(new KeyboardEvent('keyup', { key, keyCode: 13, bubbles: true, composed: true }));
  }

  function uniqueSelector(el) {
    if (el.id) return `#${CSS.escape(el.id)}`;
    const name = el.getAttribute('name');
    if (name) return `[name="${CSS.escape(name)}"]`;
    let id = el.getAttribute('data-ui-filler-id');
    if (!id) {
      id = `ui-filler-${++serial}`;
      el.setAttribute('data-ui-filler-id', id);
    }
    return `[data-ui-filler-id="${id}"]`;
  }

  /* Putanja od vršnog dokumenta do elementa. Markeri "iframe:" i "shadow:"
     omogućuju da isti selector pronađe polje i pri upisu, ne samo pri skenu. */
  function pathParts(el) {
    const chain = [];
    let node = el;
    while (node && node.nodeType === 1) {
      const root = node.getRootNode ? node.getRootNode() : document;
      if (root.nodeType === 11 && root.host) {
        chain.push({ kind: 'node', selector: uniqueSelector(node) });
        chain.push({ kind: 'shadow', selector: uniqueSelector(root.host) });
        node = root.host;
        continue;
      }
      if (root.nodeType === 9 && root !== document) {
        const frame = root.defaultView && root.defaultView.frameElement;
        if (frame) {
          chain.push({ kind: 'node', selector: uniqueSelector(node) });
          chain.push({ kind: 'iframe', selector: uniqueSelector(frame) });
          node = frame;
          continue;
        }
      }
      chain.push({ kind: 'node', selector: uniqueSelector(node) });
      break;
    }
    return chain.reverse();
  }

  function encodePath(path) {
    return path.map(p => p.kind === 'node' ? p.selector : `${p.kind}:${p.selector}`).join(PATH_SEP);
  }

  function decodeSelector(selector, path) {
    if (Array.isArray(path) && path.length) return path;
    if (!selector) return [];
    return String(selector).split(PATH_SEP).filter(Boolean).map(part => {
      if (part.startsWith('iframe:')) return { kind: 'iframe', selector: part.slice(7) };
      if (part.startsWith('shadow:')) return { kind: 'shadow', selector: part.slice(7) };
      return { kind: 'node', selector: part };
    });
  }

  /* Radimo kroz document -> iframe -> shadow root. Uzastopni koraci
     razgraničeni su markerima; duplikati (isti DOM čvor) se uklanjaju. */
  function resolveAll(selector, path) {
    const parts = decodeSelector(selector, path);
    if (!parts.length) return [];
    let scopes = [{ root: document }];
    for (const part of parts) {
      const next = [];
      for (const scope of scopes) {
        let matches = [];
        try { matches = [...scope.root.querySelectorAll(part.selector)]; } catch { continue; }
        if (part.kind === 'iframe' || part.kind === 'shadow') {
          for (const host of matches) {
            let inner = null;
            try {
              inner = part.kind === 'iframe'
                ? (host.contentDocument || (host.contentWindow && host.contentWindow.document))
                : host.shadowRoot;
            } catch { /* cross-origin iframe — preskoči */ }
            if (inner) next.push({ root: inner });
          }
        } else {
          for (const el of matches) next.push({ root: scope.root, el });
        }
      }
      scopes = next;
      if (!scopes.length) break;
    }
    return [...new Set(scopes.map(s => s.el).filter(Boolean))];
  }

  function resolve(field) {
    let els = resolveAll(field.selector, field.selector_path);
    if (!els.length && field.name) {
      els = resolveAll(`[name="${CSS.escape(field.name)}"]`);
      if (!els.length) els = resolveAll(`#${CSS.escape(field.name)}`);
    }
    return els[0] || null;
  }

  function setNative(el, value) {
    const tag = el.tagName;
    const proto = tag === 'SELECT' ? HTMLSelectElement.prototype
      : tag === 'TEXTAREA' ? HTMLTextAreaElement.prototype
      : HTMLInputElement.prototype;
    const setter = Object.getOwnPropertyDescriptor(proto, 'value')?.set;
    setter?.call(el, String(value ?? ''));
  }

  function excelCol(n) {
    let s = '';
    n = Math.max(1, Number(n) || 1);
    while (n > 0) {
      n--;
      s = String.fromCharCode(65 + (n % 26)) + s;
      n = Math.floor(n / 26);
    }
    return s;
  }

  /* Google Sheets-like adresa ćelije: A2, B3, ... */
  function cellAddress(el, index) {
    const role = el.getAttribute('role');
    const isCell = ['gridcell', 'cell'].includes(role) || el.tagName === 'TD' || el.tagName === 'TH';
    if (!isCell) return null;

    const labeled = `${el.getAttribute('aria-label') || ''} ${el.getAttribute('title') || ''} ${el.id || ''}`;
    const direct = labeled.match(/\b([A-Z]{1,3})([1-9]\d*)\b/i);
    if (direct) return direct[1].toUpperCase() + direct[2];

    let row = parseInt(el.getAttribute('aria-rowindex'), 10);
    let col = parseInt(el.getAttribute('aria-colindex'), 10);
    const rowEl = el.closest('[role="row"], tr');
    if (!row && rowEl) row = parseInt(rowEl.getAttribute('aria-rowindex'), 10);
    if (!col && rowEl) {
      const cells = [...rowEl.children].filter(c =>
        c.tagName === 'TD' || c.tagName === 'TH' || ['gridcell', 'cell'].includes(c.getAttribute('role')));
      col = cells.indexOf(el) + 1;
    }
    if (!row && rowEl && rowEl.parentElement) {
      const rows = [...rowEl.parentElement.children].filter(c =>
        c.tagName === 'TR' || c.getAttribute('role') === 'row');
      row = rows.indexOf(rowEl) + 1;
    }
    return `${excelCol(col || (index + 1))}${row || 1}`;
  }

  function mark(el, prov) {
    const data = {
      row_id: prov.row_id ?? null,
      source_row: prov.source_row ?? null,
      field: prov.field ?? null,
    };
    el.setAttribute('data-ui-source', JSON.stringify(data));
    custom(el, 'ui-filled', { ...data, selector: uniqueSelector(el) });
  }

  function fill(field, value, provenance = {}) {
    const el = resolve(field);
    if (!el) return { ok: false, error: `Polje nije pronađeno: ${field.name}` };

    const prov = {
      row_id: provenance.row_id ?? null,
      source_row: provenance.source_row ?? null,
      field: provenance.field || field.name || null,
    };
    const grid = field.kind === 'gridcell' || el.getAttribute('role') === 'gridcell' || el.getAttribute('role') === 'cell';

    if (grid) {
      // Google Sheets i slične tablice otvaraju ćeliju dvostrukim klikom.
      el.dispatchEvent(new MouseEvent('dblclick', { bubbles: true, cancelable: true }));
      const active = document.activeElement && el.contains(document.activeElement) ? document.activeElement : el;
      if (active.isContentEditable) active.textContent = String(value ?? '');
      else if ('value' in active) setNative(active, value);
      else el.textContent = String(value ?? '');
      fire(active, 'input');
      fire(active, 'change');
      press(active, 'Enter'); // potvrda ćelije
      mark(el, prov);
      if (active !== el) mark(active, prov);
      return { ok: true, tag: el.tagName, name: field.name, kind: 'gridcell',
        cell_address: field.cell_address || null, provenance: prov };
    }

    if (el.isContentEditable) {
      el.textContent = String(value ?? '');
    } else {
      setNative(el, value);
    }
    fire(el, 'input');
    fire(el, 'change');
    if (el.tagName === 'SELECT' && el.value !== String(value)) {
      return { ok: false, error: `Opcija "${value}" nije dostupna u ${field.name}` };
    }
    mark(el, prov);
    return { ok: true, tag: el.tagName, name: field.name, kind: field.kind || 'field',
      cell_address: field.cell_address || null, provenance: prov };
  }

  function currentValue(field) {
    const el = resolve(field);
    if (!el) return { ok: false, error: `Polje nije pronađeno: ${field.name}` };
    const value = (el.tagName === 'SELECT' || 'value' in el)
      ? String(el.value ?? '')
      : (el.textContent || '');
    return {
      ok: true,
      value,
      selector: field.selector,
      path: field.selector_path || null,
      kind: field.kind || 'field',
      field: field.name,
    };
  }

  function restore(entry) {
    const els = resolveAll(entry.selector, entry.path || entry.selector_path);
    for (const el of els) {
      if (entry.kind === 'gridcell' || el.isContentEditable) el.textContent = String(entry.value ?? '');
      else setNative(el, entry.value ?? '');
      fire(el, 'input');
      fire(el, 'change');
      el.removeAttribute('data-ui-source');
      custom(el, 'ui-undone', { field: entry.field || null });
    }
    return { ok: els.length > 0, count: els.length, selector: entry.selector };
  }

  function scanFields() {
    const fields = [];
    const seen = new Set();
    const visitedRoots = new Set();
    const queue = [document];

    while (queue.length) {
      const root = queue.shift();
      if (!root || visitedRoots.has(root)) continue;
      visitedRoots.add(root);

      let all = [];
      try { all = [...root.querySelectorAll('*')]; } catch { continue; }

      // Otkrij ugniježđene korijene (shadow DOM + same-origin iframe).
      for (const el of all) {
        if (el.shadowRoot) queue.push(el.shadowRoot);
        if (el.tagName === 'IFRAME') {
          try {
            const inner = el.contentDocument || (el.contentWindow && el.contentWindow.document);
            if (inner && !visitedRoots.has(inner)) queue.push(inner);
          } catch { /* cross-origin iframe — preskoči */ }
        }
      }

      for (const el of all) {
        if (!el.matches(FIELD_SELECTOR) || seen.has(el)) continue;
        seen.add(el);

        const label = el.getAttribute('aria-label')
          || el.closest('label')?.textContent?.trim()
          || el.getAttribute('placeholder')
          || el.textContent?.trim()
          || '';
        const grid = ['gridcell', 'cell'].includes(el.getAttribute('role')) || el.tagName === 'TD';
        const rawName = el.getAttribute('name') || el.id || label.replace(/\s+/g, '_').toLowerCase()
          || `polje_${fields.length + 1}`;
        const address = cellAddress(el, fields.length);
        const path = pathParts(el);

        fields.push({
          label: label.slice(0, 160),
          name: grid ? (address || rawName) : rawName,
          cell_address: address,
          type: el.tagName.toLowerCase(),
          input_type: el.getAttribute('type') || '',
          selector: encodePath(path),
          selector_path: path,
          required: el.required || el.getAttribute('aria-required') === 'true',
          options: el.tagName === 'SELECT' ? [...el.options].map(o => o.value || o.textContent.trim()) : [],
          kind: grid ? 'gridcell' : 'field',
        });
      }
    }
    return fields;
  }

  window.UIFiller = { fill, scanFields, uniqueSelector, currentValue, restore, resolveAll, cellAddress };
})();
