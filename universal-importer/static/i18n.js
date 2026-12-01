/* Universal Importer — HR/EN rječnik.
 *
 * apply('hr'|'en') prevodi elemente prema njihovom id-u. Tekstovi koji se
 * dinamički generiraju u app.js koriste t(key) s istim ključevima.
 * Jezik se sprema u localStorage i primjenjuje pri učitavanju stranice.
 */
(function (global) {
  'use strict';

  const TEXT = {
    hr: {
      btnDashboard: 'Nadzorna ploča',
      btnHealth: 'Provjeri sustav',
      demoLink: 'Demo ciljna forma ↗',
      step1: 'Izvor i cilj',
      step2: 'AI pregled i pravila',
      step3: 'Upis i izvještaj',
      btnIngest: 'Ulazni konektori',
      btnPaste: 'Zalijepi iz Excela',
      btnAnalyze: 'Pokreni AI mapiranje →',
      btnRuleBuilder: 'Otvori uređivač pravila',
      btnApplyRecipe: 'Primijeni recept',
      btnSaveRecipe: 'Spremi recept iz posla',
      btnApproveAll: 'Odobri odabrane',
      btnSkipSelected: 'Preskoči odabrane',
      btnSaveEdits: 'Spremi izmjene',
      btnApplyMapping: 'Primijeni mapiranje',
      btnGoExecute: 'Prelazak na upis →',
      btnExecute: 'Upiši u cilj',
      btnDryRun: 'Suho pokretanje',
      btnUndo: 'Poništi zadnji upis',
      btnReplay: 'Ponovi posao',
      btnVerifyAudit: 'Provjeri revizijski lanac',
      btnPrintReport: 'Izvještaj / PDF',
      btnBack1: '← Natrag',
      btnBack2: '← Natrag na pregled',
      btnResetDemo: 'Očisti demo cilj',
      btnClosePaste: '✕',
      btnCloseRules: '✕',
      btnCloseDashboard: '✕',
      btnPasteApply: 'Koristi kao izvor',
      btnAddFieldRule: 'Dodaj pravilo za polje',
      btnAddCrossRule: 'Dodaj cross-rule',
      btnSaveRules: 'Spremi pravila',
      pasteTitle: 'Zalijepi tablicu iz Excela',
      rulesTitle: 'Uređivač pravila',
      dashboardTitle: 'Nadzorna ploča',
      searchHint: 'Pretraži poslove, retke, recepte…',
      rowSearchHint: 'Pretraži retke ovog uvoza…',
      noResults: 'Nema rezultata.',
      loading: 'Učitavam…',
    },
    en: {
      btnDashboard: 'Dashboard',
      btnHealth: 'System check',
      demoLink: 'Demo target form ↗',
      step1: 'Source and target',
      step2: 'AI review and rules',
      step3: 'Write and report',
      btnIngest: 'Ingest connectors',
      btnPaste: 'Paste from Excel',
      btnAnalyze: 'Run AI mapping →',
      btnRuleBuilder: 'Open rule builder',
      btnApplyRecipe: 'Apply recipe',
      btnSaveRecipe: 'Save recipe from job',
      btnApproveAll: 'Approve selected',
      btnSkipSelected: 'Skip selected',
      btnSaveEdits: 'Save edits',
      btnApplyMapping: 'Apply mapping',
      btnGoExecute: 'Continue to write →',
      btnExecute: 'Write to target',
      btnDryRun: 'Dry run',
      btnUndo: 'Undo last write',
      btnReplay: 'Replay job',
      btnVerifyAudit: 'Verify audit chain',
      btnPrintReport: 'Report / PDF',
      btnBack1: '← Back',
      btnBack2: '← Back to review',
      btnResetDemo: 'Clear demo target',
      btnClosePaste: '✕',
      btnCloseRules: '✕',
      btnCloseDashboard: '✕',
      btnPasteApply: 'Use as source',
      btnAddFieldRule: 'Add field rule',
      btnAddCrossRule: 'Add cross rule',
      btnSaveRules: 'Save rules',
      pasteTitle: 'Paste a table from Excel',
      rulesTitle: 'Rule builder',
      dashboardTitle: 'Dashboard',
      searchHint: 'Search jobs, rows, recipes…',
      rowSearchHint: 'Search rows in this import…',
      noResults: 'No results.',
      loading: 'Loading…',
    },
  };

  const PLACEHOLDERS = {
    hr: { globalSearch: 'Pretraži poslove, retke, recepte…', rowSearch: 'Pretraži retke ovog uvoza…' },
    en: { globalSearch: 'Search jobs, rows, recipes…', rowSearch: 'Search rows in this import…' },
  };

  function current() {
    try { return localStorage.getItem('ui_lang') || 'hr'; } catch { return 'hr'; }
  }

  function t(key, lang) {
    const active = lang || current();
    return (TEXT[active] || {})[key] ?? (TEXT.hr[key] ?? key);
  }

  function apply(lang) {
    const active = lang || current();
    const words = TEXT[active] || TEXT.hr;
    for (const [id, value] of Object.entries(words)) {
      const el = document.getElementById(id);
      if (!el || el.dataset.i18nSkip === '1') continue;
      el.textContent = value;
    }
    for (const [id, value] of Object.entries(PLACEHOLDERS[active] || PLACEHOLDERS.hr)) {
      const el = document.getElementById(id);
      if (el) el.placeholder = value;
    }
    document.documentElement.lang = active;
    try { localStorage.setItem('ui_lang', active); } catch { /* private mode */ }
  }

  global.UI_I18N = { t, apply, current, languages: ['hr', 'en'], text: TEXT };
})(window);
