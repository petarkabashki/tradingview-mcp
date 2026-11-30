import { describe, it } from 'node:test';
import assert from 'node:assert/strict';
import vm from 'node:vm';
import { create } from '../src/core/alerts.js';

/** Run the injected page script against a fake XHR and chart; return what it posted. */
async function post(options) {
  let sent;
  class Xhr {
    open() {}
    setRequestHeader() {}
    send(body) { sent = JSON.parse(body).payload; this.responseText = '{"s":"ok","r":{"alert_id":1}}'; }
  }
  const series = { proSymbol: () => 'NASDAQ:CHART' };
  const widget = { _chartWidget: { model: () => ({ mainSeries: () => series }) } };
  const window = { TradingViewApi: { _activeChartWidgetWV: { value: () => widget } } };
  const evaluate = async (code) => vm.runInNewContext(code, { window, XMLHttpRequest: Xhr, Date, JSON });
  const result = await create({ ...options, _deps: { evaluate } });
  return { result, sent };
}

describe('alert create', () => {
  it('defaults to the chart symbol and a 30 day expiry', async () => {
    const { result, sent } = await post({ price: 10, condition: 'crossing' });
    assert.equal(result.success, true);
    assert.equal(sent.symbol, '={"symbol":"NASDAQ:CHART"}');
    const days = (Date.parse(sent.expiration) - Date.now()) / 86400000;
    assert.ok(days > 29.9 && days <= 30);
  });

  it('takes a symbol without touching the chart, and can be open-ended', async () => {
    const { sent } = await post({ price: 10, symbol: 'LSE:RR.', expiryDays: 0 });
    assert.equal(sent.symbol, '={"symbol":"LSE:RR."}');
    assert.equal(sent.expiration, null);
    assert.equal(sent.conditions[0].type, 'cross');
  });

  it('refuses a malformed symbol or a negative expiry', async () => {
    await assert.rejects(post({ price: 10, symbol: 'ACME"; alert(1)//' }), /EXCHANGE:TICKER/);
    await assert.rejects(post({ price: 10, symbol: 'ACME' }), /EXCHANGE:TICKER/);
    await assert.rejects(post({ price: 10, expiryDays: -1 }), /expiry_days/);
  });
});
