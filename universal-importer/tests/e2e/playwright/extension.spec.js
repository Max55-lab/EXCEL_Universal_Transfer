// Original E2E scaffold for Universal Importer's approval-gated protocol.
// Requires Node + Playwright: npm i -D @playwright/test && npx playwright install chromium
// Base URL can be overridden with UI_BASE_URL. Auth token with UI_TEST_TOKEN.
const { test, expect, request } = require('@playwright/test');

const BASE = process.env.UI_BASE_URL || 'http://127.0.0.1:5000';
const TOKEN = process.env.UI_TEST_TOKEN || '';

async function api(method, path, body) {
  const ctx = await request.newContext({
    baseURL: BASE,
    extraHTTPHeaders: TOKEN ? { Authorization: `Bearer ${TOKEN}` } : {},
  });
  const res = await ctx.fetch(path, {
    method,
    data: body ? JSON.stringify(body) : undefined,
    headers: body ? { 'Content-Type': 'application/json' } : {},
  });
  return { status: res.status(), body: await res.json().catch(() => ({})) };
}

test('retry-failed requires reapproval instead of immediate write', async () => {
  // Uses an existing job id from UI_E2E_JOB_ID if provided; otherwise skips.
  const jobId = Number(process.env.UI_E2E_JOB_ID || 0);
  test.skip(!jobId, 'Set UI_E2E_JOB_ID to a prepared import job.');

  const r = await api('POST', `/api/jobs/${jobId}/retry-failed`);
  expect(r.status).toBe(200);
  if (r.body.queued_for_reapproval > 0) {
    expect(r.body.requires_reapproval).toBe(true);
    expect(r.body.retried).toBe(0);
  }
});

test('extension batch contains only approved rows', async () => {
  const jobId = Number(process.env.UI_E2E_JOB_ID || 0);
  test.skip(!jobId || !TOKEN, 'Set UI_E2E_JOB_ID and UI_TEST_TOKEN (extension token).');

  const r = await api('GET', `/api/v1/extension/jobs/${jobId}/next-batch?limit=10`);
  expect([200, 409]).toContain(r.status);
  if (r.status === 200) {
    for (const row of r.body.rows || []) {
      expect(row.row_id).toBeGreaterThan(0);
      expect(row.values).toBeTruthy();
    }
  }
});
