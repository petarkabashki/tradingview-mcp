// Read-only snapshot of the Trading 212 account showing in app.trading212.com.
// Run the whole file in that tab (developer console or a browser tool). It returns
// part 1; fetch the rest with window.__t212snap[1], [2] and so on, save every
// part as returned, and load them with `t212-tv live import`. The file stays
// loaded until the tab reloads, so after switching account in the same tab,
// `await window.__t212take()` is enough.
//
// It only selects rows, which opens the instrument panel. It never touches buy,
// sell, edit or cancel. Text is passed through raw: all parsing happens in
// live.py, where it is tested.
window.__t212take = async () => {
  const sleep = ms => new Promise(r => setTimeout(r, ms));
  const $ = (s, root = document) => root.querySelector(s);
  const $$ = (s, root = document) => [...root.querySelectorAll(s)];
  const tid = id => $(`[data-testid="${id}"]`);
  const lines = e => (e?.innerText ?? '').split('\n').map(s => s.trim()).filter(Boolean);

  if (!tid('eq-portfolio-tab-list')) {
    tid('tab-button-equity-portfolio-open')?.click();
    await sleep(2500);
  }
  if (!tid('eq-portfolio-tab-list')) throw new Error('Portfolio tab did not open. Is Trading 212 signed in?');

  const imageCode = e => $$('img', e).map(i => (i.src.split('/').pop() || '').replace(/\.png.*$/, ''))
    .find(c => /_EQ$/.test(c)) ?? null;
  const orderRows = () => $$('[data-testid="asset-portfolio-pending-order-item"]');
  const positionRows = () => $$('[data-testid="eq-portfolio-tab-investment-item"]');
  const positionCode = row => $('[data-testid^="eq-investment-item-instrument-"]', row)
    ?.getAttribute('data-testid').replace('eq-investment-item-instrument-', '') ?? imageCode(row);

  /** Select a row and wait for the panel to show that instrument. */
  async function openPanel(row, code) {
    row.scrollIntoView({ block: 'center' });
    row.click();
    for (let i = 0; i < 30; i += 1) {
      await sleep(200);
      const header = $('[data-testid^="equity-instrument-header-"]');
      const shown = header?.getAttribute('data-testid').replace('equity-instrument-header-', '');
      if (header && (!code || shown === code) && lines(header).length >= 4) {
        await sleep(400);
        return { code: shown, header: lines(header).slice(0, 4) };
      }
    }
    throw new Error(`Instrument panel did not open for ${code}`);
  }

  function averagePrice() {
    const label = $$('div,span').find(e => /^average price$/i.test(e.textContent.trim()));
    let node = label;
    for (let i = 0; node && i < 4; i += 1) {
      const found = lines(node);
      if (found.length > 1) return found[1];
      node = node.parentElement;
    }
    return null;
  }

  const sections = {};
  for (const e of $$('[data-testid^="portfolio-section-header-"][data-testid$="-value"]')) {
    sections[e.getAttribute('data-testid').slice('portfolio-section-header-'.length, -'-value'.length)] = e.innerText.trim();
  }

  const instruments = {};
  const orders = [];
  for (let i = 0; i < orderRows().length; i += 1) {
    const row = orderRows()[i];
    let code = imageCode(row);
    const text = lines(row);
    if (!code || !instruments[code]) {
      const panel = await openPanel(orderRows()[i], code);
      code = panel.code;
      instruments[code] = { header: panel.header };
    }
    orders.push({ code, lines: text });
  }

  const positions = [];
  for (let i = 0; i < positionRows().length; i += 1) {
    const code = positionCode(positionRows()[i]);
    const row = positionRows()[i];
    const field = name => $(`[data-testid="eq-investment-item-${name}"]`, row)?.innerText.trim() ?? null;
    const entry = {
      code, lines: lines(row), value: field('value'), quantity: field('quantity'),
    };
    const panel = await openPanel(row, code);
    instruments[panel.code] = { header: panel.header };
    entry.average = averagePrice();
    entry.panel_quantity = tid('bought-shares-quantity-value')?.innerText.trim() ?? null;
    positions.push(entry);
  }

  const payload = JSON.stringify({
    version: 1,
    taken_at: new Date().toISOString(),
    account: tid('account-header-logo-button')?.innerText.trim() ?? null,
    account_value: tid('asset-portfolio-account-value-container')?.innerText.replace(/\s+/g, '') ?? null,
    cash: lines(tid('account-cash-widget')),
    sections,
    order_rows: orderRows().length,
    position_rows: positionRows().length,
    orders,
    positions,
    instruments,
  }).replace(/[\u007f-\uffff]/g, c => `\\u${c.charCodeAt(0).toString(16).padStart(4, '0')}`);

  // FNV-1a over the ASCII payload, so a part that was copied wrong is refused.
  let hash = 0x811c9dc5;
  for (let i = 0; i < payload.length; i += 1) hash = Math.imul(hash ^ payload.charCodeAt(i), 0x01000193) >>> 0;
  const crc = hash.toString(16).padStart(8, '0');

  const size = 700;
  const total = Math.ceil(payload.length / size);
  window.__t212snap = Array.from({ length: total }, (_, i) =>
    `T212SNAP ${i + 1}/${total} ${crc} <<${payload.slice(i * size, (i + 1) * size)}>>`);
  return window.__t212snap[0];
};
await window.__t212take();
