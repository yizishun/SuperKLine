import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import { test } from 'node:test'
import { runInNewContext } from 'node:vm'

const view = readFileSync(new URL('../view/kline.html', import.meta.url), 'utf8')
const part = (from, until) => {
  const start = view.indexOf(from)
  const end = view.indexOf(until, start)
  assert.ok(start >= 0 && end > start, from)
  return view.slice(start, end)
}
const script = [
  part('function initializeAnalysisWindow(', 'async function init()'),
  part('function portfolioForeign(', 'function fmtVolumeWan('),
  part('const comparisonDateFormatters =', 'function comparisonSessionKey('),
  part('function dataFetchFailureDetail(', 'function clearDataFetchError('),
  part('function dateInputValue(', 'function candleRequestMatches('),
  part('function cropRowsForRange(', 'function aggregateRowsForInterval('),
  part('function renderForeignQuote(', 'function isSymbolLikeName('),
  part('let foreignRefreshBusy =', 'async function refreshMarketData('),
].join('\n')

test('first US close is not cropped before the chart knows its timezone', () => {
  const { context: c } = sample()
  c.currentSymbol = ''
  c.exchangeTimezone = 'Asia/Shanghai'
  const rows = ['2026-10-02T20:00:00Z', '2026-12-24T21:00:00Z'].map(time => ({time: Date.parse(time) / 1000}))
  c.initializeAnalysisWindow({symbol:'BIDU.US', interval:'day', chartCommands:[{type:'SET_CANDLES',rows}],
    data_meta:{source:'futu', exchange_timezone:'America/New_York'}})
  assert.equal(c.customRangeStart, '2026-10-02')
  assert.equal(c.customRangeEnd, '2026-12-24')
})

function sample() {
  const elements = {}
  const rows = [{ time: 1, close: 58 }, { time: 2, close: 59 }]
  let receive
  const context = {
    __FT_KLINE_APP__: { portfolio: true },
    parent: {}, viewLanguage: 'zh', volumeUnit: 'wan',
    addEventListener(event, listener) { if (event === 'message') receive = listener },
    document: { hidden: false, getElementById(id) { return elements[id] ??= { removeAttribute() {} } } },
    currentSymbol: 'BIDU.US', currentInterval: 'day', currentRangeKey: '1d', currentAdjust: 'none',
    activeSecurityTab: 'chart', exchangeTimezone: 'America/New_York',
    currentCandles: rows, sourceCandles: rows, sourceCandleInterval: 'minute',
    openingSymbol: false, chartDataRefreshInFlight: false, drawingInteraction: {}, rangePickStart: null,
    symbolOpenRequestId: 0, localIndicatorRequestId: 0, lastChartPayload: {}, kchart: { setPriceVolumePrecision() {} },
    renderMarketDataStatus() {}, refreshChartTheme() {}, refreshPercentAxis() {},
    localChartDataMeta: { source: 'futu', updated_at: Date.now() / 1000 },
    resolveSymbolIdentity: (symbol, name) => ({ symbol, name }),
    candleSequenceHash: JSON.stringify, t: () => '量',
  }
  context.window = context
  runInNewContext(script, context)
  const quote = { symbol: context.currentSymbol, as_of: '2026-12-24 12:34:56', refresh_after: 5,
    previous: 60, last: 63, volume: 123400, currency: 'USD', zone_label: '美东时间' }
  function push(overrides = {}, source = context.parent) {
    receive({ source, data: { method: 'portfolio/foreign-quote', params: { ...quote, ...overrides } } })
  }
  return { context, elements, quote, push }
}

test('portfolio intraday limits cover New York and Hong Kong without changing mainland or plugin ranges', () => {
  const { context: c } = sample()
  for (const [symbol, one, five] of [['AAPL.US', 390, 390], ['03067.HK', 331, 330], ['600000.XSHG', 250, 260]]) {
    for (const [rangeKey, step, limit] of [['1d', 1, one], ['5d', 5, five]]) {
      assert.equal(c.isFtshareIntradayUnavailable(symbol, rangeKey), false)
      const args = c.candleFetchArgs(symbol, { rangeKey })
      assert.deepEqual([args.interval, args.interval_value, args.session_count, args.limit], ['minute', step, step, limit])
    }
  }
  assert.equal(c.isFtshareIntradayUnavailable('100.HSI'), true)
  assert.equal(c.marketDigits('03067.HK'), 3)
  assert.equal(c.marketDigits('600000.XSHG'), 2)
  assert.equal(c.marketDigits('510300.XSHG'), 3)
  c.__FT_KLINE_APP__.portfolio = false
  assert.equal(c.isFtshareIntradayUnavailable('AAPL.US'), true)
  assert.equal(c.isFtshareIntradayUnavailable('03067.HK'), true)
  assert.equal(c.marketDigits('03067.HK'), 2)
})

test('US day filtering and date labels use local trading dates across DST and New Year', () => {
  const { context: c } = sample()
  const bars = ['2025-12-31T21:00Z', '2026-01-02T21:00Z', '2026-07-06T20:00Z', '2026-07-07T20:00Z']
    .map(date => ({ time: Date.parse(date) / 1000 }))
  c.currentRangeKey = 'ytd'
  assert.deepEqual(c.cropRowsForRange(bars), bars.slice(1))
  c.currentRangeKey = 'custom'
  c.customRangeStart = '2026-01-02'
  c.customRangeEnd = '2026-07-06'
  assert.deepEqual(c.cropRowsForRange(bars), bars.slice(1, 3))
  assert.equal(c.dateInputValue(Date.parse('2026-07-07T01:30:00Z') / 1000), '2026-07-06')
})

test('header uses the parent regular-session quote, rejects stale updates and ignores another symbol or sender', () => {
  const { context: c, elements: el, push } = sample()
  push({}, {})
  push({ symbol: 'MSFT.US' })
  assert.equal(el.qClose, undefined)
  push()
  push({ as_of: '2026-12-24 12:34:50', last: 50 })
  c.renderHeader('百度', 'BIDU.US', c.currentCandles)
  assert.equal(el.qClose.textContent, '63.00')
  assert.equal(el.qChange.textContent, '+3.00  +5.00%')
  assert.equal(el.qMeta.textContent, '量 12.34万')
  assert.match(el.qClose.title, /美东时间.*昨收 60\.00/)
  c.currentCandles = [{ time: Date.parse('2026-12-24T17:34Z') / 1000 }]
  assert.equal(c.foreignSessionBase(), 60)
  c.currentRangeKey = '5d'
  assert.equal(c.foreignSessionBase(), null)
  push({ error: '网络错误' })
  assert.equal(el.qMeta.textContent, '上次报价')
  assert.match(c.dataFetchFailureDetail({ code: 'futu_login', message: '登录富途' }), /登录富途/)
  c.currentSymbol = '03067.HK'
  c.renderHeader('港股 ETF', '03067.HK', c.currentCandles)
  assert.equal(el.qClose.textContent, '—')
  push({ symbol: '03067.HK', last: 7.585, previous: 7.6 })
  assert.equal(el.qChange.textContent, '-0.015  -0.20%')
})

test('a quote refresh is throttled, never updates a background chart and cannot overwrite a later tab', async () => {
  const { context: c, quote } = sample()
  let calls = 0
  let complete
  c.callMarketTool = () => new Promise(resolve => { calls++; complete = resolve })
  c.renderCurrentViewLocally = () => assert.fail('stale render')
  await c.refreshForeignCandles(quote)
  assert.equal(calls, 0)
  c.sourceCandles = c.sourceCandles.slice()
  c.localChartDataMeta.updated_at = 1
  c.document.hidden = true
  await c.refreshForeignCandles(quote)
  c.document.hidden = false
  c.kchart.getVisibleRange = () => ({ to: 1 })
  await c.refreshForeignCandles(quote)
  assert.equal(calls, 0)
  c.kchart.getVisibleRange = () => ({ to: 2 })
  const pending = c.refreshForeignCandles(quote)
  await c.refreshForeignCandles(quote)
  assert.equal(calls, 1)
  c.currentSymbol = 'MSFT.US'
  complete({ ok: true, source: 'futu', ...c.candleFetchArgs('BIDU.US'), available_sessions: 1,
    rows: [...c.sourceCandles, { time: 3, close: 80 }] })
  await pending
  assert.equal(c.sourceCandles.length, 2)
})

test('updated candles use the requested interval and preserve viewport, idle snapshots do not trigger polls', async () => {
  const { context: c, quote } = sample()
  c.localChartDataMeta.updated_at = 1
  let calls = 0
  c.callMarketTool = async (tool, args) => {
    calls++
    assert.equal(tool, 'fetch_candles')
    return { ok: true, source: 'futu', ...args, available_sessions: 1, rows: [...c.sourceCandles, { time: 3, close: 63 }] }
  }
  c.renderCurrentViewLocally = async options => {
    assert.equal(options.live.current(), true)
    assert.ok(!options.fitToData)
    c.sourceCandles = options.live.rows
    return true
  }
  await c.refreshForeignCandles(quote)
  assert.equal(c.sourceCandles.at(-1).close, 63)
  await c.refreshForeignCandles({ ...quote, refresh_after: 3600 })
  await c.refreshForeignCandles({ ...quote, as_of: '2026-12-24 12:35:01' })
  assert.equal(calls, 1)
})
