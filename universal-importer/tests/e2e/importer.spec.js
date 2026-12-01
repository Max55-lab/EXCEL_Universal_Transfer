const { test, expect } = require('@playwright/test');

// End-to-end coverage of the human-in-the-loop flow in the real browser:
// sample -> AI analyze -> review/approve -> dry run -> execute -> report + audit.
// Selectors use the stable element IDs declared in templates/index.html.

test('complete import flow: sample, analyze, approve, dry-run, execute, report, audit', async ({ page, request }) => {
  test.setTimeout(180 * 1000);

  await page.goto('/');
  await expect(page.locator('#btnSample')).toBeVisible();
  // Wait until /api/config has populated the target and template selects.
  await expect.poll(async () => page.locator('#targetSelect option').count()).toBeGreaterThan(0);
  await expect.poll(async () => page.locator('#templateSelect option').count()).toBeGreaterThan(0);

  // Step 1: load the built-in sample instead of uploading a file.
  await page.locator('#btnSample').click();
  await expect(page.locator('#fileName')).toContainText('primjer');

  // Step 1 -> 2: AI mapping.
  await page.locator('#btnAnalyze').click();
  await expect(page.locator('#view2')).toBeVisible();
  await expect.poll(async () => page.locator('#reviewBody tr').count()).toBeGreaterThan(0);

  const footer = await page.locator('#footerJob').textContent();
  const jobId = Number((footer || '').match(/#(\d+)/)?.[1]);
  expect(Number.isInteger(jobId) && jobId > 0).toBeTruthy();

  // Step 2: review rows (filters + header checkbox), then approve everything.
  await page.locator('.filter[data-filter="review"]').click();
  await expect(page.locator('#reviewBody')).toBeVisible();
  await page.locator('.filter[data-filter="all"]').click();
  const firstRow = page.locator('#reviewBody tr').first();
  await expect(firstRow).toBeVisible();
  await expect(firstRow.locator('td')).toHaveCount(7);
  await page.locator('#checkAll').check();
  await page.locator('#checkAll').uncheck();

  await page.locator('#btnApproveAll').click();
  await expect.poll(async () =>
    page.locator('#reviewBody tr').filter({ hasText: 'Odobreno' }).count(),
  ).toBeGreaterThan(0);

  // Step 2 -> 3: confirm and move to execution.
  await page.locator('#btnGoExecute').click();
  await expect(page.locator('#view3')).toBeVisible();

  // Step 3: dry run must report a plan without writing anything.
  await page.locator('#btnDryRun').click();
  await expect(page.locator('#execExtra')).toBeVisible();
  await expect(page.locator('#execExtra')).toContainText('Simulacija');

  // Step 3: real execution (default demo_form target completes synchronously
  // in the background worker; the UI polls until the status is "completed").
  await page.locator('#btnExecute').click();
  await expect(page.locator('#execStatus')).toHaveText('completed', { timeout: 90 * 1000 });
  // The placeholder row also counts as a <tr>, so check its text instead.
  await expect.poll(async () => (await page.locator('#demoStateBody').textContent()) || '')
    .not.toContain('Nema upisa');
  const demoState = await request.get('/api/demo/form-state');
  expect(demoState.ok()).toBeTruthy();
  expect((await demoState.json()).values.length).toBeGreaterThan(0);

  // Step 3: full report opens in a new tab and shows the executed rows.
  const [reportPage] = await Promise.all([
    page.waitForEvent('popup'),
    page.locator('#btnFullReport').click(),
  ]);
  await reportPage.waitForLoadState('domcontentloaded');
  await expect(reportPage).toHaveURL(/\/report\/\d+/);
  await expect(reportPage.locator('h1')).toContainText('Uvoz je završen');
  await expect(reportPage.locator('table.results tbody tr').first()).toBeVisible();
  await expect(reportPage.locator('ol.timeline li').first()).toBeVisible();
  await reportPage.close();

  // Step 3: audit chain verification, both through the UI and the API.
  await page.locator('#btnVerifyAudit').click();
  await expect(page.locator('#execExtra')).toContainText('Audit lanac');
  const auditResponse = await request.get('/api/audit/verify', { params: { job_id: jobId } });
  expect(auditResponse.ok()).toBeTruthy();
  const audit = await auditResponse.json();
  expect(audit.ok).toBe(true);
});
