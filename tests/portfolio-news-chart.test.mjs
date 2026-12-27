import { test } from 'node:test'
import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import { setImmediate } from 'node:timers/promises'
import { JSDOM } from 'jsdom'

const html = ['news_time', 'news_returns', 'news_event_returns', 'news_events', 'news_review_days', 'news_review', 'news_chart', 'news'].map(name =>
  readFileSync(new URL(`../portfolio/${name}.html`, import.meta.url), 'utf8')).join('\n')
const cn = '600000.XSHG'
const time = (day, clock = '15:00') => Date.parse(`2026-05-${day}T${clock}+08:00`) / 1000
const candle = time => ({ time, volume: 10000, open: 10, close: 10.2, high: 10.4, low: 9.9 })

function article(id, title, time, high = false) {
  return {
    provider: 'longbridge', id: 'longbridge:' + id, ref: 'longbridge-' + id, title, time,
    publisher: '示例媒体', summary: '摘要 ' + id, related: [], url: 'https://example.org/news/' + id,
    ai: high ? { importance: 'high', title, summary: '解读 ' + id, category: '业绩' } : undefined,
  }
}

function fixture(t, symbol = cn, benchmarks = null) {
  const dom = new JSDOM(`<head>${html}</head><body>
    <div id="viewScroll"><div id="viewContent">
      <section id="chartWorkspacePanel">
        <div id="toolbarActions"><div class="toolbar-primary"></div></div>
        <div class="chart-wrap"><div id="klineChart"></div><div id="rangeBanner"><div class="selection-banner-actions"></div></div></div>
        <div id="canvasResizer"></div>
      </section>
      <section id="newsWorkspacePanel" hidden></section>
    </div></div></body>`, {
    runScripts: 'outside-only', pretendToBeVisual: true, url: 'https://example.invalid/',
  })
  const w = dom.window, requests = []
  const us = symbol.endsWith('.US')
  const candles = [11, 12, 13, 14].map(day =>
    candle(us ? Date.parse(`2026-05-${day}T16:00-04:00`) / 1000 : time(day)))
  t.after(() => w.close())
  const find = selector => w.document.querySelector(selector)
  const all = selector => [...w.document.querySelectorAll(selector)]
  const panel = find('#newsWorkspacePanel')
  w.HTMLElement.prototype.scrollIntoView = () => {}
  for (const el of all('#viewScroll, #viewContent, #chartWorkspacePanel, .chart-wrap, #klineChart')) {
    Object.defineProperties(el, { clientWidth: { value: 800 }, clientHeight: { value: 420 } })
    el.getBoundingClientRect = () => new w.DOMRect(0, 0, 800, 420)
  }
  Object.assign(w, {
    __FT_KLINE_APP__: { action: (name, args) => {
      if (name==='news_events' && args.op==='badges') return Promise.resolve({ok:true,events:[]})
      if (name === 'news_benchmark') {
        if (!benchmarks) return Promise.resolve({ ok:false })
        return new Promise(resolve => benchmarks.push({args, resolve}))
      }
      return new Promise(resolve => requests.push({ name, args, resolve }))
    } },
    reportSize() {}, dismissActivityNotice() {}, reloadIconMarkup: () => '',
    escapeHtml: value => String(value).replaceAll('&', '&amp;').replaceAll('<', '&lt;').replaceAll('"', '&quot;'),
    currentSymbol: symbol, currentCandles: candles, sourceCandles: candles, currentRangeKey: '30d',
    currentInterval: 'day', sourceCandleInterval: 'day', sourceCandleIntervalValue: null,
    activeSecurityTab: 'chart', viewLanguage: 'zh',
    kchart: { getVisibleRange: () => ({ from: 0, to: w.currentCandles.length }) },
    chartPointForCandle: row => ({ x: 100 + w.currentCandles.indexOf(row) * 150, y: 140 }),
    rightAxisGutterWidth: () => 60, chartBaseHeight: () => 420, focusAutoPreview: () => true,
    scheduleChartResize() {}, queueOverflowLayout() {}, recalcChartHeight() {}, syncViewScrollbar() {},
    setSecurityTab(tab) {
      w.activeSecurityTab = tab
      find('#chartWorkspacePanel').hidden = tab !== 'chart'
      panel.hidden = tab !== 'news'
      w.portfolioNews.sync(panel, w.currentSymbol, '示例股票', tab, w.viewLanguage)
    },
  })
  for (const script of all('script')) w.eval(script.textContent)
  async function respond(items, index = -1) {
    const request = requests.at(index)
    const updated = Math.floor(Date.now() / 1000)
    const reports = items.flatMap(item => [item, ...item.related])
    const providers = us ? ['longbridge', 'finnhub'] : ['longbridge']
    if (reports.some(item => item.provider === 'futu')) providers.push('futu')
    const sources = providers.map(provider =>
      ({ provider, state: 'ok', updated, count: reports.filter(item => item.provider === provider).length }))
    request.resolve({ ok: true, symbol: request.args.symbol, model: 'test', items, updated, sources })
    await setImmediate()
    w.portfolioNewsChart.paint()
  }
  w.setSecurityTab('chart')
  return { w, requests, find, all, respond }
}

test('chart groups articles by candle, highlights reviewed news and opens a dismissible dock', async t => {
  const { w, requests, find, all, respond } = fixture(t)
  w.setSecurityTab('chart')
  await respond([
    article(1, '其他日期报道', time(13, '09:32')),
    article(2, '业绩预告', time(12, '10:04'), true),
    article(3, '普通报道', time(12, '10:02')),
  ])
  assert.equal(all('[data-nc-marker]').length, 2)
  assert.equal(all('[data-nc-high]').length, 1)
  assert.equal(find('.nc-dock').hidden, true)
  find('[data-nc-high]').click()
  assert.equal(find('.nc-dock').hidden, false)
  assert.equal(all('[data-nc-row]').length, 2)
  assert.match(find('.nc-dock').textContent, /业绩预告/)
  assert.match(find('.nc-dock').textContent, /普通报道/)
  assert.doesNotMatch(find('.nc-dock').textContent, /其他日期报道/)
  assert.equal(find('.nc-guide').hidden, false)
  find('[data-nc-close]').click()
  assert.equal(find('.nc-dock').hidden, true)
  assert.equal(find('.nc-guide').hidden, true)
  assert.deepEqual(requests.map(req => req.name), ['news_feed'])
})

test('importance filtering and hiding the overlay use only the existing feed', async t => {
  const { requests, find, all, respond } = fixture(t)
  await respond([
    article(1, '业绩预告', time(13, '09:32'), true),
    article(2, '活动报道', time(12, '10:02')),
  ])
  assert.equal(all('[data-nc-marker]').length, 2)
  find('[data-nc-filter]').click()
  find('[data-nc-important]').click()
  assert.equal(all('[data-nc-marker]').length, 1)
  find('[data-nc-marker]').click()
  assert.match(find('.nc-dock').textContent, /业绩预告/)
  find('[data-nc-toggle]').click()
  assert.equal(find('.nc-dock').hidden, true)
  assert.equal(find('[data-nc-marker]'), null)
  assert.equal(find('[data-nc-high]'), null)
  find('[data-nc-toggle]').click()
  assert.equal(all('[data-nc-marker]').length, 1)
  assert.deepEqual(requests.map(req => req.name), ['news_feed'])
})

test('event markers and the selected snapshot are available before the feed and survive its refresh', async t => {
  const { w, find, all, requests, respond } = fixture(t)
  const calls = [], messages = []
  w.portfolioEvents.returnFromChart = id => calls.push(id)
  w.postMessage = msg => messages.push(msg)
  w.focusAutoPreview = times => calls.push(times[0])
  const articles = [
    article(9, '最初公告', time(11, '10:30')),
    article(10, '最新进展 <img>', time(13, '10:30'), true),
  ]
  const event = { id: 'evt', symbol: cn, title: '重组 <img>', articles }
  assert.equal(w.portfolioNewsChart.showEvent(event, articles[1].id), true)
  assert.deepEqual(calls, [time(13)])
  assert.equal(find('.nc-event').hidden, false)
  assert.match(find('.nc-event').textContent, /重组 <img>/)
  assert.equal(find('.nc-event img, .nc-dock img'), null)
  assert.equal(find('.nc-dock h3').textContent, articles[1].title)
  assert.equal(find('.nc-returns').hidden, false)
  assert.equal(all('[data-nc-marker]').length, 2)
  assert.equal(all('[data-nc-row]').length, 2)
  assert.equal(find('.nc-tools').hidden, true)
  await respond([article(1, '一般资讯', time(12, '10:30'), true)])
  assert.equal(find('.nc-dock h3').textContent, articles[1].title)
  assert.equal(all('[data-nc-marker]').length, 2)
  assert.equal(find('.nc-dock [data-news-analyze], .nc-dock [data-news-track]'), null)
  assert.equal(find('[data-nc-day]').hidden, true)
  assert.equal(find('[data-nc-news]').hidden, true)
  find('.nc-dock [data-news-open]').click()
  assert.equal(messages.at(-1).params.url, articles[1].url)
  find('[data-nc-row]').click()
  assert.equal(find('.nc-dock h3').textContent, articles[0].title)
  assert.equal(calls.at(-1), time(11))
  find('[data-nc-return]').click()
  assert.equal(calls.at(-1), 'evt')
  assert.equal(find('.nc-dock').hidden, true)
  assert.equal(find('.nc-event').hidden, true)
  assert.equal(find('.nc-tools').hidden, false)
  assert.equal(all('[data-nc-marker]').length, 1)
  assert.match(find('[data-nc-marker]').getAttribute('aria-label'), /一般资讯/)
  assert.deepEqual(requests.map(req => req.name), ['news_feed'])
})

test('tracking from a chart article uses the selected report and restores hidden and filtered news on exit', async t => {
  const { w, find, all, respond } = fixture(t)
  let tracked
  w.portfolioEvents.track = report => { tracked = report }
  const main = article(1, '重点', time(13, '09:31'), true)
  await respond([main, article(2, '普通', time(12, '09:31'))])
  find('[data-nc-important]').click()
  find('[data-nc-marker]').click()
  find('.nc-dock [data-news-track]').click()
  assert.equal(tracked.id, main.id)
  find('[data-nc-toggle]').click()
  let space = 19, offset = 34, focus
  Object.assign(w.kchart, {
    getBarSpace: () => space, getOffsetRightDistance: () => offset,
    setBarSpace: n => { space = n }, setOffsetRightDistance: n => { offset = n },
  })
  w.focusAutoPreview = times => { focus = times[0]; offset = 0 }
  const event = { id:'evt', symbol:cn, title:'新产品', articles:[
    article(5, '预告', time(11, '09:35')), article(6, '发布', time(13, '13:00')),
  ] }
  w.portfolioNewsChart.showEvent(event)
  assert.equal(focus, time(12))
  assert.equal(find('.nc-dock').hidden, true)
  assert.equal(all('[data-nc-marker]').length, 2)
  find('.nc-flag').click()
  assert.equal(find('.nc-dock h3').textContent, '预告')
  find('[data-nc-exit]').click()
  assert.equal(space, 19)
  assert.equal(offset, 34)
  assert.equal(find('.nc-strip').hidden, true)
  find('[data-nc-toggle]').click()
  assert.equal(all('[data-nc-marker]').length, 1)
  assert.match(find('[data-nc-marker]').getAttribute('aria-label'), /重点/)
})

test('an event outside the view offers a wider range and never follows a symbol change', async t => {
  const { w, find, all, respond } = fixture(t)
  const event = { id:'evt', symbol:cn, title:'历史进展', articles:[article(9, '年报', time(10, '10:00'))] }
  const ranges = []
  const initial = w.currentCandles
  w.setRange = range => {
    ranges.push(range)
    w.currentRangeKey = range
    w.currentCandles = w.sourceCandles = range === '1y' ? [candle(time(10)), ...initial] : initial
    w.portfolioNewsChart.paint()
  }
  await respond([])
  w.portfolioNewsChart.showEvent(event)
  assert.equal(all('[data-nc-marker]').length, 0)
  assert.match(find('[data-nc-fit]').textContent, /查看一年/)
  find('[data-nc-fit]').click()
  assert.equal(all('[data-nc-marker]').length, 1)
  await w.portfolioNewsChart.clearEvent()
  assert.deepEqual(ranges, ['1y', '30d'])
  w.portfolioNewsChart.showEvent(event, event.articles[0].id)
  assert.match(find('.nc-time').textContent, /超出当前范围/)
  w.currentSymbol = '000001.XSHE'
  w.setSecurityTab('chart')
  assert.equal(w.portfolioNewsChart.showEvent(event), false)
  assert.equal(find('.nc-event').hidden, true)
  assert.equal(find('.nc-dock').hidden, true)
  await respond([article(2, '新标的新闻', time(12, '10:30'))])
  assert.match(find('[data-nc-marker]').getAttribute('aria-label'), /新标的新闻/)
})

test('a late event range change never focuses a different symbol or silently overwrites custom dates', async t => {
  const { w, find, respond } = fixture(t)
  const event = { id:'evt', symbol:cn, title:'签约', articles:[
    article(1, '签约预告', time(10, '10:30')), article(2, '签约', time(12, '11:00')),
  ] }
  const calls = []
  let finishRange
  w.currentRangeKey = 'custom'
  w.setRange = key => {
    calls.push(key)
    if (key === 'custom') return
    w.currentRangeKey = key
    return new Promise(resolve => { finishRange = resolve })
  }
  w.portfolioNewsChart.showEvent(event)
  assert.equal(find('[data-nc-fit]').textContent, '调整日期')
  find('[data-nc-fit]').click()
  await w.portfolioNewsChart.clearEvent()
  assert.deepEqual(calls, ['custom'])
  w.currentRangeKey = '30d'
  w.portfolioNewsChart.showEvent(event)
  find('[data-nc-fit]').click()
  w.currentSymbol = '000001.XSHE'
  w.setSecurityTab('chart')
  w.focusAutoPreview = () => calls.push('focus')
  await respond([article(3, '另一家公司', time(12, '10:00'))])
  finishRange()
  await setImmediate()
  assert.deepEqual(calls, ['custom', '1y'])
  assert.equal(find('.nc-event').hidden, true)
  assert.match(find('[data-nc-marker]').getAttribute('aria-label'), /另一家公司/)
})

test('late news for the previous symbol never replaces current markers or a selected article', async t => {
  const { w, requests, find, all, respond } = fixture(t)
  w.currentSymbol = '000001.XSHE'
  w.setSecurityTab('chart')
  assert.deepEqual(requests.map(req => req.args.symbol), [cn, w.currentSymbol])
  await respond([article(1, '新标的新闻', time(12, '10:30'))])
  find('[data-nc-marker]').click()
  await respond([article(2, '旧标的新闻', time(13, '14:30'), true)], 0)
  assert.equal(all('[data-nc-marker]').length, 1)
  assert.equal(find('[data-nc-high]'), null)
  assert.match(find('.nc-dock').textContent, /新标的新闻/)
  assert.doesNotMatch(find('.nc-dock').textContent, /旧标的新闻/)
})

test('the chart and news reader link to the chosen article without resetting the range', async t => {
  const { w, requests, find, respond } = fixture(t)
  await respond([
    article(1, '最新消息', time(13, '10:05')),
    article(2, '此前公告', time(12, '10:00'), true),
  ])
  find('[data-nc-filter]').click()
  find('[data-nc-important]').click()
  find('[data-nc-high]').click()
  find('[data-nc-news]').click()
  assert.equal(w.activeSecurityTab, 'news')
  assert.equal(find('#newsWorkspacePanel h3').textContent, '此前公告')
  find('[data-news-index="0"]').click()
  find('[data-news-chart]').click()
  await setImmediate()
  w.portfolioNewsChart.paint()
  assert.equal(w.activeSecurityTab, 'chart')
  assert.equal(w.currentRangeKey, '30d')
  assert.equal(find('[data-nc-all]').getAttribute('aria-pressed'), 'true')
  assert.equal(find('.nc-dock').hidden, false)
  assert.match(find('.nc-dock').textContent, /最新消息/)
  assert.doesNotMatch(find('.nc-dock').textContent, /此前公告/)
  assert.deepEqual(requests.map(req => req.name), ['news_feed'])
})

test('jumping between source filters keeps the selected publisher of a grouped US story', async t => {
  const { w, requests, find, respond } = fixture(t, 'TEST.US')
  const main = article(1, '长桥报道', time(13, '22:05'))
  main.related.push({ ...article(2, '另一家报道', time(13, '22:02')), provider: 'finnhub', id: 'finnhub:2', ref: 'finnhub-2' })
  await respond([main])
  w.setSecurityTab('news')
  find('[data-news-provider="longbridge"]').click()
  w.setSecurityTab('chart')
  find('[data-nc-filter]').click()
  find('[data-nc-source="finnhub"]').click()
  find('[data-nc-marker]').click()
  assert.equal(find('.nc-dock h3').textContent, '另一家报道')
  find('[data-nc-news]').click()
  assert.equal(find('#newsWorkspacePanel h3').textContent, '另一家报道')
  assert.equal(find('[data-news-provider=""]').getAttribute('aria-pressed'), 'true')
  find('[data-news-provider="longbridge"]').click()
  find('[data-news-chart]').click()
  assert.equal(find('[data-nc-source=""]').getAttribute('aria-pressed'), 'true')
  assert.equal(find('.nc-dock h3').textContent, '长桥报道')
  assert.deepEqual(requests.map(req => req.name), ['news_feed'])
})

test('a mainland Futu marker uses its own source, time and full-text reference and opens the same story in News', async t => {
  const { find, all, requests, respond } = fixture(t)
  const futu = { ...article(2, '个股快讯', time(12, '10:21')), provider: 'futu', id: 'futu:2', ref: 'futu-2' }
  await respond([article(1, '长桥公告', time(13, '10:21')), futu])
  assert.equal(all('[data-nc-marker]').length, 2)
  assert.equal(find('[data-nc-source="finnhub"]'), null)
  find('[data-nc-filter]').click()
  find('[data-nc-source="futu"]').click()
  assert.equal(all('[data-nc-marker]').length, 1)
  assert.equal(find('[data-nc-toggle]').textContent, '资讯 · 富途')
  find('[data-nc-marker]').click()
  assert.match(find('.nc-time').textContent, /10:21 北京.*示例媒体 · 富途/)
  assert.deepEqual(requests.map(req => req.name), ['news_feed'])
  find('.nc-dock [data-news-analyze]').click()
  assert.deepEqual(structuredClone(requests.at(-1).args), { symbol: cn, mode: 'detail', refs: [futu.ref] })
  requests.at(-1).resolve({ ok: false, error: 'incomplete' })
  await setImmediate()
  assert.match(find('.nc-dock .pn-ai-error').textContent, /已停止解读/)
  find('[data-nc-news]').click()
  assert.equal(find('#newsWorkspacePanel h3').textContent, '个股快讯')
  assert.match(find('#newsWorkspacePanel .pn-reader').textContent, /示例媒体 · 富途/)
  assert.deepEqual(requests.map(req => req.name), ['news_feed', 'news_analyze'])
})

test('after-close news stays pending until the next candle and the guide follows chart movement', async t => {
  const { w, requests, find, respond } = fixture(t)
  await respond([article(1, '盘后公告', time(14, '18:00'), true)])
  assert.equal(find('[data-nc-marker]'), null)
  assert.equal(find('[data-nc-high]'), null)
  assert.match(find('.nc-aside').textContent, /待更新.*1/)
  find('.nc-aside').click()
  assert.equal(find('.nc-dock h3').textContent, '盘后公告')
  assert.equal(find('.nc-guide').hidden, true)
  w.currentCandles.push(candle(time(15)))
  w.portfolioNewsChart.paint()
  assert.equal(find('.nc-guide').hidden, false)
  assert.equal(find('.nc-guide').style.left, '700px')
  assert.equal(find('[data-nc-high]').style.left, '700px')
  w.chartPointForCandle = () => ({ x: 220, y: 180 })
  w.portfolioNewsChart.paint()
  assert.equal(find('.nc-guide').style.left, '220px')
  assert.equal(find('[data-nc-marker]').style.left, '220px')
  assert.deepEqual(requests.map(req => req.name), ['news_feed'])
})

test('repainting for intraday candles splits the daily group and excludes missing minutes', async t => {
  const { w, requests, find, all, respond } = fixture(t)
  await respond([
    article(1, '午后报道', time(12, '13:01'), true),
    article(2, '第二条', time(12, '09:31:15')),
    article(3, '第一条', time(12, '09:30:15')),
  ])
  assert.equal(all('[data-nc-marker]').length, 1)
  const minutes = ['09:31', '09:32', '09:33'].map(clock => candle(time(12, clock)))
  Object.assign(w, { currentRangeKey: '1d', currentCandles: minutes, sourceCandles: minutes,
    sourceCandleInterval: 'minute', sourceCandleIntervalValue: 1 })
  w.portfolioNewsChart.paint()
  assert.equal(all('[data-nc-marker]').length, 2)
  assert.equal(find('[data-nc-high]'), null)
  assert.deepEqual(requests.map(req => req.name), ['news_feed'])
})

test('an explicit AI brief in the reader updates chart importance and its title remains plain text', async t => {
  const { w, requests, find, respond } = fixture(t)
  const item = article(1, '公司公告', time(12, '09:35'))
  await respond([item])
  assert.equal(find('[data-nc-high]'), null)
  w.setSecurityTab('news')
  find('[data-news-brief]').click()
  assert.deepEqual(requests.map(req => req.name), ['news_feed', 'news_analyze'])
  const ai = { importance: 'high', title: '<img>业绩新高', summary: '最新业绩', category: '业绩' }
  requests.at(-1).resolve({ ok: true, symbol: cn, model: 'test', results: { [item.ref]: ai } })
  await setImmediate()
  w.setSecurityTab('chart')
  w.portfolioNewsChart.paint()
  find('[data-nc-high]').click()
  assert.match(find('.nc-dock').textContent, /<img>业绩新高/)
  assert.equal(find('#chartWorkspacePanel img'), null)
  assert.equal(requests.length, 2)
})

test('a full-text request in the dock targets the selected row and a lower rank keeps it readable', async t => {
  const { requests, find, all, respond } = fixture(t)
  const item = article(2, '早盘公告', time(12, '09:35'), true)
  await respond([article(1, '午间公告', time(12, '12:30'), true), item])
  find('[data-nc-filter]').click()
  find('[data-nc-important]').click()
  find('[data-nc-marker]').click()
  all('[data-nc-row]')[1].click()
  assert.equal(find('.nc-dock h3').textContent, '早盘公告')
  find('.nc-dock [data-news-analyze]').click()
  assert.deepEqual(requests.map(req => req.name), ['news_feed', 'news_analyze'])
  assert.deepEqual(structuredClone(requests.at(-1).args), { symbol: cn, mode: 'detail', refs: [item.ref] })
  const ai = { ...item.ai, importance: 'medium', bodyChars: 2500, host: 'example.org',
    points: ['文末说明'], impact: '影响有限' }
  requests.at(-1).resolve({ ok: true, symbol: cn, model: 'test', results: { [item.ref]: ai } })
  await setImmediate()
  assert.equal(find('.nc-dock').hidden, false)
  assert.equal(find('[data-nc-all]').getAttribute('aria-pressed'), 'true')
  assert.match(find('.nc-dock .pn-reader').textContent, /文末说明/)
  assert.equal(requests.length, 2)
})

test('the left axis and zoom affect all markers and do not merge articles just by selecting one', async t => {
  const { w, find, all, respond } = fixture(t)
  let space = 13
  w.drawingPlotBounds = () => ({ left: 55, right: 740 })
  w.chartPointForCandle = row => ({ x: 100 + space * w.currentCandles.findIndex(c => c.time === row.time), y: 120 })
  await respond([
    article(1, '第一条', time(12, '09:35'), true),
    article(2, '第二条', time(12, '09:37')),
    article(3, '第三条', time(13, '10:00')),
    article(4, '第四条', time(13, '10:01')),
  ])
  assert.equal(all('[data-nc-marker]').length, 2)
  find('[data-nc-marker]').click()
  for (const selector of ['.nc-guide', '[data-nc-high]', '[data-nc-marker]']) {
    assert.equal(find(selector).style.left, '168px')
  }
  space = 6
  w.portfolioNewsChart.paint()
  assert.equal(all('[data-nc-marker]').length, 1)
  find('[data-nc-marker]').click()
  assert.equal(find('[data-nc-marker]').textContent, '4')
  assert.equal(all('[data-nc-row]').length, 4)
  space = 40
  w.portfolioNewsChart.paint()
  assert.equal(all('[data-nc-marker]').length, 2)
  assert.equal(find('.nc-guide').style.left, '235px')
})

test('the selected news interval compares matching closes and follows the candles while zooming',async t=>{
  const benchmarks=[]
  const {w,find,requests,respond}=fixture(t,cn,benchmarks)
  w.currentCandles.forEach((r,i)=>{r.close=[100,110,88,92][i]})
  await respond([article(1,'发布前后',time(12,'10:02'))])
  assert.equal(benchmarks.length,0)
  find('[data-nc-marker]').click()
  await setImmediate()
  assert.deepEqual(structuredClone(benchmarks[0].args),{symbol:cn,step:0})
  benchmarks[0].resolve({ok:true,source:'模拟行情',market:'CN',step:0,
    rows:w.currentCandles.map((r,i)=>({time:r.time,close:[100,102,102,102][i]}))})
  await setImmediate()
  assert.match(find('.nr-summary').textContent,/当日.*\+10.00%.*沪深300.*\+2.00%.*跑赢 8.00 个百分点/)
  find('[data-nr-expand]').click()
  assert.match(find('.nr-help').textContent,/当日含发布前波动/)
  assert.equal(find('.nc-band').style.width,'150px')
  find('[data-nr-period="next"]').click()
  assert.match(find('.nr-summary').textContent,/次日.*−20.00%.*落后 20.00 个百分点/)
  assert.match(find('.nr-line').textContent,/2026-05-12 → 2026-05-13/)
  assert.equal(find('.nc-band').style.left,'250px')
  assert.equal(find('[data-nr-period="post5"]').disabled,true)
  w.chartPointForCandle=row=>({x:100+w.currentCandles.indexOf(row)*40,y:140})
  w.portfolioNewsChart.paint()
  assert.equal(find('.nc-band').style.width,'40px')
  find('[data-nr-expand]').click()
  assert.equal(find('.nc-band').hidden,true)
  assert.equal(find('.nc-dock h3').textContent,'发布前后')
  assert.equal(benchmarks.length,1)
  assert.deepEqual(requests.map(r=>r.name),['news_feed'])
})

test('benchmark failures leave the stock visible and retries cannot update a different symbol',async t=>{
  const benchmarks=[]
  const {w,find,respond}=fixture(t,cn,benchmarks)
  await respond([article(1,'原始公司',time(12,'11:00'))])
  find('[data-nc-marker]').click()
  await setImmediate()
  benchmarks[0].resolve({ok:false})
  await setImmediate()
  assert.match(find('.nr-summary').textContent,/0.00%.*指数暂不可用/)
  find('[data-nr-expand]').click()
  find('[data-nr-retry]').click()
  await setImmediate()
  w.currentSymbol='000001.XSHE'
  w.setSecurityTab('chart')
  await respond([article(2,'新公司',time(13,'14:15'))])
  find('[data-nc-marker]').click()
  await setImmediate()
  const index={ok:true,market:'CN',source:'模拟',step:0,rows:w.currentCandles}
  benchmarks[2].resolve(index)
  await setImmediate()
  benchmarks[1].resolve({...index,rows:w.currentCandles.map((r,i)=>({...r,close:100+i}))})
  await setImmediate()
  assert.match(find('.nr-summary').textContent,/持平/)
  assert.equal(find('.nc-dock h3').textContent,'新公司')
  assert.equal(find('[data-nr-expand]').getAttribute('aria-expanded'),'false')
})

test('a daily request cannot overwrite intraday prices after changing interval',async t=>{
  const benchmarks=[]
  const {w,find,respond}=fixture(t,cn,benchmarks)
  await respond([article(1,'午后消息',time(12,'13:10'))])
  find('[data-nc-marker]').click()
  await setImmediate()
  const original=w.currentCandles
  const bars=Array.from({length:30},(_,i)=>({...candle(time(12,'13:00')+60*(i+1)),close:i+1}))
  Object.assign(w,{currentRangeKey:'1d',currentCandles:bars,sourceCandles:bars,sourceCandleInterval:'minute',sourceCandleIntervalValue:1})
  w.portfolioNewsChart.paint()
  await setImmediate()
  assert.equal(benchmarks[1].args.step,1)
  benchmarks[1].resolve({ok:true,market:'CN',step:1,source:'模拟',rows:bars})
  await setImmediate()
  benchmarks[0].resolve({ok:true,market:'CN',step:0,source:'模拟',rows:original})
  await setImmediate()
  assert.match(find('.nr-summary').textContent,/后15分.*150.00%.*持平/)
  find('[data-nc-close]').click()
  assert.equal(find('.nc-returns').hidden,true)
})

function reviewReply(request, extra={}) {
  const {symbol,mode,rows,refs}=request.args
  const days=rows.map(r=>({...r,date:new Date(r.time*1000).toISOString().slice(0,10),change:1}))
  const report={summary:'市场观察',stages:[{date:days.at(-1).date,text:'发布后走势',refs:refs.length?[1]:[]}],
    caution:'资料不足',watch:'后续公告'}
  return {ok:true,symbol,mode,days,stats:{index:1,spread:2},model:'test',source:'行情',benchmark:'沪深300',
    report,evidence:refs.map((ref,i)=>({n:i+1,ref,chars:260,host:'news.example.org'})),...extra}
}

test('review from an article uses its assigned trading day and only sends a public price snapshot on click',async t=>{
  const {w,requests,find,respond}=fixture(t)
  Object.assign(w.sourceCandles[1],{holding:900,account:'private',cost:3})
  await respond([article(1,'前一日收盘后',time(11,'17:05')),article(2,'下一日',time(12,'16:00'))])
  find('[data-nc-marker]').click()
  find('[data-nc-day]').click()
  await setImmediate()
  assert.equal(find('[data-nv-date=end]').value,'1')
  assert.match(find('.nv-sources').textContent,/前一日收盘后/)
  assert.doesNotMatch(find('.nv-sources').textContent,/下一日/)
  assert.equal(requests.length,1)
  assert.equal(find('.nc-band').hidden,false)
  find('[data-nv-run]').click()
  find('[data-nv-run]').click()
  assert.equal(requests.length,2)
  const r=requests.at(-1)
  assert.equal(r.name,'news_review')
  assert.deepEqual(structuredClone(r.args),{symbol:cn,mode:'day',adjust:'none',
    previous:candle(time(11)),rows:[candle(time(12))],refs:['longbridge-1']})
  const result=reviewReply(r)
  result.report.watch='<img src=bad>'
  r.resolve(result)
  await setImmediate()
  assert.equal(find('.nv-content img'),null)
  assert.match(find('.nv-content').textContent,/市场观察.*<img src=bad>/)
  find('[data-nv-cite]').click()
  assert.equal(w.document.activeElement,find('.nv-source'))
  find('[data-nv-close]').click()
  assert.equal(find('.nc-dock').hidden,false)
  assert.equal(find('.nc-dock h3').textContent,'前一日收盘后')
})

test('native range selection, trading-day shortcuts, no-news fallback and late results after changing symbols',async t=>{
  const {w,find,respond,requests}=fixture(t)
  w.currentSelection={symbol:cn,interval:'day',kind:'range',range:{start_time:time(12),end_time:time(13)}}
  await respond([])
  find('[data-nc-pick]').click()
  await setImmediate()
  assert.equal(find('[data-nv-mode=range]').getAttribute('aria-pressed'),'true')
  assert.equal(find('[data-nv-days]').disabled,true)
  assert.match(find('.nv-sources').textContent,/没有匹配/)
  find('[data-nv-run]').click()
  const r=requests.at(-1)
  assert.deepEqual(structuredClone(r.args),{symbol:cn,mode:'range',adjust:'none',rows:[candle(time(12)),candle(time(13))],
    previous:candle(time(11)),refs:[]})
  w.currentSymbol='000001.XSHE'
  w.setSecurityTab('chart')
  await respond([])
  r.resolve(reviewReply(r))
  await setImmediate()
  assert.equal(find('.nc-dock').hidden,true)
  assert.equal(find('.nv-panel').textContent,'')
  find('[data-nc-pick]').click()
  await setImmediate()
  assert.equal(find('[data-nv-run]').disabled,true)
  assert.match(find('.nv-panel').textContent,/重新选取/)
})

test('review edits keep the chosen end, cap full reads, and never bill for a prices-only fallback implicitly',async t=>{
  const {w,find,all,requests,respond}=fixture(t)
  w.sourceCandles=[4,5,6,7,8,11,12,13,14].map(d=>candle(time(String(d).padStart(2,'0'))))
  w.currentSelection={symbol:cn,interval:'day',kind:'candle',candle:{time:time(12)}}
  await respond(Array.from({length:8},(_,i)=>article(i,'报道 '+i,time(12,'10:00')+i)))
  find('[data-nc-review]').click()
  await setImmediate()
  assert.equal(all('[data-nv-choice]:checked').length,6)
  find('[data-nv-choice]:checked').click()
  assert.equal(all('[data-nv-choice]:checked').length,5)
  find('[data-nv-mode=range]').click()
  find('[data-nv-days="5"]').click()
  assert.equal(find('[data-nv-days="10"]').disabled,true)
  assert.equal(find('[data-nv-date=end]').value,'6')
  find('[data-nv-run]').click()
  const r=requests.at(-1)
  assert.equal(r.args.rows.length,5)
  assert.equal(r.args.rows.at(-1).time,time(12))
  assert.equal(r.args.refs.length,6)
  r.resolve({ok:false,error:'no_full_text',evidence:r.args.refs.map((ref,i)=>({ref,n:i+1,error:'restricted'}))})
  await setImmediate()
  assert.match(find('.nv-content').textContent,/未调用模型/)
  assert.match(find('.nv-source').textContent,/来源限制访问/)
  assert.equal(requests.length,2)
  find('[data-nv-none]').click()
  assert.equal(requests.length,2)
  assert.equal(all('[data-nv-choice]:checked').length,0)
  find('[data-nv-run]').click()
  const next=requests.at(-1)
  assert.equal(next.args.refs.length,0)
  next.resolve(reviewReply(next))
  await setImmediate()
  assert.match(find('.nv-content').textContent,/仅行情/)
  w.currentRangeKey='1y'
  w.portfolioNewsChart.paint()
  assert.equal(find('.nc-dock').hidden,true)
})

test('switching chart period discards a pending review, and expired selection is never submitted',async t=>{
  const {w,requests,respond,find}=fixture(t)
  await respond([])
  w.currentSelection={symbol:cn,interval:'day',kind:'candle',candle:{time:time(14)}}
  w.localChartDataMeta={updated_at:time(14,'13:00')}
  find('[data-nc-review]').click()
  await setImmediate()
  assert.equal(find('[data-nv-run]').disabled,true)
  find('[data-nv-last]').click()
  find('[data-nv-run]').click()
  const r=requests.at(-1)
  assert.equal(r.args.rows.at(-1).time,time(13))
  w.currentInterval='week'
  w.portfolioNewsChart.paint()
  r.resolve(reviewReply(r))
  await setImmediate()
  assert.equal(find('.nc-dock').hidden,true)
  assert.doesNotMatch(find('.nc-dock').textContent,/市场观察/)
})

test('a single report on a weekly chart highlights the containing candle but sends one daily bar',async t=>{
  const {w,requests,find,respond}=fixture(t)
  w.currentCandles=[w.sourceCandles.at(-1)]
  w.currentInterval='week'
  await respond([article(1,'周中公告',time(12,'09:45'))])
  find('[data-nc-marker]').click()
  find('[data-nc-day]').click()
  await setImmediate()
  assert.equal(find('.nc-band').hidden,false)
  find('[data-nv-run]').click()
  const request=requests.at(-1)
  assert.equal(request.args.mode,'day')
  assert.equal(request.args.rows.length,1)
  assert.equal(request.args.rows[0].time,time(12))
  request.resolve({ok:false,error:'busy'})
  await setImmediate()
  assert.match(find('.nv-content').textContent,/正在进行/)
})

test('review failures explain the specific problem without an automatic retry or raw diagnostics',async t=>{
  const {find,requests,respond}=fixture(t)
  await respond([])
  find('[data-nc-review]').click()
  await setImmediate()
  for (const [error,reason] of [
    ['review_refs',/尚未发布的新闻/],['review_date',/日期.*顺序/],['review_fields',/缺少必要内容/],
    ['review_format',/格式有误或内容被截断/],['review_input',/刷新行情后重新选择/],
    ['review_content',/不允许的链接/],['invalid',/分析结果不完整/],['private-debug',/模型暂时不可用/],
  ]) {
    const count=requests.length
    find('[data-nv-run]').click()
    requests.at(-1).resolve({ok:false,error})
    await setImmediate()
    assert.match(find('.nv-content [role=status]').textContent,reason)
    assert.doesNotMatch(find('.nv-panel').textContent,/private-debug/)
    assert.equal(find('[data-nv-run]').textContent,'重试')
    assert.equal(find('[data-nv-run]').disabled,false)
    assert.equal(requests.length,count+1)
  }
})

test('article checks survive a failed model call and get replaced on a manual retry',async t=>{
  const {find,all,requests,respond}=fixture(t)
  await respond(Array.from({length:6},(_,i)=>article(i,'新闻 '+i,time(14,'10:00')+i)))
  find('[data-nc-review]').click()
  await setImmediate()
  find('[data-nv-run]').click()
  const request=requests.at(-1)
  const errors=[null,'timeout','incomplete','missing_table','article_unavailable','<img>private-debug']
  const evidence=request.args.refs.map((ref,i)=>errors[i]?{ref,n:i+1,error:errors[i]}:
    {ref,n:1,chars:312,host:'example.org'})
  request.resolve({ok:false,error:'review_refs',evidence:evidence.reverse()})
  await setImmediate()
  assert.match(find('.nv-content').textContent,/引用了未提供/)
  assert.match(find('.nv-content').textContent,/已核验全文 1\/6/)
  const sources=all('.nv-source')
  assert.match(sources[0].textContent,/example.org · 312 字/)
  assert.match(sources[1].textContent,/读取全文超时/)
  assert.match(sources[2].textContent,/正文或表格不完整/)
  assert.match(sources[3].textContent,/缺少原文表格/)
  assert.match(sources[4].textContent,/原文来源暂不可用/)
  assert.match(sources[5].textContent,/无法核验全文/)
  assert.doesNotMatch(find('.nv-panel').textContent,/private-debug|未纳入/)
  assert.equal(find('.nv-source img'),null)
  assert.equal(requests.length,2)
  find('[data-nv-run]').click()
  assert.deepEqual(requests.at(-1).args,request.args)
  requests.at(-1).resolve(reviewReply(request))
  await setImmediate()
  assert.equal(find('.nv-source .nv-alert'),null)
  assert.match(find('.nv-content').textContent,/市场观察/)
  assert.equal(requests.length,3)
})

test('reviews reject a different symbol, trading date or close with a chart-specific message',async t=>{
  const {find,requests,respond}=fixture(t)
  await respond([])
  find('[data-nc-review]').click()
  await setImmediate()
  for (const bad of [{date:'2026-05-13'},{close:123},{symbol:'000001.XSHE'}]) {
    find('[data-nv-run]').click()
    const request=requests.at(-1)
    const reply=reviewReply(request)
    Object.assign(bad.symbol?reply:reply.days[0],bad)
    request.resolve(reply)
    await setImmediate()
    assert.match(find('.nv-content [role=status]').textContent,bad.symbol?/标的或复盘类型/:/交易日或收盘价/)
    assert.doesNotMatch(find('.nv-content').textContent,/市场观察/)
    assert.equal(find('[data-nv-run]').disabled,false)
  }
})

// Exercise the actual feed → event → chart bridge, including changing tabs,
// rather than only testing each component in isolation.
async function eventApp(t) {
  const app=fixture(t)
  const {w,find,respond}=app
  const first=article(1,'一期试产 <img>',time(12,'10:30'),true)
  first.ai.watch='产能释放？'
  const second=article(2,'二期进度',time(13,'17:20'))
  second.related=[article(3,'补充公告',time(13,'18:00'))]
  await respond([first,second])
  const calls=[],pool=[first,second,...second.related],id='a'.repeat(32)
  const badges=[],tracking={enabled:false,used:0,limit:20,model:'test'}
  let event
  const snapshot=()=>{
    if(!event)return []
    event.count=event.articles.length
    event.last=event.articles.at(-1)?.time||null
    event.pending=event.candidates.length
    event.unread=event.articles.filter(a=>a.unread).length
    return [structuredClone(event)]
  }
  function publish(){
    event.articles.push({...second,auto:true,unread:true,reason:'确认产能提升 <img>'})
    event.candidates=[{...second.related[0],title:'产品补充说明 <img>',reason:'涉及同一工厂 <script>'},
      article(4,'待核实新项目',time(13,'18:10'))]
    snapshot()
  }
  w.portfolioEventReturns.load=async()=>({start:'2026-05-11',end:'2026-05-14',
    change:2,index:1.2,spread:0.8,benchmark:'沪深300',points:{[first.id]:{date:'2026-05-12',change:-2}}})
  w.__FT_KLINE_APP__.action=async(name,args)=>{
    if(name==='news_benchmark')return {ok:false}
    assert.equal(name,'news_events')
    const {op}=args
    if(op==='badges'){
      badges.push(structuredClone(args))
      return {ok:true,events:snapshot().filter(e=>!e.archived).map(({id,count,unread,pending,auto})=>
        ({id,count,unread,pending,auto})),tracking:{...tracking}}
    }
    calls.push(structuredClone(args))
    if(op==='list')return {ok:true,events:snapshot(),tracking:{...tracking}}
    if(op==='create'){
      if(event)return {ok:false,error:'duplicate'}
      event={id,symbol:cn,title:args.title,note:args.note,keywords:args.generate?'示例工厂、产能释放':args.keywords,
        searchSources:args.searchSources,articles:[],archived:false,auto:false,candidates:[]}
    }
    if(op==='link'||op==='create')event.articles.push(...pool.filter(a=>args.articles.includes(a.id)))
    if(op==='unlink')event.articles=event.articles.filter(a=>!args.articles.includes(a.id))
    if(op==='edit')Object.assign(event,args)
    if(op==='archive'){event.archived=args.archived;event.auto=false}
    if(op==='auto')event.auto=args.enabled
    if(op==='read')for(const a of event.articles)if(args.articles.includes(a.id))a.unread=false
    if(op==='decide'){
      const candidate=event.candidates.find(c=>c.id===args.article)
      if(!candidate)return {ok:false,error:'stale'}
      if(args.accept)event.articles.push(candidate)
      event.candidates=event.candidates.filter(c=>c!==candidate)
    }
    return {ok:true,event:snapshot()[0],tracking:{...tracking}}
  }
  w.setSecurityTab('news')
  const save=async()=>{
    find('.pe-dialog [data-save]').click()
    await setImmediate()
  }
  const create=async()=>{
    find('[data-news-index="1"]').click()
    find('.pn-reader [data-news-track]').click()
    await setImmediate()
    assert.equal(find('.pe-dialog textarea').value,first.ai.watch)
    find('.pe-dialog [name=subject]').value='项目进度 <img>'
    await save()
  }
  return {...app,calls,save,create,first,second,id,publish,tracking,badges}
}

test('tracking a report saves once in a chart sandbox that blocks form submission',async t=>{
  const {w,find,calls,first}=await eventApp(t)
  w.document.addEventListener('submit',e=>{
    e.preventDefault()
    e.stopImmediatePropagation()
  },true)
  find('[data-news-index="1"]').click()
  find('.pn-reader [data-news-track]').click()
  await setImmediate()
  const button=find('.pe-dialog [data-save]')
  assert.equal(button.type,'button')
  button.click()
  button.click()
  await setImmediate()
  const creates=calls.filter(c=>c.op==='create')
  assert.equal(creates.length,1)
  assert.deepEqual(creates[0].articles,[first.id])
  assert.equal(find('.pe-dialog'),null)
  assert.equal(find('.pe-reader h3').textContent,first.title)
})

test('blank event titles show a warning and Enter saves after IME composition ends',async t=>{
  const {w,find,calls,save}=await eventApp(t)
  find('[data-pe-new]').click()
  const title=find('.pe-dialog [name=subject]')
  title.value='   '
  await save()
  assert.match(find('.pe-dialog [role=alert]').textContent,/事件名称/)
  const enter=isComposing=>title.dispatchEvent(new w.KeyboardEvent('keydown',
    {key:'Enter',bubbles:true,cancelable:true,isComposing}))
  title.value='量产进度'
  title.dispatchEvent(new w.Event('input',{bubbles:true}))
  enter(true)
  await setImmediate()
  assert.equal(calls.some(c=>c.op==='create'),false)
  enter(false)
  await setImmediate()
  assert.deepEqual(calls.filter(c=>c.op==='create').map(c=>c.title),['量产进度'])
  assert.equal(find('.pe-reader h3').textContent,'量产进度')
})

test('track from news, link selected reports, edit, view a snapshot on chart and return',async t=>{
  const {find,w,create,save,all,calls,first}=await eventApp(t)
  await create()
  assert.equal(w.portfolioEvents.visible,true)
  assert.deepEqual(calls[1],{op:'create',symbol:cn,name:'示例股票',title:'项目进度 <img>',note:'产能释放？',
    keywords:'',generate:true,searchSources:['futu','longbridge'],articles:[first.id]})
  assert.equal(find('.pe-work img'),null)
  assert.match(find('.pe-prices').textContent,/\+0.80 个百分点/)
  assert.match(find('[data-pe-point]').textContent,/−2.00%/)
  find('[data-pe-link]').click()
  assert.equal(all('.pe-choices input').length,2)
  find('.pe-choices input').click()
  const search=find('.pe-dialog [type=search]')
  search.value='补充'
  search.dispatchEvent(new w.Event('input'))
  assert.equal(find('.pe-choices label').hidden,true)
  all('.pe-choices input')[1].click()
  await save()
  assert.deepEqual(all('.pe-node strong').map(el=>el.textContent),['补充公告','二期进度','一期试产 <img>'])
  find('[data-pe-edit]').click()
  find('.pe-dialog [name=subject]').value='量产'
  await save()
  assert.equal(find('.pe-reader h3').textContent,'量产')
  find('.pe-node [data-pe-chart]').click()
  assert.equal(w.activeSecurityTab,'chart')
  assert.equal(find('.nc-dock h3').textContent,'补充公告')
  find('[data-nc-return]').click()
  await setImmediate()
  assert.equal(w.activeSecurityTab,'news')
  assert.equal(find('.pe-reader h3').textContent,'量产')
  find('[data-pe-unlink]').click()
  find('[data-cancel]').click()
  assert.equal(all('.pe-node').length,3)
  find('[data-pe-unlink]').click()
  await save()
  assert.equal(all('.pe-node').length,2)
})

test('archive, restore, add to an existing event and preserve the draft after a duplicate error',async t=>{
  const {w,find,create,save,all,id,second,calls}=await eventApp(t)
  await create()
  find('[data-pe-archive]').click()
  await save()
  assert.equal(find('[data-pe-tab=archive]').classList.contains('active'),true)
  assert.equal(find('[data-pe-link], [data-pe-edit], [data-pe-unlink]'),null)
  find('[data-pe-archive]').click()
  await save()
  find('[data-pe-tab=news]').click()
  find('[data-news-index="0"]').click()
  find('.pn-reader [data-news-track]').click()
  await setImmediate()
  await save()
  assert.match(find('.pe-dialog [role=alert]').textContent,/同名/)
  const select=find('.pe-dialog select')
  select.value=id
  select.dispatchEvent(new w.Event('change',{bubbles:true}))
  await save()
  assert.deepEqual(calls.find(c=>c.op==='link'),{op:'link',id,symbol:cn,articles:[second.id]})
  assert.equal(all('.pe-node').length,2)
})

test('a late list cannot reopen a previous stock or leave a writable dialog',async t=>{
  const {w,find}=await eventApp(t)
  let finish
  w.__FT_KLINE_APP__.action=()=>new Promise(resolve=>{finish=resolve})
  find('[data-pe-tab=active]').click()
  const old=finish
  find('[data-pe-new]').click()
  assert.ok(find('.pe-dialog'))
  w.currentSymbol='TEST.US'
  w.setSecurityTab('news')
  old({ok:true,events:[]})
  await setImmediate()
  assert.equal(find('.pe-dialog'),null)
  assert.equal(w.portfolioEvents.visible,false)
  assert.equal(find('.pe-work').textContent,'')
})

test('center navigation loads the requested symbol and event with no price data',async t=>{
  const {w,find,create,id}=await eventApp(t)
  await create()
  w.currentSymbol='TEST.US'
  w.setSecurityTab('company')
  w.openTickerSymbolChart=async symbol=>{w.currentSymbol=symbol}
  w.portfolioEventReturns.load=async()=>{throw Error('offline')}
  const open=chart=>w.dispatchEvent(new w.MessageEvent('message',{source:w.parent,
    data:{method:'portfolio/open-event',params:{symbol:cn,name:'示例股票',id,chart}}}))
  open(false)
  await setImmediate()
  assert.equal(w.currentSymbol,cn)
  assert.match(find('.pe-prices').textContent,/缺少/)
  assert.equal(find('.pe-reader h3').textContent,'项目进度 <img>')
  open(true)
  await setImmediate()
  assert.equal(w.activeSecurityTab,'chart')
  assert.equal(find('.nc-event').hidden,false)
})

test('review follow-up only borrows verified reports and leaves the suggestion editable',async t=>{
  const {find,respond,requests,all}=fixture(t)
  await respond([article(1,'已核验',time(12,'10:30')),article(2,'不完整',time(12,'11:30'))])
  find('[data-nc-marker]').click()
  find('[data-nc-day]').click()
  await setImmediate()
  find('[data-nv-run]').click()
  const r=requests.at(-1),result=reviewReply(r)
  result.evidence.find(e=>e.ref==='longbridge-2').error='restricted'
  r.resolve(result)
  await setImmediate()
  find('[data-nv-track]').click()
  assert.equal(find('.pe-dialog textarea').value,'后续公告')
  assert.equal(all('.pe-choices input').length,1)
  assert.equal(find('.pe-choices input').value,'longbridge:1')
  assert.equal(requests.at(-1).name,'news_events')
  assert.equal(requests.at(-1).args.op,'list')
  assert.equal(requests.filter(r=>r.name==='news_review').length,1)
})

test('a lost reply after a committed save opens the verified timeline without another write',async t=>{
  const {w,find,create,calls}=await eventApp(t)
  const action=w.__FT_KLINE_APP__.action
  w.__FT_KLINE_APP__.action=async(name,args)=>{
    const result=await action(name,args)
    if(args.op==='create')throw Error('tools/call timed out')
    return result
  }
  await create()
  assert.equal(calls.filter(c=>c.op==='create').length,1)
  assert.equal(find('.pe-dialog'),null)
  assert.equal(find('.pe-reader h3').textContent,'项目进度 <img>')
  assert.equal(find('.pe-node strong').textContent,'一期试产 <img>')
})

test('an unconfirmed save preserves the draft if a same-title event has different content',async t=>{
  const {w,find,create,save,calls}=await eventApp(t)
  await create()
  find('[data-pe-new]').click()
  find('.pe-dialog [name=subject]').value='项目进度 <img>'
  find('.pe-dialog [name=note]').value='另一条问题'
  const action=w.__FT_KLINE_APP__.action
  w.__FT_KLINE_APP__.action=async(name,args)=>{
    if(args.op==='create')throw Error('tools/call timed out')
    return action(name,args)
  }
  await save()
  assert.match(find('.pe-dialog [role=alert]').textContent,/无法确认/)
  assert.equal(find('.pe-dialog [name=note]').value,'另一条问题')
  assert.equal(find('.pe-dialog [data-save]').disabled,false)
  assert.equal(calls.filter(c=>c.op==='create').length,1)
})

// Foregrounding the tab checks only local counters. Refresh details only if
// they changed, and scope every read or write to the current stock.
async function checkForProgress(w) {
  for(const hidden of [true,false]){
    Object.defineProperty(w.document,'hidden',{value:hidden,configurable:true})
    w.document.dispatchEvent(new w.Event('visibilitychange'))
  }
  await setImmediate()
}

test('stock auto tracking requires confirmation, surfaces the global gate and pauses when archived',async t=>{
  const {w,find,create,save,id,calls,tracking}=await eventApp(t)
  await create()
  const checked=()=>find('[data-pe-auto]').getAttribute('aria-checked')
  assert.equal(checked(),'false')
  assert.match(find('.pe-state').textContent,/全局开关/)
  find('[data-pe-auto]').click()
  assert.match(find('.pe-dialog').textContent,/事件中心.*新报道.*关键词.*全文/s)
  find('.pe-dialog [data-cancel]').click()
  assert.equal(calls.some(c=>c.op==='auto'),false)
  find('[data-pe-auto]').click()
  await save()
  assert.deepEqual(calls.find(c=>c.op==='auto'),{op:'auto',id,symbol:cn,enabled:true})
  assert.equal(checked(),'true')
  assert.match(find('.pe-state').textContent,/事件中心/)
  tracking.enabled=true
  tracking.used=8
  await checkForProgress(w)
  assert.match(find('.pe-state').textContent,/8 \/ 20/)
  tracking.used=20
  await checkForProgress(w)
  assert.match(find('.pe-state').textContent,/已达上限/)
  find('[data-pe-auto]').click()
  await setImmediate()
  assert.equal(checked(),'false')
  assert.equal(calls.filter(c=>c.op==='auto').at(-1).enabled,false)
  find('[data-pe-archive]').click()
  await save()
  assert.equal(find('[data-pe-auto]'),null)
})

test('pending reports are separate from timeline and only explicitly read rows are acknowledged',async t=>{
  const {w,find,all,create,publish,id,second,calls,badges}=await eventApp(t)
  await create()
  publish()
  await checkForProgress(w)
  assert.deepEqual(badges.at(-1),{op:'badges',symbol:cn})
  assert.equal(find('.pe-badge').textContent,'3')
  assert.match(find('.pe-highlights').textContent,/1 未读.*2 待确认/)
  assert.equal(all('.pe-node').length,2)
  assert.equal(all('.pe-candidate').length,2)
  assert.equal(find('.pe-candidate [data-pe-chart]'),null)
  assert.match(find('.pe-candidate').textContent,/产品补充说明.*摘要 3.*涉及同一工厂/s)
  assert.equal(find('.pe-candidate [data-news-open]').dataset.newsOpen,second.related[0].url)
  assert.match(find('.pe-unread').textContent,/未读.*AI 自动加入.*确认产能提升/s)
  assert.equal(find('.pe-work img,.pe-work script'),null)
  find('.pe-candidates summary').click()
  assert.equal(find('.pe-candidates').open,false)
  find('[data-pe-read]').click()
  await setImmediate()
  assert.deepEqual(calls.at(-1),{op:'read',id,symbol:cn,articles:[second.id]})
  assert.equal(find('.pe-badge').textContent,'2')
  assert.equal(find('.pe-unread'),null)
  assert.equal(find('.pe-candidates').open,false)
  find('.pe-candidates summary').click()
  find('[data-pe-accept]').click()
  await setImmediate()
  assert.deepEqual(calls.at(-1),{op:'decide',id,symbol:cn,article:second.related[0].id,accept:true})
  assert.equal(all('.pe-candidate').length,1)
  assert.equal(all('.pe-node').length,3)
  assert.match(find('.pe-node').textContent,/AI 建议.*涉及同一工厂/)
  find('[data-pe-ignore]').click()
  await setImmediate()
  assert.deepEqual(calls.at(-1),{op:'decide',id,symbol:cn,article:'longbridge:4',accept:false})
  assert.equal(all('.pe-node').length,3)
  assert.equal(find('.pe-badge').textContent,'')
  assert.equal(find('.pe-candidates'),null)
})

test('polling preserves drafts and timeline scroll, and badge replies never follow a symbol switch',async t=>{
  const {w,find,create,publish,calls}=await eventApp(t)
  await create()
  const reader=find('.pe-reader')
  reader.scrollTop=111
  find('[data-pe-edit]').click()
  find('.pe-dialog textarea').value='未保存的草稿'
  const count=calls.length
  publish()
  await checkForProgress(w)
  assert.equal(calls.length,count)
  assert.equal(find('.pe-dialog textarea').value,'未保存的草稿')
  assert.equal(find('.pe-badge').textContent,'3')
  assert.equal(find('.pe-unread'),null)
  find('[data-cancel]').click()
  await checkForProgress(w)
  assert.ok(find('.pe-unread'))
  assert.equal(reader.scrollTop,111)
  await checkForProgress(w)
  assert.equal(calls.length,count+1)
  let finish
  const original=w.__FT_KLINE_APP__.action
  w.__FT_KLINE_APP__.action=(name,args)=>args.op==='badges'?new Promise(resolve=>{finish=resolve}):original(name,args)
  await checkForProgress(w)
  const pending=finish
  w.currentSymbol='NEW.US'
  w.setSecurityTab('news')
  pending({ok:true,events:[{id:'a'.repeat(32),unread:9,pending:8}]})
  await setImmediate()
  assert.equal(find('.pe-badge').textContent,'')
  assert.equal(find('.pe-unread'),null)
})

test('a timed-out AI decision must match the stored outcome before being treated as successful',async t=>{
  const {w,find,create,publish}=await eventApp(t)
  await create()
  publish()
  await checkForProgress(w)
  const original=w.__FT_KLINE_APP__.action
  let committed=false
  w.__FT_KLINE_APP__.action=async(name,args)=>{
    if(args.op!=='decide')return original(name,args)
    if(committed)await original(name,args)
    throw Error('timeout')
  }
  find('[data-pe-accept]').click()
  await setImmediate()
  assert.match(find('.pe-reader [role=alert]').textContent,/无法确认/)
  assert.equal(find('[data-pe-accept]').disabled,false)
  committed=true
  find('[data-pe-accept]').click()
  await setImmediate()
  assert.equal(find('.pe-reader [role=alert]').textContent,'')
  assert.match(find('.pe-node').textContent,/产品补充说明/)
})

test('event draft generates editable keywords and previews only chosen sources without saving',async t=>{
  const {w,find,all,save,calls}=await eventApp(t)
  const action=w.__FT_KLINE_APP__.action
  const requests=[]
  w.__FT_KLINE_APP__.action=async(name,args)=>{
    if(args.op==='keywords'){
      requests.push(structuredClone(args))
      return {ok:true,keywords:['示例芯片','芯片 量产']}
    }
    if(args.op==='preview'){
      requests.push(structuredClone(args))
      return {ok:true,sources:[{provider:'futu',state:'ok',hits:1}],
        items:[{title:'芯片量产 <img>',query:'芯片 量产',time:time(12),provider:'futu'}]}
    }
    return action(name,args)
  }
  find('[data-pe-new]').click()
  const subject=find('[name=subject]'),terms=find('[name=keywords]')
  subject.value='芯片量产'
  find('[name=note]').value='仅本机编辑草稿'
  find('[data-suggest]').click()
  assert.equal(find('[data-save]').disabled,true)
  await setImmediate()
  assert.equal(terms.value,'示例芯片、芯片 量产')
  assert.deepEqual(requests[0],{op:'keywords',title:'芯片量产',symbol:cn,name:'示例股票'})
  terms.value='芯片 量产'
  terms.dispatchEvent(new w.Event('input'))
  find('[name=searchSource][value=longbridge]').click()
  find('[data-preview]').click()
  await setImmediate()
  assert.deepEqual(requests[1],{op:'preview',symbol:cn,keywords:'芯片 量产',searchSources:['futu']})
  assert.match(find('.pe-sample').textContent,/富途.*1 篇.*芯片量产 <img>/s)
  assert.equal(find('.pe-sample img'),null)
  assert.equal(calls.some(c=>c.op==='create'),false)
  await save()
  const create=calls.find(c=>c.op==='create')
  assert.equal(create.generate,undefined)
  assert.deepEqual(create.searchSources,['futu'])
  assert.equal(create.keywords,'芯片 量产')
  find('[data-pe-edit]').click()
  assert.deepEqual(all('[name=searchSource]:checked').map(n=>n.value),['futu'])
  find('[data-suggest]').click()
  await setImmediate()
  assert.equal(find('[name=keywords]').value,'芯片 量产')
  find('.pe-alt button').click()
  assert.equal(find('[name=keywords]').value,'示例芯片、芯片 量产')
})

test('a late keyword suggestion never replaces typing and a manual event can skip all AI and searches',async t=>{
  const {w,find,save,calls}=await eventApp(t)
  const action=w.__FT_KLINE_APP__.action
  let resolve
  w.__FT_KLINE_APP__.action=(name,args)=>args.op==='keywords'?new Promise(r=>resolve=r):action(name,args)
  find('[data-pe-new]').click()
  const subject=find('[name=subject]'),terms=find('[name=keywords]')
  subject.value='新厂建设'
  find('[data-suggest]').click()
  terms.value='我的手动输入'
  terms.dispatchEvent(new w.Event('input'))
  resolve({ok:true,keywords:['过时的内容']})
  await setImmediate()
  assert.equal(terms.value,'我的手动输入')
  terms.value=''
  terms.dispatchEvent(new w.Event('input'))
  find('[name=generate]').click()
  await save()
  const create=calls.find(c=>c.op==='create')
  assert.deepEqual(create.searchSources,[])
  assert.equal(create.generate,undefined)
  assert.equal(create.keywords,'')
})
