// node phone.js <out dir>      the phone page of ClassGuard as a phone shows it (see screens.py)
const { chromium, devices } = require('playwright');
(async () => {
  const out = process.argv[2], b = await chromium.launch();
  const c = await b.newContext({ ...devices['Pixel 7'], ignoreHTTPSErrors: true }), p = await c.newPage();
  await c.clock.setFixedTime(new Date('2026-12-24T10:24:20'));       // the day of the demo data
  const shot = n => p.screenshot({ path: `${out}/phone_${n}.png` });
  await p.goto('https://127.0.0.1:8771/');
  await p.fill('#user', 'office'); await p.fill('#pass', 'Demo@12345'); await p.click('text=Sign in');
  await p.waitForSelector('.card'); await p.waitForTimeout(1200); await shot('cameras');
  await p.click('#tab-alerts'); await p.waitForSelector('.row'); await p.click('text=Photo'); await p.waitForTimeout(700); await shot('alerts');
  await p.click('#tab-attendance'); await p.waitForSelector('.line'); await shot('attendance');
  await p.click('#tab-find'); await p.fill('input', 'riya'); await p.waitForSelector('.line'); await p.click('.line');
  await p.waitForSelector('.person'); await p.waitForTimeout(700); await shot('find');
  await b.close();
})().catch(e => { console.error(e.message); process.exit(1); });
