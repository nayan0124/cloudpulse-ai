// Run against the real local Python app; produce only synthetic incident footage.
const { chromium } = require('playwright');
const assert = require('node:assert/strict');
const { mkdtemp, mkdir, rm, readFile } = require('node:fs/promises');
const { spawn } = require('node:child_process');
const { once } = require('node:events');
const { createInterface } = require('node:readline');
const { tmpdir } = require('node:os');
const { join } = require('node:path');

async function main() {
  const temp = await mkdtemp(join(tmpdir(), 'cloudpulse-demo-'));
  const output = 'demo-artifacts';
  const processApp = spawn(process.env.PYTHON || 'python', [
    'cloudpulse.py', '--port', '0', '--interval', '0.6', '--db', join(temp, 'demo.sqlite'),
  ], { stdio: ['ignore', 'pipe', 'inherit'] });
  const ready = createInterface({ input: processApp.stdout });
  let browser;
  try {
    const url = await Promise.race([
      once(ready, 'line').then(([line]) => line.match(/^Open (http:\/\/127\.0\.0\.1:\d+)$/)?.[1]),
      once(processApp, 'exit').then(([code]) => { throw Error('Demo did not start: ' + code); }),
      new Promise((_, reject) => { const t = setTimeout(() => reject(Error('Startup timeout')), 10000); t.unref(); }),
    ]);
    assert(url, 'Missing local app address');
    await mkdir(output, { recursive: true });
    browser = await chromium.launch();
    const context = await browser.newContext({
      viewport: {width: 1440, height: 1000},
      recordVideo: { dir: temp, size: {width: 1440, height: 1000} },
    });
    const page = await context.newPage();
    const errors = [];
    page.on('pageerror', error => errors.push(error.message));
    await page.goto(url);
    const state = expected => page.waitForFunction(s => document.querySelector('#state')?.textContent === s, expected);
    await state('UP');
    const map = await page.locator('#map').boundingBox();
    assert(map && map.width > 250 && map.height > 200, 'Topology rendered');
    await page.mouse.move(map.x + map.width / 2, map.y + map.height / 2);
    await page.mouse.down();
    await page.mouse.move(map.x + map.width * .68, map.y + map.height * .37, {steps: 18});
    await page.mouse.up();
    await page.getByRole('button',{name:'Reset map orientation'}).click();
    await page.getByRole('button',{name:'Outage',exact:true}).click();
    await state('DOWN');
    await page.getByText('Competing hypotheses', { exact: true }).waitFor();
    await page.getByText('Next read-only check', {exact: true}).waitFor();
    await page.screenshot({ path: join(output, 'CloudPulse-Outage.png'), fullPage: true });
    await page.waitForTimeout(4000);
    await page.getByRole('button',{name:'Healthy',exact:true}).click();
    await state('UP');
    await page.locator('#event-history').selectOption({ label: await page.locator('#event-history option').filter({hasText:'DOWN'}).textContent() });
    await page.getByText('Competing hypotheses', {exact:true}).waitFor();
    const [download] = await Promise.all([
      page.waitForEvent('download'),
      page.getByRole('button',{name:'Export JSON'}).click(),
    ]);
    const report = JSON.parse(await readFile(await download.path(), 'utf8'));
    assert.equal(report.state, 'DOWN');
    assert.equal(report.evidence.http_status, 503);
    await page.locator('#event-history').selectOption('latest');
    await page.screenshot({ path: join(output, 'CloudPulse-Recovered.png'), fullPage: true });
    await page.waitForTimeout(2500);
    assert.deepEqual(errors, []);
    const video = page.video();
    await context.close();
    await video.saveAs(join(output, 'CloudPulse-Live-Demo.webm'));
  } finally {
    ready.close();
    if (browser) await browser.close();
    if (processApp.exitCode === null && processApp.signalCode === null) {
      processApp.kill();
      await once(processApp, 'exit');
    }
    await rm(temp, { recursive: true, force: true });
  }
}
main().catch(error => { console.error(error); process.exitCode = 1; });
