import { test } from 'node:test'
import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import { setImmediate } from 'node:timers/promises'
import { JSDOM } from 'jsdom'

const html = ['news_time', 'news_returns', 'news_chart', 'news'].map(name =>
  readFileSync(new URL(`../portfolio/${name}.html`, import.meta.url), 'utf8')).join('\n')
const cn = '600000.XSHG'
const time = (day, clock = '15:00') => Date.parse(`2026-05-${day}T${clock}+08:00`) / 1000
const candle = time => ({ time, open: 10, close: 10.2, high: 10.4, low: 9.9 })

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
        <div class="chart-wrap"><div id="klineChart"></div></div>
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
