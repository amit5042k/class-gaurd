// node build.js png <scenes dir>                       svg drawings -> png
// node build.js pdf <guide.html> <pictures dir> <out>  the guide (fails if a page overflows)
const { chromium } = require('playwright');
const fs = require('fs'), path = require('path');
(async () => {
  const [what, a, pictures, out] = process.argv.slice(2);
  const browser = await chromium.launch();
  const page = await browser.newPage({ viewport: { width: 1280, height: 720 } });
  if (what === 'png') {
    for (const f of fs.readdirSync(a).filter(f => f.endsWith('.svg'))) {
      await page.setContent('<body style="margin:0">' + fs.readFileSync(path.join(a, f), 'utf8'));
      await page.screenshot({ path: path.join(a, f.replace('.svg', '.png')) });
    }
  } else {
    const html = path.join(pictures, '_guide.html');           // next to the pictures it uses
    fs.copyFileSync(a, html);
    await page.goto('file://' + html);
    await page.evaluate(() => document.fonts.ready);
    const bad = await page.evaluate(() => {
      const out = [];
      for (const i of document.images) if (!i.complete || !i.naturalWidth) out.push('missing picture ' + i.src);
      document.querySelectorAll('.page').forEach((p, n) => {
        const foot = p.querySelector('footer'), limit = (foot || p).getBoundingClientRect()[foot ? 'top' : 'bottom'];
        const right = p.getBoundingClientRect().right;
        p.querySelectorAll('*:not(footer):not(footer *)').forEach(e => {
          const r = e.getBoundingClientRect();
          if (r.height && (r.bottom > limit + 1 || r.right > right + 1)) out.push(`page ${n + 1}: ${e.tagName}.${e.className} reaches ${Math.round(r.bottom - limit)} px too far down`);
        });
      });
      return out;
    });
    if (bad.length) { console.error(bad.slice(0, 12).join('\n')); process.exitCode = 1; }
    await page.pdf({ path: out, preferCSSPageSize: true, printBackground: true, tagged: true, outline: true });
    fs.unlinkSync(html);
  }
  await browser.close();
})();
